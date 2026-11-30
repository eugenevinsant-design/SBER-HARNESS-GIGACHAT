import os, json, base64, subprocess, sys, http.server, urllib.parse, urllib.request, urllib.error
import threading, hashlib, shutil, tempfile, time
from collections import deque

# --- загрузка переменных из .env ---
def load_env():
    # Ищем .env в нескольких местах:
    # 1. Рядом с исполняемым файлом (.exe) — для десктопной сборки.
    # 2. Рядом с bridge.py — для запуска из исходников.
    candidates = []
    if getattr(sys, 'frozen', False):
        candidates.append(os.path.join(os.path.dirname(sys.executable), '.env'))
        candidates.append(os.path.join(os.path.dirname(sys.executable), 'bridge', '.env'))
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))
    env_path = next((p for p in candidates if os.path.exists(p)), None)
    if env_path:
        with open(env_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    os.environ[k.strip()] = v.strip()
load_env()

# --- конфигурация ---
TOK = os.environ.get("REPDESK_TOK", "rdsk-2026-11")  # должен совпадать с popup.js
PORT = int(os.environ.get("REPDESK_PORT", "8765"))

# GigaChat через Cloud.ru Foundation Models (OpenAI-совместимый API)
LLM_URL = os.environ.get("LLM_URL", "https://foundation-models.api.cloud.ru/v1")
LLM_MODEL = os.environ.get("LLM_MODEL", "GigaChat/GigaChat-4-708B-A41")
API_KEY = os.environ.get("API_KEY", "")

# --- выбор папки ---
if __name__ == '__main__' and len(sys.argv) > 1:
    base_dir = os.path.abspath(sys.argv[1])
else:
    base_dir = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))

if not os.path.isdir(base_dir):
    print("Папка не существует:", base_dir)
    sys.exit(1)

print(f"мост: BASE={base_dir}")
print(f"мост: слушаю 127.0.0.1:{PORT}, токен={TOK}")
print(f"мост: LLM={LLM_MODEL} @ {LLM_URL}")
if not API_KEY:
    print("мост: ВНИМАНИЕ — переменная API_KEY не задана, чат работать не будет")

# --- белый список команд ---
ALLOWED = {
    "git": ["status", "diff", "log --oneline -10"],
    "npm": ["install", "run build", "test"],
    "yarn": ["install", "build", "test"],
    "docker": ["compose up -d", "compose down"],
    "pm2": ["restart all"],
    "systemctl": ["restart myapp"],
    "rsync": ["any"],
    "ssh": ["any"],
}

def inside_base(p):
    try:
        real = os.path.realpath(os.path.join(base_dir, p))
    except Exception:
        return False
    try:
        return os.path.commonpath([real, os.path.realpath(base_dir)]) == os.path.realpath(base_dir)
    except ValueError:
        return False

IGNORED_DIRS = {'.git', '.repodesk', 'node_modules', '__pycache__', '.venv', 'venv', 'build', 'dist'}

def project_walk(path):
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and not os.path.islink(os.path.join(root, d)))
        yield root, dirs, [f for f in sorted(files) if inside_base(os.path.join(root, f)) and f != '.env']

# --- реализация инструментов (общая для HTTP-методов и для LLM) ---
def do_list(d):
    if not inside_base(d):
        raise ValueError("вне папки")
    files = [os.path.relpath(os.path.join(r, f), base_dir)
             for r, _, fs in project_walk(os.path.join(base_dir, d)) for f in fs]
    return {"files": sorted(files)}

def do_read(path, start_line=None, end_line=None):
    if not inside_base(path):
        raise ValueError("вне папки")
    full_path = os.path.join(base_dir, path)
    if not os.path.exists(full_path):
        raise ValueError("файл не найден")
    if os.path.getsize(full_path) > 32 * 1024 * 1024:
        raise ValueError('Файл больше 32 МБ. Уточните задачу; чтение такого файла ограничено.')
    
    start_line = 1 if start_line is None else start_line
    end_line = start_line + 199 if end_line is None else end_line
    if type(start_line) is not int or type(end_line) is not int or start_line < 1 or end_line < start_line:
        raise ValueError('Нужен диапазон целых строк: 1 <= start_line <= end_line')
    end_line = min(end_line, start_line + 799)
    chunks, size, last, total_lines = [], 0, None, 0
    truncated = False
    with open(full_path, 'r', encoding='utf-8', errors='replace') as f:
        for number, line in enumerate(f, 1):
            total_lines = number
            if start_line <= number <= end_line:
                remaining = 100000 - size
                if remaining > 0:
                    chunks.append(line[:remaining])
                    size += len(chunks[-1])
                    last = number
                if len(line) > remaining:
                    truncated = True
    return {'text': ''.join(chunks), 'total_lines': total_lines,
            'returned_range': [start_line, last] if last is not None else None,
            'truncated': truncated or (last is not None and last < total_lines),
            'next_start_line': last + 1 if last is not None and last < total_lines else None}

def validate_source(path, text):
    if path.lower().endswith('.py'):
        compile(text, path, 'exec')
    elif path.lower().endswith(('.js', '.mjs', '.cjs')):
        node = shutil.which('node')
        if node:
            fd, temporary = tempfile.mkstemp(suffix=os.path.splitext(path)[1], dir=base_dir)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    f.write(text)
                try:
                    result = subprocess.run([node, '--check', temporary], capture_output=True, text=True, timeout=5)
                except subprocess.TimeoutExpired:
                    return 'синтаксис JS не проверен: node --check превысил 5 с'
                if result.returncode:
                    raise ValueError(result.stderr[-3000:])
            finally:
                os.unlink(temporary)
        else:
            return 'Node.js не найден: проверка синтаксиса JS пропущена'
    return 'Синтаксис проверен' if path.lower().endswith(('.py', '.js', '.mjs', '.cjs')) else 'Проверка для этого формата не настроена'

def do_write(path, text, snapshot=True):
    if not inside_base(path):
        raise ValueError("вне папки")
    full = os.path.join(base_dir, path)
    validation = validate_source(path, text)
    ckpt = None
    if snapshot:
        from prodmode import create_checkpoint
        ckpt = create_checkpoint(base_dir, [path], label='write ' + path, reason='write')
    os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(text)
    return {"ok": True, "validation": validation, "checkpoint": ckpt}

def do_edit(path, old_text, new_text):
    if not inside_base(path):
        raise ValueError("вне папки")
    full = os.path.join(base_dir, path)
    if not os.path.exists(full):
        raise ValueError("файл не найден: " + path)
    with open(full, "r", encoding="utf-8") as f:
        content = f.read()
    if not old_text or content.count(old_text) != 1:
        raise ValueError("Нужен непустой уникальный фрагмент old_text; файл не изменён")
    content = content.replace(old_text, new_text, 1)
    return do_write(path, content)

def do_exec(cmd, arg):
    key = cmd.split()[0] if cmd else ""
    if key not in ALLOWED:
        raise ValueError("команда не в белом списке")
    allowed_args = ALLOWED[key]
    if arg and "any" not in allowed_args and arg not in allowed_args:
        raise ValueError("аргумент не разрешён для " + key)
    full_cmd = [key] + (arg.split() if arg else [])
    r = subprocess.run(full_cmd, cwd=base_dir, capture_output=True, text=True, timeout=30)
    return {"out": r.stdout, "err": r.stderr, "rc": r.returncode}

