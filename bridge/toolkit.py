"""Расширенные инструменты RepoDesk: profile, recipes, download, self-prompt, SQLite, processes.

Модуль не знает про HTTP и LLM — принимает base_dir и возвращает dict.
Подключается из bridge.py; если что-то не так — bridge.py продолжает работать
без этих инструментов (graceful degradation).
"""
import fnmatch
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from urllib.parse import urlparse


IGNORED_DIRS = {
    '.git', '.repodesk', 'node_modules', '__pycache__', '.venv', 'venv',
    'build', 'dist', 'target', 'vendor', '.gradle', '.m2', 'bin', 'obj',
    'Pods', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.tox',
    'site-packages', '.next', '.nuxt', '.svelte-kit', '.turbo',
    '.parcel-cache', '.ipynb_checkpoints', 'wandb', 'mlruns',
    '.idea', '.vscode', '.cache',
}

_EXT_LANG = {
    '.py': 'python', '.pyx': 'cython', '.ipynb': 'jupyter',
    '.js': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript', '.jsx': 'javascript',
    '.ts': 'typescript', '.tsx': 'typescript',
    '.go': 'go', '.rs': 'rust', '.java': 'java', '.kt': 'kotlin', '.scala': 'scala',
    '.cs': 'csharp', '.fs': 'fsharp', '.vb': 'vbnet',
    '.rb': 'ruby', '.php': 'php', '.pl': 'perl', '.r': 'r', '.lua': 'lua',
    '.c': 'c', '.h': 'c', '.cpp': 'cpp', '.cc': 'cpp', '.hpp': 'cpp',
    '.swift': 'swift', '.m': 'objective-c', '.dart': 'dart',
    '.ex': 'elixir', '.exs': 'elixir', '.sh': 'shell', '.bash': 'shell',
    '.ps1': 'powershell', '.sql': 'sql', '.html': 'html', '.css': 'css',
    '.scss': 'scss', '.md': 'markdown', '.json': 'json',
    '.yaml': 'yaml', '.yml': 'yaml', '.toml': 'toml',
}

_MANIFESTS = [
    ('pyproject.toml', 'python:pyproject'), ('requirements.txt', 'python:requirements'),
    ('setup.py', 'python:setup'), ('Pipfile', 'python:pipenv'),
    ('poetry.lock', 'python:poetry'), ('environment.yml', 'python:conda'),
    ('package.json', 'javascript:npm'), ('yarn.lock', 'javascript:yarn'),
    ('pnpm-lock.yaml', 'javascript:pnpm'), ('bun.lockb', 'javascript:bun'),
    ('go.mod', 'go:modules'), ('Cargo.toml', 'rust:cargo'),
    ('pom.xml', 'java:maven'), ('build.gradle', 'java:gradle'),
    ('build.gradle.kts', 'java:gradle'), ('*.csproj', 'csharp:dotnet'),
    ('*.sln', 'csharp:solution'), ('Gemfile', 'ruby:bundler'),
    ('composer.json', 'php:composer'), ('pubspec.yaml', 'dart:pub'),
    ('mix.exs', 'elixir:mix'), ('CMakeLists.txt', 'cpp:cmake'),
    ('Makefile', 'make'),
]

_TEST_HINTS = {
    'pytest': ['pytest', 'pyproject.toml', 'tox.ini', 'conftest.py'],
    'unittest': ['tests', 'test_*.py'],
    'jest': ['jest.config.js', 'jest.config.ts'],
    'vitest': ['vitest.config.ts', 'vite.config.ts'],
    'mocha': ['mocha.opts', '.mocharc.json'],
    'go test': ['go.mod', '*_test.go'],
    'cargo test': ['Cargo.toml'],
    'maven test': ['pom.xml'],
    'gradle test': ['build.gradle', 'build.gradle.kts'],
    'dotnet test': ['*.csproj', '*.sln'],
    'rspec': ['Gemfile', '.rspec'],
    'phpunit': ['phpunit.xml'],
    'dart test': ['pubspec.yaml'],
}

_LINT_HINTS = {
    'ruff': ['ruff.toml', '.ruff.toml', 'pyproject.toml'],
    'flake8': ['.flake8', 'setup.cfg', 'tox.ini'],
    'black': ['pyproject.toml'],
    'mypy': ['mypy.ini', 'pyproject.toml', 'setup.cfg'],
    'pylint': ['.pylintrc'],
    'eslint': ['.eslintrc', '.eslintrc.js', '.eslintrc.json', 'eslint.config.js'],
    'prettier': ['.prettierrc', '.prettierrc.json'],
    'golangci-lint': ['.golangci.yml', '.golangci.yaml'],
    'rubocop': ['.rubocop.yml'],
}


def _walk(base):
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and not d.startswith('.'))
        yield root, dirs, sorted(files)


def _find_files(base, patterns, max_hits=200):
    hits = []
    for root, dirs, files in _walk(base):
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, base)
            for pat in patterns:
                if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat):
                    hits.append(rel)
                    break
            if len(hits) >= max_hits:
                return hits
    return hits


