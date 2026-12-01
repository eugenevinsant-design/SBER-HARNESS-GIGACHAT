import base64
import io
import json
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bridge'))
import bridge
from autonomy import GoalManager


def reply(*calls, text=''):
    message = {'role': 'assistant', 'content': text}
    if calls:
        message['tool_calls'] = [
            {'id': f'call_{i}', 'type': 'function', 'function': {
                'name': name, 'arguments': json.dumps(args)}}
            for i, (name, args) in enumerate(calls)]
    return {'choices': [{'message': message}], 'usage': {'total_tokens': 100}}


class FakeResponse:
    def __init__(self, data):
        self.data = data
        # Реальный urllib-ответ всегда отдаёт headers; bridge._llm_post_json
        # проверяет Content-Type, чтобы отличить JSON от HTML/WAF-страницы.
        self.headers = {'Content-Type': 'application/json'}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self):
        return json.dumps(self.data).encode()


class AutonomyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=ROOT, prefix='test-goal-')
        self.base = pathlib.Path(self.directory.name)
        self.base_patch = patch.object(bridge, 'base_dir', str(self.base))
        self.base_patch.start()
        self.key_patch = patch.object(bridge, 'API_KEY', 'test-not-a-real-key')
        self.key_patch.start()
        self.manager = GoalManager(lambda: str(self.base), bridge.llm_call)

    def tearDown(self):
        if self.manager.busy():
            self.manager.request('stop')
            self.manager.thread.join(5)
        self.key_patch.stop()
        self.base_patch.stop()
        self.directory.cleanup()

    def start(self, **kwargs):
        return self.manager.start({'goal': 'Создать проверенный Python-файл',
                                   'allow_write': True, **kwargs})

    def wait(self):
        self.manager.thread.join(5)
        self.assertFalse(self.manager.busy(), 'Worker failed to finish')
        return self.manager.snapshot()

    def test_goal_continues_after_text_and_completes_with_saved_plan(self):
        responses = iter([
            reply(('plan_update', {'tasks': [{'title': 'Создать файл', 'status': 'in_progress'}], 'summary': 'План составлен'}),
                  ('write', {'path': 'hello.py', 'text': 'answer = 42\n'})),
            reply(text='Файл создан, продолжаю проверку.'),
            reply(('plan_update', {'tasks': [{'title': 'Создать файл', 'status': 'done'}], 'summary': 'Python синтаксис проверен при записи'}),
                  ('goal_complete', {'summary': 'Создан hello.py', 'verification': 'compile выполнен при write'}))
        ])
        payloads = []

        def fake(req, **kwargs):
            payloads.append(json.loads(req.data))
            return FakeResponse(next(responses))

        with patch.object(bridge.urllib.request, 'urlopen', side_effect=fake):
            self.start()
            state = self.wait()
        self.assertEqual(state['status'], 'completed')
        self.assertEqual(state['calls'], 3)
        self.assertEqual(state['tokens'], 300)
        self.assertEqual((self.base / 'hello.py').read_text(), 'answer = 42\n')
        self.assertTrue(all(state['goal'] in p['messages'][0]['content'] for p in payloads))
        restored = GoalManager(lambda: str(self.base), bridge.llm_call).snapshot()
        self.assertEqual(restored['status'], 'completed')
        self.assertNotIn('messages', restored)

    def test_pause_inflight_skips_tools_and_resume_does_not_replay_them(self):
        entered, release = threading.Event(), threading.Event()

        def fake(req, **kwargs):
            entered.set()
            if not release.wait(3):
                raise RuntimeError('Test synchronization timed out')
            return FakeResponse(reply(('write', {'path': 'unexpected.txt', 'text': 'no'})))

        with patch.object(bridge.urllib.request, 'urlopen', side_effect=fake):
            self.start()
            self.assertTrue(entered.wait(3))
            self.manager.request('pause')
            release.set()
            self.assertEqual(self.wait()['status'], 'paused')
        self.assertFalse((self.base / 'unexpected.txt').exists())
        saved = json.loads((self.base / '.repodesk/autonomy.json').read_text(encoding='utf-8'))
        # Пауза прерывает запрос до того, как модель вернула tool_calls:
        # в истории не должно быть осиротевших tool-сообщений без assistant.
        answered = {m.get('tool_call_id') for m in saved['messages'] if m.get('role') == 'tool'}
        for m in saved['messages']:
            if m.get('role') == 'tool':
                self.assertIn(m.get('tool_call_id'), answered)
        # assistant может содержать аргументы невыполненного tool — это нормально,
        # важно, что нет tool-ответа на него и файл не создан.
        tool_msgs = [m for m in saved['messages'] if m.get('role') == 'tool']
        self.assertFalse(any('unexpected.txt' in (m.get('content') or '') for m in tool_msgs))
        with patch.object(bridge.urllib.request, 'urlopen', return_value=FakeResponse(reply(text='Продолжаю'))):
            self.manager.resume({'allow_write': True, 'max_calls': 2})
            state = self.wait()
        self.assertEqual(state['calls'], 2)
        self.assertEqual(state['status'], 'budget_exhausted')
        self.assertFalse((self.base / 'unexpected.txt').exists())

    def test_call_budget_cannot_reset_by_resume(self):
        with patch.object(bridge.urllib.request, 'urlopen', return_value=FakeResponse(reply(text='Работаю'))) as api:
            self.start(max_calls=1)
            self.assertEqual(self.wait()['status'], 'budget_exhausted')
            self.manager.resume({'allow_write': True, 'max_calls': 1})
            self.assertEqual(self.wait()['calls'], 1)
            self.assertEqual(api.call_count, 1)

    def test_low_token_budget_prevents_api_call(self):
        with patch.object(bridge.urllib.request, 'urlopen') as api:
            self.start(max_tokens=1000)
            self.assertEqual(self.wait()['status'], 'budget_exhausted')
            api.assert_not_called()

    def test_repeated_actions_stop(self):
        with patch.object(bridge.urllib.request, 'urlopen', return_value=FakeResponse(reply(('scan', {})))) as api:
            self.start()
            self.assertEqual(self.wait()['status'], 'needs_attention')
            self.assertEqual(api.call_count, 3)

    def test_stop_during_request(self):
        entered, release = threading.Event(), threading.Event()

        def fake(req, **kwargs):
            entered.set()
            release.wait(3)
            return FakeResponse(reply(('write', {'path': 'should-not-exist.txt', 'text': 'no'})))

        with patch.object(bridge.urllib.request, 'urlopen', side_effect=fake):
            self.start()
            self.assertTrue(entered.wait(3))
            self.manager.request('stop')
            release.set()
            self.assertEqual(self.wait()['status'], 'stopped')
        self.assertFalse((self.base / 'should-not-exist.txt').exists())

    def test_restart_requires_explicit_resume(self):
        self.manager.folder = str(self.base.resolve())
        self.manager.state = {'goal': 'Test', 'status': 'running'}
        self.manager._save()
        restored = GoalManager(lambda: str(self.base), bridge.llm_call)
        self.assertEqual(restored.snapshot()['status'], 'interrupted')
        self.assertFalse(restored.busy())

    def test_restart_closes_unfinished_tool_batch_without_replaying(self):
        self.manager.folder = str(self.base.resolve())
        assistant = reply(('terminal', {'cmd': 'some-command'}))['choices'][0]['message']
        self.manager.state = {'goal': 'Test', 'status': 'running', 'messages': [assistant]}
        self.manager._save()
        restored = GoalManager(lambda: str(self.base), bridge.llm_call)
        restored.snapshot()
        messages = restored.state['messages']
        self.assertEqual(messages[-1]['role'], 'tool')
        self.assertEqual(messages[-1]['tool_call_id'], 'call_0')
        self.assertIn('error', json.loads(messages[-1]['content']))

    def test_syntax_failure_preserves_file_and_edit_requires_unique_text(self):
        bridge.do_write('test.py', 'value = 1\n')
        with self.assertRaises(SyntaxError):
            bridge.do_write('test.py', 'def broken(:')
        self.assertEqual((self.base / 'test.py').read_text(), 'value = 1\n')
        bridge.do_write('repeat.txt', 'same same')
        for old in ('same', ''):
            with self.assertRaises(ValueError):
                bridge.do_edit('repeat.txt', old, 'new')
        self.assertEqual((self.base / 'repeat.txt').read_text(), 'same same')
        with self.assertRaises(ValueError):
            bridge.do_write('broken.js', 'function ( {')
        self.assertFalse((self.base / 'broken.js').exists())

    def test_range_search_and_internal_files_excluded(self):
        text = ''.join(f'line {i}\n' for i in range(1, 5001))
        (self.base / 'large.txt').write_text(text)
        (self.base / '.repodesk').mkdir()
        (self.base / '.repodesk/state.txt').write_text('hidden')
        result = bridge.do_read('large.txt', 100, 102)
        self.assertEqual(result['text'], 'line 100\nline 101\nline 102\n')
        self.assertEqual(result['total_lines'], 5000)
        self.assertLessEqual(len(bridge.do_read('large.txt')['text'].splitlines()), 200)
        self.assertIn('large.txt:4999:', bridge.do_search('line 4999', 'large.txt')['matches'])
        self.assertEqual(bridge.do_list('')['files'], ['large.txt'])
        with self.assertRaises(ValueError):
            bridge.do_read('large.txt', 0, 1)

    def test_history_keeps_tool_batches(self):
        messages = []
        for i in range(20):
            messages += [{'role': 'assistant', 'tool_calls': [{'id': str(i)}]},
                         {'role': 'tool', 'tool_call_id': str(i), 'content': 'ok'}]
        bridge.trim_history(messages, max_messages=15)
        self.assertLessEqual(len(messages), 15)
        for i, message in enumerate(messages):
            if message['role'] == 'tool':
                self.assertGreater(i, 0)
                self.assertEqual(messages[i - 1]['tool_calls'][0]['id'], message['tool_call_id'])

    def test_http_editor_gets_full_file_and_mutations_blocked_while_running(self):
        content = 'value = 1\n' * 1500
        (self.base / 'large.py').write_text(content)
        def request(method, params):
            data = json.dumps({'tok': bridge.TOK, 'method': method, 'params': params}).encode()
            handler = bridge.Handler.__new__(bridge.Handler)
            handler.headers = {'Content-Length': str(len(data))}
            handler.rfile, handler.wfile = io.BytesIO(data), io.BytesIO()
            with patch.object(handler, 'send_response'), patch.object(handler, 'send_header'), patch.object(handler, 'end_headers'):
                handler.do_POST()
            return json.loads(handler.wfile.getvalue())

        with patch.object(bridge, 'GOALS', self.manager):
            result = request('read', {'path': 'large.py'})
            self.assertTrue(result['ok'])
            self.assertEqual(base64.b64decode(result['data']), (self.base / 'large.py').read_bytes())
            self.assertFalse(request('read', {'path': '../outside.txt'})['ok'])
            with patch.object(self.manager, 'busy', return_value=True):
                self.assertFalse(request('write', {'path': 'bad.txt', 'data': 'eA=='})['ok'])
                self.assertFalse(request('set_dir', {'dir': str(ROOT)})['ok'])
            self.assertTrue(request('goal_status', {})['ok'])


if __name__ == '__main__':
    unittest.main()
