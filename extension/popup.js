let BRIDGE = "http://127.0.0.1:8765";
let TOK = "rdsk-2026-11";

// При старте в десктопе спросим актуальные tok/port у Python-слоя.
// Важно: не блокируем UI, если pywebview ещё не инициализирован.
function syncConfigFromHost() {
  return new Promise((resolve) => {
    const finish = () => resolve();
    const timer = setTimeout(finish, 3000); // максимум 3 секунды ожидания
    const tryGet = () => {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.get_config) {
        window.pywebview.api.get_config()
          .then((cfg) => {
            if (cfg && cfg.tok) TOK = cfg.tok;
            if (cfg && cfg.bridge) BRIDGE = cfg.bridge;
          })
          .catch(() => {})
          .finally(() => { clearTimeout(timer); finish(); });
        return true;
      }
      return false;
    };
    if (tryGet()) return;
    // Ждём событие pywebviewready, но не дольше таймаута.
    window.addEventListener('pywebviewready', () => { tryGet(); }, { once: true });
  });
}
const enc = s => {
  const bytes = new TextEncoder().encode(s);
  let bin = '';
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin);
};
const dec = s => {
  const bin = atob(s);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new TextDecoder().decode(bytes);
};

let currentFile = null;
let editor = null;
let goalState = { status: 'idle' };
let lastGoalStatus = 'idle';
let pollingGoal = false;
let chatBusy = false;
let chatAbort = null;   // AbortController активного ответа обычного чата

function setChatBusy(busy) {
  chatBusy = busy;
  const send = document.getElementById('btn-send');
  const stop = document.getElementById('btn-chat-stop');
  if (send) send.style.display = busy ? 'none' : '';
  if (stop) stop.style.display = busy ? '' : 'none';
  if (send) send.disabled = busy;
}

async function cancelChat() {
  try { if (chatAbort) chatAbort.abort(); } catch (_) {}
  chatAbort = null;
  try { await call('chat_cancel', {}); } catch (_) {}
  setChatBusy(false);
  status('Остановлено');
}

// --- контекст и автосохранение ---
let selectedFiles = new Set();         // файлы, отмеченные для контекста
let autosaveTimer = null;              // debounce-таймер автосохранения
let autosaveInFlight = false;
// Поколение папки: увеличивается при set_dir. autosaveTick сверяет его
// до и после каждого запроса, чтобы не записать старую модель в новую папку.
let folderGeneration = 0;

// Мультимодельность: одна Monaco-модель на открытый файл.
// knownModels: path -> { model, savedContent } — savedContent фиксирует последнее
// успешно записанное содержимое, чтобы автосохранение знало, что «грязно».
const knownModels = new Map();
let lastSavedSnapshot = null;          // оставлено для совместимости с тестами/старым кодом

function status(text) {
  const el = document.getElementById('status-text');
  if (el) el.textContent = text;
}

let _toolSeq = 0;
function appendToolCard(box, name, args) {
  const wrapper = document.createElement('div');
  wrapper.className = 'msg assistant';
  const card = document.createElement('div');
  card.className = 'bubble tool-call running';
  card.dataset.toolId = 'tool-' + (++_toolSeq);
  let argStr = '';
  try { argStr = JSON.stringify(args); } catch (_) {}
  const shortArgs = argStr.length > 120 ? argStr.slice(0, 120) + '…' : argStr;
  card.innerHTML = `<span class="tool-icon">⚙</span> <b>${name}</b> <code style="opacity:.7">${shortArgs}</code> <span class="tool-state">выполняется…</span>`;
  wrapper.appendChild(card);
  box.appendChild(wrapper);
  box.scrollTop = box.scrollHeight;
  return card.dataset.toolId;
}

function finishToolCard(box, name, ok, preview) {
  const cards = box.querySelectorAll('.tool-call.running');
  const card = cards.length ? cards[cards.length - 1] : null;
  if (!card) return;
  card.classList.remove('running');
  card.classList.add(ok ? 'ok' : 'err');
  const st = card.querySelector('.tool-state');
  if (st) {
    st.textContent = ok ? '✓ готово' : '✗ ошибка';
    if (preview) st.title = preview;
  }
  if (preview && !ok) {
    const p = document.createElement('div');
    p.className = 'tool-preview';
    p.textContent = preview;
    card.appendChild(p);
  }
  box.scrollTop = box.scrollHeight;
}

function setConnection(online) {
  const el = document.getElementById('status-conn');
  if (el) el.classList.toggle('offline', !online);
}

function applyView(view) {
  const v = view === 'chat' ? 'chat' : 'ide';
  document.body.dataset.view = v;
  const btn = document.getElementById('tb-view');
  if (btn) btn.textContent = v === 'chat' ? '⤢ IDE' : '⤢ Чат';
  try { localStorage.setItem('repodesk-view', v); } catch (_) {}
  if (typeof monaco !== 'undefined' && editor && editor.layout) {
    // Перерисовать Monaco после смены сетки.
    setTimeout(() => { try { editor.layout(); } catch (_) {} }, 180);
  }
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  try { localStorage.setItem('repodesk-theme', theme); } catch (_) {}
  // Синхронизируем тему Monaco.
  if (typeof monaco !== 'undefined' && monaco.editor && monaco.editor.setTheme) {
    try { monaco.editor.setTheme(theme === 'light' ? 'vs' : 'vs-dark'); } catch (_) {}
  }
  // Подсветка кода в чате: переключаем тему highlight.js.
  const hlLink = document.getElementById('hljs-theme');
  if (hlLink) {
    hlLink.href = theme === 'light'
      ? 'vendor/hljs/atom-one-light.min.css'
      : 'vendor/hljs/atom-one-dark.min.css';
  }
}

function goalParams() {
  return {
    allow_write: document.getElementById('allow-write').checked,
    max_calls: Number(document.getElementById('goal-max-calls').value),
    max_tokens: Number(document.getElementById('goal-max-tokens').value),
    max_minutes: Number(document.getElementById('goal-max-minutes').value)
  };
}