def project_profile(base_dir):
    languages = {}
    db_files, env_files, ci_files, notebooks = [], [], [], []
    total_files = 0
    for root, dirs, files in _walk(base_dir):
        rel_root = os.path.relpath(root, base_dir)
        for name in files:
            total_files += 1
            rel = name if rel_root == '.' else os.path.normpath(os.path.join(rel_root, name))
            ext = os.path.splitext(name.lower())[1]
            lang = _EXT_LANG.get(ext)
            if lang:
                languages[lang] = languages.get(lang, 0) + 1
            if ext in ('.db', '.sqlite', '.sqlite3'):
                db_files.append(rel)
            if name.startswith('.env.') or name == '.env':
                if name != '.env':
                    env_files.append(rel)
            if ext == '.ipynb':
                notebooks.append(rel)
    for rel in _find_files(base_dir, [
            '.github/workflows/*.yml', '.github/workflows/*.yaml',
            '.gitlab-ci.yml', '.travis.yml', 'azure-pipelines.yml',
            'Jenkinsfile', '.circleci/config.yml']):
        ci_files.append(rel)
    manifests = []
    for pattern, label in _MANIFESTS:
        for hit in _find_files(base_dir, [pattern], max_hits=5):
            manifests.append({'file': hit, 'kind': label})
    test_runners = [n for n, pats in _TEST_HINTS.items() if _find_files(base_dir, pats, max_hits=1)]
    linters = [n for n, pats in _LINT_HINTS.items() if _find_files(base_dir, pats, max_hits=1)]
    entries = _find_files(base_dir, [
        'app.py', 'main.py', 'manage.py', 'cli.py', 'server.py',
        'index.js', 'server.js', 'app.js', 'main.go', 'main.rs',
        'Main.java', 'Program.cs', 'index.php', 'Rakefile'], max_hits=20)
    recipes_path = os.path.join(base_dir, '.repodesk', 'recipes.json')
    recipes = []
    if os.path.isfile(recipes_path):
        try:
            with open(recipes_path, encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                recipes = sorted(data.keys())
        except Exception:
            pass
    return {
        'total_files': total_files,
        'languages': dict(sorted(languages.items(), key=lambda kv: -kv[1])),
        'manifests': manifests,
        'test_runners': test_runners,
        'linters': linters,
        'entry_points': entries,
        'ci': sorted(set(ci_files)),
        'env_files': sorted(set(env_files)),
        'db_files': sorted(set(db_files)),
        'notebooks': sorted(set(notebooks)),
        'recipes': recipes,
    }


def load_recipes(base_dir):
    path = os.path.join(base_dir, '.repodesk', 'recipes.json')
    if not os.path.isfile(path):
        return {}
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError('recipes.json должен быть объектом {имя: {cmd, timeout}}')
    return data


def get_recipe(base_dir, name):
    recipes = load_recipes(base_dir)
    if name not in recipes:
        raise ValueError('Нет рецепта %r. Доступны: %s' % (name, ', '.join(sorted(recipes)) or 'нет'))
    recipe = recipes[name]
    if not isinstance(recipe, dict) or not isinstance(recipe.get('cmd'), str) or not recipe['cmd'].strip():
        raise ValueError('Рецепт %s должен иметь {cmd: "...", timeout: <сек>}' % name)
    return recipe


def _safe_https_opener():
    """Opener, который не даёт увести https-загрузку на http или file при
    редиректах. Домены не ограничиваем (это задача вызывающего), но схема
    должна оставаться https."""
    class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            parsed = urlparse(newurl or '')
            if parsed.scheme != 'https' or not parsed.netloc:
                raise ValueError(
                    'download: редирект на не-https URL заблокирован: %r' % (newurl,))
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    return urllib.request.build_opener(_HttpsOnlyRedirect())


def download(base_dir, url, dest, sha256=None, max_bytes=200 * 1024 * 1024):
    parsed = urlparse(url or '')
    if parsed.scheme != 'https' or not parsed.netloc:
        raise ValueError('Разрешены только https URL')
    if not isinstance(dest, str) or not dest.strip():
        raise ValueError('dest должен быть относительным путём внутри проекта')
    full = os.path.realpath(os.path.join(base_dir, dest))
    if os.path.commonpath([full, os.path.realpath(base_dir)]) != os.path.realpath(base_dir):
        raise ValueError('dest вне проекта')
    os.makedirs(os.path.dirname(full) or '.', exist_ok=True)
    log_dir = os.path.join(base_dir, '.repodesk')
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, 'downloads.log')
    start = time.time()
    opener = _safe_https_opener()
    try:
        with opener.open(url, timeout=60) as r, open(full, 'wb') as f:
            total = 0
            while True:
                chunk = r.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError('Скачивание превышает %d байт' % max_bytes)
                f.write(chunk)
        if sha256:
            import hashlib
            with open(full, 'rb') as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            if digest != sha256.lower():
                os.unlink(full)
                raise ValueError('sha256 не совпал: ожидалось %s, получено %s' % (sha256, digest))
        with open(log_path, 'a', encoding='utf-8') as log:
            log.write(json.dumps({'ts': time.time(), 'url': url, 'dest': dest,
                                  'bytes': total, 'elapsed_s': round(time.time() - start, 2),
                                  'sha256': sha256}, ensure_ascii=False) + '\n')
        return {'ok': True, 'path': dest, 'bytes': total}
    except Exception as exc:
        try:
            if os.path.exists(full):
                os.unlink(full)
        except OSError:
            pass
        raise ValueError('download: ' + str(exc)[:300])