def do_mkdir(path):
    if not inside_base(path):
        raise ValueError("вне папки")
    full = os.path.join(base_dir, path)
    os.makedirs(full, exist_ok=True)
    return {"ok": True}

def do_terminal(cmd):
    r = subprocess.run(cmd, shell=True, cwd=base_dir, capture_output=True, text=True, timeout=300)
    return {"out": r.stdout, "err": r.stderr, "rc": r.returncode}

def do_scan():
    lines = []
    total_files = 0
    for root, dirs, files in project_walk(base_dir):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        rel_path = os.path.relpath(root, base_dir)
        if rel_path == '.':
            rel_path = ''
        else:
            lines.append(f"📁 {rel_path}/")
        for f in sorted(files):
            if f.startswith('.'):
                continue
            total_files += 1
            indent = '  ' * (rel_path.count(os.sep) + 1 if rel_path else 1)
            lines.append(f"{indent}📄 {f}")
    if total_files == 0:
        return {"tree": "Папка пуста. Здесь еще нет файлов.", "empty": True}
    return {"tree": "\n".join(lines), "empty": False}

def do_read_many(paths, max_total_chars=300000, max_files=80):
    if not isinstance(paths, list) or not paths:
        raise ValueError('paths должен быть непустым списком')
    if len(paths) > max_files:
        raise ValueError(f'Слишком много файлов: {len(paths)} > {max_files}')
    result, used = [], 0
    for p in paths:
        if not isinstance(p, str) or not inside_base(p):
            result.append({'path': str(p), 'error': 'вне папки'})
            continue
        full = os.path.join(base_dir, p)
        if not os.path.exists(full):
            result.append({'path': p, 'error': 'файл не найден'})
            continue
        try:
            size = os.path.getsize(full)
            if size > 2 * 1024 * 1024:
                result.append({'path': p, 'error': 'файл больше 2 МБ'})
                continue
            with open(full, 'r', encoding='utf-8', errors='replace') as f:
                text = f.read()
        except Exception as e:
            result.append({'path': p, 'error': str(e)[:200]})
            continue
        if used + len(text) > max_total_chars:
            room = max_total_chars - used
            if room <= 0:
                result.append({'path': p, 'error': 'суммарный лимит контекста исчерпан'})
                continue
            text = text[:room]
            truncated = True
        else:
            truncated = False
        used += len(text)
        result.append({'path': p, 'text': text,
                       'total_lines': text.count('\n') + (0 if text.endswith('\n') else 1),
                       'truncated': truncated})
    response = {'files': result, 'used_chars': used, 'limit_chars': max_total_chars}
    if used >= max_total_chars:
        response['hint'] = ('Достигнут суммарный лимит read_many. Увеличь max_total_chars '
                            '(до 200000) или разбей файлы на несколько вызовов.')
    return response

def do_write_many(files, atomic=True):
    if not isinstance(files, list) or not files:
        raise ValueError('files должен быть непустым списком {path, text}')
    if len(files) > 60:
        raise ValueError('За один вызов до 60 файлов')
    prepared, errors = [], []
    for entry in files:
        if not isinstance(entry, dict) or 'path' not in entry or 'text' not in entry:
            errors.append({'path': entry.get('path') if isinstance(entry, dict) else None,
                           'error': 'нужны path и text'})
            continue
        p, text = entry['path'], entry['text']
        if not isinstance(p, str) or not isinstance(text, str):
            errors.append({'path': p, 'error': 'path/text должны быть строками'})
            continue
        if not inside_base(p):
            errors.append({'path': p, 'error': 'вне папки'})
            continue
        try:
            validate_source(p, text)
        except Exception as e:
            errors.append({'path': p, 'error': 'синтаксис: ' + str(e)[:300]})
            continue
        prepared.append({'path': p, 'text': text})

    if atomic and errors:
        return {'ok': False, 'atomic': True, 'written': [], 'errors': errors,
                'hint': 'Ничего не записано: исправь ошибки и повтори write_many'}

    ckpt = None
    if prepared:
        try:
            from prodmode import create_checkpoint
            ckpt = create_checkpoint(base_dir, [p['path'] for p in prepared],
                                     label='write_many ' + str(len(prepared)), reason='write_many')
        except Exception:
            ckpt = None
    written = []
    for item in prepared:
        try:
            do_write(item['path'], item['text'], snapshot=False)
            written.append({'path': item['path'], 'ok': True})
        except Exception as e:
            errors.append({'path': item['path'], 'error': str(e)[:300]})

    git_info = None
    if written and git_auto_commit_enabled():
        git_info = try_git_commit('auto: batch write ' + ','.join(w['path'] for w in written)[:120])

    return {'ok': not errors, 'atomic': atomic, 'written': written,
            'errors': errors, 'git': git_info, 'checkpoint': ckpt}

def git_auto_commit_enabled():
    return os.environ.get('GIT_AUTO_COMMIT', '0') == '1'

def try_git_commit(message):
    try:
        if not os.path.isdir(os.path.join(base_dir, '.git')):
            return {'ok': False, 'reason': 'not_a_git_repo',
                    'hint': 'Папка проекта не является git-репозиторием. Выполни git init и настрой user.name/user.email.'}
        ident = subprocess.run(['git', 'config', 'user.name'], cwd=base_dir,
                               capture_output=True, text=True, timeout=5)
        email = subprocess.run(['git', 'config', 'user.email'], cwd=base_dir,
                               capture_output=True, text=True, timeout=5)
        if not ident.stdout.strip() or not email.stdout.strip():
            return {'ok': False, 'reason': 'git_identity_missing',
                    'hint': 'Не заданы user.name/user.email. Выполни git config user.name "..." и git config user.email "...".'}
        r1 = subprocess.run(['git', 'add', '-A', '--', '.'], cwd=base_dir,
                            capture_output=True, text=True, timeout=20)
        r2 = subprocess.run(['git', 'commit', '-m', message, '--no-verify'], cwd=base_dir,
                            capture_output=True, text=True, timeout=30)
        return {'ok': r2.returncode == 0, 'rc': r2.returncode,
                'out': (r1.stdout + r2.stdout)[:2000],
                'err': (r1.stderr + r2.stderr)[:2000]}
    except Exception as e:
        return {'ok': False, 'error': str(e)[:300]}

def do_search(query, path=""):
    if not inside_base(path):
        raise ValueError("вне папки")
    
    results = []
    target_dir = os.path.join(base_dir, path)
    
    if not isinstance(query, str) or not query.strip():
        raise ValueError('Нужен непустой поисковый запрос')
    if not os.path.exists(target_dir):
        raise ValueError('Путь не найден')
    entries = [(os.path.dirname(target_dir), [], [os.path.basename(target_dir)])] if os.path.isfile(target_dir) else project_walk(target_dir)
    for root, dirs, files in entries:
        dirs[:] = [d for d in dirs if not d.startswith('.') and d not in ('node_modules', '__pycache__')]
        for f in files:
            if f.startswith('.'):
                continue
            filepath = os.path.join(root, f)
            rel_path = os.path.relpath(filepath, base_dir)
            
            try:
                if os.path.getsize(filepath) > 2 * 1024 * 1024:
                    continue
                with open(filepath, 'rb') as probe:
                    if b'\x00' in probe.read(4096):
                        continue
                with open(filepath, "r", encoding="utf-8", errors="ignore") as file:
                    for i, line in enumerate(file, 1):
                        if query.lower() in line.lower():
                            results.append(f"{rel_path}:{i}: {line.strip()[:200]}")
                            if len(results) >= 50:
                                return {"matches": "\n".join(results) + "\n... (еще много совпадений)"}
            except Exception:
                pass
                
    if not results:
        return {"matches": "Ничего не найдено."}
    return {"matches": "\n".join(results)}