function renderQuestions(goal) {
  const panel = document.getElementById('questions-panel');
  if (!panel) return;
  const qs = goal.pending_questions || [];
  if (goal.status !== 'awaiting_answers' || !qs.length) {
    panel.style.display = 'none';
    panel.innerHTML = '';
    return;
  }
  panel.style.display = 'block';
  panel.innerHTML = '';
  const title = document.createElement('div');
  title.className = 'questions-title';
  title.textContent = `GigaChat уточняет (${qs.length})`;
  panel.appendChild(title);
  const inputs = [];
  qs.forEach((q, i) => {
    const card = document.createElement('div');
    card.className = 'question-card';
    const label = document.createElement('div');
    label.className = 'question-label';
    label.textContent = `${i + 1}. ${q.text}`;
    if (q.why) {
      const why = document.createElement('div');
      why.className = 'question-why';
      why.textContent = q.why;
      label.appendChild(why);
    }
    card.appendChild(label);
    const opts = Array.isArray(q.options) ? q.options.filter(o => String(o).trim()) : [];
    const name = `q-${i}-${Math.random().toString(36).slice(2, 8)}`;
    const customInput = document.createElement('input');
    customInput.type = 'text';
    customInput.className = 'question-custom';
    customInput.placeholder = opts.length ? 'Свой вариант…' : 'Ответ…';
    const getAnswer = () => {
      const picked = card.querySelector(`input[name="${name}"]:checked`);
      if (picked && picked.value === '__custom__') return customInput.value.trim();
      if (picked) return picked.value;
      return customInput.value.trim();
    };
    if (opts.length) {
      const group = document.createElement('div');
      group.className = 'question-options';
      opts.forEach((opt, j) => {
        const optRow = document.createElement('label');
        optRow.className = 'question-option';
        const radio = document.createElement('input');
        radio.type = 'radio'; radio.name = name; radio.value = opt;
        if (j === 0) radio.checked = true;
        radio.onchange = () => { customInput.value = ''; };
        const txt = document.createElement('span');
        txt.textContent = opt;
        optRow.appendChild(radio); optRow.appendChild(txt);
        group.appendChild(optRow);
      });
      const customRow = document.createElement('label');
      customRow.className = 'question-option';
      const customRadio = document.createElement('input');
      customRadio.type = 'radio'; customRadio.name = name; customRadio.value = '__custom__';
      customRadio.onchange = () => { customInput.focus(); };
      const customTxt = document.createElement('span');
      customTxt.textContent = 'Свой вариант:';
      customRow.appendChild(customRadio); customRow.appendChild(customTxt);
      group.appendChild(customRow);
      card.appendChild(group);
      customInput.oninput = () => { if (customInput.value) customRadio.checked = true; };
      card.appendChild(customInput);
    } else {
      card.appendChild(customInput);
    }
    inputs.push(getAnswer);
    panel.appendChild(card);
  });
  const submit = document.createElement('button');
  submit.className = 'btn btn-primary';
  submit.style.cssText = 'padding:4px 12px;font-size:12px;';
  submit.textContent = 'Отправить ответы';
  submit.onclick = async () => {
    const answers = inputs.map(f => f()).filter(a => a);
    if (!answers.length) { status('Введите хотя бы один ответ'); return; }
    submit.disabled = true;
    try {
      const j = await call('goal_resume', { ...goalParams(), answers });
      if (!j.ok) throw new Error(j.err);
      renderGoal(j.goal);
    } catch (e) {
      status('Ошибка ответа: ' + e.message);
      submit.disabled = false;
    }
  };
  panel.appendChild(submit);
}

async function renderInstallPanel() {
  const panel = document.getElementById('install-panel');
  if (!panel) return;
  let items = [];
  try {
    const j = await call('install_list');
    if (j.ok) items = j.items || [];
  } catch (_) { return; }
  const active = items.filter(x => x.status === 'pending' || x.status === 'running');
  if (!active.length) {
    panel.style.display = 'none';
    panel.innerHTML = '';
    if (installPollTimer) { clearTimeout(installPollTimer); installPollTimer = null; }
    return;
  }
  panel.style.display = 'block';
  panel.innerHTML = '';
  const title = document.createElement('div');
  title.style.cssText = 'font-weight:600;margin-bottom:8px;font-size:12.5px;';
  title.textContent = `Запросы на установку (${active.length}):`;
  panel.appendChild(title);
  active.forEach(req => {
    const row = document.createElement('div');
    row.style.cssText = 'margin-bottom:8px;padding:6px;border:1px solid var(--border);border-radius:6px;font-size:12px;';
    const line1 = document.createElement('div');
    const statusTag = req.status === 'running' ? ' <span style="color:#dcdcaa;">⏳ установка…</span>' : '';
    line1.innerHTML = `<b>#${req.id}</b> ${req.ecosystem} install <code>${(req.packages || []).join(' ')}</code>${statusTag}`;
    row.appendChild(line1);
    if (req.reason) {
      const why = document.createElement('div');
      why.style.cssText = 'color:var(--text-muted);font-size:11px;margin-top:2px;';
      why.textContent = req.reason;
      row.appendChild(why);
    }
    const btns = document.createElement('div');
    btns.style.cssText = 'display:flex;gap:6px;margin-top:6px;';
    const ok = document.createElement('button');
    ok.className = 'btn btn-primary';
    ok.style.cssText = 'padding:3px 10px;font-size:11.5px;';
    ok.textContent = req.status === 'running' ? 'Идёт установка…' : 'Подтвердить установку';
    ok.disabled = req.status === 'running';
    ok.onclick = async () => {
      ok.disabled = true;
      try {
        const r = await call('install_approve', { request_id: req.id });
        if (!r.ok) throw new Error(r.err || 'ошибка установки');
        status('Установка #' + req.id + ' запущена в фоне');
      } catch (e) {
        status('Ошибка установки: ' + e.message);
      }
      scheduleInstallPoll();
    };
    if (req.status === 'pending') btns.appendChild(ok);
    const no = document.createElement('button');
    no.className = 'btn btn-secondary';
    no.style.cssText = 'padding:3px 10px;font-size:11.5px;';
    no.textContent = 'Отклонить';
    no.disabled = req.status === 'running';
    no.onclick = async () => {
      no.disabled = true;
      try { await call('install_reject', { request_id: req.id, reason: 'отклонено пользователем' }); }
      catch (_) {}
      renderInstallPanel();
    };
    btns.appendChild(no);
    row.appendChild(btns);
    panel.appendChild(row);
  });
  if (items.some(x => x.status === 'running')) scheduleInstallPoll();
}

let installPollTimer = null;
function scheduleInstallPoll() {
  if (installPollTimer) clearTimeout(installPollTimer);
  installPollTimer = setTimeout(() => { installPollTimer = null; renderInstallPanel(); }, 2000);
}