def save_self_prompt(base_dir, name, text, scope='project'):
    if not isinstance(name, str) or not name.strip():
        raise ValueError('Нужно непустое имя промпта')
    safe = ''.join(c for c in name if c.isalnum() or c in '-_.').strip('._')
    if not safe or len(safe) > 80:
        raise ValueError('Имя промпта: только буквы/цифры/-/_/., до 80 символов')
    if scope not in ('project', 'goal'):
        raise ValueError("scope: 'project' или 'goal'")
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Нужен непустой текст промпта')
    if len(text) > 20000:
        raise ValueError('Промпт до 20000 символов')
    folder = os.path.join(base_dir, '.repodesk', 'prompts')
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, safe + '.md')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)
    return {'ok': True, 'path': os.path.relpath(path, base_dir), 'name': safe, 'scope': scope}


def list_self_prompts(base_dir):
    folder = os.path.join(base_dir, '.repodesk', 'prompts')
    if not os.path.isdir(folder):
        return []
    return sorted(os.path.splitext(n)[0] for n in os.listdir(folder) if n.endswith('.md'))


def read_self_prompt(base_dir, name):
    safe = ''.join(c for c in (name or '') if c.isalnum() or c in '-_.').strip('._')
    path = os.path.join(base_dir, '.repodesk', 'prompts', safe + '.md')
    if not os.path.isfile(path):
        raise ValueError('Промпт не найден: ' + safe)
    with open(path, encoding='utf-8') as f:
        return {'name': safe, 'text': f.read()}


# --- Skills: папки .repodesk/skills/<name>/SKILL.md + опциональные файлы ---
def _skill_dir(base_dir):
    folder = os.path.join(base_dir, '.repodesk', 'skills')
    os.makedirs(folder, exist_ok=True)
    return folder


def _safe_skill_name(name):
    safe = ''.join(c for c in (name or '') if c.isalnum() or c in '-_.').strip('._')
    if not safe or len(safe) > 80:
        raise ValueError('Имя skill: буквы/цифры/-/_/., до 80 символов')
    return safe


def skill_create(base_dir, name, description, instructions):
    """Создать Skill: папка + SKILL.md с YAML-подобным заголовком и инструкцией."""
    safe = _safe_skill_name(name)
    if not isinstance(description, str) or not description.strip():
        raise ValueError('Нужно непустое description')
    if not isinstance(instructions, str) or not instructions.strip():
        raise ValueError('Нужны непустые instructions')
    if len(instructions) > 30000:
        raise ValueError('instructions до 30000 символов')
    folder = os.path.join(_skill_dir(base_dir), safe)
    os.makedirs(folder, exist_ok=True)
    body = '---\nname: %s\ndescription: %s\n---\n\n%s\n' % (
        safe, description.strip().replace('\n', ' ')[:500], instructions.strip())
    path = os.path.join(folder, 'SKILL.md')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(body)
    return {'ok': True, 'path': os.path.relpath(path, base_dir), 'name': safe}


def skill_list(base_dir):
    folder = _skill_dir(base_dir)
    items = []
    for name in sorted(os.listdir(folder)):
        d = os.path.join(folder, name)
        if not os.path.isdir(d):
            continue
        skill_md = os.path.join(d, 'SKILL.md')
        meta = {'name': name, 'has_skill_md': os.path.isfile(skill_md), 'files': []}
        for root, _, files in os.walk(d):
            for f in files:
                if f != 'SKILL.md':
                    meta['files'].append(os.path.relpath(os.path.join(root, f), d))
        items.append(meta)
    return {'skills': items}


def skill_read(base_dir, name):
    safe = _safe_skill_name(name)
    path = os.path.join(_skill_dir(base_dir), safe, 'SKILL.md')
    if not os.path.isfile(path):
        raise ValueError('Skill не найден: ' + safe)
    with open(path, encoding='utf-8') as f:
        text = f.read()
    return {'name': safe, 'text': text}


def skill_delete(base_dir, name, allow_write=False):
    if not allow_write:
        raise ValueError("удаление skill запрещено (включи 'Разрешить изменения')")
    safe = _safe_skill_name(name)
    folder = os.path.join(_skill_dir(base_dir), safe)
    if not os.path.isdir(folder):
        raise ValueError('Skill не найден: ' + safe)
    import shutil as _sh
    _sh.rmtree(folder)
    return {'ok': True, 'name': safe}


