import os, json, base64, subprocess, sys, http.server, urllib.parse, urllib.request, urllib.error
import threading, hashlib, shutil, tempfile, time
from collections import deque

# cmd.exe по умолчанию в CP866 — русские print'ы дают кракозябры.
# Переключаем вывод на UTF-8, если это возможно.
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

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

IGNORED_DIRS = {
    # общие
    '.git', '.repodesk', 'node_modules', '__pycache__', '.venv', 'venv',
    'build', 'dist',
    # Rust / Go / Java / C# / PHP / Ruby
    'target', 'vendor', '.gradle', '.m2', 'bin', 'obj', 'Pods',
    # Python
    '.pytest_cache', '.mypy_cache', '.ruff_cache', '.tox', 'site-packages',
    # JS/TS
    '.next', '.nuxt', '.svelte-kit', '.turbo', '.parcel-cache',
    # ML
    '.ipynb_checkpoints', 'wandb', 'mlruns',
    # прочее
    '.idea', '.vscode', '.cache',
}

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

def _run_checker(cmd, timeout=10):
    """Запустить внешний чекер; вернуть (ok, message)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return True, f'проверка не завершилась за {timeout} с — пропущена'
    if r.returncode == 0:
        return True, 'Синтаксис проверен'
    return False, (r.stdout + r.stderr)[-3000:] or 'ошибка чекера'

def validate_source(path, text):
    """Проверка синтаксиса для всех поддерживаемых языков.

    Возвращает строку-описание результата. Если тулчейн не найден —
    НЕ падает, а возвращает 'недоступна' (запись всё равно разрешена,
    чтобы модель могла работать даже без установленного компилятора).
    """
    low = path.lower()
    ext = os.path.splitext(low)[1]
    if low.endswith('.py'):
        compile(text, path, 'exec')
        return 'Синтаксис проверен'

    # JS/TS: node --check для JS, tsc --noEmit для TS (если есть).
    if ext in ('.js', '.mjs', '.cjs'):
        node = shutil.which('node')
        if not node:
            return 'Node.js не найден: проверка JS пропущена'
        fd, tmp = tempfile.mkstemp(suffix=ext, dir=base_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
            ok, msg = _run_checker([node, '--check', tmp], timeout=5)
            if not ok:
                raise ValueError(msg)
        finally:
            os.unlink(tmp)
        return 'Синтаксис проверен'
    if ext in ('.ts', '.tsx'):
        tsc = shutil.which('tsc')
        if not tsc:
            return 'tsc не найден: проверка TS пропущена'
        fd, tmp = tempfile.mkstemp(suffix=ext, dir=base_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
            ok, msg = _run_checker([tsc, '--noEmit', '--allowJs', '--skipLibCheck', tmp], timeout=15)
            if not ok:
                raise ValueError(msg)
        finally:
            os.unlink(tmp)
        return 'Синтаксис проверен'

    # Go
    if ext == '.go':
        gofmt = shutil.which('gofmt')
        if not gofmt:
            return 'gofmt не найден: проверка Go пропущена'
        fd, tmp = tempfile.mkstemp(suffix='.go', dir=base_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
            ok, msg = _run_checker([gofmt, '-l', '-e', tmp], timeout=10)
            if not ok:
                raise ValueError(msg)
        finally:
            os.unlink(tmp)
        return 'Синтаксис проверен'

    # Rust
    if ext == '.rs':
        rustc = shutil.which('rustc')
        if not rustc:
            return 'rustc не найден: проверка Rust пропущена'
        fd, tmp = tempfile.mkstemp(suffix='.rs', dir=base_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
            ok, msg = _run_checker(
                [rustc, '--edition', '2021', '--crate-type', 'lib',
                 '--emit', 'metadata', '-o', tmp + '.rmeta', tmp], timeout=20)
            if not ok:
                raise ValueError(msg)
        finally:
            for p in (tmp, tmp + '.rmeta'):
                try: os.unlink(p)
                except OSError: pass
        return 'Синтаксис проверен'

    # Java
    if ext == '.java':
        javac = shutil.which('javac')
        if not javac:
            return 'javac не найден: проверка Java пропущена'
        outdir = tempfile.mkdtemp(dir=base_dir)
        fd, tmp = tempfile.mkstemp(suffix='.java', dir=base_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
            ok, msg = _run_checker([javac, '-d', outdir, tmp], timeout=20)
            if not ok:
                raise ValueError(msg)
        finally:
            try: os.unlink(tmp)
            except OSError: pass
            shutil.rmtree(outdir, ignore_errors=True)
        return 'Синтаксис проверен'

    # C#
    if ext == '.cs':
        dotnet = shutil.which('dotnet')
        if not dotnet:
            return 'dotnet не найден: проверка C# пропущена'
        return 'C# проверяется только через полный dotnet build — пропущено'

    # Ruby
    if ext == '.rb':
        ruby = shutil.which('ruby')
        if not ruby:
            return 'ruby не найден: проверка Ruby пропущена'
        fd, tmp = tempfile.mkstemp(suffix='.rb', dir=base_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
            ok, msg = _run_checker([ruby, '-c', tmp], timeout=10)
            if not ok:
                raise ValueError(msg)
        finally:
            os.unlink(tmp)
        return 'Синтаксис проверен'

    # PHP
    if ext == '.php':
        php = shutil.which('php')
        if not php:
            return 'php не найден: проверка PHP пропущена'
        fd, tmp = tempfile.mkstemp(suffix='.php', dir=base_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
            ok, msg = _run_checker([php, '-l', tmp], timeout=10)
            if not ok:
                raise ValueError(msg)
        finally:
            os.unlink(tmp)
        return 'Синтаксис проверен'

    # JSON/YAML/TOML — базовые проверки без внешних тулчейнов.
    if ext == '.json':
        json.loads(text)
        return 'Синтаксис проверен'
    return 'Проверка для этого формата не настроена'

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

# Регэкспы разрушительных shell-команд (нормализованная строка, без кавычек).
_DESTRUCTIVE_PATTERNS = (
    r'\brm\s+(-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r)\b',   # rm -rf / rm -fr / rm -r -f
    r'\brm\s+(-[a-z]+\s+)+(-[a-z]*r|-[a-z]*f)',
    r'\bdel\s+(/[a-z]+\s+)+',                       # del /f /s /q
    r'\brd\s+/s', r'\brmdir\s+/s',                 # Windows rd/rmdir recursive
    r'\bformat\s+[a-z]:',                           # format C:
    r'\bmkfs(\.[a-z0-9]+)?\b',
    r'\bdd\s+if=',                                  # dd if=... of=...
    r'\btruncate\s+-s\s*0\b',
    r'\bshred\b',
    r'\bfind\b.*?-delete\b',
    r'\bgit\s+clean\s+-[a-z]*[xfd]',                 # git clean -fdx
    r'\bgit\s+reset\s+--hard\b',
    r'\bgit\s+checkout\s+--\s+\.',
    r'\bchmod\s+(-[a-z]+\s+)?0*0\b',
    r'\bshutdown\b', r'\breboot\b', r'\bhalt\b',
    r'\bmkfs\b',
    r':\(\)\s*\{\s*:\|:&\s*\}\s*;\s*:',             # fork bomb
    # PowerShell
    r'\bremove-item\b.*?-recurse',
    r'\bremove-item\b.*?-force',
    r'\bri\b.*?-r',
    r'\brd\b.*?-r',
    r'\bdel\b.*?-r',
    r'\bclear-disk\b', r'\bformat-volume\b',
    r'\binitialize-disk\b', r'\bnew-partition\b',
    r'\bstop-computer\b', r'\brestart-computer\b',
    r'\btakeown\b.*?/f', r'\bicacls\b.*?/reset',
    r'\bnet\s+user\b.*?/delete',
)
_DESTRUCTIVE_RE = __import__('re').compile('|'.join(_DESTRUCTIVE_PATTERNS), __import__('re').IGNORECASE)


def _looks_destructive(cmd):
    """Грубая, но устойчивая к обходам проверка: убираем кавычки и экранирование,
    схлопываем пробелы и ищем разрушительные паттерны. Полноценный sandbox
    это не заменяет, но отсекает очевидные обходы блоклиста."""
    if not isinstance(cmd, str):
        return False
    normalized = cmd.replace('"', '').replace("'", '').replace('\\', ' ')
    normalized = __import__('re').sub(r'\s+', ' ', normalized).strip()
    return bool(_DESTRUCTIVE_RE.search(normalized))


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

def do_terminal(cmd, timeout=300, log_name=None):
    """Запустить команду с живым прогрессом.

    Возвращает либо {'status': 'done', 'rc': ..., 'out': ...}, либо
    {'status': 'idle'|'timeout'|'max_runtime', 'pid': ..., ...} — тогда модель
    может вызвать process_extend(pid, add_seconds) или process_kill(pid).
    """
    import toolkit
    return toolkit.TRACKER.start(
        cmd, base_dir, timeout=timeout,
        max_runtime=7200, idle_timeout=120, log_name=log_name)

def do_run_recipe(name, extra_args=None, timeout_override=None):
    import toolkit
    recipe = toolkit.get_recipe(base_dir, name)
    cmd = recipe['cmd'].strip()
    if extra_args:
        if not isinstance(extra_args, list) or not all(isinstance(a, str) for a in extra_args):
            raise ValueError('extra_args должен быть списком строк')
        cmd = cmd + ' ' + ' '.join(extra_args)
    timeout = timeout_override or recipe.get('timeout', 120)
    if not isinstance(timeout, int) or timeout < 1 or timeout > 7200:
        raise ValueError('timeout должен быть целым 1..7200')
    return do_terminal(cmd, timeout=timeout, log_name='recipe-' + name)

def do_project_profile():
    import toolkit
    return toolkit.project_profile(base_dir)

def do_download(url, dest, sha256=None):
    import toolkit
    return toolkit.download(base_dir, url, dest, sha256=sha256)

def do_self_prompt(name, text, scope='project'):
    import toolkit
    return toolkit.save_self_prompt(base_dir, name, text, scope=scope)

def do_self_prompt_list():
    import toolkit
    return {'prompts': toolkit.list_self_prompts(base_dir)}

def do_self_prompt_read(name):
    import toolkit
    return toolkit.read_self_prompt(base_dir, name)

def do_db_list():
    import toolkit
    return toolkit.db_list(base_dir)

def do_db_schema(path):
    import toolkit
    return toolkit.db_schema(base_dir, path)

def do_db_query(path, sql, params=None):
    import toolkit
    return toolkit.db_query(base_dir, path, sql, params=params)

def do_db_exec(path, sql, params=None, allow_write=False):
    import toolkit
    return toolkit.db_exec(base_dir, path, sql, params=params, allow_write=allow_write)

def do_process_list():
    import toolkit
    with toolkit.TRACKER.lock:
        return {'processes': [toolkit.TRACKER.status(pid) for pid in list(toolkit.TRACKER.items)]}

def do_process_extend(pid, add_seconds=300):
    import toolkit
    return toolkit.TRACKER.extend(pid, add_seconds=add_seconds)

def do_process_kill(pid):
    import toolkit
    return toolkit.TRACKER.kill(pid)

def do_install_request(ecosystem, packages, reason=''):
    import toolkit
    return toolkit.install_request(base_dir, ecosystem, packages, reason=reason)

def do_install_list():
    import toolkit
    return toolkit.install_list(base_dir)

def do_install_approve(request_id):
    import toolkit
    return toolkit.install_approve(base_dir, request_id)

def do_install_reject(request_id, reason=''):
    import toolkit
    return toolkit.install_reject(base_dir, request_id, reason=reason)

def do_worktree_list():
    import toolkit
    return toolkit.worktree_list(base_dir)

def do_worktree_create(name, base_ref='HEAD'):
    import toolkit
    return toolkit.worktree_create(base_dir, name, base_ref)

def do_worktree_remove(name, force=False):
    import toolkit
    return toolkit.worktree_remove(base_dir, name, force=force)

def do_skill_create(name, description, instructions):
    import toolkit
    return toolkit.skill_create(base_dir, name, description, instructions)

def do_skill_list():
    import toolkit
    return toolkit.skill_list(base_dir)

def do_skill_read(name):
    import toolkit
    return toolkit.skill_read(base_dir, name)

def do_skill_delete(name):
    import toolkit
    return toolkit.skill_delete(base_dir, name, allow_write=True)

def do_db_schema_external(kind, dsn):
    import toolkit
    return toolkit.db_schema_external(kind, dsn)

def do_db_query_external(kind, dsn, sql_or_query, params=None):
    import toolkit
    return toolkit.db_query_external(kind, dsn, sql_or_query, params=params)

def do_review_diff(max_chars=60000):
    """Собрать git diff HEAD (без .repodesk) для ревью моделью."""
    r = subprocess.run(['git', 'diff', '--no-ext-diff', 'HEAD', '--', '.', ':!.repodesk'],
                       cwd=base_dir, capture_output=True, text=True,
                       encoding='utf-8', errors='replace', timeout=20)
    diff = r.stdout or ''
    files = []
    for line in diff.splitlines():
        if line.startswith('diff --git '):
            parts = line.split(' ')
            if len(parts) >= 4:
                files.append(parts[3][2:] if parts[3].startswith('b/') else parts[3])
    return {
        'diff': diff[:max_chars],
        'files': files,
        'files_count': len(files),
        'truncated': len(diff) > max_chars,
        'rc': r.returncode,
        'note': (r.stderr or '')[:2000],
        'hint': 'Прочитай diff и верни ревью: баги, регрессии, проблемы безопасности, стиль, что улучшить. Ссылайся на пути и строки.' if diff else 'Нет изменений относительно HEAD — ревьюить нечего.',
    }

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

def do_read_many(paths=None, include=None, max_total_chars=500000, max_files=120):
    # include — glob-паттерн (например 'src/**/*.ts'), чтобы прочитать все
    # подходящие файлы одним вызовом без перечисления путей.
    if include and not paths:
        import glob as _glob
        found = _glob.glob(os.path.join(base_dir, include), recursive=True)
        paths = [os.path.relpath(p, base_dir) for p in found if os.path.isfile(p)]
    if not isinstance(paths, list) or not paths:
        raise ValueError('paths должен быть непустым списком (или задайте include)')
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
                            '(до 500000) или разбей файлы на несколько вызовов.')
    return response

def do_write_many(files, atomic=True):
    if not isinstance(files, list) or not files:
        raise ValueError('files должен быть непустым списком {path, text}')
    if len(files) > 120:
        raise ValueError('За один вызов до 120 файлов')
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

def _do_search_rg(query, path, target_dir):
    """Быстрый поиск через ripgrep --json. Возвращает None, если rg не сработал
    (тогда do_search использует Python-обход)."""
    rg = shutil.which('rg')
    if not rg:
        return None
    cmd = [rg, '--json', '--max-count', '50', '-i', '-F', '--', query]
    if os.path.isdir(target_dir):
        cmd.append('.')
    else:
        cmd.append(os.path.basename(target_dir))
    try:
        r = subprocess.run(cmd, cwd=(target_dir if os.path.isdir(target_dir) else os.path.dirname(target_dir)),
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode not in (0, 1):
        return None
    base_for_rel = base_dir
    results = []
    for line in (r.stdout or '').splitlines():
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get('type') != 'match':
            continue
        data = obj.get('data') or {}
        p = (data.get('path') or {}).get('text') or ''
        ln = data.get('line_number')
        txt = ((data.get('lines') or {}).get('text') or '').rstrip('\n')
        try:
            rel = os.path.relpath(os.path.join(target_dir, p) if os.path.isdir(target_dir) else p, base_for_rel)
        except Exception:
            rel = p
        results.append(f"{rel}:{ln}: {txt.strip()[:200]}")
        if len(results) >= 50:
            break
    if not results:
        return {'matches': 'Ничего не найдено.'}
    suffix = '\n... (еще много совпадений)' if len(results) >= 50 else ''
    return {'matches': '\n'.join(results) + suffix}

def do_search(query, path=""):
    if not inside_base(path):
        raise ValueError("вне папки")
    
    results = []
    target_dir = os.path.join(base_dir, path)
    
    if not isinstance(query, str) or not query.strip():
        raise ValueError('Нужен непустой поисковый запрос')
    if not os.path.exists(target_dir):
        raise ValueError('Путь не найден')
    # Если есть ripgrep — используем его (в разы быстрее на больших репозиториях).
    rg_result = _do_search_rg(query, path, target_dir)
    if rg_result is not None:
        return rg_result
    entries = [(os.path.dirname(target_dir), [], [os.path.basename(target_dir)])] if os.path.isfile(target_dir) else project_walk(target_dir)
    for root, dirs, files in entries:
        # project_walk уже отфильтровал IGNORED_DIRS и симлинки, но дополнительно
        # убираем скрытые папки и стандартный мусор, если обход пришёл из файла.
        dirs[:] = [d for d in dirs if not d.startswith('.') and d not in IGNORED_DIRS]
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
        "name": "ask_project",
        "description": "Задать 3–7 уточняющих вопросов о проекте одним сообщением. Использовать перед крупной работой (новая архитектура, >5 файлов, незнакомый стек). Не использовать для того, что можно узнать из repo_map/read_many.",
        "parameters": {"type": "object", "properties": {
            "questions": {"type": "array", "items": {"type": "object", "properties": {
                "text": {"type": "string", "description": "Текст вопроса"},
                "options": {"type": "array", "items": {"type": "string"}, "description": "Варианты ответа (необязательно)"},
                "why": {"type": "string", "description": "Зачем нужен ответ (необязательно)"}
            }, "required": ["text"]}, "description": "1–7 вопросов"}
        }, "required": ["questions"]}}},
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
        "description": "Пакетное чтение до 120 файлов одним вызовом. ГЛАВНЫЙ инструмент загрузки контекста: используй вместо многократного read. Можно передать paths (список) ИЛИ include (glob-паттерн, например 'src/**/*.ts').",
        "parameters": {"type": "object", "properties": {
            "paths": {"type": "array", "items": {"type": "string"}, "description": "Список относительных путей"},
            "include": {"type": "string", "description": "Glob-паттерн относительно корня проекта, напр. 'src/**/*.ts'. Используется, если paths не задан."},
            "max_total_chars": {"type": "integer", "description": "Максимум суммарно символов, по умолчанию 500000"}
        }, "required": []}}},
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
        "description": "Записать сразу до 120 файлов одним вызовом (автоматически создаётся общий checkpoint). ГЛАВНЫЙ инструмент пакетной записи: используй вместо десятков write.",
        "parameters": {"type": "object", "properties": {
            "files": {"type": "array", "items": {"type": "object", "properties": {
                "path": {"type": "string"},
                "text": {"type": "string"}
            }, "required": ["path", "text"]}},
            "atomic": {"type": "boolean", "description": "true=всё или ничего (по умолчанию), false=пиши что можешь"}
        }, "required": ["files"]}}},
    {"type": "function", "function": {
        "name": "project_profile",
        "description": "Детерминированный обзор проекта: языки, манифесты, тест-раннеры, линтеры, entry points, CI, env-файлы, БД-файлы, ноутбуки, рецепты. Не выполняет код и не ходит в сеть. Вызывай ОДИН раз в начале, чтобы понять с чем работаешь.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "review_diff",
        "description": "Собрать git diff HEAD (без .repodesk) и вернуть его для ревью. Прочитай diff и выдай структурированное ревью: баги, регрессии, безопасность, стиль, что улучшить. Ссылайся на пути и строки.",
        "parameters": {"type": "object", "properties": {
            "max_chars": {"type": "integer", "description": "Лимит символов diff, по умолчанию 60000"}
        }}}},
    {"type": "function", "function": {
        "name": "skill_create",
        "description": "Создать Skill: папку .repodesk/skills/<name>/SKILL.md с описанием и инструкцией. Активные Skills подмешиваются в system prompt следующих запросов.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"},
            "description": {"type": "string", "description": "Краткое описание (для списка)"},
            "instructions": {"type": "string", "description": "Полная инструкция, до 30000 символов"}
        }, "required": ["name", "description", "instructions"]}}},
    {"type": "function", "function": {
        "name": "skill_list",
        "description": "Список Skills в проекте.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "worktree_list",
        "description": "Список git worktrees (изолированные копии для экспериментов).",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "worktree_create",
        "description": "Создать изолированный git worktree в .repodesk/worktrees/<name> на ветке repodesk/<name> от base_ref. Для рискованных экспериментов без поломки основной ветки.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"},
            "base_ref": {"type": "string", "description": "Ветка/коммит, по умолчанию HEAD"}
        }, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "worktree_remove",
        "description": "Удалить worktree по имени. force=true — принудительно.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"},
            "force": {"type": "boolean"}
        }, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "skill_read",
        "description": "Прочитать SKILL.md по имени.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "run_recipe",
        "description": "Запустить именованную команду из .repodesk/recipes.json (test/lint/build/...). Предпочтительнее прямого terminal: единый таймаут, whitelist, лог.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Имя рецепта"},
            "extra_args": {"type": "array", "items": {"type": "string"}, "description": "Доп. аргументы к команде"},
            "timeout_override": {"type": "integer", "description": "Переопределить таймаут рецепта (1..7200)"}
        }, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "process_list",
        "description": "Показать процессы, запущенные через terminal/run_recipe, со статусом idle/elapsed/max_runtime.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "process_extend",
        "description": "Продлить таймаут живого процесса (после idle/timeout от terminal). Жёсткий потолок 7200 с, выше — только с подтверждением человека.",
        "parameters": {"type": "object", "properties": {
            "pid": {"type": "integer"},
            "add_seconds": {"type": "integer", "description": "Сколько добавить (по умолчанию 300)"}
        }, "required": ["pid"]}}},
    {"type": "function", "function": {
        "name": "process_kill",
        "description": "Убить живой процесс по pid.",
        "parameters": {"type": "object", "properties": {"pid": {"type": "integer"}}, "required": ["pid"]}}},
    {"type": "function", "function": {
        "name": "download",
        "description": "Скачать файл по https в проект. Логируется в .repodesk/downloads.log. Без авто-pip, без git clone.",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "Только https"},
            "dest": {"type": "string", "description": "Относительный путь внутри проекта"},
            "sha256": {"type": "string", "description": "Проверить sha256 после скачивания"}
        }, "required": ["url", "dest"]}}},
    {"type": "function", "function": {
        "name": "self_prompt",
        "description": "Сохранить свой рабочий промпт под конкретную разработку в .repodesk/prompts/<name>.md. Он подмешивается в system prompt следующих запросов.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"},
            "text": {"type": "string"},
            "scope": {"type": "string", "enum": ["project", "goal"]}
        }, "required": ["name", "text"]}}},
    {"type": "function", "function": {
        "name": "self_prompt_list",
        "description": "Список сохранённых промптов.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "self_prompt_read",
        "description": "Прочитать сохранённый промпт по имени.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "db_list",
        "description": "Найти SQLite-файлы в проекте.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "db_schema",
        "description": "Схема SQLite: таблицы, индексы, views, триггеры, колонки.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "db_query",
        "description": "SELECT/PRAGMA/EXPLAIN/WITH по SQLite, read-only, до 200 строк.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "sql": {"type": "string"},
            "params": {"type": "array", "items": {}}
        }, "required": ["path", "sql"]}}},
    {"type": "function", "function": {
        "name": "db_exec",
        "description": "Запись в SQLite (INSERT/UPDATE/DELETE/DDL). Только с правом записи.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "sql": {"type": "string"},
            "params": {"type": "array", "items": {}}
        }, "required": ["path", "sql"]}}},
    {"type": "function", "function": {
        "name": "install_package",
        "description": "Запросить установку пакетов (pip/npm/yarn/pnpm/cargo/go). Установка НЕ запускается: создаётся заявка pending, человек подтверждает в UI.",
        "parameters": {"type": "object", "properties": {
            "ecosystem": {"type": "string", "enum": ["pip", "npm", "yarn", "pnpm", "cargo", "go"]},
            "packages": {"type": "array", "items": {"type": "string"}, "description": "1..20 имён"},
            "reason": {"type": "string", "description": "Зачем нужен пакет"}
        }, "required": ["ecosystem", "packages"]}}},
    {"type": "function", "function": {
        "name": "install_list",
        "description": "Список заявок на установку и их статусов.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "db_schema_external",
        "description": "Схема внешней БД: PostgreSQL/MySQL (SQL) или MongoDB (коллекции). Только если драйвер (psycopg2/PyMySQL/pymongo) уже установлен.",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["postgres", "mysql", "mongo"]},
            "dsn": {"type": "string", "description": "postgres://user:pass@host/db, mysql://..., mongodb://..."}
        }, "required": ["kind", "dsn"]}}},
    {"type": "function", "function": {
        "name": "db_query_external",
        "description": "Read-only запрос к внешней БД. Для postgres/mysql — SELECT/WITH/EXPLAIN; для mongo — JSON {collection, filter, limit}.",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["postgres", "mysql", "mongo"]},
            "dsn": {"type": "string"},
            "sql_or_query": {"type": "string"},
            "params": {"type": "array", "items": {}}
        }, "required": ["kind", "dsn", "sql_or_query"]}}},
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

class _Cancelled(Exception):
    """Пользователь запросил паузу/стоп — прерываем текущий запрос."""


# Активные HTTP-ответы LLM: при отмене закрываем их из другого потока,
# чтобы разблокировать чтение SSE, которое ждёт следующий чанк.
_ACTIVE_STREAMS = set()
_ACTIVE_STREAMS_LOCK = threading.Lock()


def _cancel_active_streams():
    with _ACTIVE_STREAMS_LOCK:
        for resp in list(_ACTIVE_STREAMS):
            try:
                resp.close()
            except Exception:
                pass
        _ACTIVE_STREAMS.clear()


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

def _llm_stream_chat(payload, on_text=None, timeout=120, cancel_event=None):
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
            with _ACTIVE_STREAMS_LOCK:
                _ACTIVE_STREAMS.add(r)
            ctype = (r.headers.get('Content-Type') or '').lower()
            if 'text/html' in ctype:
                raw = r.read(500)
                raise ValueError('LLM вернул HTML вместо SSE (WAF). ' + repr(raw[:200]))
            for raw_line in r:
                if cancel_event is not None and cancel_event.is_set():
                    raise _Cancelled('Запрос прерван пользователем')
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
    except _Cancelled:
        raise
    except (ValueError, OSError) as e:
        # Закрытие сокета из другого потока даёт ValueError/OSError —
        # трактуем это как отмену, если она запрошена.
        if cancel_event is not None and cancel_event.is_set():
            raise _Cancelled('Запрос прерван пользователем')
        if isinstance(e, urllib.error.HTTPError):
            raw = e.read().decode('utf-8', errors='replace')
            raise ValueError(_describe_llm_error(e.code, raw))
        if isinstance(e, urllib.error.URLError):
            raise ValueError(f"LLM недоступен: {getattr(e, 'reason', e)}")
        raise
    finally:
        with _ACTIVE_STREAMS_LOCK:
            _ACTIVE_STREAMS.discard(locals().get('r'))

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
    "0. Если нужен быстрый обзор стека/тестов/линтеров/БД/CI — один вызов `project_profile`. Не читай 50 файлов ради этого.\n"
    "1. В ПЕРВУЮ ОЧЕРЕДЬ вызывай инструмент `repo_map`, чтобы получить компактную карту классов, функций, сигнатур и импортов всего репозитория за один шаг.\n"
    "2. Если нужно увидеть не-кодовые файлы или убедиться, что папка пуста, используй `scan`. Если проект пуст (empty=true), сразу переходи к созданию файлов.\n"
    "3. Для поиска конкретных строк используй `search`, для чтения нескольких связанных модулей — `read_many`, для больших файлов — `read` с диапазоном строк (`start_line`, `end_line`).\n\n"
    "ПРАВИЛО ИЗМЕНЕНИЙ И БЕЗОПАСНОСТИ (CHECKPOINTS):\n"
    "- Используй `edit` для точечных правок в существующих файлах, `write` — для создания или полной перезаписи файла, `write_many` — для пакетной записи нескольких файлов.\n"
    "- Перед каждой мутацией автоматически создаётся checkpoint. Если правка оказалась неудачной или сломала тесты, используй `checkpoint_list` и `checkpoint_restore` для быстрого отката.\n"
    "- После изменений проверяй код через `terminal` (запуск тестов, линтера, сборки) или `read`.\n\n"
    "=== РЕЖИМ ЦЕЛИ (GOAL) ===\n"
    "1. ПЛАНИРУЙ ГЛОБАЛЬНО: разбей задачу на подшаги, охватывая всю задачу сразу, а не по одному файлу.\n"
    "2. ДЕЙСТВУЙ ПАКЕТНО: один вызов `repo_map` → один `read_many` (до 40 файлов за раз) → один `write_many` (до 60 файлов за раз). Не делай 10 отдельных `read`/`write`, если можно сделать 1 `read_many`/`write_many`.\n"
    "3. ПРОВЕРЯЙ И ИСПРАВЛЯЙ: если тесты/проверки падают — чини или откатывайся через checkpoint и пробуй снова.\n"
    "4. СПРАШИВАЙ ПРО ПРОЕКТ: перед крупной работой (>5 файлов, новая архитектура, незнакомый стек) задай 3–7 уточняющих вопросов ОДНИМ сообщением в виде нумерованного списка с вариантами ответа. Пример: '1) Стек: a) React b) Vue c) …'. Не задавай вопросы, ответ на которые уже есть в `repo_map`/`read_many`.\n"
    "5. НЕ ЗАВЕРШАЙ ТЕКСТОМ: если задача не закончена, а ты написал только текст — это 'жду продолжения'. Пользователь нажмёт 'Продолжай', и ты продолжишь с того же места, не начиная заново.\n\n"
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

def llm_call(messages, allow_write, allow_exec, controller=None, on_text=None, stream_sink=None, auto_continue=False):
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
        existing = {t['function']['name'] for t in tools}
        tools += [t for t in GOAL_TOOLS if t['function']['name'] not in existing]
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

        # Подмешиваем сохранённые self_prompt'ы (если есть).
        extra_prompt = ''
        try:
            import toolkit as _tk
            names = _tk.list_self_prompts(base_dir)
            if names:
                parts = []
                for _n in names[:5]:
                    try:
                        parts.append('## ' + _n + '\n' + _tk.read_self_prompt(base_dir, _n)['text'])
                    except Exception:
                        pass
                if parts:
                    extra_prompt = '\n\n=== СОХРАНЁННЫЕ РАБОЧИЕ ПРОМПТЫ ===\n' + '\n\n'.join(parts)
            skills_text = _tk.all_skills_text(base_dir)
            if skills_text:
                extra_prompt += '\n\n=== SKILLS (активные) ===\n' + skills_text
        except Exception:
            pass
        payload = {
            "model": LLM_MODEL,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT + (controller.system_prompt() if controller else '') + extra_prompt}]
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
                resp = _llm_stream_chat(payload, on_text=_sink_chunk, timeout=120,
                                        cancel_event=(controller.cancel_event if controller else None))
            except _Cancelled:
                raise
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
        finish_reason = msg.get('finish_reason')
        if calls:
            print(f"мост: модель запросила инструменты: {[c['function']['name'] for c in calls]}")
        if not calls:
            answer = msg.get('content') or ''
            if not controller:
                # Автопродолжение в обычном чате:
                # 1) если модель упёрлась в max_tokens (finish_reason == 'length'),
                #    продолжаем всегда — иначе текст обрывается посреди шага;
                # 2) если пользователь включил тумблер, продолжаем при непустом ответе,
                #    кроме случая, когда модель явно закончила (короткий финальный
                #    ответ без длинного перечисления шагов).
                truncated = (finish_reason == 'length')
                want_more = auto_continue and answer and len(answer) >= 200
                if truncated or want_more:
                    messages.append({'role': 'assistant', 'content': answer[:10000]})
                    messages.append({'role': 'user', 'content': 'Продолжай с того же места. Не начинай заново.'})
                    if stream_sink is not None:
                        try: stream_sink.begin_segment('text')
                        except Exception: pass
                    continue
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
            if controller:
                controller.attention('Одинаковый набор инструментов повторился 3 раза. Прогресс сохранён; измените запрос или продолжите с другого шага.')
                return controller.state['phase']
            repeat_hint = ' (Примечание: одинаковый вызов повторился 3 раза — если результат уже получен, перейди к следующему шагу или измени аргументы.)'

        assistant_msg = {"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls}
        if tsid:
            assistant_msg['tool_state_id'] = tsid
        messages.append(assistant_msg)
        if controller:
            controller.checkpoint(messages)
        for c in calls:
            # Пользователь мог нажать «Стоп» между tool_calls одного ответа модели.
            if controller and controller.should_stop():
                raise _Cancelled('Задача остановлена пользователем')
            fn = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except Exception:
                args = {}
            if stream_sink is not None:
                try: stream_sink.tool_call(fn, args)
                except Exception: pass
                if hasattr(stream_sink, 'tool_start'):
                    try: stream_sink.tool_start(fn, args)
                    except Exception: pass
            try:
                if controller and not controller.tool_allowed():
                    raise ValueError('Действие не выполнено: задача остановлена или на паузе')
                if fn not in {t['function']['name'] for t in tools}:
                    raise ValueError('Инструмент недоступен с текущими разрешениями')
                if controller:
                    # DSN внешних БД может содержать пароль — маскируем в логе.
                    detail = args.get('path', args.get('cmd', args.get('checkpoint_id', '')))
                    if 'dsn' in args:
                        try:
                            import toolkit as _tk
                            detail = _tk._mask_dsn(args['dsn'])
                        except Exception:
                            detail = '***'
                    controller.event(f"Выполняется {fn}: {str(detail)[:200]}")
                elif stream_sink is not None and hasattr(stream_sink, 'status'):
                    try:
                        detail = args.get('path') or args.get('cmd') or args.get('query') or ''
                        stream_sink.status(f"Выполняется {fn}{': ' + str(detail)[:120] if detail else ''}…")
                    except Exception:
                        pass
                if fn in ('plan_update', 'goal_complete') and controller:
                    result = controller.tool(fn, args)
                elif fn == "repo_map":
                    result = do_repo_map(args.get("max_chars", 120000))
                elif fn == "scan":
                    result = do_scan()
                elif fn == "info":
                    result = do_info()
                elif fn == "review_diff":
                    result = do_review_diff(args.get("max_chars", 60000))
                elif fn == "project_profile":
                    result = do_project_profile()
                elif fn == "run_recipe":
                    if not allow_exec:
                        raise ValueError("команды запрещены (включи 'Разрешить изменения')")
                    result = do_run_recipe(args.get("name"), args.get("extra_args"), args.get("timeout_override"))
                elif fn == "process_list":
                    result = do_process_list()
                elif fn == "process_extend":
                    result = do_process_extend(args["pid"], args.get("add_seconds", 300))
                elif fn == "process_kill":
                    result = do_process_kill(args["pid"])
                elif fn == "download":
                    if not allow_write:
                        raise ValueError("скачивание запрещено (включи 'Разрешить изменения')")
                    result = do_download(args["url"], args["dest"], args.get("sha256"))
                elif fn == "self_prompt":
                    if not allow_write:
                        raise ValueError("сохранение промпта запрещено (включи 'Разрешить изменения')")
                    result = do_self_prompt(args["name"], args["text"], args.get("scope", "project"))
                elif fn == "self_prompt_list":
                    result = do_self_prompt_list()
                elif fn == "self_prompt_read":
                    result = do_self_prompt_read(args["name"])
                elif fn == "db_list":
                    result = do_db_list()
                elif fn == "db_schema":
                    result = do_db_schema(args["path"])
                elif fn == "db_query":
                    result = do_db_query(args["path"], args["sql"], args.get("params"))
                elif fn == "db_exec":
                    if not allow_write:
                        raise ValueError("запись в БД запрещена (включи 'Разрешить изменения')")
                    result = do_db_exec(args["path"], args["sql"], args.get("params"), allow_write=True)
                elif fn == "install_package":
                    if not allow_exec:
                        raise ValueError("установка пакетов запрещена (включи 'Разрешить изменения')")
                    result = do_install_request(args["ecosystem"], args["packages"], args.get("reason", ""))
                elif fn == "install_list":
                    result = do_install_list()
                elif fn == "worktree_list":
                    result = do_worktree_list()
                elif fn == "worktree_create":
                    if not allow_write:
                        raise ValueError("создание worktree запрещено (включи 'Разрешить изменения')")
                    result = do_worktree_create(args["name"], args.get("base_ref", "HEAD"))
                elif fn == "worktree_remove":
                    if not allow_write:
                        raise ValueError("удаление worktree запрещено (включи 'Разрешить изменения')")
                    result = do_worktree_remove(args["name"], bool(args.get("force", False)))
                elif fn == "skill_create":
                    if not allow_write:
                        raise ValueError("создание skill запрещено (включи 'Разрешить изменения')")
                    result = do_skill_create(args["name"], args["description"], args["instructions"])
                elif fn == "skill_list":
                    result = do_skill_list()
                elif fn == "skill_read":
                    result = do_skill_read(args["name"])
                elif fn == "db_schema_external":
                    result = do_db_schema_external(args["kind"], args["dsn"])
                elif fn == "db_query_external":
                    result = do_db_query_external(args["kind"], args["dsn"], args["sql_or_query"], args.get("params"))
                elif fn == "ask_project":
                    qs = args.get("questions") or []
                    if not isinstance(qs, list) or not 1 <= len(qs) <= 7:
                        raise ValueError('Нужно 1–7 вопросов в questions')
                    normalized = []
                    for q in qs:
                        if not isinstance(q, dict) or not isinstance(q.get('text'), str) or not q['text'].strip():
                            raise ValueError('У каждого вопроса должен быть непустой text')
                        item = {'text': q['text'].strip()[:1000]}
                        if isinstance(q.get('options'), list):
                            item['options'] = [str(o)[:300] for o in q['options'][:10]]
                        if isinstance(q.get('why'), str):
                            item['why'] = q['why'][:500]
                        normalized.append(item)
                    if controller:
                        controller.ask(normalized)
                    result = {'ok': True, 'asked': len(normalized), 'questions': normalized}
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
                    result = do_read_many(
                        args.get("paths"),
                        args.get("include"),
                        args.get("max_total_chars", 500000),
                    )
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
            if stream_sink is not None and hasattr(stream_sink, 'tool_end'):
                try:
                    ok = not (isinstance(result, dict) and result.get('error'))
                    preview = ''
                    if isinstance(result, dict):
                        preview = str(result.get('error') or result.get('stdout') or result.get('output') or result.get('summary') or '')[:200]
                    stream_sink.tool_end(fn, bool(ok), preview)
                except Exception:
                    pass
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
GOALS = GoalManager(lambda: base_dir, llm_call, on_cancel=_cancel_active_streams)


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
        # «Продолжай» для последнего ответа ассистента: SSE-ответ.
        if method == 'chat_continue':
            self._handle_chat_continue(req.get('params', {}))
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

            elif method == 'review_diff':
                res = {'ok': True, **do_review_diff(params.get('max_chars', 60000))}
            elif method == 'skill_create':
                res = {'ok': True, **do_skill_create(params['name'], params['description'], params['instructions'])}
            elif method == 'skill_list':
                res = {'ok': True, **do_skill_list()}
            elif method == 'skill_read':
                res = {'ok': True, **do_skill_read(params['name'])}
            elif method == 'skill_delete':
                res = {'ok': True, **do_skill_delete(params['name'])}
            elif method == 'worktree_list':
                res = {'ok': True, **do_worktree_list()}
            elif method == 'worktree_create':
                res = {'ok': True, **do_worktree_create(params['name'], params.get('base_ref', 'HEAD'))}
            elif method == 'worktree_remove':
                res = {'ok': True, **do_worktree_remove(params['name'], bool(params.get('force', False)))}
            elif method == 'project_profile':
                res = {'ok': True, **do_project_profile()}
            elif method == 'run_recipe':
                res = {'ok': True, **do_run_recipe(params['name'], params.get('extra_args'), params.get('timeout_override'))}
            elif method == 'process_list':
                res = {'ok': True, **do_process_list()}
            elif method == 'process_extend':
                res = {'ok': True, **do_process_extend(params['pid'], params.get('add_seconds', 300))}
            elif method == 'process_kill':
                res = {'ok': True, **do_process_kill(params['pid'])}
            elif method == 'download':
                res = {'ok': True, **do_download(params['url'], params['dest'], params.get('sha256'))}
            elif method == 'self_prompt':
                res = {'ok': True, **do_self_prompt(params['name'], params['text'], params.get('scope', 'project'))}
            elif method == 'self_prompt_list':
                res = {'ok': True, **do_self_prompt_list()}
            elif method == 'self_prompt_read':
                res = {'ok': True, **do_self_prompt_read(params['name'])}
            elif method == 'db_list':
                res = {'ok': True, **do_db_list()}
            elif method == 'db_schema':
                res = {'ok': True, **do_db_schema(params['path'])}
            elif method == 'db_query':
                res = {'ok': True, **do_db_query(params['path'], params['sql'], params.get('params'))}
            elif method == 'db_exec':
                res = {'ok': True, **do_db_exec(params['path'], params['sql'], params.get('params'), allow_write=bool(params.get('allow_write')))}
            elif method == 'install_request':
                res = {'ok': True, **do_install_request(params['ecosystem'], params['packages'], params.get('reason', ''))}
            elif method == 'install_list':
                res = {'ok': True, **do_install_list()}
            elif method == 'install_approve':
                res = {'ok': True, **do_install_approve(int(params['request_id']))}
            elif method == 'install_reject':
                res = {'ok': True, **do_install_reject(int(params['request_id']), params.get('reason', ''))}
            elif method == 'db_schema_external':
                res = {'ok': True, **do_db_schema_external(params['kind'], params['dsn'])}
            elif method == 'db_query_external':
                res = {'ok': True, **do_db_query_external(params['kind'], params['dsn'], params['sql_or_query'], params.get('params'))}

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
                    restored = []
                    for m in (sess.get("messages") or []):
                        if not isinstance(m, dict):
                            continue
                        role = m.get("role")
                        if role == "tool":
                            item = {"role": "tool",
                                    "tool_call_id": m.get("tool_call_id"),
                                    "content": m.get("content") or ""}
                            # tool без tool_call_id бесполезен для LLM — пропускаем.
                            if item["tool_call_id"]:
                                restored.append(item)
                            continue
                        if role not in ("user", "assistant", "system"):
                            continue
                        item = {"role": role, "content": m.get("content") or ""}
                        if role == "assistant" and m.get("tool_calls"):
                            item["tool_calls"] = m["tool_calls"]
                        restored.append(item)
                    # Убираем осиротевшие tool_calls: assistant с tool_calls обязан
                    # иметь ответ tool на каждый id, иначе следующий запрос к LLM упадёт.
                    answered = {m["tool_call_id"] for m in restored if m.get("role") == "tool"}
                    cleaned = []
                    for m in restored:
                        if m.get("role") == "assistant" and m.get("tool_calls"):
                            calls = [c for c in m["tool_calls"] if c.get("id") in answered]
                            if not calls:
                                # Нет ни одного ответа — оставляем только текст.
                                text = (m.get("content") or "").strip()
                                if text:
                                    cleaned.append({"role": "assistant", "content": text})
                                continue
                            m = {**m, "tool_calls": calls}
                        cleaned.append(m)
                    HISTORY[:] = cleaned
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
                if _looks_destructive(cmd) and not params.get("confirm"):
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

            elif method == "chat_cancel":
                # Прерываем активный запрос обычного чата: закрываем HTTP-ответ
                # LLM, чтение SSE разблокируется и завершится ошибкой/отменой.
                _cancel_active_streams()
                res = {"ok": True}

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
        auto_continue = bool(params.get('auto_continue'))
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
                    def tool_start(self, name, args):
                        handler._sse_send('tool_start', {'name': name, 'arguments': args})
                    def tool_end(self, name, ok, preview):
                        handler._sse_send('tool_end', {'name': name, 'ok': ok, 'preview': preview})
                    def status(self, text):
                        handler._sse_send('status', {'text': text})
                sink = _SSESink()
                answer = llm_call(HISTORY, allow, allow, stream_sink=sink, auto_continue=auto_continue)
                HISTORY.append({'role': 'assistant', 'content': answer})
                trim_history(HISTORY)
                self._sse_send('done', {'answer': answer})
            except Exception as exc:
                self._sse_send('error', str(exc))

    def _handle_chat_continue(self, params):
        """Продолжить последний ответ ассистента без нового user-сообщения.

        В отличие от chat_stream, пользователь не вводит текст — мы
        инжектим в историю пару assistant + user('Продолжай'), чтобы модель
        продолжила с того же места, а не начинала заново. Используется
        кнопкой «Продолжай» под сообщением ассистента.
        """
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()

        allow = bool(params.get('allow_write')) and bool(params.get('allow_exec'))
        auto_continue = bool(params.get('auto_continue', True))
        with CHAT_LOCK:
            # Найти последний ответ ассистента и убедиться, что после него нет
            # user-сообщения (иначе это была бы обычная отправка).
            last_assistant_idx = None
            for i in range(len(HISTORY) - 1, -1, -1):
                if HISTORY[i].get('role') == 'assistant':
                    last_assistant_idx = i
                    break
            if last_assistant_idx is None:
                self._sse_send('error', 'Нет предыдущего ответа ассистента — нечего продолжать')
                return
            if any(m.get('role') == 'user' for m in HISTORY[last_assistant_idx + 1:]):
                self._sse_send('error', 'После последнего ответа уже есть сообщение пользователя')
                return
            HISTORY.append({'role': 'user', 'content': 'Продолжай с того же места. Не начинай заново.'})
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
                    def tool_start(self, name, args):
                        handler._sse_send('tool_start', {'name': name, 'arguments': args})
                    def tool_end(self, name, ok, preview):
                        handler._sse_send('tool_end', {'name': name, 'ok': ok, 'preview': preview})
                    def status(self, text):
                        handler._sse_send('status', {'text': text})
                sink = _SSESink()
                answer = llm_call(HISTORY, allow, allow, stream_sink=sink, auto_continue=auto_continue)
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