def do_repo_map(max_chars=120000):
    from prodmode import build_repo_map
    return build_repo_map(base_dir, max_chars=max_chars)

def do_info():
    total_files = 0
    total_dirs = 0
    for root, dirs, files in project_walk(base_dir):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        total_dirs += len(dirs)
        total_files += len([f for f in files if not f.startswith('.')])
    if total_files == 0 and total_dirs == 0:
        return {"summary": "Проект абсолютно пуст. Нужно создать структуру с нуля.", "empty": True}
    return {"summary": f"В проекте {total_files} файлов и {total_dirs} папок.", "empty": False, "files": total_files, "dirs": total_dirs}

# --- описание инструментов для LLM (OpenAI-формат) ---
TOOLS = [
    {"type": "function", "function": {
        "name": "repo_map",
        "description": "ГЛАВНЫЙ ПЕРВИЧНЫЙ ИНСТРУМЕНТ: компактная карта репозитория (классы, функции, сигнатуры, импорты и число строк по всем файлам). Вызывай в первую очередь вместо чтения всех файлов, чтобы понять архитектуру проекта за один шаг.",
        "parameters": {"type": "object", "properties": {
            "max_chars": {"type": "integer", "description": "Лимит символов, по умолчанию 120000"}
        }}}},
    {"type": "function", "function": {
        "name": "scan",
        "description": "Показать дерево папок и файлов проекта (включая не-кодовые файлы). Возвращает empty=true, если проект пуст.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "info",
        "description": "Краткая информация о проекте: количество файлов и папок, пустой ли он.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "list",
        "description": "Список файлов в подпапке проекта (dir относительно корня проекта).",
        "parameters": {"type": "object", "properties": {
            "dir": {"type": "string", "description": "Относительный путь, пусто для корня"}
        }}}},
    {"type": "function", "function": {
        "name": "read",
        "description": "Прочитать UTF-8 файл. Можно указать start_line и end_line для чтения определенных строк.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "start_line": {"type": "integer", "description": "Начальная строка (с 1)"},
            "end_line": {"type": "integer", "description": "Конечная строка"}
        }, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "read_many",
        "description": "Пакетное чтение до 40 файлов одним вызовом. Используй вместо многократного read для загрузки связанных модулей за один раунд.",
        "parameters": {"type": "object", "properties": {
            "paths": {"type": "array", "items": {"type": "string"}, "description": "Список относительных путей"},
            "max_total_chars": {"type": "integer", "description": "Максимум суммарно символов, по умолчанию 300000"}
        }, "required": ["paths"]}}},
    {"type": "function", "function": {
        "name": "search",
        "description": "Найти текст по всем файлам проекта (как Ctrl+Shift+F). Возвращает строки, где встречается запрос.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Текст для поиска"},
            "path": {"type": "string", "description": "Папка для поиска (пусто для всего проекта)"}
        }, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "write",
        "description": "Перезаписать файл целиком новым текстом (перед записью автоматически создаётся checkpoint).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "text": {"type": "string"}
        }, "required": ["path", "text"]}}},
    {"type": "function", "function": {
        "name": "edit",
        "description": "Точечная замена: old_text должен быть непустым и встречаться ровно один раз. Синтаксис Python и JS проверяется перед сохранением (автоматически создаётся checkpoint).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "old_text": {"type": "string"},
            "new_text": {"type": "string"}
        }, "required": ["path", "old_text", "new_text"]}}},
    {"type": "function", "function": {
        "name": "write_many",
        "description": "Записать сразу несколько файлов одним вызовом (автоматически создаётся общий checkpoint).",
        "parameters": {"type": "object", "properties": {
            "files": {"type": "array", "items": {"type": "object", "properties": {
                "path": {"type": "string"},
                "text": {"type": "string"}
            }, "required": ["path", "text"]}},
            "atomic": {"type": "boolean", "description": "true=всё или ничего (по умолчанию), false=пиши что можешь"}
        }, "required": ["files"]}}},
    {"type": "function", "function": {
        "name": "mkdir",
        "description": "Создать папку (и все родительские папки).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}
        }, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "terminal",
        "description": "Выполнить команду в терминале (создание папок, установка пакетов, запуск тестов/скриптов, git).",
        "parameters": {"type": "object", "properties": {
            "cmd": {"type": "string", "description": "Полная команда для терминала"}
        }, "required": ["cmd"]}}},
    {"type": "function", "function": {
        "name": "exec",
        "description": "Выполнить разрешённую команду (git/npm/yarn/docker/pm2/systemctl/rsync/ssh).",
        "parameters": {"type": "object", "properties": {
            "cmd": {"type": "string"},
            "arg": {"type": "string"}
        }, "required": ["cmd"]}}},
    {"type": "function", "function": {
        "name": "checkpoint_list",
        "description": "Показать список сохранённых снапшотов (checkpoints) перед изменениями файлов.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "checkpoint_restore",
        "description": "Откатить файлы проекта к указанному снапшоту (checkpoint_id).",
        "parameters": {"type": "object", "properties": {
            "checkpoint_id": {"type": "string", "description": "ID снапшота из checkpoint_list или ответа write/edit"}
        }, "required": ["checkpoint_id"]}}},
    {"type": "function", "function": {
        "name": "save_report",
        "description": "Сохранить структурированный Markdown-отчёт о проделанной работе в .repodesk/reports/*.md и получить его готовый текст для ответа.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "Краткое название задачи"},
            "summary": {"type": "string", "description": "Суть проблемы и итоговый результат"},
            "actions": {"type": "string", "description": "Маркированный список выполненных действий"},
            "files_changed": {"type": "string", "description": "Список изменённых/созданных файлов и что в них сделано"},
            "checks": {"type": "string", "description": "Запущенные тесты, проверки, ограничения"},
            "next_steps": {"type": "string", "description": "Следующие шаги или рекомендации"}
        }, "required": ["title", "summary"]}}}
]

HISTORY = []  # история диалога в памяти
CHAT_LOCK = threading.Lock()
OPERATION_LOCK = threading.Lock()

def trim_history(messages, max_messages=80, max_chars=260000):
    """Keep tool-call batches intact; never leave orphan tool responses."""
    groups = []
    for message in messages:
        if message.get('role') == 'tool' and groups:
            groups[-1].append(message)
        else:
            groups.append([message])
    while len(groups) > 1 and (
            sum(len(g) for g in groups) > max_messages
            or len(json.dumps(groups, ensure_ascii=False)) > max_chars):
        groups.pop(0)
    messages[:] = [message for group in groups for message in group]

def _history_size(messages):
    return len(json.dumps(messages, ensure_ascii=False))

