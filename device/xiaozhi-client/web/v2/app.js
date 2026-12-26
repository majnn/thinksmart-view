// The kiosk's base page (127.0.0.1:8090). It renders what the voice client streams on /events and sends the buttons back.
// 2026-11-25 (Claude, the user's decision): 小麦 has no page of its own any more. Waking it shows the capsule and its
// cards over whatever is on screen (home_overlay.js reads #messages and the events from here); this page keeps the settings
// (with the conversation as one of its sections), the model sheet, Wi-Fi, the ringing alarm, toasts and the volume bar, and
// a base screen for when the home page cannot be reached.
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const pad = n => String(n).padStart(2, '0');
const WEEK = '日一二三四五六';
const ui = {
  status: { state: 'idle', connected: false, uploading: false },
  models: { current: null, options: [] },
  thread: { entry: null, messages: [] },
  ptt: false,
  alarms: { synced: true, items: [], missed: [], ringing: null, volume: 70, tone: 'coffee', tones: {} },
  bluetooth: null,
  airplay: null,
};

const SUGGEST = [
  ['今天天气怎么样？', 'ms', '<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M4.6 4.6L6 6M18 18l1.4 1.4M2.5 12h2M19.5 12h2M4.6 19.4L6 18M18 6l1.4-1.4"/>'],
  ['放首周杰伦的歌', 'mu', '<path d="M9 18V6l11-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="17.5" cy="16" r="2.5"/>'],
  ['开始专注 25 分钟', 'fo', '<circle cx="12" cy="13.5" r="7"/><path d="M12 10v3.5l2.5 1.5M9.5 3h5"/>'],
  ['服务器状态都正常吗', 'sv', '<rect x="4" y="4" width="16" height="7" rx="2"/><rect x="4" y="13" width="16" height="7" rx="2"/><path d="M8 7.5h.01M8 16.5h.01"/>'],
];

/* ---- clock ---- */
let _xzClockMin = -1;
function tick() {
  const now = new Date();
  _xzClockMin = Math.floor(now.getTime() / 60000);
  const hm = pad(now.getHours()) + ':' + pad(now.getMinutes());
  for (const id of ['setClock', 'bigTime', 'ringTime']) if ($(id).textContent !== hm) $(id).textContent = hm;
  const day = `${now.getMonth() + 1}月${now.getDate()}日 星期${WEEK[now.getDay()]}`;
  if ($('bigDate').textContent !== day) $('bigDate').textContent = day;
}

/* ---- sound level for the capsule's wave ---- */
// The mic level (RMS) in decibels, so a quiet voice visibly moves the wave. Measured on the device
// (2026-11-01, 9 listening turns): room noise -74..-80 dBFS with rare blips to -62, normal speech -60..-42 dBFS.
// Noise stays 0, a quiet voice (-55) reaches ~30%, a normal one (-45) ~58%, a loud one (-30) 100%.
const MIC_FLOOR = -66, MIC_FULL = -30;   // dBFS
const micLevel = rms => Math.min(1, Math.max(0, (20 * Math.log10(rms + 1e-6) - MIC_FLOOR) / (MIC_FULL - MIC_FLOOR)));

/* ---- status ---- */
function modelName() {
  const cur = ui.models.current;
  return cur ? cur.label : '模型';
}
const shownState = () => (ui.ptt ? 'listening' : ui.status.state);
// the capsule and its notices (home_overlay.js) read the same data
window.__tsUi = ui;
const uiChanged = () => { try { window.dispatchEvent(new CustomEvent('ts-ui-data')); } catch (e) { /* no overlay */ } };

const SAY = { idle: '说话', connecting: '正在连接', listening: '在听', thinking: '在想', speaking: '插一句' };
function renderStatus() {
  const shown = shownState(), micOff = ui.status.mic === false;
  document.body.dataset.state = shown;
  $('sayText').textContent = ui.ptt ? '松开发送' : micOff && shown === 'idle' ? '麦克风已关' : SAY[shown] || '说话';
  $('btnMic').classList.toggle('live', shown === 'listening');
  $('btnMic').classList.toggle('off', micOff);
  renderPending();
  renderBright();
  renderScreensaver();
  renderScreenOff();
  renderVol();
  renderUpdate();
  uiChanged();
}

/* ---- models ---- */
const logoSrc = m => (m && m.logo ? `/static/logos/${m.logo}.svg` : '');

function renderModels() {
  const cur = ui.models.current;
  $('pillLogo').src = logoSrc(cur);
  $('pillLabel').textContent = cur ? cur.label : '选择模型';
  $('pillModel').textContent = cur ? (cur.model || cur.company || '') : '';
  $('setModelName').textContent = cur ? cur.label : '选择模型';
  const grid = $('grid');
  grid.textContent = '';
  for (const m of ui.models.options) {
    const on = cur && cur.entry === m.entry;
    const b = document.createElement('button');
    b.className = 'card' + (on ? ' on' : '');
    b.innerHTML = `<img class="tile" src="${esc(logoSrc(m))}" alt="">` + (on ? '<span class="badge">使用中</span>' : '') +
      `<span><b>${esc(m.label)}</b><small>${esc(m.model || '')}</small><small class="co">${esc(m.company || '')}</small></span>`;
    b.addEventListener('click', () => switchModel(m));
    grid.appendChild(b);
  }
  renderHead();
}

function syncSheetOpenClass() {
  document.body.classList.toggle('sheet-open', !!($('wifi')?.classList.contains('on') || $('sheet')?.classList.contains('on')));
}

function openSheet(on) {
  $('sheet').classList.toggle('on', on);
  syncSheetOpenClass();
}

// The page switches at once and the hub catches up; if it fails, back to what the client last said.
// While a switch is on its way, the client's events about the old model don't flip the page back.
const server = { models: null, thread: null };
const seenThreads = {};   // entry -> the client's messages for that model, shown at once when switching to it
let switching = null;

async function switchModel(m) {
  openSheet(false);
  if (ui.models.current && ui.models.current.entry === m.entry) return;
  switching = m.entry;
  ui.models = Object.assign({}, ui.models, { current: m });
  ui.thread = { entry: m.entry, messages: seenThreads[m.entry] || [] };
  renderModels(); renderThread(); renderStatus();
  let error = null;
  try {
    const r = await (await fetch('/api/model', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                 body: JSON.stringify({ kind: m.kind, vendor: m.vendor, entry: m.entry }) })).json();
    if (r.ok === false) error = r.error || '切换失败';
  } catch (e) {
    error = '切换失败：客户端没有响应';
  }
  if (switching !== m.entry) return;   // another switch since
  switching = null;
  if (error) {
    if (server.models) ui.models = server.models;
    if (server.thread) ui.thread = server.thread;
    renderModels(); renderThread(); renderStatus();
  }
  toast(error || `已切换到 ${m.label}`, error ? 'error' : '');
}

/* ---- orientation-aware sheet touch scroll & smart range sliders ---- */
function sheetPoint(cx, cy) {
  const root = document.documentElement;
  if (!root.classList.contains('ts-portrait')) return { x: cx, y: cy };
  if (root.classList.contains('ts-rot270')) return { x: window.innerHeight - cy, y: cx };
  return { x: cy, y: window.innerWidth - cx };
}
function sliderValueFromEvent(el, e) {
  const r = el.getBoundingClientRect(), padPx = Number(el.dataset.pad) || 24;
  const min = el.min !== '' ? Number(el.min) : 0, max = el.max !== '' ? Number(el.max) : 100;
  const root = document.documentElement;
  let f = 0;
  if (root.classList.contains('ts-portrait') && r.height > r.width) {
    const raw = root.classList.contains('ts-rot270') ? (r.bottom - e.clientY - padPx) : (e.clientY - r.top - padPx);
    f = raw / Math.max(1, r.height - padPx * 2);
  } else {
    f = (e.clientX - r.left - padPx) / Math.max(1, r.width - padPx * 2);
  }
  return Math.round(min + Math.max(0, Math.min(1, f)) * (max - min));
}
// the filled part ends at the middle of the handle (28 px wide)
function setBarPos(el, v) {
  const min = el.min !== '' ? Number(el.min) : 0, max = el.max !== '' ? Number(el.max) : 100;
  const ratio = max > min ? Math.max(0, Math.min(1, ((v != null ? v : min) - min) / (max - min))) : 0;
  el.style.setProperty('--pos', `calc(14px + (100% - 28px) * ${ratio})`);
}

const elTarget = e => { const t = e && e.target; return t && t.nodeType === 3 ? t.parentElement : t; };
let sheetPs = null, sheetPsRaf = 0, sheetMomRaf = 0, sheetClickBlockUntil = 0, activeSliderDrag = false, touchLockOn = false;
function _onActiveTouchMove(e) {
  const t = elTarget(e);
  if (!e.cancelable || !t || !t.closest || !(t.closest('.sheet.on') || t.closest('.app'))) return;
  if (activeSliderDrag || (sheetPs && sheetPs.active)) e.preventDefault();
}
function setTouchMoveLock(on) {
  const next = !!on;
  if (next === touchLockOn) return;
  touchLockOn = next;
  if (next) addEventListener('touchmove', _onActiveTouchMove, { capture: true, passive: false });
  else removeEventListener('touchmove', _onActiveTouchMove, true);
}
function stopSheetScroll(clearActive = true) {
  if (sheetPsRaf) { cancelAnimationFrame(sheetPsRaf); sheetPsRaf = 0; }
  if (sheetMomRaf) { cancelAnimationFrame(sheetMomRaf); sheetMomRaf = 0; }
  if (clearActive) {
    sheetPs = null;
    if (!activeSliderDrag) setTouchMoveLock(false);
  }
}
function findSheetScroller(t) {
  for (let n = (t && t.nodeType === 3 ? t.parentElement : t); n && n.nodeType === 1; n = n.parentElement) {
    if ((n.classList && (n.classList.contains('sheet') || n.classList.contains('app'))) || n.id === 'tsVoiceCard') break;
    const cs = getComputedStyle(n);
    if ((cs.overflowY === 'auto' || cs.overflowY === 'scroll') && n.scrollHeight > n.clientHeight + 2) return n;
  }
  return null;
}
(function initSheetTouchScroll() {
  const flush = p => {
    if (!p || !p.active || p.goal == null) return;
    p.el.scrollTop = p.goal;
    if (p.el.scrollLeft) p.el.scrollLeft = 0;
    p.goal = null;
  };
  addEventListener('pointerdown', e => {
    stopSheetScroll(true);
    sheetClickBlockUntil = 0;
    if (e.button != null && e.button > 0) return;
    const t = elTarget(e);
    if (!t || !t.closest || t.closest('.tskb-dock')) return;
    const sh = t.closest('.sheet.on') || (document.documentElement.classList.contains('ts-portrait') && (t.closest('.app') || t.closest('#tsVoiceCard.show')));
    if (!sh || t.closest('input[type="text"], input[type="url"], input[type="password"], input[type="search"], input[type="range"], .bar, textarea, input[data-rc-range]')) return;
    const sc = findSheetScroller(t);
    if (!sc) return;
    const pt = sheetPoint(e.clientX, e.clientY);
    sheetPs = { el: sc, id: e.pointerId, x0: pt.x, y0: pt.y, ly: pt.y, lt: performance.now(), st0: sc.scrollTop, active: false, v: 0, goal: null };
  }, true);
  addEventListener('pointermove', e => {
    if (activeSliderDrag) { stopSheetScroll(true); return; }
    const p = sheetPs;
    if (!p || e.pointerId !== p.id) return;
    const pt = sheetPoint(e.clientX, e.clientY);
    const dx = pt.x - p.x0, dy = pt.y - p.y0;
    if (!p.active) {
      if (Math.max(Math.abs(dx), Math.abs(dy)) < 8) return;
      if (Math.abs(dy) < Math.abs(dx) * 0.9) { sheetPs = null; return; }
      p.active = true;
      setTouchMoveLock(true);
      p.el.style.scrollBehavior = 'auto';
      p.x0 = pt.x; p.y0 = pt.y; p.ly = pt.y; p.lt = performance.now(); p.st0 = p.el.scrollTop;
      return;
    }
    p.goal = p.st0 - (pt.y - p.y0);
    if (!sheetPsRaf) sheetPsRaf = requestAnimationFrame(() => { sheetPsRaf = 0; if (sheetPs === p) flush(p); });
    const now = performance.now(), dt = now - p.lt;
    if (dt > 0) {
      const v = (pt.y - p.ly) / dt;
      p.v = dt > 80 ? v : p.v * 0.4 + v * 0.6;
    }
    p.ly = pt.y; p.lt = now;
    if (e.cancelable) e.preventDefault();
  }, { capture: true, passive: false });
  function endSheetScroll(e, cancelled) {
    const p = sheetPs;
    if (!p || e.pointerId !== p.id) return;
    sheetPs = null;
    if (!activeSliderDrag) setTouchMoveLock(false);
    if (sheetPsRaf) { cancelAnimationFrame(sheetPsRaf); sheetPsRaf = 0; }
    if (!p.active) return;
    flush(p);
    sheetClickBlockUntil = performance.now() + 360;
    if (cancelled || performance.now() - p.lt > 90) return;
    let v = Math.max(-4, Math.min(4, p.v || 0));
    if (Math.abs(v) < 0.3) return;
    const el = p.el;
    let last = performance.now();
    const step = now => {
      const dt = Math.min(34, now - last); last = now;
      v *= Math.pow(0.935, dt / 16);
      el.scrollTop -= v * dt;
      sheetMomRaf = Math.abs(v) > 0.04 ? requestAnimationFrame(step) : 0;
    };
    sheetMomRaf = requestAnimationFrame(step);
  }
  addEventListener('pointerup', e => endSheetScroll(e, false), true);
  addEventListener('pointercancel', e => endSheetScroll(e, true), true);
  addEventListener('click', e => {
    if (sheetClickBlockUntil && performance.now() < sheetClickBlockUntil) {
      e.stopPropagation();
      e.preventDefault();
    }
    sheetClickBlockUntil = 0;
  }, true);
})();