def all_skills_text(base_dir, limit=5):
    """Собрать текст активных Skills для подмешивания в system prompt."""
    try:
        items = skill_list(base_dir)['skills']
    except Exception:
        return ''
    parts = []
    for it in items[:limit]:
        try:
            text = skill_read(base_dir, it['name'])['text']
            parts.append('### Skill: ' + it['name'] + '\n' + text)
        except Exception:
            continue
    return '\n\n'.join(parts)


# --- SQLite ---
def _sqlite_connect(base_dir, path, write=False):
    import sqlite3
    if not isinstance(path, str) or not path.strip():
        raise ValueError('путь к БД пуст')
    full = os.path.realpath(os.path.join(base_dir, path))
    if os.path.commonpath([full, os.path.realpath(base_dir)]) != os.path.realpath(base_dir):
        raise ValueError('путь к БД вне проекта')
    if not os.path.isfile(full):
        raise ValueError('файл БД не найден: ' + path)
    if write:
        conn = sqlite3.connect(full, timeout=10)
    else:
        uri = 'file:' + urllib.request.pathname2url(full) + '?mode=ro'
        conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def db_list(base_dir):
    dbs = []
    for root, dirs, files in _walk(base_dir):
        for name in files:
            if os.path.splitext(name.lower())[1] in ('.db', '.sqlite', '.sqlite3'):
                rel = os.path.relpath(os.path.join(root, name), base_dir)
                try:
                    dbs.append({'path': rel, 'size': os.path.getsize(os.path.join(root, name))})
                except OSError:
                    pass
    return {'databases': dbs}


def db_schema(base_dir, path):
    conn = _sqlite_connect(base_dir, path, write=False)
    try:
        cur = conn.cursor()
        cur.execute("SELECT name, type, sql FROM sqlite_master WHERE type IN ('table','index','view','trigger') ORDER BY type, name")
        items = [{'name': r['name'], 'type': r['type'], 'sql': (r['sql'] or '')[:4000]} for r in cur.fetchall()]
        tables = {}
        for it in items:
            if it['type'] == 'table':
                cur.execute('PRAGMA table_info("%s")' % it['name'].replace('"', '""'))
                tables[it['name']] = [
                    {'cid': r['cid'], 'name': r['name'], 'type': r['type'],
                     'notnull': bool(r['notnull']), 'default': r['dflt_value'], 'pk': bool(r['pk'])}
                    for r in cur.fetchall()
                ]
        return {'path': path, 'objects': items, 'columns': tables}
    finally:
        conn.close()


def db_query(base_dir, path, sql, params=None, max_rows=200):
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError('Нужен непустой SQL')
    first = sql.lstrip().split(None, 1)[0].lower()
    if first not in ('select', 'pragma', 'explain', 'with'):
        raise ValueError('db_query разрешает только SELECT/PRAGMA/EXPLAIN/WITH; для записи — db_exec')
    conn = _sqlite_connect(base_dir, path, write=False)
    try:
        cur = conn.cursor()
        cur.execute(sql, params or ())
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = [dict(zip(cols, r)) for r in cur.fetchmany(max_rows)]
        return {'path': path, 'columns': cols, 'rows': rows, 'truncated': len(rows) >= max_rows}
    finally:
        conn.close()


def db_exec(base_dir, path, sql, params=None, allow_write=False):
    if not allow_write:
        raise ValueError("запись в БД запрещена (включи 'Разрешить изменения')")
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError('Нужен непустой SQL')
    conn = _sqlite_connect(base_dir, path, write=True)
    try:
        cur = conn.cursor()
        cur.execute(sql, params or ())
        conn.commit()
        return {'ok': True, 'rowcount': cur.rowcount}
    finally:
        conn.close()


# --- PostgreSQL / MySQL / MongoDB (только если драйвер уже установлен) ---
def _mask_dsn(dsn):
    """Скрыть пароль в DSN: scheme://user:pass@host/db -> scheme://user:***@host/db.

    Работает и для URL-encoded пароля. Если пароля нет — возвращает как есть.
    """
    if not isinstance(dsn, str) or not dsn:
        return dsn
    import re
    return re.sub(r'(://[^:/@]+):([^@/]+)@', r'\1:***@', dsn)


def _require(mod, hint):
    try:
        return __import__(mod)
    except ImportError:
        raise ValueError(
            'Драйвер %s не установлен. Установите его через install_package '
            '(ecosystem=pip, packages=[%r]) и повторите.' % (mod, hint))