def _summarize_history(messages, keep_tail=14):
    """Сжать старую часть истории в структурированное резюме одним вызовом без tools.

    Включает сообщения user/assistant, а также компактные выжимки важных tool-вызовов
    (ошибки, тесты, изменения файлов), чтобы не терять состояние проверок.
    """
    if not API_KEY or len(messages) <= keep_tail + 2:
        return None
    groups = []
    for message in messages:
        if message.get('role') == 'tool' and groups:
            groups[-1].append(message)
        else:
            groups.append([message])
    if len(groups) <= keep_tail:
        return None
    old_groups = groups[:-keep_tail]
    tail = [m for g in groups[-keep_tail:] for m in g]
    flat_old = []
    for g in old_groups:
        call_names = {}
        for m in g:
            role = m.get('role')
            if role in ('user', 'assistant'):
                content = (m.get('content') or '')[:4000]
                if role == 'assistant' and m.get('tool_calls'):
                    for tc in m['tool_calls']:
                        fn = tc.get('function', {})
                        call_names[tc.get('id')] = fn.get('name', 'tool')
                    called = ', '.join(call_names.values())
                    content = (content + f" [вызваны инструменты: {called}]").strip()
                if content:
                    flat_old.append({'role': role, 'content': content})
            elif role == 'tool':
                raw = m.get('content') or ''
                fn_name = call_names.get(m.get('tool_call_id'), 'tool')
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = raw
                if isinstance(parsed, dict):
                    if parsed.get('error') or parsed.get('rc', 0) != 0:
                        snippet = json.dumps(parsed, ensure_ascii=False)[:700]
                        flat_old.append({'role': 'tool_error', 'tool': fn_name, 'result': snippet})
                    elif fn_name in ('write', 'edit', 'write_many', 'checkpoint_restore', 'terminal', 'exec', 'save_report'):
                        snippet = json.dumps(parsed, ensure_ascii=False)[:500]
                        flat_old.append({'role': 'tool_ok', 'tool': fn_name, 'result': snippet})
    if not flat_old:
        return None
    prompt = (
        "Сожми приведённую историю работы над проектом в компактное резюме на русском "
        "в формате Markdown. Обязательно сохрани: 1) цель пользователя, 2) принятые решения, "
        "3) изменённые/созданные файлы и ID снапшотов, 4) результаты тестов/команд и ошибки, "
        "5) открытые вопросы и ограничения. Не выдумывай. Максимум 900 слов."
    )
    payload = {
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(flat_old, ensure_ascii=False)},
        ],
        "temperature": 0.2,
        "max_tokens": 1600,
    }
    try:
        req = urllib.request.Request(
            LLM_URL.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + API_KEY},
            method="POST",
        )
        resp = _llm_post_json(req, timeout=60)
        summary = (resp["choices"][0]["message"].get("content") or "").strip()
    except Exception:
        return None
    if not summary:
        return None
    return [{'role': 'system', 'content': '## Резюме предыдущей работы\n' + summary}] + tail

def compact_history(messages, max_chars=220000):
    """Если история больше лимита — сжать старую часть, иначе тихо вызвать trim_history."""
    if _history_size(messages) <= max_chars:
        trim_history(messages)
        return
    compacted = _summarize_history(messages)
    if compacted is None:
        trim_history(messages)
        return
    messages[:] = compacted
    trim_history(messages, max_messages=90, max_chars=max_chars)

def bounded_result(result):
    encoded = json.dumps(result, ensure_ascii=False)
    if len(encoded) <= 90000:
        return encoded
    return json.dumps({'truncated': True, 'preview': encoded[:88000],
                       'hint': 'Ответ сокращен. Используй read_many с меньшим набором/диапазоном.'}, ensure_ascii=False)

def _to_gigachat_history(messages):
    """Keep OpenAI-style history, but pass through tool_state_id on assistant
    messages. Cloud.ru expects messages in OpenAI format (role=tool with
    tool_calls) plus the tool_state_id returned by the previous response."""
    out = []
    for m in messages:
        role = m.get('role')
        if role == 'assistant' and m.get('tool_calls'):
            item = {'role': 'assistant',
                    'content': m.get('content') or '',
                    'tool_calls': m['tool_calls']}
            if m.get('tool_state_id'):
                item['tool_state_id'] = m['tool_state_id']
            out.append(item)
            continue
        if role == 'tool':
            out.append({'role': 'tool',
                        'tool_call_id': m.get('tool_call_id'),
                        'content': m.get('content') or ''})
            continue
        if role == 'assistant' and m.get('tool_state_id'):
            out.append({'role': 'assistant',
                        'content': m.get('content') or '',
                        'tool_state_id': m['tool_state_id']})
            continue
        out.append({'role': role, 'content': m.get('content') or ''})
    return out

def _llm_post_json(req, timeout=90, attempts=3):
    """POST к LLM с ретраями и понятными ошибками.

    Возвращает распарсенный JSON ответа. Отличает HTML/WAF-страницы от JSON,
    повторяет запрос при 429/5xx и сетевых сбоях (в т.ч. WinError 10061).
    """
    import time as _time
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                ctype = (r.headers.get('Content-Type') or '').lower()
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='replace')
            if e.code in (429, 500, 502, 503, 504) and attempt < attempts:
                last_err = f"HTTP {e.code}"
                _time.sleep(min(2 * attempt, 6))
                continue
            raise ValueError(_describe_llm_error(e.code, body))
        except urllib.error.URLError as e:
            last_err = f"сеть: {getattr(e, 'reason', e)}"
            if attempt < attempts:
                _time.sleep(min(2 * attempt, 6))
                continue
            raise ValueError(f"LLM недоступен ({last_err}). Проверь интернет/прокси и LLM_URL.")
        except OSError as e:
            last_err = f"сеть: {e}"
            if attempt < attempts:
                _time.sleep(min(2 * attempt, 6))
                continue
            raise ValueError(f"LLM недоступен ({last_err}). Проверь интернет/прокси и LLM_URL.")

        if 'text/html' in ctype or raw.lstrip()[:1] == b'<':
            raise ValueError(
                'LLM вернул HTML-страницу вместо JSON — запрос отбит защитой (WAF/Forbidden). '
                'Проверь, что API_KEY валиден, что модель LLM_MODEL существует в каталоге Cloud.ru '
                'и что в запросе нет лишних полей (например, OpenRouter-специфичных). '
                f'Первые символы ответа: {raw[:200]!r}'
            )
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception as exc:
            raise ValueError(f'LLM вернул не JSON: {exc}; начало ответа: {raw[:200]!r}')
    raise ValueError(last_err or 'LLM: неизвестная ошибка')

def _describe_llm_error(code, body):
    head = body[:500]
    if code in (401, 403):
        return ('LLM HTTP %d: похоже, ключ API_KEY отклонён или запрос блокируется '
                'защитой. Проверь API_KEY и LLM_URL (%s).' % (code, head))
    if code == 404:
        return 'LLM HTTP 404: неверный LLM_URL или имя модели. Тело: %s' % head
    if code == 429:
        return 'LLM HTTP 429: слишком часто запрашиваете, попробуйте позже. Тело: %s' % head
    return 'LLM HTTP %d: %s' % (code, head)

