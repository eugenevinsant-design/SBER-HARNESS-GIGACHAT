"""Persistent, bounded autonomous jobs. No model/API dependencies."""
import copy
import json
import os
import threading
import time


GOAL_TOOLS = [
    {'type': 'function', 'function': {
        'name': 'plan_update',
        'description': 'Сохранить актуальный план и краткую память о решениях, изменениях и проверках.',
        'parameters': {'type': 'object', 'properties': {
            'tasks': {'type': 'array', 'items': {'type': 'object', 'properties': {
                'title': {'type': 'string'},
                'status': {'type': 'string', 'enum': ['pending', 'in_progress', 'done']}
            }, 'required': ['title', 'status']}},
            'summary': {'type': 'string'}
        }, 'required': ['tasks', 'summary']}}},
    {'type': 'function', 'function': {
        'name': 'ask_project',
        'description': 'Задать 3–7 уточняющих вопросов о проекте одним сообщением. Использовать перед стартом или при неясности требований (стек, версии, целевая платформа, конвенции). Не использовать для того, что можно узнать из repo_map/read_many.',
        'parameters': {'type': 'object', 'properties': {
            'questions': {'type': 'array', 'items': {'type': 'object', 'properties': {
                'text': {'type': 'string'},
                'options': {'type': 'array', 'items': {'type': 'string'}},
                'why': {'type': 'string'}
            }, 'required': ['text']}, 'description': '1–7 вопросов'}
        }, 'required': ['questions']}}},
    {'type': 'function', 'function': {
        'name': 'goal_complete',
        'description': 'Завершить цель, когда требования выполнены и результат проверен. Указать выполненные проверки, изменённые файлы и ограничения.',
        'parameters': {'type': 'object', 'properties': {
            'summary': {'type': 'string'},
            'verification': {'type': 'string'},
            'files_changed': {'type': 'string', 'description': 'Список изменённых и созданных файлов с кратким описанием'},
            'next_steps': {'type': 'string', 'description': 'Рекомендации или следующие шаги (если применимо)'}
        }, 'required': ['summary', 'verification']}}}
]

GOAL_PROMPT = """
АВТОНОМНАЯ ЗАДАЧА. Следуй глобальной цели пользователя и ее ограничениям.
Сначала исследуй проект через repo_map (и scan при необходимости), составь план через plan_update.
Если перед стартом неясны ключевые требования проекта (стек, версии, целевая
платформа, существующие конвенции, ограничения) — задай 3–7 уточняющих
вопросов ОДНИМ сообщением и дождись ответа. Это единственный случай,
когда автономная работа может остановиться без goal_complete.
Затем выполняй его самостоятельно, проверяй результат доступными тестами/сборкой, исправляй ошибки.
Работай ПАКЕТНО: один repo_map → один read_many (до 40 файлов) → один write_many (до 60 файлов).
Не делай десятки мелких read/write вместо одного пакетного вызова.
Обновляй plan_update после значимого этапа: сохраняй решения, измененные файлы,
результаты проверок и следующий шаг в summary. Это твоя долговременная память.
При неудачных правках можешь использовать checkpoint_list и checkpoint_restore для отката.
Добавляй идеи только когда они помогают исходной цели. Не расширяй проект
бесконечно. Текстовый ответ сам по себе НЕ завершает автономную работу.
Когда требования выполнены, вызови goal_complete с конкретными проверками и списком файлов —
система автоматически сформирует итоговый Markdown-отчёт о проделанной работе.
Не заявляй об успешных проверках, которые не запускал. При недоступных ресурсах
или неясности не делай опасных предположений: задай уточняющий вопрос,
а если ответа нет — изложи блокер и сохрани план.
Не читай .env, ключи и внутреннюю папку .repodesk. Береги бюджет: repo_map, search,
короткие диапазоны read, точечные edit. Не запускай фоновых агентов/серверов.
Не делай push, публикацию, удаление данных или изменение внешних систем,
если глобальная цель явно этого не разрешает. Не меняй эту цель.
"""