function renderGoal(goal) {
  goalState = goal;
  renderQuestions(goal);
  renderInstallPanel();
  const busy = ['running', 'pausing', 'stopping'].includes(goal.status);
  document.getElementById('goal-pause').disabled = goal.status !== 'running';
  // Стоп остаётся активным при stopping — повторный клик не вредит,
  // а пользователь видит, что запрос принят.
  document.getElementById('goal-stop').disabled = !busy;
  document.getElementById('goal-stop').textContent = goal.status === 'stopping' ? 'Останавливаю…' : 'Стоп';
  document.getElementById('goal-resume').disabled = busy || ['idle', 'completed'].includes(goal.status);
  document.getElementById('btn-send').disabled = busy || chatBusy;
  document.getElementById('btn-open-folder').disabled = busy;
  document.getElementById('btn-save').disabled = busy;
  document.getElementById('chat-clear').disabled = busy;
  // Терминал теперь на xterm.js — его «disabled» не нужен.
  document.getElementById('allow-write').disabled = busy;
  document.getElementById('goal-counter').textContent = goal.limits
    ? `Запросы: ${goal.calls}/${goal.limits.max_calls} · Токены: ${goal.tokens}/${goal.limits.max_tokens} · Время: ${Math.round(goal.elapsed_seconds || 0)} с` : '';
  const icons = { pending: '○', in_progress: '◉', done: '✓' };
  const progress = [goal.goal ? `Цель: ${goal.goal}` : '',
    ...(goal.tasks || []).map(t => `${icons[t.status] || '○'} ${t.title}`),
    goal.summary || '', goal.verification ? `Проверки: ${goal.verification}` : '',
    goal.phase || 'Задайте общую цель в сообщении ниже.'].filter(Boolean).join('\n\n');
  document.getElementById('goal-progress').textContent = progress;
  if (goal.status !== 'idle') status(goal.phase || goal.status);
  if (!busy && ['running', 'pausing', 'stopping'].includes(lastGoalStatus)) {
    addChat('assistant', goal.answer || goal.phase || 'Выполнение остановлено');
    loadFileTree();
    refreshDiff();
  }
  lastGoalStatus = goal.status;
}

async function pollGoal(initial = false) {
  if (pollingGoal) return;
  pollingGoal = true;
  try {
    const j = await call('goal_status');
    if (initial && j.goal?.limits) {
      document.getElementById('goal-max-calls').value = j.goal.limits.max_calls;
      document.getElementById('goal-max-tokens').value = j.goal.limits.max_tokens;
      document.getElementById('goal-max-minutes').value = j.goal.limits.max_minutes;
    }
    if (j.ok) { setConnection(true); renderGoal(j.goal); }
    else { setConnection(true); status(j.err || 'Ошибка состояния задачи'); }
  } catch (e) {
    setConnection(false);
    status(`Нет связи с мостом: ${e.message}`);
  } finally { pollingGoal = false; }
}

let goalStream = null;
function startGoalStream() {
  try {
    if (goalStream) goalStream.close();
    goalStream = new EventSource(`${BRIDGE}/events?tok=${encodeURIComponent(TOK)}`);
    goalStream.onmessage = (ev) => {
      try {
        const j = JSON.parse(ev.data);
        if (j.ok && j.goal) { setConnection(true); renderGoal(j.goal); }
      } catch (_) {}
    };
    goalStream.onerror = () => {
      setConnection(false);
      // EventSource сам переподключается; на случай залипания — пересоздадим.
      setTimeout(() => { if (goalStream && goalStream.readyState === 2) startGoalStream(); }, 3000);
    };
  } catch (e) {
    // fallback: если SSE недоступен, оставляем периодический опрос.
    setInterval(() => pollGoal(), 1500);
  }
}

async function goalAction(method) {
  try {
    const j = await call(method, goalParams());
    if (!j.ok) throw new Error(j.err);
    renderGoal(j.goal);
  } catch (e) { addChat('error', e.message); }
}

async function refreshDiff() {
  try {
    const j = await call('git_diff');
    document.getElementById('git-diff').textContent = j.ok
      ? (j.diff || j.note || 'Нет изменений отслеживаемых файлов.') + (j.truncated ? '\n… diff сокращен' : '')
      : j.err;
  } catch (e) { document.getElementById('git-diff').textContent = e.message; }
}

// --- API запросы ---
async function call(method, params = {}) {
  const r = await fetch(BRIDGE, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tok: TOK, method, params })
  });
  if (!r.ok) throw new Error("мост: " + r.status);
  return r.json();
}

// --- Инициализация Monaco Editor ---
// Локальные воркеры Monaco (без CDN). Для языков, которые их требуют (json, ts).
// Все языки работают на basic-languages (подсветка) без воркеров.
// Базовый воркер нужен только для фоновых задач Monaco.
window.MonacoEnvironment = {
  getWorkerUrl: function () {
    return 'vendor/monaco/min/vs/base/worker/workerMain.js';
  },
};
require.config({ paths: { 'vs': 'vendor/monaco/min/vs' }});
require(['vs/editor/editor.main'], function() {
  editor = monaco.editor.create(document.getElementById('monaco-container'), {
    value: '// Выбери файл слева, чтобы начать редактирование',
    language: 'plaintext',
    theme: 'vs-dark',
    automaticLayout: true,
    fontSize: 14,
    minimap: { enabled: false }
  });
  editor.onDidChangeModelContent(() => scheduleAutosave());
});

// --- Работа с файлами ---
async function loadFileTree() {
  try {
    const j = await call("list", { dir: "" });
    if (!j.ok) throw new Error(j.err);
    const tree = document.getElementById('file-tree');
    const prevScroll = tree.scrollTop;
    tree.innerHTML = '';
    if (j.files.length === 0) {
      tree.innerHTML = '<div style="padding: 15px; color: var(--text-muted); font-size: 12px; text-align: center;">Папка пуста.<br>Попроси GigaChat создать файлы!</div>';
      return;
    }
    
    j.files.forEach(f => {
      const div = document.createElement('div');
      div.className = 'file-item' + (selectedFiles.has(f) ? ' selected' : '');
      div.dataset.path = f;

      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = selectedFiles.has(f);
      cb.title = 'Добавить в контекст';
      cb.onclick = (e) => {
        e.stopPropagation();
        if (cb.checked) selectedFiles.add(f); else selectedFiles.delete(f);
        div.classList.toggle('selected', cb.checked);
        renderContextList();
      };

      const label = document.createElement('span');
      label.textContent = `📄 ${f}`;
      label.style.flex = '1';

      div.appendChild(cb);
      div.appendChild(label);
      div.onclick = (e) => { if (e.target !== cb) openFile(f); };
      tree.appendChild(div);
    });
    tree.scrollTop = prevScroll;
    renderContextList();
  } catch (e) {
    console.error("Ошибка загрузки дерева:", e);
    document.getElementById('file-tree').innerHTML = `<div style="padding: 15px; color: #f44336; font-size: 12px;">Ошибка: ${e.message}</div>`;
  }
}