function bindSmartSlider(el, onScrub, onCommit) {
  if (!el) return;
  let st = null;
  function detach() {
    removeEventListener('pointermove', onMove, true);
    removeEventListener('pointerup', onUp, true);
    removeEventListener('pointercancel', onCancel, true);
    removeEventListener('blur', abortDrag);
    el.removeEventListener('lostpointercapture', onCancel);
  }
  function abortDrag() {
    if (!st) return;
    const cur = st;
    st = null;
    detach();
    activeSliderDrag = false;
    setTouchMoveLock(false);
    try { el.releasePointerCapture(cur.id); } catch (err) {}
    if (cur.mode === 'drag') onCommit(cur.val);
  }
  function onMove(e) {
    if (!st || e.pointerId !== st.id) return;
    if (!el.isConnected || el.disabled) { abortDrag(); return; }
    if (e.cancelable) e.preventDefault();
    if (st.sc && st.sc.scrollTop !== st.scTop) st.sc.scrollTop = st.scTop;
    const next = sliderValueFromEvent(el, e);
    if (next !== st.val) {
      st.val = next;
      onScrub(next);
    }
  }
  function finish(e, cancelled) {
    if (!st || e.pointerId !== st.id) return;
    const cur = st;
    st = null;
    detach();
    activeSliderDrag = false;
    setTouchMoveLock(false);
    try { el.releasePointerCapture(e.pointerId); } catch (err) {}
    const finalVal = (cancelled || !el.isConnected || el.disabled) ? cur.val : sliderValueFromEvent(el, e);
    if (finalVal !== cur.val) onScrub(finalVal);
    onCommit(finalVal);
  }
  function onUp(e) { finish(e, false); }
  function onCancel(e) { finish(e, true); }
  el.addEventListener('mousedown', e => { if (e.button === 0) e.preventDefault(); });
  el.addEventListener('pointerdown', e => {
    if (st || e.isPrimary === false || (e.button != null && e.button > 0) || el.disabled) return;
    if (e.cancelable) e.preventDefault();
    detach();
    stopSheetScroll(true);
    activeSliderDrag = true;
    setTouchMoveLock(true);
    const sc = findSheetScroller(el);
    const initVal = sliderValueFromEvent(el, e);
    st = { id: e.pointerId, mode: 'drag', val: initVal, sc, scTop: sc ? sc.scrollTop : 0 };
    try { el.setPointerCapture(e.pointerId); } catch (err) { /* fallback without capture */ }
    onScrub(initVal);
    addEventListener('pointermove', onMove, { capture: true, passive: false });
    addEventListener('pointerup', onUp, true);
    addEventListener('pointercancel', onCancel, true);
    addEventListener('blur', abortDrag);
    el.addEventListener('lostpointercapture', onCancel);
  });
}

/* ---- settings: unified smart brightness, theme & orientation ---- */
const dispState = { loaded: false, auto: false, level: 100, lux: null, sensor_ok: false, dimmed: false };
let brightEdit = null, brightPreviewTimer = 0, brightPreviewSent = 0, brightPreviewBusy = false, brightPendingLv = null;
let dispPollTimer = 0, dispEtag = '', _lastBrightSig = '';
const UTF8_ENC = new TextEncoder();

function currentThemeState() {
  if (window.__tsTheme && typeof window.__tsTheme.get === 'function') return window.__tsTheme.get();
  let mode = 'auto';
  try { if (localStorage.getItem('ts.themeMode') === 'manual') mode = 'manual'; } catch (e) {}
  return { theme: document.documentElement.classList.contains('ts-light') ? 'light' : 'dark', mode };
}
function currentOrientState() {
  if (window.__tsOrient && typeof window.__tsOrient.get === 'function') return window.__tsOrient.get();
  let mode = 'auto';
  try { const m = localStorage.getItem('ts.orientMode'); if (m === 'portrait' || m === 'landscape') mode = m; } catch (e) {}
  return { mode, sensor: null };
}
function brightSetting() {
  const baseLv = dispState.loaded ? dispState.level : ((ui.status.brightness && ui.status.brightness.level != null) ? ui.status.brightness.level : 100);
  const dimmed = dispState.loaded ? dispState.dimmed : !!(ui.status.brightness && ui.status.brightness.dimmed);
  return {
    level: brightEdit !== null ? brightEdit : baseLv,
    auto: brightEdit !== null ? false : !!dispState.auto,
    lux: dispState.lux,
    sensor_ok: !!dispState.sensor_ok,
    dimmed: brightEdit !== null ? false : dimmed,
  };
}
function renderBright() {
  const b = brightSetting();
  const th = currentThemeState();
  const activeThemeBtn = th.mode === 'auto' ? 'auto' : th.theme;
  const orSt = currentOrientState();
  const orMode = orSt.mode || 'auto';
  const luxTxt = (b.sensor_ok && typeof b.lux === 'number') ? `环境光 ${Math.round(b.lux)} lx` : '';
  const sig = `${b.level}|${b.auto?1:0}|${luxTxt}|${b.sensor_ok?1:0}|${dispState.loaded?1:0}|${brightEdit===null?1:0}|${activeThemeBtn}|${orMode}`;
  if (sig === _lastBrightSig) return;
  _lastBrightSig = sig;
  if (brightEdit === null) $('brightRange').value = b.level;
  setBarPos($('brightRange'), b.level);
  $('brightNum').textContent = b.level + '%';

  const sensorEl = $('brightSensor');
  if (sensorEl) {
    sensorEl.textContent = luxTxt;
    sensorEl.classList.toggle('auto', !!b.auto);
  }
  const autoBtn = $('brightAutoBtn');
  if (autoBtn) autoBtn.disabled = dispState.loaded && !b.sensor_ok && !b.auto;
  for (const btn of document.querySelectorAll('#brightModeSeg button')) {
    btn.classList.toggle('on', (btn.dataset.brightMode === 'auto') === !!b.auto);
  }
  for (const btn of document.querySelectorAll('#brightPresets button')) {
    const lv = Number(btn.dataset.lv);
    btn.classList.toggle('on', !b.auto && Math.abs(b.level - lv) <= 2);
  }
  for (const btn of document.querySelectorAll('#themeSeg button')) {
    btn.classList.toggle('on', btn.dataset.themeBtn === activeThemeBtn);
  }
  for (const btn of document.querySelectorAll('#orientSeg button')) {
    btn.classList.toggle('on', btn.dataset.orientBtn === orMode);
  }

  $('brightNote').textContent = b.auto ? '正在跟着环境光自动调；拖动滑条就改回手动。' : '';
}

async function pollDisplayState() {
  clearTimeout(dispPollTimer); dispPollTimer = 0;
  if (!$('settings').classList.contains('on') || document.hidden) return;
  try {
    const r = await fetch('/api/display', {
      cache: 'no-store',
      headers: dispEtag ? { 'If-None-Match': dispEtag } : undefined,
    });
    if (r.status !== 304 && r.ok) {
      dispEtag = r.headers.get('ETag') || '';
      const j = await r.json();
      Object.assign(dispState, {
        loaded: true,
        auto: !!j.auto,
        level: typeof j.level === 'number' ? j.level : dispState.level,
        lux: typeof j.lux === 'number' ? j.lux : null,
        sensor_ok: !!j.sensor_ok,
        dimmed: !!j.dimmed,
      });
      if (brightEdit === null) renderBright();
    }
  } catch (e) {}
  if ($('settings').classList.contains('on') && setSection === 'display' && !document.hidden) {
    dispPollTimer = setTimeout(pollDisplayState, 2200);
  }
}

function sendBrightPreview(lv) {
  brightPendingLv = lv;
  const fire = async () => {
    if (brightPreviewBusy || brightPendingLv === null) return;
    const v = brightPendingLv;
    brightPendingLv = null;
    brightPreviewBusy = true;
    brightPreviewSent = Date.now();
    try {
      await fetch('/api/display/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ level: v }),
      });
    } catch (e) {} finally {
      brightPreviewBusy = false;
      if (brightPendingLv !== null) sendBrightPreview(brightPendingLv);
    }
  };
  clearTimeout(brightPreviewTimer);
  const wait = Math.max(0, 40 - (Date.now() - brightPreviewSent));
  if (wait === 0 && !brightPreviewBusy) fire();
  else brightPreviewTimer = setTimeout(fire, wait || 40);
}

async function sendDisplayChange(body) {
  dispEtag = '';
  try {
    const resp = await fetch('/api/display', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (resp.status === 404 && 'level' in body) {
      const fb = await (await fetch('/api/brightness', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ level: body.level }),
      })).json();
      if (fb.ok === false) toast(fb.error || '没保存上', 'error');
      return fb;
    }
    const r = await resp.json();
    if (r.ok === false) {
      toast(r.error || '没保存上', 'error');
      return r;
    }
    Object.assign(dispState, {
      loaded: true,
      auto: !!r.auto,
      level: typeof r.level === 'number' ? r.level : dispState.level,
      lux: typeof r.lux === 'number' ? r.lux : dispState.lux,
      sensor_ok: 'sensor_ok' in r ? !!r.sensor_ok : dispState.sensor_ok,
      dimmed: !!r.dimmed,
    });
    return r;
  } catch (e) {
    toast('没保存上：客户端没有响应', 'error');
    return { ok: false };
  }
}

bindSmartSlider($('brightRange'), v => {
  brightEdit = v;
  $('brightRange').value = v;
  renderBright();
  sendBrightPreview(v);
}, v => {
  clearTimeout(brightPreviewTimer);
  brightPendingLv = null;
  brightEdit = v;
  $('brightRange').value = v;
  renderBright();
  sendDisplayChange({ level: v }).then(() => {
    if (brightEdit === v) brightEdit = null;
    renderStatus();
  });
});

$('brightModeSeg').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-bright-mode]');
  if (!b || b.disabled) return;
  const wantAuto = b.dataset.brightMode === 'auto';
  brightEdit = null;
  sendDisplayChange({ auto: wantAuto }).then(() => renderBright());
});
$('brightPresets').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-lv]');
  if (!b) return;
  const lv = Number(b.dataset.lv);
  brightEdit = lv;
  $('brightRange').value = lv;
  renderBright();
  sendDisplayChange({ level: lv }).then(() => {
    if (brightEdit === lv) brightEdit = null;
    renderStatus();
  });
});
$('themeSeg').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-theme-btn]');
  if (!b) return;
  const v = b.dataset.themeBtn;
  if (window.__tsTheme && typeof window.__tsTheme.set === 'function') {
    window.__tsTheme.set(v);
  } else {
    const mode = v === 'auto' ? 'auto' : 'manual';
    try { localStorage.setItem('ts.themeMode', mode); } catch (err) {}
    const h = new Date().getHours();
    const isLight = v === 'light' || (v === 'auto' && h >= 7 && h < 18);
    document.documentElement.classList.toggle('ts-light', isLight);
    try { localStorage.setItem('ts.theme', isLight ? 'light' : 'dark'); } catch (err) {}
  }
  renderBright();
});
$('orientSeg').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-orient-btn]');
  if (!b) return;
  const m = b.dataset.orientBtn;
  if (window.__tsOrient && typeof window.__tsOrient.setMode === 'function') {
    window.__tsOrient.setMode(m);
  } else {
    try { localStorage.setItem('ts.orientMode', m); } catch (err) {}
    document.documentElement.classList.toggle('ts-portrait', m === 'portrait');
  }
  renderBright();
});
addEventListener('ts-ui-sync', renderBright);