class GoalManager:
    def __init__(self, get_base, runner, on_cancel=None):
        self.get_base = get_base
        self.runner = runner
        self.on_cancel = on_cancel
        self.lock = threading.RLock()
        self.state = None
        self.folder = None
        self.thread = None
        self.control = None
        # Событие отмены: его слушает сетевой стрим к LLM и цикл llm_call.
        # Устанавливается при pause/stop, чтобы прервать текущий запрос,
        # а не ждать, пока модель договорит.
        self.cancel_event = threading.Event()

    def busy(self):
        return self.thread is not None and self.thread.is_alive()

    def should_stop(self):
        """True, если запрошена пауза/стоп или сменился статус."""
        return self.cancel_event.is_set() or self.control is not None

    def _load(self):
        folder = os.path.realpath(self.get_base())
        if folder == self.folder:
            return
        self.folder, self.state = folder, None
        try:
            with open(self._path(), encoding='utf-8') as f:
                state = json.load(f)
            if not isinstance(state, dict) or not isinstance(state.get('goal'), str):
                return
            self.state = state
            if state['status'] in ('running', 'pausing', 'stopping'):
                state['status'] = 'interrupted'
                state['phase'] = 'Приложение перезапущено. Можно продолжить.'
                # A crash can happen after a command changed files but before its
                # result was saved. Close that batch without replaying commands.
                pending = {}
                for message in state.get('messages', []):
                    if message.get('role') == 'assistant':
                        pending = {call['id']: call for call in message.get('tool_calls', [])}
                    elif message.get('role') == 'tool':
                        pending.pop(message.get('tool_call_id'), None)
                for call_id in pending:
                    state['messages'].append({'role': 'tool', 'tool_call_id': call_id,
                        'content': json.dumps({'error': 'Приложение прервалось. Результат действия неизвестен. Проверь состояние файлов/процессов перед дальнейшими действиями; не повторяй команду вслепую.'}, ensure_ascii=False)})
        except (OSError, ValueError, KeyError):
            self.state = None

    def _path(self):
        directory = os.path.join(self.folder, '.repodesk')
        # Refuse redirected internal state paths.
        if os.path.realpath(directory) != directory:
            raise ValueError('Папка .repodesk не должна быть ссылкой')
        path = os.path.join(directory, 'autonomy.json')
        if os.path.islink(path):
            raise ValueError('Файл состояния не должен быть ссылкой')
        return path

    def _save(self):
        path = self._path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temporary = path + '.tmp'
        if os.path.islink(temporary):
            raise ValueError('Временный файл состояния не должен быть ссылкой')
        with open(temporary, 'w', encoding='utf-8') as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)
        from prodmode import safe_replace
        safe_replace(temporary, path)

    def snapshot(self):
        with self.lock:
            self._load()
            result = copy.deepcopy({k: v for k, v in (self.state or {'status': 'idle'}).items()
                                    if k != 'messages'})
            if self.busy():
                result['elapsed_seconds'] = round(self.elapsed(), 1)
            return result

    @staticmethod
    def limits(params):
        result = {}
        for key, default, minimum, maximum in (
            ('max_calls', 100, 1, 500), ('max_tokens', 1000000, 1000, 5000000),
            ('max_minutes', 120, 1, 600)):
            value = params.get(key, default)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f'{key}: требуется целое число от {minimum} до {maximum}')
            result[key] = value
        return result

    def start(self, params):
        with self.lock:
            if self.busy():
                raise ValueError('Задача уже выполняется')
            self._load()
            goal = params.get('goal', '').strip()
            if not goal or len(goal) > 20000:
                raise ValueError('Укажите цель длиной от 1 до 20000 символов')
            if not params.get('allow_write'):
                raise ValueError('Для автономного режима включите разрешение правок и команд')
            self.state = {'goal': goal, 'status': 'running', 'phase': 'Планирование',
                          'tasks': [], 'summary': '', 'verification': '', 'events': [],
                          'calls': 0, 'tokens': 0, 'elapsed_seconds': 0,
                          'limits': self.limits(params), 'allow_write': True,
                          'messages': [{'role': 'user', 'content': goal}]}
            self._launch()
            return self.snapshot()

    def resume(self, params):
        with self.lock:
            if self.busy():
                raise ValueError('Дождитесь остановки текущего шага')
            self._load()
            if not self.state or self.state['status'] == 'completed':
                raise ValueError('Нет незавершенной цели')
            if not params.get('allow_write'):
                raise ValueError('Включите разрешение правок и команд')
            answers = params.get('answers')
            if answers is not None:
                if not isinstance(answers, list) or not answers or not all(isinstance(a, str) for a in answers):
                    raise ValueError('answers должен быть непустым списком строк')
                qs = self.state.get('pending_questions') or []
                joined = []
                for i, a in enumerate(answers):
                    q = qs[i]['text'] if i < len(qs) else f'Вопрос {i + 1}'
                    joined.append(f'{q}\nОтвет: {a.strip()}')
                self.state['messages'].append({
                    'role': 'user',
                    'content': 'Ответы пользователя на уточняющие вопросы:\n\n' + '\n\n'.join(joined)
                })
                self.state['pending_questions'] = []
                if self.state['status'] == 'awaiting_answers':
                    self.state['status'] = 'paused'
            self.state['limits'] = self.limits(params)
            self._launch()
            return self.snapshot()

    def _launch(self):
        self.control = None
        self.cancel_event.clear()
        self.state['status'] = 'running'
        self.state['phase'] = 'GigaChat думает…'
        try:
            self._save()
        except OSError as exc:
            self.state['status'] = 'failed'
            self.state['phase'] = f'Не удалось сохранить состояние: {exc}'
            raise
        self.started = time.monotonic()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def request(self, action):
        with self.lock:
            self._load()
            if not self.state:
                raise ValueError('Нет цели')
            if self.busy():
                self.control = action
                self.cancel_event.set()
                self.state['status'] = 'pausing' if action == 'pause' else 'stopping'
                self.state['phase'] = 'Останавливаю текущий запрос…'
                # Будим сетевой стрим, если он ждёт чанк: llm_call закроет
                # активный HTTP-ответ через cancel_event.
                if self.on_cancel:
                    try:
                        self.on_cancel()
                    except Exception:
                        pass
            elif self.state['status'] != 'completed':
                self.state['status'] = 'paused' if action == 'pause' else 'stopped'
            self._save()
            return self.snapshot()

    def checkpoint(self, messages):
        with self.lock:
            self.state['messages'] = copy.deepcopy(messages)
            self._save()

    def system_prompt(self):
        with self.lock:
            return GOAL_PROMPT + '\nГлобальная цель:\n' + self.state['goal'] + '\nСохраненный прогресс:\n' + json.dumps(
                {'tasks': self.state['tasks'], 'summary': self.state['summary']}, ensure_ascii=False)

    def before_request(self, messages):
        with self.lock:
            self.checkpoint(messages)
            state, limits = self.state, self.state['limits']
            if self.control or state['status'] in ('completed', 'needs_attention', 'awaiting_answers'):
                return False
            if (state['calls'] >= limits['max_calls'] or state['tokens'] >= limits['max_tokens']
                    or self.elapsed() >= limits['max_minutes'] * 60):
                state['status'] = 'budget_exhausted'
                state['phase'] = 'Достигнут лимит. Для продолжения увеличьте общий бюджет.'
                return False
            state['phase'] = 'GigaChat думает…'
            self._save()
            return True

    def request_sent(self):
        with self.lock:
            if self.control:
                return False
            self.state['calls'] += 1
            self._save()
            return True

    def elapsed(self):
        return self.state['elapsed_seconds'] + time.monotonic() - self.started

    def remaining_tokens(self):
        return max(0, self.state['limits']['max_tokens'] - self.state['tokens'])

    def usage(self, tokens):
        with self.lock:
            self.state['tokens'] += tokens
            self._save()

    def tool_allowed(self):
        return self.control is None and self.state['status'] == 'running'

    def event(self, message):
        with self.lock:
            self.state['phase'] = message
            self.state['events'] = (self.state['events'] + [message[:500]])[-20:]
            self._save()

    def attention(self, reason):
        with self.lock:
            self.state['status'] = 'needs_attention'
            self.state['phase'] = reason
            self._save()

    def ask(self, questions):
        """Сохранить уточняющие вопросы и перевести цель в статус ожидания ответа."""
        with self.lock:
            self.state['pending_questions'] = questions
            self.state['status'] = 'awaiting_answers'
            self.state['phase'] = f'Ожидание ответов на {len(questions)} вопрос(ов) о проекте'
            self._save()

    def tool(self, name, args):
        with self.lock:
            if name == 'ask_project':
                qs = args.get('questions')
                if not isinstance(qs, list) or not 1 <= len(qs) <= 7:
                    raise ValueError('Нужно 1–7 вопросов в questions')
                self.ask(qs)
                return {'ok': True, 'asked': len(qs), 'questions': qs}
            if name == 'plan_update':
                tasks, summary = args.get('tasks'), args.get('summary')
                if (not isinstance(tasks, list) or not 1 <= len(tasks) <= 30
                        or not isinstance(summary, str) or len(summary) > 10000):
                    raise ValueError('План: 1–30 задач, summary до 10000 символов')
                for task in tasks:
                    if (not isinstance(task, dict) or not isinstance(task.get('title'), str)
                            or not 1 <= len(task['title']) <= 300
                            or task.get('status') not in ('pending', 'in_progress', 'done')):
                        raise ValueError('У задачи нужны title и status: pending/in_progress/done')
                self.state['tasks'], self.state['summary'] = tasks, summary
            elif name == 'goal_complete':
                summary, verification = args.get('summary'), args.get('verification')
                if not isinstance(summary, str) or not summary.strip() or not isinstance(verification, str) or not verification.strip():
                    raise ValueError('Нужны summary и verification с результатами проверок')
                if not self.state['tasks'] or any(t['status'] != 'done' for t in self.state['tasks']):
                    raise ValueError('Сначала обновите план: все задачи должны быть выполнены')

                from prodmode import save_markdown_report
                target_folder = self.folder or os.path.realpath(self.get_base())
                tasks_md = "\n".join(
                    f"- [{'x' if t['status'] == 'done' else ' '}] {t['title']}"
                    for t in self.state.get('tasks', [])
                )
                files_changed = (args.get('files_changed') or self.state.get('summary') or '').strip()
                next_steps = (args.get('next_steps') or '').strip()
                report_info = save_markdown_report(
                    target_folder,
                    title=self.state['goal'][:80],
                    summary=summary[:10000],
                    actions=tasks_md,
                    files_changed=files_changed[:5000],
                    checks=verification[:10000],
                    next_steps=next_steps[:3000],
                )
                self.state.update(
                    status='completed',
                    summary=summary[:10000],
                    verification=verification[:10000],
                    report_path=report_info['path'],
                    report_markdown=report_info['markdown'],
                    phase='Цель выполнена (отчёт сохранён в ' + report_info['path'] + ')'
                )
                self._save()
                return {'ok': True, 'report_path': report_info['path'], 'report_markdown': report_info['markdown']}
            self._save()
            return {'ok': True}

    def _run(self):
        try:
            answer = self.runner(self.state['messages'], True, True, controller=self)
            with self.lock:
                if self.state.get('report_markdown') and self.state['status'] == 'completed':
                    self.state['answer'] = self.state['report_markdown']
                else:
                    self.state['answer'] = answer
                if self.control:
                    self.state['status'] = 'paused' if self.control == 'pause' else 'stopped'
                    self.state['phase'] = 'На паузе' if self.control == 'pause' else 'Остановлено'
                elif self.state['status'] == 'running':
                    self.state['status'] = 'needs_attention'
                    self.state['phase'] = 'Цикл завершен без подтверждения выполнения цели'
        except Exception as exc:
            with self.lock:
                # _Cancelled из bridge: пользователь нажал паузу/стоп.
                if type(exc).__name__ == '_Cancelled' or self.control:
                    self.state['status'] = 'paused' if self.control == 'pause' else 'stopped'
                    self.state['phase'] = 'На паузе' if self.control == 'pause' else 'Остановлено'
                else:
                    self.state['status'] = 'failed'
                    self.state['phase'] = str(exc)[:1000]
        finally:
            with self.lock:
                self.state['elapsed_seconds'] = round(self.elapsed(), 1)
                self._save()