// --- Панель контекста ---
function renderContextList() {
  const count = document.getElementById('context-count');
  const list = document.getElementById('context-list');
  if (!count || !list) return;
  count.textContent = selectedFiles.size;
  if (selectedFiles.size === 0) {
    list.innerHTML = '<div style="color:var(--text-muted); padding:4px;">Файлы не выбраны.</div>';
    return;
  }
  list.innerHTML = '';
  Array.from(selectedFiles).sort().forEach(f => {
    const row = document.createElement('div');
    row.style.cssText = 'display:flex; justify-content:space-between; padding:2px 4px;';
    const name = document.createElement('span');
    name.textContent = f;
    const rm = document.createElement('button');
    rm.textContent = '✕';
    rm.style.cssText = 'background:transparent; border:none; color:#f48771; cursor:pointer;';
    rm.onclick = () => {
      selectedFiles.delete(f);
      renderContextList();
      loadFileTree();
    };
    row.appendChild(name);
    row.appendChild(rm);
    list.appendChild(row);
  });
}

async function loadContextToChat() {
  if (selectedFiles.size === 0) {
    status('Сначала отметь файлы в проводнике');
    return;
  }
  const input = document.getElementById('chat-input');
  const list = Array.from(selectedFiles).sort().join(', ');
  const prefix = `Контекст проекта (${selectedFiles.size} файлов): ${list}. ` +
    `Используй read_many, чтобы прочитать их все за один вызов, затем действуй.\n\n`;
  input.value = prefix + input.value;
  input.focus();
  status(`Готово: ${selectedFiles.size} файлов в контексте`);
}

function languageForPath(path) {
  if (path.endsWith('.js') || path.endsWith('.mjs') || path.endsWith('.cjs')) return 'javascript';
  if (path.endsWith('.html')) return 'html';
  if (path.endsWith('.css')) return 'css';
  if (path.endsWith('.py')) return 'python';
  if (path.endsWith('.json')) return 'json';
  if (path.endsWith('.md')) return 'markdown';
  if (path.endsWith('.ts')) return 'typescript';
  return 'plaintext';
}

function activateFile(path) {
  if (!editor) return;
  const entry = knownModels.get(path);
  if (!entry) return;
  editor.setModel(entry.model);
  currentFile = path;
  document.getElementById('current-file').textContent = path;
  document.querySelectorAll('.file-item').forEach(el => el.classList.remove('active'));
  document.querySelector(`.file-item[data-path="${CSS.escape(path)}"]`)?.classList.add('active');
}

// Защита от гонки: если пользователь быстро переключил файлы, ответы
// read могут прийти не в том порядке. Активируем только последний запрос.
let openFileSeq = 0;

async function openFile(path) {
  if (!editor) return;
  // Уже открыт — просто переключаем модель, сохраняя несохранённые правки.
  if (knownModels.has(path)) {
    activateFile(path);
    return;
  }
  const mySeq = ++openFileSeq;
  try {
    const j = await call("read", { path });
    if (!j.ok) throw new Error(j.err);
    // Пока ждали чтения, пользователь мог кликнуть другой файл — не перебиваем.
    if (mySeq !== openFileSeq) return;
    if (knownModels.has(path)) { activateFile(path); return; }

    const content = dec(j.data);
    const lang = languageForPath(path);

    let model;
    if (typeof monaco !== 'undefined' && monaco.editor && monaco.editor.createModel) {
      const uri = (monaco.Uri && monaco.Uri.parse)
        ? monaco.Uri.parse('inmemory://model/' + encodeURI(path))
        : undefined;
      // Reuse an existing model for the same URI to avoid
      // "ModelService: Cannot add model because it already exists".
      const existing = uri && monaco.editor.getModel ? monaco.editor.getModel(uri) : null;
      if (existing) {
        model = existing;
        model.setValue(content);
        if (monaco.editor.setModelLanguage) monaco.editor.setModelLanguage(model, lang);
      } else {
        model = monaco.editor.createModel(content, lang, uri);
      }
    } else {
      // Резерв: одна модель на редактор (старое поведение).
      model = editor.getModel();
      if (model) monaco.editor.setModelLanguage(model, lang);
      editor.setValue(content);
    }
    knownModels.set(path, { model, savedContent: content });
    activateFile(path);
  } catch (e) {
    if (mySeq === openFileSeq) alert("Ошибка чтения файла: " + e.message);
  }
}

async function saveFile() {
  if (!currentFile || !editor) return;
  const entry = knownModels.get(currentFile);
  try {
    const content = entry ? entry.model.getValue() : editor.getValue();
    const j = await call("write", { path: currentFile, data: enc(content) });
    if (!j.ok) throw new Error(j.err);
    if (entry) entry.savedContent = content;
    lastSavedSnapshot = { path: currentFile, content };
    refreshDiff();
    const btn = document.getElementById('btn-save');
    btn.textContent = 'Сохранено!';
    setTimeout(() => btn.textContent = 'Сохранить', 2000);
  } catch (e) {
    alert("Ошибка сохранения: " + e.message);
  }
}

// --- Автосохранение в репозиторий ---
async function autosaveTick() {
  if (autosaveInFlight) return;
  if (!editor) return;
  if (!document.getElementById('autosave')?.checked) return;
  const gs = (goalState && goalState.status) || 'idle';
  if (gs === 'running' || gs === 'pausing' || gs === 'stopping') return;

  // Собираем ВСЕ «грязные» модели, а не только активную: при переключении
  // файлов правки в предыдущей модели не должны теряться.
  const dirty = [];
  knownModels.forEach((entry, path) => {
    const content = entry.model.getValue();
    if (content !== entry.savedContent) dirty.push({ path, entry, content });
  });
  if (dirty.length === 0) return;

  autosaveInFlight = true;
  const generationAtStart = folderGeneration;
  const badge = document.getElementById('autosave-status');
  if (badge) { badge.textContent = `автосохранение: пишу ${dirty.length}…`; badge.style.color = '#dcdcaa'; }
  let failed = 0;
  try {
    for (const d of dirty) {
      // Папка сменилась, пока шла запись — прекращаем, иначе запишем
      // содержимое старой папки в новую по относительным путям.
      if (generationAtStart !== folderGeneration) break;
      try {
        const j = await call("write", { path: d.path, data: enc(d.content) });
        if (generationAtStart !== folderGeneration) break;
        if (!j.ok) throw new Error(j.err);
        d.entry.savedContent = d.content;
        if (d.path === currentFile) lastSavedSnapshot = { path: d.path, content: d.content };
      } catch (e) {
        failed += 1;
      }
    }
    if (badge) {
      if (failed === 0) { badge.textContent = `автосохранение: сохранено ${dirty.length}`; badge.style.color = '#6a9955'; }
      else { badge.textContent = `автосохранение: ${failed} из ${dirty.length} — ошибка`; badge.style.color = '#f48771'; }
    }
  } finally {
    autosaveInFlight = false;
  }
}