/* Screen power and saver have separate rules, both relative to the last input. */
const _pad2 = n => String(n).padStart(2, '0');
const idlePeriod = s => s.scheduled ? s.start + ' 至 ' + (s.end < s.start ? '次日 ' : '') + s.end : '全天';
function closeIdleEditor(p) {
  $(p+'Editor').hidden = true;
  $(p+'Edit').setAttribute('aria-expanded', 'false');
}
function renderIdleWindow(p, s) {
  const sw = $(p+'Schedule');
  sw.setAttribute('aria-checked', String(s.scheduled));
  sw.disabled = !s.enabled;
  $(p+'ScheduleRow').classList.toggle('off', !s.enabled);
  $(p+'ScheduleNote').textContent = !s.enabled ? '已停用，保留时段设置' : s.scheduled ? '按设备当地时间生效' : '全天生效';
  $(p+'Window').hidden = !s.enabled || !s.scheduled;
  if ($(p+'Window').hidden) closeIdleEditor(p);
  $(p+'Start').textContent = s.start;
  $(p+'End').textContent = (s.end < s.start ? '次日 ' : '') + s.end;
}
function bindIdleWindow(p, get, save) {
  const box = $(p+'Editor');
  $(p+'Schedule').addEventListener('click', () => save({ scheduled: !get().scheduled }));
  $(p+'Edit').addEventListener('click', () => {
    if (!box.hidden) return closeIdleEditor(p);
    closeIdleEditor(p === 'sv' ? 'off' : 'sv');
    const s = get(), digits = (s.start + ':' + s.end).split(':').map(Number);
    const cols = ['开始时', '开始分', '结束时', '结束分'].map((name, i) =>
      '<div><span>'+name+'</span><button type="button" data-i="'+i+'" data-step="1" aria-label="增加'+name+'">＋</button>'+
      '<b></b><button type="button" data-i="'+i+'" data-step="-1" aria-label="减少'+name+'">−</button></div>');
    cols.splice(2, 0, '<span>至</span>');
    box.innerHTML = '<div class="idle-numbers">'+cols.join('')+'</div><div class="idle-actions"><small aria-live="polite"></small>'+
      '<button type="button" class="bt">取消</button><button type="button" class="bt solid">保存时段</button></div>';
    const [cancel, ok] = box.querySelectorAll('.idle-actions button');
    const values = () => ({start: _pad2(digits[0])+':'+_pad2(digits[1]), end: _pad2(digits[2])+':'+_pad2(digits[3])});
    function refresh() {
      box.querySelectorAll('b').forEach((b,i)=>{ b.textContent = _pad2(digits[i]); });
      const { start, end } = values();
      ok.disabled = start === end;
      box.querySelector('small').textContent = ok.disabled ? '开始和结束不能相同' : (end < start ? '次日结束' : '当天结束');
    }
    for (const b of box.querySelectorAll('[data-step]')) {
      const i = Number(b.dataset.i), size = i % 2 ? 60 : 24;
      const step = () => { digits[i] = (digits[i]+Number(b.dataset.step)+size)%size; refresh(); };
      let repeat, repeated = false;
      const stop = () => clearTimeout(repeat);
      b.onpointerdown = e => {
        repeated = false;
        b.setPointerCapture(e.pointerId);
        const more = () => {
          if (box.hidden || !b.isConnected || !b.hasPointerCapture(e.pointerId)) return;
          repeated = true; step(); repeat = setTimeout(more, 115);
        };
        repeat = setTimeout(more, 480);
      };
      b.onpointerup = b.onlostpointercapture = b.onpointercancel = stop;
      b.onclick = e => { if (!repeated || !e.detail) step(); };
    }
    cancel.onclick = () => closeIdleEditor(p);
    ok.onclick = () => {
      if (ok.disabled) return;
      const edit = values(), latest = get();
      for (const k of ['start','end']) if (edit[k] === s[k]) delete edit[k];
      if ((edit.start ?? latest.start) === (edit.end ?? latest.end)) {
        toast('时段已更新，开始和结束不能相同', 'error'); return;
      }
      if (Object.keys(edit).length) save(edit);
      closeIdleEditor(p);
    };
    refresh();
    box.hidden = false;
    $(p+'Edit').setAttribute('aria-expanded','true');
    box.scrollIntoView({block:'nearest'});
  });
}
const saverLevel = value => {
  $('svLevel').value = value;
  setBarPos($('svLevel'),value);
  $('svLevelVal').textContent = value + '%';
};
const svEdit = {};
function svSetting() {
  return Object.assign({ enabled: true, minutes: 2, style: 'flip', scheduled:false, start:'06:30', end:'23:00', brightness_mode:'style', brightness:20 }, ui.status.screensaver || {}, svEdit);
}
let _lastSvSig = '';
function renderScreensaver() {
  const s = svSetting();
  const sig = JSON.stringify(s);
  if (sig === _lastSvSig) return;
  _lastSvSig = sig;
  $('svSwitch').setAttribute('aria-checked', String(!!s.enabled));
  $('svStyleRow').classList.toggle('off', !s.enabled);
  $('svMinutesRow').classList.toggle('off', !s.enabled);
  $('svMinutes').classList.toggle('off', !s.enabled);
  $('svLightRow').classList.toggle('off', !s.enabled);
  $('svPreviewBtn').disabled = !s.enabled;
  for (const b of $('svStyleSeg').children) b.classList.toggle('on', b.dataset.svStyle === s.style);
  for (const b of $('svMinutes').children) b.classList.toggle('on', Number(b.dataset.m) === s.minutes);
  renderIdleWindow('sv', s);
  for (const b of $('svLightMode').children) {
    b.classList.toggle('on', b.dataset.mode === s.brightness_mode);
    b.disabled = !s.enabled;
  }
  $('svLevelBar').hidden = s.brightness_mode !== 'custom';
  $('svLevel').disabled = !s.enabled;
  $('svLightNote').textContent = s.brightness_mode === 'style' ? '时钟和纯黑用最低亮度，电子相框跟随系统' :
    s.brightness_mode === 'system' ? '与桌面保持一致' : '只在屏保期间使用，不改变桌面亮度';
  saverLevel(s.brightness);
  const label = {classic:'大时钟',flip:'翻页时钟',black:'纯黑',photo:'电子相框'}[s.style] || '翻页时钟';
  $('svNote').textContent = s.enabled ? idlePeriod(s) + ' · 空闲 '+s.minutes+' 分钟后显示'+label : '已关闭，保留样式和时间';
}
async function sendScreensaver(changes) {
  Object.assign(svEdit, changes);
  renderScreensaver();
  renderScreenOff();
  try {
    const r = await (await fetch('/api/screensaver', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(changes),
    })).json();
    if (r.ok === false) toast(r.error || '没保存上', 'error');
    else if (r.screensaver) {
      ui.status.screensaver = r.screensaver;
      if (r.pending) toast('已保存，正在重试同步到屏幕');
    }
  } catch (e) {
    toast('没保存上：客户端没有响应', 'error');
  }
  for (const k in changes) if (svEdit[k] === changes[k]) delete svEdit[k];
  renderScreensaver();
  renderScreenOff();
}
$('svSwitch').addEventListener('click', () => sendScreensaver({ enabled: !svSetting().enabled }));
bindIdleWindow('sv', svSetting, sendScreensaver);
for (const b of $('svLightMode').children) b.addEventListener('click', () => sendScreensaver({brightness_mode:b.dataset.mode}));
bindSmartSlider($('svLevel'), saverLevel, brightness => sendScreensaver({brightness}));
$('svLevel').addEventListener('change', e => sendScreensaver({brightness:Number(e.target.value)}));
$('svStyleSeg').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-sv-style]');
  if (!b || !svSetting().enabled) return;
  sendScreensaver({ style: b.dataset.svStyle });
});
for (const b of $('svMinutes').children) b.addEventListener('click', () => {
  if (!svSetting().enabled) return;
  sendScreensaver({ minutes: Number(b.dataset.m) });
});
let screenRevision = 0, svPreviewRequest = 0;
$('svPreviewBtn').addEventListener('click', async () => {
  if (!svSetting().enabled) return;
  blurSheetInput();
  const style = svSetting().style;
  const request = ++svPreviewRequest;
  const revision = screenRevision;
  const phase = ui.status.screen_phase;
  try {
    const response = await fetch('/api/screensaver/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ style }),
    });
    const r = await response.json();
    if (request !== svPreviewRequest) return;
    if (!response.ok || !r?.ok) { toast(r?.error || '暂时无法预览', 'error'); return; }
    if (revision === screenRevision && phase === ui.status.screen_phase) {
      handlers.screen({ phase: 'saver', style: r.style || style, night: !!r.night, preview: true, reason: 'preview' });
    }
  } catch (e) {
    if (request === svPreviewRequest && revision === screenRevision) toast('预览失败：客户端没有响应', 'error');
  }
});

/* ---- settings: auto screen-off (the client hints the system's screen blanker) ---- */
const offEdit = {};   // a change on its way
function offSetting() {
  return Object.assign({ enabled: true, minutes: 5, scheduled:false, start:'23:00', end:'06:30', wake_at_end:true }, ui.status.screen_off || {}, offEdit);
}
let _lastOffSig = '';
function idleTimingNote(sv, off) {
  if (!off.enabled) return sv.enabled ?
    (sv.style === 'black' ? '纯黑屏保仍有背光。若要关闭背光，请开启自动息屏。' :
      '只显示屏保，不会自动息屏。') : '两项都已关闭，空闲时保留当前画面。';
  if ([sv, off].some(s => s.enabled && s.scheduled && (!s.start || !s.end || s.start === s.end)))
    return '请检查时段，开始和结束时间不能相同。';
  if (!sv.enabled) {
    if (!off.scheduled) return '空闲后直接息屏，轻触屏幕即可唤醒。';
    return '到 ' + off.start + ' 时，若已空闲满 ' + off.minutes + ' 分钟，会立即息屏。' +
      (off.wake_at_end ? '手动关屏不会定时亮起。' : '时段结束后保持息屏。');
  }
  const covers = (s, t) => s.start < s.end ? s.start <= t && t < s.end : s.start <= t || t < s.end;
  if (sv.scheduled && off.scheduled && !covers(sv, off.start) && !covers(off, sv.start))
    return '两个时段不重叠。空闲时间从最后一次操作算起，切换时段不重新计时。';
  const when = sv.scheduled || off.scheduled ? '两个时段重叠时，' : '';
  if (off.minutes <= sv.minutes) return when + '空闲满 ' + off.minutes + ' 分钟直接息屏，跳过屏保。';
  return when + '从最后一次操作算起，满 ' + sv.minutes + ' 分钟显示屏保，满 ' + off.minutes + ' 分钟息屏。';
}
function renderScreenOff() {
  const s = offSetting();
  const sv = svSetting();
  const sig = JSON.stringify([s, sv]);
  if (sig === _lastOffSig) return;
  _lastOffSig = sig;
  $('offSwitch').setAttribute('aria-checked', String(s.enabled));
  $('offMinutesRow').classList.toggle('off', !s.enabled);
  for (const b of $('offMinutes').children) {
    b.classList.toggle('on', Number(b.dataset.m) === s.minutes);
    b.disabled = !s.enabled;
  }
  renderIdleWindow('off', s);
  $('offWakeRow').hidden = !s.enabled || !s.scheduled;
  $('offWake').setAttribute('aria-checked', String(s.wake_at_end));
  $('offNote').textContent = s.enabled ? idlePeriod(s)+' · 空闲 '+s.minutes+' 分钟后息屏' : '已关闭，空闲时保持亮屏';
  $('idleSummary').textContent = idleTimingNote(sv, s) + '音乐继续播放。';
}
async function sendScreenOff(changes) {
  Object.assign(offEdit, changes);
  renderScreenOff();
  try {
    const r = await (await fetch('/api/screen-off', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                      body: JSON.stringify(changes) })).json();
    if (r.ok === false) toast(r.error || '没保存上', 'error');
    else if (r.screen_off) {
      ui.status.screen_off = r.screen_off;
      if (r.pending) toast('已保存，正在重试同步到屏幕');
    }
  } catch (e) {
    toast('没保存上：客户端没有响应', 'error');
  }
  for (const k in changes) if (offEdit[k] === changes[k]) delete offEdit[k];
  renderScreenOff();
}
bindIdleWindow('off', offSetting, sendScreenOff);
$('offWake').addEventListener('click', () => sendScreenOff({wake_at_end: !offSetting().wake_at_end}));
$('offSwitch').addEventListener('click', () => sendScreenOff({ enabled: !offSetting().enabled }));
for (const b of $('offMinutes').children) b.addEventListener('click', () => sendScreenOff({ minutes: Number(b.dataset.m) }));

/* ---- settings: volumes (the device's, which the keys and voice change too, and the alarms' own) ---- */
function slider(id, numId, get, send, onVal) {
  const el = $(id);
  let edit = null, timer = 0, sent = 0, busy = false, queued = null, lastSig = '';
  function render() {
    const v = edit === null ? get() : edit;
    const sig = `${v == null ? '' : v}|${edit === null ? 0 : 1}`;
    if (sig === lastSig) return;
    lastSig = sig;
    if (edit === null && v != null) el.value = v;
    setBarPos(el, v);
    $(numId).textContent = v == null ? '' : v + '%';
    if (onVal) onVal(v);
  }
  function pump(v) {
    queued = v;
    const fire = async () => {
      if (busy || queued === null) return;
      const cur = queued;
      queued = null;
      busy = true;
      sent = Date.now();
      try { await send(cur); } finally {
        busy = false;
        if (queued !== null) pump(queued);
      }
    };
    clearTimeout(timer);
    const wait = Math.max(0, 50 - (Date.now() - sent));
    if (wait === 0 && !busy) fire();
    else timer = setTimeout(fire, wait || 50);
  }
  bindSmartSlider(el, v => {
    edit = v;
    el.value = v;
    render();
    pump(v);
  }, v => {
    clearTimeout(timer);
    queued = null;
    edit = v;
    el.value = v;
    render();
    Promise.resolve(send(v)).then(() => { if (edit === v) edit = null; render(); });
  });
  return render;
}
async function postJson(path, body) {
  try {
    const r = await (await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                         body: JSON.stringify(body || {}) })).json();
    if (r.ok === false) toast(r.error || '没保存上', 'error');
    return r;
  } catch (e) {
    toast('没保存上：客户端没有响应', 'error');
    return { ok: false };
  }
}
function syncVolPresets(v) {
  const wrap = $('volPresets');
  if (!wrap) return;
  for (const b of wrap.querySelectorAll('button[data-vol]')) {
    b.classList.toggle('on', v != null && Math.abs(v - Number(b.dataset.vol)) <= 2);
  }
}
const renderVol = slider('volRange', 'volNum', () => ui.status.volume,
  v => postJson('/api/volume', { volume: v }), syncVolPresets);
$('volPresets').addEventListener('click', async e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-vol]');
  if (!b) return;
  const lv = Number(b.dataset.vol);
  $('volRange').value = lv;
  $('volNum').textContent = lv + '%';
  setBarPos($('volRange'), lv);
  syncVolPresets(lv);
  const r = await postJson('/api/volume', { volume: lv });
  if (r && r.ok !== false) {
    try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'ok' })); } catch (err) {}
  }
});
/* ---- countdowns, alarms and reminders (alarms.py keeps and rings them; 主页「闹钟留言」 manages them) ---- */
function dayText(t) {
  const d = new Date(t * 1000), today = new Date();
  today.setHours(0, 0, 0, 0);
  const days = Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate()) - today) / 86400000);
  return { '-1': '昨天', 0: '今天', 1: '明天', 2: '后天' }[days] || `${d.getMonth() + 1}月${d.getDate()}日 星期${WEEK[d.getDay()]}`;
}
// A page-local identity, not an authentication token. Keep the kiosk usable on older WebKit.
const pttPage = window.crypto?.getRandomValues
  ? Array.from(window.crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, '0')).join('')
  : Date.now().toString(36) + Math.random().toString(36).slice(2);
let holdTimer = null, pttSeq = 0, pttCurSeq = 0;
function cancelMicHold() {
  if (holdTimer) { clearTimeout(holdTimer); holdTimer = null; }
  if (ui.ptt) release();
}
function renderAlarms() {
  const a = ui.alarms;
  if (a.ringing) cancelMicHold();
  document.body.classList.toggle('ringing', !!a.ringing);
  renderRing();
  uiChanged();
}
function renderRing() {
  const r = ui.alarms.ringing;
  if (!r) return;
  const items = r.items || [];
  $('ringKind').textContent = [...new Set(items.map(v => v.type))].join('、') || '闹钟';
  $('ringLabel').textContent = items.map(v => v.label).filter(Boolean).join('、');
  $('ringNote').textContent = (r.notes || []).join('；');
}
$('openChatSecBtn').addEventListener('click', () => showSection('chat'));
$('openNetSecBtn').addEventListener('click', () => showSection('net'));
$('openBackupHintBtn').addEventListener('click', () => showSection('net'));
$('ringStop').addEventListener('click', () => post('/api/alarms/stop'));
$('ringSnooze').addEventListener('click', () => {
  postJson('/api/alarms/snooze').then(r => { if (r.ok) toast('好的，10 分钟后再叫你'); });   // postJson shows the error
});

