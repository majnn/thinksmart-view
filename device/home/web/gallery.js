/* ===== 画报主题（gallery） 2026-12-17 Claude r84 =====
   主题商店里的第二套主题，只换「桌面」这一页；音乐、天气、相框、Muse、工具箱这些页面两套共用。
   - 平时：电子相框的照片一次一张轮播（裁掉不到 7% 就铺满，不然完整显示 + 模糊底；没开相框、还没有照片、照片打不开，
     或后台选了「只用天气画报」时，换成跟着天气和早中晚变化的天气画报），只留远处也看得清的大字时间、天气、「接下来」、
     新留言和正在放的歌。
   - 点一下：经典桌面的日历、音乐、留言卡片和底栏浮在变暗的照片上（就是经典桌面那几张卡，功能完全一样），左上角换成
     小一号的时间和天气；8 秒没碰自动收起，点空白处马上收起；开着弹窗或别的页面时不收。
   - 夜里 0:00–6:30（和熄屏程序的「夜里」一样）：不放照片，只剩暗暖色的时钟和最近的闹钟，每 5 分钟挪一点位置。
   - 画报开着、停在桌面上、又不是夜里时，屏保画面不盖上来（画报自己就是）；和单独打开电子相框不同，这只是「软暂停」：
     屏保时间到了照常调暗，到熄屏时间照常熄屏，屏幕不会整天亮着。
   大屏是 CPU 画、GPU 合成：会动的只有 transform / opacity（照片慢慢推近、换图淡入、雨雪），雨雪闲置 30 秒（body.still）
   就停；不用 backdrop-filter，完整显示的模糊底用相框那套 80×50 小画布放大。样式只用整数 px、400/700 字重、字号不小于 15px。
   用到主页里的：st、visible、pluginOn、upItems、UP_ICON、wIcon、wKind、AQ_LEVEL、lastWeatherBase、sunTimes、pfBuildSlides、
   pfPreload、pfPhotoUrl、pfMakeBackdrop、pfMemoryYears、pfFmtTaken、musicAct、safeCover、cover0、ambCover、ambMeta、
   openMessages、openCountdownPage、openWeatherPage、syncSaverHold。主页在 render() 最后调 tsGalleryOnState()，
   syncSaverHold() 里问 tsGalleryHoldsSaver()。
   Claude 12-18 r89：天气画报换成真照片（Wikimedia Commons 精选风景照，7 种天气 × 清晨/白天/傍晚/夜晚，web/wx/*.webp）；
   左上角写着地方、作者和许可（CC BY / CC BY-SA 要求署名），详细出处在 web/wx/CREDITS.md。照片打不开才退回代码画的那套。 */
