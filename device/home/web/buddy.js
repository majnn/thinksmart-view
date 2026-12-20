/* ===== 小伙伴主题（buddy） 2026-12-17 Claude r85 =====
   主题商店里的第三套主题，只换「桌面」这一页；音乐、天气、相框、Muse、工具箱这些页面几套主题共用。
   黑底中间住着「球球」：照 ESP32 小智屏幕上那个球画成矢量（黑底、哑光白色 3D 球、两只竖着的小黑眼睛、粉腮红），
   10 组表情（平时、开心、大笑、喜欢、眨眼、惊讶、酷、生气、犯困、在想）的眼睛、腮红、爱心、Z 的位置都是从 ESP32
   那 10 组 GIF 上量的（以球的直径 D 为单位），另加大屏用的「在听」「在说」「听歌」。
   - 平时东张西望、眨眼，偶尔开心一下或眨个眼；放歌时跟着摇；夜里 0:00–6:30（和熄屏程序的「夜里」一样）和睡眠音乐
     放着时犯困，夜里整屏调暗。
   - 跟着语音：叫醒以后睁大眼睛听（跟着说话声音动）、在想时头顶转一圈光环、回答时嘴巴跟着小智声音的大小一张一合。
     回答的内容按 ESP32 那边服务器同一套关键词换表情（哈哈 → 大笑、夸奖 → 冒爱心、猜谜 → 眨眼、搞定 → 酷、
     哇塞 → 惊讶、首先 / 分析 → 在想、晚安 → 犯困），说完再留 2 秒多。闹钟响时惊讶，来新留言时也惊讶一下。
   - 戳球球：眼睛看向手指，眨眼或笑；3 秒内戳 3 下害羞冒爱心，戳到 6 下生气。点别的地方浮出经典桌面（功能完全一样），
     8 秒没碰回到球球，点空白处马上回去；小智被叫醒时也马上回到球球。
   - 左上角（竖屏在上面）一直有时间、日期和天气；右上角（竖屏在下面）是「接下来」和新留言；放歌时有歌名和暂停键。
   - 球球停在桌面上、又不是夜里时，屏保画面不盖上来（和画报一样只是「软暂停」：照常调暗、熄屏）。
   语音状态、说话音量和小智回答的文字由大屏外层 home_overlay.js 转来（{ts:'home', voice:{st|lvl|say}}），
   只有这里发了 {buddyFeed:true}（小伙伴开着、看得见）才转。
   大屏是 CPU 画、GPU 合成：会动的只有 transform / opacity，球的明暗是静态径向渐变；点开经典桌面、盖了别的页面、
   主页看不见时整个球停下。样式只用整数 px、400/700 字重、字号不小于 15px。
   用到主页里的：st、visible、post、upItems、UP_ICON、wIcon、lastWeatherBase、pluginOn、musicAct、safeCover、cover0、
   ambCover、ambMeta、openMessages、openCountdownPage、syncSaverHold。主页在 render() 最后调 tsBuddyOnState()，
   syncSaverHold() 里问 tsBuddyHoldsSaver()。 */
