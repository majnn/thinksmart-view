// Run with: node device/tests/test_music_ui.js (only VM, synthetic DOM and mocked responses).
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '../qqmusic/web/index.html'), 'utf8');
const scripts = Array.from(html.matchAll(/<script>([\s\S]*?)<\/script>/g), m => m[1]);
const assert = require('node:assert/strict');
function elements() {
  const ids = new Map();
  const noop = () => {};
  function getElementById(id) {
    if (!ids.has(id)) {
      let contents = '';
      const classes = new Set();
      ids.set(id, {
        classList: {add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c), toggle: (c, on) => on?classes.add(c):classes.delete(c)},
        addEventListener: noop, removeEventListener: noop, getAttribute: () => '', setAttribute: noop, removeAttribute: noop, appendChild: noop,
        querySelectorAll: () => [], querySelector: () => null, style: {setProperty: noop}, dataset: {}, children: [], value:'',
        insertAdjacentHTML(w, h) {contents+=h}, get textContent() {return contents}, set textContent(v) {contents = v}, get innerHTML() {return contents}, set innerHTML(v) {contents = v}
      });
    }
    return ids.get(id);
  }
  return {body: getElementById('body'), documentElement: getElementById('root'), hidden: false, visibilityState:'visible',
    addEventListener: noop, querySelector: () => null, querySelectorAll: () => [], getElementById};
}
const document = elements(), callbacks = new Map(), requests = [];
let timerId = 0;
const delays = new Map();
const timer = (fn, ms) => {callbacks.set(++timerId, fn);delays.set(timerId, ms);return timerId};
const cancel = id => callbacks.delete(id);
const ctx = vm.createContext({document, AbortController, performance, location: {hostname:'example.invalid'}, localStorage: {getItem: () => null},
  setTimeout: timer, clearTimeout: cancel, setInterval: timer, clearInterval: cancel, requestAnimationFrame: timer, cancelAnimationFrame: cancel, addEventListener: () => {}, console,
  fetch: (path, opts) => new Promise(resolve => requests.push({path, opts, reply: data => resolve({ok: true, json: async() => data})}))});
ctx.window = ctx;ctx.parent = ctx;ctx.name = 'ts-prewarm';ctx.URL = URL;
const run = code => vm.runInContext(code, ctx, {timeout: 1000});
run(scripts.find(code => code.includes('function pollStatus(')));

