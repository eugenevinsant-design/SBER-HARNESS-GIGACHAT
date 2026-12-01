"""Production helpers for RepoDesk bridge: repo map, checkpoints, sessions, and reports."""
import ast
import datetime
import hashlib
import json
import os
import re
import shutil
import threading
import uuid

_CKPT_LOCK = threading.RLock()
_SESS_LOCK = threading.RLock()
_RPT_LOCK = threading.RLock()

_IGNORED_DIRS = {
    ".git",
    ".repodesk",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    ".tox",
    ".pytest_cache",
    ".mypy_cache",
    "build",
    "dist",
    ".next",
    ".nuxt",
}

_BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".svg",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".zip", ".tar", ".gz", ".bz2", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".class", ".pyc", ".pyo",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".mp3", ".mp4", ".wav", ".avi", ".mov", ".mkv", ".sqlite", ".db",
}


def _real_base(base_dir):
    return os.path.realpath(base_dir)


def _safe_rel_path(base_dir, rel_path):
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("Некорректный относительный путь")
    if os.path.isabs(rel_path):
        raise ValueError("Путь должен быть относительным")
    real_base = _real_base(base_dir)
    target = os.path.realpath(os.path.join(real_base, rel_path))
    try:
        inside = os.path.commonpath([target, real_base]) == real_base
    except ValueError:
        inside = False
    if not inside:
        raise ValueError(f"Путь выходит за пределы проекта: {rel_path}")
    return target, os.path.relpath(target, real_base).replace("\\", "/")


def _repodesk_dir(base_dir):
    real_base = _real_base(base_dir)
    d = os.path.join(real_base, ".repodesk")
    if os.path.islink(d):
        raise ValueError("Папка .repodesk не должна быть символической ссылкой")
    os.makedirs(d, exist_ok=True)
    return d


def safe_replace(src, dst, retries=30, delay=0.1):
    """Атомарная замена с retry для Windows (антивирус/индексатор держат файл).

    Если os.replace падает с PermissionError (WinError 5/32), пробуем ещё раз
    несколько сотен миллисекунд. В крайнем случае пишем напрямую в dst —
    содержимое важнее атомарности.
    """
    import time as _time
    last_exc = None
    for _ in range(max(1, retries)):
        try:
            os.replace(src, dst)
            return True
        except PermissionError as exc:
            last_exc = exc
            _time.sleep(delay)
        except OSError as exc:
            last_exc = exc
            _time.sleep(delay)
    # Fallback: перезапись целевого файла напрямую, затем удаляем временный.
    try:
        with open(src, 'rb') as fsrc:
            data = fsrc.read()
        with open(dst, 'wb') as fdst:
            fdst.write(data)
        try:
            os.remove(src)
        except OSError:
            pass
        return True
    except OSError:
        if last_exc is not None:
            raise last_exc
        raise


def _atomic_write_json(path, payload):
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    if os.path.islink(path):
        raise ValueError(f"Файл не должен быть ссылкой: {path}")
    tmp_path = f"{path}.{uuid.uuid4().hex}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    safe_replace(tmp_path, path)


def _read_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _iter_project_files(base_dir, max_files=2000):
    real_base = _real_base(base_dir)
    collected = []
    for root, dirs, files in os.walk(real_base):
        dirs[:] = sorted(
            d for d in dirs
            if d not in _IGNORED_DIRS
            and not d.startswith(".")
            and not os.path.islink(os.path.join(root, d))
        )
        for fname in sorted(files):
            if fname.startswith(".") or fname == ".env":
                continue
            full = os.path.join(root, fname)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            rel = os.path.relpath(full, real_base).replace("\\", "/")
            collected.append((rel, full))
            if len(collected) >= max_files:
                return collected
    return collected


# --- Карта репозитория (repo_map) ---

def _extract_python_outline(text):
    items = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return items
    imports = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            names = ", ".join(alias.name for alias in node.names[:6])
            imports.append(f"from {mod} import {names}")
    if imports:
        items.append("imports: " + "; ".join(imports[:12]))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [a.arg for a in node.args.args]
            prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
            items.append(f"{prefix}{node.name}({', '.join(args)}) [L{node.lineno}]")
        elif isinstance(node, ast.ClassDef):
            bases = [_unparse_simple(b) for b in node.bases if _unparse_simple(b)]
            base_str = f"({', '.join(bases)})" if bases else ""
            methods = []
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods.append(child.name)
            m_str = f" -> {', '.join(methods[:10])}" if methods else ""
            items.append(f"class {node.name}{base_str} [L{node.lineno}]{m_str}")
    return items