(() => {
  'use strict';
  const THEME_ID = 'buddy';
  const NIGHT_END = 6 * 60 + 30;          // 夜里 0:00–6:30
  const UI_MS = 8000;                     // 点开经典桌面以后多久没碰就回到球球
  const FULL_PAGES = ['cpage', 'musePage', 'photoFramePage', 'wpage', 'tpage', 'toolPage'];   // 盖满整屏的页面：球球整个藏起来
  const COVER_PAGES = FULL_PAGES.concat(['modal']);
  const ORIGINS = ['http://127.0.0.1:8090', 'http://localhost:8090'];
  const WEEK = ['星期日', '星期一', '星期二', '星期三', '星期四', '星期五', '星期六'];
  const ICON_MSG = '<path d="M4 5h16v11H10l-5 4v-4H4z"/><path d="M8 9h8M8 12.5h5"/>';
  const ICON_PAUSE = '<rect x="6" y="5" width="4" height="14" rx="1.2"/><rect x="14" y="5" width="4" height="14" rx="1.2"/>';
  const de = document.documentElement;
  const byId = id => document.getElementById(id);
  const pad2 = n => String(n).padStart(2, '0');
  const escH = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  const setTxt = (el, s) => { if (el && el.textContent !== s) el.textContent = s; };
  const has = name => { try { return typeof window[name] === 'function'; } catch (_) { return false; } };
  const px = v => Math.round(v);
  const f1 = v => (Math.round(v * 10) / 10).toString();
  const rnd = (a, b) => a + Math.random() * (b - a);

  /* ================= 球球 ================= */
  const INK = '#151517';
  // 都是「占球直径的几分之几」，坐标以球心为原点；w/h 是外框（含描边）
  const E = {
    pill: { x: 0.130, y: -0.013, w: 0.104, h: 0.188 },
    wide: { x: 0.132, y: -0.016, w: 0.114, h: 0.206 },
    big: { x: 0.134, y: -0.033, w: 0.144, h: 0.216 },
    dot: { x: 0.128, y: -0.006, w: 0.068, h: 0.068 },
    line: { x: 0.130, y: 0.002, w: 0.128, h: 0.032 },
    sq: { x: 0.132, y: -0.010, w: 0.128, h: 0.066 },
    up: { x: 0.124, y: -0.016, w: 0.175, h: 0.104, s: 0.030 },
    upL: { x: 0.124, y: -0.020, w: 0.188, h: 0.123, s: 0.032 },
    dn: { x: 0.127, y: 0.006, w: 0.169, h: 0.084, s: 0.030 },
    ch: { x: 0.142, y: -0.013, w: 0.140, h: 0.140, s: 0.032 },
    flat: { x: 0.127, y: 0.010, w: 0.104, h: 0.143 },
    flatUp: { x: 0.127, y: 0.002, w: 0.104, h: 0.143, r: -13 },
    ang: { x: 0.124, y: -0.010, w: 0.118, h: 0.157 },
  };
  const F = {
    blush: { x: 0.192, y: 0.094, w: 0.23, h: 0.15 },
    laugh: { y: 0.104, w: 0.094, h: 0.060 },
    o: { y: 0.112, w: 0.048, h: 0.060 },
    speak: { y: 0.100, w: 0.084, h: 0.070 },
    gazeX: 0.100, gazeY: 0.075,
  };
  // ball：w 白 / p 粉 / r 红；eyes：左右眼；seq：轮流换的眼神 [左, 右, 最短 ms, 最长 ms]；pose：停住（截图）时的眼神
  const MOODS = {
    neutral: { ball: 'w', eyes: ['pill', 'pill'], motion: 'calm', gaze: 'wander', blink: 1, peek: 1 },
    happy: { ball: 'w', eyes: ['up', 'up'], blush: 1, motion: 'bounce',
      seq: [['up', 'up', 2600, 4200], ['pill', 'pill', 900, 1400], ['line', 'line', 110, 150], ['pill', 'pill', 400, 700]] },
    laughing: { ball: 'w', eyes: ['upL', 'upL'], blush: 1, mouth: 'laugh', motion: 'laugh' },
    loving: { ball: 'p', eyes: ['up', 'up'], blush: 1, fx: 'hearts', motion: 'sway',
      seq: [['up', 'up', 2200, 3600], ['pill', 'pill', 1000, 1500], ['dot', 'dot', 600, 900], ['line', 'line', 110, 150]] },
    winking: { ball: 'w', eyes: ['pill', 'pill'], blush: 0.7, motion: 'calm', blink: 1, pose: ['pill', 'ch'],
      seq: [['pill', 'pill', 1400, 2400], ['pill', 'ch', 900, 1300], ['pill', 'line', 140, 200]] },
    surprised: { ball: 'w', eyes: ['big', 'big'], mouth: 'o', motion: 'jump', seq: [['big', 'big', 2200, 3200], ['sq', 'sq', 150, 210]] },
    cool: { ball: 'w', eyes: ['flat', 'flat'], motion: 'lean', gaze: 'side', blink: 1, seq: [['flat', 'flat', 2600, 4200], ['flat', 'flatUp', 900, 1300]] },
    angry: { ball: 'r', eyes: ['ang', 'ang'], motion: 'shake' },
    sleepy: { ball: 'w', eyes: ['dn', 'dn'], blush: 0.55, fx: 'zz', motion: 'breathe' },
    thinking: { ball: 'w', eyes: ['pill', 'pill'], fx: 'ring', motion: 'think', gaze: 'up', blink: 1, seq: [['pill', 'pill', 2200, 3400], ['line', 'line', 450, 750]] },
    listening: { ball: 'w', eyes: ['wide', 'wide'], fx: 'wave', motion: 'live', blink: 1, level: 'mic' },
    speaking: { ball: 'w', eyes: ['pill', 'pill'], mouth: 'speak', motion: 'live', blink: 1, level: 'tts' },
    music: { ball: 'w', eyes: ['up', 'up'], blush: 1, fx: 'notes', motion: 'bob' },
  };
  const BLINKS = ['pill', 'wide', 'big', 'flat', 'flatUp', 'ang', 'dot'];
  const HEART = 'M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z';
  const NOTE = 'M12 3v10.55c-.59-.34-1.27-.55-2-.55-2.21 0-4 1.79-4 4s1.79 4 4 4 4-1.79 4-4V7h4V3h-6z';
  const MOOD_TIMERS = ['blink', 'blinkUp', 'blink2', 'gaze', 'gazeBack', 'seq', 'peek', 'peekBack'];

  const QCSS = `
.qb { position: absolute; left: 0; top: 0; right: 0; bottom: 0; overflow: hidden; pointer-events: none; }
.qb-pos { position: absolute; }
.qb-float, .qb-live, .qb-body, .qb-face { position: absolute; left: 0; top: 0; width: 100%; height: 100%; }
.qb-float { animation: qbFloat 3.4s ease-in-out infinite alternate; will-change: transform; }
.qb-live { will-change: transform; transform-origin: 50% 85%; }
.qb-body { transform-origin: 50% 75%; will-change: transform; transition: transform .45s ease; }
.qb-ball { position: absolute; left: 0; top: 0; width: 100%; height: 100%; border-radius: 50%; opacity: 0; transition: opacity .45s ease; will-change: opacity; }
.qb-ball.on { opacity: 1; }
.qb-ball.w { background: radial-gradient(circle at 38% 32%, #f7f4ef 0%, #f4f1ec 30%, #f1eee9 40%, #ece9e4 54%, #e4e1dc 64%, #dfdcd7 70%, #d8d5d0 78%, #cdc9c3 100%); }
.qb-ball.p { background: radial-gradient(circle at 38% 32%, #f6cfd0 0%, #f4c9ca 30%, #f2c6c7 40%, #ecbebf 54%, #e4b6b8 64%, #deb0b2 70%, #d7aaac 78%, #cc9fa2 100%); }
.qb-ball.r { background: radial-gradient(circle at 38% 32%, #ec7a6e 0%, #e87264 24%, #e4604f 40%, #e0564a 54%, #d85246 64%, #d15044 72%, #c84c40 82%, #b8463b 100%); }
.qb-face { transition: transform .26s cubic-bezier(.3,.7,.3,1); will-change: transform; }
.qb-v { position: absolute; display: block; opacity: 0; transform: rotate(var(--r, 0deg)); transform-origin: 50% 50%;
  transition: opacity .13s ease, transform .16s cubic-bezier(.3,.7,.3,1); will-change: opacity, transform; }
.qb-v.on { opacity: 1; }
.qb-v svg { position: absolute; left: 0; top: 0; overflow: visible; }
.qb-ink { background: ${INK}; }
.qb-face.blink .qb-b { transform: rotate(var(--r, 0deg)) scale(1.22, .13); transition-duration: .1s, .07s; }
.qb-sp { transform-origin: 50% 15%; transition: opacity .13s ease; }
.qb-blush { position: absolute; display: block; border-radius: 50%; opacity: 0; transition: opacity .4s ease; will-change: opacity;
  background: radial-gradient(closest-side, rgba(248,173,185,.8) 0%, rgba(248,173,185,.5) 42%, rgba(248,173,185,0) 100%); }
.qb.b-p .qb-blush { background: radial-gradient(closest-side, rgba(246,153,166,.82) 0%, rgba(246,153,166,.52) 42%, rgba(246,153,166,0) 100%); }
.qb-fx { position: absolute; left: 0; top: 0; width: 100%; height: 100%; opacity: 0; transition: opacity .35s ease; will-change: opacity; }
.qb-fx.on { opacity: 1; }
.qb-fx i { position: absolute; display: block; opacity: 0; will-change: transform, opacity; }
.qb-fx.hearts.on i { animation: qbRise 2.7s ease-out infinite; }
.qb-fx.zz i { color: #8fb5ea; font-style: normal; font-weight: 700; line-height: 1; }
.qb-fx.zz.on i { animation: qbZ 3.3s ease-out infinite; }
.qb-fx.notes.on i { animation: qbNote 2.4s ease-out infinite; }
.qb-fx.on i:nth-child(2) { animation-delay: -.9s; }
.qb-fx.on i:nth-child(3) { animation-delay: -1.8s; }
.qb-wave { position: absolute; display: block; border-radius: 50%; border-style: solid; border-color: rgba(244,241,236,.42); opacity: 0; will-change: transform, opacity; }
.qb-fx.wave.on .qb-wave { animation: qbWave 2.2s ease-out infinite; }
.qb-fx.wave.on .qb-wave:nth-child(2) { animation-delay: -1.1s; }
.qb-ring { position: absolute; opacity: 0; transition: opacity .4s ease; will-change: opacity; }
.qb-ring.on { opacity: 1; }
.qb-ring-w { position: absolute; left: 0; top: 0; width: 100%; height: 100%; will-change: transform; }
.qb-ring.on .qb-ring-w { animation: qbRingTilt 4.8s ease-in-out infinite alternate; }
.qb-ring svg { position: absolute; left: 0; top: 0; opacity: 0; will-change: opacity; }
.qb-ring.on svg { animation: qbPhase 3.2s linear infinite; }
.qb-ring.on svg:nth-child(2) { animation-delay: -2.4s; }
.qb-ring.on svg:nth-child(3) { animation-delay: -1.6s; }
.qb-ring.on svg:nth-child(4) { animation-delay: -.8s; }
@keyframes qbFloat { from { transform: translateY(calc(var(--qd) * -0.012)); } to { transform: translateY(calc(var(--qd) * 0.012)); } }
@keyframes qbRise { 0% { opacity: 0; transform: translate(0, 0) scale(.5); } 16% { opacity: 1; transform: translate(0, calc(var(--qd) * -0.02)) scale(1); }
  70% { opacity: .9; } 100% { opacity: 0; transform: translate(calc(var(--qd) * 0.04), calc(var(--qd) * -0.15)) scale(.9); } }
@keyframes qbZ { 0% { opacity: 0; transform: translate(0, 0) scale(.55); } 20% { opacity: 1; } 75% { opacity: .85; }
  100% { opacity: 0; transform: translate(calc(var(--qd) * 0.07), calc(var(--qd) * -0.15)) scale(1.1); } }
@keyframes qbNote { 0% { opacity: 0; transform: translate(0, 0) rotate(-8deg) scale(.6); } 20% { opacity: 1; }
  50% { transform: translate(calc(var(--qd) * 0.025), calc(var(--qd) * -0.09)) rotate(8deg) scale(.95); } 80% { opacity: .8; }
  100% { opacity: 0; transform: translate(calc(var(--qd) * -0.01), calc(var(--qd) * -0.18)) rotate(-6deg) scale(1); } }
@keyframes qbWave { 0% { opacity: .55; transform: scale(1); } 100% { opacity: 0; transform: scale(1.32); } }
@keyframes qbPhase { 0% { opacity: 0; } 10% { opacity: 1; } 25% { opacity: 1; } 35% { opacity: 0; } 100% { opacity: 0; } }
@keyframes qbRingTilt { from { transform: rotate(-3deg) translateY(calc(var(--qd) * 0.006)); } to { transform: rotate(4deg) translateY(calc(var(--qd) * -0.008)); } }
@keyframes qbBounce { 0%, 100% { transform: translateY(0) scale(1, 1); } 28% { transform: translateY(calc(var(--qd) * -0.042)) scale(.985, 1.015); }
  56% { transform: translateY(0) scale(1.028, .972); } 74% { transform: translateY(calc(var(--qd) * -0.008)) scale(1, 1); } }
@keyframes qbLaugh { 0%, 100% { transform: translateY(0) rotate(-2deg) scale(1.02, .98); } 50% { transform: translateY(calc(var(--qd) * -0.034)) rotate(2deg) scale(.985, 1.015); } }
@keyframes qbSway { 0%, 100% { transform: rotate(-6deg) translateX(calc(var(--qd) * -0.02)); } 50% { transform: rotate(6deg) translateX(calc(var(--qd) * 0.02)); } }
@keyframes qbJump { 0%, 62%, 100% { transform: translateY(0) scale(1, 1); } 10% { transform: translateY(calc(var(--qd) * 0.01)) scale(1.04, .95); }
  28% { transform: translateY(calc(var(--qd) * -0.05)) scale(.97, 1.04); } 46% { transform: translateY(0) scale(1.025, .975); } }
@keyframes qbLean { 0%, 100% { transform: rotate(-3deg) translateX(calc(var(--qd) * -0.01)); } 50% { transform: rotate(3deg) translateX(calc(var(--qd) * 0.01)); } }
@keyframes qbShake { 0%, 44%, 100% { transform: translateX(0) rotate(0); } 6% { transform: translateX(calc(var(--qd) * -0.014)) rotate(-2deg); }
  12% { transform: translateX(calc(var(--qd) * 0.014)) rotate(2deg); } 18% { transform: translateX(calc(var(--qd) * -0.012)) rotate(-1.5deg); }
  24% { transform: translateX(calc(var(--qd) * 0.012)) rotate(1.5deg); } 30% { transform: translateX(calc(var(--qd) * -0.006)) rotate(0); } }
@keyframes qbBreathe { 0%, 100% { transform: scale(1, 1); } 50% { transform: translateY(calc(var(--qd) * 0.005)) scale(1.022, .984); } }
@keyframes qbBob { 0%, 100% { transform: translateY(0) rotate(-4deg); } 25% { transform: translateY(calc(var(--qd) * -0.022)) rotate(0); }
  50% { transform: translateY(0) rotate(4deg); } 75% { transform: translateY(calc(var(--qd) * -0.022)) rotate(0); } }
.qb.m-bounce .qb-body { animation: qbBounce 1.15s ease-in-out infinite; }
.qb.m-laugh .qb-body { animation: qbLaugh .56s ease-in-out infinite; }
.qb.m-sway .qb-body { animation: qbSway 2.6s ease-in-out infinite; }
.qb.m-jump .qb-body { animation: qbJump 2.3s ease-in-out infinite; }
.qb.m-lean .qb-body { animation: qbLean 4.2s ease-in-out infinite; }
.qb.m-shake .qb-body { animation: qbShake 1.5s linear infinite; }
.qb.m-breathe .qb-body { animation: qbBreathe 4.6s ease-in-out infinite; }
.qb.m-breathe .qb-float { animation-duration: 5.2s; }
.qb.m-think .qb-body { transform: rotate(-5deg); }
.qb.m-bob .qb-body { animation: qbBob 1.2s ease-in-out infinite; }
.qb.still *, .qb.still { animation-play-state: paused !important; }
.qb.still .qb-fx.on i:nth-child(1) { animation-delay: -.5s; }
.qb.still .qb-fx.on i:nth-child(2) { animation-delay: -1.05s; }
.qb.still .qb-fx.on i:nth-child(3) { animation-delay: -1.6s; }
.qb.still .qb-fx.wave.on .qb-wave:nth-child(1) { animation-delay: -.45s; }
.qb.still .qb-fx.wave.on .qb-wave:nth-child(2) { animation-delay: -1.2s; }
.qb.still .qb-ring.on .qb-ring-w { animation-delay: -2.4s; }
`;

  // 一个球球：host 是铺满的容器，球放在中间（竖屏偏上）。基础表情（setBase）跟着语音、音乐、夜里走；
  // 戳一下、说完以后、来新留言这些是一小会儿的反应（reactTo），完了回到基础表情。talk：嘴巴跟着小智的声音动
  function Qiu(host) {
    this.host = host;
    this.el = document.createElement('div');
    this.el.className = 'qb';
    host.appendChild(this.el);
    this.id = 'qb' + Date.now().toString(36);
    this.mood = ''; this.talk = false; this.eyes = null;
    this.base = 'neutral'; this.baseTalk = false; this.reacting = '';
    this.timers = {};
    this.level = 0; this.levelTarget = 0; this.extLevelAt = 0;
    this.gx = 0; this.gy = 0; this.pokes = []; this.raf = 0; this.paused = false;
    this.build();
    this.show('neutral', false, true);
    this.onResize = () => { clearTimeout(this.rsz); this.rsz = setTimeout(() => this.build(true), 120); };
    window.addEventListener('resize', this.onResize);
  }

  Qiu.prototype.size = function () {
    const r = this.host.getBoundingClientRect();
    const W = Math.max(1, r.width || this.host.clientWidth), H = Math.max(1, r.height || this.host.clientHeight);
    const D = px(Math.min(0.62 * Math.min(W, H), 0.42 * Math.max(W, H)));
    const cy = W >= H ? 0.5 : 0.44;
    return { W, H, D, x: px(W * 0.5 - D / 2), y: px(H * cy - D / 2) };
  };

  Qiu.prototype.build = function (keep) {
    const s = this.size(); this.D = s.D; this.box = s;
    const D = s.D, c = D / 2, id = this.id;
    const box = (cx, cy, w, h) => `left:${px(cx - w / 2)}px;top:${px(cy - h / 2)}px;width:${px(w)}px;height:${px(h)}px;`;
    const st = k => Math.max(2, k * D);
    // 外框 wm×hm 的弧（∩ / ∪），圆头
    const arc = (wm, hm, sw, up) => {
      const W = px(wm), H = px(hm), a = sw / 2, b = W - sw / 2, hp = H - sw, k = (b - a) * 0.1;
      const d = up ? `M${f1(a)} ${f1(H - a)}C${f1(a + k)} ${f1(H - a - hp / 0.75)} ${f1(b - k)} ${f1(H - a - hp / 0.75)} ${f1(b)} ${f1(H - a)}`
        : `M${f1(a)} ${f1(a)}C${f1(a + k)} ${f1(a + hp / 0.75)} ${f1(b - k)} ${f1(a + hp / 0.75)} ${f1(b)} ${f1(a)}`;
      return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}"><path d="${d}" fill="none" stroke="${INK}" stroke-width="${f1(sw)}" stroke-linecap="round"/></svg>`;
    };
    const variant = (name, sx) => {
      const g = E[name], cx = c + sx * g.x * D, cy = c + g.y * D, w = g.w * D, h = g.h * D;
      const rot = g.r ? `--r:${sx * g.r}deg;` : '';
      let inner = '', style = box(cx, cy, w, h) + rot, cls = 'qb-v qb-' + name + (BLINKS.includes(name) ? ' qb-b' : '');
      if (name === 'pill' || name === 'wide' || name === 'big' || name === 'dot' || name === 'line' || name === 'sq') {
        cls += ' qb-ink';
        style += `border-radius:${px(Math.min(w, h) / 2)}px;`;
      } else if (name === 'flat' || name === 'flatUp') {
        cls += ' qb-ink';
        const r = px(w * 0.16), R = px(w / 2);
        style += `border-radius:${r}px ${r}px ${R}px ${R}px;`;
      } else if (name === 'up' || name === 'upL' || name === 'dn') {
        inner = arc(w, h, st(g.s), name !== 'dn');
      } else if (name === 'ch') {
        const W = px(w), H = px(h), sw = st(g.s), a = sw / 2;
        const tip = sx > 0 ? a : W - a, back = sx > 0 ? W - a : a;   // 右眼「<」
        inner = `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}"><path d="M${f1(back)} ${f1(a)}L${f1(tip)} ${f1(H / 2)}L${f1(back)} ${f1(H - a)}" fill="none" stroke="${INK}" stroke-width="${f1(sw)}" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
      } else if (name === 'ang') {
        // 生气：竖眼的顶被斜着切掉，靠鼻子那边低
        const W = px(w), H = px(h), j = Math.max(1.5, D * 0.008), cut = W * 0.44, r = W / 2 - j;
        const top = sx < 0 ? `M${f1(j)} ${f1(j)}L${f1(W - j)} ${f1(cut)}` : `M${f1(j)} ${f1(cut)}L${f1(W - j)} ${f1(j)}`;
        inner = `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}"><path d="${top}L${f1(W - j)} ${f1(H - W / 2)}A${f1(r)} ${f1(r)} 0 0 1 ${f1(j)} ${f1(H - W / 2)}Z" fill="${INK}" stroke="${INK}" stroke-width="${f1(j * 2)}" stroke-linejoin="round"/></svg>`;
      }
      return `<i class="${cls}" style="${style}">${inner}</i>`;
    };
    const eye = sx => `<div class="qb-eye" data-s="${sx < 0 ? 'l' : 'r'}">${Object.keys(E).map(n => variant(n, sx)).join('')}</div>`;
    const blush = sx => `<i class="qb-blush" style="${box(c + sx * F.blush.x * D, c + F.blush.y * D, F.blush.w * D, F.blush.h * D)}"></i>`;
    // 大笑：半圆小嘴 + 小舌头
    const LW = px(F.laugh.w * D), LH = px(F.laugh.h * D), mp = `M0 0H${LW}C${LW} ${f1(LH * 1.33)} 0 ${f1(LH * 1.33)} 0 0Z`;
    const laugh = `<i class="qb-v qb-laugh" style="${box(c, c + F.laugh.y * D, LW, LH)}"><svg width="${LW}" height="${LH}" viewBox="0 0 ${LW} ${LH}"><defs><clipPath id="${id}m"><path d="${mp}"/></clipPath></defs><path d="${mp}" fill="${INK}"/><ellipse cx="${f1(LW / 2)}" cy="${f1(LH * 0.98)}" rx="${f1(LW * 0.3)}" ry="${f1(LH * 0.36)}" fill="#e9707e" clip-path="url(#${id}m)"/></svg></i>`;
    const o = `<i class="qb-v qb-o qb-ink" style="${box(c, c + F.o.y * D, F.o.w * D, F.o.h * D)}border-radius:50%;"></i>`;
    const sp = `<i class="qb-v qb-sp qb-ink" style="${box(c, c + F.speak.y * D, F.speak.w * D, F.speak.h * D)}border-radius:50%;"></i>`;
    const ring = this.ringHtml(D, c);
    const hs = [0.105, 0.078, 0.09].map(k => px(D * k)), hx = [0.27, 0.36, 0.31], hy = [-0.30, -0.27, -0.33], hc = ['#f95883', '#ff7ea3', '#f2467a'];
    const hearts = `<div class="qb-fx hearts">${hs.map((h, i) => `<i style="left:${px(c + D * hx[i])}px;top:${px(c + D * hy[i])}px;width:${h}px;height:${h}px;"><svg width="${h}" height="${h}" viewBox="0 0 24 24"><path d="${HEART}" fill="${hc[i]}"/></svg></i>`).join('')}</div>`;
    const zs = [0.118, 0.09, 0.07].map(k => Math.max(15, px(D * k)));
    const zz = `<div class="qb-fx zz">${zs.map((z, i) => `<i style="left:${px(c + D * (0.31 + i * 0.04))}px;top:${px(c - D * (0.31 + i * 0.03))}px;font-size:${z}px;">Z</i>`).join('')}</div>`;
    const ns = [0.10, 0.08, 0.09].map(k => px(D * k)), nx = [-0.47, 0.39, -0.37], ny = [-0.26, -0.33, -0.40];
    const notes = `<div class="qb-fx notes">${ns.map((n, i) => `<i style="left:${px(c + D * nx[i])}px;top:${px(c + D * ny[i])}px;width:${n}px;height:${n}px;"><svg width="${n}" height="${n}" viewBox="0 0 24 24"><path d="${NOTE}" fill="${i === 1 ? '#8fd3ff' : '#ffd98a'}"/></svg></i>`).join('')}</div>`;
    const bw = Math.max(2, px(D * 0.012));
    const wave = `<div class="qb-fx wave">${[0, 1].map(() => `<i class="qb-wave" style="left:0;top:0;width:${D - bw * 2}px;height:${D - bw * 2}px;border-width:${bw}px;"></i>`).join('')}</div>`;
    this.el.innerHTML = `<div class="qb-pos" style="left:${s.x}px;top:${s.y}px;width:${D}px;height:${D}px;--qd:${D}px;">`
      + `<div class="qb-float"><div class="qb-live"><div class="qb-body">${wave}${ring.back}<i class="qb-ball w"></i><i class="qb-ball p"></i><i class="qb-ball r"></i>`
      + `<div class="qb-face">${blush(-1)}${blush(1)}${eye(-1)}${eye(1)}${laugh}${o}${sp}</div>${ring.front}${hearts}${zz}${notes}</div></div></div></div>`;
    this.$ = sel => this.el.querySelector(sel);
    this.face = this.$('.qb-face');
    this.live = this.$('.qb-live');
    this.spEl = this.$('.qb-sp');
    if (keep && this.mood) { const e = this.eyes; this.show(this.mood, this.talk, true); if (e) this.showEyes(e); this.look(this.gx, this.gy); }
  };

  // 在想：头顶一圈斜着的光环，后半圈在球后面、前半圈在脸前面，亮的那段沿着光环走（四张渐变轮流淡入淡出）
  Qiu.prototype.ringHtml = function (D, c) {
    const rx = D * 0.56, ry = D * 0.10, tilt = -16, sw = Math.max(3, D * 0.022);
    const RW = px(rx * 2 + D * 0.2), RH = px(D * 0.62), rcx = RW / 2, rcy = RH / 2;
    const ccx = c, ccy = c - D * 0.29;                        // 光环中心：球心往上 0.29D，前半圈从眉毛上面过
    const boxs = `left:${px(ccx - RW / 2)}px;top:${px(ccy - RH / 2)}px;width:${RW}px;height:${RH}px;`;
    const hi = ['#f26ee9', '#c98cf2', '#3fd8ef', '#9eeaf6'];
    const mk = (half, k) => {
      const gid = `${this.id}r${half}${k}`;
      const p = (k + 0.5) / 4, pos = half === 'f' ? p : 1 - p;
      const stops = [[0, '#7a52c8', 0.5], [Math.max(0, pos - 0.3), '#9466dc', 0.7], [pos, hi[k], 1], [Math.min(1, pos + 0.3), '#4796de', 0.72], [1, '#3f7fcf', 0.5]]
        .map(([o, col, a]) => `<stop offset="${o.toFixed(3)}" stop-color="${col}" stop-opacity="${a}"/>`).join('');
      const d = half === 'b' ? `M${f1(rcx - rx)} ${f1(rcy)}A${f1(rx)} ${f1(ry)} 0 0 1 ${f1(rcx + rx)} ${f1(rcy)}`
        : `M${f1(rcx - rx)} ${f1(rcy)}A${f1(rx)} ${f1(ry)} 0 0 0 ${f1(rcx + rx)} ${f1(rcy)}`;
      return `<svg width="${RW}" height="${RH}" viewBox="0 0 ${RW} ${RH}"><defs><linearGradient id="${gid}" gradientUnits="userSpaceOnUse" x1="${f1(rcx - rx)}" y1="0" x2="${f1(rcx + rx)}" y2="0">${stops}</linearGradient></defs>`
        + `<g transform="rotate(${tilt} ${f1(rcx)} ${f1(rcy)})"><path d="${d}" fill="none" stroke="url(#${gid})" stroke-width="${f1(half === 'b' ? sw * 0.85 : sw)}" stroke-linecap="round"/></g></svg>`;
    };
    const wrap = half => `<div class="qb-ring" style="${boxs}"><div class="qb-ring-w">${[0, 1, 2, 3].map(k => mk(half, k)).join('')}</div></div>`;
    return { back: wrap('b'), front: wrap('f') };
  };

  Qiu.prototype.clear = function (k) { if (this.timers[k]) { clearTimeout(this.timers[k]); this.timers[k] = 0; } };
  Qiu.prototype.later = function (k, ms, fn) { this.clear(k); this.timers[k] = setTimeout(() => { this.timers[k] = 0; fn(); }, ms); };
  Qiu.prototype.mouth = function () { const m = MOODS[this.mood]; return (m && m.mouth) || (this.talk ? 'speak' : ''); };

  Qiu.prototype.showEyes = function (pair) {
    this.eyes = pair;
    ['l', 'r'].forEach((side, i) => {
      const e = this.el.querySelector(`.qb-eye[data-s="${side}"]`);
      if (e) e.querySelectorAll('.qb-v').forEach(v => v.classList.toggle('on', v.classList.contains('qb-' + pair[i])));
    });
  };

  Qiu.prototype.paint = function () {
    const m = MOODS[this.mood], mouth = this.mouth();
    this.showEyes(this.paused && m.pose ? m.pose : m.eyes);
    this.el.querySelectorAll('.qb-ball').forEach(b => b.classList.toggle('on', b.classList.contains(m.ball)));
    this.el.classList.toggle('b-p', m.ball === 'p');
    this.el.querySelectorAll('.qb-blush').forEach(b => { b.classList.toggle('on', !!m.blush); b.style.opacity = m.blush ? String(m.blush) : ''; });
    [['laugh', 'laugh'], ['o', 'o'], ['sp', 'speak']].forEach(([k, n]) => { const v = this.$('.qb-' + k); if (v) v.classList.toggle('on', mouth === n); });
    this.el.querySelectorAll('.qb-ring').forEach(r => r.classList.toggle('on', m.fx === 'ring'));
    ['hearts', 'zz', 'notes', 'wave'].forEach(k => { const f = this.$('.qb-fx.' + k); if (f) f.classList.toggle('on', m.fx === k); });
    this.el.className = this.el.className.replace(/\bm-\S+/g, '').replace(/\s+/g, ' ').trim() + ' m-' + m.motion;
  };

  // 换表情（不动 react / poke 的计时）
  Qiu.prototype.show = function (name, talk, force) {
    if (!MOODS[name]) name = 'neutral';
    talk = !!talk;
    if (name === this.mood && talk === this.talk && !force) return;
    const changed = name !== this.mood;
    this.mood = name; this.talk = talk;
    const m = MOODS[name];
    MOOD_TIMERS.forEach(k => this.clear(k));
    if (this.face) this.face.classList.remove('blink');
    this.paint();
    if (m.gaze === 'up') this.look(0.5, -0.55); else if (changed) this.look(0, 0);
    if (this.live && !(m.level || talk)) this.live.style.transform = '';
    if (this.spEl && this.mouth() !== 'speak') this.spEl.style.transform = '';
    if (this.paused) { this.stopLive(); return; }
    this.loops();
  };

  Qiu.prototype.setBase = function (name, talk) {
    this.base = MOODS[name] ? name : 'neutral';
    this.baseTalk = !!talk;
    if (this.reacting) { if (this.talk !== this.baseTalk) this.show(this.mood, this.baseTalk, true); }
    else this.show(this.base, this.baseTalk);
  };
  Qiu.prototype.reactTo = function (name, ms, gx, gy) {
    if (this.paused || !MOODS[name]) return;
    this.reacting = name;
    this.show(name, this.baseTalk, true);
    if (gx != null) this.look(gx, gy);
    this.later('react', ms, () => { this.reacting = ''; this.show(this.base, this.baseTalk, true); });
  };
  Qiu.prototype.endReact = function () {
    if (!this.reacting) return;
    this.clear('react');
    this.reacting = '';
    this.show(this.base, this.baseTalk, true);
  };

  Qiu.prototype.loops = function () {
    const m = MOODS[this.mood];
    if (m.blink) this.blinkLoop();
    if (m.gaze === 'wander' || m.gaze === 'side') this.gazeLoop();
    if (m.seq) this.seqLoop(0);
    if (m.peek) this.peekLoop();
    if (m.level || this.talk) this.startLive(); else this.stopLive();
  };

  // 看不见的时候（点开经典桌面、别的页面盖住、屏保）停下来，省电；反应停在一半的直接回到基础表情
  Qiu.prototype.pause = function (on) {
    on = !!on;
    if (on === this.paused) return;
    this.paused = on;
    this.el.classList.toggle('still', on);
    if (on) {
      Object.keys(this.timers).forEach(k => this.clear(k));
      this.stopLive();
      if (this.face) this.face.classList.remove('blink');
      if (this.reacting) { this.reacting = ''; this.show(this.base, this.baseTalk, true); }
    } else {
      this.show(this.mood, this.talk, true);
    }
  };

  Qiu.prototype.look = function (nx, ny) {
    this.gx = Math.max(-1, Math.min(1, nx)); this.gy = Math.max(-1, Math.min(1, ny));
    if (this.face) this.face.style.transform = `translate(${px(this.gx * F.gazeX * this.D)}px, ${px(this.gy * F.gazeY * this.D)}px)`;
  };

  Qiu.prototype.blink = function (twice) {
    if (!this.face || this.paused) return;
    this.face.classList.add('blink');
    this.later('blinkUp', 110, () => {
      this.face.classList.remove('blink');
      if (twice) this.later('blink2', 160, () => this.blink(false));
    });
  };
  Qiu.prototype.blinkLoop = function () {
    this.later('blink', rnd(2400, 5600), () => { this.blink(Math.random() < 0.22); this.blinkLoop(); });
  };
  // 平时：东张西望，偶尔看向左上 / 右上（和原版一样），看完回到正中
  Qiu.prototype.gazeLoop = function () {
    const side = MOODS[this.mood].gaze === 'side';
    this.later('gaze', rnd(1800, 4200), () => {
      const pts = side ? [[0, 0], [-0.9, 0.08], [0.9, 0.08]] : [[0, 0], [-0.8, -0.55], [0.8, -0.55], [-0.75, 0.12], [0.75, 0.12], [0, -0.6], [0.35, 0.5]];
      const p = pts[Math.floor(Math.random() * pts.length)];
      this.look(p[0], p[1]);
      if (p[0] || p[1]) this.later('gazeBack', rnd(800, 1700), () => this.look(0, 0));
      this.gazeLoop();
    });
  };
  // 平时偶尔把眼睛缩成两个小圆点（原版里好奇的样子）
  Qiu.prototype.peekLoop = function () {
    this.later('peek', rnd(9000, 16000), () => {
      if (this.mood !== 'neutral') return;
      this.showEyes(['dot', 'dot']);
      this.later('peekBack', rnd(700, 1100), () => { if (this.mood === 'neutral') this.showEyes(['pill', 'pill']); this.peekLoop(); });
    });
  };
  Qiu.prototype.seqLoop = function (i) {
    const seq = MOODS[this.mood].seq, step = seq[i % seq.length];
    this.showEyes([step[0], step[1]]);
    this.later('seq', rnd(step[2], step[3]), () => this.seqLoop((i + 1) % seq.length));
  };

  // 在听 / 在说：跟着音量动。外面给了真音量（setLevel）就用真的，0.8 秒没给就自己模拟说话的起伏
  Qiu.prototype.setLevel = function (v) { this.levelTarget = Math.max(0, Math.min(1, Number(v) || 0)); this.extLevelAt = Date.now(); };
  Qiu.prototype.startLive = function () {
    if (this.raf) return;
    let last = 0, synthAt = 0;
    const step = t => {
      this.raf = requestAnimationFrame(step);
      if (t - last < 33) return;                 // 30 帧就够
      last = t;
      const kind = this.talk ? 'tts' : MOODS[this.mood].level;
      if (Date.now() - this.extLevelAt > 800 && t > synthAt) {
        synthAt = t + rnd(80, 170);
        this.levelTarget = kind === 'tts' ? (Math.random() < 0.18 ? 0.05 : rnd(0.25, 1)) : rnd(0.05, 0.45);
      }
      this.level += (this.levelTarget - this.level) * (this.levelTarget > this.level ? 0.55 : 0.3);
      this.tick(kind);
    };
    this.raf = requestAnimationFrame(step);
  };
  Qiu.prototype.stopLive = function () { if (this.raf) cancelAnimationFrame(this.raf); this.raf = 0; };
  Qiu.prototype.tick = function (kind) {
    const v = this.level, D = this.D;
    if (!this.live) return;
    if (kind === 'tts') {
      this.live.style.transform = `translateY(${f1(-v * 0.012 * D)}px) scale(${(1 + v * 0.012).toFixed(3)})`;
      if (this.spEl && this.mouth() === 'speak') this.spEl.style.transform = `scaleY(${(0.16 + v * 0.84).toFixed(2)})`;
    } else if (kind === 'mic') {
      this.live.style.transform = `scale(${(1.02 + v * 0.035).toFixed(3)})`;
    }
  };

  Qiu.prototype.center = function () {
    const r = this.el.getBoundingClientRect();
    return { x: r.left + this.box.x + this.D / 2, y: r.top + this.box.y + this.D / 2 };
  };
  Qiu.prototype.hit = function (x, y) { const c = this.center(); return Math.hypot(x - c.x, y - c.y) <= this.D * 0.56; };
  // 戳一下：眼睛看向手指，眨眼或笑一下再回去；3 秒内连戳 3 下害羞冒爱心，戳到 6 下生气
  Qiu.prototype.poke = function (x, y) {
    if (this.paused) return;
    const now = Date.now(), c = this.center();
    this.pokes = this.pokes.filter(t => now - t < 3000).concat(now);
    const n = this.pokes.length, gx = (x - c.x) / (this.D * 0.9), gy = (y - c.y) / (this.D * 0.9);
    if (n >= 6) { this.pokes = []; this.reactTo('angry', 2600, gx, gy); }
    else if (n >= 3) this.reactTo('loving', 3600, gx, gy);
    else this.reactTo(Math.random() < 0.5 ? 'winking' : 'laughing', 1800, gx, gy);
  };

  Qiu.prototype.destroy = function () {
    Object.keys(this.timers).forEach(k => this.clear(k));
    clearTimeout(this.rsz);
    this.stopLive();
    window.removeEventListener('resize', this.onResize);
    this.el.remove();
  };

  /* ================= 主题这一层 ================= */
  const CSS = `
#tsBuddy { display: none; }
html.bd-on #tsBuddy { display: block; position: fixed; left: 0; top: 0; right: 0; bottom: 0; z-index: 1; overflow: hidden; background: #000000; contain: strict; transition: opacity .2s ease; will-change: opacity; }
html.bd-on .wrap { z-index: 2; opacity: 0; visibility: hidden; transition: opacity .2s ease, visibility 0s linear .2s; will-change: opacity; }
html.bd-on:not(.bd-ui) .wrap, html.bd-on:not(.bd-ui) .wrap * { pointer-events: none !important; }
html.bd-on.bd-ui .wrap { opacity: 1; visibility: visible; transition: opacity .2s ease, visibility 0s linear 0s; }
html.bd-on.bd-ui #tsBuddy { opacity: 0; pointer-events: none; }
html.bd-on:not(.bd-ui) #wIcon * { animation: none !important; will-change: auto !important; }
html.bd-cov #tsBuddy { visibility: hidden; }
.bd-stage, .bd-info { position: absolute; left: 0; top: 0; right: 0; bottom: 0; }
.bd-stage { transition: opacity .6s ease; }
.bd-info { pointer-events: none; color: #f4f1ec; transition: opacity .6s ease; }
html.bd-night .bd-stage { opacity: .42; }
html.bd-night .bd-info { opacity: .5; }
.bd-corner { position: absolute; left: 44px; top: 34px; }
.bd-time { display: block; height: 84px; font-size: 80px; line-height: 84px; font-weight: 700; letter-spacing: -2px; white-space: nowrap; }
.bd-date { margin-top: 10px; font-size: 22px; line-height: 30px; color: #aaa69f; white-space: nowrap; }
.bd-date span { margin-left: 12px; }
.bd-wx { display: flex; align-items: center; gap: 8px; margin-top: 6px; height: 40px; font-size: 22px; line-height: 30px; color: #d8d4cd; white-space: nowrap; }
.bd-wx:empty { display: none; }
.bd-wx svg { display: block; width: 38px; height: 38px; }
.bd-wx svg * { animation: none !important; }
.bd-wx b { font-weight: 700; color: #f4f1ec; }
.bd-dock { position: absolute; top: 34px; right: 34px; bottom: 34px; display: flex; flex-direction: column; align-items: flex-end; gap: 12px; pointer-events: none; }
.bd-chips { display: flex; flex-direction: column; align-items: flex-end; gap: 12px; }
.bd-chips:empty { display: none; }
.bd-chip { display: flex; align-items: center; gap: 10px; height: 52px; max-width: 380px; padding: 0 20px 0 14px; border-radius: 26px; background: #1b1d22; color: #f4f1ec; font-size: 19px; line-height: 26px; white-space: nowrap; pointer-events: auto; }
.bd-chip svg.i { width: 24px; height: 24px; }
.bd-chip b { font-weight: 700; overflow: hidden; text-overflow: ellipsis; }
.bd-chip small { flex: none; font-size: 17px; color: #aaa69f; }
.bd-chip span { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.bd-chip.msg { background: #f5c04a; color: #3b2905; }
.bd-chip.swap { animation: bdSwap .5s ease backwards; }
@keyframes bdSwap { from { opacity: 0; } to { opacity: 1; } }
.bd-music { margin-top: auto; display: flex; align-items: center; gap: 12px; height: 76px; max-width: 380px; padding: 0 10px; border-radius: 24px; background: #1b1d22; color: #f4f1ec; pointer-events: auto; }
.bd-music[hidden] { display: none; }
.bd-music img { flex: none; width: 56px; height: 56px; border-radius: 14px; object-fit: cover; }
.bd-music img[hidden] { display: none; }
.bd-music .bm-t { display: flex; flex-direction: column; min-width: 0; padding-left: 4px; }
.bd-music .bm-t b { font-size: 20px; line-height: 28px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.bd-music .bm-t small { font-size: 16px; line-height: 22px; color: #aaa69f; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.bd-music .bm-btn { flex: none; width: 56px; height: 56px; border-radius: 28px; background: #f4f1ec; color: #111214; display: flex; align-items: center; justify-content: center; }
.bd-music .bm-btn svg { width: 26px; height: 26px; fill: currentColor; stroke: none; }
@media (orientation: portrait) {
  .bd-corner { left: 0; right: 0; top: 60px; display: flex; flex-direction: column; align-items: center; }
  .bd-time { height: 108px; font-size: 104px; line-height: 108px; letter-spacing: -3px; }
  .bd-dock { left: 0; right: 0; top: auto; bottom: 44px; align-items: center; }
  .bd-chips { align-items: center; }
  .bd-chip { max-width: 680px; }
  .bd-music { order: -1; margin-top: 0; max-width: 560px; }
}
`;

  let active = false, built = false, uiOn = false, night = false, frozen = false, pinned = null;
  let q = null, hideT = 0, chipT = 0, chipIdx = 0, idleT = 0, holdSig = '', feedOn = null, uiAt = 0, msgSeen = null;
  const sig = {};
  const voice = { st: 'idle', ring: false, muse: false, silent: false };
  let emo = '';

  /* ---------- 小工具 ---------- */
  const shown = id => { const el = byId(id); return !!(el && el.classList.contains('show')); };
  const covered = () => COVER_PAGES.some(shown);
  const fullCovered = () => FULL_PAGES.some(shown);
  function pageVisible() {
    let v = true;
    try { v = typeof visible === 'undefined' ? true : !!visible; } catch (_) {}
    return v && !document.hidden;
  }
  function isNight(d) { const n = d || new Date(); return n.getHours() * 60 + n.getMinutes() < NIGHT_END; }
  function running() { return active && !uiOn && !covered() && pageVisible(); }
  function holdsSaver() { return active && !night && !covered() && pageVisible(); }
  function curState() { try { return typeof st === 'undefined' ? null : st; } catch (_) { return null; } }
  function weatherNow() { try { return typeof lastWeatherBase === 'undefined' ? null : lastWeatherBase; } catch (_) { return null; } }
  function plug(id) { try { return typeof pluginOn === 'function' ? pluginOn(id) : true; } catch (_) { return true; } }
  const ringing = () => voice.ring || document.body.classList.contains('ringing');
  const isBusy = () => ringing() || voice.st === 'listening' || voice.st === 'thinking' || voice.st === 'speaking' || (voice.st === 'connecting' && !voice.silent);
  function musicOn() {
    const s = curState(), m = s && s.music, t = m && m.track;
    return !!(plug('qqmusic') && m && m.playing && t && !t.missing && !m.ambient);
  }
  function sleeping() { const s = curState(); return !!(s && s.music && s.music.sleep_session); }

  /* ---------- 小智回答的内容 → 表情 ----------
     和 ESP32 那边服务器（_dispatch_semantic_emotion）同一套关键词、同样的先后；那边「抱歉 / 对不起」一组是难过脸，
     这里不做（「不好意思，没听清」这类话太常见，球球不用跟着难过）。小智的回答里极少有表情符号，有就先看它。 */
  const EMO_WORDS = [
    ['sleepy', ['晚安', '好梦', '早点睡', '睡觉啦', '困了', '闭上眼睛']],
    ['laughing', ['哈哈', '嘿嘿', '笑死', '笑话', '太好笑', '咯咯', '噗嗤']],
    ['loving', ['真棒', '太棒', '好棒', '夸夸', '爱你', '喜欢你', '抱抱', '摸摸', '比心', '为你骄傲', '贴心']],
    ['winking', ['猜猜', '考考你', '脑筋急转弯', '谜语', '小秘密', '悄悄告诉', '调皮', '眨眨眼']],
    ['cool', ['包在我身上', '没问题', '搞定', '交给我', '小意思', '轻松拿捏', '妥妥的']],
    ['surprised', ['哇塞', '天哪', '居然', '竟然', '不可思议', '太神奇', '破纪录', '暴涨', '暴跌', '大涨', '惊人']],
    ['thinking', ['首先', '第一，', '第二，', '分析', '逻辑', '原因', '计算', '等于', '这道题', '为什么呢', '我们来算', '估值']],
  ];
  const EMO_EMOJI = { '😂': 'laughing', '😆': 'laughing', '😍': 'loving', '😘': 'loving', '😉': 'winking', '😜': 'winking', '😎': 'cool', '😲': 'surprised', '😱': 'surprised', '🤔': 'thinking', '😴': 'sleepy', '😠': 'angry' };
  function emotionOf(text) {
    const s = String(text || '');
    for (const ch of s) if (EMO_EMOJI[ch]) return EMO_EMOJI[ch];
    for (const [e, words] of EMO_WORDS) if (words.some(w => s.includes(w))) return e;
    return '';
  }

  // 基础表情：响铃 > 在听 > 在想 > 在说（带回答的表情）> 夜里 / 睡眠音乐犯困 > 放歌 > 平时
  function baseMood() {
    if (pinned) return pinned;
    if (ringing()) return ['surprised', false];
    const s = voice.st;
    if (s === 'listening' || (s === 'connecting' && !voice.silent)) return ['listening', false];
    if (s === 'thinking') return ['thinking', false];
    if (s === 'speaking') return [emo || 'speaking', true];
    if (night || sleeping()) return ['sleepy', false];
    if (musicOn()) return ['music', false];
    return ['neutral', false];
  }
  function applyMood() {
    if (!q) return;
    const [m, talk] = baseMood();
    q.setBase(m, talk);
  }

  // home_overlay.js 转来的语音：st 状态（idle / connecting / listening / thinking / speaking，ring 响铃，muse 是缪斯在说，
  // silent 叫醒词还在核对、胶囊也不出来）、lvl 音量 0–1（在听 / 在说时最多每 66 毫秒一次）、say 小智这次回答到现在的文字
  function onVoice(v) {
    if (!active || !v || typeof v !== 'object') return;
    if (typeof v.lvl === 'number' && q) q.setLevel(v.lvl);
    if (typeof v.st === 'string') {
      const prev = voice.st, wasBusy = isBusy();
      voice.st = v.st.slice(0, 16); voice.ring = !!v.ring; voice.muse = !!v.muse; voice.silent = !!v.silent;
      if (voice.st !== prev) {
        const glow = prev === 'speaking' && voice.st === 'idle' && emo !== 'thinking' ? emo : '';   // 光环留着像还在想，不留
        if (voice.st === 'idle' || voice.st === 'listening' || voice.st === 'connecting' || (voice.st === 'thinking' && prev === 'idle')) emo = '';
        if (q && isBusy()) q.endReact();
        applyMood();
        if (q && glow && running()) q.reactTo(glow, 2400);   // 说完了，这个表情再留一会儿
      } else {
        applyMood();
      }
      if (!wasBusy && isBusy() && uiOn && !covered()) showUi(false);   // 小智被叫醒、闹钟响：回到球球
      idleSync();
    }
    if (typeof v.say === 'string' && !voice.muse && (voice.st === 'thinking' || voice.st === 'speaking')) {
      const e = emotionOf(v.say.slice(0, 400));
      if (e && e !== emo) { emo = e; applyMood(); }
    }
  }
  addEventListener('message', e => {
    if (ORIGINS.indexOf(e.origin) < 0 || e.source !== window.parent) return;
    const d = e.data;
    if (d && d.ts === 'home' && d.voice) onVoice(d.voice);
  });

  /* ---------- 搭页面 ---------- */
  function build() {
    if (built) return;
    built = true;
    const css = document.createElement('style');
    css.id = 'ts-buddy-css';
    css.textContent = QCSS + CSS;
    document.head.appendChild(css);
    const g = document.createElement('div');
    g.id = 'tsBuddy';
    g.setAttribute('aria-label', '小伙伴');
    g.innerHTML = '<div class="bd-stage" id="bdStage"></div><div class="bd-info">'
      + '<div class="bd-corner"><b class="bd-time num" id="bdTime"></b><div class="bd-date" id="bdDate"></div><div class="bd-wx" id="bdWx"></div></div>'
      + '<div class="bd-dock"><div class="bd-chips" id="bdChips"></div>'
      + `<div class="bd-music" id="bdMusic" hidden><img id="bdMuCover" alt=""><span class="bm-t"><b id="bdMuTitle"></b><small id="bdMuArtist"></small></span><button class="bm-btn" id="bdMuBtn" type="button" aria-label="暂停"><svg viewBox="0 0 24 24">${ICON_PAUSE}</svg></button></div></div></div>`;
    document.body.insertBefore(g, document.body.firstChild);

    g.addEventListener('click', e => {
      if (!active) return;
      if (e.target.closest('#bdMuBtn')) {
        e.stopPropagation();
        if (has('musicAct')) musicAct('toggle');
        return;
      }
      const chip = e.target.closest('[data-go]');
      if (chip) { e.stopPropagation(); openChip(chip.dataset.go); return; }
      if (q && !q.paused && q.hit(e.clientX, e.clientY)) { q.poke(e.clientX, e.clientY); idleKick(); return; }
      showUi(true);
    });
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
    // 刚点开经典桌面的 450 毫秒里，同一下触摸（WebKitGTK 有时补一个鼠标按下）不能顺手点中刚冒出来的按钮
    document.addEventListener('click', e => {
      if (!active || !uiOn || performance.now() - uiAt > 450) return;
      const t = e.target;
      if (t && t.closest && t.closest('.wrap')) { e.preventDefault(); e.stopPropagation(); }
    }, true);
    const mo = new MutationObserver(() => { if (active) sync(); });
    COVER_PAGES.forEach(id => { const el = byId(id); if (el) mo.observe(el, { attributes: true, attributeFilter: ['class'] }); });
    mo.observe(document.body, { attributes: true, attributeFilter: ['class'] });
    document.addEventListener('visibilitychange', () => { if (active) sync(); });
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
      de.classList.add('bd-on');
      de.classList.toggle('bd-night', night);
      if (!q) q = new Qiu(byId('bdStage'));
      applyMood();
      onState();
    } else {
      clearTimeout(hideT); hideT = 0;
      clearInterval(chipT); chipT = 0;
      clearTimeout(idleT); idleT = 0;
      uiOn = false;
      de.classList.remove('bd-on', 'bd-ui', 'bd-night', 'bd-cov');
      if (q) { q.destroy(); q = null; }
      voice.st = 'idle'; voice.ring = voice.muse = voice.silent = false;
      emo = ''; msgSeen = null; pinned = null; frozen = false;
    }
    holdSig = '';
    holdSync();
    feedSync();
  }

  function showUi(on) {
    if (!active) return;
    if (on === uiOn) { if (on) armHide(); return; }
    uiOn = on;
    if (on) uiAt = performance.now();
    de.classList.toggle('bd-ui', on);
    if (on) armHide(); else { clearTimeout(hideT); hideT = 0; }
    if (q) q.pause(frozen || !running());
    idleSync();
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

  function sync() {
    if (!active) return;
    const n = isNight();
    if (n !== night) { night = n; de.classList.toggle('bd-night', night); }
    de.classList.toggle('bd-cov', fullCovered());
    if (uiOn) { if (covered()) { clearTimeout(hideT); hideT = 0; } else if (!hideT) armHide(); }
    applyMood();
    if (q) q.pause(frozen || !running());
    idleSync();
    syncChipTimer();
    holdSync();
    feedSync();
  }
  function holdSync() {
    const s = holdsSaver() ? '1' : '0';
    if (s === holdSig) return;
    holdSig = s;
    if (has('syncSaverHold')) { try { syncSaverHold(); } catch (_) {} }
  }
  // 告诉大屏外层要不要转语音（小伙伴开着、主页看得见、没被整页盖住才转）
  function feedSync() {
    const want = active && pageVisible() && !fullCovered();
    if (want === feedOn) return;
    feedOn = want;
    if (has('post')) { try { post({ buddyFeed: want }); } catch (_) {} }
  }

  // 平时偶尔自己开心一下或眨个眼（80–160 秒一次，只在没人说话、看得见、不是夜里时）
  function idleSync() {
    const want = running() && !night && !isBusy() && !frozen && !pinned;
    if (want && !idleT) idleT = setTimeout(idleTrick, rnd(80000, 160000));
    else if (!want && idleT) { clearTimeout(idleT); idleT = 0; }
  }
  function idleTrick() {
    idleT = 0;
    if (q && running() && !night && !isBusy() && q.base === 'neutral' && !q.reacting) {
      if (Math.random() < 0.6) q.reactTo('happy', 2800); else q.reactTo('winking', 1900);
    }
    idleSync();
  }
  function idleKick() { clearTimeout(idleT); idleT = 0; idleSync(); }

  function onState() {
    if (!active) return;
    paintClock(new Date());
    paintWx();
    paintChips();
    paintMusic();
    sync();
  }

  /* ---------- 时间、天气、接下来、留言、音乐 ---------- */
  function lunarText() {
    const el = byId('lunar');
    if (!el) return '';
    const n = el.firstChild;
    return String((n && n.nodeType === 3 ? n.textContent : '') || '').trim();
  }
  function paintClock(d) {
    setTxt(byId('bdTime'), `${pad2(d.getHours())}:${pad2(d.getMinutes())}`);
    const lun = lunarText();
    const html = `${escH(`${d.getMonth() + 1}月${d.getDate()}日 ${WEEK[d.getDay()]}`)}${lun ? `<span>${escH(lun)}</span>` : ''}`;
    if (html !== sig.date) { sig.date = html; byId('bdDate').innerHTML = html; }
  }
  function paintWx() {
    const w = plug('weather') && weatherNow(), n = w && w.now;
    const key = n ? `${n.icon}|${n.temp}|${n.text}` : '';
    if (key === sig.wx) return;
    sig.wx = key;
    if (!n) { byId('bdWx').innerHTML = ''; return; }
    let icon = '';
    try { icon = typeof wIcon === 'function' ? wIcon(n.icon) : ''; } catch (_) {}
    const temp = n.temp == null || n.temp === '' ? '--' : n.temp;
    byId('bdWx').innerHTML = `${icon}<b class="num">${escH(temp)}°</b><span>${escH(n.text || '')}</span>`;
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
    const box = byId('bdChips');
    if (!box) return;
    const m = unreadMsg(), ups = upList();
    const up = ups.length ? ups[chipIdx % ups.length] : null;
    let icons = {};
    try { icons = typeof UP_ICON === 'undefined' ? {} : UP_ICON; } catch (_) {}
    const parts = [];
    if (up) parts.push(`<button class="bd-chip up${swap ? ' swap' : ''}" type="button" data-go="${escH(up.go)}"><svg class="i" viewBox="0 0 24 24">${icons[up.k] || icons.cd || ''}</svg><b>${escH(up.title)}</b><small class="num">${escH(up.sub)}</small></button>`);
    if (m) {
      const who = String(m.who || (m.source === 'screen' ? '大屏' : '手机'));
      const txt = m.kind === 'voice' ? '发来一条语音留言' : String(m.text || '').replace(/\s+/g, ' ');
      parts.push(`<button class="bd-chip msg" type="button" data-go="messages"><svg class="i" viewBox="0 0 24 24">${ICON_MSG}</svg><span>${escH(who)}：${escH(txt)}</span></button>`);
    }
    // 来了新留言：球球惊讶一下，眼睛看向留言
    const mid = m ? String(m.id || m.at || m.text || '') : '';
    if (mid && msgSeen !== null && mid !== msgSeen && q && running() && !isBusy()) q.reactTo('surprised', 2000, innerWidth >= innerHeight ? 0.8 : 0, innerWidth >= innerHeight ? -0.6 : 0.7);
    msgSeen = mid;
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
    const el = byId('bdMusic');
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
    const img = byId('bdMuCover');
    // 离线封面用主页同款占位图，避免旧图和破图图标。
    img.onerror = () => { img.onerror = null; if (active && !el.hidden) img.src = cover0(); };
    if (cover) { img.src = cover; img.hidden = false; } else { img.removeAttribute('src'); img.hidden = true; }
    setTxt(byId('bdMuTitle'), title);
    setTxt(byId('bdMuArtist'), artist);
  }

  /* ---------- 给主页用的接口 ---------- */
  window.tsBuddyOnState = onState;
  window.tsBuddyHoldsSaver = holdsSaver;
  // 预览和检查用：tsBuddy.mood('loving', false) 定住一个表情（不带参数恢复），tsBuddy.freeze(true) 停住画面，
  // tsBuddy.voice({st:'speaking'}) / ({say:'哈哈'}) 模拟语音，tsBuddy.react('angry', 2600)
  window.tsBuddy = {
    state: () => ({ active, uiOn, night, emo, voice: Object.assign({}, voice), mood: q ? q.mood : '', talk: q ? q.talk : false, base: q ? q.base : '', reacting: q ? q.reacting : '', paused: q ? q.paused : null, feed: feedOn }),
    mood: (name, talk) => { pinned = name ? [String(name), !!talk] : null; if (q) q.endReact(); applyMood(); idleSync(); },
    react: (name, ms) => { if (q) q.reactTo(String(name), Number(ms) || 2400); },
    voice: v => onVoice(v),
    showUi: on => showUi(!!on),
    freeze: on => { frozen = !!on; if (q) q.pause(frozen || !running()); idleSync(); },
    emotionOf,
  };
  new MutationObserver(() => setActive(de.dataset.homeTheme === THEME_ID)).observe(de, { attributes: true, attributeFilter: ['data-home-theme'] });
  setActive(de.dataset.homeTheme === THEME_ID);
  feedSync();
})();