/* ---- settings: the version (self-maintained: no online update) ---- */
let _lastUpdTxt = null;
function renderUpdate() {
  const verSrc = window.__tsOtaVersion || ui.version || '1.0.0';
  const raw = String(verSrc).replace(/-self(?:\+[0-9a-f]+)?$/i, '').replace(/^v/i, '');
  const txt = `版本 ${raw || '1.0.0'}`;
  if (txt === _lastUpdTxt) return;
  _lastUpdTxt = txt;
  $('updSub').textContent = txt;
}

/* ---- settings: chat history (kept on the hub; clearing also clears the hub's copy) ---- */
let clearArmed = 0, memArmed = 0;   // first tap arms a button, a second one within 5 s clears
function renderClear() {
  $('clearBtn').textContent = Date.now() - clearArmed < 5000 ? '确认清除' : '清除';
  $('clearBtn').classList.toggle('armed', Date.now() - clearArmed < 5000);
  $('clearMemBtn').textContent = Date.now() - memArmed < 5000 ? '确认清除' : '清除记忆';
  $('clearMemBtn').classList.toggle('armed', Date.now() - memArmed < 5000);
}
function agentNote(r) {
  // Claude Code keeps its own context: clearing here doesn't touch it
  return (r.agents || []).length ? `${r.agents.join('和')}自己那边的对话没有动` : '';
}
$('clearBtn').addEventListener('click', async () => {
  if (Date.now() - clearArmed > 5000) {
    clearArmed = Date.now();
    renderClear();
    setTimeout(renderClear, 5100);
    return toast('清除后所有模型的聊天记录都会删掉，再点一下「确认清除」');
  }
  clearArmed = 0;
  renderClear();
  const r = await (await post('/api/history/clear', {}))?.json?.();
  if (!r || !r.ok) return toast((r && r.error) || '没能清除', 'error');
  const note = agentNote(r);
  toast('聊天记录已清除' + (note ? '。' + note : ''));
});
$('clearMemBtn').addEventListener('click', async () => {
  if (Date.now() - memArmed > 5000) {
    memArmed = Date.now();
    renderClear();
    setTimeout(renderClear, 5100);
    return toast('模型会忘掉以前聊过的，聊天记录留着；再点一下「确认清除」');
  }
  memArmed = 0;
  renderClear();
  const r = await (await post('/api/history/clear', { memory_only: true }))?.json?.();
  toast(r && r.ok ? '记忆已清除，聊天记录还在' : (r && r.error) || '没能清除', r && r.ok ? '' : 'error');
});
renderClear();

// The device's address, read each time the sheet opens (it can change with the WiFi)
async function renderIp() {
  let ip = null;
  try { ip = (await (await fetch('/api/network')).json()).ip; } catch (e) { /* shown as not connected */ }
  const url = ip ? `http://${ip}:18091/admin/` : '';
  if (ip && (!wifiDetail || !wifiDetail.ip) && $('netMetaIp') && !$('netCurMeta')?.hidden) {
    $('netMetaIp').textContent = ip;
  }
  try { window.dispatchEvent(new CustomEvent('ts-admin-url', { detail: url })); } catch (e) { /* no settings.js */ }
}
// section: 'display', 'alarm', ... opens there; true: from the top (the home dock, a page's header button)
let setSection = 'display';
function showSection(name) {
  if (name === 'home') name = 'weather';
  const nav = $('setNav').querySelector(`button[data-sec="${name}"]`);
  if (!nav) return;
  if (nav.hidden) {
    const fb = $('setNav').querySelector('button[data-sec="plugins"]') || $('setNav').querySelector('button[data-sec]:not([hidden])');
    if (!fb || fb === nav) return;
    name = fb.dataset.sec;
  }
  const activeNav = $('setNav').querySelector(`button[data-sec="${name}"]`);
  if (!activeNav) return;
  if (name !== 'chat') cancelMicHold();
  setSection = name;
  closeIdleEditor('sv');
  closeIdleEditor('off');
  stopSheetScroll(true);
  blurSheetInput();
  for (const b of $('setNav').children) b.classList.toggle('on', b === activeNav);
  if (activeNav.scrollIntoView) activeNav.scrollIntoView({ block: 'nearest' });
  for (const el of document.querySelectorAll('#settingsPanel > .sec')) el.classList.toggle('on', el.dataset.sec === name);
  $('settingsPanel').scrollTop = 0;
  if (name === 'display') pollDisplayState();
  else { clearTimeout(dispPollTimer); dispPollTimer = 0; }
  if (name === 'sound') pollAirplay();
  if (name === 'net') {
    renderIp();
    renderWifiCard();
    loadWifiDetail();
    if (!wifi.nets.length) wifiPrimeCached().then(() => wifiScan());
    else if (Date.now() - wifiLastScanAt > 45000) wifiScan();
    else renderNets();
  }
  if (name === 'chat') scrollDown(true);
  try { window.dispatchEvent(new CustomEvent('ts-settings-section', { detail: name })); } catch (e) { /* no settings.js */ }
}
function openSettingsSheet(section) {
  let part = '';                       // 'music:smb'：开到「音乐」，并展开 SMB 那一项（音乐页的「设置」按钮）
  if (typeof section === 'string' && section.includes(':')) [section, part] = section.split(':');
  clearWifiPaneTimer();
  if ($('wifi')?.classList.contains('on') && wifi.busy) { ++wifiOpSeq; wifi.busy = false; wifi.connectId = null; }
  $('wifi')?.classList.remove('on');
  $('sheet')?.classList.remove('on');
  const opened = !$('settings').classList.contains('on');
  $('settings').classList.add('on');
  syncSheetOpenClass();
  if (typeof section === 'string') showSection(section);
  else if (section === true || opened) showSection(section === true ? 'display' : setSection);
  renderBright();
  if (setSection === 'display') pollDisplayState();
  if (part) try { window.dispatchEvent(new CustomEvent('ts-settings-part', { detail: { section, part } })); } catch (e) { /* no settings.js */ }
}
$('setNav').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-sec]');
  if (b) showSection(b.dataset.sec);
});
window.__tsOpenSettings = openSettingsSheet;
$('baseDock').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button');
  if (!b) return;
  if (b.dataset.go === 'home') { if (typeof window.__tsGoHome === 'function') window.__tsGoHome(); else location.reload(); }
  else if (b.dataset.go === 'settings') openSettingsSheet(true);
  else if (b.dataset.go === 'wake') post('/api/wake');
  else if (typeof window.__tsOpenSub === 'function') window.__tsOpenSub(`http://127.0.0.1:${b.dataset.go}/`);
});
/* ---- settings: WiFi (the kiosk shell scans and joins: thinksmart-kiosk.py, the same code as its welcome page) ---- */
const shell = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.thinksmart;
const shellWifi = () => !!(shell && window.thinksmartShell && window.thinksmartShell.wifi);
const shellCalls = {};
let shellSeq = 0;
const SHELL_TIMEOUT = 90000;
async function wifiHttpCall(msg) {
  const ctl = new AbortController();
  const ms = (msg.cmd === 'set_dns' || msg.cmd === 'set_proxy') ? 80000 : msg.cmd === 'connect' ? 65000 : (msg.cmd === 'test_proxy' || msg.cmd === 'test_dns') ? 25000 : 30000;
  const t = setTimeout(() => ctl.abort(), ms);
  try {
    const isGet = msg.cmd === 'wifi_status' || msg.cmd === 'scan' || msg.cmd === 'wifi_detail';
    const getUrl = msg.cmd === 'wifi_detail'
      ? (`/api/wifi?cmd=detail${msg.ssid ? `&ssid=${encodeURIComponent(msg.ssid)}` : ''}`)
      : msg.cmd === 'scan' && msg.rescan === false
        ? '/api/wifi?cmd=scan&rescan=0'
        : `/api/wifi?cmd=${encodeURIComponent(msg.cmd)}`;
    const r = await fetch(isGet ? getUrl : '/api/wifi', isGet ? {
      cache: 'no-store',
      signal: ctl.signal,
    } : {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(msg),
      signal: ctl.signal,
    });
    const j = await r.json().catch(() => null);
    window.thinksmartReply(Object.assign({ id: msg.id }, j || { ok: false, reason: 'noreply' }));
  } catch (e) {
    window.thinksmartReply({ id: msg.id, ok: false, reason: 'noreply' });
  } finally {
    clearTimeout(t);
  }
}
function shellCall(cmd, args) {
  return new Promise(resolve => {
    const id = ++shellSeq;
    const timer = setTimeout(() => window.thinksmartReply({ id, ok: false, reason: 'noreply' }), SHELL_TIMEOUT);
    shellCalls[id] = { resolve, timer };
    const msg = Object.assign({ id, cmd }, args || {});
    if (shellWifi()) shell.postMessage(JSON.stringify(msg));
    else wifiHttpCall(msg);
  });
}
window.thinksmartReply = function (r) {
  const entry = shellCalls[r.id];
  delete shellCalls[r.id];
  if (entry) {
    clearTimeout(entry.timer);
    entry.resolve(r);
  }
};

const WIFI_REASONS = {
  password: '密码不对，请再试一次',
  notfound: '找不到这个网络，可能离得太远或名称有误',
  timeout: '连接超时，请靠近路由器后再试',
  noreply: '设备没有回应，请过一会儿再看看网络状态',
  invalid: '网络名称或密码格式不正确',
};
const WIFI_STAGES = { scan: '正在搜索网络…', join: '正在连接路由器…', auth: '正在验证密码…', ip: '密码正确，正在获取网络地址…' };
const wifi = { nets: [], target: null, ssid: '', pw: '', showPw: false, busy: false, connectId: null };
let wifiCurStatus = null, wifiDetail = null, wifiDetailReq = 0;
let wifiPaneTimer = 0;
let wifiScanBusy = false, wifiLastScanAt = 0, wifiOpSeq = 0;
const clearWifiPaneTimer = () => { if (wifiPaneTimer) { clearTimeout(wifiPaneTimer); wifiPaneTimer = 0; } };
const signalText = s => s > 75 ? '信号很好' : s > 50 ? '信号良好' : s > 25 ? '信号一般' : '信号较弱';
const DEFAULT_BYPASS_TOKENS = new Set(['127.0.0.1', 'localhost', '::1', '.local', '192.168.0.0/16', '10.0.0.0/8', '172.16.0.0/12']);

function extraBypassStr(noProxy) {
  return String(noProxy || '').split(',').map(s => s.trim()).filter(s => s && !DEFAULT_BYPASS_TOKENS.has(s)).join(', ');
}
function dnsSummaryText(d) {
  if (!d || !d.dns) return '—';
  const eff = (Array.isArray(d.dns.effective) && d.dns.effective.length ? d.dns.effective : d.dns.servers) || [];
  const tag = d.dns.mode === 'manual' ? '手动' : '自动';
  return eff.length ? `${tag} · ${eff[0]}${eff.length > 1 ? ` 等${eff.length}个` : ''}` : tag;
}
function proxySummaryText(d) {
  if (!d || !d.connected || !d.proxy) return '未开启';
  if (d.proxy.mode === 'manual') {
    const address = String(d.proxy.host || '');
    const host = address.includes(':') ? `[${address}]` : address;
    return `${d.proxy.scheme === 'socks5' ? 'SOCKS5' : 'HTTP'} ${host}:${d.proxy.port}`;
  }
  if (d.proxy.mode === 'pac') {
    try {
      const h = d.proxy.pac_url ? new URL(d.proxy.pac_url).hostname : '';
      return h ? `PAC · ${h}` : 'PAC 自动';
    } catch (e) {
      return 'PAC 自动';
    }
  }
  return '未开启';
}
function renderWifiDetail() {
  const st = wifiCurStatus;
  const d = (st && st.ok && !st.ssid) ? null
    : (wifiDetail && st && st.ssid && wifiDetail.ssid !== st.ssid) ? null
    : wifiDetail;
  const connected = !!(d ? d.connected : (st && st.ok && st.ssid));
  const ssid = (d && d.ssid) || (st && st.ssid) || '';
  $('netCurIcon').classList.toggle('on', connected);
  $('netCurSsid').textContent = connected ? ssid : (st && st.ok ? '未连接 Wi-Fi' : '正在读取 Wi-Fi…');
  $('netCurBadge').textContent = connected ? '已连接' : (st && st.ok ? '未连接' : '检测中');
  $('netCurBadge').classList.toggle('on', connected);
  $('netCurMeta').hidden = !connected;
  $('netCurActions').hidden = !connected;
  if (connected && d && d.connected) {
    const ipTxt = d.ip ? (d.prefix ? `${d.ip}/${d.prefix}` : d.ip) : '正在分配…';
    $('netMetaIp').textContent = ipTxt;
    $('netMetaGw').textContent = d.gateway || '—';
    $('netMetaDns').textContent = dnsSummaryText(d);
    if ($('wInfoBox') && !$('wInfoBox').hidden) {
      $('wInfoIp').textContent = ipTxt;
      $('wInfoGw').textContent = d.gateway || '—';
      $('wInfoDns').textContent = dnsSummaryText(d);
    }
  } else if (connected) {
    $('netMetaIp').textContent = '读取中…';
    $('netMetaGw').textContent = '读取中…';
    $('netMetaDns').textContent = '读取中…';
  }
}
async function loadWifiDetail(ssid = '') {
  const reqId = ++wifiDetailReq;
  const r = await shellCall('wifi_detail', ssid ? { ssid } : {});
  if (reqId !== wifiDetailReq) return r;
  if (r && r.ok) {
    wifiDetail = r;
    renderWifiDetail();
  }
  return r;
}