def _llm_stream_chat(payload, on_text=None, timeout=120):
    """POST /chat/completions со stream=true. Парсит SSE Cloud.ru.

    Возвращает dict, эквивалентный не-стриминговому ответу:
      {'choices': [{'message': {'role':'assistant','content':..., 'tool_calls': [...]}}], 'usage': {...}}
    При этом on_text(chunk) вызывается на каждый текстовый чанк.
    """
    body = dict(payload)
    body['stream'] = True
    body.setdefault('stream_options', {'include_usage': True})
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        LLM_URL.rstrip('/') + '/chat/completions',
        data=data,
        headers={'Content-Type': 'application/json',
                 'Accept': 'text/event-stream',
                 'Authorization': 'Bearer ' + API_KEY},
        method='POST',
    )
    content_parts = []
    tool_calls = {}          # index -> {id, type, function:{name, arguments}}
    usage = {}
    finish_reason = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ctype = (r.headers.get('Content-Type') or '').lower()
            if 'text/html' in ctype:
                raw = r.read(500)
                raise ValueError('LLM вернул HTML вместо SSE (WAF). ' + repr(raw[:200]))
            for raw_line in r:
                line = raw_line.decode('utf-8', errors='replace').strip()
                if not line or line.startswith(':'):
                    continue
                if not line.startswith('data:'):
                    continue
                chunk = line[5:].strip()
                if chunk == '[DONE]':
                    break
                try:
                    obj = json.loads(chunk)
                except Exception:
                    continue
                if obj.get('usage'):
                    usage = obj['usage']
                for choice in obj.get('choices') or []:
                    delta = choice.get('delta') or {}
                    if delta.get('content'):
                        content_parts.append(delta['content'])
                        _llm_stream_chat._any_text = True
                        if on_text:
                            try: on_text(delta['content'])
                            except Exception: pass
                    for tc in delta.get('tool_calls') or []:
                        idx = tc.get('index', 0)
                        slot = tool_calls.setdefault(idx, {
                            'id': tc.get('id') or f'call_{idx}',
                            'type': 'function',
                            'function': {'name': '', 'arguments': ''},
                        })
                        if tc.get('id'):
                            slot['id'] = tc['id']
                        fn = tc.get('function') or {}
                        if fn.get('name'):
                            slot['function']['name'] += fn['name']
                        if fn.get('arguments'):
                            slot['function']['arguments'] += fn['arguments']
                    if choice.get('finish_reason'):
                        finish_reason = choice['finish_reason']
    except urllib.error.HTTPError as e:
        raw = e.read().decode('utf-8', errors='replace')
        raise ValueError(_describe_llm_error(e.code, raw))
    except urllib.error.URLError as e:
        raise ValueError(f"LLM недоступен: {getattr(e, 'reason', e)}")

    message = {
        'role': 'assistant',
        'content': ''.join(content_parts),
    }
    if tool_calls:
        message['tool_calls'] = [tool_calls[k] for k in sorted(tool_calls)]
    message['finish_reason'] = finish_reason
    return {'choices': [{'message': message}], 'usage': usage}