function scheduleAutosave() {
  if (autosaveTimer) clearTimeout(autosaveTimer);
  autosaveTimer = setTimeout(autosaveTick, 1500);
}

async function manualCommit() {
  try {
    const j = await call("git_commit", { message: 'manual: ' + (currentFile || 'update') + ' from RepoDesk' });
    if (!j.ok) {
      status('Ошибка commit: ' + (j.err || 'мост недоступен'));
      return;
    }
    const g = j.git || {};
    if (g.ok) {
      status('Закоммичено');
      refreshDiff();
      return;
    }
    // Новый try_git_commit возвращает {ok:false, reason, hint} для понятных случаев.
    if (g.reason === 'not_a_git_repo') {
      status('Папка не под git: выполни git init и настрой user.name/user.email');
    } else if (g.reason === 'git_identity_missing') {
      status('Не заданы user.name/user.email в git config');
    } else {
      status('git: ' + (g.hint || g.err || g.out || g.error || 'неизвестная ошибка'));
    }
  } catch (e) { status('Commit: ' + e.message); }
}

// --- Работа с чатом ---
marked.setOptions({
  breaks: true,
  gfm: true,
  highlight: (code, lang) => {
    try {
      if (lang && hljs.getLanguage(lang)) return hljs.highlight(code, { language: lang }).value;
      return hljs.highlightAuto(code).value;
    } catch (_) { return code; }
  },
});

function nowTime() {
  const d = new Date();
  return d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' });
}

function attachCopyButtons(root) {
  root.querySelectorAll('pre').forEach(pre => {
    if (pre.querySelector('.copy-btn')) return;
    const btn = document.createElement('button');
    btn.className = 'copy-btn';
    btn.textContent = 'Копировать';
    btn.onclick = async () => {
      const code = pre.querySelector('code')?.innerText || pre.innerText;
      try { await navigator.clipboard.writeText(code); btn.textContent = 'Скопировано'; }
      catch (_) { btn.textContent = 'Ошибка'; }
      setTimeout(() => { btn.textContent = 'Копировать'; }, 1500);
    };
    pre.appendChild(btn);
  });
}

function addChat(role, text, opts = {}) {
  const box = document.getElementById("chat");
  const wrapper = document.createElement("div");
  wrapper.className = `msg ${role}`;

  const bubble = document.createElement("div");
  bubble.className = "bubble";

  if (role === 'assistant' && !opts.plain) {
    bubble.innerHTML = marked.parse(text || '');
    attachCopyButtons(bubble);
  } else {
    bubble.textContent = text;
  }
  wrapper.appendChild(bubble);

  if (role !== 'error') {
    const meta = document.createElement('div');
    meta.className = 'meta';
    meta.textContent = nowTime();
    wrapper.appendChild(meta);
  }

  box.appendChild(wrapper);
  box.scrollTop = box.scrollHeight;
  return wrapper;
}

function addTyping() {
  const box = document.getElementById('chat');
  const wrapper = document.createElement('div');
  wrapper.className = 'msg assistant';
  wrapper.id = 'typing-indicator';
  wrapper.innerHTML = '<div class="bubble"><span class="typing"><span></span><span></span><span></span></span></div>';
  box.appendChild(wrapper);
  box.scrollTop = box.scrollHeight;
}

function removeTyping() {
  document.getElementById('typing-indicator')?.remove();
}