const drain = () => new Promise(resolve => setImmediate(resolve));
const request = endpoint => {
  let i = requests.findIndex(r => r.path.split('?')[0]==='/api/music/'+endpoint);
  assert.notEqual(i, -1,'Missing '+endpoint+' in '+requests.map(r => r.path));
  return requests.splice(i, 1)[0];
};
const status = user => ({queue: [], lyrics: [], netease_profile:user?{userId: user, nickname: user}: null});
async function poll(user) {
  const p = run('pollStatus(true)');
  request('status').reply(status(user));
  await p;
  assert.equal(document.body.classList.contains('disconnected'), false);
}
(async() => {
  assert.equal(requests.length, 0,'hidden prewarm must not issue requests');
  run('subVisible=true;pollStatus()');
  request('status').reply(status('A')); await drain();
  assert.equal(document.body.classList.contains('disconnected'), false);
  request('playlists').reply({playlists: [{id:'ncm:1', name:'Liked A', source:'网易云'}, {id:'ncm:9', name:'Radar'}]}); await drain();
  const oldLiked = request('playlist/tracks');
  assert.equal(JSON.parse(oldLiked.opts.body).id, 'ncm:1');
  assert.equal(requests.length, 0,'no playlist tracks for hidden shelves');
  console.log('PASS prewarm, favorites first and hidden shelves');

  const oldDaily = run('loadDailyTab(true)'), oldFm = run('loadFmTab(true)'), oldMine = run('selectMyPlaylist("ncm:8","A")');
  const da = request('playlist/tracks'), fm = request('playlist/tracks'), pl = request('playlist/tracks');
  assert.equal(JSON.parse(fm.opts.body).first_batch, true);
  run('state.track={mid:"ncm:42"}; favMid="ncm:42"; favLiked=false');
  const oldFav = run('toggleFav()'), fav = request('fav');
  const oldPlaylists = run('loadMine(true)'), oldShelf = request('playlists');
  await poll('B');
  const shelf = request('playlists');
  shelf.reply({playlists: [{id:'ncm:2', name:'Liked B', source:'网易云'}]}); await drain();
  request('playlist/tracks').reply({tracks: [{mid:'ncm:22', title:'B'}]}); await drain();
  for (const x of [oldLiked, da, fm, pl]) x.reply({tracks: [{mid:'ncm:11', title:'A'}]});
  oldShelf.reply({playlists: [{id:'ncm:1', name:'Liked A'}]});
  fav.reply({ok: true, liked: true});
  await Promise.all([oldDaily, oldFm, oldMine, oldFav, oldPlaylists]); await drain();
  assert.equal(run('likedSongs[0].mid'),'ncm:22');
  assert.equal(run('myPlaylists[0].id'),'ncm:2');
  assert.equal(run('dailySongs.length+fmSongs.length+myPlaylistSongs.length'), 0);
  assert.equal(run('favLiked'), null);
  assert.equal(run('Array.from(plTracksCache.keys()).join()'),'ncm:2');
  assert.equal(run('accountEpoch'), 1);
  console.log('PASS stale liked, daily, FM, playlist tracks, playlists, favorite');

  run("switchTab('account');showLoginPanel()");
  const qrA = request('qr/create');
  run('cancelSwitchAccount()');
  assert(qrA.opts.signal.aborted);
  qrA.reply({ok: true, qr_img:'data:image/png;base64,AAAA', qrsig:'A'}); await drain();
  assert.equal(run('currentQrsig'), '');
  assert.equal(run('qrCreating'), false);
  run("showLoginPanel()");
  request('qr/create').reply({ok: true, qr_img:'data:image/png;base64,AAAA', qrsig:'B'}); await drain();
  const checking = callbacks.get(run('qrTimer'))();
  const chk = request('qr/check');
  run("startQr()");
  const fresh = request('qr/create');
  assert.equal(JSON.parse(fresh.opts.body).mode,'netease');
  assert(chk.opts.signal.aborted);
  chk.reply({ok: true, code: 0}); await checking;
  assert.equal(run('accountEpoch'), 1);
  fresh.reply({ok: true, qr_img:'data:image/png;base64,AAAA', qrsig:'C'}); await drain();
  assert.equal(run('currentQrsig'),'C');
  run("switchTab('queue')");
  assert.equal(run('qrTimer'), null);
  assert.equal(run('currentQrsig'),'');
  console.log('PASS cancel pending QR creation, refresh QR during check and leave account tab');
  run("switchTab('account');showLoginPanel()");
  request('qr/create').reply({ok: true, qr_img:'data:image/png;base64,AAAA', qrsig:'D'}); await drain();
  const good = callbacks.get(run('qrTimer'))();
  request('qr/check').reply({ok: true, code: 0}); await drain();
  assert.equal(run('awaitingAccount'), true);
  assert.equal(run('plTracksCache.size'), 0);
  request('status').reply(status('B')); await good; await drain();
  assert.equal(run('accountEpoch'), 2);
  assert.equal(run('awaitingAccount || forceShowLogin || qrCreating'), false);
  request('playlists').reply({playlists: []}); await drain();
  await run("logoutAccount()");
  const logout = run("logoutAccount()");
  const outgoing = request('logout');
  assert.equal(JSON.parse(outgoing.opts.body).platform, 'netease');
  outgoing.reply({ok: true}); await drain();
  request('status').reply(status(null)); await logout; await drain();
  assert.equal(run('accountEpoch'), 3);
  assert.equal(run('myPlaylists.length+likedSongs.length+fmSongs.length+dailySongs.length'), 0);
  console.log('PASS same-ID QR login and logout');

  const input = document.getElementById('ncmApiInput');
  assert.equal(document.getElementById('loginPanelContainer').style.display,'grid');
  input.value = 'bad url';
  await run('saveNeteaseApiUrl()');
  assert(document.getElementById('ncmApiStatus').classList.contains('error'));
  input.value = 'http://router.invalid:3000';
  const cfg = run('saveNeteaseApiUrl()');
  const config = request('netease/config');
  assert.equal(JSON.parse(config.opts.body).api_url, input.value);
  config.reply({ok: true, login_reset:true, netease_api_url:input.value});
  await drain();
  request('status').reply(status(null));
  await cfg;
  assert.match(document.getElementById('ncmApiStatus').textContent, /重新扫码/);
  run("switchTab('queue')");
  console.log('PASS API address editable before login, validation and login-reset notice');

  const handRefresh = run('loadMine(true,true)');
  const manual = requests.find(r => r.path.endsWith('playlists?refresh=1'));
  assert(manual);
  manual.reply({playlists: [], usb_tracks:[{is_local:true, title:'local test', url:'/mnt/usb/test'}]});
  await handRefresh;
  run("switchTab('mine')");
  assert.equal(run('selectedPlId'),'usb');
  assert.equal(run('myPlaylistSongs[0].title'),'local test');
  run("switchTab('queue')");
  const rows = Array.from({length: 500}, (_, i) => document.getElementById('test-'+i));
  let prev = -1;
  for (const idx of [0, 1, 2, 490, 14, 0, 499]) {
    ctx.updatePastLyrics(rows, prev, idx);
    assert.equal(rows.filter(el => el.classList.contains('past')).length, idx);
    prev = idx;
  }
  console.log('PASS explicit server refresh and 500-line lyric forward/backward jumps');

  run('state.track={title:"Test"}; state.duration=100; applyPlayingUi(true)');
  const firstDeadline = run('thAutoTimer');
  run('armTheaterAuto()');
  assert(!callbacks.has(firstDeadline));
  const idle = run('thAutoTimer');
  assert.equal(delays.get(idle), 20000);
  for (let i = 0;i<25;i++) {
    run('applyPlayingUi(true)');
    assert.equal(run('thAutoTimer'), idle);
  }
  callbacks.get(idle)();
  assert.equal(run('theaterOpen'), true);
  const base = document.getElementById('lyricsBox');
  const screen = document.getElementById('thLyricsBox');
  const previous = base.innerHTML;
  run('renderLyrics([{time:0,text:"old line"}],0,"one")');
  assert.match(screen.innerHTML, /old line/);
  run('renderLyrics([],0,"two")');
  assert.match(screen.innerHTML, /暂无歌词/);
  assert.equal(base.innerHTML, previous);
  run('state.track.is_live=true;renderLyrics([],0,"three")');
  assert.match(screen.innerHTML, /实时广播/);
  run('state.ambient={name:"wind"};renderLyrics([],0,"four")');
  assert.equal(run('theaterOpen'), false);
  assert.match(base.innerHTML, /wind/);
  run('state.ambient=null;state.track=null;applyPlayingUi(false)');
  assert.equal(run('thAutoTimer'), 0);
  console.log('PASS auto theater deadline, one visible lyrics pane, no lyrics, radio and soundscape');

  const home = fs.readFileSync(path.join(__dirname, '../home/web/index.html'), 'utf8');
  const sleep = vm.createContext({
    $: document.getElementById, setDisp: (el, value) => el.display = value, sceneSvg: () => ''
  });
  const snippet = (from, to) => home.slice(home.indexOf(from), home.indexOf(to, home.indexOf(from)));
  vm.runInContext(snippet('const esc = s =>', '\n')+'\n'+snippet('let spLists =', 'const SP_MORNING'), sleep);
  sleep.updateSleepLists([{id:'123', name:'Legacy'}, {id:'ncm:72', name:'A & B'}]);
  const tiles = document.getElementById('spMusic').innerHTML;
  assert.match(tiles, /pl:ncm:72/);
  assert.match(tiles, /A &amp; B/);
  assert.doesNotMatch(tiles, /Legacy/);
  sleep.updateSleepLists([]);
  assert.equal(document.getElementById('spMusicGroup').display,'none');
  console.log('PASS sleep tiles: valid IDs only, escaped names, ambient fallback');
})().catch (e => { console.error(e); process.exitCode = 1; });