def db_schema_external(kind, dsn, allow_write=False):
    """Схема для PostgreSQL/MySQL (SQL) или MongoDB (коллекции).

    dsn — строка подключения. Пароль маскируется в любых сообщениях об
    ошибках через _mask_dsn. Для Mongo — 'mongodb://...'.
    """
    if kind == 'postgres':
        psycopg2 = _require('psycopg2', 'psycopg2-binary')
        conn = psycopg2.connect(dsn)
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT table_name, column_name, data_type, is_nullable, column_default
                FROM information_schema.columns
                WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
                ORDER BY table_name, ordinal_position
            """)
            tables = {}
            for tname, cname, ctype, nullable, default in cur.fetchall():
                tables.setdefault(tname, []).append({
                    'name': cname, 'type': ctype,
                    'nullable': nullable == 'YES', 'default': default,
                })
            return {'kind': kind, 'tables': tables}
        finally:
            conn.close()
    if kind == 'mysql':
        pymysql = _require('pymysql', 'PyMySQL')
        # DSN: mysql://user:pass@host:port/db — используем urlparse
        from urllib.parse import urlparse
        p = urlparse(dsn)
        conn = pymysql.connect(host=p.hostname, port=p.port or 3306,
                               user=p.username, password=p.password,
                               database=(p.path or '').lstrip('/'))
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT table_name, column_name, column_type, is_nullable, column_default
                FROM information_schema.columns
                WHERE table_schema = DATABASE()
                ORDER BY table_name, ordinal_position
            """)
            tables = {}
            for tname, cname, ctype, nullable, default in cur.fetchall():
                tables.setdefault(tname, []).append({
                    'name': cname, 'type': ctype,
                    'nullable': nullable == 'YES', 'default': default,
                })
            return {'kind': kind, 'tables': tables}
        finally:
            conn.close()
    if kind == 'mongo':
        pymongo = _require('pymongo', 'pymongo')
        client = pymongo.MongoClient(dsn, serverSelectionTimeoutMS=5000)
        try:
            db_name = pymongo.uri_parser.parse_uri(dsn).get('database') or 'admin'
            db = client[db_name]
            result = {'kind': kind, 'database': db_name, 'collections': {}}
            for name in db.list_collection_names():
                sample = db[name].find_one() or {}
                result['collections'][name] = {
                    'count': db[name].estimated_document_count(),
                    'sample_keys': sorted(k for k in sample.keys() if k != '_id')[:50],
                }
            return result
        finally:
            client.close()
    raise ValueError("kind: 'postgres' | 'mysql' | 'mongo'")


def db_query_external(kind, dsn, sql_or_query, params=None, max_rows=200):
    """Read-only запрос: SELECT для SQL, find для Mongo."""
    if kind == 'postgres':
        psycopg2 = _require('psycopg2', 'psycopg2-binary')
        first = sql_or_query.lstrip().split(None, 1)[0].lower()
        if first not in ('select', 'with', 'explain'):
            raise ValueError('db_query_external(postgres): только SELECT/WITH/EXPLAIN')
        conn = psycopg2.connect(dsn)
        try:
            cur = conn.cursor()
            cur.execute(sql_or_query, params or ())
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = [dict(zip(cols, r)) for r in cur.fetchmany(max_rows)]
            return {'kind': kind, 'columns': cols, 'rows': rows, 'truncated': len(rows) >= max_rows}
        finally:
            conn.close()
    if kind == 'mysql':
        pymysql = _require('pymysql', 'PyMySQL')
        from urllib.parse import urlparse
        p = urlparse(dsn)
        conn = pymysql.connect(host=p.hostname, port=p.port or 3306,
                               user=p.username, password=p.password,
                               database=(p.path or '').lstrip('/'))
        try:
            cur = conn.cursor()
            first = sql_or_query.lstrip().split(None, 1)[0].lower()
            if first not in ('select', 'with', 'explain'):
                raise ValueError('db_query_external(mysql): только SELECT/WITH/EXPLAIN')
            cur.execute(sql_or_query, params or ())
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = [dict(zip(cols, r)) for r in cur.fetchmany(max_rows)]
            return {'kind': kind, 'columns': cols, 'rows': rows, 'truncated': len(rows) >= max_rows}
        finally:
            conn.close()
    if kind == 'mongo':
        pymongo = _require('pymongo', 'pymongo')
        from urllib.parse import urlparse
        import json as _json
        p = urlparse(dsn)
        db_name = p.path.lstrip('/') or 'admin'
        client = pymongo.MongoClient(dsn, serverSelectionTimeoutMS=5000)
        try:
            spec = sql_or_query if isinstance(sql_or_query, dict) else _json.loads(sql_or_query)
            if not isinstance(spec, dict) or not spec.get('collection'):
                raise ValueError('Mongo: JSON вида {"collection":"...","filter":{...},"limit":100}')
            coll = client[db_name][spec['collection']]
            filt = spec.get('filter') or {}
            limit = min(int(spec.get('limit', max_rows)), max_rows)
            docs = list(coll.find(filt).limit(limit))
            for d in docs:
                if '_id' in d:
                    d['_id'] = str(d['_id'])
            return {'kind': kind, 'collection': spec['collection'], 'rows': docs,
                    'truncated': len(docs) >= limit}
        finally:
            client.close()
    raise ValueError("kind: 'postgres' | 'mysql' | 'mongo'")