async function renderWifiCard() {
  const r = await shellCall('wifi_status');
  wifiCurStatus = r;
  $('wifiSub').textContent = !r.ok ? '正在准备无线网卡状态…'
    : r.ssid ? `无线信号 ${signalText(r.signal)} · 点击下方按钮修改 DNS`
    : '未连接 Wi-Fi · 请在下方点选网络填密码连接';
  if (r.ok && !r.ssid) {
    ++wifiDetailReq;
    wifiDetail = null;
  }
  renderWifiDetail();
  if (r.ok && r.ssid) loadWifiDetail(r.ssid);
}
function openWifiJoinDirect(net, hidden) {
  $('wifi').classList.add('on');
  syncSheetOpenClass();
  wifiJoin(net, hidden);
}
function closeWifi() {
  if (wifi.busy || wifiDns.busy) return;   // active operation in progress
  clearWifiPaneTimer();
  if (document.activeElement) document.activeElement.blur();
  $('wifi').classList.remove('on');
  syncSheetOpenClass();
  renderWifiCard();
  renderIp();
  renderNets();
  if (!wifi.nets.length || Date.now() - wifiLastScanAt > 25000) wifiScan();
}
function wifiPane(id) {
  for (const p of document.querySelectorAll('.w-pane')) p.classList.toggle('on', p.id === id);
}
function wifiList() {
  clearWifiPaneTimer();
  if (document.activeElement) document.activeElement.blur();
  wifiPane('wList');
  renderNets();
}
async function wifiPrimeCached() {
  if (wifi.nets.length) return;
  try {
    const r = await fetch('/api/wifi?cmd=scan&rescan=0', { cache: 'no-store' });
    const j = await r.json().catch(() => null);
    if (j && j.ok && Array.isArray(j.networks) && j.networks.length && !wifi.nets.length) {
      wifi.nets = j.networks;
      renderNets();
    }
  } catch (e) {}
}
async function wifiScan() {
  if (wifiScanBusy) return;
  wifiScanBusy = true;
  $('wScan').classList.add('spin');
  $('netWifiScanBtn').disabled = true;
  $('netWifiScanBtn').textContent = '搜索中…';
  renderNets();
  try {
    const r = await shellCall('scan');
    wifiScanBusy = false;
    if (r.ok) wifiLastScanAt = Date.now();
    wifi.nets = r.ok ? r.networks : [];
    renderNets(r.ok ? '' : '搜索失败，点刷新再试');
    renderWifiCard();
  } finally {
    wifiScanBusy = false;
    $('wScan').classList.remove('spin');
    $('netWifiScanBtn').disabled = false;
    $('netWifiScanBtn').textContent = '刷新';
  }
}
function bars(signal) {
  const lit = signal > 75 ? 4 : signal > 50 ? 3 : signal > 25 ? 2 : 1;
  return '<span class="bars">' + [1, 2, 3, 4].map(i => `<i class="${i <= lit ? 'lit' : ''}"></i>`).join('') + '</span>';
}
const LOCK = '<svg class="w-lock" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>';
function renderNets(error) {
  // 搜完之前手上只有正连着的那一个，别当成搜到的总数
  $('netWifiCount').textContent = error ? '搜索失败' : wifiScanBusy ? '正在搜索附近的网络…'
    : !wifi.nets.length ? '暂未发现可用网络' : `附近共 ${wifi.nets.length} 个可用网络`;
  const html = (error || !wifi.nets.length)
    ? `<div class="w-empty">${esc(error || (wifiScanBusy ? '正在搜索附近的 Wi-Fi…' : '附近没有搜到 Wi-Fi，可点「手动添加」输入名称和密码'))}</div>`
    : wifi.nets.map((n, i) =>
        `<button type="button" class="w-net${n.active ? ' cur' : ''}" data-i="${i}">${bars(n.signal)}<span class="name">${esc(n.ssid)}</span>` +
        (n.band ? `<span class="band">${esc(n.band)}</span>` : '') +
        (n.active ? '<span class="meta">已连接</span>' : n.saved ? '<span class="meta saved">已保存</span>' : '<span class="meta saved">选我连接</span>') +
        (n.secure ? LOCK : '') + '</button>').join('');
  $('wNets').innerHTML = html;
  $('netWifiList').innerHTML = html;
}
$('wNets').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('.w-net');
  if (b && wifi.nets[Number(b.dataset.i)]) wifiJoin(wifi.nets[Number(b.dataset.i)], false);
});
$('netWifiList').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('.w-net');
  if (b && wifi.nets[Number(b.dataset.i)]) openWifiJoinDirect(wifi.nets[Number(b.dataset.i)], false);
});
$('netWifiScanBtn').addEventListener('click', wifiScan);
$('netWifiHiddenBtn').addEventListener('click', () => openWifiJoinDirect(null, true));

// mode: 'type' (enter a password), 'saved' (a saved network: connect or forget), 'info' (the one
// connected: forget). Saved networks wait for a tap on 连接 so 忘记 stays reachable.
let wifiForgetArmedUntil = 0;
function wifiJoin(net, hidden) {
  clearWifiPaneTimer();
  ++wifiOpSeq;
  wifiForgetArmedUntil = 0;
  wifi.busy = false;
  wifi.connectId = null;
  wifi.target = { ssid: net ? net.ssid : '', secure: net ? net.secure : true, hidden, saved: !!(net && net.saved),
                  mode: net && net.active ? 'info' : net && net.saved ? 'saved' : 'type' };
  wifi.ssid = wifi.target.ssid;
  wifi.pw = '';
  wifi.showPw = false;
  const t = wifi.target, q = net ? signalText(net.signal) : '';
  $('wJoinTitle').textContent = hidden ? '添加隐藏网络' : t.ssid;
  $('wJoinHint').textContent = hidden ? '输入网络名称和密码（没有密码就留空），然后点键盘上的「连接」'
    : t.mode === 'info' ? '已连接 · ' + q
    : t.mode === 'saved' ? '已保存的网络 · ' + q + '，点「连接」用保存的密码连接'
    : t.secure ? '加密网络 · ' + q + '，输入密码后点键盘上的「连接」' : '开放网络 · ' + q;
  wifiMsg('');
  wifiPane('wJoin');
  renderJoin();
  if (t.mode === 'type' && !t.secure && !hidden) wifiConnect();   // open network: nothing to type
  else wifiFocus();
}
const typing = () => wifi.target.mode === 'type';
// the system keyboard (injected by the kiosk shell) comes up with the focused field
function wifiFocus() {
  if (!typing() || wifi.busy) return;
  const t = wifi.target;
  const el = t.hidden && !wifi.ssid ? $('wSsid') : t.secure ? $('wPw') : $('wSsid');
  setTimeout(() => el.focus(), 50);
}
function canConnect() {
  const t = wifi.target;
  // a hidden network may be open: an empty password is allowed there, 1-7 bytes never are; WPA is 8-63 UTF-8 bytes or 64 hex chars, SSID max 32 UTF-8 bytes
  const ssidBytes = UTF8_ENC.encode(wifi.ssid || '').length;
  const pwRaw = wifi.pw || '';
  const pwBytes = UTF8_ENC.encode(pwRaw).length;
  const pwValid = (pwBytes >= 8 && pwBytes <= 63) || /^[0-9a-fA-F]{64}$/.test(pwRaw);
  const pwOk = t.hidden ? (pwRaw.length === 0 || pwValid) : (!t.secure || pwValid);
  return !wifi.busy && (!t.hidden || (ssidBytes > 0 && ssidBytes <= 32)) && pwOk;
}
function renderJoin() {
  const t = wifi.target;
  if ($('wSsid').value !== wifi.ssid) $('wSsid').value = wifi.ssid;
  if ($('wPw').value !== wifi.pw) $('wPw').value = wifi.pw;
  $('wPw').type = wifi.showPw ? 'text' : 'password';
  $('wPw').placeholder = t.hidden ? '没有密码就留空' : '至少 8 位';
  $('wSsid').disabled = $('wPw').disabled = wifi.busy;
  $('wEye').textContent = wifi.showPw ? '隐藏' : '显示';
  $('wFieldSsid').style.display = typing() && t.hidden ? '' : 'none';
  $('wFieldPw').style.display = typing() && t.secure ? '' : 'none';
  $('wInfoBox').hidden = t.mode !== 'info';
  if (t.mode === 'info') {
    const d = wifiDetail && wifiDetail.connected && wifiDetail.ssid === t.ssid ? wifiDetail : null;
    $('wInfoIp').textContent = d ? (d.ip ? (d.prefix ? `${d.ip}/${d.prefix}` : d.ip) : '正在分配…') : '读取中…';
    $('wInfoGw').textContent = d ? (d.gateway || '—') : '读取中…';
    $('wInfoDns').textContent = d ? dnsSummaryText(d) : '读取中…';
    if (!d) loadWifiDetail(t.ssid);
  }
  $('wForget').hidden = !(t.saved || t.mode === 'info');
  const forgetArmed = Date.now() < wifiForgetArmedUntil;
  $('wForget').textContent = forgetArmed ? '确认忘记' : '忘记这个网络';
  $('wForget').classList.toggle('armed', forgetArmed);
  $('wJoinBtn').hidden = t.mode === 'info' || t.mode === 'done' || (t.mode === 'type' && !t.secure && !t.hidden);
  $('wJoinBtn').disabled = wifi.busy || (t.mode === 'type' && !canConnect());
  $('wForget').disabled = wifi.busy;
}
function wifiMsg(text, kind) {
  $('wMsg').className = 'w-msg' + (kind ? ' ' + kind : '');
  $('wMsg').innerHTML = (kind === 'wait' ? '<span class="w-spin"></span>' : '') + esc(text);
}
async function wifiConnect() {
  clearWifiPaneTimer();
  const t = wifi.target;
  if (!t || (t.mode !== 'saved' && !canConnect())) return;
  const opId = ++wifiOpSeq;
  const targetSsid = wifi.ssid;
  wifi.busy = true;
  renderJoin();
  const usingSaved = t.mode === 'saved';
  wifiMsg(usingSaved ? `正在用已保存的密码连接 ${targetSsid}…` : `正在连接 ${targetSsid}…`, 'wait');
  wifi.connectId = shellSeq + 1;   // the id shellCall() is about to use: progress reports carry it
  const r = await shellCall('connect', { ssid: targetSsid, password: usingSaved || !t.secure ? '' : wifi.pw, hidden: !!t.hidden });
  if (opId !== wifiOpSeq || wifi.target !== t) return;
  wifi.connectId = null;
  wifi.busy = false;
  if (r.ok) {
    t.ssid = targetSsid;
    t.hidden = false;
    t.secure = !!(wifi.pw || (usingSaved && t.secure));
    t.mode = 'info';
    t.saved = true;
    if (wifiDetail && wifiDetail.ssid !== targetSsid) {
      ++wifiDetailReq;
      wifiDetail = null;
    }
    $('wJoinTitle').textContent = targetSsid;
    wifiMsg(`已连接 ${targetSsid}`, 'ok');
    renderJoin();
    let found = false;
    wifi.nets = wifi.nets.map(n => {
      if (n.ssid === targetSsid) found = true;
      return Object.assign({}, n, { active: n.ssid === targetSsid, saved: n.ssid === targetSsid ? true : n.saved });
    });
    if (!found) wifi.nets.unshift({ ssid: targetSsid, signal: 80, secure: t.secure, active: true, saved: true });
    renderNets();   // 列表按序号点选，也写着哪个「已连接」：数据变了就要马上重画
    renderWifiCard();
    renderIp();
    clearWifiPaneTimer();
    const curTarget = wifi.target;
    wifiPaneTimer = setTimeout(() => {
      wifiPaneTimer = 0;
      if (!wifi.busy && wifi.target === curTarget && $('wifi').classList.contains('on') && $('wJoin').classList.contains('on')) {
        closeWifi();
      }
    }, 1500);
    return;
  }
  // whatever went wrong (the shell already went back to the previous network), let the user type a password next
  if (t.secure) t.mode = 'type';
  if (r.reason === 'password') wifi.pw = '';
  wifiMsg(usingSaved && r.reason === 'password' ? '保存的密码已失效，请重新输入'
    : WIFI_REASONS[r.reason] || ('连接失败' + (r.detail ? '：' + r.detail : '')) + '，已连回原来的网络', 'bad');
  renderJoin();
  wifiFocus();
}
window.thinksmartProgress = function (p) {
  if (wifi.busy && p.id === wifi.connectId && WIFI_STAGES[p.stage]) wifiMsg(WIFI_STAGES[p.stage], 'wait');
};
async function wifiForget() {
  if (wifi.busy || !wifi.target) return;
  if (Date.now() >= wifiForgetArmedUntil) {
    wifiForgetArmedUntil = Date.now() + 4000;
    renderJoin();
    setTimeout(() => { if (Date.now() >= wifiForgetArmedUntil && wifi.target) renderJoin(); }, 4100);
    return;
  }
  wifiForgetArmedUntil = 0;
  clearWifiPaneTimer();
  const opId = ++wifiOpSeq;
  const curTarget = wifi.target;
  const ssid = curTarget.ssid || wifi.ssid;
  if (!ssid) { renderJoin(); return; }
  wifi.busy = true;
  wifiMsg(`正在忘记 ${ssid}…`, 'wait');
  renderJoin();
  const r = await shellCall('forget', { ssid });
  if (opId !== wifiOpSeq || wifi.target !== curTarget) return;
  wifi.busy = false;
  if (!r.ok) {
    wifiMsg(`没能忘记 ${ssid}，请再试一次`, 'bad');
    return renderJoin();
  }
  curTarget.saved = false;
  wifi.target.mode = 'done';
  if (wifiDetail && wifiDetail.ssid === ssid) {
    ++wifiDetailReq;
    wifiDetail = null;
  }
  wifiMsg(`已忘记 ${ssid}，下次连接需要重新输入密码`, 'ok');
  renderJoin();
  wifi.nets = wifi.nets.map(n => n.ssid === ssid ? Object.assign({}, n, { saved: false, active: false }) : n);
  renderNets();
  renderWifiCard();
  renderIp();
  clearWifiPaneTimer();
  wifiPaneTimer = setTimeout(() => {
    wifiPaneTimer = 0;
    if (!wifi.busy && wifi.target === curTarget && $('wifi').classList.contains('on') && $('wJoin').classList.contains('on')) {
      closeWifi();
    }
  }, 1400);
}
$('wClose').addEventListener('click', closeWifi);
$('wScan').addEventListener('click', wifiScan);
$('wHidden').addEventListener('click', () => wifiJoin(null, true));
$('wBack').addEventListener('click', () => { if (!wifi.busy) closeWifi(); });
$('wForget').addEventListener('click', wifiForget);
$('wJoinBtn').addEventListener('click', wifiConnect);
// On pointerdown, not click: cancelling a touch's pointerdown (to keep the field focused and the system
// keyboard up) makes WebKitGTK send no click at all, so a click handler never ran on the device's screen
// (a mouse in a desktop browser still clicks). The on-screen keyboard's keys work the same way.
$('wEye').addEventListener('pointerdown', e => { e.preventDefault(); wifi.showPw = !wifi.showPw; renderJoin(); });
$('wSsid').addEventListener('input', () => {
  let v = $('wSsid').value;
  while (UTF8_ENC.encode(v).length > 32) v = Array.from(v).slice(0, -1).join('');
  if ($('wSsid').value !== v) $('wSsid').value = v;
  wifi.ssid = v;
  if (wifi.target && wifi.target.mode === 'type') $('wJoinBtn').disabled = !canConnect();
});
$('wPw').addEventListener('input', () => {
  let v = $('wPw').value;
  let maxBytes = /^[0-9a-fA-F]+$/.test(v) ? 64 : 63;
  while (UTF8_ENC.encode(v).length > maxBytes) {
    v = Array.from(v).slice(0, -1).join('');
    maxBytes = /^[0-9a-fA-F]+$/.test(v) ? 64 : 63;
  }
  if ($('wPw').value !== v) $('wPw').value = v;
  wifi.pw = v;
  if (wifi.target && wifi.target.mode === 'type') $('wJoinBtn').disabled = !canConnect();
});
$('wSsid').addEventListener('keydown', e => {
  if (e.key !== 'Enter') return;
  e.preventDefault();   // keep the keyboard up: on to the password
  if (wifi.target.secure) $('wPw').focus();
});
$('wPw').addEventListener('keydown', e => {
  if (e.key !== 'Enter') return;
  if (!canConnect()) {
    e.preventDefault();
    if (wifi.pw && UTF8_ENC.encode(wifi.pw).length < 8) wifiMsg('密码至少需要 8 位', 'bad');
    return;
  }
  wifiConnect();
});