(() => {
  'use strict';
  const THEME_ID = 'gallery';
  const NIGHT_END = 6 * 60 + 30;          // 夜里 0:00–6:30
  const UI_MS = 8000;                     // 点一下以后多久没碰就收起
  const MIN_SEC = 30;                     // 桌面上的照片最快 30 秒换一张
  const COVER_CROP = 0.07;                // 和相框一样：铺满只裁掉不到 7% 才铺满，不然完整显示 + 模糊底
  const FULL_PAGES = ['cpage', 'musePage', 'photoFramePage', 'wpage', 'tpage', 'toolPage'];   // 盖满整屏的页面：画报整个藏起来
  const COVER_PAGES = FULL_PAGES.concat(['modal']);                                            // 弹窗：画报还在后面，但不收起、不换图
  const WEEK = ['星期日', '星期一', '星期二', '星期三', '星期四', '星期五', '星期六'];
  const ICON_MSG = '<path d="M4 5h16v11H10l-5 4v-4H4z"/><path d="M8 9h8M8 12.5h5"/>';
  const ICON_PAUSE = '<rect x="6" y="5" width="4" height="14" rx="1.2"/><rect x="14" y="5" width="4" height="14" rx="1.2"/>';
  const ICON_PLAY = '<path d="M8 5.5v13a1 1 0 0 0 1.5.86l10.2-6.5a1 1 0 0 0 0-1.72L9.5 4.64A1 1 0 0 0 8 5.5z"/>';
  const de = document.documentElement;
  const byId = id => document.getElementById(id);
  const pad2 = n => String(n).padStart(2, '0');
  const escH = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  const setTxt = (el, s) => { if (el && el.textContent !== s) el.textContent = s; };
  const has = name => { try { return typeof window[name] === 'function'; } catch (_) { return false; } };

  let active = false, built = false, uiOn = false, night = false;
  let hideT = 0, chipT = 0, chipIdx = 0, holdSig = '', orientKey = '', uiAt = 0;
  let backdrop = 'photos', sceneKey = '', sceneOverride = null;
  let wxSlot = '', posterMeta = null;     // 天气照片：现在铺的是哪一张（名字:盖色），它的署名
  const wxFail = {};                      // 打不开的照片 → 时间，10 分钟内先用代码画的
  const sig = {};
  // 照片
  let photos = [], pSet = {}, slides = [], sIdx = 0, sTimer = 0, showGen = 0, loadGen = 0, pLoading = false, showing = false;
  let photoSource = null, listCtl = null, slideCtl = null;
  let pLoadedSig = null, pRetryT = 0, pFail = 0, layerNo = 0, clearT = 0, kbFlip = false, photoShown = false;

  /* ---------- 样式 ---------- */
  const CSS = `
#tsGal, #tsGalTop { display: none; }
html.gal-on body { background: #07090d; }
html.gal-on #tsGal { display: block; position: fixed; left: 0; top: 0; right: 0; bottom: 0; z-index: 1; overflow: hidden; background: #07090d; contain: strict; }
html.gal-on #tsGalTop { display: block; position: fixed; left: 0; top: 0; right: 0; bottom: 0; z-index: 3; pointer-events: none; }
html.gal-on .wrap { z-index: 2; opacity: 0; visibility: hidden; transition: opacity .2s ease, visibility 0s linear .2s; will-change: opacity; }
html.gal-on:not(.gal-ui) .wrap, html.gal-on:not(.gal-ui) .wrap * { pointer-events: none !important; }
html.gal-on.gal-ui .wrap { opacity: 1; visibility: visible; transition: opacity .2s ease, visibility 0s linear 0s; }
html.gal-on #clockCard { visibility: hidden !important; }
html.gal-on #wIcon * { animation: none !important; will-change: auto !important; }
html.gal-cov #tsGal, html.gal-cov #tsGalTop { visibility: hidden; }
html.gal-cov .gal-kb { animation-play-state: paused; }
html.gal-cov .gal-fx, html.gal-night .gal-fx, html.gal-photo .gal-fx { display: none; }
html.gal-photo .gal-scene { visibility: hidden; }
.gal-bg, .gal-scene, .gal-fx, .gal-layer, .gal-shade, .gal-dim, .gal-info, .gal-nl { position: absolute; left: 0; top: 0; right: 0; bottom: 0; }
.gal-scene svg { display: block; width: 100%; height: 100%; }
.gal-wp { position: absolute; left: 0; top: 0; right: 0; bottom: 0; opacity: 0; transition: opacity 1.4s ease; will-change: opacity; }
.gal-wp.on { opacity: 1; }
.gal-wimg { position: absolute; left: 0; top: 0; width: 100%; height: 100%; object-fit: cover; object-position: var(--lp, 50% 50%); }
.gal-wt { position: absolute; left: 0; top: 0; right: 0; bottom: 0; }
.gal-wt.gal-wtn { background: rgba(6,10,28,.6); }
.gal-wt.gal-wtd { background: rgba(14,12,24,.34); }
.gal-fx { overflow: hidden; pointer-events: none; }
.gal-fx i { position: absolute; left: 0; right: 0; top: -240px; bottom: 0; background-repeat: repeat; will-change: transform; animation: galFall 1s linear infinite; }
.gal-fx i.b { animation-duration: 1.7s; }
.gal-fx i.snow { animation-duration: 16s; }
.gal-fx i.snow.b { animation-duration: 26s; }
@keyframes galFall { from { transform: translate3d(0px, 0px, 0px); } to { transform: translate3d(0px, 240px, 0px); } }
body.still .gal-fx i, body.paused .gal-fx i { animation-play-state: paused; }
.gal-layer { opacity: 0; overflow: hidden; transition: opacity 1.4s ease; will-change: opacity; }
.gal-layer.on { opacity: 1; }
.gal-kb { position: absolute; left: 0; top: 0; right: 0; bottom: 0; will-change: transform; }
.gal-kb.kb-in { animation: galKbIn 33s ease-out forwards; }
.gal-kb.kb-out { animation: galKbOut 33s ease-out forwards; }
@keyframes galKbIn { from { transform: scale(1); } to { transform: scale(1.06); } }
@keyframes galKbOut { from { transform: scale(1.06); } to { transform: scale(1); } }
body.paused .gal-kb { animation-play-state: paused; }
.gal-img { position: absolute; left: 0; top: 0; width: 100%; height: 100%; }
.gal-img.cover { object-fit: cover; }
.gal-img.contain { object-fit: contain; }
.gal-blur { position: absolute; left: 0; top: 0; width: 100%; height: 100%; opacity: .8; }
.gal-shade { pointer-events: none; background: linear-gradient(180deg, rgba(4,6,10,.42) 0px, rgba(4,6,10,0) 200px), linear-gradient(0deg, rgba(4,6,10,.8) 0px, rgba(4,6,10,.46) 230px, rgba(4,6,10,0) 480px); }
html[data-theme="light"] .gal-shade { background: linear-gradient(180deg, rgba(4,6,10,.3) 0px, rgba(4,6,10,0) 190px), linear-gradient(0deg, rgba(250,248,244,.97) 0px, rgba(250,248,244,.92) 200px, rgba(250,248,244,.6) 270px, rgba(250,248,244,0) 400px); }
.gal-dim { pointer-events: none; background: rgba(4,6,10,.52); opacity: 0; transition: opacity .2s ease; will-change: opacity; }
html.gal-ui .gal-dim { opacity: 1; }
html[data-theme="light"] .gal-dim { background: rgba(250,248,244,.5); }
.gal-info { pointer-events: none; color: #ffffff; transition: opacity .2s ease; will-change: opacity; }
html.gal-ui .gal-info, html.gal-night .gal-info { opacity: 0; }
html.gal-ui .gal-info *, html.gal-night .gal-info * { pointer-events: none !important; }
html[data-theme="light"] .gal-info { color: #1c1812; }
.gal-clock { position: absolute; left: 54px; bottom: 40px; }
.gal-row { display: flex; align-items: center; gap: 30px; }
.gal-time { height: 164px; font-size: 184px; line-height: 164px; font-weight: 700; letter-spacing: -6px; margin-left: -8px; white-space: nowrap; text-shadow: 0 2px 18px rgba(0,0,0,.3); }
.gal-wx { display: flex; align-items: center; gap: 14px; padding-top: 8px; }
.gal-wx:empty { display: none; }
@media (orientation: landscape) {
  .gal-wx.wide { align-self: flex-start; padding-top: 6px; }
}
.gal-wx .gw-i svg { display: block; width: 76px; height: 76px; }
.gal-wx b { display: block; font-size: 64px; line-height: 70px; font-weight: 700; letter-spacing: -1px; text-shadow: 0 1px 12px rgba(0,0,0,.3); }
.gal-wx small { display: flex; align-items: center; gap: 10px; font-size: 24px; line-height: 32px; white-space: nowrap; text-shadow: 0 1px 8px rgba(0,0,0,.35); }
.gal-air { font-style: normal; font-size: 17px; line-height: 28px; height: 28px; padding: 0 10px; border-radius: 14px; text-shadow: none; background: rgba(61,220,151,.24); color: #c4f7df; }
.gal-air.aq2 { background: rgba(245,192,74,.26); color: #ffe7ad; }
.gal-air.aq3, .gal-air.aq4 { background: rgba(255,138,92,.3); color: #ffd2bf; }
.gal-air.aq5, .gal-air.aq6 { background: rgba(232,84,110,.34); color: #ffd0da; }
html[data-theme="light"] .gal-time, html[data-theme="light"] .gal-wx b, html[data-theme="light"] .gal-wx small, html[data-theme="light"] .gal-date { text-shadow: none; }
html[data-theme="light"] .gal-air { background: #d6f2e4; color: #0d6b43; }
html[data-theme="light"] .gal-air.aq2 { background: #f6e6bd; color: #7a5200; }
html[data-theme="light"] .gal-air.aq3, html[data-theme="light"] .gal-air.aq4 { background: #f8d9cb; color: #8f3410; }
html[data-theme="light"] .gal-air.aq5, html[data-theme="light"] .gal-air.aq6 { background: #f5cfd7; color: #8c1730; }
.gal-date { margin-top: 14px; font-size: 32px; line-height: 40px; font-weight: 700; white-space: nowrap; text-shadow: 0 1px 10px rgba(0,0,0,.32); }
.gal-date span { margin-left: 16px; font-size: 26px; font-weight: 400; color: rgba(255,255,255,.84); }
html[data-theme="light"] .gal-date span { color: rgba(28,24,18,.7); }
.gal-chips { position: absolute; top: 26px; right: 28px; display: flex; flex-direction: column; align-items: flex-end; gap: 12px; pointer-events: auto; }
.gal-chip { display: flex; align-items: center; gap: 10px; height: 54px; max-width: 560px; padding: 0 22px 0 16px; border-radius: 27px; background: rgba(10,14,22,.6); color: #ffffff; font-size: 20px; line-height: 28px; white-space: nowrap; }
.gal-chip svg.i { width: 26px; height: 26px; }
.gal-chip b { font-weight: 700; overflow: hidden; text-overflow: ellipsis; }
.gal-chip small { font-size: 18px; color: rgba(255,255,255,.8); }
.gal-chip span { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.gal-chip.msg { background: rgba(245,192,74,.96); color: #3b2905; }
.gal-chip.swap { animation: galSwap .5s ease backwards; }
@keyframes galSwap { from { opacity: 0; } to { opacity: 1; } }
html[data-theme="light"] .gal-chip:not(.msg) { background: rgba(250,248,244,.92); color: #1c1812; }
html[data-theme="light"] .gal-chip:not(.msg) small { color: rgba(28,24,18,.66); }
.gal-cap { position: absolute; left: 28px; top: 26px; display: flex; align-items: center; gap: 10px; max-width: 560px; height: 44px; padding: 0 18px; border-radius: 22px; background: rgba(10,14,22,.5); color: #ffffff; font-size: 18px; white-space: nowrap; overflow: hidden; }
.gal-cap:empty { display: none; }
.gal-cap em { flex: none; font-style: normal; font-weight: 700; color: #ffd98a; }
.gal-cap span { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.gal-cap span.d { flex: none; }
/* 天气照片的署名：两行，上面地方、下面作者和许可（类名都带 gal- 前缀：主页有全局的 .wx 天气卡片和 .night / .dim） */
.gal-cap.gal-capwx { display: block; height: auto; padding: 8px 18px 9px; border-radius: 18px; }
.gal-cap.gal-capwx:empty { display: none; }
.gal-cap.gal-capwx em, .gal-cap.gal-capwx span { display: block; overflow: hidden; text-overflow: ellipsis; }
.gal-cap.gal-capwx em { color: #ffffff; font-size: 18px; line-height: 24px; }
.gal-cap.gal-capwx span { margin-top: 2px; font-size: 15px; line-height: 20px; color: rgba(255,255,255,.8); }
.gal-music { position: absolute; right: 28px; bottom: 40px; display: flex; align-items: center; gap: 14px; height: 92px; max-width: 380px; padding: 0 14px; border-radius: 28px; background: rgba(10,14,22,.62); color: #ffffff; pointer-events: auto; }
.gal-music[hidden] { display: none; }
.gal-music img { flex: none; width: 64px; height: 64px; border-radius: 16px; object-fit: cover; }
.gal-music .gm-t { display: flex; flex-direction: column; min-width: 0; }
.gal-music .gm-t b { font-size: 22px; line-height: 30px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.gal-music .gm-t small { font-size: 17px; line-height: 24px; color: rgba(255,255,255,.74); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.gal-music .gm-btn { flex: none; width: 64px; height: 64px; border-radius: 32px; background: #ffffff; color: #10141c; display: flex; align-items: center; justify-content: center; }
.gal-music .gm-btn svg { width: 28px; height: 28px; fill: currentColor; stroke: none; }
html[data-theme="light"] .gal-music { background: rgba(250,248,244,.94); color: #1c1812; box-shadow: 0 0 0 1px rgba(28,24,18,.08); }
html[data-theme="light"] .gal-music .gm-t small { color: rgba(28,24,18,.62); }
html[data-theme="light"] .gal-music .gm-btn { background: #1c1812; color: #faf8f4; }
/* 夜里那一层叫 gal-nl：不能叫 gal-night，不然 <html class="gal-night"> 自己也会被 display:none */
.gal-nl { display: none; align-items: center; justify-content: center; background: #000000; }
html.gal-night .gal-nl { display: flex; }
html.gal-ui .gal-nt { visibility: hidden; }
html.gal-night .gal-bg, html.gal-night .gal-shade { visibility: hidden; }
.gal-nt { max-width: calc(100% - 80px); min-width: 0; display: flex; flex-direction: column; align-items: center; gap: 16px; will-change: transform; }
.gal-nt b { font-size: 220px; line-height: 200px; font-weight: 400; letter-spacing: -4px; color: #9a6a28; white-space: nowrap; }
.gal-nt span { max-width: 100%; overflow: hidden; text-overflow: ellipsis; font-size: 26px; line-height: 34px; color: #7a5420; white-space: nowrap; }
.gal-head { position: absolute; display: flex; flex-direction: column; justify-content: flex-end; align-items: flex-start; padding: 0 0 26px 34px; box-sizing: border-box; color: #ffffff; opacity: 0; transition: opacity .2s ease; will-change: opacity; }
html.gal-ui .gal-head { opacity: 1; }
.gal-h-time { font-size: 136px; line-height: 128px; font-weight: 700; letter-spacing: -4px; margin-left: -4px; white-space: nowrap; text-shadow: 0 2px 14px rgba(0,0,0,.28); }
.gal-h-date { margin-top: 6px; font-size: 30px; line-height: 40px; font-weight: 700; white-space: nowrap; text-shadow: 0 1px 8px rgba(0,0,0,.3); }
.gal-h-date span { margin-left: 14px; font-size: 24px; font-weight: 400; color: rgba(255,255,255,.84); }
.gal-h-wx { margin-top: 16px; display: inline-flex; align-items: center; gap: 10px; height: 60px; padding: 0 22px 0 12px; border-radius: 30px; background: rgba(10,14,22,.56); color: #ffffff; font-size: 24px; pointer-events: none; }
.gal-h-wx:empty { display: none; }
html.gal-ui .gal-h-wx { pointer-events: auto; }
.gal-h-wx svg { width: 44px; height: 44px; }
.gal-h-wx b { font-size: 30px; font-weight: 700; }
html[data-theme="light"]:not(.gal-night) .gal-head { color: #1c1812; }
html[data-theme="light"]:not(.gal-night) .gal-h-time, html[data-theme="light"]:not(.gal-night) .gal-h-date { text-shadow: none; }
html[data-theme="light"]:not(.gal-night) .gal-h-date span { color: rgba(28,24,18,.7); }
html[data-theme="light"]:not(.gal-night) .gal-h-wx { background: rgba(250,248,244,.94); color: #1c1812; box-shadow: 0 0 0 1px rgba(28,24,18,.08); }
@media (orientation: portrait) {
  .gal-shade { background: linear-gradient(180deg, rgba(4,6,10,.42) 0px, rgba(4,6,10,0) 220px), linear-gradient(0deg, rgba(4,6,10,.82) 0px, rgba(4,6,10,.55) 300px, rgba(4,6,10,0) 600px); }
  html[data-theme="light"] .gal-shade { background: linear-gradient(180deg, rgba(4,6,10,.3) 0px, rgba(4,6,10,0) 200px), linear-gradient(0deg, rgba(250,248,244,.97) 0px, rgba(250,248,244,.92) 280px, rgba(250,248,244,.6) 360px, rgba(250,248,244,0) 520px); }
  .gal-clock { left: 44px; bottom: 44px; }
  .gal-row { flex-direction: column; align-items: flex-start; gap: 4px; }
  .gal-time { height: 172px; font-size: 192px; line-height: 172px; }
  .gal-wx { padding-top: 0; }
  .gal-music { bottom: 400px; max-width: 420px; }
  .gal-chips { top: 24px; right: 24px; }
  .gal-chip { max-width: 400px; }                                  /* 24 + 340 + 12 + 400 + 24 = 800：左上角的说明和右上角的提示不会叠在一起 */
  .gal-cap { left: 24px; top: 24px; max-width: 340px; }
  .gal-wimg { object-position: var(--pp, 50% 50%); }
  .gal-nt b { font-size: 180px; line-height: 170px; }
  .gal-img.contain { object-position: 50% 22%; }   /* 竖屏放不满的横图往上挪，避开下面的时钟 */
}
`;

  /* ---------- 天气画报的备用画法：用代码画的山、湖、小屋，跟着天气和早中晚变色（r89 起平时铺照片，照片打不开才画它） ---------- */
  const hexRgb = c => [parseInt(c.slice(1, 3), 16), parseInt(c.slice(3, 5), 16), parseInt(c.slice(5, 7), 16)];
  const mix = (a, b, t) => { const A = hexRgb(a), B = hexRgb(b); return '#' + A.map((v, i) => Math.max(0, Math.min(255, Math.round(v + (B[i] - v) * t))).toString(16).padStart(2, '0')).join(''); };
  const grayOf = c => { const [r, g, b] = hexRgb(c); const y = Math.round(0.3 * r + 0.59 * g + 0.11 * b); return '#' + [y, y, y].map(v => v.toString(16).padStart(2, '0')).join(''); };
  function rng(seed) {
    let a = seed >>> 0;
    return () => { a = (a + 0x6D2B79F5) >>> 0; let t = a; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
  }
  const strHash = s => { let h = 2166136261; for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); } return h >>> 0; };
  // 早中晚的底色：天空三段、太阳 / 月亮、远中近三层山、湖面、岸、云
  const PERIODS = {
    dawn:  { sky: ['#2a3363', '#a0637e', '#f4b88c'], sun: '#ffe6bd', glow: '#ffc08e', far: '#a08aa9', mid: '#6f5d86', near: '#3d3657', lake: ['#efb497', '#5f5180'], shore: '#221d34', cloud: '#ffd9c7', win: '#ffcf7a' },
    day:   { sky: ['#2c6cbd', '#67a3e2', '#d4eaf9'], sun: '#fff8da', glow: '#fff3bf', far: '#a9c6de', mid: '#6f9abd', near: '#3d6c83', lake: ['#a7d0ec', '#3b74a1'], shore: '#21384a', cloud: '#ffffff', win: '#ffe2a6' },
    dusk:  { sky: ['#1c2252', '#81497a', '#f49b69'], sun: '#ffc489', glow: '#ff9f6c', far: '#8e6d8e', mid: '#5c4669', near: '#2d2742', lake: ['#e9956f', '#47385f'], shore: '#191526', cloud: '#ffbb9c', win: '#ffcf7a' },
    night: { sky: ['#040a1a', '#0c1a38', '#22395f'], sun: '#f4e8c2', glow: '#8ea8dc', far: '#1d2c49', mid: '#152038', near: '#0b1424', lake: ['#18315a', '#060d1b'], shore: '#050a14', cloud: '#8e9dbb', win: '#ffc966' },
  };
  // 天气对颜色的影响：发灰多少、压暗多少、提亮多少，云几朵，太阳 / 月亮还看不看得见
  const WEATHER = {
    clear:  { gray: 0, dark: 0, light: 0, clouds: 1, sun: 1, stars: 1 },
    partly: { gray: .1, dark: 0, light: 0, clouds: 6, sun: .92, stars: .55 },
    cloudy: { gray: .58, dark: .06, light: 0, clouds: 11, sun: 0, stars: 0, overcast: 1 },
    rain:   { gray: .64, dark: .24, light: 0, clouds: 11, sun: 0, stars: 0, overcast: 1, fx: 'rain' },
    storm:  { gray: .62, dark: .44, light: 0, clouds: 12, sun: 0, stars: 0, overcast: 1, fx: 'rain' },
    snow:   { gray: .5, dark: 0, light: .3, clouds: 9, sun: 0, stars: 0, overcast: 1, fx: 'snow', snowy: 1 },
    fog:    { gray: .72, dark: 0, light: .24, clouds: 0, sun: 0, stars: 0, fog: 1 },
  };
  function tone(c, wx, per) {
    let out = wx.gray ? mix(c, grayOf(c), wx.gray) : c;
    if (wx.dark) out = mix(out, '#090c13', wx.dark);
    if (wx.light) out = mix(out, per === 'night' ? '#4a5670' : '#eef2f6', wx.light);
    return out;
  }
  function ridge(r, W, H, base, amp, sharp) {
    const ph = [r() * 6.283, r() * 6.283, r() * 6.283], fq = [1.1 + r() * 1.1, 2.4 + r() * 1.6, 6 + r() * 4];
    const step = Math.max(8, Math.round(W / 96));
    const pts = [];
    for (let x = 0; x <= W; x += step) {
      const t = x / W;
      const peak = 1 - Math.abs(Math.sin(t * fq[0] * Math.PI + ph[0]));
      const roll = 0.5 + 0.5 * Math.sin(t * fq[1] * Math.PI * 2 + ph[1]);
      const fine = Math.sin(t * fq[2] * Math.PI * 2 + ph[2]);
      pts.push(`${x} ${(base - amp * (sharp * peak * peak + (1 - sharp) * roll * 0.8 + 0.07 * fine)).toFixed(1)}`);
    }
    pts.push(`${W} ${(base - amp * 0.3).toFixed(1)}`);
    return `M0 ${H} L${pts.join(' L')} L${W} ${H} Z`;
  }
  function pine(x, y, h) {
    const w = h * 0.42;
    return `M${x.toFixed(1)} ${(y - h).toFixed(1)} L${(x + w * 0.5).toFixed(1)} ${(y - h * 0.45).toFixed(1)} L${(x + w * 0.3).toFixed(1)} ${(y - h * 0.45).toFixed(1)} L${(x + w * 0.62).toFixed(1)} ${y.toFixed(1)} L${(x - w * 0.62).toFixed(1)} ${y.toFixed(1)} L${(x - w * 0.3).toFixed(1)} ${(y - h * 0.45).toFixed(1)} L${(x - w * 0.5).toFixed(1)} ${(y - h * 0.45).toFixed(1)} Z`;
  }
  function sceneSvg(kind, per, W, H) {
    const P = PERIODS[per] || PERIODS.day, wx = WEATHER[kind] || WEATHER.clear;
    const T = c => tone(c, wx, per);
    const land = W >= H, S = Math.min(W, H) / 800;
    const day = new Date().toDateString();
    const rFix = rng(strHash('ts-gallery-hills-' + (land ? 'l' : 'p')));
    const rDay = rng(strHash(`${day}|${kind}|${per}|${W}`));
    const hz = Math.round(H * (land ? 0.64 : 0.6));                 // 湖岸线
    const sky = P.sky.map(T);
    const lakeTop = T(P.lake[0]), lakeBot = T(P.lake[1]);
    const out = [];
    out.push(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true"><defs>`
      + `<linearGradient id="gsSky" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${sky[0]}"/><stop offset=".58" stop-color="${sky[1]}"/><stop offset="1" stop-color="${sky[2]}"/></linearGradient>`
      + `<linearGradient id="gsLake" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${lakeTop}"/><stop offset="1" stop-color="${lakeBot}"/></linearGradient>`
      + `<radialGradient id="gsGlow"><stop offset="0" stop-color="${P.glow}" stop-opacity=".62"/><stop offset=".35" stop-color="${P.glow}" stop-opacity=".2"/><stop offset="1" stop-color="${P.glow}" stop-opacity="0"/></radialGradient>`
      + `<radialGradient id="gsCloud"><stop offset="0" stop-color="${T(P.cloud)}" stop-opacity="${wx.overcast ? '.5' : '.86'}"/><stop offset=".62" stop-color="${T(P.cloud)}" stop-opacity="${wx.overcast ? '.26' : '.42'}"/><stop offset="1" stop-color="${T(P.cloud)}" stop-opacity="0"/></radialGradient>`
      + `<radialGradient id="gsWin"><stop offset="0" stop-color="${P.win}" stop-opacity=".55"/><stop offset="1" stop-color="${P.win}" stop-opacity="0"/></radialGradient>`
      + `<linearGradient id="gsFog" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ffffff" stop-opacity="0"/><stop offset=".5" stop-color="${per === 'night' ? '#9aa6bd' : '#ffffff'}" stop-opacity="${per === 'night' ? '.22' : '.5'}"/><stop offset="1" stop-color="#ffffff" stop-opacity="0"/></linearGradient>`
      + `</defs><rect width="${W}" height="${H}" fill="url(#gsSky)"/>`);
    // 星星
    if (per === 'night' && wx.stars) {
      let st = '';
      const n = Math.round((land ? 130 : 110) * wx.stars);
      for (let i = 0; i < n; i++) {
        const x = rDay() * W, y = rDay() * hz * 0.78, rr = (0.5 + rDay() * 1.3) * S;
        st += `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${rr.toFixed(2)}" fill="#ffffff" opacity="${(0.25 + rDay() * 0.65).toFixed(2)}"/>`;
      }
      out.push(st);
    }
    // 太阳 / 月亮
    const sunPos = { dawn: [0.3, hz - H * 0.34], day: [0.74, H * (land ? 0.2 : 0.16)], dusk: [0.7, hz - H * 0.32], night: [0.76, H * (land ? 0.19 : 0.15)] }[per] || [0.74, H * 0.2];
    const sx = W * sunPos[0], sy = sunPos[1];
    if (wx.sun) {
      const gr = Math.min(W, H) * (per === 'day' ? 0.34 : 0.4);
      out.push(`<circle cx="${sx.toFixed(1)}" cy="${sy.toFixed(1)}" r="${gr.toFixed(1)}" fill="url(#gsGlow)" opacity="${wx.sun}"/>`);
      if (per === 'night') {
        const mr = 30 * S;
        out.push(`<circle cx="${sx.toFixed(1)}" cy="${sy.toFixed(1)}" r="${mr.toFixed(1)}" fill="${P.sun}" opacity="${wx.sun}"/>`
          + `<circle cx="${(sx - mr * 0.3).toFixed(1)}" cy="${(sy - mr * 0.18).toFixed(1)}" r="${(mr * 0.2).toFixed(1)}" fill="#d8cba3" opacity=".45"/>`
          + `<circle cx="${(sx + mr * 0.28).toFixed(1)}" cy="${(sy + mr * 0.3).toFixed(1)}" r="${(mr * 0.13).toFixed(1)}" fill="#d8cba3" opacity=".4"/>`);
      } else {
        out.push(`<circle cx="${sx.toFixed(1)}" cy="${sy.toFixed(1)}" r="${((per === 'day' ? 38 : 46) * S).toFixed(1)}" fill="${P.sun}" opacity="${wx.sun}"/>`);
      }
    }
    // 云
    const cloud = (cx, cy, sc) => {
      let s = '';
      const parts = [[0, 0, 1, 0.55], [-0.62, 0.12, 0.66, 0.4], [0.64, 0.1, 0.72, 0.42], [-0.22, -0.2, 0.62, 0.42], [0.3, -0.16, 0.56, 0.38], [1.12, 0.18, 0.46, 0.3]];
      for (const [dx, dy, rx, ry] of parts) s += `<ellipse cx="${(cx + dx * 120 * sc).toFixed(1)}" cy="${(cy + dy * 120 * sc).toFixed(1)}" rx="${(rx * 150 * sc).toFixed(1)}" ry="${(ry * 120 * sc).toFixed(1)}" fill="url(#gsCloud)"/>`;
      return s;
    };
    if (wx.overcast) {
      out.push(`<rect x="0" y="0" width="${W}" height="${(hz * 0.62).toFixed(0)}" fill="${T(P.cloud)}" opacity="${per === 'night' ? '.08' : '.16'}"/>`);
    }
    for (let i = 0; i < wx.clouds; i++) {
      let cx = (i + 0.2 + rDay() * 0.6) / Math.max(1, wx.clouds) * W * 1.1 - W * 0.05;
      const cy = hz * (0.1 + rDay() * (wx.overcast ? 0.5 : 0.34));
      if (wx.clouds === 1) cx = sx > W / 2 ? W * (0.16 + rDay() * 0.14) : W * (0.62 + rDay() * 0.14);   // 晴天那一朵别挡住太阳、月亮
      out.push(cloud(cx, cy, S * (0.6 + rDay() * (wx.overcast ? 1.1 : 0.7))));
    }
    // 远、中、近三层山
    const far = T(wx.snowy ? mix(P.far, per === 'night' ? '#7d8aa6' : '#f4f7fa', 0.62) : P.far);
    const mid = T(wx.snowy ? mix(P.mid, per === 'night' ? '#5c6984' : '#dfe7ee', 0.5) : P.mid);
    const near = T(P.near);
    out.push(`<path d="${ridge(rFix, W, H, hz - H * 0.09, H * (land ? 0.2 : 0.14), 0.82)}" fill="${far}"/>`);
    if (wx.fog) out.push(`<rect x="0" y="${(hz - H * 0.2).toFixed(0)}" width="${W}" height="${(H * 0.18).toFixed(0)}" fill="url(#gsFog)"/>`);
    out.push(`<path d="${ridge(rFix, W, H, hz - H * 0.03, H * (land ? 0.12 : 0.09), 0.55)}" fill="${mid}"/>`);
    out.push(`<path d="${ridge(rFix, W, H, hz + 2, H * 0.05, 0.2)}" fill="${near}"/>`);
    if (per === 'dawn' || wx.fog) out.push(`<rect x="0" y="${(hz - H * 0.07).toFixed(0)}" width="${W}" height="${(H * 0.1).toFixed(0)}" fill="url(#gsFog)" opacity="${wx.fog ? 1 : 0.55}"/>`);
    // 湖面和倒影
    out.push(`<rect x="0" y="${hz}" width="${W}" height="${H - hz}" fill="url(#gsLake)"/>`);
    if (wx.sun) {
      let rf = '';
      for (let i = 0; i < 9; i++) {
        const yy = hz + 6 * S + i * (H - hz) * 0.075, ww = (per === 'day' ? 70 : 92) * S * (1 - i * 0.07) * (0.7 + rDay() * 0.5);
        rf += `<rect x="${(sx - ww / 2 + (rDay() - 0.5) * 24 * S).toFixed(1)}" y="${yy.toFixed(1)}" width="${ww.toFixed(1)}" height="${(3 * S).toFixed(1)}" rx="${(1.5 * S).toFixed(1)}" fill="${P.sun}" opacity="${((per === 'night' ? 0.3 : 0.5) - i * (per === 'night' ? 0.03 : 0.045)) * wx.sun}"/>`;
      }
      out.push(rf);
    }
    let sh = '';
    for (let i = 0; i < 7; i++) {
      const yy = hz + (H - hz) * (0.12 + rDay() * 0.8), x = rDay() * W, ww = (60 + rDay() * 180) * S;
      sh += `<rect x="${x.toFixed(1)}" y="${yy.toFixed(1)}" width="${ww.toFixed(1)}" height="${(2 * S).toFixed(1)}" fill="#ffffff" opacity="${per === 'night' ? '.05' : '.1'}"/>`;
    }
    out.push(sh);
    // 前景：左边一道低岸（时间压在上面），右边小山坡上一间亮灯的小屋和几棵松树
    const shore = T(wx.snowy ? mix(P.shore, per === 'night' ? '#3c4a64' : '#e9eef3', 0.78) : P.shore);
    const treeC = T(mix(P.shore, '#000000', 0.25));
    const by = H * (land ? 0.86 : 0.84);
    out.push(`<path d="M0 ${H} L0 ${(by - 22 * S).toFixed(1)} C${(W * 0.16).toFixed(1)} ${(by - 30 * S).toFixed(1)} ${(W * 0.32).toFixed(1)} ${(by + 10 * S).toFixed(1)} ${(W * 0.52).toFixed(1)} ${(by + 26 * S).toFixed(1)} L${(W * 0.52).toFixed(1)} ${H} Z" fill="${shore}"/>`);
    const hx = W * (land ? 0.72 : 0.8), hillTop = H * (land ? 0.74 : 0.73), x0 = hx - W * (land ? 0.3 : 0.36);
    out.push(`<path d="M${x0.toFixed(1)} ${H} C${(x0 + W * 0.08).toFixed(1)} ${(hillTop + 30 * S).toFixed(1)} ${(hx + W * 0.02).toFixed(1)} ${(hillTop - 6 * S).toFixed(1)} ${(hx + W * 0.18).toFixed(1)} ${(hillTop + 4 * S).toFixed(1)} C${(hx + W * 0.3).toFixed(1)} ${(hillTop + 10 * S).toFixed(1)} ${W} ${(hillTop - 16 * S).toFixed(1)} ${W} ${(hillTop - 20 * S).toFixed(1)} L${W} ${H} Z" fill="${shore}"/>`);
    let trees = '';
    const tx = [-0.24, -0.2, -0.06, -0.02, 0.1, 0.14, 0.2].map(v => hx + v * W).filter(x => x > x0 + W * 0.04 && x < W - 8 * S);
    tx.forEach((x, i) => {
      const t = (x - x0) / (W - x0);
      const yb = hillTop + (1 - t) * 34 * S + (i % 2) * 6 * S + 6 * S;
      trees += `<path d="${pine(x, yb, (54 + (i * 37) % 40) * S)}" fill="${treeC}"/>`;
      if (wx.snowy) trees += `<path d="${pine(x, yb - (30 + (i * 37) % 40) * S * 0.5, 22 * S)}" fill="${per === 'night' ? '#8fa0bd' : '#ffffff'}" opacity=".85"/>`;
    });
    out.push(trees);
    const hw = 64 * S, hh = 40 * S, hy = hillTop + 4 * S;
    const lit = per === 'night' || per === 'dusk' || per === 'dawn' || wx.dark > 0.2;
    out.push(`<rect x="${(hx - hw / 2).toFixed(1)}" y="${(hy - hh).toFixed(1)}" width="${hw.toFixed(1)}" height="${hh.toFixed(1)}" fill="${treeC}"/>`
      + `<path d="M${(hx - hw / 2 - 8 * S).toFixed(1)} ${(hy - hh).toFixed(1)} L${hx.toFixed(1)} ${(hy - hh - 30 * S).toFixed(1)} L${(hx + hw / 2 + 8 * S).toFixed(1)} ${(hy - hh).toFixed(1)} Z" fill="${wx.snowy ? (per === 'night' ? '#8fa0bd' : '#f4f7fa') : treeC}"/>`
      + `<rect x="${(hx + hw * 0.18).toFixed(1)} " y="${(hy - hh - 26 * S).toFixed(1)}" width="${(9 * S).toFixed(1)}" height="${(16 * S).toFixed(1)}" fill="${treeC}"/>`);
    if (lit) {
      out.push(`<circle cx="${(hx - hw * 0.16).toFixed(1)}" cy="${(hy - hh * 0.5).toFixed(1)}" r="${(46 * S).toFixed(1)}" fill="url(#gsWin)"/>`
        + `<rect x="${(hx - hw * 0.28).toFixed(1)}" y="${(hy - hh * 0.66).toFixed(1)}" width="${(15 * S).toFixed(1)}" height="${(13 * S).toFixed(1)}" fill="${P.win}"/>`
        + `<rect x="${(hx + hw * 0.08).toFixed(1)}" y="${(hy - hh * 0.66).toFixed(1)}" width="${(15 * S).toFixed(1)}" height="${(13 * S).toFixed(1)}" fill="${P.win}" opacity=".8"/>`);
    }
    if (wx.fog) out.push(`<rect x="0" y="${(H * 0.7).toFixed(0)}" width="${W}" height="${(H * 0.22).toFixed(0)}" fill="url(#gsFog)" opacity=".8"/>`);
    out.push('</svg>');
    return out.join('');
  }
  // 雨、雪：240×240 的一小块图案铺满，往下平移一块的高度循环（只动 transform，GPU 合成）
  function fxTile(kind, per, salt) {
    const r = rng(strHash('fx-' + kind + (salt || '')));
    let s = '';
    if (kind === 'snow') {
      for (let i = 0; i < 26; i++) s += `<circle cx="${(r() * 240).toFixed(1)}" cy="${(r() * 240).toFixed(1)}" r="${(1.2 + r() * 2.6).toFixed(1)}" fill="#ffffff" opacity="${(0.45 + r() * 0.5).toFixed(2)}"/>`;
    } else {
      const c = per === 'night' ? '#b9c7e2' : '#eef3fb';
      for (let i = 0; i < 18; i++) {
        const x = r() * 240, y = r() * 240, l = 16 + r() * 22;
        s += `<path d="M${x.toFixed(1)} ${y.toFixed(1)} l${(-l * 0.18).toFixed(1)} ${l.toFixed(1)}" stroke="${c}" stroke-width="1.6" stroke-linecap="round" opacity="${(0.25 + r() * 0.35).toFixed(2)}"/>`;
      }
    }
    return `url("data:image/svg+xml,${encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" width="240" height="240">${s}</svg>`)}")`;
  }

  /* ---------- 小工具 ---------- */
  const shown = id => { const el = byId(id); return !!(el && el.classList.contains('show')); };
  function covered() {
    if (document.body.classList.contains('ringing')) return true;
    return COVER_PAGES.some(shown);
  }
  const fullCovered = () => FULL_PAGES.some(shown);
  function pageVisible() {
    let v = true;
    try { v = typeof visible === 'undefined' ? true : !!visible; } catch (_) {}
    return v && !document.hidden;
  }
  function isNight(d) { const n = d || new Date(); return n.getHours() * 60 + n.getMinutes() < NIGHT_END; }
  function running() { return active && !night && !covered() && pageVisible(); }
  function holdsSaver() { return active && !night && !covered() && pageVisible(); }
  function curState() { try { return typeof st === 'undefined' ? null : st; } catch (_) { return null; } }
  function weatherNow() { try { return typeof lastWeatherBase === 'undefined' ? null : lastWeatherBase; } catch (_) { return null; } }
  function plug(id) { try { return typeof pluginOn === 'function' ? pluginOn(id) : true; } catch (_) { return true; } }

  /* ---------- 搭页面 ---------- */
  function build() {
    if (built) return;
    built = true;
    const css = document.createElement('style');
    css.id = 'ts-gallery-css';
    css.textContent = CSS;
    document.head.appendChild(css);
    const g = document.createElement('div');
    g.id = 'tsGal';
    g.setAttribute('aria-label', '画报');
    g.innerHTML = '<div class="gal-bg"><div class="gal-scene" id="galScene"></div><div class="gal-fx" id="galFx"></div>'
      + '<div class="gal-layer" id="galLayer0"></div><div class="gal-layer" id="galLayer1"></div></div>'
      + '<div class="gal-shade"></div><div class="gal-dim"></div>'
      + '<div class="gal-info" id="galInfo"><div class="gal-cap" id="galCap"></div><div class="gal-chips" id="galChips"></div>'
      + '<div class="gal-clock"><div class="gal-row"><div class="gal-time num" id="galTime"></div><div class="gal-wx" id="galWx"></div></div><div class="gal-date" id="galDate"></div></div>'
      + `<div class="gal-music" id="galMusic" hidden><img id="galMuCover" alt=""><span class="gm-t"><b id="galMuTitle"></b><small id="galMuArtist"></small></span><button class="gm-btn" id="galMuBtn" type="button" aria-label="暂停"><svg viewBox="0 0 24 24">${ICON_PAUSE}</svg></button></div></div>`
      + '<div class="gal-nl"><div class="gal-nt" id="galNt"><b class="num" id="galNtTime"></b><span id="galNtSub"></span></div></div>';
    document.body.insertBefore(g, document.body.firstChild);
    const top = document.createElement('div');
    top.id = 'tsGalTop';
    top.innerHTML = '<div class="gal-head" id="galHead"><b class="gal-h-time num" id="galHTime"></b><span class="gal-h-date" id="galHDate"></span><button class="gal-h-wx" id="galHWx" type="button" aria-label="天气详情"></button></div>';
    document.body.appendChild(top);

    g.addEventListener('click', e => {
      if (!active) return;
      if (e.target.closest('#galMuBtn')) {
        e.stopPropagation();
        if (has('musicAct')) musicAct('toggle');
        return;
      }
      const chip = e.target.closest('[data-go]');
      if (chip) { e.stopPropagation(); openChip(chip.dataset.go); return; }
      showUi(true);
    });
    byId('galHWx').addEventListener('click', () => { if (active && uiOn && has('openWeatherPage')) openWeatherPage(); });
    const wrap = document.querySelector('.wrap');
    if (wrap) {
      wrap.addEventListener('click', e => {
        if (!active || !uiOn) return;
        const t = e.target;
        if (t === wrap || (t.classList && (t.classList.contains('top') || t.classList.contains('mid')))) showUi(false);
      });
    }
    document.addEventListener('pointerdown', () => { if (active && uiOn) armHide(); }, { capture: true, passive: true });
    byId('mBar')?.addEventListener('pointerup', () => { if (active && uiOn) armHide(); });
    // 点一下刚展开的 450 毫秒里，同一下触摸（WebKitGTK 有时补一个鼠标按下）不能顺手点中刚冒出来的按钮
    document.addEventListener('click', e => {
      if (!active || !uiOn || performance.now() - uiAt > 450) return;
      const t = e.target;
      if (t && t.closest && t.closest('.wrap, #tsGalTop')) { e.preventDefault(); e.stopPropagation(); }
    }, true);
    const mo = new MutationObserver(() => { if (active) sync(); });
    COVER_PAGES.forEach(id => { const el = byId(id); if (el) mo.observe(el, { attributes: true, attributeFilter: ['class'] }); });
    mo.observe(document.body, { attributes: true, attributeFilter: ['class'] });
    document.addEventListener('visibilitychange', () => { if (active) sync(); });
    window.addEventListener('resize', onResize);
  }

  function openChip(go) {
    if (go === 'alarms' || go === 'messages' || go === 'checkins') { if (has('openMessages')) openMessages(go); return; }
    if (go === 'cd') { if (has('openCountdownPage')) openCountdownPage(); return; }
    showUi(true);   // 节气、放假：点开看日历
  }

  /* ---------- 开关 ---------- */
  function setActive(on) {
    if (on === active) return;
    active = on;
    if (on) {
      build();
      night = isNight();
      orientKey = innerWidth >= innerHeight ? 'land' : 'port';
      de.classList.add('gal-on');
      de.classList.toggle('gal-night', night);
      sceneKey = '';
      onState();
    } else {
      clearTimeout(hideT); hideT = 0;
      clearInterval(chipT); chipT = 0;
      resetPhotos(null);
      uiOn = false;
      de.classList.remove('gal-on', 'gal-ui', 'gal-night', 'gal-photo', 'gal-cov');
      if (built) { clearPoster(); byId('galFx').innerHTML = ''; }
      sceneKey = '';
    }
    holdSig = '';
    holdSync();
  }

  function showUi(on) {
    if (!active) return;
    if (on === uiOn) { if (on) armHide(); return; }
    uiOn = on;
    if (on) uiAt = performance.now();
    de.classList.toggle('gal-ui', on);
    if (on) { placeHead(); armHide(); } else { clearTimeout(hideT); hideT = 0; }
    syncChipTimer();
  }
  function armHide() {
    clearTimeout(hideT);
    hideT = setTimeout(() => {
      hideT = 0;
      if (!uiOn || covered()) return;
      if (byId('mBar')?.classList.contains('dragging')) armHide();
      else showUi(false);
    }, UI_MS);
  }
  function placeHead() {
    const hc = byId('clockCard'), h = byId('galHead');
    if (!hc || !h) return;
    const r = hc.getBoundingClientRect();
    h.style.left = Math.round(r.left) + 'px';
    h.style.top = Math.round(r.top) + 'px';
    h.style.width = Math.round(r.width) + 'px';
    h.style.height = Math.round(r.height) + 'px';
  }

  function sync() {
    if (!active) return;
    const n = isNight();
    if (n !== night) {
      night = n;
      de.classList.toggle('gal-night', night);
      if (night) {
        clearPoster();
        byId('galFx').innerHTML = '';
        sceneKey = '';
        paintNight();
      }
    }
    de.classList.toggle('gal-cov', fullCovered());
    const source = !night && wantPhotos() ? photoSig() : null;
    if (source !== photoSource) resetPhotos(source);
    if (running()) {
      refreshScene(false);
      if (source !== null) resumeBackdrop();
    } else pausePhotos();
    if (uiOn) { if (covered()) { clearTimeout(hideT); hideT = 0; } else if (!hideT) armHide(); }
    syncChipTimer();
    holdSync();
  }
  function holdSync() {
    const s = holdsSaver() ? '1' : '0';
    if (s === holdSig) return;
    holdSig = s;
    if (has('syncSaverHold')) { try { syncSaverHold(); } catch (_) {} }
  }

  function onState() {
    if (!active) return;
    const s = curState();
    const bd = s && s.home_theme && s.home_theme.backdrop === 'weather' ? 'weather' : 'photos';
    backdrop = bd;
    paintClock(new Date());
    paintWx();
    paintChips();
    paintMusic();
    sync();
  }

  function onResize() {
    if (!active) return;
    if (uiOn) placeHead();
    const o = innerWidth >= innerHeight ? 'land' : 'port';
    if (o === orientKey) return;
    orientKey = o;
    refreshScene(true);
    if (slides.length && photoShown && !showing && running()) showSlide(sIdx);   // 同一张照片按新的横竖重新铺一遍
  }

  /* ---------- 时间、天气、接下来、留言、音乐 ---------- */
  function lunarText() {
    const el = byId('lunar');
    if (!el) return '';
    const n = el.firstChild;
    return String((n && n.nodeType === 3 ? n.textContent : '') || '').trim();
  }
  function paintClock(d) {
    const hm = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
    setTxt(byId('galTime'), hm);
    setTxt(byId('galHTime'), hm);
    const lun = lunarText();
    const html = `${escH(`${d.getMonth() + 1}月${d.getDate()}日 ${WEEK[d.getDay()]}`)}${lun ? `<span>${escH(lun)}</span>` : ''}`;
    if (html !== sig.date) { sig.date = html; byId('galDate').innerHTML = html; byId('galHDate').innerHTML = html; }
    if (night) paintNight();
  }
  function paintWx() {
    const w = plug('weather') && weatherNow(), n = w && w.now;
    let key = '';
    if (n) key = `${n.icon}|${n.temp}|${n.text}|${w.air ? `${w.air.aqi}|${w.air.category}` : ''}`;
    if (key === sig.wx) return;
    sig.wx = key;
    if (!n) { byId('galWx').innerHTML = ''; byId('galHWx').innerHTML = ''; return; }
    let icon = '';
    try { icon = typeof wIcon === 'function' ? wIcon(n.icon) : ''; } catch (_) {}
    let air = '';
    if (w.air && w.air.aqi) {
      const cat = String(w.air.category || '');
      let lvl = 5;
      try { lvl = (typeof AQ_LEVEL !== 'undefined' && AQ_LEVEL[cat]) || 5; } catch (_) {}
      air = `<i class="gal-air aq${lvl}">${escH(cat.length > 1 ? cat : '空气' + cat)} ${escH(w.air.aqi)}</i>`;
    }
    const temp = n.temp == null || n.temp === '' ? '--' : n.temp;
    byId('galWx').classList.toggle('wide', String(n.text || '').length >= 5 || String(w.air?.category || '').length > 2);
    byId('galWx').innerHTML = `<span class="gw-i">${icon}</span><span class="gw-t"><b class="num">${escH(temp)}°</b><small>${escH(n.text || '')}${air}</small></span>`;
    byId('galHWx').innerHTML = `${icon}<b class="num">${escH(temp)}°</b><span>${escH(n.text || '')}</span>`;
  }
  function unreadMsg() {
    if (!plug('messages')) return null;
    const s = curState();
    const ms = (s && s.messages && s.messages.recent) || [];
    return ms.find(m => m && !m.read_at && (m.due ? !!m.fired : m.source !== 'screen')) || null;
  }
  function upList() {
    try { return (curState() && typeof upItems === 'function') ? upItems().slice(0, 3) : []; } catch (_) { return []; }
  }
  function paintChips(swap) {
    const box = byId('galChips');
    if (!box) return;
    const m = unreadMsg(), ups = upList();
    const up = ups.length ? ups[chipIdx % ups.length] : null;
    let icons = {};
    try { icons = typeof UP_ICON === 'undefined' ? {} : UP_ICON; } catch (_) {}
    const parts = [];
    if (up) parts.push(`<button class="gal-chip up${swap ? ' swap' : ''}" type="button" data-go="${escH(up.go)}"><svg class="i" viewBox="0 0 24 24">${icons[up.k] || icons.cd || ''}</svg><b>${escH(up.title)}</b><small class="num">${escH(up.sub)}</small></button>`);
    if (m) {
      const who = String(m.who || (m.source === 'screen' ? '大屏' : '手机'));
      const txt = m.kind === 'voice' ? '发来一条语音留言' : String(m.text || '').replace(/\s+/g, ' ');
      parts.push(`<button class="gal-chip msg" type="button" data-go="messages"><svg class="i" viewBox="0 0 24 24">${ICON_MSG}</svg><span>${escH(who)}：${escH(txt)}</span></button>`);
    }
    const html = parts.join('');
    // 状态轮询不应重建同一颗按钮，保住触摸和焦点。
    const content = html.replace(' up swap"', ' up"');
    if (content === sig.chips) return;
    sig.chips = content;
    box.innerHTML = html;
  }
  function syncChipTimer() {
    const want = running() && !uiOn && !night && upList().length > 1;
    if (want && !chipT) chipT = setInterval(() => { chipIdx++; paintChips(true); }, 10000);
    else if (!want && chipT) { clearInterval(chipT); chipT = 0; }
  }
  function paintMusic() {
    const el = byId('galMusic');
    if (!el) return;
    const s = curState(), m = s && s.music, t = m && m.track, amb = m && m.ambient;
    const playing = plug('qqmusic') && !!(amb || (m && m.playing && t && !t.missing));
    if (!playing) {
      if (!el.hidden) { el.hidden = true; el.querySelector('img').removeAttribute('src'); }
      sig.music = '';
      return;
    }
    let title = '', artist = '', cover = '';
    try {
      if (amb) {
        const pm = typeof ambMeta === 'function' ? ambMeta(amb.preset) : null;
        title = (pm && pm.name) || amb.primary_name || amb.name || '自然声景';
        artist = '声景';
        cover = typeof ambCover === 'function' ? ambCover() : '';
      } else {
        title = t.title || '未知歌曲';
        artist = t.artist || '';
        cover = (typeof safeCover === 'function' ? safeCover(t.cover) : '') || (typeof cover0 === 'function' ? cover0() : '');
      }
    } catch (_) {}
    const key = `${title}|${artist}|${cover}`;
    el.hidden = false;
    if (key === sig.music) return;
    sig.music = key;
    const img = byId('galMuCover');
    // 离线封面用主页同款占位图，避免旧图和破图图标。
    img.onerror = () => { img.onerror = null; if (active && !el.hidden) img.src = cover0(); };
    if (cover) { img.src = cover; img.hidden = false; } else { img.removeAttribute('src'); img.hidden = true; }
    setTxt(byId('galMuTitle'), title);
    setTxt(byId('galMuArtist'), artist);
  }
  function paintNight() {
    if (!built) return;
    const d = new Date();
    setTxt(byId('galNtTime'), `${d.getHours()}:${pad2(d.getMinutes())}`);
    // 只写 18 小时内的下一个闹钟（夜里看一眼就知道几点响），没有就写日期；提醒、倒计时、吃药提醒不写
    const now = Date.now() / 1000, s = curState();
    const al = plug('alarms') && s && Array.isArray(s.alarms)
      ? s.alarms.filter(a => a && a.kind === 'alarm' && !String(a.label || '').startsWith('吃药提醒') && a.at > now && a.at - now < 18 * 3600).sort((a, b) => a.at - b.at)[0] : null;
    let sub = `${d.getMonth() + 1}月${d.getDate()}日 ${WEEK[d.getDay()]}`;
    if (al) { const t = new Date(al.at * 1000); sub = `闹钟 ${pad2(t.getHours())}:${pad2(t.getMinutes())} ${String(al.label || al.type || '').trim()}`.trim(); }
    setTxt(byId('galNtSub'), sub);
    const k = Math.floor(Date.now() / 300000) % 9;
    byId('galNt').style.transform = `translate3d(${((k % 3) - 1) * 14}px, ${(Math.floor(k / 3) - 1) * 12}px, 0px)`;
  }

  /* ---------- 天气画报：照片（r89） ----------
     18 张 Wikimedia Commons 精选风景照，在 /wx/<名字>.webp（至少 1920×1280，竖屏 800×1280 也不放大）。
     l / p 是横屏 / 竖屏取照片的哪一块（object-position），竖屏只看得到横图中间四成，所以每张单独挑过。
     place 是左上角写的地方；by / lic 是作者和许可（CC BY / CC BY-SA 必须署名），链接和改动说明在 web/wx/CREDITS.md。 */
  const WX_VER = '1218';
  const WX_PHOTO = {
    'clear-dawn':  { place: '新西兰 · 西尔维斯特湖', by: 'Michal Klajban', lic: 'CC BY-SA 4.0', l: '45% 50%', p: '38% 50%' },
    'clear-day':   { place: '瑞士 · 圣莫里茨湖', by: 'Isiwal', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '35% 50%' },
    'clear-dusk':  { place: '冰岛 · 杰古沙龙冰河湖', by: 'Kenny Muir', lic: 'CC BY 2.0', l: '50% 50%', p: '68% 50%' },
    'clear-night': { place: '威尔士 · 奥格温河谷的银河', by: 'John Badham', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '55% 50%' },
    'partly-day':  { place: '喜马拉雅 · 克里尚萨尔湖', by: 'Rohit Sharma', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '42% 50%' },
    'partly-dusk': { place: '尼泊尔 · 朗塘的日落', by: 'Sergey Pesterev', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '45% 50%' },
    'cloudy-day':  { place: '波兰 · 雨后的贝斯基德山', by: 'Pudelek', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '60% 50%' },
    'cloudy-dusk': { place: '加拿大 · 暴风雨前的艾萨克湖', by: 'Trougnouf', lic: 'CC BY 4.0', l: '50% 50%', p: '58% 50%' },
    'rain-day':    { place: '苏格兰 · 雨中的拉斯丘陵', by: 'Michal Klajban', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '58% 50%' },
    'storm-day':   { place: '老挝 · 万荣的雨季', by: 'Basile Morin', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '60% 50%' },
    'storm-night': { place: '突尼斯 · 加利特岛的闪电', by: 'Atef Ouni', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '47% 50%' },
    'snow-dawn':   { place: '意大利 · 马尔莫拉达峰', by: 'Dmitry A. Mottl', lic: 'CC BY-SA 3.0', l: '50% 50%', p: '58% 50%' },
    'snow-day':    { place: '俄罗斯 · 冬天的塔加奈山', by: 'Евгений774', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '50% 50%' },
    'snow-dusk':   { place: '德国 · 雪中的特鲁帕赫河谷', by: 'Ermell', lic: 'CC BY-SA 4.0', l: '50% 55%', p: '38% 50%' },
    'snow-night':  { place: '瑞士 · 楚格老城的雪夜', by: 'Roy Egloff', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '28% 50%' },
    'fog-dawn':    { place: '爱沙尼亚 · 卡凯尔达亚沼泽', by: 'Abrget47j', lic: 'CC BY-SA 3.0', l: '50% 50%', p: '30% 50%' },
    'fog-day':     { place: '乌克兰 · 锡涅维尔国家公园', by: 'Rbrechko', lic: 'CC BY-SA 4.0', l: '50% 50%', p: '45% 50%' },
    'fog-dusk':    { place: '法国 · 孚日山区的云海', by: 'Thomas Bresson', lic: 'CC BY 3.0', l: '50% 50%', p: '62% 50%' },
  };
  // 每种天气 [清晨, 白天, 傍晚, 夜晚] 用哪张；没有单独照片的借同一种天气别的时段，冒号后面是盖上的那层颜色
  const WX_PICK = {
    clear: ['clear-dawn', 'clear-day', 'clear-dusk', 'clear-night'],
    partly: ['clear-dawn', 'partly-day', 'partly-dusk', 'clear-night'],
    cloudy: ['cloudy-dusk', 'cloudy-day', 'cloudy-dusk', 'cloudy-day:night'],
    rain: ['rain-day:dim', 'rain-day', 'rain-day:dim', 'rain-day:night'],
    storm: ['storm-day:dim', 'storm-day', 'storm-night', 'storm-night'],
    snow: ['snow-dawn', 'snow-day', 'snow-dusk', 'snow-night'],
    fog: ['fog-dawn', 'fog-day', 'fog-dusk', 'fog-day:night'],
  };
  const PER_IDX = { dawn: 0, day: 1, dusk: 2, night: 3 };
  function posterPick(kind, per) {
    const row = WX_PICK[kind] || WX_PICK.cloudy;
    const [name, tint] = String(row[PER_IDX[per] == null ? 1 : PER_IDX[per]]).split(':');
    return { name, tint: tint === 'night' || tint === 'dim' ? tint : '' };
  }
  // 左上角的署名：相框照片在放时让给照片自己的说明
  function paintPosterCap() {
    const cap = byId('galCap');
    if (!cap || photoShown) return;
    const m = posterMeta;
    cap.classList.toggle('gal-capwx', !!m);
    cap.innerHTML = m ? `<em>${escH(m.place)}</em><span>摄影 ${escH(m.by)} · ${escH(m.lic)}</span>` : '';
  }
  function clearPoster() {
    const box = byId('galScene');
    if (box) { box.querySelectorAll('img').forEach(im => im.removeAttribute('src')); box.innerHTML = ''; }
    wxSlot = '';
    posterMeta = null;
    paintPosterCap();
  }
  function paintPoster(kind, per, W, H) {
    const box = byId('galScene');
    const pk = posterPick(kind, per), meta = WX_PHOTO[pk.name];
    if (!meta || (wxFail[pk.name] && Date.now() - wxFail[pk.name] < 600000)) {   // 没有这张或刚打不开：画出来
      clearPoster();
      box.innerHTML = sceneSvg(kind, per, W, H);
      return;
    }
    const slot = `${pk.name}:${pk.tint}`;
    if (slot === wxSlot && box.querySelector('.gal-wp')) return;   // 同一张：转屏只靠 CSS 换取景，不用重新载
    wxSlot = slot;
    const el = document.createElement('div');
    el.className = 'gal-wp';
    const img = new Image();
    img.className = 'gal-wimg';
    img.alt = '';
    img.decoding = 'async';
    img.style.setProperty('--lp', meta.l);
    img.style.setProperty('--pp', meta.p);
    el.appendChild(img);
    if (pk.tint) { const t = document.createElement('i'); t.className = `gal-wt ${pk.tint === 'night' ? 'gal-wtn' : 'gal-wtd'}`; el.appendChild(t); }
    const show = () => {
      if (wxSlot !== slot || !el.isConnected) return;
      delete wxFail[pk.name];
      void el.offsetWidth;
      el.classList.add('on');
      posterMeta = meta;
      paintPosterCap();
      setTimeout(() => {           // 淡入完了再拿掉前面那张（只拿比它早的，后来的不动）
        if (!el.isConnected) return;
        let prev = el.previousElementSibling;
        while (prev) { const p = prev.previousElementSibling; prev.querySelectorAll('img').forEach(im => im.removeAttribute('src')); prev.remove(); prev = p; }
      }, 1600);
    };
    img.onload = () => { if (typeof img.decode === 'function') img.decode().then(show, show); else show(); };   // 先解码好再淡入，不卡那一下
    img.onerror = () => {
      if (!el.isConnected || wxSlot !== slot) { el.remove(); return; }
      wxFail[pk.name] = Date.now();
      clearPoster();
      box.innerHTML = sceneSvg(kind, per, innerWidth, innerHeight);
    };
    box.appendChild(el);
    img.src = `/wx/${pk.name}.webp?v=${WX_VER}`;
  }

  /* ---------- 天气画报 ---------- */
  function sceneKind() {
    if (sceneOverride && sceneOverride.kind) return sceneOverride.kind;
    const w = weatherNow(), code = w && w.now ? w.now.icon : null;
    let k = 'sun';
    try { if (code != null && typeof wKind === 'function') k = wKind(code); } catch (_) {}
    return { sun: 'clear', moon: 'clear', partly: 'partly', partlyN: 'partly', cloud: 'cloudy', rain: 'rain', thunder: 'storm', snow: 'snow', fog: 'fog', dust: 'fog' }[k] || 'cloudy';
  }
  function scenePeriod() {
    if (sceneOverride && sceneOverride.period) return sceneOverride.period;
    const d = new Date(), mins = d.getHours() * 60 + d.getMinutes();
    let s = null;
    try { s = typeof sunTimes === 'undefined' ? null : sunTimes; } catch (_) {}
    const rise = s ? s.rise : 6 * 60 + 40, set = s ? s.set : 17 * 60 + 20;
    if (mins < rise) return mins >= rise - 60 ? 'dawn' : 'night';
    if (mins >= set) return mins < set + 40 ? 'dusk' : 'night';
    return mins < rise + 80 ? 'dawn' : (mins > set - 80 ? 'dusk' : 'day');
  }
  function refreshScene(force) {
    if (!built || !running()) return;
    const W = Math.max(1, Math.round(innerWidth)), H = Math.max(1, Math.round(innerHeight));
    const kind = sceneKind(), per = scenePeriod();
    const key = `${kind}|${per}|${W}x${H}|${new Date().toDateString()}`;
    if (!force && key === sceneKey) {
      const failed = wxFail[posterPick(kind, per).name];
      if (!failed || Date.now() - failed < 600000) return;
    }
    sceneKey = key;
    paintPoster(kind, per, W, H);
    const fx = (WEATHER[kind] || {}).fx;
    byId('galFx').innerHTML = fx ? `<i class="${fx}" style='background-image:${fxTile(fx, per)}'></i><i class="${fx} b" style='background-image:${fxTile(fx, per, 'b')};opacity:.55'></i>` : '';
    de.dataset.galScene = `${kind}-${per}`;
  }

  /* ---------- 照片 ---------- */
  function wantPhotos() {
    if (backdrop === 'weather' || !plug('photos')) return false;
    const s = curState(), p = s && s.photos;
    return !!(p && p.enabled !== false && Number(p.count) > 0);
  }
  const intervalMs = () => Math.max(MIN_SEC, Number(pSet.interval) || 15) * 1000;
  // 一次只放一张：相框的「智能双拼」在画报里换成「自动」（裁得少就铺满，不然完整显示 + 模糊底），
  // 两张拼在一起的话，下面 / 左边那张会被大字时间挡住；「完整显示」「全屏铺满」照用户在相框里选的
  function buildSlides() {
    const fm = pSet.fit_mode === 'blur' || pSet.fit_mode === 'cover' ? pSet.fit_mode : 'auto';
    try {
      slides = typeof pfBuildSlides === 'function' ? pfBuildSlides(photos, fm, pSet.order || 'shuffle') : photos.map(p => ({ mode: fm, items: [p] }));
    } catch (_) {
      slides = photos.map(p => ({ mode: 'auto', items: [p] }));
    }
  }
  // 照片库或相框设置（双拼 / 完整显示、间隔、相册）一变就重新取一遍
  function photoSig() {
    const s = curState(), p = (s && s.photos) || {};
    return [p.rev, p.count, p.fit_mode, p.interval, p.active_album].map(v => (v == null ? '' : String(v))).join('|');
  }
  // 关闭照片、换相册或删除照片时，旧列表、图片和轮播回调都不能再把旧照片画回来。
  function pausePhotos() {
    clearTimeout(sTimer); sTimer = 0;
    if (listCtl) { loadGen++; listCtl.abort(); listCtl = null; pLoading = false; }
    if (slideCtl) { showGen++; slideCtl.abort(); slideCtl = null; showing = false; }
  }
  function resetPhotos(source) {
    pausePhotos();
    clearTimeout(pRetryT); pRetryT = 0;
    photoSource = source;
    photos = []; slides = []; pSet = {}; sIdx = 0; pFail = 0; pLoadedSig = null;
    if (photoShown) clearPhotoLayers();
  }
  function resumeBackdrop() {
    if (pLoading || showing || pRetryT || photoSource === null) return;
    const sig = photoSource;
    if (sig !== pLoadedSig) { loadPhotos(sig); return; }
    if (!slides.length || sTimer) return;
    if (!photoShown) showSlide(sIdx); else schedule();
  }
  async function loadPhotos(sig) {
    pLoading = true;
    const gen = ++loadGen;
    const ctl = listCtl = new AbortController();
    const deadline = setTimeout(() => ctl.abort(), 15000);
    let ok = false;
    try {
      const r = await fetch('/api/home/photos', { cache: 'no-store', signal: ctl.signal });
      const d = r.ok ? await r.json() : null;
      if (gen !== loadGen || !active) return;
      if (d && d.ok) {
        ok = true;
        photos = Array.isArray(d.photos) ? d.photos : [];
        pSet = d.settings && typeof d.settings === 'object' ? d.settings : {};
        pLoadedSig = sig;
        buildSlides();
        sIdx = 0;
        pFail = 0;
      }
    } catch (_) {
    } finally {
      clearTimeout(deadline);
      if (gen === loadGen) { pLoading = false; listCtl = null; }
    }
    if (gen !== loadGen || !active) return;
    if (!ok) {
      pLoadedSig = sig;                       // 先别连着重试，一分钟后再来
      clearTimeout(pRetryT);
      pRetryT = setTimeout(() => { pRetryT = 0; pLoadedSig = null; if (running()) resumeBackdrop(); }, 60000);
      return;
    }
    if (!slides.length) { clearPhotoLayers(); return; }
    if (running()) showSlide(0);
  }
  function cropFrac(iw, ih, W, H) {
    if (!iw || !ih) return 1;
    const sc = Math.max(W / iw, H / ih);
    return 1 - (W * H) / (iw * sc * ih * sc);
  }
  async function showSlide(i) {
    clearTimeout(sTimer); sTimer = 0;
    if (!slides.length || !running() || !wantPhotos() || photoSource !== photoSig()) return;
    const ctl = slideCtl = new AbortController();
    const gen = ++showGen, n = slides.length;
    showing = true;                             // 正在等图片：状态刷新别从头再来一遍
    try {
      for (let tries = 0; tries < Math.min(n, 5); tries++) {
        const idx = (((i + tries) % n) + n) % n, sl = slides[idx];
        let res = [];
        try {
          res = await Promise.all(sl.items.map(p => (typeof pfPreload === 'function' && typeof pfPhotoUrl === 'function') ? pfPreload(pfPhotoUrl(p), 18000, false, ctl.signal) : Promise.resolve({ ok: false })));
        } catch (_) { res = [{ ok: false }]; }
        if (gen !== showGen || !running() || !wantPhotos() || photoSource !== photoSig()) return;
        if (res.length && res.every(x => x && x.ok && x.img)) {
          sIdx = idx;
          pFail = 0;
          paintSlide(sl, res);
          showing = false;
          schedule();
          return;
        }
      }
      if (++pFail >= 2) clearPhotoLayers();     // 照片一直打不开（NAS 不在线），先看天气画报
      showing = false;
      sTimer = setTimeout(() => { sTimer = 0; if (running()) showSlide(sIdx + 1); }, 60000);
    } finally {
      if (gen === showGen) { showing = false; slideCtl = null; }
    }
  }
  function schedule() {
    clearTimeout(sTimer); sTimer = 0;
    if (!running() || slides.length < 2) return;
    sTimer = setTimeout(() => { sTimer = 0; if (running()) showSlide(sIdx + 1); }, intervalMs());
  }
  function clearLayer(el) {
    if (!el) return;
    try {
      el.querySelectorAll('canvas').forEach(c => { c.width = 0; c.height = 0; });
      el.querySelectorAll('img').forEach(im => im.removeAttribute('src'));
    } catch (_) {}
    el.innerHTML = '';
  }
  function clearPhotoLayers() {
    if (!built) return;
    clearTimeout(clearT); clearT = 0;
    for (const id of ['galLayer0', 'galLayer1']) { const el = byId(id); el.classList.remove('on'); clearLayer(el); }
    photoShown = false;
    de.classList.remove('gal-photo');
    paintPosterCap();                           // 换回天气照片的署名（画出来的那套没有署名，就空着）
  }
  function paintSlide(sl, res) {
    const next = byId('galLayer' + (1 - layerNo)), cur = byId('galLayer' + layerNo);
    clearTimeout(clearT);
    clearLayer(next);
    const W = innerWidth, H = innerHeight;
    const box = document.createElement('div');
    box.className = 'gal-kb';
    if (pSet.ken_burns !== false) {
      box.classList.add(kbFlip ? 'kb-out' : 'kb-in');
      box.style.animationDuration = `${Math.round(intervalMs() / 1000) + 3}s`;
      kbFlip = !kbFlip;
    }
    const x = res[0];
    let fit = sl.mode;
    if (fit !== 'cover' && fit !== 'blur') fit = cropFrac(x.w, x.h, W, H) <= COVER_CROP ? 'cover' : 'blur';
    if (fit === 'blur') {
      let c = null;
      try { c = typeof pfMakeBackdrop === 'function' ? pfMakeBackdrop(x.img, W, H) : null; } catch (_) {}
      if (c) { c.className = 'gal-blur'; box.appendChild(c); }
    }
    x.img.className = 'gal-img ' + (fit === 'blur' ? 'contain' : 'cover');
    x.img.alt = '';
    box.appendChild(x.img);
    next.appendChild(box);
    void next.offsetWidth;
    next.classList.add('on');
    cur.classList.remove('on');
    layerNo = 1 - layerNo;
    photoShown = true;
    clearT = setTimeout(() => { clearT = 0; clearLayer(cur); if (photoShown) de.classList.add('gal-photo'); }, 1700);
    paintCaption(sl);
  }
  function paintCaption(sl) {
    const cap = byId('galCap');
    if (!cap) return;
    cap.classList.remove('gal-capwx');
    if (pSet.show_caption === false || !sl || !sl.items || !sl.items.length) { cap.innerHTML = ''; return; }
    const p = sl.items[0];
    let yrs = 0, when = '';
    try {
      yrs = typeof pfMemoryYears === 'function' ? pfMemoryYears(p) : 0;
      when = typeof pfFmtTaken === 'function' ? pfFmtTaken(p.taken_at) : '';
    } catch (_) {}
    const text = String(p.caption || '').trim();
    const bits = [];
    if (yrs > 0) bits.push(`<em>那年今日 ${yrs} 年前</em>`);
    else if (when) bits.push(`<span class="d">${escH(when)}</span>`);   // 那年今日已经说了是哪天
    if (text) bits.push(`<span>${escH(text)}</span>`);                  // 太长的说明末尾出省略号
    cap.innerHTML = bits.join('');
  }

  /* ---------- 给主页用的接口 ---------- */
  window.tsGalleryOnState = onState;
  window.tsGalleryHoldsSaver = holdsSaver;
  // 预览和检查用：tsGallery.showUi(true)、tsGallery.scene('rain', 'night')（不带参数恢复跟着天气走）
  window.tsGallery = {
    showUi: on => showUi(!!on),
    scene: (kind, period) => { sceneOverride = kind || period ? { kind: kind || '', period: period || '' } : null; refreshScene(true); },
    state: () => ({ active, uiOn, night, backdrop, photos: photos.length, photoShown, scene: sceneKey, poster: wxSlot }),
  };
  new MutationObserver(() => setActive(de.dataset.homeTheme === THEME_ID)).observe(de, { attributes: true, attributeFilter: ['data-home-theme'] });
  setActive(de.dataset.homeTheme === THEME_ID);
})();
