// Run with: node device/tests/test_music_fm.js (no device, browser, credentials or network).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const file = require('node:path').join(__dirname, '../qqmusic/web/index.html');
const html = fs.readFileSync(file, 'utf8');
const code = html.slice(html.indexOf('const FM_LIMIT ='), html.indexOf('async function loadMine('));
const pending = [];
const box = { insertAdjacentHTML(where, text) { assert.equal(where, 'beforeend'); this.innerHTML += text; } };
const ctx = vm.createContext({
  document: { getElementById: id => id === 'fmSongsBox' ? box : {} },
  api: (path, body) => new Promise((resolve, reject) => {
    assert.equal(path, '/api/music/playlist/tracks');
    assert.equal(body.id, 'ncm:fm');
    pending.push({ first: !!body.first_batch, resolve, reject });
  }),
  accountEpoch: 0, awaitingAccount: false, fmReqSeq: 0, fmSongs: [], plTracksCache: new Map(),
  monoNow: () => 100, tracksSig: songs => songs.map(s => s.mid).join(),
  songRowHtml: (t, i) => i + ':' + t.mid + ';',
  renderSongRows: songs => { box.innerHTML = songs.map(ctx.songRowHtml).join(''); },
  syncEqState: () => {}
});
vm.runInContext(code, ctx);
const batch = (...ids) => ({ tracks: ids.map(id => ({ mid: 'ncm:' + id })) });
async function first(...ids) {
  const p = ctx.loadFmTab(true);
  const req = pending.shift();
  assert.equal(req.first, true);
  req.resolve(batch(...ids));
  await p;
  assert.equal(pending.length, 1);
  const follow = pending.shift();
  assert.equal(follow.first, false);
  return follow;
}
(async () => {
  const follow = await first(1, 2, 2, 3);
  assert.equal(box.innerHTML, '0:ncm:1;1:ncm:2;2:ncm:3;');
  const playing = ctx.fmSongs;
  await ctx.loadFmTab(false); // Revisiting the tab keeps its original fill alive.
  follow.resolve(batch(2, 4, 4, ...Array.from({ length: 16 }, (_, i) => i + 5)));
  await new Promise(setImmediate);
  assert.equal(ctx.fmSongs.length, 15);
  assert.equal(playing.length, 3);
  assert.equal(ctx.plTracksCache.get('ncm:fm').tracks, ctx.fmSongs);
  assert.equal(box.innerHTML, Array.from({ length: 15 }, (_, i) => i + ':ncm:' + (i + 1) + ';').join(''));

  const stale = await first(11);
  const retry = await first(22);
  stale.resolve(batch(12));
  retry.reject(new Error('mock timeout'));
  await new Promise(setImmediate);
  assert.equal(box.innerHTML, '0:ncm:22;');
  const old = await first(33);
  ++ctx.accountEpoch;
  old.resolve(batch(34));
  await new Promise(setImmediate);
  assert.equal(box.innerHTML, '0:ncm:33;');
  assert.equal(pending.length, 0);
  console.log('FM mock passed: first render, dedup, cap, cache, stale refresh/account, timeout, queue snapshot');
})().catch(err => { console.error(err); process.exitCode = 1; });