/* ---- settings: Connected Wi-Fi DNS (#wDns) ---- */
const wifiDns = { from: 'net', ssid: '', uuid: '', mode: 'auto', d1: '', d2: '', d3: '', effective: [], busy: false, seq: 0 };
const normNetPunct = s => String(s || '').replace(/。/g, '.').replace(/：/g, ':').replace(/，/g, ',').replace(/；/g, ';');
function normalizeDnsFields() {
  for (const k of ['d1', 'd2', 'd3']) wifiDns[k] = normNetPunct(wifiDns[k]).trim();
  if (/[\s,;]+/.test(wifiDns.d1)) {
    const parts = wifiDns.d1.split(/[\s,;]+/).filter(Boolean).slice(0, 3);
    if (parts.length > 1) {
      wifiDns.d1 = parts[0] || '';
      if (!wifiDns.d2) wifiDns.d2 = parts[1] || '';
      if (!wifiDns.d3 && parts[2]) wifiDns.d3 = parts[2] || '';
    }
  }
}
const dnsMsg = (txt, kind) => {
  $('wDnsMsg').className = 'w-msg' + (kind ? ' ' + kind : '');
  $('wDnsMsg').innerHTML = (kind === 'wait' ? '<span class="w-spin"></span>' : '') + esc(txt);
};
function _fillDnsFromDetail(d) {
  if (!d || !d.connected) return;
  wifiDns.ssid = d.ssid || '';
  wifiDns.uuid = d.uuid || '';
  const dns = d.dns || {};
  wifiDns.mode = dns.mode === 'manual' ? 'manual' : 'auto';
  const list = Array.isArray(dns.servers) ? dns.servers : [];
  wifiDns.d1 = list[0] || '';
  wifiDns.d2 = list[1] || '';
  wifiDns.d3 = list[2] || '';
  wifiDns.effective = Array.isArray(dns.effective) ? dns.effective : [];
}
function renderWifiDns() {
  const locked = wifiDns.busy || !wifiDns.uuid;
  $('wDnsSub').textContent = wifiDns.ssid ? `当前网络：${wifiDns.ssid}` : '当前未连接 Wi-Fi';
  for (const b of $('wDnsModeSeg').querySelectorAll('button')) {
    b.classList.toggle('on', b.dataset.dnsMode === wifiDns.mode);
    b.disabled = locked;
  }
  const effTxt = wifiDns.effective.length ? wifiDns.effective.join(' · ') : '暂未报告';
  $('wDnsEffective').textContent = `当前生效 DNS：${effTxt}`;
  $('wDnsManualBox').hidden = wifiDns.mode !== 'manual';
  if ($('wDns1').value !== wifiDns.d1) $('wDns1').value = wifiDns.d1;
  if ($('wDns2').value !== wifiDns.d2) $('wDns2').value = wifiDns.d2;
  if ($('wDns3').value !== wifiDns.d3) $('wDns3').value = wifiDns.d3;
  $('wDns1').disabled = $('wDns2').disabled = $('wDns3').disabled = locked;
  for (const b of $('wDnsPresets').querySelectorAll('button')) {
    b.classList.toggle('on', b.dataset.dns1 === wifiDns.d1.trim() && b.dataset.dns2 === wifiDns.d2.trim() && !wifiDns.d3.trim());
    b.disabled = locked;
  }
  $('wDnsTestBtn').hidden = wifiDns.mode !== 'manual';
  $('wDnsTestBtn').disabled = locked;
  $('wDnsSaveBtn').disabled = locked;
}
async function openWifiDns(from) {
  if (wifiDns.busy) return;
  clearWifiPaneTimer();
  const seq = ++wifiDns.seq;
  const ssid = from === 'join' && wifi.target ? wifi.target.ssid : '';
  Object.assign(wifiDns, { from, ssid: ssid || wifiCurStatus?.ssid || '', uuid: '',
    mode: 'auto', d1: '', d2: '', d3: '', effective: [] });
  dnsMsg('正在读取 Wi-Fi 配置…', 'wait');
  $('wifi').classList.add('on');
  syncSheetOpenClass();
  wifiPane('wDns');
  renderWifiDns();
  const r = await loadWifiDetail(ssid);
  if (seq !== wifiDns.seq || !$('wifi').classList.contains('on') || !$('wDns').classList.contains('on')) return;
  if (r?.ok && r.connected && r.uuid) {
    _fillDnsFromDetail(r);
    dnsMsg('');
  } else {
    if (r?.ok && !r.connected) wifiDns.ssid = '';
    dnsMsg(r?.error || (r?.ok ? '当前未连接 Wi-Fi，请先连接网络' : '读取 Wi-Fi 失败，请返回后重试'), 'bad');
  }
  renderWifiDns();
}
async function testWifiDns() {
  if (wifiDns.busy || !wifiDns.uuid || wifiDns.mode !== 'manual') return;
  normalizeDnsFields();
  renderWifiDns();
  const servers = [wifiDns.d1, wifiDns.d2, wifiDns.d3].filter(Boolean);
  if (!servers.length) {
    dnsMsg('请先填写至少一个 DNS 地址', 'bad');
    $('wDns1').focus();
    return;
  }
  blurSheetInput();
  wifiDns.busy = true;
  dnsMsg(`正在并发测试 ${servers.length} 个 DNS 响应速度…`, 'wait');
  renderWifiDns();
  try {
    const r = await shellCall('test_dns', { uuid: wifiDns.uuid, ssid: wifiDns.ssid, servers });
    if (r?.ok) dnsMsg(`DNS 测试通过：${r.summary}`, 'ok');
    else {
      if (r?.reason === 'not_active') wifiDns.uuid = '';
      dnsMsg(r?.error || 'DNS 连通测试未通过', 'bad');
    }
  } finally {
    wifiDns.busy = false;
    renderWifiDns();
  }
}
async function saveWifiDns() {
  if (wifiDns.busy || !wifiDns.uuid) return;
  normalizeDnsFields();
  renderWifiDns();
  const servers = [wifiDns.d1, wifiDns.d2, wifiDns.d3].filter(Boolean);
  if (wifiDns.mode === 'manual' && !servers.length) {
    dnsMsg('请填写至少一个有效的 DNS 地址（或点上方预设）', 'bad');
    $('wDns1').focus();
    return;
  }
  blurSheetInput();
  wifiDns.busy = true;
  dnsMsg('正在保存并应用 DNS 设置…', 'wait');
  renderWifiDns();
  try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'busy' })); } catch (e) {}
  try {
    const r = await shellCall('set_dns', { uuid: wifiDns.uuid, ssid: wifiDns.ssid, mode: wifiDns.mode, servers });
    if (r && r.ok) {
      ++wifiDetailReq;
      wifiDetail = r;
      _fillDnsFromDetail(r);
      renderWifiDetail();
      dnsMsg(r.note || '已生效', 'ok');
      toast(r.note || 'DNS 设置已更新');
      try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'ok' })); } catch (e) {}
    } else {
      if (r?.reason === 'not_active') wifiDns.uuid = '';
      dnsMsg((r && r.error) || '修改 DNS 失败', 'bad');
      try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: '' })); } catch (e) {}
    }
  } finally {
    wifiDns.busy = false;
    renderWifiDns();
  }
}

$('netDnsBtn').addEventListener('click', () => openWifiDns('net'));
$('wOpenDns').addEventListener('click', () => openWifiDns('join'));
$('wDnsBack').addEventListener('click', () => {
  if (wifiDns.busy) return;
  blurSheetInput();
  if (wifiDns.from === 'join' && wifi.target) { wifiPane('wJoin'); renderJoin(); }
  else closeWifi();
});
$('wDnsModeSeg').addEventListener('click', e => {
  if (wifiDns.busy) return;
  const b = elTarget(e)?.closest?.('button[data-dns-mode]');
  if (!b) return;
  wifiDns.mode = b.dataset.dnsMode;
  dnsMsg('');
  renderWifiDns();
});
$('wDnsPresets').addEventListener('click', e => {
  if (wifiDns.busy) return;
  const b = elTarget(e)?.closest?.('button[data-dns1]');
  if (!b) return;
  wifiDns.mode = 'manual';
  wifiDns.d1 = b.dataset.dns1 || '';
  wifiDns.d2 = b.dataset.dns2 || '';
  wifiDns.d3 = '';
  dnsMsg('');
  renderWifiDns();
});
for (const [id, key] of [['wDns1', 'd1'], ['wDns2', 'd2'], ['wDns3', 'd3']]) {
  $(id).addEventListener('input', () => { wifiDns[key] = $(id).value; dnsMsg(''); renderWifiDns(); });
}
$('wDns1').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); $('wDns2').focus(); } });
$('wDns2').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); $('wDns3').focus(); } });
$('wDns3').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); saveWifiDns(); } });
$('wDnsTestBtn').addEventListener('click', testWifiDns);
$('wDnsSaveBtn').addEventListener('click', saveWifiDns);

/* ---- settings: Bluetooth speaker (bt.py; pairing only in the 3-minute "add a phone" window) ---- */
function btPlaying(d) {
  const song = [d.title, d.artist].filter(Boolean).join(' · ');
  return song || '正在播放';
}
function renderBluetooth() {
  const b = ui.bluetooth;
  const on = !!(b && b.available && b.enabled);
  if (!b) return;
  $('btSwitch').setAttribute('aria-checked', String(on));
  $('btSwitch').disabled = !b.available;
  $('btCard').classList.toggle('off', !on);
  $('btName').textContent = on && b.name ? `手机上显示为「${b.name}」。放歌时叫小智或闹钟响，歌声会自动变小。` : '';
  let note;
  if (!b.available) note = '找不到蓝牙，或者蓝牙服务没有运行';
  else if (!b.enabled) note = '打开后手机可以连上来放歌';
  else if (b.window) note = `正在等手机连接，还剩 ${b.window} 秒：在手机蓝牙里点「${b.name}」`;
  else note = '连过的手机在蓝牙设置里点一下就能连上';
  if (on && b.direct) note += ' 注意：系统层版本较旧，手机的声音没经过客户端，放歌时很难唤醒。';
  $('btNote').textContent = note;
  const phones = b.devices || [];
  $('btList').innerHTML = phones.length ? phones.map(d =>
    `<div class="al phone${d.streaming ? ' live' : ''}"><i>手机</i><div class="al-text"><b>${esc(d.name)}</b>` +
    `<span${d.streaming ? ' class="live"' : ''}>${d.streaming ? esc(btPlaying(d)) : d.connected ? '已连接' : '已配对，没连着'}</span></div>` +
    (btIsArmed(d.address) ? `<button class="bt al-del armed" data-addr="${esc(d.address)}">确认忘记</button></div>`
                          : `<button class="bt al-del" data-addr="${esc(d.address)}">忘记</button></div>`)).join('')
    : '<div class="alarm-empty">还没有连过的手机</div>';
  $('btAdd').classList.toggle('on', !!b.window);
  $('btAdd').textContent = b.window ? `停止等待（${b.window} 秒）` : '＋ 添加手机';
}
// 「忘记」 needs a second tap within 4 s. Kept by address, not on the button: while 添加手机 waits
// the list is redrawn every second (the countdown), which would drop a state kept on the DOM.
let btArmed = null;   // {addr, until}
const btIsArmed = addr => !!btArmed && btArmed.addr === addr && Date.now() < btArmed.until;
async function btPost(body) {
  return postJson('/api/bluetooth', body);   // {ok: false} after it has shown the error
}
$('btSwitch').addEventListener('click', () => btPost({ enabled: !(ui.bluetooth && ui.bluetooth.enabled) }));
$('btAdd').addEventListener('click', () => btPost({ window: !(ui.bluetooth && ui.bluetooth.window) }));
$('btList').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('.al-del');
  if (!b) return;
  if (!btIsArmed(b.dataset.addr)) {
    btArmed = { addr: b.dataset.addr, until: Date.now() + 4000 };
    renderBluetooth();
    setTimeout(renderBluetooth, 4100);
    return;
  }
  btArmed = null;
  btPost({ remove: b.dataset.addr }).then(r => { if (r && r.ok !== false) toast('已忘记，这台手机要重新配对才能连'); });
});