async function streamChat(msg, allow) {
  const box = document.getElementById('chat');
  let currentBubble = null;
  let accumulated = '';
  let rafPending = false;

  const startSegment = () => {
    const wrapper = document.createElement('div');
    wrapper.className = 'msg assistant';
    const bubble = document.createElement('div');
    bubble.className = 'bubble';
    wrapper.appendChild(bubble);
    box.appendChild(wrapper);
    currentBubble = bubble;
    accumulated = '';
    box.scrollTop = box.scrollHeight;
  };

  const renderCurrent = () => {
    if (!currentBubble) return;
    rafPending = false;
    currentBubble.innerHTML = marked.parse(accumulated || '');
    attachCopyButtons(currentBubble);
    box.scrollTop = box.scrollHeight;
  };

  const finishSegment = () => {
    if (!currentBubble) return;
    if (!accumulated.trim()) {
      currentBubble.parentElement?.remove();
    } else {
      const meta = document.createElement('div');
      meta.className = 'meta';
      meta.textContent = nowTime();
      currentBubble.parentElement?.appendChild(meta);
      attachContinueButton(currentBubble.parentElement);
    }
    currentBubble = null;
    accumulated = '';
  };

  const appendToolCall = (name, args) => appendToolCard(box, name, args);
  const finishToolCall = (name, ok, preview) => finishToolCard(box, name, ok, preview);

  const autoContinue = !!document.getElementById('auto-continue')?.checked;
  chatAbort = new AbortController();
  const resp = await fetch(`${BRIDGE}/chat_stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    signal: chatAbort.signal,
    body: JSON.stringify({ tok: TOK, method: 'chat_stream',
      params: { msg, allow_write: allow, allow_exec: allow, auto_continue: autoContinue } }),
  });
  if (!resp.ok || !resp.body) throw new Error('мост: ' + resp.status);

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let finalAnswer = '';
  let errorMessage = null;

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split('\n\n');
    buffer = parts.pop();
    for (const part of parts) {
      const line = part.split('\n').find(l => l.startsWith('data:'));
      if (!line) continue;
      let ev;
      try { ev = JSON.parse(line.slice(5).trim()); } catch (_) { continue; }
      if (ev.event === 'segment_begin') {
        startSegment();
      } else if (ev.event === 'chunk') {
        if (!currentBubble) startSegment();
        accumulated += ev.data;
        if (!rafPending) { rafPending = true; requestAnimationFrame(renderCurrent); }
      } else if (ev.event === 'segment_end') {
        renderCurrent();
        finishSegment();
      } else if (ev.event === 'tool_call') {
        finishSegment();
        appendToolCall(ev.data.name, ev.data.arguments);
      } else if (ev.event === 'tool_start') {
        finishSegment();
        appendToolCall(ev.data.name, ev.data.arguments);
      } else if (ev.event === 'tool_end') {
        finishToolCall(ev.data.name, ev.data.ok, ev.data.preview);
      } else if (ev.event === 'status') {
        status(ev.data.text || '');
      } else if (ev.event === 'done') {
        finalAnswer = (ev.data && ev.data.answer) || accumulated;
      } else if (ev.event === 'error') {
        errorMessage = ev.data;
      }
    }
  }
  if (currentBubble) renderCurrent();
  if (errorMessage) throw new Error(errorMessage);
  return finalAnswer || accumulated;
}

async function sendChat() {
  const input = document.getElementById("chat-input");
  const typed = input.value.trim();
  if (!typed) return;

  // Формируем один outbound-текст: то, что покажем в чате, и то, что уйдёт
  // в мост, должно совпадать. Префикс добавляем только если пользователь сам
  // не вставил read_many, и не мутируем input (иначе повторная отправка
  // добавит префикс ещё раз).
  let msg = typed;
  if (selectedFiles.size > 0 && !/read_many/i.test(typed)) {
    const list = Array.from(selectedFiles).sort().join(', ');
    msg = `Сначала прочитай файлы через read_many: [${list}]. ` + typed;
  }

  const allow = document.getElementById("allow-write").checked;
  if (document.getElementById('autonomous-mode').checked) {
    // Сразу помечаем цель как запускающуюся, чтобы автосохранение не сработало
    // в окне до первого pollGoal (иначе autosaveTick может записать поверх модели).
    const previousStatus = goalState && goalState.status;
    goalState = { ...(goalState || {}), status: 'running', phase: 'Запуск…' };
    document.getElementById('btn-send').disabled = true;
    try {
      const j = await call('goal_start', { ...goalParams(), goal: msg });
      if (!j.ok) throw new Error(j.err);
      input.value = '';
      addChat('user', msg);
      renderGoal(j.goal);
    } catch (e) {
      // Откатываем оптимистичный статус при ошибке, иначе автозона навсегда заблокирована.
      goalState = { ...(goalState || {}), status: previousStatus || 'idle' };
      addChat('error', e.message);
      setChatBusy(false);
    }
    return;
  }
  input.value = "";
  addChat("user", msg);
  setChatBusy(true);
  status('GigaChat думает…');
  try {
    await streamChat(msg, allow);
    loadFileTree();
  } catch (e) {
    if (e && e.name === 'AbortError') addChat('assistant', 'Остановлено пользователем');
    else addChat("error", e.message || "ошибка связи с мостом");
  } finally { setChatBusy(false); status('Готово'); chatAbort = null; }
}

async function continueChat() {
  if (chatBusy) return;
  const allow = document.getElementById("allow-write").checked;
  const autoContinue = !!document.getElementById('auto-continue')?.checked;
  setChatBusy(true);
  status('Продолжаю…');
  try {
    // Используем тот же потоковый разбор, что и в streamChat, но эндпоинт другой.
    chatAbort = new AbortController();
    const resp = await fetch(`${BRIDGE}/chat_continue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal: chatAbort.signal,
      body: JSON.stringify({ tok: TOK, method: 'chat_continue',
        params: { allow_write: allow, allow_exec: allow, auto_continue: autoContinue } }),
    });
    if (!resp.ok || !resp.body) throw new Error('мост: ' + resp.status);
    const box = document.getElementById('chat');
    let currentBubble = null;
    let accumulated = '';
    let rafPending = false;
    const startSegment = () => {
      const wrapper = document.createElement('div');
      wrapper.className = 'msg assistant';
      const bubble = document.createElement('div');
      bubble.className = 'bubble';
      wrapper.appendChild(bubble);
      box.appendChild(wrapper);
      currentBubble = bubble;
      accumulated = '';
      box.scrollTop = box.scrollHeight;
    };
    const renderCurrent = () => {
      if (!currentBubble) return;
      rafPending = false;
      currentBubble.innerHTML = marked.parse(accumulated || '');
      attachCopyButtons(currentBubble);
      box.scrollTop = box.scrollHeight;
    };
    const finishSegment = () => {
      if (!currentBubble) return;
      if (!accumulated.trim()) { currentBubble.parentElement?.remove(); }
      else {
        const meta = document.createElement('div');
        meta.className = 'meta';
        meta.textContent = nowTime();
        currentBubble.parentElement?.appendChild(meta);
        attachContinueButton(currentBubble.parentElement);
      }
      currentBubble = null;
      accumulated = '';
    };
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let errorMessage = null;
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split('\n\n');
      buffer = parts.pop();
      for (const part of parts) {
        const line = part.split('\n').find(l => l.startsWith('data:'));
        if (!line) continue;
        let ev; try { ev = JSON.parse(line.slice(5).trim()); } catch (_) { continue; }
        if (ev.event === 'segment_begin') startSegment();
        else if (ev.event === 'chunk') {
          if (!currentBubble) startSegment();
          accumulated += ev.data;
          if (!rafPending) { rafPending = true; requestAnimationFrame(renderCurrent); }
        }
        else if (ev.event === 'segment_end') { renderCurrent(); finishSegment(); }
        else if (ev.event === 'tool_call' || ev.event === 'tool_start') {
          finishSegment();
          appendToolCard(box, ev.data.name, ev.data.arguments);
        }
        else if (ev.event === 'tool_end') { finishToolCard(box, ev.data.name, ev.data.ok, ev.data.preview); }
        else if (ev.event === 'status') { status(ev.data.text || ''); }
        else if (ev.event === 'done') { /* финальный ответ */ }
        else if (ev.event === 'error') { errorMessage = ev.data; }
      }
    }
    if (currentBubble) renderCurrent();
    if (errorMessage) throw new Error(errorMessage);
    loadFileTree();
  } catch (e) {
    if (e && e.name === 'AbortError') addChat('assistant', 'Остановлено пользователем');
    else addChat('error', e.message || 'ошибка продолжения');
  } finally {
    setChatBusy(false);
    status('Готово');
    chatAbort = null;
  }
}

function attachContinueButton(msgElement) {
  if (!msgElement || msgElement.querySelector('.continue-btn')) return;
  const btn = document.createElement('button');
  btn.className = 'continue-btn';
  btn.textContent = '▶ Продолжай';
  btn.title = 'Продолжить с того же места, не начиная заново';
  btn.style.cssText = 'margin-top:6px;padding:3px 10px;font-size:11.5px;background:transparent;border:1px solid var(--border);color:var(--text-primary);border-radius:6px;cursor:pointer;';
  btn.onclick = () => continueChat();
  msgElement.appendChild(btn);
}

async function clearChat() {
  try { await call("chat_reset", {}); } catch (e) {}
  document.getElementById("chat").innerHTML = "";
}

