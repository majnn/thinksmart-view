'use strict';
// Run the shipping admin JS against synthetic UI events and deferred API responses.
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '../admin/web/index.html'), 'utf8');
const script = html.slice(html.lastIndexOf('<script>') + 8, html.lastIndexOf('</script>'));
new vm.Script(script);
function part(from, to) {
  const i = script.indexOf(from), j = script.indexOf(to, i + from.length);
  assert.ok(i >= 0 && j > i, from);
  return script.slice(i, j);
}
const listeners = {}, nodes = {}, timers = new Map(), requests = [], notes = [];
let next = 0;
const $ = id => nodes[id] ||= {
  id, hidden: false, open: false, value: '', innerHTML: '', textContent: '',
  addEventListener(name, fn) { this[name] = fn; },
  closest(sel) { return sel === '#cfgNcmCard' && id === 'btnSaveNcmApi' ? this : null; },
};
const context = vm.createContext({
  $, loggedIn: true, cur: 'cfg', AbortController, performance, TypeError,
  cfgUi: { tab: 'voice', memDevice: 'default' }, cfgState: null, clash: {},
  document: { hidden: false, addEventListener(k, fn) { listeners[k] = fn; } },
  syncWanUi() {}, syncCfgDirty() {}, esc: String, fmtSize: String, fmtSpeed: String,
  toast(note) { notes.push(note); }, loadBackupInfo() {},
  setTimeout(fn, ms) { const id = ++next; timers.set(id, { fn, ms }); return id; },
  clearTimeout(id) { timers.delete(id); },
  fetch(url, opts) { return new Promise(resolve => requests.push({ url, opts, resolve })); },
});
const run = code => vm.runInContext(code, context);
run([
  part('async function api(', 'let toastT ='),
  part('let settingsRead =', 'function syncCfgDirty()'),
  part('function setCfgDirty(', '(() => {'),
  part('async function runBtnSave(', 'function numOr('),
  part("if ($('btnSaveNcmApi'))", "$('btnSaveQqQuality').addEventListener"),
  part('function fmtChatTime(', "$('btnClearModelChat').addEventListener"),
  part('function stopCallLearnPoll()', 'function renderAsrRecent('),
  part('function clashStopTimers()', 'function closeClashFull()'),
  part('async function pollConns()', 'function parseIsoMs('),
  part('let npState =', 'async function npCtl('),
  part('let npT =', 'function refreshCfgOrClash()'),
  // The real renderer is large. Exercise its original field and dirty-state paths.
  'function renderSettings(j, keep) { const ex = j.extra;',
  part('const ncm = ex.netease', "$('ncmStatePill').className"),
  part('for (const g of [...cfgDirty])', '/* 保存操作 */'),
].join('\n'));
function reply(req, obj) {
  req.resolve({ status: 200, ok: true, text: async () => JSON.stringify(obj) });
}
const snapshot = value => ({ ok: true, voice: {}, llm: {}, extra: { netease: { api_url: value } } });
const flush = () => new Promise(resolve => setImmediate(resolve));
function fire(ms) {
  const entry = [...timers].find(([, t]) => t.ms === ms);
  assert.ok(entry, 'expected timer ' + ms);
  timers.delete(entry[0]);
  return entry[1].fn();
}
(async () => {
  const loading = context.loadSettings();
  reply(requests.at(-1), snapshot('before')); await loading;
  assert.deepEqual(requests.map(r => r.url), ['api/settings']);
  const save = $('btnSaveNcmApi'), field = $('ncmApiUrl');
  const launch = () => save.click({ currentTarget: save });
  field.value = 'A'; context.setCfgDirty('netease', true);
  const first = launch();
  field.value = 'B'; context.setCfgDirty('netease', true);
  reply(requests.at(-1), snapshot('A')); await first;
  assert.equal(field.value, 'B'); assert.equal(run("cfgDirty.has('netease')"), true);
  assert.match(notes.at(-1), /尚未保存/);
  const broken = launch();
  requests.at(-1).resolve({ ok: true, status: 200, text: async () => '{' });
  await broken;
  assert.equal(field.value, 'B'); assert.equal(run("cfgDirty.has('netease')"), true);
  assert.match(notes.at(-1), /不完整/);
  const slow = context.api('slow', { timeout: 5 });
  const slowReq = requests.at(-1);
  let release;
  slowReq.resolve({ ok: true, status: 200, text: () => new Promise(r => { release = r; }) });
  await flush(); fire(5); assert.ok(slowReq.opts.signal.aborted); release('{}');
  await assert.rejects(slow, /等太久/);
  const oldRead = context.loadSettings(), old = requests.at(-1);
  const second = launch(); reply(requests.at(-1), snapshot('B')); await second;
  reply(old, snapshot('old')); await oldRead;
  assert.equal(field.value, 'B'); assert.equal(run('cfgDirty.size'), 0);
  console.log('PASS draft revision, malformed JSON, body timeout and stale configuration');

  context.cfgUi.tab = 'llm';
  const card = $('cfgChatHistCard'); card.open = true; card.toggle();
  const req = requests.at(-1);
  assert.match(req.url, /chat\/history.*limit=60/);
  card.open = false; card.toggle(); assert.ok(req.opts.signal.aborted);
  reply(req, { models: [{ entry: 'old' }] }); await flush();
  assert.equal(context.cfgUi.chatHist, null);
  card.open = true; card.toggle(); reply(requests.at(-1), { models: [] }); await flush();
  const count = notes.length;
  const refresh = $('btnReloadChatHist').click();
  reply(requests.at(-1), { ok: false }); await refresh;
  assert.match($('chatHistMeta').textContent, /失败/); assert.equal(notes.length, count);
  console.log('PASS demand-only history, cancellation and truthful refresh status');

  context.renderCallLearnState({ active: true, seconds_left: 30 });
  const poll = fire(2000);
  assert.equal(requests.at(-1).url, 'api/settings/call-learning');
  reply(requests.at(-1), { ok: false }); await poll;
  const retry = fire(5000); reply(requests.at(-1), { learning: { active: false } }); await retry;
  assert.equal(timers.size, 0);
  console.log('PASS lean call-learning poll and recovery');

  context.cfgUi.tab = 'clash'; $('clashFull').hidden = true;
  const one = context.pollConns(), conn = requests.at(-1);
  await context.pollConns(); assert.equal(requests.at(-1), conn);
  assert.ok(![...timers.values()].some(t => t.ms === 2000));
  reply(conn, { connections: [1] }); await one;
  const late = fire(2000), pending = requests.at(-1);
  context.document.hidden = true; context.syncTimers();
  assert.ok(pending.opts.signal.aborted);
  reply(pending, { connections: [] }); await late;
  assert.equal($('stConn').textContent, '1 个');
  assert.equal(timers.size, 0);
  context.document.hidden = false; context.cur = 'songs';
  const playing = context.loadNowPlaying(), track = requests.at(-1);
  await context.loadNowPlaying(); assert.equal(requests.at(-1), track);
  context.cur = 'cfg'; context.syncTimers();
  assert.ok(track.opts.signal.aborted);
  reply(track, { playing: true, title: 'old' }); await playing;
  assert.equal($('npTitle').textContent, ''); assert.equal(timers.size, 0);
  console.log('PASS serialized network/music polling and stale response rejection');
})().catch(err => { console.error(err); process.exitCode = 1; });
