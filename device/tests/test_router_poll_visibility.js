'use strict';
// The real router page runs against a fake browser and synthetic replies.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../monitor/web/router.html'), 'utf8');
const start = html.indexOf('// Keep router monitoring inactive');
const end = html.indexOf('</script>', start);
assert.ok(start >= 0 && end > start);
const parent = { postMessage() {} };
const listeners = {}, domEvents = {}, elements = new Map(), timers = new Map();
const requests = [], rendered = [];
let next = 0;
const element = (id) => {
  if (!elements.has(id)) elements.set(id, { disabled: false, addEventListener(kind, fn) { this[kind] = fn; } });
  return elements.get(id);
};
const clock = {
  window: { parent, addEventListener(k, fn) { listeners[k] = fn; } },
  document: { hidden: false, addEventListener(k, fn) { domEvents[k] = fn; } },
  setTimeout(fn, ms) { const id = ++next; timers.set(id, { fn, ms }); return id; },
  clearTimeout(id) { timers.delete(id); },
  AbortController, Date, $: element,
  fetch(url, { signal }) {
    return new Promise(resolve => requests.push({ url, signal, resolve }));
  },
  render(value) { rendered.push(value.name); },
};
vm.runInNewContext(html.slice(start, end), clock);
function visible(v) {
  listeners.message({ source: parent, origin: 'http://127.0.0.1:8090', data: { ts: 'sub', visible: v } });
}
function runNow() {
  for (const [id, task] of [...timers]) if (task.ms === 0) { timers.delete(id); task.fn(); }
}
const flush = () => new Promise(resolve => setImmediate(resolve));
const answer = (name) => ({ ok: true, json: async () => ({ ok: true, name }) });
(async () => {
  assert.equal(timers.size, 0); // hidden embedded prewarm
  visible(true); runNow();
  assert.equal(requests.length, 1);
  element('btnProbe').click(); runNow();
  assert.equal(requests.length, 1); // the probe waits for the outstanding read
  requests[0].resolve(answer('first')); await flush(); runNow();
  assert.equal(requests[1].url, '/api/router?probe=1');
  visible(false);
  assert.equal(requests[1].signal.aborted, true);
  visible(true); runNow();
  assert.equal(requests[2].url, '/api/router');
  requests[2].resolve(answer('current')); await flush();
  requests[1].resolve(answer('stale')); await flush();
  assert.deepEqual(rendered, ['first', 'current']);
  visible(false);
  assert.equal(timers.size, 0);
  assert.equal(element('btnProbe').disabled, false);
  console.log('Router monitor mock passed: prewarm, serialized probe, background cancellation, stale response rejected');
})().catch(error => { console.error(error); process.exitCode = 1; });
