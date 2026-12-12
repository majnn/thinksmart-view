// Offline exercise of the real microphone pointer handlers, including page replacement.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const src = fs.readFileSync(__dirname + '/../xiaozhi-client/web/v2/app.js', 'utf8');
function section(a, b) {
  const i = src.indexOf(a), j = src.indexOf(b, i);
  assert.ok(i >= 0 && j > i);
  return src.slice(i, j);
}
function mount(seed) {
  let timer;
  const events = {}, sent = [];
  const addEventListener = (k, f) => { events[k] = f; };
  const mic = { addEventListener, setPointerCapture() {}, classList: { add() {}, remove() {} } };
  const scope = vm.createContext({
    document: { addEventListener }, addEventListener, ui: { status: { connected: true } },
    window: { crypto: { getRandomValues: bytes => bytes.fill(seed) } },
    $: () => mic, renderStatus() {}, setTimeout(f) { timer = f; return 1; },
    clearTimeout() { timer = null; },
    fetch: async (path, opts) => sent.push({ path, keepalive: opts.keepalive, body: opts.body && JSON.parse(opts.body) }),
  });
  vm.runInContext(section('const pttPage', 'function renderAlarms') +
    section('function post(path, body)', "$('modelPill').addEventListener"), scope);
  return { sent, events, down: () => events.pointerdown({ preventDefault() {} }), hold: () => timer() };
}
const a = mount(1);
a.down(); a.events.pointerup();
assert.equal(a.sent[0].path, '/api/wake');
a.down(); a.hold(); a.events.pagehide(); a.events.pointerup();
assert.deepEqual(a.sent.map(x => x.path), ['/api/wake', '/api/ptt/start', '/api/ptt/stop']);
assert.equal(a.sent[2].keepalive, true);
assert.deepEqual(a.sent[1].body, a.sent[2].body);
const b = mount(2);
b.down(); b.hold(); b.events.blur();
assert.equal(b.sent[0].body.seq, 1);
assert.notEqual(a.sent[1].body.page, b.sent[0].body.page);
assert.equal(b.sent[1].path, '/api/ptt/stop');
assert.match(src, /snapshot\(s\) \{[^}]*cancelMicHold\(\);/);
console.log('PASS: tap, long press, pagehide, reload, blur, snapshot release');
