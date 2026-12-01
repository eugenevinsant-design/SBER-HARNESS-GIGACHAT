// UI behavior smoke checks without browser, CDN, or paid API.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const nodes = new Map();
function element(id = '') {
  return { id, value: '', checked: false, disabled: false, textContent: '', innerHTML: '',
    children: [], style: {}, classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    appendChild(child) { this.children.push(child); }, addEventListener() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
    remove() {}, focus() {} };
}
const document = {
  documentElement: { dataset: {} },
  body: { dataset: {} },
  getElementById(id) { if (!nodes.has(id)) nodes.set(id, element(id)); return nodes.get(id); },
  createElement() { return element(); }, querySelectorAll() { return []; }
};
const requests = [];
let responder = () => ({ ok: true, goal: { status: 'idle' }, files: [] });
const amd = (deps, callback) => {};
amd.config = () => {};
const domReadyHandlers = [];
// В браузере marked и hljs подключаются <script> до popup.js. В VM-контексте
// их нет, поэтому даём минимальные заглушки с нужным API.
const marked = {
  setOptions() {},
  parse(text) { return String(text ?? ''); },
};
const hljs = { getLanguage() { return null; }, highlight() { return { value: '' }; },
  highlightAuto(code) { return { value: code }; } };
const context = vm.createContext({ document, require: amd, console, marked, hljs,
  TextEncoder, TextDecoder,
  // setTimeout должен реально вызывать колбэк: syncConfigFromHost ждёт его
  // 3 секунды как fallback. setInterval — заглушка, тесту он не нужен.
  setTimeout: (fn, ms) => setTimeout(fn, Math.min(ms || 0, 50)),
  clearTimeout,
  setInterval: () => 0,
  window: { addEventListener(event, handler) {
    if (event === 'DOMContentLoaded') domReadyHandlers.push(handler);
  } },
  btoa: s => Buffer.from(s, 'binary').toString('base64'),
  atob: s => Buffer.from(s, 'base64').toString('binary'),
  escape, unescape, encodeURIComponent, decodeURIComponent,
  alert: message => { throw new Error(`Unexpected alert: ${message}`); },
  fetch: async (url, options) => {
    const request = JSON.parse(options.body); requests.push(request);
    return { ok: true, json: async () => responder(request) };
  }
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../extension/popup.js'), 'utf8'), context);
const run = code => vm.runInContext(code, context);
(async () => {
  document.getElementById('goal-max-calls').value = '30';
  document.getElementById('goal-max-tokens').value = '120000';
  document.getElementById('goal-max-minutes').value = '30';
  document.getElementById('allow-write').checked = true;
  document.getElementById('autonomous-mode').checked = true;
  document.getElementById('chat-input').value = 'Сделай проект';
  responder = request => request.method === 'goal_start'
    ? { ok: true, goal: { status: 'running', phase: 'GigaChat думает…', goal: request.params.goal,
      limits: request.params, calls: 0, tokens: 0 } }
    : { ok: true, files: [], diff: '' };
  await run('sendChat()');
  assert.equal(requests[0].method, 'goal_start');
  assert.equal(requests[0].params.goal, 'Сделай проект');
  assert.equal(document.getElementById('btn-send').disabled, true);
  assert.equal(document.getElementById('goal-pause').disabled, false);
  assert.equal(document.getElementById('btn-open-folder').disabled, true);
  assert.equal(document.getElementById('chat-input').value, '');
  run("renderGoal({status: 'paused', phase: 'На паузе', tasks: [{title: 'Сделать файл', status: 'done'}]})");
  assert.equal(document.getElementById('goal-resume').disabled, false);
  assert.equal(document.getElementById('btn-send').disabled, false);
  assert.match(document.getElementById('goal-progress').textContent, /✓ Сделать файл/);
  document.getElementById('chat-input').value = 'Новая цель';
  responder = request => request.method === 'goal_start' ? { ok: false, err: 'Нет разрешения' } : { ok: true, files: [], diff: '' };
  await run('sendChat()');
  assert.equal(document.getElementById('chat-input').value, 'Новая цель');
  assert.equal(document.getElementById('btn-send').disabled, false);
  run("chatBusy = true; renderGoal({status: 'idle'})");
  assert.equal(document.getElementById('btn-send').disabled, true);

  // --- Регрессия: goalState.status становится 'running' синхронно, до await goal_start.
  // Иначе autosaveTick в окне до первого pollGoal может записать поверх модели.
  document.getElementById('autonomous-mode').checked = true;
  document.getElementById('chat-input').value = 'Цель-гонка';
  run("goalState = { status: 'idle' }");
  const seenStatuses = [];
  responder = request => {
    if (request.method === 'goal_start') {
      // К моменту отправки запроса локальный статус уже должен быть 'running'.
      seenStatuses.push(run('goalState.status'));
      return { ok: true, goal: { status: 'running', phase: 'x', limits: request.params, calls: 0, tokens: 0 } };
    }
    return { ok: true, files: [], diff: '' };
  };
  await run('sendChat()');
  assert.equal(seenStatuses[0], 'running', 'goalState must be running before await goal_start');

  // --- Регрессия: при ошибке goal_start оптимистичный статус откатывается.
  document.getElementById('chat-input').value = 'Цель-ошибка';
  run("goalState = { status: 'paused' }");
  responder = request => request.method === 'goal_start'
    ? { ok: false, err: 'busy' }
    : { ok: true, files: [], diff: '' };
  await run('sendChat()');
  assert.equal(run('goalState.status'), 'paused', 'goalState must rollback on goal_start error');
  assert.equal(document.getElementById('btn-send').disabled, false);

  // --- Регрессия: автосохранение обходит ВСЕ грязные модели, а не только активную.
  // knownModels/editor объявлены через const/let внутри vm-контекста и не видны
  // как свойства `context`, поэтому работаем через run(...) и передаём моки внутрь.
  const modelA = { _v: 'a1', getValue() { return this._v; }, dispose() {} };
  const modelB = { _v: 'b1', getValue() { return this._v; }, dispose() {} };
  const fakeEditor = { _model: null, getModel() { return this._model; }, setModel(m) { this._model = m; },
    getValue() { return this._model ? this._model.getValue() : ''; } };
  context.__modelA = modelA;
  context.__modelB = modelB;
  context.__fakeEditor = fakeEditor;
  run('editor = __fakeEditor; chatBusy = false; goalState = { status: "idle" }; autosaveInFlight = false;');
  run('knownModels.clear(); knownModels.set("a.js", { model: __modelA, savedContent: "a0" }); knownModels.set("b.js", { model: __modelB, savedContent: "b0" });');
  document.getElementById('autosave').checked = true;
  const savedPaths = [];
  responder = request => {
    if (request.method === 'write') savedPaths.push(request.params.path);
    return { ok: true, files: [], diff: '' };
  };
  await run('autosaveTick()');
  savedPaths.sort();
  assert.deepEqual(savedPaths, ['a.js', 'b.js'],
    'autosave must save every dirty model, not just the active one');
  assert.equal(modelA._v, 'a1');
  assert.equal(modelB._v, 'b1');
  assert.equal(run('knownModels.get("a.js").savedContent'), 'a1');
  assert.equal(run('knownModels.get("b.js").savedContent'), 'b1');
  run('knownModels.clear(); editor = undefined;');

  // --- Регрессия: сброс состояния при смене папки (set_dir).
  // Обработчики (onclick у кнопок) вешаются только в DOMContentLoaded-колбэке.
  // В тестовом окружении событие не приходит, поэтому вызываем его вручную.
  assert.ok(domReadyHandlers.length >= 1, 'DOMContentLoaded handler must be captured on load');
  await domReadyHandlers[0]();
  assert.equal(typeof document.getElementById('btn-open-folder').onclick, 'function',
    'btn-open-folder onclick must be set after DOMContentLoaded');

  run("selectedFiles.clear(); selectedFiles.add('a.js'); selectedFiles.add('b.js'); lastSavedSnapshot = { path: 'a.js', content: 'x' }; currentFile = 'a.js'; autosaveTimer = null");
  responder = request => request.method === 'set_dir'
    ? { ok: true, base_dir: '/tmp/new' }
    : request.method === 'goal_status'
      ? { ok: true, goal: { status: 'idle' } }
      : { ok: true, files: [], diff: '' };
  run("window.pywebview = { api: { select_folder: async () => '/tmp/new' } }");
  await document.getElementById('btn-open-folder').onclick();
  assert.equal(run('selectedFiles.size'), 0, 'selectedFiles must be cleared on set_dir');
  assert.equal(run('lastSavedSnapshot'), null, 'lastSavedSnapshot must be cleared on set_dir');
  assert.equal(run('currentFile'), null, 'currentFile must be cleared on set_dir');

  // --- Переключение вида IDE ↔ Чат: body[data-view], кнопка и Ctrl+`.
  run("applyView('chat')");
  assert.equal(document.body.dataset.view, 'chat', 'applyView(chat) must set body.dataset.view');
  assert.equal(document.getElementById('tb-view').textContent, '⤢ IDE', 'button label flips in chat view');
  run("applyView('ide')");
  assert.equal(document.body.dataset.view, 'ide', 'applyView(ide) must set body.dataset.view');
  assert.equal(document.getElementById('tb-view').textContent, '⤢ Чат', 'button label flips in ide view');
  // onclick переключает вид туда-обратно.
  document.getElementById('tb-view').onclick && document.getElementById('tb-view').onclick();
  assert.equal(document.body.dataset.view, 'chat', 'onclick must toggle view');
  run("applyView('ide')");

  console.log('UI smoke checks passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
