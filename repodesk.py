"""RepoDesk CLI — работа с мостом из терминала.

Использование:
  python repodesk.py chat "Сделай X"          # обычный чат
  python repodesk.py goal "Сделай X"          # автономная цель
  python repodesk.py status                  # статус цели
  python repodesk.py pause | stop | resume   # управление целью
  python repodesk.py profile                 # project_profile
  python repodesk.py review                  # review_diff
  python repodesk.py recipe test             # run_recipe

Мост должен быть запущен (python app.py или dist/RepoDesk.exe).
Токен и порт берутся из окружения: REPDESK_TOK / REPDESK_PORT.
"""
import json
import os
import sys
import urllib.request

BRIDGE = 'http://127.0.0.1:' + os.environ.get('REPDESK_PORT', '8765')
TOK = os.environ.get('REPDESK_TOK', 'rdsk-2026-11')


def call(method, params=None, stream=False):
    data = json.dumps({'tok': TOK, 'method': method, 'params': params or {}}).encode()
    req = urllib.request.Request(BRIDGE, data=data,
                                 headers={'Content-Type': 'application/json'},
                                 method='POST')
    if not stream:
        with urllib.request.urlopen(req, timeout=900) as r:
            return json.loads(r.read().decode())
    with urllib.request.urlopen(req, timeout=900) as r:
        if r.headers.get('Content-Type', '').startswith('text/event-stream'):
            for raw in r:
                line = raw.decode('utf-8', errors='replace').strip()
                if not line.startswith('data:'):
                    continue
                try:
                    yield json.loads(line[5:].strip())
                except Exception:
                    continue
        else:
            yield {'event': 'done', 'data': json.loads(r.read().decode())}


def stream_text(method, params):
    current = []
    for ev in call(method, params, stream=True):
        kind = ev.get('event')
        if kind == 'chunk':
            sys.stdout.write(ev.get('data') or '')
            sys.stdout.flush()
            current.append(ev.get('data') or '')
        elif kind == 'tool_call':
            data = ev.get('data') or {}
            name = data.get('name', 'tool')
            args = data.get('arguments') or {}
            short = {k: (str(v)[:80] + ('…' if len(str(v)) > 80 else '')) for k, v in args.items()}
            print(f"\n\n⚙ {name} {json.dumps(short, ensure_ascii=False)}")
        elif kind == 'segment_begin':
            if current:
                current.clear()
            print()
        elif kind == 'error':
            print(f"\n[ошибка] {ev.get('data')}")
        elif kind == 'done':
            data = ev.get('data') or {}
            answer = data.get('answer')
            if answer and not current:
                print(answer)
    print()


def main(argv):
    if not argv or argv[0] in ('-h', '--help', 'help'):
        print(__doc__)
        return 0
    cmd = argv[0]
    if cmd == 'chat':
        msg = ' '.join(argv[1:]).strip()
        if not msg:
            print('Нужен текст сообщения: repodesk.py chat "..."')
            return 2
        stream_text('chat_stream', {'msg': msg, 'allow_write': True,
                                    'allow_exec': True, 'auto_continue': False})
        return 0
    if cmd == 'goal':
        msg = ' '.join(argv[1:]).strip()
        if not msg:
            print('Нужен текст цели: repodesk.py goal "..."')
            return 2
        res = call('goal_start', {'goal': msg, 'allow_write': True,
                                  'max_calls': 100, 'max_tokens': 1000000,
                                  'max_minutes': 120})
        print(json.dumps(res.get('goal', res), ensure_ascii=False, indent=2))
        return 0
    if cmd == 'status':
        res = call('goal_status', {})
        print(json.dumps(res.get('goal', res), ensure_ascii=False, indent=2))
        return 0
    if cmd in ('pause', 'stop', 'resume'):
        method = {'pause': 'goal_pause', 'stop': 'goal_stop', 'resume': 'goal_resume'}[cmd]
        params = {'allow_write': True, 'max_calls': 100, 'max_tokens': 1000000, 'max_minutes': 120} if cmd == 'resume' else {}
        res = call(method, params)
        print(json.dumps(res.get('goal', res), ensure_ascii=False, indent=2))
        return 0
    if cmd == 'profile':
        print(json.dumps(call('project_profile', {}), ensure_ascii=False, indent=2))
        return 0
    if cmd == 'review':
        res = call('review_diff', {'max_chars': 120000})
        print(res.get('diff', '') or res.get('hint', ''))
        return 0
    if cmd == 'recipe':
        if len(argv) < 2:
            print('Нужно имя рецепта: repodesk.py recipe test')
            return 2
        res = call('run_recipe', {'name': argv[1], 'extra_args': argv[2:]})
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print('Неизвестная команда: ' + cmd)
    return 2


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print('\nпрервано')
        sys.exit(130)
    except Exception as e:
        print('ошибка: ' + str(e)[:400])
        sys.exit(1)