/* ---- settings: AirPlay mirroring & audio switch (thinksmart-airplay.service) ---- */
let airplayBusy = false, airplayEtag = '';
function renderAirplay() {
  const ap = ui.airplay;
  const swEl = $('airplaySwitch'), noteEl = $('airplayNote');
  if (!swEl || !noteEl) return;
  if (!ap) {
    noteEl.textContent = '正在读取状态…';
    return;
  }
  const on = !!(ap.available && ap.enabled);
  swEl.setAttribute('aria-checked', String(on));
  swEl.disabled = !ap.available || airplayBusy;
  const devName = ap.name || 'ThinkSmart';
  if (!ap.available) noteEl.textContent = '未检测到投屏组件（uxplay）';
  else if (!on) noteEl.textContent = '已关闭 · 打开后苹果设备可无线投屏画面或隔空播放音频';
  else if (ap.running === false) noteEl.textContent = '已开启 · 投屏服务正在启动…';
  else if (ap.mirroring) noteEl.textContent = `正在投屏画面 · 设备名「${devName}」`;
  else if (ap.streaming) noteEl.textContent = `正在隔空播放音频 · 设备名「${devName}」`;
  else noteEl.textContent = `已开启 · iPhone / iPad 控制中心点「屏幕镜像」选「${devName}」即可连接`;
}
async function pollAirplay() {
  try {
    const r = await fetch('/api/airplay', {
      cache: 'no-store',
      headers: airplayEtag ? { 'If-None-Match': airplayEtag } : undefined,
    });
    if (r.status === 304) return;
    if (r.ok) {
      airplayEtag = r.headers.get('ETag') || '';
      ui.airplay = await r.json();
      renderAirplay();
    }
  } catch (e) {}
}
$('airplaySwitch').addEventListener('click', async () => {
  if (airplayBusy) return;
  airplayEtag = '';
  const want = !(ui.airplay && ui.airplay.enabled);
  airplayBusy = true;
  if (ui.airplay) ui.airplay = Object.assign({}, ui.airplay, { enabled: want });
  renderAirplay();
  try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'busy' })); } catch (e) {}
  try {
    const r = await postJson('/api/airplay', { enabled: want });
    if (r && typeof r.enabled === 'boolean') ui.airplay = r;
    if (r && r.ok !== false) {
      try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'ok' })); } catch (e) {}
    } else {
      try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: '' })); } catch (e) {}
      await pollAirplay();
    }
  } finally {
    airplayBusy = false;
    renderAirplay();
  }
});


// 关机: halts the system (it stays dark with the power cable in), so unplugging can't damage it
let powerArmed = 0;
function renderPower() {
  $('powerBtn').textContent = Date.now() - powerArmed < 5000 ? '确认关机' : '关机';
  $('powerBtn').classList.toggle('armed', Date.now() - powerArmed < 5000);
}
$('powerBtn').addEventListener('click', async () => {
  if (Date.now() - powerArmed > 5000) {
    powerArmed = Date.now();
    renderPower();
    setTimeout(renderPower, 5100);
    return toast('关机后要拔掉电源，等 30 秒再插上才会开机，再点一下「确认关机」');
  }
  powerArmed = 0;
  renderPower();
  const r = await (await post('/api/power-off', {}))?.json?.();
  if (!r || !r.ok) toast((r && r.error) || '没能关机', 'error');
});
function blurSheetInput() {
  const ae = document.activeElement;
  if (ae && ae.closest && ae.closest('#settings, #wifi, #sheet') && typeof ae.blur === 'function') ae.blur();
  window.ThinkSmartKeyboard?.hide?.();
}
function closeBaseSheets() {
  cancelMicHold();
  stopSheetScroll(true);
  blurSheetInput();
  clearWifiPaneTimer();
  if (wifi.busy) { ++wifiOpSeq; wifi.busy = false; wifi.connectId = null; }
  clearTimeout(dispPollTimer); dispPollTimer = 0;
  $('settings')?.classList.remove('on');
  $('wifi')?.classList.remove('on');
  $('sheet')?.classList.remove('on');
  syncSheetOpenClass();
}
window.__tsCloseBaseSheets = closeBaseSheets;
$('settingsClose').addEventListener('click', () => {
  cancelMicHold();
  stopSheetScroll(true);
  blurSheetInput();
  clearTimeout(dispPollTimer); dispPollTimer = 0;
  $('settings').classList.remove('on');
});
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape' || document.body.classList.contains('ringing')) return;
  if ($('sheet').classList.contains('on')) {
    openSheet(false);
    e.preventDefault();
  } else if ($('wifi').classList.contains('on')) {
    if ($('wJoin').classList.contains('on') && !wifi.busy) wifiList();
    else closeWifi();
    e.preventDefault();
  } else if ($('settings').classList.contains('on')) {
    $('settingsClose').click();
    e.preventDefault();
  }
});

/* ---- 设置 → 对话: the current model's conversation ---- */
function entryModel(entry) {
  return ui.models.options.find(o => o.entry === entry) || ui.models.current;
}

function renderHead() {
  const n = ui.thread.messages.length;
  $('headMeta').textContent = n ? `${n} 条` : '';
  $('chatEmpty').hidden = n > 0 || !!$('pending');
}

function fmtTime(t) {
  const d = new Date(t * 1000);
  return pad(d.getHours()) + ':' + pad(d.getMinutes());
}

// A reply grows sentence by sentence; attach optional native rich media card container (.msg-rich)
function fillMsg(el, m) {
  const txt = m.text || '';
  const ts = fmtTime(m.time);
  const root = el.roleRoot || (el.roleRoot = (m.role === 'bot' ? el.querySelector('.body-txt') : el));
  if (!el._txtNode) {
    root.textContent = '';
    el._txtNode = document.createTextNode(txt);
    root.appendChild(el._txtNode);
    el._cutEl = null;
    if (m.interrupted) {
      el._cutEl = document.createElement('span');
      el._cutEl.className = 'cut';
      el._cutEl.textContent = '已打断';
      root.appendChild(el._cutEl);
    }
    el._tsEl = document.createElement('span');
    el._tsEl.className = 'ts';
    el._tsEl.textContent = ts;
    root.appendChild(el._tsEl);
  } else {
    if (el._txtNode.nodeValue !== txt) el._txtNode.nodeValue = txt;
    if (m.interrupted && !el._cutEl) {
      el._cutEl = document.createElement('span');
      el._cutEl.className = 'cut';
      el._cutEl.textContent = '已打断';
      root.insertBefore(el._cutEl, el._tsEl);
    } else if (!m.interrupted && el._cutEl) {
      el._cutEl.remove();
      el._cutEl = null;
    }
    if (el._tsEl && el._tsEl.textContent !== ts) el._tsEl.textContent = ts;
  }
  if (m.role === 'bot') {
    const rc = el._rcEl || (el._rcEl = el.querySelector('.msg-rich'));
    if (rc && typeof window.__tsDecorateBotMsg === 'function') window.__tsDecorateBotMsg(rc, m);
  }
}

let msgElById = new Map();
function msgEl(m) {
  const el = document.createElement('div');
  el.className = 'msg ' + m.role;
  el.dataset.id = m.id;
  if (m.role === 'bot') {
    el.innerHTML = `<img class="tile" src="${esc(logoSrc(entryModel(m.entry)))}" alt=""><div class="body"><div class="body-txt"></div><div class="msg-rich"></div></div>`;
  }
  fillMsg(el, m);
  if (m.id != null) msgElById.set(String(m.id), el);
  return el;
}