def _unparse_simple(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _unparse_simple(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _extract_js_ts_outline(text):
    items = []
    patterns = [
        (r"^\s*export\s+(?:async\s+)?function\s+([A-Za-z0-9_$]+)\s*\(([^)]*)\)", "export fn"),
        (r"^\s*(?:async\s+)?function\s+([A-Za-z0-9_$]+)\s*\(([^)]*)\)", "fn"),
        (r"^\s*export\s+class\s+([A-Za-z0-9_$]+)", "export class"),
        (r"^\s*class\s+([A-Za-z0-9_$]+)", "class"),
        (r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z0-9_$]+)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>", "arrow fn"),
    ]
    for idx, line in enumerate(text.splitlines(), 1):
        for pat, kind in patterns:
            m = re.match(pat, line)
            if m:
                if len(m.groups()) >= 2:
                    items.append(f"{kind} {m.group(1)}({m.group(2)}) [L{idx}]")
                else:
                    items.append(f"{kind} {m.group(1)} [L{idx}]")
                break
    return items[:25]


def build_repo_map(base_dir, max_chars=120000):
    """Формирует компактную карту классов, функций, сигнатур и размеров файлов."""
    max_chars = max(2000, int(max_chars or 120000))
    files = _iter_project_files(base_dir, max_files=1000)
    if not files:
        return {"map": "Проект пуст (файлов не найдено).", "files_count": 0, "truncated": False}

    sections = []
    used = 0
    truncated = False

    for rel, full in files:
        ext = os.path.splitext(rel)[1].lower()
        try:
            size_bytes = os.path.getsize(full)
        except OSError:
            continue

        if ext in _BINARY_EXTS or size_bytes > 2 * 1024 * 1024:
            line = f"{rel} ({size_bytes} bytes, binary/large)"
            if used + len(line) + 2 > max_chars:
                truncated = True
                break
            sections.append(line)
            used += len(line) + 2
            continue

        try:
            with open(full, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except Exception as exc:
            line = f"{rel} [read error: {exc}]"
            sections.append(line)
            used += len(line) + 2
            continue

        line_count = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
        outline = []
        if ext == ".py":
            outline = _extract_python_outline(text)
        elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            outline = _extract_js_ts_outline(text)

        header = f"{rel} ({line_count} lines)"
        if outline:
            block = header + "\n  " + "\n  ".join(outline[:25])
        else:
            block = header

        if used + len(block) + 2 > max_chars:
            truncated = True
            break
        sections.append(block)
        used += len(block) + 2

    return {
        "map": "\n\n".join(sections),
        "files_count": len(sections),
        "total_scanned": len(files),
        "truncated": truncated,
    }


# --- Снапшоты (Checkpoints) ---

def _checkpoints_root(base_dir):
    root = os.path.join(_repodesk_dir(base_dir), "checkpoints")
    os.makedirs(root, exist_ok=True)
    return root


def _checkpoint_index_path(base_dir):
    return os.path.join(_checkpoints_root(base_dir), "index.json")


def create_checkpoint(base_dir, rel_paths, label="", reason="manual"):
    """Сохраняет копию указанных файлов перед изменением."""
    if not rel_paths:
        return None
    with _CKPT_LOCK:
        real_base = _real_base(base_dir)
        ckpt_id = f"ckpt-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        ckpt_dir = os.path.join(_checkpoints_root(base_dir), ckpt_id)
        blobs_dir = os.path.join(ckpt_dir, "files")
        os.makedirs(blobs_dir, exist_ok=True)

        saved_entries = []
        for raw_rel in rel_paths:
            if not isinstance(raw_rel, str) or not raw_rel.strip():
                continue
            try:
                full_src, norm_rel = _safe_rel_path(real_base, raw_rel)
            except ValueError:
                continue
            existed = os.path.exists(full_src) and os.path.isfile(full_src)
            blob_name = hashlib.sha256(norm_rel.encode("utf-8")).hexdigest()[:16] + "_" + os.path.basename(norm_rel)
            blob_path = os.path.join(blobs_dir, blob_name)
            sha256 = None
            size = 0
            if existed:
                try:
                    if os.path.getsize(full_src) <= 10 * 1024 * 1024:
                        shutil.copy2(full_src, blob_path)
                        with open(blob_path, "rb") as bf:
                            data = bf.read()
                        sha256 = hashlib.sha256(data).hexdigest()
                        size = len(data)
                except Exception:
                    existed = False
            saved_entries.append({
                "path": norm_rel,
                "existed": existed,
                "blob": blob_name if existed else None,
                "sha256": sha256,
                "size": size,
            })

        if not saved_entries:
            shutil.rmtree(ckpt_dir, ignore_errors=True)
            return None

        meta = {
            "id": ckpt_id,
            "label": (label or ckpt_id)[:160],
            "reason": reason,
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "files": [e["path"] for e in saved_entries],
            "entries": saved_entries,
        }
        _atomic_write_json(os.path.join(ckpt_dir, "meta.json"), meta)

        index_path = _checkpoint_index_path(base_dir)
        index = _read_json(index_path, [])
        if not isinstance(index, list):
            index = []
        index.insert(0, {
            "id": ckpt_id,
            "label": meta["label"],
            "reason": reason,
            "created_at": meta["created_at"],
            "files": meta["files"],
        })
        index = index[:100]
        _atomic_write_json(index_path, index)
        return ckpt_id


def list_checkpoints(base_dir):
    with _CKPT_LOCK:
        index = _read_json(_checkpoint_index_path(base_dir), [])
        return index if isinstance(index, list) else []


def restore_checkpoint(base_dir, checkpoint_id):
    """Восстанавливает файлы из снапшота по checkpoint_id."""
    if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
        raise ValueError("Не указан checkpoint_id")
    with _CKPT_LOCK:
        safe_id = os.path.basename(checkpoint_id.strip())
        ckpt_dir = os.path.join(_checkpoints_root(base_dir), safe_id)
        meta_path = os.path.join(ckpt_dir, "meta.json")
        if not os.path.exists(meta_path):
            raise ValueError(f"Снапшот не найден: {checkpoint_id}")
        meta = _read_json(meta_path, None)
        if not isinstance(meta, dict):
            raise ValueError("Повреждены метаданные снапшота")

        real_base = _real_base(base_dir)
        blobs_dir = os.path.join(ckpt_dir, "files")
        restored = []
        removed = []

        for entry in meta.get("entries", []):
            rel = entry.get("path")
            if not rel:
                continue
            target, norm_rel = _safe_rel_path(real_base, rel)
            if entry.get("existed") and entry.get("blob"):
                src_blob = os.path.join(blobs_dir, entry["blob"])
                if not os.path.exists(src_blob):
                    raise ValueError(f"Отсутствует файл снапшота для {norm_rel}")
                os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
                shutil.copy2(src_blob, target)
                restored.append(norm_rel)
            else:
                if os.path.exists(target) and os.path.isfile(target):
                    try:
                        os.unlink(target)
                        removed.append(norm_rel)
                    except OSError:
                        pass

        return {
            "ok": True,
            "checkpoint_id": safe_id,
            "restored": restored,
            "removed": removed,
        }


# --- Сессии чата ---

def _sessions_dir(base_dir):
    d = os.path.join(_repodesk_dir(base_dir), "sessions")
    os.makedirs(d, exist_ok=True)
    return d


def _session_file(base_dir, session_id):
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", str(session_id or "").strip())
    if not clean:
        raise ValueError("Некорректный ID сессии")
    return os.path.join(_sessions_dir(base_dir), f"{clean}.json")


def save_session(base_dir, session_id, messages, title=""):
    with _SESS_LOCK:
        path = _session_file(base_dir, session_id)
        existing = _read_json(path, {})
        safe_msgs = []
        for m in (messages or []):
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role not in ("user", "assistant", "system", "tool"):
                continue
            item = {"role": role, "content": m.get("content") or ""}
            if "tool_calls" in m and m["tool_calls"]:
                item["tool_calls"] = m["tool_calls"]
            if "tool_call_id" in m and m["tool_call_id"]:
                item["tool_call_id"] = m["tool_call_id"]
            safe_msgs.append(item)

        first_user = next(
            (m["content"].strip() for m in safe_msgs if m.get("role") == "user" and (m.get("content") or "").strip()),
            ""
        )
        computed_title = (title or existing.get("title") or first_user or session_id)[:80]
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        payload = {
            "id": str(session_id),
            "title": computed_title,
            "created_at": existing.get("created_at") or now_iso,
            "updated_at": now_iso,
            "messages": safe_msgs,
        }
        _atomic_write_json(path, payload)
        return {"id": payload["id"], "title": payload["title"], "updated_at": payload["updated_at"]}


def load_sessions(base_dir):
    with _SESS_LOCK:
        sdir = _sessions_dir(base_dir)
        sessions = []
        for fname in os.listdir(sdir):
            if not fname.endswith(".json"):
                continue
            data = _read_json(os.path.join(sdir, fname), None)
            if isinstance(data, dict) and data.get("id"):
                sessions.append({
                    "id": data["id"],
                    "title": data.get("title") or data["id"],
                    "created_at": data.get("created_at") or "",
                    "updated_at": data.get("updated_at") or "",
                    "messages_count": len(data.get("messages") or []),
                })
        sessions.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
        return {"sessions": sessions}


def get_session(base_dir, session_id):
    with _SESS_LOCK:
        path = _session_file(base_dir, session_id)
        data = _read_json(path, None)
        if not isinstance(data, dict):
            raise ValueError(f"Сессия не найдена: {session_id}")
        return data


def delete_session(base_dir, session_id):
    with _SESS_LOCK:
        path = _session_file(base_dir, session_id)
        if os.path.exists(path):
            os.unlink(path)
        return {"deleted": True, "id": session_id}


# --- Markdown-отчёты ---

def _reports_dir(base_dir):
    d = os.path.join(_repodesk_dir(base_dir), "reports")
    os.makedirs(d, exist_ok=True)
    return d


def _slugify(text):
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", (text or "").strip().lower()).strip("-")
    return (slug[:40] or "report")


def save_markdown_report(
    base_dir,
    title,
    summary,
    actions="",
    files_changed="",
    checks="",
    next_steps="",
    filename=None,
):
    if not isinstance(title, str) or not title.strip():
        raise ValueError("Нужен заголовок отчёта (title)")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("Нужно краткое описание результата (summary)")

    with _RPT_LOCK:
        rdir = _reports_dir(base_dir)
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
        if filename:
            base_name = os.path.basename(str(filename).strip())
            if not base_name.endswith(".md"):
                base_name += ".md"
            base_name = re.sub(r"[^A-Za-z0-9._-]", "_", base_name)
        else:
            base_name = f"{ts}-{_slugify(title)}.md"

        full_path = os.path.join(rdir, base_name)
        real_base = _real_base(base_dir)
        rel_path = os.path.relpath(full_path, real_base).replace("\\", "/")

        md_lines = [
            f"# Отчёт о проделанной работе: {title.strip()}",
            "",
            "## 1. Суть и результат",
            summary.strip(),
            "",
            "## 2. Выполненные действия",
            (actions or "—").strip(),
            "",
            "## 3. Изменённые и созданные файлы",
            (files_changed or "—").strip(),
            "",
            "## 4. Проверки и ограничения",
            (checks or "—").strip(),
            "",
            "## 5. Следующие шаги",
            (next_steps or "—").strip(),
            "",
        ]
        markdown_text = "\n".join(md_lines)
        tmp_path = f"{full_path}.{uuid.uuid4().hex}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(markdown_text)
        safe_replace(tmp_path, full_path)

        return {
            "ok": True,
            "path": rel_path,
            "filename": base_name,
            "markdown": markdown_text,
        }


def list_markdown_reports(base_dir):
    with _RPT_LOCK:
        rdir = _reports_dir(base_dir)
        real_base = _real_base(base_dir)
        items = []
        for fname in sorted(os.listdir(rdir), reverse=True):
            if not fname.endswith(".md"):
                continue
            full = os.path.join(rdir, fname)
            if not os.path.isfile(full):
                continue
            rel = os.path.relpath(full, real_base).replace("\\", "/")
            try:
                mtime = os.path.getmtime(full)
            except OSError:
                mtime = 0
            items.append({
                "name": fname,
                "path": rel,
                "updated_at": datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc).isoformat(),
            })
        return {"reports": items}