// --- Терминал (xterm.js) ---
let term = null;
let fitAddon = null;
let termBuffer = '';
let cmdBuffer = '';
let cmdHistory = [];
let historyIndex = -1;

function initTerminal() {
  const host = document.getElementById('xterm-container');
  if (!host || typeof Terminal === 'undefined') return;
  term = new Terminal({
    fontFamily: "'JetBrains Mono', Consolas, monospace",
    fontSize: 12.5,
    theme: {
      background: '#0A0A0A', foreground: '#D4D4D4', cursor: '#21A038',
      selectionBackground: 'rgba(33,160,56,0.35)'
    },
    cursorBlink: true,
    convertEol: true,
  });
  fitAddon = new FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(host);
  fitAddon.fit();
  window.addEventListener('resize', () => { try { fitAddon.fit(); } catch (_) {} });

  term.writeln('\x1b[38;5;35mRepoDesk Terminal\x1b[0m — Enter для выполнения, ↑/↓ история');
  term.write('\x1b[38;5;35m$ \x1b[0m');

  term.onData(data => {
    const code = data.charCodeAt(0);
    if (data === '\r') {
      term.write('\r\n');
      const cmd = cmdBuffer.trim();
      cmdBuffer = '';
      if (!cmd) { prompt(); return; }
      if (cmdHistory[0] !== cmd) cmdHistory.unshift(cmd);
      historyIndex = -1;
      runTerminalCommand(cmd);
    } else if (data === '\u007F') { // Backspace
      if (cmdBuffer.length > 0) {
        cmdBuffer = cmdBuffer.slice(0, -1);
        term.write('\b \b');
      }
    } else if (data === '\u0003') { // Ctrl+C
      term.write('^C\r\n'); cmdBuffer = ''; prompt();
    } else if (data === '\u001b[A') { // Up
      if (cmdHistory.length) {
        historyIndex = Math.min(historyIndex + 1, cmdHistory.length - 1);
        replaceLine(cmdHistory[historyIndex]);
      }
    } else if (data === '\u001b[B') { // Down
      if (historyIndex > 0) { historyIndex--; replaceLine(cmdHistory[historyIndex]); }
      else { historyIndex = -1; replaceLine(''); }
    } else if (code >= 32) {
      cmdBuffer += data;
      term.write(data);
    }
  });
}

function replaceLine(text) {
  term.write('\r\x1b[K');
  term.write('\x1b[38;5;35m$ \x1b[0m' + text);
  cmdBuffer = text;
}

function prompt() { term.write('\x1b[38;5;35m$ \x1b[0m'); }

async function runTerminalCommand(cmd) {
  try {
    const j = await call("shell", { cmd });
    if (j.ok) {
      if (j.out) term.write(j.out.replace(/\n/g, '\r\n'));
      if (j.rc !== 0) term.writeln(`\x1b[38;5;203mПроцесс завершился с кодом ${j.rc}\x1b[0m`);
      loadFileTree();
    } else {
      term.writeln('\x1b[38;5;203m' + (j.err || 'Ошибка выполнения') + '\x1b[0m');
    }
  } catch (e) {
    term.writeln('\x1b[38;5;203mОшибка: ' + e.message + '\x1b[0m');
  }
  prompt();
}

// --- Resizable panels ---
function initResizers() {
  const MIN = 160, MAX = 900;
  const root = document.documentElement;
  const savedSidebar = parseInt(localStorage.getItem('repodesk-sidebar-w') || '', 10);
  const savedChat = parseInt(localStorage.getItem('repodesk-chat-w') || '', 10);
  if (savedSidebar) root.style.setProperty('--sidebar-w', savedSidebar + 'px');
  if (savedChat) root.style.setProperty('--chat-w', savedChat + 'px');

  const startDrag = (kind, ev) => {
    ev.preventDefault();
    const isSidebar = kind === 'sidebar';
    const startX = ev.clientX;
    const el = document.querySelector(isSidebar ? '.sidebar' : '.chat-panel');
    const startW = el.getBoundingClientRect().width;
    const varName = isSidebar ? '--sidebar-w' : '--chat-w';
    const resizeEl = ev.currentTarget;
    resizeEl.classList.add('active');
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    const onMove = (e) => {
      const delta = isSidebar ? (e.clientX - startX) : (startX - e.clientX);
      const w = Math.max(MIN, Math.min(MAX, startW + delta));
      root.style.setProperty(varName, w + 'px');
      if (editor && editor.layout) { try { editor.layout(); } catch (_) {} }
    };
    const onUp = () => {
      resizeEl.classList.remove('active');
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
      const finalW = Math.round(el.getBoundingClientRect().width);
      localStorage.setItem(isSidebar ? 'repodesk-sidebar-w' : 'repodesk-chat-w', String(finalW));
      if (editor && editor.layout) { try { editor.layout(); } catch (_) {} }
    };
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
  };

  document.querySelectorAll('.resizer').forEach(r => {
    r.addEventListener('mousedown', (ev) => startDrag(r.dataset.resize, ev));
  });
}