const chatOn = () => setSection === 'chat' && $('settings').classList.contains('on');
// force: the section was just opened. Otherwise only when the end is in view: reading older messages isn't pulled away.
function scrollDown(force) {
  const box = $('messages');
  if (force || (chatOn() && box.scrollHeight - box.scrollTop - box.clientHeight < 260)) box.scrollTop = box.scrollHeight;
}
const dayKey = t => { const d = new Date(t * 1000); return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`; };
function dayEl(t) {
  const el = document.createElement('div');
  el.className = 'day';
  el.textContent = dayText(t);
  return el;
}

let liveMsgEl = null;
function renderThread() {
  const box = $('messages');
  liveMsgEl = null;
  msgElById.clear();
  box.textContent = '';
  let day = '';
  for (const m of ui.thread.messages) {
    if (m.time && dayKey(m.time) !== day) { day = dayKey(m.time); box.appendChild(dayEl(m.time)); }
    box.appendChild(msgEl(m));
  }
  markLive();
  renderPending();
  renderHead();
  scrollDown(true);
}

function upsertMessage(m) {
  if (m.entry !== ui.thread.entry) return;
  const i = ui.thread.messages.findIndex(x => x.id === m.id);
  // a rich card belongs to the answer its tool was called for: the tool of this turn, kept while the answer grows
  if (m.role === 'user' && i < 0) ui.lastTool = null;
  if (m.role === 'bot') {
    const had = i >= 0 ? ui.thread.messages[i]._tool : null;
    if (had) m._tool = had;
    else if (ui.lastTool && Math.abs((m.time || (Date.now() / 1000)) - (ui.lastTool.time || 0)) < 35) m._tool = ui.lastTool;
  }
  const box = $('messages');
  if (i >= 0) {
    ui.thread.messages[i] = m;
    let el = m.id != null ? msgElById.get(String(m.id)) : null;
    if (!el || !el.isConnected) el = box.querySelector(`[data-id="${m.id}"]`);
    if (el) {
      if (m.id != null) msgElById.set(String(m.id), el);
      fillMsg(el, m);
    }
  } else {
    const last = ui.thread.messages[ui.thread.messages.length - 1];
    if (m.time && (!last || !last.time || dayKey(last.time) !== dayKey(m.time))) box.insertBefore(dayEl(m.time), $('pending'));
    ui.thread.messages.push(m);
    const end = chatOn() && (box.scrollHeight - box.scrollTop - box.clientHeight < 260);
    box.insertBefore(msgEl(m), $('pending'));
    while (ui.thread.messages.length > 200) {
      const old = ui.thread.messages.shift();
      if (old && old.id != null) {
        const key = String(old.id);
        const oldEl = msgElById.get(key) || box.querySelector(`[data-id="${old.id}"]`);
        if (oldEl) {
          if (liveMsgEl === oldEl) liveMsgEl = null;
          oldEl.remove();
        }
        msgElById.delete(key);
      }
      while (
        box.firstElementChild &&
        box.firstElementChild.classList.contains('day') &&
        (!box.firstElementChild.nextElementSibling ||
         box.firstElementChild.nextElementSibling.classList.contains('day') ||
         box.firstElementChild.nextElementSibling.id === 'pending')
      ) {
        box.firstElementChild.remove();
      }
    }
    if (end) box.scrollTop = box.scrollHeight;
  }
  markLive();
  renderHead();
  scrollDown();
  try { window.dispatchEvent(new CustomEvent('ts-voice-msg', { detail: m })); } catch (e) {}
}

function markLive() {
  // the reply being spoken right now: its logo gets a ring
  const box = $('messages');
  if (liveMsgEl && liveMsgEl.isConnected) liveMsgEl.classList.remove('live');
  liveMsgEl = null;
  const last = ui.thread.messages[ui.thread.messages.length - 1];
  if (ui.status.state === 'speaking' && last && last.role === 'bot') {
    let el = last.id != null ? msgElById.get(String(last.id)) : null;
    if (!el || !el.isConnected) el = box.querySelector(`[data-id="${last.id}"]`);
    if (el) { el.classList.add('live'); liveMsgEl = el; }
  }
}

// Placeholder at the end of the conversation while the user talks or the model thinks
function renderPending() {
  const shown = shownState();
  // recognising: the user stopped and the hub is turning it into text (it can take a few seconds)
  const kind = ui.status.recognising && !ui.ptt ? 'user recog' : shown === 'listening' ? (ui.ptt ? 'user ptt' : 'user') :
    shown === 'thinking' ? 'bot' : '';
  let el = $('pending');
  if (el && el.dataset.kind === kind) return;
  if (el) el.remove();
  if (!kind) return;
  el = document.createElement('div');
  el.id = 'pending';
  el.dataset.kind = kind;
  el.className = 'msg pending ' + kind;
  if (kind.startsWith('user')) {
    el.innerHTML = `<span class="wave">${'<b></b>'.repeat(5)}</span>${kind === 'user recog' ? '正在识别…' : ui.ptt ? '说完松开' : '正在听…'}`;
  } else {
    el.innerHTML = `<img class="tile" src="${esc(logoSrc(entryModel(ui.thread.entry)))}" alt="">` +
      `<div class="body"><span class="dots"><i></i><i></i><i></i></span><span class="label">正在思考</span></div>`;
  }
  const box = $('messages'), end = chatOn() && (box.scrollHeight - box.scrollTop - box.clientHeight < 260);
  box.appendChild(el);
  if (end) box.scrollTop = box.scrollHeight;
  renderHead();
}

/* ---- overlays ---- */
let toastTimer = null;
function toast(text, kind) {
  const t = $('toast');
  t.textContent = text;
  t.className = 'toast on' + (kind === 'error' ? ' error' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = 'toast' + (kind === 'error' ? ' error' : ''); }, kind === 'error' ? 4500 : 2500);
}

let hudTimer = null;
function showVolume(v) {
  $('hudFill').style.transform = `scaleX(${Math.max(0, Math.min(100, v)) / 100})`;
  $('hudNum').textContent = v;
  $('hud').classList.add('on');
  clearTimeout(hudTimer);
  hudTimer = setTimeout(() => $('hud').classList.remove('on'), 1600);
}

/* ---- events from the client ---- */
const recentBotTools = new Map();
function saveBotTools(msgs) {
  if (!Array.isArray(msgs)) return;
  for (const m of msgs) {
    if (m && m.role === 'bot' && m._tool && m.text) {
      const k = `${m.entry || ''}\n${m.text}`;
      recentBotTools.delete(k);
      recentBotTools.set(k, m._tool);
      while (recentBotTools.size > 32) recentBotTools.delete(recentBotTools.keys().next().value);
    }
  }
}
function restoreBotTools(msgs) {
  if (!Array.isArray(msgs)) return;
  for (const m of msgs) {
    if (m && m.role === 'bot' && !m._tool && m.text) {
      const t = recentBotTools.get(`${m.entry || ''}\n${m.text}`);
      if (t) m._tool = t;
    }
  }
}
const handlers = {
  snapshot(s) {
    if (ui.build && s.build && s.build !== ui.build) return location.reload();   // client restarted (deployed)
    ui.build = s.build;
    cancelMicHold();
    saveBotTools(ui.thread.messages);
    restoreBotTools(s.thread && s.thread.messages);
    ui.status = s.status; ui.models = server.models = s.models; ui.thread = server.thread = s.thread;
    switching = null;
    for (const k in seenThreads) delete seenThreads[k];
    seenThreads[s.thread.entry] = s.thread.messages;
    if (s.update) { ui.version = s.version; ui.update = s.update; }
    if (s.alarms) ui.alarms = s.alarms;
    if (s.bluetooth) ui.bluetooth = s.bluetooth;
    if (s.airplay) ui.airplay = s.airplay;
    if (s.display) handlers.display(s.display);
    renderModels(); renderThread(); renderStatus(); renderAlarms(); renderBluetooth(); renderAirplay();
    if (s.status && s.status.screen_phase) {   // 'awake' too: the event that ended the screensaver may have been missed while reconnecting
      handlers.screen({
        phase: s.status.screen_phase,
        night: !!s.status.screen_night,
        style: s.status.screen_style || s.status.screensaver?.style,
        preview: !!s.status.screen_preview,
        reason: 'snapshot',
      });
    }
  },
  screen(d) {
    if (!d || typeof d !== 'object') return;
    screenRevision++;
    if (d.phase) ui.status.screen_phase = d.phase;
    ui.status.screen_night = !!d.night;
    if (d.phase === 'awake') _syncXzClockOnWake();
    try { window.dispatchEvent(new CustomEvent('ts-screen-phase', { detail: d })); } catch (e) {}
  },
  power(p) {
    const reboot = p.state === 'reboot';
    $('powerOffTitle').textContent = reboot ? '正在重启' : '正在关机';
    $('powerOffSub').textContent = reboot ? '大约 1 分钟后自动亮起来' : '屏幕变黑后等 10 秒再拔掉电源';
    $('powerOff').classList.toggle('on', reboot || p.state === 'off');
  },
  update(u) {
    ui.update = u;
    renderUpdate();
  },
  state(s) {
    ui.status = s;
    if (s && s.brightness && typeof s.brightness.level === 'number' && !dispState.auto) {
      dispState.level = s.brightness.level;
      dispState.dimmed = !!s.brightness.dimmed;
      if (brightEdit === null) renderBright();
    }
    renderStatus(); markLive(); renderHead();
  },
  model(m) {
    server.models = m;
    if (switching && (!m.current || m.current.entry !== switching)) return;
    ui.models = m; renderModels(); renderStatus();
  },
  thread(t) {
    saveBotTools(ui.thread.messages);
    if (t.reset) {
      for (const k in seenThreads) delete seenThreads[k];   // cleared, or the hub's history loaded
      if (!t.messages || !t.messages.length) recentBotTools.clear();
    } else if (t.evict_from && Array.isArray(t.evict_ids) && seenThreads[t.evict_from]) {
      const gone = new Set(t.evict_ids);
      seenThreads[t.evict_from] = seenThreads[t.evict_from].filter(x => !x || !gone.has(x.id));
    }
    restoreBotTools(t.messages);
    server.thread = t;
    seenThreads[t.entry] = t.messages;
    if (switching && t.entry !== switching) return;
    ui.thread = t; renderThread();
  },
  message: m => upsertMessage(m),
  toast: t => toast(t.text, t.kind),
  volume(v) {
    // a ring's own volume (keys while it rings) is shown, but isn't the device volume
    if (!v.ring) { ui.status.volume = v.volume; renderVol(); }
    if (v.source !== 'page') showVolume(v.volume);
  },
  alarms(a) {
    ui.alarms = a; renderAlarms();
  },
  bluetooth(b) {
    ui.bluetooth = b; renderBluetooth();
  },
  airplay(ap) {
    airplayEtag = '';
    ui.airplay = ap; renderAirplay();
  },
  display(d) {
    if (!d || typeof d !== 'object') return;
    Object.assign(dispState, {
      loaded: true,
      auto: !!d.auto,
      level: typeof d.level === 'number' ? d.level : dispState.level,
      lux: d.lux,
      sensor_ok: !!d.sensor_ok,
      dimmed: !!d.dimmed,
    });
    if (brightEdit === null) renderBright();
  },
  theme(d) {
    if (!d || !d.theme) return;
    if (window.__tsTheme && typeof window.__tsTheme.set === 'function') {
      window.__tsTheme.set(d.theme);
    } else if (d.theme === 'auto') {
      try { localStorage.setItem('ts.themeMode', 'auto'); } catch (e) {}
      const h = new Date().getHours();
      const autoLight = h >= 7 && h < 19;
      try { localStorage.setItem('ts.theme', autoLight ? 'light' : 'dark'); } catch (e) {}
      document.documentElement.classList.toggle('ts-light', autoLight);
    } else if (d.theme === 'light' || d.theme === 'dark') {
      try { localStorage.setItem('ts.themeMode', 'manual'); localStorage.setItem('ts.theme', d.theme); } catch (e) {}
      document.documentElement.classList.toggle('ts-light', d.theme === 'light');
    }
    if (brightEdit === null) renderBright();
  },
  navigate(n) {
    if (!n || !n.page || document.body.classList.contains('ringing')) return;
    if (typeof window.__tsNavigate === 'function') {
      window.__tsNavigate(n);
      return;
    }
    const p = n.page;
    if (p === 'home') {
      closeBaseSheets();
      if (typeof window.__tsGoHome === 'function') window.__tsGoHome();
    } else if (p === 'music' && typeof window.__tsOpenSub === 'function') {
      window.__tsOpenSub('http://127.0.0.1:8091/');
    } else if (p === 'radio' && typeof window.__tsOpenSub === 'function') {
      window.__tsOpenSub('http://127.0.0.1:8091/', 'openRadio');
    } else if (p === 'server' && typeof window.__tsOpenSub === 'function') {
      window.__tsOpenSub('http://127.0.0.1:8092/', 'overview');
    } else if (p === 'tutor' && typeof window.__tsOpenSub === 'function') {
      window.__tsOpenSub('http://127.0.0.1:8096/');
    } else if (p === 'settings') {
      if (typeof window.__tsCloseSub === 'function') window.__tsCloseSub(false);
      if (typeof window.__tsOpenUnifiedSettings === 'function') window.__tsOpenUnifiedSettings(n.section || true);
      else if (typeof window.__tsOpenSettings === 'function') window.__tsOpenSettings(n.section || true);
    } else if (p === 'weather' && typeof window.__tsOpenHomeWeather === 'function') {
      window.__tsOpenHomeWeather(n.city || '');
    } else if (p === 'alarms' && typeof window.__tsOpenHomeAlarms === 'function') {
      window.__tsOpenHomeAlarms();
    } else if (p === 'messages' && typeof window.__tsOpenHomeMessages === 'function') {
      window.__tsOpenHomeMessages();
    } else if (p === 'countdown' && typeof window.__tsOpenHomeCountdown === 'function') {
      window.__tsOpenHomeCountdown();
    } else if (p === 'timer' && typeof window.__tsOpenHomeFocus === 'function') {
      window.__tsOpenHomeFocus();
    } else if (p === 'sleep' && typeof window.__tsOpenHomeSleep === 'function') {
      window.__tsOpenHomeSleep();
    }
  },
  tool(t) {
    const card = window.__tsHasCard;   // a lookup (the time, a search) doesn't push out a tool that has a card
    if (!(t && t.source === 'hub' && /^(?:self\.|self_)/.test(t.name || ''))) {
      if (!(typeof card === 'function' && card(ui.lastTool) && !card(t))) ui.lastTool = t;
    }
    try { window.dispatchEvent(new CustomEvent('ts-voice-tool', { detail: t })); } catch (e) {}
  },
  level(l) {
    const v = ui.status.state === 'speaking' ? Math.min(1, l.out * 6) : micLevel(l.mic);
    if (ui.status.state === 'listening' || ui.status.state === 'speaking') {
      const now = performance.now();
      if (!ui._lvlSentAt || now - ui._lvlSentAt >= 48) {
        ui._lvlSentAt = now;
        try { window.dispatchEvent(new CustomEvent('ts-voice-level', { detail: { v, state: ui.status.state } })); } catch (e) {}
      }
    }
  },
  plugins(d) {
    window.__tsPlugins = (d && d.flags) ? d.flags : {};
    applySettingsPluginVisibility(window.__tsPlugins);
    try { window.dispatchEvent(new CustomEvent('ts-plugins-changed', { detail: window.__tsPlugins })); } catch (e) {}
  },
  ota(d) {
    if (d && typeof d === 'object') {
      try { window.dispatchEvent(new CustomEvent('ts-ota-changed', { detail: d })); } catch (e) {}
    }
  },
  wake_test(d) {
    if (d && typeof d === 'object') {
      try { window.dispatchEvent(new CustomEvent('ts-wake-test', { detail: d })); } catch (e) {}
    }
  },
  assistant(d) {
    if (d && typeof d === 'object') {
      try { window.dispatchEvent(new CustomEvent('ts-assistant-changed', { detail: d })); } catch (e) {}
    }
  },
};

function applySettingsPluginVisibility(flags) {
  const f = (flags && typeof flags === 'object') ? flags : {};
  const dockMap = { '8092': 'monitor', '8096': 'tutor' };
  for (const [go, pid] of Object.entries(dockMap)) {
    const btn = $('baseDock')?.querySelector(`button[data-go="${go}"]`);
    if (btn) btn.hidden = f[pid] === false;
  }
  const navVis = {
    study: f.study !== false || f.tutor !== false || f.focus !== false,
  };
  for (const [sec, ok] of Object.entries(navVis)) {
    const nb = $('setNav')?.querySelector(`button[data-sec="${sec}"]`);
    if (nb) nb.hidden = !ok;
  }
  if ($('airplayCard')) $('airplayCard').hidden = f.airplay === false;
  if ($('settings')?.classList.contains('on')) {
    const curBtn = $('setNav')?.querySelector(`button[data-sec="${setSection}"]`);
    if (curBtn && curBtn.hidden) showSection('plugins');
  }
}
window.addEventListener('ts-plugins-changed', e => applySettingsPluginVisibility((e && e.detail) || window.__tsPlugins));
if (window.__tsPlugins) applySettingsPluginVisibility(window.__tsPlugins);

function connectEvents() {
  const es = new EventSource('/events');
  for (const [name, fn] of Object.entries(handlers)) es.addEventListener(name, e => {
    fn(JSON.parse(e.data));
    if (name === 'state' || name === 'snapshot') _syncXzClockOnWake();
  });
}

/* ---- buttons ---- */
function post(path, body) {
  const opts = { method: 'POST', keepalive: path === '/api/ptt/stop' };
  if (body) Object.assign(opts, { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  return fetch(path, opts).catch(() => toast('客户端没有响应', 'error'));
}

// Mic: a tap wakes (or interrupts a reply and listens); holding it is push-to-talk
function pttStart() {
  ui.ptt = true;
  $('btnMic').classList.add('hold');
  renderStatus();
}
function pttEnd() {
  ui.ptt = false;
  $('btnMic').classList.remove('hold');
  renderStatus();
}
addEventListener('blur', cancelMicHold);
addEventListener('pagehide', cancelMicHold);
document.addEventListener('visibilitychange', () => { if (document.hidden) cancelMicHold(); });
$('btnMic').addEventListener('pointerdown', e => {
  if (e.isPrimary === false || (e.pointerType === 'mouse' && e.button !== 0)) return;
  e.preventDefault();
  try { $('btnMic').setPointerCapture(e.pointerId); } catch (_) {}
  if (!ui.status.connected && ui.status.state === 'idle' && ui.status.mic !== false && !ui.ringing && !(ui.alarms && ui.alarms.ringing)) fetch('/api/prewarm', { method: 'POST' }).catch(() => {});
  if (holdTimer) clearTimeout(holdTimer);
  holdTimer = setTimeout(() => {
    holdTimer = null;
    pttCurSeq = ++pttSeq;
    pttStart();
    post('/api/ptt/start', { page: pttPage, seq: pttCurSeq });
  }, 350);
});
function release() {
  if (holdTimer) {
    clearTimeout(holdTimer);
    holdTimer = null;
    post('/api/wake');
  } else if (ui.ptt) {
    const s = pttCurSeq;
    pttEnd();
    post('/api/ptt/stop', { page: pttPage, seq: s });
  }
}
$('btnMic').addEventListener('pointerup', release);
$('btnMic').addEventListener('pointercancel', cancelMicHold);
$('btnMic').addEventListener('lostpointercapture', () => {
  if (holdTimer) { clearTimeout(holdTimer); holdTimer = null; }
  else if (ui.ptt) release();
});
$('btnMic').addEventListener('pointerleave', e => {
  if ($('btnMic').hasPointerCapture && $('btnMic').hasPointerCapture(e.pointerId)) return;
  if (holdTimer) { clearTimeout(holdTimer); holdTimer = null; }
  else if (ui.ptt) release();
});
$('modelPill').addEventListener('click', () => openSheet(true));
$('setModel').addEventListener('click', () => openSheet(true));
$('sheetClose').addEventListener('click', () => openSheet(false));
document.addEventListener('contextmenu', e => e.preventDefault());

for (const [q, tint, icon] of SUGGEST) {
  const b = document.createElement('button');
  b.className = 'chip';
  b.innerHTML = `<i style="background:var(--${tint}-soft);color:var(--${tint}-ink)"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${icon}</svg></i>${esc(q)}`;
  b.addEventListener('click', () => post('/api/text', { text: q }));
  $('chips').appendChild(b);
}
$('chatSendForm').addEventListener('submit', async e => {
  e.preventDefault();
  const inp = $('chatInp'), btn = $('chatSendBtn');
  const txt = (inp.value || '').trim();
  if (!txt || btn.disabled) return;
  btn.disabled = true;
  try {
    const r = await postJson('/api/text', { text: txt });
    if (r && r.ok !== false) {
      inp.value = '';
      blurSheetInput();
      scrollDown(true);
    }
  } finally {
    btn.disabled = false;
  }
});

let _xzClockT = 0;
function scheduleXzClock() {
  clearTimeout(_xzClockT);
  tick();
  const now = new Date();
  _xzClockT = setTimeout(scheduleXzClock, 60000 - now.getSeconds() * 1000 - now.getMilliseconds() + 50);
}
scheduleXzClock();
document.addEventListener('visibilitychange', () => { if (!document.hidden) scheduleXzClock(); });
const _syncXzClockOnWake = () => { if (Math.floor(Date.now() / 60000) !== _xzClockMin) scheduleXzClock(); };
for (const ev of ['pointerdown', 'touchstart']) addEventListener(ev, _syncXzClockOnWake, { capture: true, passive: true });
renderStatus();
renderThread();
connectEvents();
setTimeout(() => {
  if (!dispState.loaded) pollDisplayState();
  if (!ui.airplay) pollAirplay();
  renderIp();
}, 2100);
setTimeout(wifiPrimeCached, 4200);