def estimate_tokens(text):
    """Консервативная оценка токенов: латиница ~4 символа/токен, кириллица ~2."""
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False)
    latin = cyr = other = 0
    for ch in text:
        o = ord(ch)
        if o < 128:
            latin += 1
        elif 0x0400 <= o <= 0x04FF:
            cyr += 1
        else:
            other += 1
    return max(1, latin // 4 + cyr // 2 + other // 2)

SYSTEM_PROMPT = (
    "Ты — профессиональный ИИ-ассистент разработчика, встроенный в RepoDesk IDE. У тебя есть доступ к файлам проекта, "
    "карте репозитория, снапшотам (checkpoints) и терминалу. Все пути указываются относительно корня проекта.\n\n"
    "Твоя основная задача — решать инженерные проблемы пользователя до проверяемого результата.\n\n"
    "ПРАВИЛО ИССЛЕДОВАНИЯ ПРОЕКТА:\n"
    "1. В ПЕРВУЮ ОЧЕРЕДЬ вызывай инструмент `repo_map`, чтобы получить компактную карту классов, функций, сигнатур и импортов всего репозитория за один шаг.\n"
    "2. Если нужно увидеть не-кодовые файлы или убедиться, что папка пуста, используй `scan`. Если проект пуст (empty=true), сразу переходи к созданию файлов.\n"
    "3. Для поиска конкретных строк используй `search`, для чтения нескольких связанных модулей — `read_many`, для больших файлов — `read` с диапазоном строк (`start_line`, `end_line`).\n\n"
    "ПРАВИЛО ИЗМЕНЕНИЙ И БЕЗОПАСНОСТИ (CHECKPOINTS):\n"
    "- Используй `edit` для точечных правок в существующих файлах, `write` — для создания или полной перезаписи файла, `write_many` — для пакетной записи нескольких файлов.\n"
    "- Перед каждой мутацией автоматически создаётся checkpoint. Если правка оказалась неудачной или сломала тесты, используй `checkpoint_list` и `checkpoint_restore` для быстрого отката.\n"
    "- После изменений проверяй код через `terminal` (запуск тестов, линтера, сборки) или `read`.\n\n"
    "=== РЕЖИМ ЦЕЛИ (GOAL) ===\n"
    "1. Планируй: разбей задачу на подшаги.\n"
    "2. Действуй: изучи `repo_map`, внеси изменения, проверь результат.\n"
    "3. Проверяй и исправляй: если тесты/проверки падают — чини или откатывайся через checkpoint и пробуй снова.\n"
    "4. Спрашивай только если критически не хватает входных данных.\n\n"
    "=== ОБЯЗАТЕЛЬНЫЙ ФОРМАТ ОТВЕТА (MARKDOWN-ОТЧЁТ) ===\n"
    "Когда работа выполнена (в обычном чате при наличии права записи вызывай `save_report`, чтобы сохранить отчёт в `.repodesk/reports/*.md`), "
    "каждый финальный ответ оформляй строго как удобный структурированный Markdown-отчёт о проделанной работе:\n"
    "# Отчёт о проделанной работе: <краткое название задачи>\n"
    "## 1. Суть и результат\n"
    "## 2. Выполненные действия\n"
    "## 3. Изменённые и созданные файлы\n"
    "## 4. Проверки и ограничения\n"
    "## 5. Следующие шаги\n"
    "Пиши по-русски, конкретно, со списками, путями к файлам и блоками кода с указанием языка."
)

def llm_call(messages, allow_write, allow_exec, controller=None, on_text=None, stream_sink=None):
    """Один цикл общения с моделью с обработкой tool_calls.

    stream_sink (если задан) — объект с методами:
      begin_segment(kind)  — начало нового сегмента ответа ('text' | 'tool')
      text(chunk)          — текстовый фрагмент текущего сегмента
      end_segment()        — конец сегмента
      tool_call(name, args) — модель вызвала инструмент

    on_text — legacy-совместимость: если stream_sink не задан, а on_text есть,
    оборачиваем его в минимальный sink с одним сегментом.
    """
    if stream_sink is None and on_text is not None:
        class _LegacySink:
            def begin_segment(self, kind): pass
            def text(self, chunk):
                try: on_text(chunk)
                except Exception: pass
            def end_segment(self): pass
            def tool_call(self, name, args): pass
        stream_sink = _LegacySink()
    if not API_KEY:
        raise ValueError("API_KEY не задан в окружении моста")

    write_only_tools = ("write", "edit", "write_many", "mkdir", "terminal", "checkpoint_restore", "save_report")
    tools = [t for t in TOOLS if not (
        t["function"]["name"] in write_only_tools and not allow_write or
        t["function"]["name"] == "exec" and not allow_exec
    )]
    if controller:
        from autonomy import GOAL_TOOLS
        tools += GOAL_TOOLS
    if allow_write and allow_exec:
        print("мост: Права ВКЛЮЧЕНЫ. LLM может писать файлы, управлять снапшотами и запускать терминал.")
    else:
        print("мост: Права ВЫКЛЮЧЕНЫ. LLM работает в режиме только чтение.")
    print(f"мост: доступные инструменты={[t['function']['name'] for t in tools]}")

    recent_calls = deque(maxlen=3)
    consecutive_errors = 0
    idle_answers = 0
    for i in range(1000 if controller else 500):
        compact_history(messages)
        if controller and not controller.before_request(messages):
            return controller.state['phase']

        payload = {
            "model": LLM_MODEL,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT + (controller.system_prompt() if controller else '')}]
                        + _to_gigachat_history(messages),
            "temperature": 0.5,
            "top_p": 0.95,
            "max_tokens": 8000,
            "presence_penalty": 0,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        prompt_estimate = estimate_tokens(json.dumps(payload, ensure_ascii=False))
        if controller:
            remaining = controller.remaining_tokens() - prompt_estimate
            if remaining <= 0:
                controller.state['status'] = 'budget_exhausted'
                controller.event('Недостаточно токенного бюджета для следующего запроса. Увеличьте общий лимит.')
                return controller.state['phase']
            payload['max_tokens'] = min(8000, remaining)

        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            LLM_URL.rstrip("/") + "/chat/completions",
            data=data,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + API_KEY},
            method="POST",
        )
        if controller and not controller.request_sent():
            return 'Остановка запрошена'
        if stream_sink is not None:
            _llm_stream_chat._any_text = False
            # Стартуем текстовый сегмент, если модель начнёт писать текст.
            segment_open = {'open': False}
            def _sink_chunk(chunk):
                if not segment_open['open']:
                    segment_open['open'] = True
                    try: stream_sink.begin_segment('text')
                    except Exception: pass
                try: stream_sink.text(chunk)
                except Exception: pass
            try:
                resp = _llm_stream_chat(payload, on_text=_sink_chunk, timeout=120)
            except Exception:
                if not getattr(_llm_stream_chat, '_any_text', False):
                    resp = _llm_post_json(req, timeout=90)
                else:
                    raise
            finally:
                if segment_open['open']:
                    try: stream_sink.end_segment()
                    except Exception: pass
        else:
            resp = _llm_post_json(req, timeout=90)

        usage = resp.get('usage') or {}
        if controller:
            controller.usage(int(usage.get('total_tokens') or (prompt_estimate + payload['max_tokens'])))
        msg = resp["choices"][0]["message"]
        # Cloud.ru returns tool_state_id inside message; keep it on assistant.
        tsid = (msg.get('tool_state_id')
                or resp.get('tool_state_id')
                or resp.get('functions_state_id'))
        calls = msg.get("tool_calls") or []
        if calls:
            print(f"мост: модель запросила инструменты: {[c['function']['name'] for c in calls]}")
        if not calls:
            answer = msg.get('content') or ''
            if not controller:
                return answer
            messages.append({'role': 'assistant', 'content': answer[:10000]})
            idle_answers += 1
            controller.checkpoint(messages)
            if idle_answers >= 3:
                controller.attention('Модель трижды ответила без действий. Прогресс сохранен.')
                return answer
            messages.append({'role': 'user', 'content': 'Продолжи выполнение глобальной цели инструментами. Обнови план. Если цель выполнена, вызови goal_complete; если заблокирован, укажи конкретную причину.'})
            continue

        idle_answers = 0
        signature = json.dumps([(c['function']['name'], c['function'].get('arguments')) for c in calls], sort_keys=True)
        recent_calls.append(signature)
        repeat_hint = ''
        if len(recent_calls) == 3 and len(set(recent_calls)) == 1:
            repeat_hint = ' (Примечание: одинаковый вызов повторился 3 раза — если результат уже получен, перейди к следующему шагу или измени аргументы.)'

        assistant_msg = {"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls}
        if tsid:
            assistant_msg['tool_state_id'] = tsid
        messages.append(assistant_msg)
        if controller:
            controller.checkpoint(messages)
        for c in calls:
            fn = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except Exception:
                args = {}
            if stream_sink is not None:
                try: stream_sink.tool_call(fn, args)
                except Exception: pass
            try:
                if controller and not controller.tool_allowed():
                    raise ValueError('Действие не выполнено: задача остановлена или на паузе')
                if fn not in {t['function']['name'] for t in tools}:
                    raise ValueError('Инструмент недоступен с текущими разрешениями')
                if controller:
                    controller.event(f"Выполняется {fn}: {str(args.get('path', args.get('cmd', args.get('checkpoint_id', ''))))[:200]}")
                if fn in ('plan_update', 'goal_complete') and controller:
                    result = controller.tool(fn, args)
                elif fn == "repo_map":
                    result = do_repo_map(args.get("max_chars", 120000))
                elif fn == "scan":
                    result = do_scan()
                elif fn == "info":
                    result = do_info()
                elif fn == "list":
                    result = do_list(args.get("dir", ""))
                elif fn == "read":
                    result = do_read(
                        args["path"], 
                        args.get("start_line"), 
                        args.get("end_line")
                    )
                elif fn == "search":
                    result = do_search(args["query"], args.get("path", ""))
                elif fn == "read_many":
                    result = do_read_many(args["paths"], args.get("max_total_chars", 300000))
                elif fn == "write_many":
                    if not allow_write:
                        raise ValueError("запись запрещена (включи 'Разрешить изменения')")
                    result = do_write_many(args["files"], bool(args.get("atomic", True)))
                elif fn == "write":
                    if not allow_write:
                        raise ValueError("запись запрещена (включи 'Разрешить изменения')")
                    result = do_write(args["path"], args.get("text", ""))
                    if git_auto_commit_enabled():
                        result['git'] = try_git_commit('auto: write ' + args['path'][:120])
                elif fn == "edit":
                    if not allow_write:
                        raise ValueError("редактирование запрещено (включи 'Разрешить изменения')")
                    result = do_edit(args["path"], args.get("old_text", ""), args.get("new_text", ""))
                elif fn == "mkdir":
                    if not allow_write:
                        raise ValueError("создание папок запрещено (включи 'Разрешить изменения')")
                    result = do_mkdir(args["path"])
                elif fn == "terminal":
                    if not allow_write:
                        raise ValueError("терминал запрещен (включи 'Разрешить изменения')")
                    result = do_terminal(args["cmd"])
                elif fn == "exec":
                    if not allow_exec:
                        raise ValueError("команды запрещены (включи 'Разрешить изменения')")
                    result = do_exec(args.get("cmd", ""), args.get("arg", ""))
                elif fn == "checkpoint_list":
                    from prodmode import list_checkpoints
                    result = {"checkpoints": list_checkpoints(base_dir)}
                elif fn == "checkpoint_restore":
                    if not allow_write:
                        raise ValueError("восстановление снапшота запрещено (включи 'Разрешить изменения')")
                    from prodmode import restore_checkpoint
                    result = restore_checkpoint(base_dir, args["checkpoint_id"])
                elif fn == "save_report":
                    if not allow_write:
                        raise ValueError("сохранение отчёта запрещено (включи 'Разрешить изменения')")
                    from prodmode import save_markdown_report
                    result = save_markdown_report(
                        base_dir,
                        title=args["title"],
                        summary=args["summary"],
                        actions=args.get("actions", ""),
                        files_changed=args.get("files_changed", ""),
                        checks=args.get("checks", ""),
                        next_steps=args.get("next_steps", ""),
                    )
                else:
                    raise ValueError("неизвестный инструмент " + fn)
            except Exception as e:
                result = {"error": str(e)}
            if result.get('error') or result.get('rc', 0) != 0:
                consecutive_errors += 1
                if consecutive_errors >= 5 and isinstance(result, dict):
                    result = {**result, 'hint': 'Было несколько ошибок подряд: проверь пути/аргументы, прочитай нужный фрагмент или сделай откат через checkpoint_restore и продолжи работу.'}
            else:
                consecutive_errors = 0
            if repeat_hint and isinstance(result, dict):
                result = {**result, 'note': (result.get('note', '') + repeat_hint).strip()}
            messages.append({
                "role": "tool",
                "tool_call_id": c["id"],
                "content": bounded_result(result),
            })
            if controller:
                controller.checkpoint(messages)
        if controller:
            trim_history(messages)
            controller.checkpoint(messages)
    return "(превышено число шагов вызова инструментов)"

from autonomy import GoalManager
GOALS = GoalManager(lambda: base_dir, llm_call)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            req = json.loads(body)
        except Exception:
            self.send_response(400); self.end_headers(); return

        if req.get("tok") != TOK:
            self.send_response(403); self.end_headers(); return

        method = req.get("method")

        # Потоковый чат: SSE-ответ.
        if method == 'chat_stream':
            self._handle_chat_stream(req.get('params', {}))
            return
        params = req.get("params", {})
        exclusive = method in ('write', 'exec', 'shell', 'set_dir', 'chat_reset', 'goal_start', 'goal_resume', 'chat', 'checkpoint_restore', 'session_load')
        acquired = OPERATION_LOCK.acquire(blocking=False) if exclusive else False
        try:
            if exclusive and not acquired:
                raise ValueError('Другая операция еще выполняется')
            if (GOALS.busy() or CHAT_LOCK.locked()) and method in ('write', 'exec', 'shell', 'set_dir', 'chat_reset', 'goal_start', 'goal_resume', 'chat', 'checkpoint_restore', 'session_load'):
                raise ValueError('Дождитесь завершения или остановите текущую задачу')
            if method == "list":
                res = {"ok": True, **do_list(params.get("dir", ""))}

            elif method == "read":
                path = params['path']
                if not inside_base(path):
                    raise ValueError('вне папки')
                with open(os.path.join(base_dir, path), 'rb') as f:
                    raw = f.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    raise ValueError('Файл больше 2 МБ: открытие в редакторе ограничено')
                raw.decode('utf-8')
                res = {'ok': True, 'data': base64.b64encode(raw).decode('ascii')}

            elif method == 'search':
                res = {'ok': True, **do_search(params['query'], params.get('path', ''))}

            elif method == 'read_range':
                res = {'ok': True, **do_read(params['path'], params.get('start_line'), params.get('end_line'))}

            elif method == 'goal_status':
                res = {'ok': True, 'goal': GOALS.snapshot()}

            elif method == 'git_diff':
                r = subprocess.run(['git', 'diff', '--no-ext-diff', 'HEAD', '--', '.', ':!.repodesk'],
                                   cwd=base_dir, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15)
                res = {'ok': True, 'diff': r.stdout[:60000], 'note': r.stderr[:2000],
                       'rc': r.returncode, 'truncated': len(r.stdout) > 60000}

            elif method == 'goal_start':
                res = {'ok': True, 'goal': GOALS.start(params)}

            elif method == 'goal_resume':
                res = {'ok': True, 'goal': GOALS.resume(params)}

            elif method in ('goal_pause', 'goal_stop'):
                res = {'ok': True, 'goal': GOALS.request('pause' if method == 'goal_pause' else 'stop')}

            elif method == "write":
                text = base64.b64decode(params["data"]).decode("utf-8")
                res = {"ok": True, **do_write(params["path"], text)}
                if git_auto_commit_enabled():
                    res['git'] = try_git_commit('auto: write ' + params['path'][:120])

            elif method == "write_many":
                files = params.get("files") or []
                if not isinstance(files, list) or not files:
                    raise ValueError("files должен быть непустым списком")
                res = {"ok": True, **do_write_many(files, bool(params.get("atomic", False)))}

            elif method == "read_many":
                res = {"ok": True, **do_read_many(params.get("paths") or [],
                                                 int(params.get("max_total_chars", 300000)))}

            elif method == "git_commit":
                msg = (params.get("message") or "manual: update from RepoDesk")[:200]
                res = {"ok": True, "git": try_git_commit(msg)}

            elif method == "repo_map":
                res = {"ok": True, **do_repo_map(int(params.get("max_chars", 120000)))}

            elif method == "checkpoint_list":
                from prodmode import list_checkpoints
                res = {"ok": True, "checkpoints": list_checkpoints(base_dir)}

            elif method == "checkpoint_restore":
                from prodmode import restore_checkpoint
                res = {"ok": True, **restore_checkpoint(base_dir, params["id"])}

            elif method == "session_list":
                from prodmode import load_sessions
                res = {"ok": True, **load_sessions(base_dir)}

            elif method == "session_save":
                from prodmode import save_session
                hist = params.get("history") if params.get("history") is not None else HISTORY
                res = {"ok": True, **save_session(base_dir, params["id"], hist,
                                                  params.get("title") or '')}

            elif method == "session_load":
                from prodmode import get_session
                sess = get_session(base_dir, params["id"])
                with CHAT_LOCK:
                    HISTORY[:] = [
                        m for m in (sess.get("messages") or [])
                        if isinstance(m, dict) and m.get("role") in ("user", "assistant", "system")
                    ]
                    trim_history(HISTORY)
                res = {"ok": True, "session": sess}

            elif method == "session_delete":
                from prodmode import delete_session
                res = {"ok": True, **delete_session(base_dir, params["id"])}

            elif method == "report_list":
                from prodmode import list_markdown_reports
                res = {"ok": True, "reports": list_markdown_reports(base_dir)}

            elif method == "report_save":
                from prodmode import save_markdown_report
                res = save_markdown_report(
                    base_dir,
                    title=params["title"],
                    summary=params["summary"],
                    actions=params.get("actions", ""),
                    files_changed=params.get("files_changed", ""),
                    checks=params.get("checks", ""),
                    next_steps=params.get("next_steps", ""),
                    filename=params.get("filename"),
                )

            elif method == "exec":
                res = {"ok": True, **do_exec(params.get("cmd", ""), params.get("arg", ""))}

            elif method == "chat":
                allow = bool(params.get("allow_write")) and bool(params.get("allow_exec"))
                user_msg = params.get("msg", "")
                if not user_msg:
                    raise ValueError("пустое сообщение")
                session_id = params.get("session_id")
                session_title = params.get("session_title") or user_msg[:60]
                with CHAT_LOCK:
                    HISTORY.append({"role": "user", "content": user_msg})
                    trim_history(HISTORY)
                    answer = llm_call(HISTORY, allow, allow)
                    HISTORY.append({"role": "assistant", "content": answer})
                    trim_history(HISTORY)
                    if session_id:
                        from prodmode import save_session
                        save_session(base_dir, session_id, HISTORY, session_title)
                res = {"ok": True, "answer": answer}

            elif method == "shell":
                cmd = params.get("cmd", "")
                if not cmd:
                    raise ValueError("пустая команда")
                # Блокируем явно разрушительные команды без подтверждения.
                lowered = cmd.lower()
                dangerous = ("rm -rf", "del /f", "del /q", "format ", "mkfs", "shutdown",
                             ":(){:|:&};:", "rd /s /q", "rmdir /s /q")
                if any(x in lowered for x in dangerous) and not params.get("confirm"):
                    raise ValueError("Опасная команда заблокирована. Передайте confirm=true, если это осознанно.")
                r = subprocess.run(cmd, shell=True, cwd=base_dir, capture_output=True, text=True, timeout=60)
                out = r.stdout + r.stderr
                res = {"ok": True, "out": out, "rc": r.returncode}

            elif method == "set_dir":
                new_dir = params.get("dir", "")
                if not os.path.isdir(new_dir):
                    raise ValueError("Папка не существует: " + new_dir)
                globals()['base_dir'] = os.path.abspath(new_dir)
                HISTORY.clear()
                print(f"мост: Рабочая папка изменена на {globals()['base_dir']}")
                res = {"ok": True, "base_dir": globals()['base_dir']}

            elif method == "chat_reset":
                HISTORY.clear()
                res = {"ok": True}

            else:
                raise ValueError("нет метода " + str(method))
        except Exception as e:
            res = {"ok": False, "err": str(e)}
        finally:
            if acquired:
                OPERATION_LOCK.release()

        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.end_headers()
        self.wfile.write(json.dumps(res).encode())

    def _sse_send(self, event, data):
        payload = json.dumps({'event': event, 'data': data}, ensure_ascii=False)
        try:
            self.wfile.write(f'data: {payload}\n\n'.encode('utf-8'))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            raise

    def _handle_chat_stream(self, params):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()

        user_msg = (params.get('msg') or '').strip()
        if not user_msg:
            self._sse_send('error', 'пустое сообщение')
            return
        allow = bool(params.get('allow_write')) and bool(params.get('allow_exec'))
        with CHAT_LOCK:
            HISTORY.append({'role': 'user', 'content': user_msg})
            trim_history(HISTORY)
            try:
                handler = self
                class _SSESink:
                    def begin_segment(self, kind):
                        handler._sse_send('segment_begin', {'kind': kind})
                    def text(self, chunk):
                        handler._sse_send('chunk', chunk)
                    def end_segment(self):
                        handler._sse_send('segment_end', {})
                    def tool_call(self, name, args):
                        handler._sse_send('tool_call', {'name': name, 'arguments': args})
                sink = _SSESink()
                answer = llm_call(HISTORY, allow, allow, stream_sink=sink)
                HISTORY.append({'role': 'assistant', 'content': answer})
                trim_history(HISTORY)
                self._sse_send('done', {'answer': answer})
            except Exception as exc:
                self._sse_send('error', str(exc))

    def do_GET(self):
        # Server-Sent Events: /events?tok=... — поток goal_status.
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        if parsed.path != '/events':
            self.send_response(404); self.end_headers(); return
        qs = parse_qs(parsed.query)
        if (qs.get('tok') or [''])[0] != TOK:
            self.send_response(403); self.end_headers(); return

        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()

        last_payload = None
        try:
            while True:
                snap = GOALS.snapshot()
                payload = json.dumps({'ok': True, 'goal': snap}, ensure_ascii=False)
                if payload != last_payload:
                    self.wfile.write(f'data: {payload}\n\n'.encode('utf-8'))
                    self.wfile.flush()
                    last_payload = payload
                else:
                    # keep-alive comment
                    self.wfile.write(b': ping\n\n')
                    self.wfile.flush()
                time.sleep(1.0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.end_headers()

    def log_message(self, *args):
        pass  # тихо

if __name__ == "__main__":
    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nмост остановлен")
        server.server_close()

#autonomy_2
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
Затем выполняй его самостоятельно, проверяй результат доступными тестами/сборкой, исправляй ошибки.
Обновляй plan_update после значимого этапа: сохраняй решения, измененные файлы,
результаты проверок и следующий шаг в summary. Это твоя долговременная память.
При неудачных правках можешь использовать checkpoint_list и checkpoint_restore для отката.
Добавляй идеи только когда они помогают исходной цели. Не расширяй проект
бесконечно. Текстовый ответ сам по себе НЕ завершает автономную работу.
Когда требования выполнены, вызови goal_complete с конкретными проверками и списком файлов —
система автоматически сформирует итоговый Markdown-отчёт о проделанной работе.
Не заявляй об успешных проверках, которые не запускал. При недоступных ресурсах
или неясности не делай опасных предположений: изложи блокер и сохрани план.
Не читай .env, ключи и внутреннюю папку .repodesk. Береги бюджет: repo_map, search,
короткие диапазоны read, точечные edit. Не запускай фоновых агентов/серверов.
Не делай push, публикацию, удаление данных или изменение внешних систем,
если глобальная цель явно этого не разрешает. Не меняй эту цель.
"""


class GoalManager:
    def __init__(self, get_base, runner):
        self.get_base = get_base
        self.runner = runner
        self.lock = threading.RLock()
        self.state = None
        self.folder = None
        self.thread = None
        self.control = None

    def busy(self):
        return self.thread is not None and self.thread.is_alive()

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
        os.replace(temporary, path)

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
            self.state['limits'] = self.limits(params)
            self._launch()
            return self.snapshot()

    def _launch(self):
        self.control = None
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
                self.state['status'] = 'pausing' if action == 'pause' else 'stopping'
                self.state['phase'] = 'Ожидание завершения текущего запроса или команды'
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
            if self.control or state['status'] in ('completed', 'needs_attention'):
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

    def tool(self, name, args):
        with self.lock:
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
                try:
                    report_info = save_markdown_report(
                        target_folder,
                        title=self.state['goal'][:80],
                        summary=summary[:10000],
                        actions=tasks_md,
                        files_changed=files_changed[:5000],
                        checks=verification[:10000],
                        next_steps=next_steps[:3000],
                    )
                    report_path = report_info['path']
                    report_md = report_info['markdown']
                    phase = 'Цель выполнена (отчёт сохранён в ' + report_path + ')'
                except Exception as exc:
                    report_path = None
                    report_md = ''
                    phase = 'Цель выполнена, но отчёт не сохранён: ' + str(exc)[:200]
                self.state.update(
                    status='completed',
                    summary=summary[:10000],
                    verification=verification[:10000],
                    report_path=report_path,
                    report_markdown=report_md,
                    phase=phase
                )
                self._save()
                return {'ok': True, 'report_path': report_path, 'report_markdown': report_md}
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
                self.state['status'] = 'failed'
                self.state['phase'] = str(exc)[:1000]
        finally:
            with self.lock:
                self.state['elapsed_seconds'] = round(self.elapsed(), 1)
                self._save()