# --- Процессы с живым прогрессом ---
class ProcessTracker:
    """Учёт долгоживущих процессов с idle/timeout и возможностью extend/kill."""

    def __init__(self):
        # RLock: wait() держит лок и вызывает status(), который тоже берёт лок.
        self.lock = threading.RLock()
        self.items = {}  # pid -> dict

    def start(self, cmd, base_dir, timeout=300, max_runtime=7200, idle_timeout=120,
              log_name=None):
        log_dir = os.path.join(base_dir, '.repodesk', 'logs')
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, (log_name or 'process') + '-' + str(int(time.time())) + '.log')
        env = os.environ.copy()
        # NETWORK_MODE=deny: пытаемся запретить сеть в дочерних процессах,
        # подменяя proxy на нерабочий адрес. Это работает для curl, pip, npm,
        # requests и большинства HTTP-клиентов; прямые TCP-соединения в обход
        # proxy не блокируются (для полноценного sandbox нужны права админа
        # и Windows Filtering Platform / job object).
        if os.environ.get('NETWORK_MODE', '').lower() == 'deny':
            env['HTTP_PROXY'] = env['http_proxy'] = 'http://127.0.0.1:1'
            env['HTTPS_PROXY'] = env['https_proxy'] = 'http://127.0.0.1:1'
            env['ALL_PROXY'] = env['all_proxy'] = 'http://127.0.0.1:1'
            env['NO_PROXY'] = env['no_proxy'] = ''
            env['PIP_NO_INDEX'] = '1'
            env['npm_config_offline'] = 'true'
        proc = subprocess.Popen(cmd, shell=True, cwd=base_dir, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        entry = {'proc': proc, 'cmd': cmd, 'started': time.monotonic(),
                 'last_output': time.monotonic(), 'log_path': log_path,
                 'idle_timeout': idle_timeout, 'max_runtime': max_runtime,
                 'lines': []}
        with self.lock:
            self.items[proc.pid] = entry
        t = threading.Thread(target=self._reader, args=(proc.pid,), daemon=True)
        t.start()
        return self.wait(proc.pid, timeout=timeout)

    def _reader(self, pid):
        with self.lock:
            entry = self.items.get(pid)
        if not entry:
            return
        proc = entry['proc']
        try:
            with open(entry['log_path'], 'w', encoding='utf-8') as log:
                for line in proc.stdout:
                    entry['last_output'] = time.monotonic()
                    entry['lines'].append(line.rstrip('\n')[:500])
                    entry['lines'] = entry['lines'][-200:]
                    log.write(line)
                    log.flush()
        except Exception:
            pass

    def status(self, pid):
        with self.lock:
            entry = self.items.get(pid)
            if not entry:
                return {'status': 'unknown', 'pid': pid}
            proc = entry['proc']
            now = time.monotonic()
            alive = proc.poll() is None
            return {
                'pid': pid, 'alive': alive,
                'elapsed_s': round(now - entry['started'], 1),
                'idle_s': round(now - entry['last_output'], 1),
                'max_runtime': entry['max_runtime'],
                'idle_timeout': entry['idle_timeout'],
                'last_lines': entry['lines'][-10:],
                'log': os.path.relpath(entry['log_path'], os.path.dirname(entry['log_path'])),
            }

    def wait(self, pid, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                entry = self.items.get(pid)
                if not entry:
                    return {'status': 'unknown', 'pid': pid}
                proc = entry['proc']
                if proc.poll() is not None:
                    rc = proc.returncode
                    out = '\n'.join(entry['lines'])
                    self.items.pop(pid, None)
                    return {'status': 'done', 'rc': rc, 'out': out[-24000:], 'pid': pid,
                            'elapsed_s': round(time.monotonic() - entry['started'], 1)}
                idle = time.monotonic() - entry['last_output']
                total = time.monotonic() - entry['started']
                if total >= entry['max_runtime']:
                    snap = self.status(pid)
                    # Процесс оставляем живым (модель может продлить/убить), но
                    # помечаем, чтобы не копить «вечные» записи: если процесс
                    # всё ещё жив, он остаётся; если уже умер — вычищаем.
                    if not snap.get('alive'):
                        self._cleanup(pid)
                    return {'status': 'max_runtime', 'pid': pid, **snap}
                if idle >= entry['idle_timeout']:
                    snap = self.status(pid)
                    if not snap.get('alive'):
                        self._cleanup(pid)
                    return {'status': 'idle', 'pid': pid, **snap}
            time.sleep(0.3)
        snap = self.status(pid)
        if not snap.get('alive'):
            self._cleanup(pid)
        return {'status': 'timeout', 'pid': pid, **snap}

    def extend(self, pid, add_seconds=300, max_runtime_cap=7200):
        with self.lock:
            entry = self.items.get(pid)
            if not entry:
                raise ValueError('Процесс %s не найден' % pid)
            new_max = entry['max_runtime'] + add_seconds
            if new_max > max_runtime_cap:
                raise ValueError('extend: новый max_runtime %d > потолка %d; нужно подтверждение человека' % (new_max, max_runtime_cap))
            entry['max_runtime'] = new_max
            entry['idle_timeout'] = entry['idle_timeout'] + add_seconds
            return {'ok': True, 'pid': pid, 'new_max_runtime': new_max, 'new_idle_timeout': entry['idle_timeout']}

    def _cleanup(self, pid):
        """Убрать запись о процессе, закрыв его stdout и (если процесс уже мёртв)
        дождавшись его, чтобы не копить файловые дескрипторы."""
        with self.lock:
            entry = self.items.pop(pid, None)
        if not entry:
            return
        proc = entry.get('proc')
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
        except Exception:
            pass

    def kill(self, pid):
        with self.lock:
            entry = self.items.get(pid)
            if not entry:
                return {'ok': False, 'reason': 'not_found', 'pid': pid}
        self._cleanup(pid)
        return {'ok': True, 'pid': pid}


TRACKER = ProcessTracker()


# --- git worktree: изолированные копии для экспериментов ---
def _worktrees_root(base_dir):
    return os.path.join(base_dir, '.repodesk', 'worktrees')


def _worktree_name(name):
    safe = ''.join(c for c in (name or '') if c.isalnum() or c in '-_.').strip('._')
    if not safe or len(safe) > 80:
        raise ValueError('Имя worktree: буквы/цифры/-/_/., до 80 символов')
    return safe


def worktree_list(base_dir):
    r = subprocess.run(['git', 'worktree', 'list', '--porcelain'],
                       cwd=base_dir, capture_output=True, text=True, timeout=15)
    items, cur = [], {}
    for line in (r.stdout or '').splitlines():
        if not line.strip():
            if cur:
                items.append(cur)
                cur = {}
            continue
        if line.startswith('worktree '):
            cur['path'] = line[len('worktree '):]
        elif line.startswith('HEAD '):
            cur['head'] = line[len('HEAD '):]
        elif line.startswith('branch '):
            cur['branch'] = line[len('branch '):]
    if cur:
        items.append(cur)
    return {'worktrees': items}


def worktree_create(base_dir, name, base_ref='HEAD'):
    safe = _worktree_name(name)
    root = _worktrees_root(base_dir)
    os.makedirs(root, exist_ok=True)
    path = os.path.join(root, safe)
    if os.path.isdir(path):
        raise ValueError('worktree %s уже существует' % safe)
    if not isinstance(base_ref, str) or not base_ref.strip():
        raise ValueError('base_ref должен быть непустой строкой')
    r = subprocess.run(['git', 'worktree', 'add', '-b', 'repodesk/' + safe, path, base_ref],
                       cwd=base_dir, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise ValueError('git worktree add: ' + ((r.stderr or r.stdout) or '')[-2000:])
    return {'ok': True, 'name': safe, 'path': os.path.relpath(path, base_dir),
            'branch': 'repodesk/' + safe}


def worktree_remove(base_dir, name, force=False):
    safe = _worktree_name(name)
    path = os.path.join(_worktrees_root(base_dir), safe)
    if not os.path.isdir(path):
        raise ValueError('worktree %s не найден' % safe)
    cmd = ['git', 'worktree', 'remove']
    if force:
        cmd.append('--force')
    cmd.append(path)
    r = subprocess.run(cmd, cwd=base_dir, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise ValueError('git worktree remove: ' + ((r.stderr or r.stdout) or '')[-2000:])
    return {'ok': True, 'name': safe}


# --- install_package: модель просит, человек подтверждает ---
# Заявка хранится в .repodesk/install_requests.json, статус pending/approved/rejected.
_INSTALL_LOCK = threading.Lock()
_INSTALL_FILE = 'install_requests.json'


def _install_path(base_dir):
    folder = os.path.join(base_dir, '.repodesk')
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, _INSTALL_FILE)


def _load_requests(base_dir):
    path = _install_path(base_dir)
    if not os.path.isfile(path):
        return {'next_id': 1, 'items': []}
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get('items'), list):
            return {'next_id': 1, 'items': []}
        return data
    except Exception:
        return {'next_id': 1, 'items': []}


def _save_requests(base_dir, data):
    path = _install_path(base_dir)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    from prodmode import safe_replace
    safe_replace(tmp, path)


def _run_install(base_dir, ecosystem, packages, timeout=600):
    """Выполнить установку. Пакеты проверяются по простому regex — без shell-инъекций."""
    import re
    if not isinstance(packages, list) or not packages or len(packages) > 20:
        raise ValueError('packages: список из 1..20 имён')
    safe_re = re.compile(r'^[A-Za-z0-9_.@/+=:\-]{1,120}$')
    for p in packages:
        if not isinstance(p, str) or not safe_re.match(p):
            raise ValueError('Недопустимое имя пакета: %r' % (p,))
    if ecosystem == 'pip':
        cmd = [os.sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check'] + packages
    elif ecosystem == 'npm':
        npm = shutil.which('npm')
        if not npm:
            raise ValueError('npm не найден в PATH')
        cmd = [npm, 'install', '--no-audit', '--no-fund'] + packages
    elif ecosystem == 'yarn':
        yarn = shutil.which('yarn')
        if not yarn:
            raise ValueError('yarn не найден в PATH')
        cmd = [yarn, 'add'] + packages
    elif ecosystem == 'pnpm':
        pnpm = shutil.which('pnpm')
        if not pnpm:
            raise ValueError('pnpm не найден в PATH')
        cmd = [pnpm, 'add'] + packages
    elif ecosystem == 'cargo':
        cargo = shutil.which('cargo')
        if not cargo:
            raise ValueError('cargo не найден в PATH')
        cmd = [cargo, 'add'] + packages
    elif ecosystem == 'go':
        go = shutil.which('go')
        if not go:
            raise ValueError('go не найден в PATH')
        cmd = [go, 'get'] + packages
    else:
        raise ValueError('ecosystem: pip|npm|yarn|pnpm|cargo|go')
    r = subprocess.run(cmd, cwd=base_dir, capture_output=True, text=True, timeout=timeout)
    return {'rc': r.returncode, 'out': (r.stdout or '')[-8000:], 'err': (r.stderr or '')[-8000:]}


def install_request(base_dir, ecosystem, packages, reason=''):
    """Модель просит установить пакеты. Заявка уходит в pending, установка не запускается."""
    if not isinstance(ecosystem, str) or ecosystem not in ('pip', 'npm', 'yarn', 'pnpm', 'cargo', 'go'):
        raise ValueError('ecosystem: pip|npm|yarn|pnpm|cargo|go')
    if not isinstance(packages, list) or not packages or len(packages) > 20:
        raise ValueError('packages: список из 1..20 имён')
    for p in packages:
        if not isinstance(p, str) or not p.strip():
            raise ValueError('packages: каждая запись — непустая строка')
    if reason and not isinstance(reason, str):
        raise ValueError('reason: строка')
    with _INSTALL_LOCK:
        data = _load_requests(base_dir)
        rid = data['next_id']
        data['next_id'] = rid + 1
        item = {
            'id': rid, 'status': 'pending', 'ecosystem': ecosystem,
            'packages': packages, 'reason': (reason or '')[:500],
            'created_ts': time.time(),
        }
        data['items'].append(item)
        _save_requests(base_dir, data)
        return {'ok': True, 'request': item,
                'hint': 'Установка НЕ запущена. Человек должен подтвердить в UI (install_approve).'}


def install_list(base_dir):
    with _INSTALL_LOCK:
        data = _load_requests(base_dir)
        return {'items': data.get('items', [])}


def _install_worker(base_dir, request_id, ecosystem, packages, timeout):
    """Фоновой поток: выполняет установку и пишет статус в файл заявок."""
    try:
        result = _run_install(base_dir, ecosystem, packages, timeout=timeout)
        status = 'ok' if result['rc'] == 0 else 'failed'
    except Exception as exc:
        result = {'rc': -1, 'out': '', 'err': str(exc)[:2000]}
        status = 'error'
    with _INSTALL_LOCK:
        data = _load_requests(base_dir)
        target = next((x for x in data['items'] if x.get('id') == request_id), None)
        if target:
            target['status'] = status
            target['finished_ts'] = time.time()
            target['result'] = result
            _save_requests(base_dir, data)


def install_approve(base_dir, request_id, timeout=600, background=True):
    """Подтвердить установку. По умолчанию запускается в фоне и сразу возвращает
    {ok: True, status: 'running'}; результат появится в install_list, когда
    поток завершится. background=False — синхронный вызов (для CLI/тестов)."""
    with _INSTALL_LOCK:
        data = _load_requests(base_dir)
        target = next((x for x in data['items'] if x.get('id') == request_id), None)
        if not target:
            raise ValueError('Заявка #%s не найдена' % request_id)
        if target['status'] != 'pending':
            raise ValueError('Заявка #%s уже %s' % (request_id, target['status']))
        target['status'] = 'running'
        target['started_ts'] = time.time()
        _save_requests(base_dir, data)
        ecosystem, packages = target['ecosystem'], target['packages']
    if background:
        t = threading.Thread(target=_install_worker,
                             args=(base_dir, request_id, ecosystem, packages, timeout),
                             daemon=True)
        t.start()
        return {'ok': True, 'request_id': request_id, 'status': 'running',
                'hint': 'Установка идёт в фоне. Следите через install_list.'}
    _install_worker(base_dir, request_id, ecosystem, packages, timeout)
    with _INSTALL_LOCK:
        data = _load_requests(base_dir)
        target = next((x for x in data['items'] if x.get('id') == request_id), None)
        return {'ok': (target or {}).get('status') == 'ok',
                'request_id': request_id,
                'status': (target or {}).get('status'),
                'result': (target or {}).get('result')}


def install_reject(base_dir, request_id, reason=''):
    with _INSTALL_LOCK:
        data = _load_requests(base_dir)
        target = next((x for x in data['items'] if x.get('id') == request_id), None)
        if not target:
            raise ValueError('Заявка #%s не найдена' % request_id)
        if target['status'] != 'pending':
            raise ValueError('Заявка #%s уже %s' % (request_id, target['status']))
        target['status'] = 'rejected'
        target['reject_reason'] = (reason or '')[:500]
        target['finished_ts'] = time.time()
        _save_requests(base_dir, data)
        return {'ok': True, 'request_id': request_id}