// --- Инициализация ---
window.addEventListener("DOMContentLoaded", async () => {
  // Тема из localStorage (по умолчанию dark).
  let savedTheme = 'dark';
  try { savedTheme = localStorage.getItem('repodesk-theme') || 'dark'; } catch (_) {}
  applyTheme(savedTheme);

  // Вид IDE ↔ Чат
  let savedView = 'ide';
  try { savedView = localStorage.getItem('repodesk-view') || 'ide'; } catch (_) {}
  applyView(savedView);
  document.getElementById('tb-view').onclick = () => {
    applyView(document.body.dataset.view === 'chat' ? 'ide' : 'chat');
  };
  window.addEventListener('keydown', (e) => {
    if (e.ctrlKey && e.key === '`') {
      e.preventDefault();
      applyView(document.body.dataset.view === 'chat' ? 'ide' : 'chat');
    }
  });

  document.getElementById('tb-theme').onclick = () => {
    applyTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
  };

  initResizers();
  await syncConfigFromHost();
  loadFileTree();
  pollGoal(true);
  startGoalStream();
  document.getElementById('goal-pause').onclick = () => goalAction('goal_pause');
  document.getElementById('goal-resume').onclick = () => goalAction('goal_resume');
  document.getElementById('goal-stop').onclick = () => goalAction('goal_stop');
  document.getElementById('btn-diff').onclick = refreshDiff;

  initTerminal();
  document.getElementById('btn-clear-term').onclick = () => {
    if (term) { term.clear(); prompt(); }
  };
  
  // --- Сворачивание панелей ---
  const sidebar = document.getElementById('sidebar-panel');
  const chatPanel = document.getElementById('chat-panel');
  const collapseSidebarBtn = document.getElementById('btn-collapse-sidebar');
  const collapseChatBtn = document.getElementById('btn-collapse-chat');
  let sidebarRestoreBtn = null;

  const restoreSidebar = () => {
    sidebar.classList.remove('collapsed');
    if (sidebarRestoreBtn) { sidebarRestoreBtn.remove(); sidebarRestoreBtn = null; }
    if (editor && editor.layout) editor.layout();
  };

  collapseSidebarBtn.onclick = () => {
    sidebar.classList.add('collapsed');
    if (!sidebarRestoreBtn) {
      sidebarRestoreBtn = document.createElement('button');
      sidebarRestoreBtn.className = 'sidebar-restore';
      sidebarRestoreBtn.innerHTML = '▸';
      sidebarRestoreBtn.title = 'Развернуть проводник';
      sidebarRestoreBtn.onclick = restoreSidebar;
      document.body.appendChild(sidebarRestoreBtn);
    }
    if (editor && editor.layout) setTimeout(() => editor.layout(), 160);
  };

  collapseChatBtn.onclick = () => {
    chatPanel.classList.toggle('collapsed');
    collapseChatBtn.textContent = chatPanel.classList.contains('collapsed') ? '◂' : '▸';
    if (editor && editor.layout) setTimeout(() => editor.layout(), 160);
  };

  document.getElementById("btn-refresh").onclick = loadFileTree;
  document.getElementById("btn-open-folder").onclick = async () => {
    // Вызываем Python-функцию для выбора папки (pywebview API)
    if (window.pywebview && window.pywebview.api && window.pywebview.api.select_folder) {
      let dir = null;
      try { dir = await window.pywebview.api.select_folder(); }
      catch (e) { addChat('error', 'Диалог выбора папки: ' + e.message); return; }
      if (dir === null) { status('Выбор папки отменён'); return; }
      if (dir) {
        // Ждём завершения текущего автосохранения, иначе оно может писать
        // старые модели уже после смены папки.
        let waited = 0;
        while (autosaveInFlight && waited < 5000) {
          await new Promise(r => setTimeout(r, 50));
          waited += 50;
        }
        // Увеличиваем поколение ДО set_dir: любой in-flight autosave,
        // который всё ещё идёт, увидит смену и прервётся.
        folderGeneration += 1;
        const result = await call("set_dir", { dir });
        if (!result.ok) { addChat('error', result.err); return; }
        // Сбрасываем всё состояние, связанное со старой папкой, — иначе контекст
        // и модели укажут на файлы, которых больше нет.
        currentFile = null;
        selectedFiles.clear();
        knownModels.forEach(entry => { try { entry.model.dispose(); } catch (_) {} });
        knownModels.clear();
        lastSavedSnapshot = null;
        if (autosaveTimer) { clearTimeout(autosaveTimer); autosaveTimer = null; }
        autosaveInFlight = false;
        if (editor) editor.setValue('');
        renderContextList();
        const badge = document.getElementById('autosave-status');
        if (badge) { badge.textContent = 'автосохранение: вкл'; badge.style.color = 'var(--text-muted)'; }
        document.getElementById('current-file').textContent = 'Нет открытого файла';
        document.getElementById('chat').innerHTML = '';
        document.getElementById('git-diff').textContent = 'Пока не запрошены.';
        lastGoalStatus = 'idle';
        await pollGoal(true);
        loadFileTree();
      }
    } else {
      alert("Выбор папки доступен только в десктопном приложении.");
    }
  };
  document.getElementById("btn-save").onclick = saveFile;
  document.getElementById("btn-commit").onclick = manualCommit;
  document.getElementById("btn-context-clear").onclick = () => {
    selectedFiles.clear(); renderContextList(); loadFileTree();
  };
  document.getElementById("btn-context-load").onclick = loadContextToChat;
  document.getElementById("btn-send").onclick = sendChat;
  document.getElementById("btn-chat-stop").onclick = cancelChat;
  document.getElementById("chat-clear").onclick = clearChat;
  const chatInputEl = document.getElementById("chat-input");
  const autoGrowInput = () => {
    const manualH = parseInt(localStorage.getItem('repodesk-input-h') || '0', 10);
    chatInputEl.style.height = 'auto';
    const maxH = Math.round(window.innerHeight * 0.7);
    const contentH = chatInputEl.scrollHeight;
    const target = Math.min(Math.max(contentH, manualH || 0), maxH);
    chatInputEl.style.height = Math.max(22, target) + 'px';
  };
  chatInputEl.addEventListener('input', autoGrowInput);
  window.addEventListener('resize', autoGrowInput);
  // Восстанавливаем сохранённую вручную высоту поля.
  try {
    const savedH = parseInt(localStorage.getItem('repodesk-input-h') || '0', 10);
    if (savedH > 0) chatInputEl.style.height = Math.min(savedH, Math.round(window.innerHeight * 0.7)) + 'px';
  } catch (_) {}
  autoGrowInput();

  // Ручка сверху панели ввода: тянем вверх — растём, вниз — сжимаемся.
  const inputArea = document.querySelector('.chat-input-area');
  if (inputArea) {
    let dragging = false, startY = 0, startH = 0;
    const onMove = (e) => {
      if (!dragging) return;
      const dy = startY - (e.clientY ?? e.touches?.[0]?.clientY ?? 0);
      const maxH = Math.round(window.innerHeight * 0.7);
      const newH = Math.max(22, Math.min(startH + dy, maxH));
      chatInputEl.style.height = newH + 'px';
      try { localStorage.setItem('repodesk-input-h', String(newH)); } catch (_) {}
    };
    const onUp = () => {
      if (!dragging) return;
      dragging = false;
      inputArea.classList.remove('resizing');
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
    };
    inputArea.addEventListener('mousedown', (e) => {
      // Реагируем только на верхнюю ручку (первые 8px по вертикали).
      const rect = inputArea.getBoundingClientRect();
      if (e.clientY - rect.top > 10) return;
      e.preventDefault();
      dragging = true;
      startY = e.clientY;
      startH = chatInputEl.offsetHeight;
      inputArea.classList.add('resizing');
      window.addEventListener('mousemove', onMove);
      window.addEventListener('mouseup', onUp);
    });
  }
  chatInputEl.addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendChat().then(() => { chatInputEl.style.height = 'auto'; });
    }
  });

  // Автосохранение: onDidChangeModelContent вешается в require-колбэке, когда
  // Monaco реально создан. Здесь только периодическая страховка.
  setInterval(autosaveTick, 5000);
});
