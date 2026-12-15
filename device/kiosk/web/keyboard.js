/*
 * On-screen keyboard for the ThinkSmart kiosk (the Weston kiosk has no system keyboard).
 * Letters, digits and symbols: enough for Wi-Fi passwords, URLs and English text; pinyin for Chinese.
 *
 * thinksmart-kiosk.py injects this file into every page. Whenever a text field (<input> of a
 * text-like type, <textarea>) gets focus the keyboard slides up from the bottom of the screen and
 * types into it, like a phone's: pages only use plain fields. What a page can tune on the field:
 *   enterkeyhint="go|done|next|send|search"  label of the enter key (default 完成)
 *   data-kb-enter="连接"                      or any label
 *   inputmode="none" / data-kb="off"          no keyboard for this field
 *   data-kb-lang="zh"                         start in Chinese (pinyin); other fields start in English
 * Enter on an <input> sends a real-looking keydown/keyup "Enter" (and submits its <form>), then
 * hides the keyboard unless the page keeps the focus there; in a <textarea> it types a newline.
 * While it is up, <html> has the class tskb-open and the CSS variable --tskb-height, and window
 * gets 'thinksmart-keyboard' events ({detail: {open, height}}): pages can make room. The focused
 * field is scrolled into view above it.
 *
 * Chinese (2026-12-04): fields that take any text (type text/search or none, <textarea>, no numeric
 * inputmode) get a 中/英 key; the field keeps the choice while the page lives, unless the page then changes
 * its data-kb-lang (the tutor's answer box: Chinese words, then an English spelling). In 中 the letters build
 * a pinyin string, and a strip above the keys shows it with candidates, most common first, in pages
 * (‹ ›). Tap a candidate to type it; space types the first one, enter types the letters as they are,
 * backspace takes letters off first, and shift turns into 分词 (a syllable break) while there are
 * letters. With no letters the strip offers Chinese punctuation. The keys are shorter in 中, so the
 * keyboard is as tall as in English (pages make room for that height). The dictionary (about 6800
 * characters, 12000 common words and 1100 singers, bands, songs and kids' songs) is parsed on first use.
 * Pages with keys of their own can ask ThinkSmartKeyboard.pinyin.candidates('zhoumo') → [{text, len}, …]
 * (len: letters used).
 * Music (2026-12-04): ThinkSmartKeyboard.pinyin.prefer('music') puts the singers and songs of the dictionary
 * first in this page; pinyin.addWords(['晴天', …]) adds words the page knows (its songs and singers, Chinese,
 * 2-8 characters). While letters are being spelled the focused field gets 'tskb-compose' events
 * ({detail: {text}}, '' when done); ThinkSmartKeyboard.commit() types them as their first candidates (a page's
 * own search button), ThinkSmartKeyboard.cancel() drops them.
 *
 * The keyboard by itself, for pages that draw their own fields (old welcome page):
 *   const kb = ThinkSmartKeyboard.create(parentElement, {
 *     enterLabel: '连接',
 *     onKey(ch) {},        // a character was typed
 *     onBackspace() {},
 *     onEnter() {},
 *   });
 *   kb.setEnterEnabled(false);
 *   kb.setLang(true, 'zh');  // optional: the 中/英 key, starting in 中 (onKey then also gets words)
 *
 * Shift: one tap capitalises the next letter, a second tap locks caps.
 * Only color/opacity change on press (no scale shrink or layer thrashing on WebKitGTK).
 */
(function () {
  if (window.ThinkSmartKeyboard) return;  // injected and also loaded by the page
  const LAYOUTS = {
    abc: [
      'qwertyuiop'.split(''),
      'asdfghjkl'.split(''),
      ['{shift}', ...'zxcvbnm'.split(''), '{bksp}'],
      ['{123}', '{space}', '{hide}', '{enter}'],
    ],
    num: [
      '1234567890'.split(''),
      ['-', '/', ':', ';', '(', ')', '$', '&', '@', '"'],
      ['{sym}', '.', ',', '?', '!', "'", '_', '{bksp}'],
      ['{abc}', '{space}', '{hide}', '{enter}'],
    ],
    sym: [
      ['[', ']', '{', '}', '#', '%', '^', '*', '+', '='],
      ['\\', '|', '~', '<', '>', '€', '£', '¥', '`', '·'],
      ['{123}', '.', ',', '?', '!', "'", '_', '{bksp}'],
      ['{abc}', '{space}', '{hide}', '{enter}'],
    ],
  };
  const LABEL = { '{shift}': '⇧', '{bksp}': '⌫', '{123}': '123', '{sym}': '#+=', '{abc}': 'ABC', '{space}': '空格', '{hide}': '收起' };
  // 2026-12-04 Claude：中文模式下，没在拼的时候候选条放常用中文标点
  const PUNCT = ['，', '。', '？', '！', '、', '：', '；', '“', '”', '（', '）', '《', '》', '……', '～', '——'];
  const PAGE_MAX = 16;  // candidates tried per strip page; the ones that do not fit go to the next page
  const COMP_MAX = 40;  // letters in one pinyin string

  // 2026-11-25 Claude：和主页同一套颜色，跟着深浅色走（8090 用 html.ts-light，其它页面用 html[data-theme="light"]）
  const CSS = `
  .tskb { --k-bg: #1b1538; --k-line: #3b2e6e; --k-key: #261e4b; --k-fn: #201840; --k-hit: #382c69; --k-t: #f5f2ff; --k-t2: #c5bce0;
          --k-on: #302460; --k-on-ink: #e4d4ff; --k-on-ring: #b388ff; --k-go: #a78bfa; --k-go-ink: #120d2a;
          box-sizing: border-box; display: flex; flex-direction: column; gap: 10px; padding: 14px; border-radius: 28px;
          contain: layout paint; touch-action: none; overscroll-behavior: none;
          background: var(--k-bg); box-shadow: 0 0 0 1px var(--k-line); user-select: none; -webkit-user-select: none; }
  html.ts-light .tskb, html[data-theme="light"] .tskb { --k-bg: #f7f9fd; --k-line: #cfdcef; --k-key: #e6edf7; --k-fn: #d7e2f2; --k-hit: #c7d6ec;
          --k-t: #131c33; --k-t2: #43506c; --k-on: #dce9fc; --k-on-ink: #1f48a3; --k-on-ring: #3568d4; --k-go: #1c3566; --k-go-ink: #f7f9fd; }
  .tskb-row { display: flex; flex-shrink: 0; gap: 8px; justify-content: center; touch-action: none; }
  .tskb-key { box-sizing: border-box; flex: 1 1 0; max-width: 112px; height: 62px; border: 0; border-radius: 16px; background: var(--k-key); padding: 0; margin: 0;
              color: var(--k-t); font-family: "HarmonyOS Sans SC", "Noto Sans CJK SC", sans-serif; font-size: 26px; line-height: 32px; font-weight: 400;
              box-shadow: inset 0 1px 0 rgba(255,255,255,.07);
              display: grid; place-items: center; touch-action: none; -webkit-tap-highlight-color: transparent; }
  html.ts-light .tskb-key, html[data-theme="light"] .tskb-key { box-shadow: inset 0 1px 0 rgba(255,255,255,.88), 0 1px 2px rgba(25,42,86,.08); }
  .tskb-key:active, .tskb-key.hit { background: var(--k-hit); }
  .tskb-key.fn { background: var(--k-fn); font-size: 19px; color: var(--k-t2); max-width: 132px; flex: 1.5 1 0; }
  .tskb-key.hide { max-width: 104px; flex: 1.2 1 0; font-size: 18px; }
  .tskb-key.on { background: var(--k-on); color: var(--k-on-ink); box-shadow: inset 0 0 0 2px var(--k-on-ring); }
  .tskb-key.lock { background: var(--k-go); color: var(--k-go-ink); }
  .tskb-key.space { flex: 4.5 1 0; max-width: none; font-size: 19px; color: var(--k-t2); }
  .tskb-key.enter { flex: 2 1 0; max-width: 220px; background: var(--k-go); color: var(--k-go-ink); font-size: 22px; font-weight: 700; }
  .tskb-key.enter[disabled] { opacity: .4; }
  .tskb-dock { box-sizing: border-box; position: fixed; left: 0; right: 0; bottom: 0; z-index: 2147483647; padding: 0 10px 10px;
               touch-action: none; overscroll-behavior: none; backface-visibility: hidden;
               opacity: 0; visibility: hidden; transform: translate3d(0, 105%, 0);
               transition: transform .18s ease-out, opacity .15s ease-out, visibility 0s linear .18s; pointer-events: none; }
  .tskb-dock.open { opacity: 1; visibility: visible; transform: translate3d(0, 0, 0); will-change: transform;
                    transition: transform .18s ease-out, opacity .15s ease-out, visibility 0s linear 0s; pointer-events: auto; }
  .tskb-dock.open.settled { transition: none; }
  .tskb-dock .tskb { max-width: 1180px; margin: 0 auto; box-shadow: 0 0 0 1px var(--k-line), 0 -10px 36px rgba(0, 0, 0, .32); }
  html.ts-light .tskb-dock .tskb, html[data-theme="light"] .tskb-dock .tskb { box-shadow: 0 0 0 1px var(--k-line), 0 -8px 28px rgba(28, 24, 18, .16); }
  /* 2026-12-04 Claude：拼音候选条。中文模式键高 62→48px，加上 46px 的候选条，整块键盘和英文一样高；
     页面竖版自己定的键高也压过去（选择器更具体）。按下只变背景/透明度，不做缩放防上下抖动。 */
  .tskb-cands { display: none; height: 46px; flex-shrink: 0; align-items: center; gap: 6px; contain: layout paint; touch-action: none; }
  .tskb.zh .tskb-cands { display: flex; }
  html .tskb-dock .tskb.zh .tskb-key, .tskb.zh .tskb-key { height: 48px; }
  .tskb-py { flex: 0 1 auto; max-width: 32%; min-width: 0; display: flex; justify-content: flex-end; overflow: hidden;
             padding: 0 6px; color: var(--k-t2); font-size: 18px; line-height: 24px; font-weight: 400; }
  .tskb-py span { flex: 0 0 auto; white-space: nowrap; }
  .tskb-list { position: relative; flex: 1 1 0; min-width: 0; height: 46px; display: flex; gap: 4px; overflow: hidden; touch-action: none; }
  .tskb-cand { box-sizing: border-box; flex: 0 0 auto; max-width: 100%; min-width: 52px; height: 46px; padding: 0 12px; margin: 0; border: 0; border-radius: 12px;
               background: transparent; color: var(--k-t); font-family: "Noto Sans CJK SC", sans-serif; font-size: 26px; line-height: 32px;
               font-weight: 400; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; touch-action: none;
               transition: opacity .06s; -webkit-tap-highlight-color: transparent; }
  .tskb-cand.first { background: var(--k-on); color: var(--k-on-ink); font-weight: 700; }
  .tskb-cand.punct { min-width: 56px; padding: 0 8px; }
  .tskb-pg { box-sizing: border-box; flex: 0 0 auto; width: 52px; height: 46px; padding: 0; margin: 0; border: 0; border-radius: 12px; background: var(--k-fn);
             color: var(--k-t2); font-family: "Noto Sans CJK SC", sans-serif; font-size: 26px; line-height: 32px; font-weight: 400;
             touch-action: none; transition: opacity .06s; -webkit-tap-highlight-color: transparent; }
  .tskb-pg[disabled] { opacity: .35; }
  .tskb-cand:active, .tskb-pg:active { transform: translateZ(0); opacity: .72; }
  .tskb-cand.hit, .tskb-pg.hit { opacity: .72; }
  .tskb-cands.idle .tskb-py, .tskb-cands.idle .tskb-pg { display: none; }
  .tskb-key.lang span.on { color: var(--k-t); font-weight: 700; }
  `;

  // one dictionary per frame, built the first time Chinese is typed (or soon after a 中 field opens)
  let pyEngine = null, pyWarm = false, pyPrefer = 0, pyIdleTimer = 0, pyWarmTimer = 0;
  const pyPending = [];  // words a page added before the dictionary was parsed
  const pySaved = [];    // custom words retained across 120s idle dictionary releases
  const PREFER_COST = 5;  // music names in the music page, and words pages add: ahead of all but the commonest words
  function clearPyIdleTimer() {
    if (pyIdleTimer) {
      clearTimeout(pyIdleTimer);
      pyIdleTimer = 0;
    }
    if (pyWarmTimer) {
      clearTimeout(pyWarmTimer);
      pyWarmTimer = 0;
      pyWarm = false;
    }
  }
  function schedulePyRelease() {
    clearPyIdleTimer();
    if (!pyEngine) return;
    pyIdleTimer = setTimeout(() => {
      pyIdleTimer = 0;
      if (!dock || !dock.classList.contains('open')) {
        pyEngine = null;
        pyWarm = false;
      }
    }, 120000);
  }
  function engine() {
    clearPyIdleTimer();
    if (!pyEngine) {
      pyEngine = pinyinEngine(pinyinText());
      if (pyPrefer) pyEngine.prefer(pyPrefer);
      pyPending.splice(0);
      for (const [list, cost] of pySaved) pyEngine.addWords(list, cost);
    }
    return pyEngine;
  }
  function warmEngine() {
    if (pyIdleTimer) {
      clearTimeout(pyIdleTimer);
      pyIdleTimer = 0;
    }
    if (pyEngine || pyWarm) return;
    pyWarm = true;
    pyWarmTimer = setTimeout(() => {
      pyWarmTimer = 0;
      if (dock && dock.classList.contains('open')) engine();
      else pyWarm = false;
    }, 400);
  }

  function create(parent, opts) {
    opts = opts || {};
    if (!document.getElementById('tskb-style')) {
      const style = document.createElement('style');
      style.id = 'tskb-style';
      style.textContent = CSS;
      document.head.appendChild(style);
    }
    const root = document.createElement('div');
    root.className = 'tskb';
    const blockTouch = e => {
      if (e && e.cancelable !== false && typeof e.preventDefault === 'function') e.preventDefault();
      if (e && typeof e.stopPropagation === 'function') e.stopPropagation();
    };
    root.addEventListener('touchstart', blockTouch, { passive: false });
    root.addEventListener('touchmove', blockTouch, { passive: false });
    parent.appendChild(root);

    let layout = 'abc', shift = 0;  // shift: 0 off, 1 next letter, 2 locked
    let enterEnabled = true, renderedLayout = '', keyBtns = [], enterBtn = null, hitBtn = null;
    let bkspDelay = 0, bkspTick = 0, holdInComp = false;
    // Chinese: zhOK = the field may take Chinese (the 中/英 key is there); comp = pinyin typed so far
    let zhOK = false, lang = 'en', comp = '', cands = [], pageAt = [0], strip = null;
    const zhOn = () => zhOK && lang === 'zh';
    function clearHit() {
      if (hitBtn) {
        hitBtn.classList.remove('hit');
        hitBtn = null;
      }
    }
    function setHit(b) {
      clearHit();
      hitBtn = b;
      if (b) b.classList.add('hit');
    }
    function stopBkspHold() {
      clearHit();
      if (bkspDelay) { clearTimeout(bkspDelay); bkspDelay = 0; }
      if (bkspTick) { clearInterval(bkspTick); bkspTick = 0; }
    }
    addEventListener('pointerup', stopBkspHold, true);
    addEventListener('pointercancel', stopBkspHold, true);
    addEventListener('blur', stopBkspHold);
    const onWinResize = () => {
      if (!root.isConnected) return;
      if (zhOn()) drawStrip();
      if (opts.onResize) opts.onResize();
    };
    addEventListener('resize', onWinResize);

    function rows() {
      const r = LAYOUTS[layout];
      return zhOK && layout === 'abc' ? [r[0], r[1], r[2], ['{123}', '{lang}', '{space}', '{hide}', '{enter}']] : r;
    }
    function label(k) {
      if (k === '{enter}') return comp ? '确认' : (opts.enterLabel || '完成');
      if (k === '{space}') return comp ? '选定' : LABEL[k];
      if (k === '{shift}') return comp ? '分词' : LABEL[k];
      if (k === '{abc}') return zhOn() ? '拼音' : LABEL[k];
      return LABEL[k] || (shift && k.length === 1 ? k.toUpperCase() : k);
    }
    function setText(el, text) { if (el.textContent !== text) el.textContent = text; }
    function drawLang(b) {
      if (b.dataset.lang === lang) return;
      b.dataset.lang = lang;
      // one wrapper span: the key is a grid, so bare text + span would stack as two rows
      b.innerHTML = lang === 'zh' ? '<span><span class="on">中</span>/英</span>' : '<span>中/<span class="on">英</span></span>';
    }

    function render() {
      const key = layout + (zhOK ? '+zh' : '');
      if (renderedLayout !== key) {
        renderedLayout = key;
        root.textContent = '';
        keyBtns = [];
        enterBtn = null;
        strip = zhOK ? makeStrip() : null;
        if (strip) root.appendChild(strip.el);
        for (const keys of rows()) {
          const row = document.createElement('div');
          row.className = 'tskb-row';
          for (const k of keys) {
            if (k === '{hide}' && !opts.onHide) continue;
            const b = document.createElement('button');
            b.type = 'button';
            b.dataset.key = k;
            b.className = 'tskb-key';
            if (k === '{space}') b.classList.add('space');
            else if (k === '{enter}') { b.classList.add('enter'); b.disabled = !enterEnabled; enterBtn = b; }
            else if (k === '{hide}') b.classList.add('fn', 'hide');
            else if (k === '{lang}') b.classList.add('fn', 'lang');
            else if (k.startsWith('{')) b.classList.add('fn');
            if (k === '{shift}' && shift) b.classList.add(shift === 2 ? 'lock' : 'on');
            if (k === '{lang}') drawLang(b); else b.textContent = label(k);
            // pointerdown, not click: no 300 ms delay and the field keeps its look
            b.addEventListener('pointerdown', e => {
              if (e && typeof e.preventDefault === 'function') e.preventDefault();
              stopBkspHold();
              setHit(b);
              const inComp = !!comp;
              press(k);
              if (k === '{bksp}') {
                holdInComp = inComp;
                bkspDelay = setTimeout(() => {
                  bkspDelay = 0;
                  bkspTick = setInterval(() => {
                    // holding backspace clears the pinyin, then stops: it does not run on into the text
                    if (!root.isConnected || (holdInComp && !comp)) { stopBkspHold(); return; }
                    bksp();
                  }, 65);
                }, 400);
              }
            });
            b.addEventListener('pointerleave', () => {
              if (k === '{bksp}') stopBkspHold();
              else if (hitBtn === b) clearHit();
            });
            keyBtns.push(b);
            row.appendChild(b);
          }
          root.appendChild(row);
        }
      } else {
        for (const b of keyBtns) {
          const k = b.dataset.key;
          if (k === '{shift}') {
            b.classList.toggle('on', shift === 1);
            b.classList.toggle('lock', shift === 2);
            setText(b, label(k));
          } else if (k === '{lang}') drawLang(b);
          else if (k && k.length === 1) setText(b, shift ? k.toUpperCase() : k);
          else if (k === '{space}' || k === '{enter}' || k === '{abc}') setText(b, label(k));
        }
      }
      root.classList.toggle('zh', zhOn());
      drawStrip();
    }

    /* ---- candidate strip (中 only) ---- */
    function makeStrip() {
      const el = document.createElement('div');
      el.className = 'tskb-cands idle';
      const py = document.createElement('div');
      py.className = 'tskb-py';
      const pyText = document.createElement('span');
      py.appendChild(pyText);
      const list = document.createElement('div');
      list.className = 'tskb-list';
      el.appendChild(py);
      el.appendChild(list);
      const s = { el, pyText, list, prev: null, next: null, nextAt: 0, idle: '' };
      s.prev = pager(el, '‹', -1, s);
      s.next = pager(el, '›', 1, s);
      return s;
    }
    function pager(el, text, dir, s) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'tskb-pg';
      b.textContent = text;
      b.addEventListener('pointerdown', e => {
        if (e && typeof e.preventDefault === 'function') e.preventDefault();
        stopBkspHold();
        if (b.disabled || s !== strip) return;
        setHit(b);
        if (dir > 0 && s.nextAt < cands.length) pageAt.push(s.nextAt);
        else if (dir < 0 && pageAt.length > 1) pageAt.pop();
        else return;
        drawCands();
      });
      b.addEventListener('pointerleave', () => { if (hitBtn === b) clearHit(); });
      el.appendChild(b);
      return b;
    }
    const btnPool = [];
    function clearStripList() {
      const list = strip.list;
      while (list.lastChild) {
        const x = list.removeChild(list.lastChild);
        if (hitBtn === x) clearHit();
        x._tap = null;
        btnPool.push(x);
      }
    }
    function stripBtn(text, cls, onTap) {
      let b = btnPool.pop();
      if (!b) {
        b = document.createElement('button');
        b.type = 'button';
        b.addEventListener('pointerdown', e => {
          if (e && typeof e.preventDefault === 'function') e.preventDefault();
          stopBkspHold();
          setHit(b);
          if (b._tap) b._tap();
        });
        b.addEventListener('pointerleave', () => { if (hitBtn === b) clearHit(); });
      }
      b.className = cls;
      setText(b, text);
      b._tap = onTap;
      return b;
    }
    // keep the buttons that fit in the strip (at least `min`); how many stayed
    function fitStrip(min) {
      const list = strip.list, w = list.clientWidth;
      let n = list.children.length;
      if (w > 0) {
        n = 0;
        while (n < list.children.length) {
          const b = list.children[n];
          if (b.offsetLeft + b.offsetWidth > w) break;
          n++;
        }
        n = Math.max(n, Math.min(min, list.children.length));
        while (list.children.length > n) {
          const x = list.removeChild(list.lastChild);
          x._tap = null;
          btnPool.push(x);
        }
      }
      return n;
    }
    function drawStrip() {
      if (!strip || !zhOn()) return;
      strip.el.classList.toggle('idle', !comp);
      if (comp) { drawCands(); return; }
      const idleKey = layout + ':' + strip.list.clientWidth;
      if (strip.idle === idleKey) return;  // punctuation already there
      strip.idle = idleKey;
      strip.pyText.textContent = '';
      clearStripList();
      for (const p of PUNCT) strip.list.appendChild(stripBtn(p, 'tskb-cand punct', () => typeText(p)));
      fitStrip(0);
    }
    function drawCands() {
      strip.idle = '';
      const at = pageAt[pageAt.length - 1];
      setText(strip.pyText, cands.spell || comp);
      clearStripList();
      for (let i = at; i < Math.min(cands.length, at + PAGE_MAX); i++) {
        const c = cands[i];
        strip.list.appendChild(stripBtn(c.text, i === 0 ? 'tskb-cand first' : 'tskb-cand', () => pick(c)));
      }
      strip.nextAt = at + fitStrip(1);
      strip.prev.disabled = pageAt.length <= 1;
      strip.next.disabled = strip.nextAt >= cands.length;
    }

    /* ---- composing ---- */
    function typeText(t) { if (t && opts.onKey) opts.onKey(t); }
    function setComp(s) {
      const had = !!comp;
      comp = s;
      cands = comp ? engine().candidates(comp) : [];
      pageAt = [0];
      if (had !== !!comp) render(); else drawStrip();
      if (opts.onComp) opts.onComp(comp);
    }
    function pick(c) {
      typeText(c.text);
      setComp(comp.slice(c.len).replace(/^'+/, ''));
    }
    function commitAll() {  // before leaving the letters: every remaining part as its first candidate
      for (let guard = 0; comp && cands.length && guard < COMP_MAX; guard++) pick(cands[0]);
      if (comp) { const raw = comp.replace(/'/g, ''); setComp(''); typeText(raw); }
    }
    function dropComp() {
      if (!comp) return;
      comp = '';
      cands = [];
      pageAt = [0];
      render();
      if (opts.onComp) opts.onComp('');
    }
    function bksp() {
      if (comp) setComp(comp.slice(0, -1));
      else if (opts.onBackspace) opts.onBackspace();
    }

    let lastShift = 0;
    function press(k) {
      const prevLayout = layout, prevShift = shift;
      if (k === '{lang}') {
        if (comp) { const raw = comp.replace(/'/g, ''); setComp(''); typeText(raw); }
        lang = lang === 'zh' ? 'en' : 'zh';
        if (opts.onLang) opts.onLang(lang);
        if (lang === 'zh') warmEngine();
        render();
        if (opts.onResize) opts.onResize();
        return;
      }
      if (k === '{shift}' && comp) {  // 分词: a syllable break ("xi'an")
        if (!comp.endsWith("'")) setComp(comp + "'");
        return;
      }
      if (k === '{shift}') {
        const now = Date.now();
        shift = shift === 0 ? 1 : (shift === 1 && now - lastShift < 400 ? 2 : 0);
        lastShift = now;
      } else if (k === '{123}') { commitAll(); layout = 'num'; }
      else if (k === '{sym}') layout = 'sym';
      else if (k === '{abc}') layout = 'abc';
      else if (k === '{bksp}') bksp();
      else if (k === '{hide}') { dropComp(); if (opts.onHide) opts.onHide(); }
      else if (k === '{enter}') {
        if (comp) { const raw = comp.replace(/'/g, ''); setComp(''); typeText(raw); }
        else if (enterEnabled && opts.onEnter) opts.onEnter();
      }
      else if (k === '{space}' && comp) { if (cands.length) pick(cands[0]); }
      else if (zhOn() && !shift && k.length === 1 && k >= 'a' && k <= 'z') {
        if (comp.length < COMP_MAX) setComp(comp + k);
      }
      else {
        // English, digits and symbols; in 中 a capital (shift) is typed as it is
        const ch = k === '{space}' ? ' ' : (shift ? k.toUpperCase() : k);
        opts.onKey && opts.onKey(ch);
        if (shift === 1) shift = 0;
      }
      if (layout !== prevLayout || shift !== prevShift) render();
    }

    render();
    return {
      el: root,
      setEnterEnabled(on) {
        const next = !!on;
        if (enterEnabled === next) return;
        enterEnabled = next;
        if (enterBtn) enterBtn.disabled = !enterEnabled;
      },
      setEnterLabel(text) {
        opts.enterLabel = text;
        this.label = text;
        if (enterBtn) enterBtn.textContent = label('{enter}');
      },
      stopHold: stopBkspHold,
      reset() { stopBkspHold(); lastShift = 0; dropComp(); if (layout !== 'abc' || shift !== 0) { layout = 'abc'; shift = 0; render(); } },
      setLayout(next) { stopBkspHold(); dropComp(); if (LAYOUTS[next] && (layout !== next || shift !== 0)) { lastShift = 0; layout = next; shift = 0; render(); } },
      // Chinese allowed on this field (the 中/英 key) and the language to start in
      setLang(ok, want) {
        ok = !!ok;
        const next = ok && want === 'zh' ? 'zh' : 'en';
        dropComp();
        if (ok !== zhOK || next !== lang) { zhOK = ok; lang = next; render(); }
        if (zhOn()) warmEngine();
      },
      cancel() { stopBkspHold(); dropComp(); },  // the pinyin typed so far is dropped
      commit() { stopBkspHold(); commitAll(); },  // ... or typed as its first candidates (a page's search button)
      destroy() {
        stopBkspHold();
        if (typeof removeEventListener === 'function') {
          removeEventListener('pointerup', stopBkspHold, true);
          removeEventListener('pointercancel', stopBkspHold, true);
          removeEventListener('blur', stopBkspHold);
          removeEventListener('resize', onWinResize);
        }
        root.remove();
      },
    };
  }

  /* ---- system keyboard: follows the focused text field ---- */
  const TEXT_TYPES = ['text', 'password', 'search', 'url', 'email', 'tel', 'number', ''];
  const ENTER_LABELS = { go: '前往', done: '完成', next: '下一项', send: '发送', search: '搜索', enter: '换行' };
  let dock = null, kb = null, field = null, hideTimer = 0, watchTimer = 0, scrollTimer = 0, settleTimer = 0, shownHeight = 0;
  // field (id, name or class) -> [the user's last 中/英 there, the page's data-kb-lang then], while the page lives
  const langMemo = new Map();

  function editable(el) {
    if (!el || el.disabled || el.readOnly) return false;
    if (el.getAttribute('inputmode') === 'none' || (el.dataset && el.dataset.kb === 'off')) return false;
    if (el.tagName === 'TEXTAREA') return true;
    return el.tagName === 'INPUT' && TEXT_TYPES.includes((el.getAttribute('type') || '').toLowerCase());
  }

  // Chinese only where any text goes: not passwords, numbers, phone numbers, e-mail or web addresses
  function zhAllowed(el) {
    if (el.dataset && el.dataset.tsNum === '1') return false;
    const t = (el.getAttribute('type') || '').toLowerCase();
    if (el.tagName !== 'TEXTAREA' && t && t !== 'text' && t !== 'search') return false;
    const im = (el.getAttribute('inputmode') || '').toLowerCase();
    return !im || im === 'text' || im === 'search';
  }
  function fieldKey(el) {
    return el.id ? '#' + el.id : el.name ? 'name:' + el.name : 'class:' + (el.className || el.tagName);
  }
  function pageLang(el) {
    return el.dataset && el.dataset.kbLang === 'zh' ? 'zh' : 'en';
  }
  // 2026-12-04: the user's 中/英 holds until the page asks for another language on that field (the tutor's
  // answer box gets data-kb-lang from each answer); then the page's choice wins and the old one is forgotten
  function fieldLang(el) {
    const key = fieldKey(el), want = pageLang(el), m = langMemo.get(key);
    if (m && m[1] === want) return m[0];
    if (m) langMemo.delete(key);
    return want;
  }

  function changed(el) {
    el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText' }));
  }

  function restoreNumType(el) {
    if (el && el.dataset && el.dataset.tsNum === '1') {
      const before = el.value;
      let v = (before || '').trim()
        .replace(/^\+(?=\d|\.)/, '')
        .replace(/^(-?)\.(\d)/, '$10.$2')
        .replace(/^(-?\d+)\.$/, '$1');
      if (/^[+-]?\.?$/.test(v)) v = '';
      if (v !== before) el.value = v;
      delete el.dataset.tsNum;
      try { el.setAttribute('type', 'number'); } catch (e) {}
      if (el.value !== before) changed(el);
    }
  }

  // what of `text` fits in `room` UTF-16 units (maxlength counts those), whole characters only
  function clip(text, room) {
    if (text.length <= room) return text;
    let out = '';
    for (const ch of text) {
      if (out.length + ch.length > room) break;
      out += ch;
    }
    return out;
  }

  function insert(text) {
    const el = field;
    if (!el) return;
    const max = el.maxLength >= 0 ? el.maxLength : Infinity;
    const isNum = (el.dataset && el.dataset.tsNum === '1') || (el.getAttribute('type') || '').toLowerCase() === 'number';
    if (isNum && !/^[0-9.+-]$/.test(text)) return;
    if (isNum && (el.getAttribute('type') || '').toLowerCase() === 'number' && /^[.+-]$/.test(text)) {
      const curVal = el.value;
      el.dataset.tsNum = '1';
      try { el.setAttribute('type', 'text'); el.value = curVal; } catch (e) {}
    }
    // number/email inputs have no selection API: append at the end
    let start, end;
    try { start = el.selectionStart; end = el.selectionEnd; } catch (e) { start = null; }
    if (start == null) {
      text = clip(text, max - el.value.length);
      if (!text) return;
      try {
        if (document.activeElement === el && typeof document.execCommand === 'function' && document.execCommand('insertText', false, text)) return;
      } catch (e) {}
      el.value += text;
    } else {
      text = clip(text, max - (el.value.length - (end - start)));
      if (!text) return;
      el.setRangeText(text, start, end, 'end');
    }
    changed(el);
  }

  function backspace() {
    const el = field;
    if (!el) return;
    let start, end;
    try { start = el.selectionStart; end = el.selectionEnd; } catch (e) { start = null; }
    if (start == null) {
      if (!el.value.length && !(el.validity && el.validity.badInput)) return;
      try {
        if (document.activeElement === el && typeof document.execCommand === 'function' && document.execCommand('delete', false)) return;
      } catch (e) {}
      const cps = Array.from(el.value);
      if (!cps.length) return;
      cps.pop();
      el.value = cps.join('');
    } else if (start !== end) {
      el.setRangeText('', start, end, 'end');
    } else if (start > 0) {
      const v = el.value;
      const hi = start >= 2 ? v.charCodeAt(start - 2) : 0;
      const lo = v.charCodeAt(start - 1);
      const step = (hi >= 0xD800 && hi <= 0xDBFF && lo >= 0xDC00 && lo <= 0xDFFF) ? 2 : 1;
      el.setRangeText('', start - step, start, 'end');
    } else return;
    changed(el);
  }

  function enter() {
    const el = field;
    if (!el) return;
    if (el.tagName === 'TEXTAREA') return insert('\n');
    restoreNumType(el);
    const opts = { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true };
    const go = el.dispatchEvent(new KeyboardEvent('keydown', opts));
    el.dispatchEvent(new KeyboardEvent('keyup', opts));
    if (go && el.form) {
      if (el.form.requestSubmit) el.form.requestSubmit(); else el.form.submit();
    }
    // the page may have moved the focus on (next field) or kept it; otherwise we are done
    setTimeout(() => { if (document.activeElement === el && go) el.blur(); }, 0);
  }

  function enterLabel(el) {
    return (el.dataset && el.dataset.kbEnter) || ENTER_LABELS[el.getAttribute('enterkeyhint')] ||
      (el.tagName === 'TEXTAREA' ? '换行' : '完成');
  }

  function announce(open) {
    const h = open && dock ? dock.offsetHeight : 0;
    shownHeight = h;
    document.documentElement.classList.toggle('tskb-open', open);
    document.documentElement.style.setProperty('--tskb-height', h + 'px');
    window.dispatchEvent(new CustomEvent('thinksmart-keyboard', { detail: { open, height: h } }));
  }

  function show(el) {
    clearTimeout(hideTimer);
    clearPyIdleTimer();
    if (!dock) {
      dock = document.createElement('div');
      dock.className = 'tskb-dock';
      // taps on the keyboard never take the focus away from the field or trigger native WebKitGTK touch scroll
      const blockDockTouch = e => {
        if (e && e.cancelable !== false && typeof e.preventDefault === 'function') e.preventDefault();
        if (e && typeof e.stopPropagation === 'function') e.stopPropagation();
      };
      const stopDockProp = e => { if (e && typeof e.stopPropagation === 'function') e.stopPropagation(); };
      dock.addEventListener('touchstart', blockDockTouch, { passive: false });
      dock.addEventListener('touchmove', blockDockTouch, { passive: false });
      dock.addEventListener('touchend', stopDockProp, { passive: true });
      dock.addEventListener('touchcancel', stopDockProp, { passive: true });
      dock.addEventListener('pointerdown', e => {
        if (e && typeof e.preventDefault === 'function') e.preventDefault();
        if (e && typeof e.stopPropagation === 'function') e.stopPropagation();
      });
      dock.addEventListener('pointermove', stopDockProp);
      dock.addEventListener('mousedown', e => {
        if (e && typeof e.preventDefault === 'function') e.preventDefault();
        if (e && typeof e.stopPropagation === 'function') e.stopPropagation();
      });
      document.body.appendChild(dock);
      kb = create(dock, {
        onKey: insert,
        onBackspace: backspace,
        onEnter: enter,
        onHide() {
          const f = field;
          hide();
          if (f && typeof f.blur === 'function') f.blur();
        },
        onLang(lang) { if (field) langMemo.set(fieldKey(field), [lang, pageLang(field)]); },
        // the letters being spelled, for pages that search as you type (the music page)
        onComp(text) { if (field) field.dispatchEvent(new CustomEvent('tskb-compose', { bubbles: true, detail: { text } })); },
        // 中/英 can change the height a little where a page sets its own key height (portrait)
        onResize() { if (dock.classList.contains('open') && dock.offsetHeight !== shownHeight) announce(true); },
      });
    }
    const label = enterLabel(el);
    const fType = (el.getAttribute('type') || '').toLowerCase();
    const iMode = (el.getAttribute('inputmode') || '').toLowerCase();
    const wantNum = fType === 'number' || fType === 'tel' || iMode === 'numeric' || iMode === 'decimal' || iMode === 'tel' || (el.dataset && el.dataset.tsNum === '1');
    const prevField = field;
    if (field && field !== el) restoreNumType(field);
    if (field !== el || kb.label !== label) {
      kb.setLang(zhAllowed(el), fieldLang(el));
      if (wantNum) kb.setLayout('num'); else kb.reset();
      kb.setEnterLabel(label);
    }
    field = el;
    if (!watchTimer) {
      watchTimer = setInterval(() => {
        if (document.hidden) return;
        if (field && (!field.isConnected || field.disabled || field.readOnly ||
                      (typeof field.checkVisibility === 'function'
                        ? !field.checkVisibility({ checkVisibilityCSS: true })
                        : (!field.getClientRects().length || getComputedStyle(field).visibility === 'hidden')))) {
          const f = field;
          hide();
          f.blur();
        }
      }, 500);
    }
    const wasOpen = dock.classList.contains('open');
    if (!wasOpen) {
      if (settleTimer) { clearTimeout(settleTimer); settleTimer = 0; }
      dock.classList.remove('settled');
      dock.classList.add('open');
      settleTimer = setTimeout(() => {
        settleTimer = 0;
        if (dock && dock.classList.contains('open')) dock.classList.add('settled');
      }, 220);
    }
    if (!wasOpen || dock.offsetHeight !== shownHeight) announce(true);
    // keep the field visible above the keyboard (only when newly opening or changing fields)
    if (!wasOpen || prevField !== el) {
      if (scrollTimer) { clearTimeout(scrollTimer); scrollTimer = 0; }
      scrollTimer = setTimeout(() => {
        scrollTimer = 0;
        if (field !== el) return;
        if (document.documentElement.classList.contains('ts-portrait') ||
            document.documentElement.classList.contains('ts-rot') ||
            document.documentElement.classList.contains('portrait-ui')) {
          el.scrollIntoView({ block: 'center', behavior: 'auto' });
          return;
        }
        const r = el.getBoundingClientRect(), top = window.innerHeight - dock.offsetHeight - 16;
        if (r.bottom > top) el.scrollIntoView({ block: 'center', behavior: 'auto' });
      }, 200);
    }
  }

  function hide() {
    if (scrollTimer) { clearTimeout(scrollTimer); scrollTimer = 0; }
    if (settleTimer) { clearTimeout(settleTimer); settleTimer = 0; }
    if (kb && kb.cancel) kb.cancel();
    if (field) restoreNumType(field);
    field = null;
    if (watchTimer) {
      clearInterval(watchTimer);
      watchTimer = 0;
    }
    if (dock && dock.classList.contains('open')) {
      dock.classList.remove('settled');
      dock.classList.remove('open');
      announce(false);
    }
    schedulePyRelease();
  }

  document.addEventListener('focusin', e => {
    if (editable(e.target)) show(e.target);
  }, true);
  document.addEventListener('focusout', e => {
    if (e.target !== field) return;
    // focus moving straight to another field: don't flicker
    hideTimer = setTimeout(() => { if (!editable(document.activeElement) || !document.activeElement.isConnected) hide(); }, 60);
  }, true);
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && dock && dock.classList.contains('open')) {
      e.preventDefault();
      e.stopImmediatePropagation();
      const f = field;
      hide();
      if (f && typeof f.blur === 'function') f.blur();
    }
  }, true);
  // watchTimer in show()/hide() closes the keyboard if its focused field disappears

  /* ---- pinyin engine: pure functions over the dictionary text, no DOM (tested with jsc) ----
   * Data: one line per syllable "syl CHARS GROUP GROUP ...". CHARS = char+cost pairs; each GROUP =
   * the remaining syllables of words starting with syl ("mo", "jia'ri"), then word+cost pairs.
   * A cost is one of 0-9A-Z: 3 + 0.5 * index ≈ -ln(frequency), so costs of chars and words add up.
   */
  function pinyinEngine(text) {
    const LV = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ';
    const COST = new Float64Array(128).fill(-1);
    for (let i = 0; i < LV.length; i++) COST[LV.charCodeAt(i)] = 3 + 0.5 * i;
    const CH = new Map(), W = new Map(), SYL = new Set(), PRE = new Set();
    const MUS = [];  // [key, word] of the singers and songs parsed so far (marked * in the text)
    let musicCost = 0;  // set by prefer(): music words parsed later get this cost too
    const rawLines = new Map(), sylWordKeys = new Map(), EMPTY = [];
    for (let p = 0, len = text.length; p < len; ) {
      let nl = text.indexOf('\n', p);
      if (nl < 0) nl = len;
      const sp = text.indexOf(' ', p);
      if (sp > p && sp < nl) {
        const syl = text.slice(p, sp);
        SYL.add(syl);
        for (let i = 1; i < syl.length; i++) PRE.add(syl.slice(0, i));
        rawLines.set(syl, text.slice(sp + 1, nl));
      } else if (nl > p) {
        const syl = text.slice(p, nl);
        SYL.add(syl);
        for (let i = 1; i < syl.length; i++) PRE.add(syl.slice(0, i));
        rawLines.set(syl, '');
      }
      p = nl + 1;
    }
    function ensureSyl(syl) {
      let keys = sylWordKeys.get(syl);
      if (keys !== undefined) return keys;
      const raw = rawLines.get(syl);
      if (raw === undefined) { sylWordKeys.set(syl, EMPTY); return EMPTY; }
      rawLines.delete(syl);
      const parts = raw ? raw.split(' ') : EMPTY;
      const cs = parts[0] || '', chars = [];
      for (let i = 0; i + 1 < cs.length; i += 2) {
        const code = cs.charCodeAt(i + 1);
        chars.push([cs[i], code < 128 ? COST[code] : 3]);
      }
      CH.set(syl, chars);
      keys = [];
      for (let k = 1; k < parts.length; k++) {
        const g = parts[k];
        if (!g) continue;
        let j = 0;
        while (j < g.length && (g[j] === "'" || (g[j] >= 'a' && g[j] <= 'z'))) j++;
        const key = syl + "'" + g.slice(0, j), list = [];
        let w = '', resort = false;
        for (; j < g.length; j++) {
          const code = g.charCodeAt(j);
          let v = code < 128 ? COST[code] : -1;
          if (v >= 0) {
            if (w.charCodeAt(0) === 42) {  // '*': a singer, band or song
              w = w.slice(1);
              MUS.push([key, w]);
              if (musicCost && musicCost < v) { v = musicCost; resort = true; }
            }
            list.push([w, v]);
            w = '';
          } else w += g[j];
        }
        if (resort) list.sort((a, b) => a[1] - b[1]);
        W.set(key, list);
        keys.push(key);
      }
      sylWordKeys.set(syl, keys);
      return keys;
    }
    const INITIALS = new Set(['b', 'p', 'm', 'f', 'd', 't', 'n', 'l', 'g', 'k', 'h', 'j', 'q', 'x', 'r', 'z', 'c', 's', 'y', 'w', 'zh', 'ch', 'sh']);
    const norm = s => s === 'lue' ? 'lve' : s === 'nue' ? 'nve' : s;
    const WI = new Map(), builtInit = new Set();  // first letters ("zm") -> [[word, cost, [syl...]]], built lazily per leading letter
    function initialsBucket(ik) {
      const ch = ik[0];
      if (!ch) return EMPTY;
      if (!builtInit.has(ch)) {
        builtInit.add(ch);
        for (const s of SYL) {
          if (s[0] !== ch) continue;
          const keys = ensureSyl(s);
          for (let m = 0; m < keys.length; m++) {
            const key = keys[m], list = W.get(key), syls = key.split("'"), k0 = syls.map(x => x[0]).join('');
            let b = WI.get(k0);
            if (!b) WI.set(k0, b = []);
            for (let q = 0; q < list.length; q++) b.push([list[q][0], list[q][1], syls]);
          }
        }
        for (const [k0, b] of WI) if (k0[0] === ch) b.sort((x, y) => x[1] - y[1]);
      }
      return WI.get(ik) || EMPTY;
    }
    const preChars = new Map();  // chars of every syllable that starts with a prefix ("zh" -> 这中着...)
    function charsFor(e) {
      if (e.t === 'syl') { ensureSyl(e.s); return CH.get(e.s) || EMPTY; }
      let r = preChars.get(e.s);
      if (!r) {
        r = [];
        for (const s of SYL) {
          if (s.startsWith(e.s) && s !== e.s) {
            ensureSyl(s);
            for (const x of CH.get(s)) r.push(x);
          }
        }
        r.sort((a, b) => a[1] - b[1]);
        if (r.length > 120) r.length = 120;
        preChars.set(e.s, r);
      }
      return r;
    }
    const PEN = { syl: 0, pre: 1, abbr: 2.5 };
    // a lone letter group: complete syllables first; when the letters are a syllable themselves, its own
    // characters come before those of longer syllables (ni: 你呢泥尼 before 年念牛)
    const lone = e => e.t === 'syl' ? 0 : SYL.has(e.s) ? 8 : 1.5;
    const LAMBDA = 3;  // per entry of a composition: real words beat strings of frequent chars (乐意 vs 了一)
    // entries covering exactly the edges of one path: [text, cost incl. penalties]
    function entries(path) {
      const pen = path.reduce((a, e) => a + PEN[e.t], 0);
      if (path.length === 1) {
        const p1 = lone(path[0]);
        return charsFor(path[0]).map(([w, c]) => [w, c + pen + p1]);
      }
      if (path.every(e => e.t === 'syl')) {
        ensureSyl(path[0].s);
        return (W.get(path.map(e => e.s).join("'")) || EMPTY).map(([w, c]) => [w, c + pen]);
      }
      const b = initialsBucket(path.map(e => e.s[0]).join('')), out = [];
      for (const [w, c, syls] of b) {
        let ok = true;
        for (let i = 0; i < path.length && ok; i++) {
          const e = path[i];
          ok = e.t === 'syl' ? syls[i] === e.s : syls[i].startsWith(e.s);
        }
        if (ok) out.push([w, c + pen]);
        if (out.length >= 40) break;
      }
      return out;
    }
    // the cheapest entry of a path (lists are sorted), for the Viterbi pass: no list copies
    function bestEntry(path) {
      const pen = path.reduce((a, e) => a + PEN[e.t], 0);
      if (path.length === 1) {
        const top = charsFor(path[0])[0];
        return top ? [top[0], top[1] + pen + lone(path[0])] : null;
      }
      if (path.every(e => e.t === 'syl')) {
        ensureSyl(path[0].s);
        const l = W.get(path.map(e => e.s).join("'"));
        return l && l.length ? [l[0][0], l[0][1] + pen] : null;
      }
      const es = entries(path);
      return es.length ? es[0] : null;
    }
    // edges of the letter lattice; apostrophes force boundaries
    function lattice(buf) {
      let L = '';
      const cut = new Set(), raw = [0];  // raw[i]: buffer length consumed once L[0..i) is used
      for (let i = 0; i < buf.length; i++) {
        if (buf[i] === "'") { cut.add(L.length); raw[L.length] = i + 1; continue; }
        L += buf[i];
        raw[L.length] = i + 1;
      }
      const n = L.length, out = [];
      for (let i = 0; i < n; i++) {
        const es = [];
        for (let j = i + 1; j <= Math.min(n, i + 6); j++) {
          if (j > i + 1 && cut.has(j - 1)) break;
          const sub = L.slice(i, j), s = norm(sub);
          if (SYL.has(s)) es.push({ i, j, s, t: 'syl' });
          if (j === n || cut.has(j)) {
            if (PRE.has(sub)) es.push({ i, j, s: sub, t: 'pre' });
          } else if (INITIALS.has(sub)) es.push({ i, j, s: sub, t: 'abbr' });
        }
        out.push(es);
      }
      return { L, n, edges: out, raw };
    }
    // every edge path from position i of 1..max edges (bounded)
    function pathsFrom(lat, i, max, cb, acc) {
      for (const e of lat.edges[i] || []) {
        acc.push(e);
        cb(acc, e.j);
        if (acc.length < max && e.j < lat.n) pathsFrom(lat, e.j, max, cb, acc);
        acc.pop();
      }
    }
    const candCache = new Map();
    // a word of `key` ("zhou'shen") at `cost` or cheaper; the initials index follows
    function setWord(key, w, cost) {
      const s0 = key.slice(0, key.indexOf("'"));
      let keys = ensureSyl(s0);  // parse that line first: parsing it later would drop the word
      let l = W.get(key);
      if (!l) {
        W.set(key, l = []);
        if (keys === EMPTY) sylWordKeys.set(s0, keys = []);
        keys.push(key);  // the initials index is built from these
      }
      const e = l.find(x => x[0] === w);
      if (e && e[1] <= cost) return false;
      if (e) e[1] = cost; else l.push([w, cost]);
      l.sort((a, b) => a[1] - b[1]);
      if (builtInit.has(key[0])) {  // that letter's abbreviation bucket is built already
        const syls = key.split("'"), ik = syls.map(s => s[0]).join('');
        let b = WI.get(ik);
        if (!b) WI.set(ik, b = []);
        const at = b.findIndex(x => x[0] === w && x[2].join("'") === key);
        if (at >= 0) b.splice(at, 1);
        b.push([w, cost, syls]);
        b.sort((x, y) => x[1] - y[1]);
      }
      candCache.clear();
      return true;
    }
    // the music page: its singers and songs at `cost` (they stay where they are when already that common);
    // syllables parsed later get it in ensureSyl
    function prefer(cost) {
      if (!(cost > 0)) return;
      musicCost = cost;
      candCache.clear();
      for (const [key, w] of MUS) setWord(key, w, cost);
    }
    let RD = null;  // char -> its readings, commonest first: [[syl, cost]]
    function readingsOf(ch) {
      if (!RD) {
        RD = new Map();
        for (const syl of SYL) {
          let chars = CH.get(syl);
          if (!chars) {  // not parsed yet: only its characters are needed here
            const raw = rawLines.get(syl) || '', sp = raw.indexOf(' '), cs = sp < 0 ? raw : raw.slice(0, sp);
            chars = [];
            for (let i = 0; i + 1 < cs.length; i += 2) {
              const code = cs.charCodeAt(i + 1);
              chars.push([cs[i], code < 128 ? COST[code] : 3]);
            }
          }
          for (const [c, k] of chars) {
            let r = RD.get(c);
            if (!r) RD.set(c, r = []);
            r.push([syl, k]);
          }
        }
        for (const r of RD.values()) r.sort((a, b) => a[1] - b[1]);
      }
      return RD.get(ch) || [];
    }
    // words a page knows (its song titles and singers): every character needs a reading here. A character
    // with two common readings (长 chang/zhang) gives the word both spellings, at most 4 spellings a word.
    function addWords(list, cost) {
      let n = 0;
      for (const item of list || []) {
        const w = String(item == null ? '' : item).trim(), chars = Array.from(w);
        if (chars.length < 2 || chars.length > 8 || !/^[\u4e00-\u9fff]+$/.test(w)) continue;
        let keys = [[]];
        for (const ch of chars) {
          const r = readingsOf(ch);
          if (!r.length) { keys = []; break; }
          const next = [];
          for (const k of keys) {
            for (let i = 0; i < Math.min(2, r.length); i++) {
              if (i && r[i][1] > r[0][1] + 2) break;
              if (next.length < 4) next.push(k.concat([r[i][0]]));
            }
          }
          keys = next;
        }
        for (const k of keys) if (setWord(k.join("'"), w, cost)) n++;
      }
      return n;
    }
    function candidates(buf) {
      buf = (buf || '').toLowerCase().replace(/[^a-z']/g, '').replace(/^'+/, '');
      if (!buf) return [];
      const cached = candCache.get(buf);
      if (cached) return cached;
      const lat = lattice(buf), n = lat.n;
      if (!n) return [];
      // Viterbi: best composition of the whole buffer
      const best = new Array(n + 1).fill(null);
      best[0] = { c: 0, text: '', segs: [] };
      for (let i = 0; i < n; i++) {
        if (!best[i]) continue;
        pathsFrom(lat, i, 4, (path, j) => {
          const top = bestEntry(path);
          if (!top) return;
          const c = best[i].c + top[1] + LAMBDA;
          if (!best[j] || c < best[j].c) best[j] = { c, text: best[i].text + top[0], segs: best[i].segs.concat([path.slice()]) };
        }, []);
      }
      const out = [], seen = new Set();
      const add = (text, c, used) => {
        if (!text || seen.has(text)) return;
        seen.add(text);
        out.push({ text, c, len: lat.raw[used] });
      };
      // single entries spanning the whole buffer
      const whole = [];
      pathsFrom(lat, 0, 4, (path, j) => {
        if (j !== n) return;
        for (const [w, c] of entries(path)) whole.push([w, c]);
      }, []);
      // words of 5+ syllables (song titles, medicine names): the path search stops at 4 edges, so look up the
      // syllables of the best segmentation directly when every one is complete ("bu'neng'shuo'de'mi'mi"), and a
      // buffer of single-letter initials as an abbreviation ("bnsdmm")
      const segAll = best[n] ? [].concat(...best[n].segs) : EMPTY;
      if (segAll.length > 4 && segAll.length <= 12 && segAll.every(e => e.t === 'syl')) {
        ensureSyl(segAll[0].s);
        for (const [w, c] of W.get(segAll.map(e => e.s).join("'")) || EMPTY) whole.push([w, c]);
      }
      if (n > 4 && n <= 12 && n === buf.length && Array.from(lat.L).every(ch => INITIALS.has(ch))) {
        const b = initialsBucket(lat.L);
        for (let q = 0; q < b.length && q < 8; q++) whole.push([b[q][0], b[q][1] + PEN.abbr * n]);
      }
      whole.sort((a, b) => a[1] - b[1]);
      const fin = best[n];
      if (fin && fin.segs.length > 1 && (!whole.length || fin.c + 0.5 < whole[0][1] + LAMBDA)) add(fin.text, fin.c, n);
      for (const [w, c] of whole.slice(0, 8)) add(w, c, n);
      if (fin && fin.segs.length > 1) add(fin.text, fin.c, n);
      // prefix words and chars along the best segmentation (or the longest parse from the start)
      let segs = fin ? fin.segs : null;
      if (!segs) {
        let k = n;
        while (k > 0 && !best[k]) k--;
        segs = k ? best[k].segs : [];
      }
      const flat = [].concat(...segs);
      for (let k = Math.min(4, flat.length - 1); k >= 2; k--) {
        const path = flat.slice(0, k), es = entries(path).sort((a, b) => a[1] - b[1]);
        for (const [w, c] of es.slice(0, k > 2 ? 2 : 4)) add(w, c, path[k - 1].j);
      }
      if (flat.length) {
        for (const [w, c] of entries([flat[0]]).sort((a, b) => a[1] - b[1])) add(w, c, flat[0].j);
      }
      for (const [w, c] of whole.slice(8)) add(w, c, n);
      if (!out.length) add(buf.replace(/'/g, ''), 99, n);
      // how the buffer splits into syllables, for the strip ("zhou'mo'q"); unparsed letters stay as typed
      const used = flat.length ? flat[flat.length - 1].j : 0;
      const sp = flat.map(e => lat.L.slice(e.i, e.j));
      if (used < n) sp.push(lat.L.slice(used));
      out.spell = sp.join("'");
      if (candCache.size >= 64) candCache.delete(candCache.keys().next().value);
      candCache.set(buf, out);
      return out;
    }
    return { candidates, prefer, addWords, size: () => { for (const s of SYL) ensureSyl(s); return { syllables: SYL.size, keys: W.size, music: MUS.length }; } };
  }

  // The dictionary, one line per syllable (format above pinyinEngine). Generated 2026-12-04 from pypinyin
  // readings (MIT) with frequencies from a children's-reading corpus plus a hand list of everyday words.
  function pinyinText() {
    return `a 啊9阿C锕I嗄I ba阿爸J bao*阿宝D diao*阿刁D du*阿杜D er阿尔K ji'mi'de阿基米德N la阿拉G la'bo阿拉伯H lang*阿郎D li阿里M ma阿妈G mo'xi'lin阿莫西林F qi'mei'su阿奇霉素F si'pi'lin阿司匹林F yi阿姨F yun'ga*阿云嘎D
ai 爱9埃C挨D碍E矮E唉E哀F艾F哎F癌F霭G蔼G暧G皑H隘H砹I嗳I嗌I嫒I瑷J锿J捱T chen*艾辰D chi爱吃I da挨打I de'dai'jia*爱的代价D e挨饿I guo爱国G hao爱好E hen'jian'dan*爱很简单D hu爱护H ji埃及F mei*暧昧D ni爱你F ni'yi'wan'nian*爱你一万年D qing'zhuan'yi*爱情转移D ru'chao'shui*爱如潮水D shang爱上H xin爱心K ya哎呀G yi'liang*艾怡良D zai'xi'yuan'qian*爱在西元前D zheng癌症K zi'bing艾滋病K
an 安9按A暗C案C岸C俺H氨H鞍H胺H桉H庵H谙H黯H铵I埯I鹌I犴I揞T an安安H暗暗J bian岸边G chu暗处L di安迪G ding安定J he'qiao*安和桥D hong暗红N hui安徽I jian案件J jing*安静D lao'fen'pei按劳分配K li案例L mo按摩N ning安宁K niu按钮H pai安排F quan安全C ran安然K shi按时J shi'chi'yao按时吃药F wei安慰I wen安稳I xia按下J xiang安详J xin安心I yang安阳K ying岸英F zhao按照G zhi安置I zhuang安装H
ang 昂E肮H盎H
ao 奥C傲D澳D熬E袄F凹G懊G敖G遨H坳H拗H嗷H鳌H鏖H翱I媪I骜I獒I螯I聱I鏊I岙I廒J bao'xiang'hui*敖包相会D da'li'ya澳大利亚F di'li奥地利H lin奥林K man傲慢H men澳门I mi奥秘H si奥斯I si'ta'wei奥司他韦F te'man*奥特曼D tou'jing凹透镜L ye熬夜J yun奥运I zhou澳洲N
ba 把6吧9爸9八A巴A拔D罢D霸E叭F坝F扒G笆G芭G疤G耙G靶H跋H钯H捌H粑I鲅I魃I灞I岜I菝J茇T ba爸爸B巴巴H ba'ma'ma*爸爸妈妈F da吧嗒J八大K dian八点G er八儿F ge八个I ji'si'tan巴基斯坦J jia把家I jiao把角H八角I jiu把酒J kai扒开J la'la'xiao'mo'xian*巴啦啦小魔仙D le罢了G li巴黎G li'he'hui巴黎和会K ling'hou*八零后D luo'bo*拔萝卜D men把门G ni把你E nian八年J qi霸气K shi八十F巴士K shou把手F ta把它D把他D把她I tou把头F wo把我D把握I xi巴西G yue八月F zhe'ge把这个F zhe'xie把这些I zi'ji把自己E
bai 白8百A摆B拜D败D柏E掰H佰H擘I捭I稗I bai白白J ban白斑K cai白菜E dian白癜N du百度M duo百多F e白鹅H fa白发I fa'bai'zhong百发百中H fa'cang'cang白发苍苍I fang摆放G拜访H fen百分F fen'bi百分比K fen'shu百分数K fen'zhi百分之F fen'zhi'bai百分之百I ge*白鸽D he百合I hua'lin*白桦林D huai败坏J huo百货N jian拜见I jiu白酒N long'ma*白龙马D lu白鹭G ma白马J mei'gui*白玫瑰D mi百米H nian百年F拜年F nong摆弄I se白色E sha白沙K shang'di'hui拜上帝会N she'zhuan*白蛇传D tan'er摆摊儿J tang白糖I tian白天F tuo拜托F摆脱I wan百万F xing百姓G xue白雪I xue'gong'zhu*白雪公主D yi百亿K yin白银L yue'guang*白月光D yue'guang'yu'zhu'sha'zhi*白月光与朱砂痣D yun白云G yun'guan白云观J zai摆在I zao'yin*白噪音D
ban 半A班A办A板A版B般B伴C搬C扮D瓣D斑E拌E颁F绊G扳G阪H坂H钣I瘢I癍I舨T an办案N ben版本H bu颁布L bu'dao办不到I dao搬到F半岛H绊倒J半导N dao'tie'he*半岛铁盒D de般的F dian斑点H fa办法D ge半个G ge'xiao'shi半个小时J ge'yue半个月J gong'shi办公室E hao办好K hu'sha*半壶纱D ji班级F jia搬家G jin搬进H kong半空I kong'zhong半空中J kuai板块K lan斑斓I lan'gen板蓝根F li办理K ma斑马F ma'ban'ma*斑马斑马D nian半年H pian半片F qian搬迁N quan版权K shan'yao半山腰J shi办事H shi'chu办事处J sui伴随J tian半天F xiao'shi半小时J xin'ban'yi半信半疑J xue办学N yan扮演G ye半夜F yue半月K yun搬运H zhang班长D zhi'min'di半殖民地M zhu'ren班主任K zi板子I zou*伴奏H
bang 帮A棒B榜E绑E膀E镑E傍E邦F磅F蚌G谤H梆H浜I蒡I fu帮扶K jia绑架K mang帮忙E ni帮你G ta帮他H wan傍晚F wen榜文H wo帮我F yang榜样H zhu帮助D
bao 包9宝A保A报A抱B饱E胞E暴E爆E堡E薄E豹E鲍F葆F雹G孢G苞G褒H煲H鸨I趵I龅I褓I曝L勹T an保安K bao宝宝E bao'ba'shi*宝宝巴士D bao'qi'chuang*宝宝起床D bao'shui'jiao*宝宝睡觉D bei宝贝F bei'bao'bei*宝贝宝贝D biao报表K bing薄饼H bo鲍勃G cang保藏J chi保持D chou报仇I报酬L cun保存E dao报道G fa爆发I feng'yu暴风雨F fu包袱K gao报告F guan保管J guang曝光M gui宝贵G guo包裹F han包含F he饱和K hu保护D hu'qu保护区M jia报价N jian保健G kan报刊K kuo包括E lei堡垒J li暴力H lian'deng*宝莲灯D liu保留G lu暴露J luo保罗H ma宝马N man饱满K mi保密N ming报名J mu保姆I pian薄片I qian抱歉G rong包容M shi宝石G shou保守K wei包围H保卫H wei'huang'he*保卫黄河D wen保温K xian保险G保鲜J yang保养N yu宝玉F暴雨I yuan抱怨G za包扎I zang宝藏K zao暴躁I zha爆炸G zhang保障H zhe抱着F zheng保证F zhi报纸D zhu抱住I保住J zhuang包装G zi包子F孢子K
bei 被9北9备A背A倍B贝C杯C悲D辈D碑F卑G焙G惫G呗H狈H悖H蓓H陂H邶H孛I钡I碚I褙I鞴I鐾I鹎J ai悲哀H an备案N ban'qiu北半球J bao背包H bei*贝贝D bian北边H bing'yang北冰洋M bu北部G被捕I背部J chao北朝K cheng'wei被称为I da被打J北大M dan被单J dong被动L dou北斗I dou'qi'xing北斗七星I dui'bei'yong'bao*背对背拥抱D er贝尔H fang北方F fei北非N feng北风F feng'chui'guo'de'xia'tian*被风吹过的夏天D fu被俘K gao'ren被告人L guan悲观K hai被害K hou背后F ji北极H ji'quan北极圈L ji'xing北极星I jing北京D背景G jing'bei'jing*北京北京D jing'da'xue北京大学M jing'ren北京人K ju悲剧I ke贝壳F kun被困M le'hu*贝乐虎D li被里J mei北美J mian北面H背面I nan被难K pan背叛N ping北平N po被迫H qi贝琪H ren被人H shang背上F北上I悲伤J shu倍数H song背诵E北宋I wei北魏M xin背心I xue被雪H yang北洋M yang'jun'fa北洋军阀N ying背影H yong备用K yu'wei被誉为K zhe背着F zhu备注I zhua被抓I zi杯子F被子F zi'zhi'wu被子植物M
ben 本7奔C笨F苯H坌I贲I畚I锛I bao本报L cao'gang'mu*本草纲目D ce本册N chi奔驰N ci本次J di本地I di'yin'yue*本地音乐D fen本分N fu奔赴I guo本国K hang本行N jin本金M jiu本就I ke本科L lai本来F lai'jiu本来就L ling本领G liu奔流I neng本能I pao奔跑F ren本人E shen本身F shi本事I shu本书D teng奔腾J tiao本条N wang本网M wen本文M yue本月J zhan本站M zhi本质I zhong笨重J zhou本周M zi本子F
beng 蹦D绷F崩F迸G泵G甭H嘣I甏I beng蹦蹦H beng'tiao'tiao蹦蹦跳跳I dai绷带G fa迸发L
bi 比8必A笔A闭B壁B鼻C避C毕C碧D币D璧E臂E逼E蔽E彼E弊F毙G陛G鄙G痹H庇H敝H秕H匕H吡I妣I畀I荜I毖I哔I荸I铋I婢I俾I筚I襞I愎I弼I裨I蓖I跸I滗I箅I薜I篦I嬖I髀I濞I舭I狴I萆J庳J bang臂膀J bei必备J ci彼此H de彼得I ding必定I duan弊端K fen比分I gan笔杆I he闭合K hua笔画F ji笔记F ji'ben笔记本G jiang必将I jiao比较D jin逼近H jing毕竟I kai避开G kong鼻孔H li比例G比利G li'chi比例尺K li'shi比利时I lv碧绿F mian避免E nan避难J pen'ji鼻喷剂F po逼迫I qi比起J ran必然G ru比如F sai比赛C se鼻塞F shang闭上G shi笔试N wo比我D xu必须C必需F xu'yao必须要J ya比亚H yan鼻炎F yao必要F yao'tiao'jian必要条件L ye毕业F yu比喻H避雨I zhe笔者N zhi笔直H zhong比重L zi鼻子D
bian 边7变8编A便A遍C扁D辨D辩E蝙E鞭E贬G辫G匾H汴H卞H弁H苄I忭I砭I笾I煸I褊I鳊I碥J缏T窆T bie辨别I cheng变成B编程F dan扁担G de变得E de'geng变得更J di遍地G dong变动K fu蝙蝠F ge变革N geng变更N hao编号H hu辩护L hua变化C hua'duo'duan变化多端J huan变幻I变换K huang变黄H hui便会K ji编辑G jiang边疆J jie边界I便捷J jing边境I le变了E li便利H liang变量J lun辩论J ma编码L mi便秘F pao鞭炮H que扁鹊G shang边上G shi便是F便士J shuo辩说J tiao便条J wei变为H xie编写I xing变形K yi便衣I变异J yu便于I yuan边缘H zhi编织G zi辫子J鞭子J
biao 表7标9飙H彪H镖H杓H膘I飑I婊I裱I骠I鳔I镳I瘭J飚T灬T髟T da表达F di表弟F标的M gan标杆J ge表哥F表格K ji标记I jia标价M jie表姐F jue表决L mei表妹F mian表面E ming表明G标明J qian标签I qing表情F sheng'bang*飙升榜D shi表示C shu表述K ti标题F xian表现E xian'chu表现出I xiong表兄H yan表演E yan'yi'shu表演艺术I yang表扬I yu标语L zhang表彰N zhi标志G zhi'zhe标志着M zhu标注M zhun标准E
bie 别8憋H瘪H鳖H蹩I chu别处G de别的C ren别人C shi别是G shu别墅K shuo别说J wang别忘F zhi别致I
bin 滨D宾D膑F彬G缤G濒G斌G槟H鬓H玢I殡I傧I摈I镔I豳I髌I bin'you'li彬彬有礼I guan宾馆F lin濒临J
bing 病A冰A饼D兵D并D柄F秉G丙G炳H禀H邴I摒I屏I冫T bian病变M bu并不C bu'neng并不能L cheng秉承N cun并存K du病毒H dui并对N fa并发K fei并非H gan饼干F gou并购N he并合N jiang并将K jin并进J leng冰冷G li兵力K病例M lian并联J liang冰凉I lie并列I mei'you并没有F pai并排I qi兵器H qi'lin冰淇淋F qie并且F qing病情N ren病人F tian'xue'di冰天雪地I wei并未N wu并无K xi屏息J xiang冰箱F xue冰雪J xue'qi'yuan*冰雪奇缘D yong并用F yu并与L*冰雨M yuan'ti病原体J zai并在I zhu屏住K
bo 波B播C博C玻D伯D薄G勃G脖G膊G卜G剥G拨G搏G舶G驳G渤G帛G菠H泊H铂H箔H簸H钵H柏H钹H跛H鹁H饽I亳I啵I礴I檗I踣J bao播报M bo伯伯F勃勃G chu播出K dong波动J dou搏斗H fang播放F fu伯父D hai渤海K hui博会M ji簸箕N ke博客N lan波兰J博览M le伯乐M li玻璃D剥离J li'bei玻璃杯I lin柏林I luo菠萝F剥落J mu伯母F ruo薄弱K shi博士I te伯特G wen波纹I wu薄雾I wu'guan博物馆D zhong播种J zi脖子E
bu 不3部8布9步9补B捕D怖E簿F哺F埠H卟H钚I逋I晡I瓿I醭J钸T ai不爱K an不安E bi不必F不比H bian不变F不便I bu'gao*步步高D cai*不才D ceng不曾H chang不常J补偿N chao'guo不超过K cheng不成H chi不吃G chong补充H chu不出D chu'lai不出来H cuo不错E da不大F dan不但F不单J dang不当J dao不到C dao'weng不倒翁I de不得D de'bu不得不F deng不等F deng'hao不等号K deng'shi不等式I di'nai'de布地奈德F ding不定G dong不动D不懂F dong'sheng'se不动声色I du不独N duan不断D duan'di不断地F dui部队E不对G duo不多C fa步伐J fang不妨K fen部分C fen'di'qu部分地区M fu不服K不符L fu'he不符合L fu'ren'jian*不负人间D gai补钙F不该H gan不敢D不干H不甘H gan'xin不甘心I gao不高G gong不公G gong'ping不公平H gou不够F不苟I gu不顾H guan不管E guang不光I guo不过C补过K han不含I hao不好D hao'kan不好看I hao'yi'si不好意思H he不和H不合I he'shi不合适M huang'bu'mang不慌不忙I hui不会B hui'you不会有H hui'zai不会再J ji不及F不计K补给N ji'de不记得J jian不见C部件H不间K jian'de不见得I jiang'jiu*不将就D jiao补角J jie不解I jin不仅F不尽H不禁H jin'bu'man不紧不慢J jing不经K jiu不久E jiu'qian不久前J ju布局G不拘J不具N jue不觉H jun不均L kai不开G ke不可C补课F ke'fen不可分N ke'gu'liang不可估量J ke'kai'jiao不可开交I ke'neng不可能E ke'qi不客气B ke'si'yi不可思议K ke'yi不可以I ken不肯E kuai不快H la布拉K la'ge'guang'chang*布拉格广场D lai不来F lang布朗K li不利G不理I liao不了E不料G liu不留I lu布鲁K lun不论G luo部落L luo'fen布洛芬F man布满G不满I men部门H ming不明H ming'bai不明白H neng不能A neng'bu不能不I neng'shuo'de'mi'mi*不能说的秘密D neng'zai不能再G pa不怕E pa'bu'pa*不怕不怕D ping不平H ping'heng不平衡K qi不起D qing不清E qing'chu不清楚I qiu'shen'jie不求甚解N qu不去F ran不然G*不染G rang不让F ren不忍I ren'shi不认识I rong'yi不容易G ru不如G哺乳H shang不上E shao不少E she不舍G shen不甚J不慎K sheng'bu'xiang不声不响I shi不是A不适G不时G捕食I shi'he不适合I shi'hen不是很H shou不受H shu'fu不舒服H shu'yu不属于J shuo*不说F si不死K suan不算F tai不太F tai'hao不太好H tie补铁F补贴M ting不停E不听I ting'di不停地F tong不同B不通L tong'lei'xing不同类型J tong'yi不同意I wan不完F wang不忘K wei部位J wei'shui'er'zuo'de'ge*不为谁而作的歌D wei'xia*不谓侠D wen不稳I不问J xi不惜J xi'huan不喜欢F xia不下G xian不限L xiang不想E不像F xiang'gan不相干I xiang'xin不相信G xiao不小F不消I xiao'shuo不消说I xiao'xin不小心G xie不懈K不屑K xin不信F xing不行E步行F不幸H xiu不休I不锈N xu不许E xu'yao不需要H yan不厌J yao不要B yao'jin不要紧I yao'pa不要怕H yao'shuo'hua*不要说话D yao'zai不要再H yi不一E不已H不易K不亦N yi'ding不一定H yi'hui'er不一会儿G yi'yang不一样F ying不应G ying'gai不应该G ying'xiang不影响J yong不用E yong'shuo不用说H you不由G you'de不由得H you'zi'zhu不由自主J yu捕鱼H不予K yuan不愿F不远G yuan'chu不远处J yuan'yi不愿意H yue'er'tong不约而同J yun'xu不允许I zai不再D不在E zai'hu不在乎I zai'yi不在意J zai'you'yu*不再犹豫D zhang部长H zheng不正H zhi不知B布置G不治I不值J不只K不止K zhi'dao不知道B zhi'yu不至于J zhong'yao不重要I zhou步骤H zhu不住E补助N zhun不准H zhuo捕捉H zu不足G zu'yi不足以L zuo不做I zuo'sheng不作声I
ca 擦C嚓G礤T shi擦拭J xi擦洗I
cai 才9菜B彩B材B采B裁C财C猜D踩E蔡E睬G ce猜测H chan财产H chun'jia*蔡淳佳D dan菜单H fang采访I feng裁缝E fu财富H gan才干H hong*彩虹F hui才会H ji采集J jian'ya*蔡健雅D jing财经F kuang采矿K liao材料E mo'gu'de'xiao'gu'niang*采蘑菇的小姑娘D neng才能C pai彩排J pan裁判J piao彩票L qin*蔡琴D qu采取G sang采桑M se彩色F shi才是F suan才算J wu财物L财务L xiang猜想G xing才行J xu'kun*蔡徐坤D yao采药J菜肴K ye菜叶K yi'lin*蔡依林D yong采用H you才有F yun'zhui'yue*彩云追月D zhai采摘K zheng财政K zhi才知F材质N zhi'dao才知道F
can 餐B参B残D灿E蚕E惨F璨G掺H惭H骖I孱I粲I黪I e蚕蛾L guan餐馆F参观G ji残疾H jia参加D kao参考K ku残酷J lan灿烂H mou参谋H mou'zhang参谋长H ren残忍I sai参赛K tian参天J ting餐厅F yi'yuan参议院I yin餐饮M yu参与H zhan参展N zhao'wu参照物K zheng参政L zheng'dang参政党M
cang 藏A苍C仓E舱E沧F伧I bai苍白H chu仓储N hai'yi'sheng'xiao*沧海一声笑D ku仓库H li舱里H shen藏身H shu藏书J ying苍蝇F zhe藏着G
cao 草9操D曹D糙F槽F嘈H漕I螬I艚J艹T cao*曹操G chang操场F cong草丛G di草地D dong'mei'you'pai'dui*草东没有派对D mei草莓F meng*草蜢D ping草坪I yuan草原F yuan'zhi'ye*草原之夜D zi'tou草字头L zong操纵I zuo操作E
ce 册B测B侧C策D厕F恻I hua策划I liang测量G lve策略J ma'ben'teng*策马奔腾D mian侧面H qi测器H shi测试G suo厕所F tian*侧田D yan测验F zi册子H
cen 岑H涔H ci参差J
ceng 层B曾C蹭F噌H ceng层层F ci层次I ji层级N jing曾经G jing'de'ni*曾经的你D ren曾任K zai曾在I
cha 茶C查C差C插D察D叉D猹G岔G嚓H诧H茬H刹H姹H汊I杈I衩I搽I馇I槎I碴I锸I镲I檫J bie差别I bu'duo差不多D chu查处N dian茶点H差点I ju差距M jue察觉I kan查看H察看I ming查明I na刹那I ru插入I shui茶水G xun查询G ye茶叶I yi差异G yue查阅J zhao查找I zi叉子I zuo插座M
chai 柴D差F拆F钗G豺H侪I虿I瘥J chu拆除J kai拆开J qian拆迁N
chan 产A缠E颤E铲F蝉F阐F馋G禅G潺G搀H忏I觇I谄I谗I婵I廛I骣I澶I镡I蟾I羼I蒇J冁J躔J di产地L dong颤动H dou颤抖J liang产量L neng产能M pin产品F sheng产生E wu产物I ye产业H zhi产值L zi铲子I
chang 常8长8场9唱B尝C厂D昌E肠E倡E敞F偿F畅F嫦G怅H猖H伥I苌I徜I昶I菖I阊I惝I娼I氅I鲳I鬯I an长安J bi'sai场比赛F chang常常D cheng*长城G chun长春K dao倡导J di场地G du长度F duan长短H fa长发H fang长方G厂房K fang'ti长方体I fang'xing长方形H ge唱歌E gui常规K he场合I长河J hui'jia'kan'kan*常回家看看D jia厂家L jian常见E jiang长江G jing场景H jing'lu长颈鹿F jiu长久N lang长廊H long长龙K mian场面J pao长跑I peng敞篷J pian唱片H长篇H pian'xiao'shuo长篇小说J qi长期F sha长沙J shan长衫M shang场上E厂商N shi尝试G shuo常说J suo场所G tai常态L tong畅通N tu长途G wei肠胃I wei'hui常委会I xiang'si*长相思D xiao长啸K ye长夜K yi倡议I yi'shu倡议书M yong常用F yuan长远N zheng长征I
chao 超B朝C潮D吵D抄E巢F嘲F炒F钞H耖I晁I焯I怊I chu超出M dai朝代J guo超过E ji超级F ji'fei'xia*超级飞侠D ji'shi'chang超级市场G jia吵架M liu潮流N nao吵闹J shang朝上I shi超市F潮湿H tian朝天I ting朝廷L tou潮头K xian朝鲜F xiang朝向K xiao嘲笑I zhe朝着G
che 车8彻E扯E撤F澈F坼I砗I掣I屮T dao车道J di彻底F diao扯掉H fu车夫H jian车间J ku车库J li撤离M liang车辆G lun车轮H men车门G piao车票F qian车前J shang车上F shen车身N suo车锁H wei车位L xiang车厢I xing车型L zai'yin'yue*车载音乐D zhan车站F zhou车轴M zhu车主N zi车子I
chen 陈D晨D沉D称D尘E趁E衬E辰E臣F郴H宸H琛H忱H抻I龀I谌I碜I嗔I谶I榇J bai'qiang*陈百强D bai'yu*陈柏宇D bao晨报K chen沉沉H dian沉淀L hong*陈红D hong'yu*陈鸿宇D hui'lin*陈慧琳D hui'xian*陈慧娴D ji沉积K li*陈粒D lie陈列I ming陈明H mo沉默F沉没I mo'shi'jin*沉默是金D qi'zhen*陈绮贞D shan衬衫D shu陈述H shu'hua*陈淑桦D shu'ju陈述句K si沉思H tu尘土H xiao'chun*陈小春D xiao'dong*陈晓东D xin称心J yi'xun*陈奕迅D zhe趁着J zhi'peng*陈志朋D zhong沉重H zhuo沉着I
cheng 成4称9程9城9乘B承C诚D撑D呈E惩E橙E澄F秤G丞G晟H逞H骋H枨I柽I埕I蛏I裎I塍I瞠I铖J酲J ba称霸N ban承办N bao城堡G承包I ben成本I che澄澈J乘车M chu乘除I惩处J dan承担G di称帝M du程度E*成都M fa乘法F惩罚G fang乘方K fen成分H gong成功9乘公H guo成果G hao乘号M hu称呼I hua成化N huang'ju'lv橙黄橘绿N ji成绩D乘积J jia成家H jiao成交L jiu成就F ke乘客F le成了B li城里E成立E li'yu成立于L liang乘凉I称量L lou城楼H ming'zai'wang*成名在望D nian'ren成年人I nuo承诺H qi撑起F qian'shang'wan成千上万I qiang城墙H qin成亲M qu城区L quan*成全D qun成群F qun'jie'dui成群结队H ren承认G成人G shi城市D诚实G shou承受J shu成熟G shuo成说M ti成体N wai城外G wei成为D称为H wei'yi'ge成为一个I wei'yi'ming成为一名I xian呈现H xian'chu呈现出I xiang丞相J*程响K城乡K xiao成效L xin诚信H xu程序F yi诚意I yu成语K yuan成员G zan称赞H zhang成长F zhen城镇I zhi称之K zhong称重M承重N zhu撑住K zi橙子F zuo乘坐H称作I
chi 吃8迟D池D尺D持D翅D齿D赤E斥F驰F哧G侈G耻G痴G弛G炽H叱H螭H敕H坻H饬I茌I蚩I鸱I笞I眵I啻I嗤I媸I踟I墀I瘛I褫I篪I魑I彳I傺J bang翅膀D bao吃饱F bu'shang吃不上J cao吃草F cun尺寸H dao迟到G吃到J de吃的E吃得G diao吃掉G du尺度K dun吃顿G fan吃饭B gu持股N guo吃过F jing吃惊G jiu持久H kui吃亏M le吃了D ling*赤伶D lun齿轮K ma尺码H mi痴迷K shen'me吃什么G shi吃食J tang池塘E wan吃完G xu持续G yao吃药F yi迟疑J you持有M zi尺子F
chong 虫A重B冲B充B崇E宠F憧G忡I舂I铳I艟I茺I ai*宠爱K chong重重H dang充当J dian充电F dian'qi充电器F die重叠I dong'de'cheng'fa*冲动的惩罚D er'fei*虫儿飞D fen充分G feng冲锋H feng'hao冲锋号J fu重复F gao崇高K he重合I hui冲毁J ji冲剂F冲击H jian重建N jing憧憬K lang冲浪I man充满E pei充沛K po冲破I qing重庆J shan'jun'ling崇山峻岭N shang崇尚L shua冲刷I tu冲突H wei重围J wu宠物G xi冲洗J xin重新E yang重阳L yu充裕J zu充足G
chou 抽C臭G丑G愁G仇G筹G绸G稠G酬G瞅G畴G踌H惆H俦I瘳I雠I帱I ba'guai*丑八怪D chong臭虫J chu抽出H da抽打I hen仇恨J ji筹集J jian抽检M qu抽取J ren仇人I si愁思N xiang抽象K yan抽烟I yang'diao'cha抽样调查M
chu 出5除8处8初B楚C触D厨D础D储E橱E畜F雏F锄G矗H杵H褚H刍H躇H搐I怵I绌I滁I楮I蜍I樗I蹰I黜I亍I憷J ban出版H bei储备J bu初步J chai出差F chan出产I chang出场I chu处处G chu'wen*处处吻D chuang橱窗H ci除此K cun储存H dong触动K fa出发F除法F处罚G fang厨房F处方J fang'yao处方药J fei除非I fen处分K gui橱柜K guo楚国H han出汗M hui出会J ji初级I出击K jia出家J jing处境H kou出口G lai出来A le出了B除了E li处理D橱里H liang储量K liu初六I men出门F mo触摸I出没J qi出奇H初期J qing初晴J qu出去B除去L qu'wan出去玩F ren出任N ru出入J sai出塞J san初三M se出色H shen出身F sheng出生E sheng'yu出生于I shi厨师F出示H shou出售F出手I shu除数H tou出头G锄头I wai除外K xi除夕F出席G xian出现C xian'wen'ti出现问题J xie出血I xin初心K xing出行H处刑M xu储蓄K xue初学H xue'zhe*初学者D yu处于F出于H zai处在K zhang处长I zhi处置K zhong初中F出众K zi出自F出资N zu'che出租车F
chuai 揣H踹H啜I搋I嘬I膪T
chuan 船9传9穿A串B川D喘F舛I氚I钏I椽I遄I巛T舡T bo传播F船舶I cheng传承J chu传出I chuan川川H da传达N dai穿戴J dao传导L di传递H船底J fen传粉K fu船夫J gan传感L guo穿过D lai传来F lian串联J mei传媒M qi*传奇H ran传染I ran'bing传染病K re传热M ru传入J shang船上E穿上E sheng传声L shu传输N shuo传说E song传送J suo穿梭H tong传统F tong'wen'hua传统文化M tou穿透I yi穿衣F yi'fu穿衣服J yue穿越I zhang船长D zhe穿着D zhen传真H zhi船只F
chuang 床A窗A创B闯E幢F疮H怆H ban创办I dan床单I hu窗户E jian创建G ju创举I ke'tie创可贴F kou窗口H li创立I lian窗帘F pu床铺I shang床上F创伤J shi'ren创始人I tai窗台H wai窗外F wei床位K xin创新I ye创业K yi创意J zao创造D zao'chu创造出I zao'li创造力H zuo创作H
chui 吹B垂C炊F锤G捶G椎G陲I棰I槌I fu吹拂I qi吹起G shi炊事H shi'yuan炊事员I tou'sang'qi垂头丧气J xia垂下G zhi垂直G
chun 春A纯E唇F蠢F醇G淳H椿H莼I鹑I蝽I feng春风G feng'shi'li*春风十里D hua春花G hua'qiu'shi春华秋实I ji春季K jiang'hua'yue'ye*春江花月夜D jie春节F jie'xu'qu*春节序曲D jing纯净L qiu春秋L tian春天C tian'li*春天里D tian'zai'na'li*春天在哪里D xiang'ban*纯享版D xiao*春晓D yin'yue*纯音乐D yu春雨H
chuo 绰G戳G辍H龊I踔I辶T hao绰号K
ci 词7次8此9刺C磁C慈E瓷E辞F雌F茨G赐G伺G疵H祠H差H呲I鹚I糍I茈I chang磁场I chu此处I ci此次L dao刺刀J di此地J dian词典F gu刺骨J hou此后J hui词汇H ji刺激I ju词句J ke此刻H lei此类I po刺破J qian此前M ren此人K shan慈善H shi此时H此事I shu次数H ti磁体K tong刺痛I wai此外J wei刺猬F词尾L xiang慈祥G yu词语F zhi辞职K
cong 从7丛D匆D聪D葱E囱G淙G苁I枞I琮I骢I璁I bu从不F chuang从窗G ci从此F cong匆匆F cong'na'nian*匆匆那年D er从而K jiao从教I jin从今K ju从句J jun从军L lai从来D lai'bu从来不G lai'mei从来没F lai'mei'you从来没有F li丛里G lin丛林I lv葱绿J mang匆忙G ming聪明D ming'de'yi'xiu*聪明的一休D qian从前F rong从容G rong'bu'po从容不迫J shi从事G tou从头H tou'dao'wei从头到尾J tou'zai'lai*从头再来D wei从未G xiao从小E xiao'jiu从小就G yan从严M ye从业L zhong丛中G从中H
cou 凑E辏I腠I
cu 粗C促D簇E醋F猝G徂I殂I蹙I酢I蔟I蹴I cao粗糙G jin促进H shi促使K xin粗心H xin'da'yi粗心大意J
cuan 窜G蹿G篡H汆I撺I镩I爨I
cui 翠D脆E催E摧G璀G粹G崔H悴H萃H淬H啐I毳I瘁I榱I can璀璨I hua催化L hua'ji催化剂M hui摧毁I jian*崔健D lv翠绿I mian*催眠D mian'qu*催眠曲D ruo脆弱K
cun 存8村A寸E忖I皴I chu存储K kuan存款N li村里G min村民G qian存钱F wei'hui村委会K zai*存在D zhang村长H zhen村镇K zhuang村庄F zi村子F
cuo 错9措D挫F搓G磋H撮H厝I嵯I锉I矬I痤I蹉I脞J鹾J guo错过G guo'de'yan'huo*错过的烟火D le错了G shi措施F ti错题F wei'shi'kong*错位时空D wu错误D zong错综J
da 大5打8达B答B搭C嗒E瘩G耷G哒H沓I褡I怛I妲I鞑I笪I靼I an答案8 ba大把J bai大白H打败H大败N ban打扮G大半H ban'cheng'de'gu'niang*达坂城的姑娘D bao打包I大包J biao达标L bie'shan大别山M bing大病I bu'fen大部分F chang'gan'jun大肠杆菌M chao大潮K che打车F搭车J大车K chen大臣I cheng达成J搭乘K cheng'shi大城市I chi'yi'jing大吃一惊G chong大虫E chu打出I da大大F嗒嗒G da'xiao'xiao大大小小H da'yue'dui*达达乐队D dang搭档H dao达到F大道I大刀I dao'li大道理K de大的A打得G di*大地E打的I大堤J dian大殿H大典H dian'hua打电话F du大都H du'he大渡河I duan打断I dui大队N duo大多D duo'shu大多数E duo'shu'ren大多数人H er'duo'tu'tu*大耳朵图图D fa大发J打发J fang大方G fen大分N feng大风H feng'che*大风车D feng'chui*大风吹D fu大副G答复H大幅H大夫I gai大概E ge大哥I ge'ming大革命L gong大公I大功J打工N gong'ji*大公鸡D gu大鼓I打鼓J gui'mo大规模M gun打滚I guo大国K hai*大海D hao大号H大好J打好K he大河J hong大红H hua打滑N huang大黄I hui大会E huo大伙G大火G ji打击G jia大家B打架I jia'dou大家都E jia'yi'qi大家一起M jian搭建M jiang大将J jiao大叫G jie大街F大姐I jin打进K ju大局N kai打开D ke'shui打瞌睡J kou大口I la'beng'ba*达拉崩吧D le打了F lei打雷F li大利D大理I大力I li'shi大理石J lian大连M liang大量D lie打猎G lou大楼F lu大陆H大路I luan打乱J mang大忙J men大门E meng'xiang'jia*大梦想家D mi大米H mo大漠J打磨K mu'zhi大拇指G nao大脑H nao'pi'ceng大脑皮层N niang大娘I pan大盘F pao大炮I pei搭配H pi大批J pian大片G po打破G qi大气G qi'ya大气压J qiao大桥I qing大青H qiu打球F rao打扰F ren大人F sai大赛M sao打扫E sheng大声D大圣M sheng'gui'lai*大圣归来D shi大事G大师H大使K shu大树F大叔G大数K shui大水H si打死H suan打算E ta'bu大踏步I tang大堂J ti大体J答题L tian'peng*大天蓬D ting大厅H打听I tong打通K tou'er'zi'xiao'tou'ba'ba*大头儿子小头爸爸D tui大腿K wang大王G wo大我N xi'yang大西洋H xia打下I xiang大象E打响H xiao大小D大笑E xie大写L xing大型J大兴M xing'an'ling大兴安岭M xiong'mao大熊猫G xue大学E大雪F xue'sheng大学生I yan大雁G yang大洋K yao'da'bai大摇大摆J yi大衣F大意H大一H yi'miao打疫苗F yin打印K ying答应E yu大雨G*大鱼G大于H打鱼J yuan大圆G大院I yue大约D yue'zai'dong'ji*大约在冬季D zai搭载N zao打造J zhan大战G zhang打仗J zhao'hu打招呼H zhe打着F打折F zhen打针F zhi大致I zhong打中I zhou大洲L zhuang*大壮D zi大字I zi'ran大自然F zong大宗M zuo大作K
dai 代8带9待B袋B戴B大C呆E贷E黛F傣G逮G歹H岱H怠H殆H呔I迨I骀I玳I埭I绐I甙T biao代表E biao'da'hui代表大会H biao'xing代表性K ci代词E dao带到H dong带动L gei带给I hui带回I jia代价I lai带来D li代理I li'ren代理人J ling带领H ma代码F pei'ni*戴佩妮D ren待人K san带伞F shang带上G戴上I shu代数J shu'shi代数式J ti代替G tou带头H wei戴维H xie代谢L yan代言M you带有F yu待遇K zhe带着D戴着E zi袋子H zou带走H zu傣族H
dan 单8但9担B弹B蛋C淡C胆D诞D丹E旦E耽F氮G郸G掸H眈H殚H疸I聃I萏I啖I惮I赕I箪I澹I儋I瘅J bai蛋白H bai'zhi蛋白质I bao担保M bo单薄J che*单车K chun单纯L ci单词E cong但从K dan淡淡H单单J dang担当I diao单调I du单独H gao蛋糕E ge耽搁I hong淡红J jia单价J jue旦角J liang胆量J lie单列K lv淡绿I qu*单曲D que但却N ren担任F reng但仍J sheng诞生J shi但是B shi'ta但是他I shi'wo但是我G shu单数H shui淡水L ta但他F但她I但它I wei单位E wo但我E wu耽误K xin担心D ye但也J yi单一J you担忧K yuan单元E yuan'ren'chang'jiu*但愿人长久D zai但在H zhe但这H zhuang'nong'mo淡妆浓抹N zi胆子H单子K
dang 当8党B荡C挡D档E铛G裆H凼I砀I宕I菪I谠I ai'yi'cheng'wang'shi*当爱已成往事D an档案K chang当场J cheng当成G chu当初K dang当当I de党的F de'jian'she党的建设M de'ling'dao党的领导J di当地E er当儿I feng挡风I ji当即I jia当家K jia'zuo'zhu当家作主L jian党建L jin当今N ju当局J ju'zhe'mi当局者迷N kong当空J mian当面K ni*当你H ni'lao'le*当你老了D nian当年G ran当然D ri当日K shi当时E党史M当事N ta当他H tian当天I wei党委L wo当我E wo'men当我们H xia当下K xin当心F xuan当选M ye当夜J yuan党员G zhi当之K zhong当中H当众J zhu挡住F zu'zhi党组织J zuo当作F当做J
dao 到5道7倒A导A刀C岛C稻E蹈E盗E祷F悼G叨G捣G氘I焘I纛I忉I刂T bie道别J bu倒不H cha刀叉G chang到场K chu到处E da到达F dai*倒带D dan导弹N de道德F di到底F du导读K gua倒挂I guo'lai倒过来J hang导航F hui到会G ji'shi倒计时F jia到家E jian'ru'meng*刀剑如梦D jiang'xing*盗将行D ju道具I la'ji倒垃圾K lai到来G lang*刀郎D le到了9 li道理F lu道路E mei倒霉H qi到期J qian道歉J ru倒入M shang岛上G shi导师H倒是H道士J shi'hou到时候H shu*倒数I shu'ri倒数日F ta倒塌K ti导体I tou到头I wei到位M xia倒下F xiang导向M*稻香M yan导演K ying倒影G倒映I you导游H yu岛屿I导语L zai倒在H zai'di倒在地I zai'di'shang倒在地上J zhang道长L zhe'li到这里F zhi导致I zi稻子I zui'hou到最后J
de 的1得6地7德B锝I bu'dao得不到H chu得出G dao得到C得道M dao'duo'zhu得道多助N duo得多E fen得分I guo德国F hao得好E hen得很C hen'hao得很好F le得了D li得力J qi得起G shu得数I tai得太F ti得体J tian得天K yi得意G得以I yi'yang'yang得意扬扬J yu德语I zhi得知G zhu得住L zui得罪I
dei 得B
deng 等8登9灯A凳F邓F瞪F蹬G戥I噔I嶝I磴I镫I簦T dai等待F dao等到G deng等等G di等地J fen等分L guang灯光G hao等号K hou等候H huo灯火H ji等级I jiang等奖L jie灯节J li'jun*邓丽君D liang等量K long灯笼F lu登录E登陆J ni'xia'ke*等你下课D pao灯泡F ren等人J shan登山G shang登上G tai登台G tong等同L wen'ti等问题K xiao'ping邓小平I yi'xia等一下I yu等于D zhe等着E zi凳子I zi'qi*邓紫棋D
di 地6第6底A低B弟B敌B滴C帝C的C递D迪D抵E蒂E笛F堤F涤F嘀G狄G谛H邸H翟H嫡H缔H棣H氐H砥I诋I荻I籴I柢I娣I睇I碲I骶I镝I羝J觌J ba第八I ban地板F bao地堡I地保J bian地边J底边M biao地表J地标K bu底部I ceng底层J chan地产I chu低处I地处M da滴答G嘀嗒I抵达K dang抵挡N dao地道E dao'zhan地道战I di弟弟B低地H滴滴K dian地点F dong地洞I地动J duan地段K er第二C er'ci第二次G er'ge第二个H er'tian第二天E er'ye滴耳液F fang地方A gei递给I guo帝国G ji滴剂F jia'ao'te'man*迪迦奥特曼D jiao底角K jiu第九I kan'zhe地看着G kang抵抗I kuai地块N lei地雷J li地理F地利H liu第六G mian地面E pan地盘J qi第七I qiao地壳M qiao'yun'dong地壳运动N qiu地球C qiu'shang地球上F qiu'yi地球仪M qu地区D que的确F ren敌人B san第三D san'ge第三个H san'ren第三人M san'shi'ba'nian'xia'zhi*第三十八年夏至D shang地上B shao低烧F sheng低声H shi第十E地势J shu底数K shuo地说C si第四G tan地毯G低碳L tie地铁F tie'zhan地铁站F tou低头F tu地图E wei地位F wen低温M wu第五G xia底下E地下F低下G xian底线L xin地心K xing地形H ya低压N抵押N yan'ye滴眼液F yi第一B yi'bai第一百J yi'bu第一步K第一部L yi'ci第一次F yi'ge第一个F yi'jie第一节J yi'ming第一名J yi'pi第一批J yi'tian*第一天G yi'wei第一位H yu低于H地域K抵御K yun底蕴K zhen地震G zhi地址E地质I抵制N zhong地中J zhong'hai地中海K zi底子J弟子K zi'gui*弟子规D zi'qu*笛子曲D
dian 点6电8店B典C殿C淀F甸F奠F垫F颠F癫G巅G癜G踮H碘H掂H滇H玷H佃H惦H坫I钿I靛I簟I阽I ban点半J chi电池F ci电磁I ci'gan'ying电磁感应L dao颠倒K deng电灯F deng'pao电灯泡I di点滴J dian'tou点点头H ding奠定K dong电动H dong'che电动车F duo点多K er点儿B fan典范K fan'guo电饭锅F fen淀粉J feng'shan电风扇M fu碘伏F gong'lv电功率N he电荷J hua电话C hua'hao'ma电话号码H ji点击H奠基K jia店家J jing电竞N lan电缆N le点了I le'dian'tou点了点头I li典礼G店里G电力H liang点亮M liu电流G lu电路G nao电脑B neng电能H neng'biao电能表L nong佃农N pu店铺I qi电器J ran点燃H shang电商K shi电视B shi'ji电视机G shi'ju'zhu'ti'qu*电视剧主题曲D shi'tai电视台I shu点数I tai电台I ti电梯G tou点头F wai'mai点外卖F wang电网K xian电线I癫痫M xin电信M xing典型H ya电压H ya'biao电压表L ying电影D ying'yuan电影院F ying'yuan'sheng*电影原声D yu'si*典狱司D yuan电源K zan点赞L zhao点着I zhong点钟E zhu店主K zhui点缀I zi电子E zi'yin'yue*电子音乐D zi'you'jian电子邮件G zi'you'xi电子游戏I zu电阻H zuo点左H
diao 掉A调B钓E吊E雕E叼G貂H凋H刁H碉I铫I鲷I铞J cha调查F dong调动L du调度K huan调换J ke雕刻I le掉了F luo掉落I shan吊扇I su雕塑K tou掉头H xiang雕像I yan调研M yu钓鱼F yu'gan钓鱼竿N
die 爹D跌E叠E蝶E碟F迭G谍H垤I堞I耋I喋I嗲I牒I蹀I鲽I瓞I揲T dao跌倒H jia叠加K le跌了F luo跌落I
ding 定7顶A丁C订D盯E叮E钉E鼎G仃H玎I疔I酊I啶I铤I腚I碇I锭I耵I bu顶部J dan订单G dang叮当I*丁当J dian定点K du定都K duan顶端G hua'lun定滑轮L ji顶级N jia定价K jian顶尖K jiao顶角J ju定居H le定了G ling丁零H lv定律I qi定期I shang顶上E shi定时I tian'li'di顶天立地J wei定位J xiang丁香F定向J xiang'hua丁香花J yi定义H zhe盯着F zhi定制M zhu叮嘱J钉住J zi'xing丁字形I
diu 丢D铥J le丢了F shi丢失G shou'juan*丢手绢D
dong 动6东9懂A洞B冬B冻D咚E董E栋G鸫G侗I垌I峒I氡I胨I恫I胴I硐I岽I ao冬奥L bei东北F bu东部H cha洞察K che动车F ci动词9 de懂得G fang东方G fang'hong*东方红D feng东风J feng'po*东风破D gong动工K guan东莞M hai东海G hua动画F hua'pian动画片F ji动机H冬季I jie冻结J jing动静H东京K kou洞口G le懂了F li洞里E动力I li'huo'che*动力火车D mai动脉I man动漫N man'ge'qu*动漫歌曲D nan东南G nan'ya东南亚I neng动能J ni*懂你D ren动人G shi董事K懂事K shou动手H si冻死H tai动态J tian冬天D wen'hua*董文华D wu动物B wu'shi'jie*动物世界D wu'yuan动物园F xi东西A xi'nan'bei东西南北K xiao'jie*董小姐D ya东亚J yao动摇I zuo动作F
dou 都7豆B斗B抖D逗E兜F蚪F陡F痘G窦H蔸I篼I bei都被G bu都不C fu豆腐F hen都很F jia豆荚G jiang豆浆F都将K jiao豆角J jing'tong*窦靖童D mei都没E neng都能G shi都是B shuo都说F wei*窦唯D xiang都想I yao都要D yin*抖音D yin're'ge*抖音热歌D you都有D zai都在D zheng斗争G
du 读8度8独B都B肚D毒D督D渡D杜E堵E镀F嘟G赌G妒G睹G犊H笃H椟I牍I渎I碡I黩I髑I蠹I芏I cha督查N che堵车F cheng都城J cu督促K dao督导N dong读懂C du都督I gei读给H guo度过F hou'gan读后感K hui都会F jia度假G独家N jiao独角H jiao'xi*独角戏D juan杜鹃G la毒辣I li独立E liang度量M lun'che独轮车K pi肚皮H qi毒气I qing*渡情D se堵塞J shi都市J shu读书D度数I读数J shu'lang*读书郎D te独特G xing毒性M yi独一K yin读音G you独有J zhan独占K zhe读者H zi肚子E独自F zi'teng肚子疼F
duan 段9断A短A端B锻E缎G椴I煅I簖I ban短板M chu短处K duan短短J ku短裤H lian锻炼E luo段落I pian'xiao'shuo短篇小说I qi短期L shi'pin短视频M wa短袜H wu端午H wu'jie端午节F xin短信F yu短语K zan短暂L zheng端正K
dui 对7队A堆C兑G怼H碓I镦I憝T bi对比H bu'dui对不对F bu'qi对不起B chang*对唱D chen对称F chen'zhou对称轴I ci对此I da对打J对答N dai对待H diao对调M fang对方E fu对付I guo对过I hai'zi对孩子J hua对话G ji堆积J jiao对角G jiao'xian对角线H jie对接M li对立J man堆满G mian对面E ni对你H qi对齐H对其J ren'ti对人体M shou对手H ta对他F对她G ta'men对他们H wai对外I wei'lai对未来I wo对我E wo'lai'shuo对我来说I wo'men对我们J wo'shuo对我说G wu队伍E xian兑现K xiang对象F yi'xian'an'ji'fen对乙酰氨基酚F ying对应F you队友I yu对于E yuan队员G zhang队长G zhao对照J zhe对着E对折I zhen对阵K zhong'guo对中国K zi'ji对自己F
dun 顿C敦D吨E蹲E盾F墩F钝F炖G沌G盹H遁H囤H砘I趸I礅I fan顿饭H hao顿好H jiao钝角J shi顿时H zai蹲在G zhe蹲着G
duo 多6朵B躲D夺D哆G惰G跺G踱H剁H垛H堕H舵H咄H铎H掇I柁I哚I裰I缍T ban多半K bi躲避H cai多彩H cang躲藏J chi多吃H ci多次G da多大F de夺得K di多地I duo多多G ge多个G jia多家M jiu多久F la*朵拉D lao'duo'de多劳多得N le多了D me多么D ming多名H nian多年E nian'lai多年来I nian'qian多年前I qu夺取I ren多人E shao多少B shao'qian多少钱H shu多数E wan多万H yang多样H yang'xing多样性J yuan多远F yuan'dou'yao'zai'yi'qi*多远都要在一起D zai躲在H zhong多种F多重M
e 饿D鹅D额D恶D俄D厄F娥G遏G峨G蛾G鄂G愕H鳄H扼H呃H萼H噩H讹H腭I轭I颚I垩I莪I屙I婀I阏I谔I锇I鹗I锷I苊I guo俄国J lang'chuan'shuo*饿狼传说D le饿了F luo'si俄罗斯G tou额头I wai额外J xin恶心K yi恶意K zhi遏制M
ei 诶T
en 恩C嗯F摁I蒽I
er 儿7二8而8尔A耳B饵G洱H贰H迩I珥I鸸I铒I佴I鲕J bai二百H bian耳边H bu而不F cheng而成I chu而出K ci二次F ci'neng'yuan二次能源N duo耳朵D fei而非L fen二分K ge*儿歌D ge'da'quan*儿歌大全D hu'qu*二胡曲D huan耳环G ji耳机F二级K jia'shuang'gua二甲双胍F lai而来H lou二楼I nv儿女J qi二期N qie而且C qu而去I quan'ying'yue*二泉映月D san二三G shi二十C而是E二是J shi'nian二十年H shi'si二十四J shou二手L shou'mei'gui*二手玫瑰D si尔斯G sui二岁G tong儿童D tong'ge'qu*儿童歌曲D tong'jie儿童节F wei二维N yan而言I yang'hua二氧化H yang'hua'meng二氧化锰L yang'hua'tan二氧化碳H yi而已H you而又G yue二月E zai而在H zhan二战L zhe而这I二者I zi儿子D二字M
fa 法7发7罚C乏E伐F阀G筏G砝H珐I垡I an法案I bao法宝K biao发表G bing发病M bu发布F cai发财K chan发颤K chou发愁I chu发出D da发达I da'guo'jia发达国家K da'shui发大水I dian'ji发电机L ding法定K dong发动G dong'ji发动机I dou发抖G fang发放K feng发疯I gai发改N guan法官F guang发光F gui法规I guo法国E hui发挥G hui'zuo'yong发挥作用J jiao发酵M jue发觉H kuan罚款K la'di法拉第N lan法兰K leng发愣I li发力N liang发亮H ling法令L lv法律D lv'gui'ding法律规定J ming发明E ming'jia发明家N pi'qi发脾气I piao发票N qi发起G re发热H ren法人N ru'xue*发如雪D san发散N shao发烧F she发射F she'tai发射台N sheng发生C发声J shi发誓H法师L song发送G ting法庭K wen发问I xian发现B xian'zi'ji发现自己I xiao发笑I xue法学K ya发芽G ya'lv发芽率N yan发言H yin发音H yu发育F法语I yuan法院G发源J ze法则L zhan发展D zhan'ge'ju发展格局L zhan'li'nian发展理念K zhan'zhong发展中K zhi法治G法制K zuo发作H
fan 饭A反A翻C烦D范D犯D番D繁D泛D凡D返E帆E贩G梵G藩H樊H矾H钒I畈I蕃I燔I幡I蘩I蹯J bo反驳J cai饭菜H chang*翻唱D chi饭吃G dian饭店F dui反对F dui'piao反对票I er反而G fu反复G guo'lai反过来M hou饭后F hua繁华M huan返还M hui返回D huo饭或H kai翻开I kang反抗J kui反馈L mao繁茂J qi泛起G qian饭前F qie番茄F ren'ge*凡人歌D rong繁荣J shan'yue'ling翻山越岭J she反射G she'jiao反射角M shen翻身H shi凡是I si反思K tan反弹N ti'zi繁体字J wei范围F wei'nei范围内I wei'qi*范玮琪D xiao'xuan*范晓萱D xing繁星I yi翻译I yi'chen*范逸臣D ying反应F反映G zao烦躁M zheng反正I zhi繁殖H zui犯罪F
fang 方6放8房9防B芳C访D仿D妨F坊F纺F肪F枋H舫H钫I鲂I邡I匚T ai妨碍G an方案H bian方便F cai方才K cha方差I chan房产M cheng方程F chu放出I da放大H da'jing放大镜J da'tong*方大同D dai房贷N dao放到G dong'de'mao*房东的猫D fa方法C fan防范K fu仿佛E hao'wen*方皓玟D hu防护L huan放缓M huo防火N jia放假F房价N jian房间C jian'li房间里I jin放进G kai放开I ke方可K kong防空K防控L kuan放宽K man放慢G mian方面C qi放弃F ru放入I shai防晒J she放射I shi方式D shou防守K shui防水N song放松H tan访谈M wei方位I wen访问G wu房屋G xia放下F xiang方向C xiang'pan方向盘H xin放心F xing方形E xue放学B yi防疫N ying放映J yu防御I yuan方圆K yuan'ji'li*方圆几里D zai放在C zheng方正H zhi防止H放置H纺织I防治M zi房子C
fei 飞9非9费B肥C废D啡D肺E菲E沸E吠F翡G妃G匪G斐H扉H霏H诽H芾I痱I狒I蜚I淝I悱I绯I腓I榧I鲱I镄J篚J ben飞奔J chang非常A chang'hao非常好I chang'xi'huan非常喜欢H chang'zhong'yao非常重要H chuan飞船G cui翡翠K de'geng'gao*飞得更高D dong'mai肺动脉M e飞蛾J er'yue'tuan*飞儿乐团D fa非法M fan非凡K hua废话K huo'liang肺活量L ji飞机D jie'he肺结核L jing'mai肺静脉L jing'ti非晶体N jiu废旧J liao肥料J lun'hai*飞轮海D niao'he'chan*飞鸟和蝉D pao飞跑J肺泡M qi废弃J shui废水L teng沸腾H wei飞卫G wu废物G飞舞G xiang飞翔H xing飞行D xing'yuan飞行员G yan肺炎M yang飞扬K yao非要K yong费用I yu'qing*费玉清D zao肥皂F zao'pao肥皂泡G zhou非洲F
fen 分5份A粉C奋C纷D芬E吩E愤F氛F焚G粪H坟H酚H汾H忿H偾I棼I鼢I鲼I瀵J bei分贝M bi粉笔H bian分辨H bie分别E bie'wei分别为L bu分布F cheng分成F ci分词E dan分担J de分得K di分地J dou奋斗H duan分段M e份额L fa分发H fen纷纷G fu吩咐F gei分给G gong分工I gong'he'zuo分工合作M gu'sui'shen粉骨碎身M guan分管K jie分解H分界J jie'xian分界线M kai分开F lan芬兰K lei分类F li分离G奋力I分立M liang分量H lie分裂G liu分馏M mi分泌I分米I mian分娩K ming分明H mo粉末K mu分母F nei分内M nu愤怒H pai分派J pei分配G pei'lv分配律K qi分歧M qing分清F san分散I se粉色I se'hai'yang*粉色海洋D shao焚烧M shi分式I shou分手K shou'kuai'le*分手快乐D shu分数F shu'xian分数线M shua粉刷H shua'jiang*粉刷匠D shuo分说M si粉丝M sui粉碎I wai分外I wei分为H氛围K xi分析F xiang分享F zhan奋战K zhi分之D分枝K zhong分钟D zi分子E zu分组J
feng 风8封C缝C丰C峰C蜂C凤D锋D疯E逢E枫E奉E讽F冯G烽G沣I砜I俸I葑I酆I唪J bao风暴I bi封闭L bo风波L bu缝补I cai风采K che风车K chui风吹E ci讽刺I fu丰富F ge风格H guang风光G hu风呼H hua风化I hua'zheng'mao风华正茂M huang凤凰G huang'chuan'qi*凤凰传奇D huang'hua'kai'de'lu'kou*凤凰花开的路口D hui峰会N ji'xu'chui*风继续吹D jian封建I jian'she'hui封建社会L jing风景F kuang疯狂H kuang'shi'jie*疯狂世界D lei风雷M li锋利G风力K man丰满I mao风貌K mi蜂蜜H neng风能M ping'lang'jing风平浪静J qing风情N ren'ji缝纫机H sha风沙M shan风扇F shou丰收I shu枫树G shui风水N shuo丰硕K su风俗H suo封锁I tian丰田N wei风味K wo蜂窝H xi缝隙I xian风险H奉献I xiang风向G xiang'biao风向标M xin封信F xue风雪I ye枫叶J yu风雨E yu'bu'tou风雨不透J yu'wu'zu*风雨无阻D zheng风筝D zhi缝制J zi风姿I
fo  jiao佛教M shan佛山M
fou 否A缶G ding否定G ren否认K ze否则H
fu 服9福C复C父C夫C付C副C符C负C富C府C幅C浮C佛C附C妇D扶D覆D傅D伏D腐E肤E俯E弗E抚E赋E蝠E咐E拂E辅E赴F腹F孵F甫F辐G斧G芙G缚G敷G袱G俘G阜G氟H孚H匐H腑H釜H凫H拊H讣H呋I怫I苻I绂I驸I茯I罘I郛I祓I莩I蚨I麸I菔I桴I趺I涪I跗I蜉I稃I鲋I滏I馥I赙I蝮I幞I黻I黼I绋I艴J阝T砩T鳆T bai腐败N ben副本K bi复辟L bu腹部J cha复查K chi扶持K chu付出J ci副词B cong服从H dan负担H dao辅导F di福地I du幅度J fei付费I fu夫妇I gai覆盖F gong复工M han富含M hao符号G he符合G附和L复合N复核N he'tiao'jian符合条件M hua幅画F孵化M huo复活H huo'jie复活节I jia附加M jian附件K福建K jin附近E kua*浮夸D kuan付款I li福利L mo抚摸H覆没N mu父母D neng赋能N nv妇女F qi夫妻H qiang富强K qin*父亲B qin'jie父亲节F qin'xie'de'san'wen'shi*父亲写的散文诗D rao富饶H ren夫人F shi腐蚀M服饰N shi'shan'xia*富士山下D shu复数H负数H附属K tou斧头I wu服务D wu'qi服务器F wu'yuan服务员H xi复习F xian浮现I xing复兴J yan复眼G yao服药K yin复印I yong服用L you富有H yu富裕G赋予N yue赴约M za复杂G zai伏在H ze负责E ze'ren负责任H负责人J zhai负债M zhi复制J福祉K zhi'zhi腐殖质N zhou福州M zhu辅助J zhu'xi副主席I zhuang服装G zi父子H zong副总L
ga 嘎E尜F尬F伽G尕H旮I呷I噶I钆I ga嘎嘎H
gai 该9改9盖B概B溉G钙G丐H垓I陔I赅I戤J bian改变D cheng改成H改称M dong改动M ge改革G ge'kai'fang改革开放K jin改进G kuo概括I liang改良J lv概率G pian钙片F qi改期N shan改善H wei改为I xiang该项K zen该怎F zen'me该怎么F zen'me'ban该怎么办G zheng改正I zi盖子J
gan 感9干9赶B敢B杆C甘E竿E肝F尴F橄G秆G赣G柑H旰I坩I苷I矸I泔I绀I酐I疳I淦I澉I擀I bei*干杯D bu干部H cao干草H cheng杆秤L chu感触J cui干脆J dao感到C赶到I dong感动G en感恩I en'de'xin*感恩的心D en'jie感恩节I ga尴尬I gan'jing'jing干干净净G guan感官J guo干果I han干旱H huo干活F ji感激G jin赶紧E jing干净E jue感觉D jue'dao感觉到G jue'zi'ji感觉自己J jun杆菌L kuai赶快F lai赶来H lan橄榄I lao干酪G liang干粮I lv赶驴J ma干吗I mang赶忙H mao感冒F mao'ling感冒灵F mao'yao感冒药F pao赶跑J ping*甘萍D qing感情F ran感染I rao干扰M ren感人K shang赶上H she干涉K shen'me干什么F shi干事M shou感受F shou'dao感受到I tan感叹H wen'lu'zai'he'fang*敢问路在何方D xian干线K xie感谢E xing'qu感兴趣G ying感应K yu敢于H zang肝脏I zao干燥G zhe赶着H
gang 刚B钢C港C冈D缸E岗E纲F杠F肛H罡H戆I筻J ao港澳K ban钢板J bi钢笔F cai刚才F gan杠杆J gang刚刚F gang'hao*刚刚好D hao刚好I kai'shi刚开始G kou港口L li缸里G qin钢琴E qin'qu*钢琴曲D tai'ge'shou*港台歌手D tie钢铁H wan港湾K wei岗位H zhen钢针J zi冈子G
gao 高7告9糕C稿D搞E膏G羔H皋H镐H杲I篙I郜I睾I诰I锆I缟I槔I槁I藁I ao高傲H bai'qi'qiu*告白气球D bie告别G ceng高层N chu高处I da高大F高达N de高的C deng高等I di高地G高低I du高度G duan高端M er高尔H er'fu高尔夫H er'fu'qiu高尔夫球I feng高峰J gao'xing'xing高高兴兴J gui高贵K ji高级H jia高价K kao高考F kong高空I lou高楼J nian'ji高年级J qiang高强J qing高清N shan高山F shan'liu'shui*高山流水D shao高烧F shou高手K su告诉B高速F su'da'jia告诉大家H su'gong'lu高速公路I su'ni告诉你G su'ta告诉他G su'wo告诉我D su'wo'men告诉我们G tie高铁F wei高位L wen高温I wu'ren*告五人D xiao高效K高校M xin'ji'shu高新技术J xing高兴B xiong高雄K ya高压L yang羔羊J yu高于I yuan高原H zhang高涨K zhi告知J zhong高中F
ge 个4歌A哥C各C格C隔C革C葛D胳D割E咯E搁E阁E鸽F骼F疙G戈G铬H仡H圪I纥I虼I鬲I硌I舸I嗝I膈I镉I哿J袼J塥J搿T ban搁板J bi隔壁F bi'lao'fan*隔壁老樊D bie个别K bo胳膊E bo'zhou胳膊肘H chang歌唱G chang'zu'guo*歌唱祖国D cheng'shi个城市J chu各处I ci歌词I da疙瘩H各大N dan*歌单D di各地F duo个多G er个儿G fang各方L ge哥哥B个个E各个G咯咯H ge'fang'mian各个方面J gu个股N guo各国I guo'jia个国家G ji各级I jie各界M ju歌剧G格局I割据L lan格兰F lei格雷F各类K li隔离I lin格林G lun格伦H哥伦H lun'bi'ya哥伦比亚I ming革命E qian*搁浅D qu*歌曲F ren个人A各人I ren'xin'xi个人信息K se各色H sheng歌声G sheng'yu'wei'xiao*歌声与微笑D shi格式G各式H shi'ge'yang各式各样H shou*歌手H ti个体G ti'jing'ji个体经济L tou个头J wai格外F wei个位H各位I wu歌舞I wu'zhi'zhi格物致知M xiang各项I xiao个小B xiao'shi个小时F xing个性G yang各样F yi各异H yin隔音K you各有G yue个月C zai搁在H zhe隔着I zhi咯吱G zhong各种D个中I zhong'ge'yang各种各样H zi个子F各自G鸽子G
gei 给8 bie'ren给别人J chu给出I da'jia给大家H ding给定K hai'zi给孩子H le给了E le'wo给了我H ni给你D ni'gei'wo*给你给我D ni'men给你们H nin给您H ren给人F ta给他D给她E ta'men给他们H wo给我B wo'men给我们E wo'yi'shou'ge'de'shi'jian*给我一首歌的时间D zi'ji给自己H
gen 跟9根A亘I艮I哏I茛I ben根本E ben'bu根本不I ben'mei'you根本没有K fu跟父H ju根据E ju'di根据地I ni跟你I niu跟牛G sui跟随H ta跟他G tou跟头I wo跟我F wo'shuo跟我说J zhe跟着C zong跟踪J
geng 更8耕E耿G羹G梗G庚H埂H哽I绠I赓I鲠I da更大H di耕地J更低K duo更多D duo'xin'xi更多信息I gao更高G hao更好F hao'di更好地I huan更换K jia更加F kuai更快G neng更能J qiang更强K rong'yi更容易J shi更是H shi'he更适合M wei更为M xin更新F yao更要K you更有G zhong耕种I
gong 工8公8共9功9供B宫C攻C弓E拱F贡F躬F恭F巩G龚H蚣H汞H肱I珙I觥I廾T an'ji'guan公安机关J bu公布I chan'dang共产党F chan'dang'yuan共产党员H chan'zhu'yi共产主义K chang工厂G cheng工程E cheng'shi工程师F da攻打J di工地H dian宫殿G e公鹅H fu功夫G工夫I gao公告H gong公共D公公F gong'ce'suo公共厕所H gong'chang'suo公共场所J gong'fu'wu公共服务I gong'jiao'tong公共交通J gong'qi'che公共汽车F gong'shi'ye公共事业I gong'zhi'xu公共秩序M gu巩固J he'guo共和国F hui工会H ji公鸡E攻击H供给H公积M共计N jian共建J jiang工匠K jiao公交F jiao'che公交车F jiao'zhan公交站F jin公斤I jing恭敬J ju工具D kai公开F ke功课G攻克K lao功劳K li公里G lin'na*龚琳娜D lu公路H lv功率J lve攻略N min公民F neng功能G ping公平F qing公顷H qing'tuan'tuan'ge*共青团团歌D ren工人E公认K she公社K sheng共生I shi公式I共识M公示N shui供水N si公司D tong共同F tong'fa'zhan共同发展M tong'fu'yu共同富裕M tong'ti共同体K wei工委M wu公务K xi恭喜F xi'fa'cai*恭喜发财D xi'gong'xi*恭喜恭喜D xian贡献H共线N xiang共享I xiao功效M xing共性L xu工序K yang供养K ye工业F ye'hua工业化L yi工艺I公益K ying供应F共赢M yong公用I共用L you共有G you'zhi公有制J yu公寓I yuan公园B yuan'qian公元前I yue公约K zhan攻占N zheng公正G zhong公众H zhu公主F zhuan公转J zi工资J公子N zuo工作A zuo'ren'yuan工作人员G zuo'ri工作日F zuo'zhe工作者H
gou 狗A够B构B购C沟D钩E勾F苟G枸G垢H佝H诟H岣I篝I彀I缑I媾I觏I鞲I笱J遘J cheng构成E fang购房M fei狗吠H gu'ding'li勾股定理K jian构建J jie勾结M li沟里H mai购买G tong沟通H wei'cao狗尾草I wu购物E wu'zhong'xin购物中心G xiong狗熊F zao构造I zi钩子I
gu 故A古A顾B姑B骨C鼓C固C股C谷D估D咕D孤D雇E呱E菇E辜G汩G箍H沽H钴H鸪H鹄H蛊H诂I轱I牯I罟I菰I梏I蛄I崮I酤I觚I毂I锢I痼I鹘I鲴I臌I瞽I牿J嘏J cheng古城L dai古代E dan孤单G dan'bei'ban'qiu*孤单北半球D dian古典G dian'yin'yue古典音乐G die姑爹G ding固定G dong咕咚G股东K du孤独G duo骨朵J fen股份K feng*古风D fu姑父F ge骨骼I ge'ji骨骼肌L gong故宫G gu姑姑F咕咕G呱呱G汩汩J guai古怪I ji估计G jia骨架L股价N jin古今M ju'ji*古巨基D ke顾客D lao古老F li鼓励G孤立M liang估量H lou*鼓楼D lu骨碌J lv顾虑K niang姑娘D piao股票F qi骨气J quan股权K ren古人G shen*孤身D shi故事B股市F shi'shu故事书F suan估算H ti固体I tou骨头I wen顾问M wu鼓舞I xiang*故乡E xing'lei*孤星泪D yi故意H yong'zhe*孤勇者D yuan雇员F古猿M zhang鼓掌G故障L zhe骨折I zhen古镇J zheng'qu*古筝曲D zhi估值N
gua 挂B瓜C刮E寡F褂G卦G诖I剐I胍I栝I聒I鸹I feng刮风F fu寡妇H hao挂号N jia瓜架J teng瓜藤J zai挂在D zhe挂着G
guai 怪C拐F乖F掴I jiao拐角J shi怪石J wu怪物I
guan 关8管9观A官B馆B惯D罐D冠D贯E灌E莞G棺H盥H倌H掼I涫I鹳I鳏I ai关爱G bi关闭F bing官兵K ce观测J cha观察E chao观潮I che贯彻J chuan贯穿J dao管道K deng关灯F dian观点G diao关掉F fang官方H gai灌溉I guang观光I huai关怀I jian关键G jie关节I jin关紧H jun冠军I kan观看G kong管控N kou关口K li管理E惯例I li'yuan管理员H lian关联I men关门J mo观摩K mu灌木G shang关上F观赏H shen官绅H shu'yi*关淑怡D shui关税K si官司I tou罐头I wang官网M xi关系C xi'shi盥洗室J xia管辖I xin关心F yin观音K ying观影K yu关于D关羽K yuan官员G zhong观众E zhu关注G
guang 光8广B逛F犷I胱I咣I桄I bo广播G bo'dian'tai广播电台I cai光彩H chang广场E chang'wu*广场舞D da广大J dao'xian'wei光导纤维N de'fang'xiang*光的方向D dong广东L fan广泛H fan'ying'yong广泛应用I fu光伏M gao广告F han'gong*广寒宫D he'zuo'yong光合作用J hua光滑G huan光环M hui光辉J hui'sui'yue*光辉岁月D kuo广阔G liang*光亮D*光良D mang光芒G ming光明F neng光能N nian'zhi'wai*光年之外D rong光荣I xi广西M xian光线F光纤L xian'tong'xin光纤通信N yin'de'gu'shi*光阴的故事D ying光影K yuan光源J ze光泽K zhao光照G zhou广州F
gui 规A贵A归C鬼D桂D柜E龟E轨E瑰F跪G诡G硅G闺G圭H刿H鲑H癸H晷H庋I妫I匦I皈I刽I炔I桧I傀I鳜I簋I宄I bin贵宾K dao轨道I ding规定E fan规范H ge规格L hua桂花E规划I huan归还I ji*轨迹K jia龟甲H ju规矩G lai归来I lv规律G mo规模H shu归属M ze规则D zhang规章I zhou贵州L zi鬼子F柜子J zu贵族I
gun 滚C棍F丨H辊H衮I绲I磙I鲧I dong滚动I gun滚滚H zi棍子J
guo 过6国6果8锅D裹D郭G蝈G埚I帼I椁I虢I呙I崞J蜾J馘J猓T an国安J bao'te'gong*果宝特攻D chan国产K chang过长J cheng过程E cheng'zhong过程中G da过大G dao过道H de过的D过得I dian过电G ding*郭顶D dong过冬I du国都G过度J duan果断K duo过多I feng*国风D fu'cheng*郭富城D gang过冈F gao过高K hou过后H hui国会K huo*过火D ji国际E ji'he'zuo国际合作M jia国家B jia'an'quan国家安全J jia'ji'guan国家机关J jie过节J jing*郭静D lai过来B le过了B lu锅炉I过路K lv过滤J min国民H过敏M min'dang国民党I min'yao过敏药F nei国内H nian过年F qi国旗H过期N qiao过桥J qing国庆H国情J qing'jie国庆节F qu过去B ran果然F ren国人C ri'zi过日子H shi果实G过时I过世J shou过手I shu果树G果蔬I tou过头E tu国土I wai国外F wang国王H过往I wen过问I wu过午I wu'yuan国务院H xian果馅H ye过夜I ying过硬K you国有I yu过于I国语I yuan果园G zao过早I zhi果汁F zi国资L
ha 哈B蛤H铪I er哈尔G er'bin哈尔滨L ha哈哈F ke哈克H qian哈欠J
hai 还8孩8海8害A嗨E亥G骸G骇H氦H醢I胲I an海岸E ba海拔J bao海报H bian海边F bin海滨H bu还不D bu'gou还不够H chong害虫G dao海岛J海盗K de还得G di*海底F feng海风I gui海龟J hao还好I hui还会F ji'de还记得I jiang还将N jun海军I ke'yi还可以F kuo'tian'kong*海阔天空D lai'a'mu*海来阿木D lang'sheng*海浪声D mei还没C mei'you还没有E mian'bao'bao*海绵宝宝D nan海南J neng还能E pa害怕E shang海上F shen海参I shi还是B shi'hen还是很I shi'yao还是要I shui海水F suan还算J tan海滩G ting还挺J tong孩童K tun海豚F wai海外H wai'shi'chang海外市场J wei还未K xia海峡H xiang还想H xiu害羞G xu'yao还需要L yan海燕I yang海洋E yang'guan海洋馆F yao还要D yo嗨哟G you还有B you'hen'duo还有很多I you'shen'me还有什么I you'yi'ge还有一个I you'yi'xie还有一些I yu海域L yuan海员I zai还在D zai'liu'lang*还在流浪D zhen还真J zi孩子9 zi'men孩子们B zi'qi孩子气I
han 汉B喊B寒B汗E含E韩F函F旱F翰F憾F撼F涵F罕F捍G瀚G焊G酣G悍G邯G憨H晗H邗H鼾I顸I颔I菡I蚶I焓I阚I撖J bao汉堡F bao'bao汉堡包G dao喊道H di旱地N dong寒冬I dong'la'yue寒冬腊月J feng寒风G gai涵盖L geng*韩庚D guo韩国H hong*韩红D jia寒假F jiao喊叫H jie焊接N lei*韩磊D leng寒冷E liang含量I ren*憨人D sha含沙M shi寒食M shu函数D shui汗水J wei捍卫I xian汗腺N yi含义I you含有H yu汉语G yu'ge*韩语歌D zhu汗珠I zi汉字F汉子K zu汉族I
hang 行9航B杭F夯G沆I绗I珩I颃I ban航班F hai航海J kong航空G kong'gang航空港J kong'gong'si航空公司G lie行列K lu航路N qing行情M tian航天F xian航线I xing航行I ye行业G yun航运K zhou杭州I
hao 好6号7毫D豪D浩E耗E郝G昊H皓H蒿H壕H嚎H蚝I濠I嗥I貉I颢I薅I嚆I灏I ba好吧G ba'ba'huai'ba'ba*好爸爸坏爸爸D bu毫不G好不G bu'hao好不好F cheng号称J chi好吃F chu好处F de好的B duo好多E fei耗费K gao'wu'yuan好高骛远H han好汉I han'ge*好汉歌D hao好好F he好喝F huai好坏K ji'ge好几个H jiu好久F好酒J jiu'bu'jian*好久不见D kan好看E le好了C ma好吗D号码G mei'mei'yue'dui*好妹妹乐队D mi毫米J peng'you好朋友F ping好评M qi好奇G ren好人M ren'yi'sheng'ping'an*好人一生平安D ri'zi好日子J rong'yi好容易J sheng毫升K shi好事I shu好书J si好似I ting好听F wan好玩F wu毫无G wu'yi'wen毫无疑问J xian号线N xiang好像C xiao好笑H xiao'xi好消息I xie好些H xin好心J xue好学J yi好意F yi'hui'er好一会儿H you好友I yun好运I zai好在H zhao号召J
he 和6喝B河B合B何B盒C核C荷C贺E呵E褐F禾F赫F鹤G菏G嗬H诃H颌H涸H劾I曷I阂I盍I阖I壑I翮I蚵T a和阿G ai和蔼I bei河北H bi何必I bian河边F bing合并J bu何不G cai喝彩I cha喝茶H核查N chang*合唱H何尝I cheng合成G cheng'xian'wei合成纤维N cheng'xiang'jiao合成橡胶N chu何处J dao河道I dian和殿G dian'zhan核电站M dui核对G fa合法H fa'quan'yi合法权益J fa'tong'yan鹤发童颜N fei合肥K feng和风I fu和服K ge合格J gui合规L hao和好I he呵呵J hua荷花F huo合伙M ji合计I jie和解K jin合金L jiu喝酒J kuang何况J lan荷兰H le喝了H和乐I li合理G合力J liu河流G long合拢G mei和美I miao禾苗G mo核膜K mu和睦J nan河南J neng核能M ni'yi'yang*和你一样D ping和平F qi和气K qin和亲N ri'jun'zai'lai*何日君再来D se褐色G shang和尚I shen河神G sheng和声N shi合适E何时F何事I核实K合时K shu和数L合数L shui河水F喝水F suan核酸K tang荷塘I tang'yue'se*荷塘月色D tao核桃J ti合体M tong合同F tu*河图D wen和文H xie和谐H xin核心9 yan河沿G ye荷叶F yong合用K何用N yue和约I zai何在K zhong何种K zi盒子F合资M zou合奏I zuo合作F
hei 黑9嘿F an黑暗E bai黑白J ban黑板F bao'yue'dui*黑豹乐队D dong黑洞K long'jiang黑龙江K mao'jing'zhang*黑猫警长D se黑色E ya'zi*黑鸭子D ye黑夜H ye'wen'bai'tian*黑夜问白天D yun黑云H
hen 很7痕D狠D恨E bu'de恨不得J bu'neng恨不能J cha很差K da很大D da'cheng'du很大程度G di很低I duo很多B duo'ren很多人G gao很高F gao'xing很高兴H hao很好D hen狠狠G ji痕迹G jiu很久E kai'xin很开心H ke'neng很可能H kuai很快D kuai'jiu很快就F lei很累I leng很冷F man'yi很满意J nan很难F piao'liang很漂亮G qiang很强J re很热F rong'yi很容易F shao很少F shen很深G xi'huan很喜欢H xiang很想G xiao很小G you很有D yuan很远F zhang很长F zhang'shi'jian很长时间G zhong'yao很重要H
heng 横C衡D哼E恒F亨F桁I蘅I da恒大N guan横贯J guo横过I li亨利G liang衡量J mu横木G qi'shu'ba横七竖八J zhou横轴N zuo'biao横坐标I
hong 红9洪D轰E宏E虹E烘F弘F哄F鸿F泓H讧H闳I訇I蕻I薨I荭I黉J bang红榜J bao红包F bu红布J chen'ke'zhan*红尘客栈D deng红灯I dou*红豆K ge*红歌D guan宏观L hai红海N hong红红G hu'shui'lang'da'lang*洪湖水浪打浪D hua红花I jun红军G ling'jin红领巾I lou红楼I lou'meng*红楼梦I lv'deng红绿灯F mao'lan'tu'qi'xia'zhuan*虹猫蓝兔七侠传D mei'gui*红玫瑰D mei'su红霉素F pi红皮M qi红旗G ri*红日J se红色C shui洪水G tang'da'xiao哄堂大笑I tong'tong红彤彤J tou红头F wai红外K wei宏伟H xi'bao红细胞N xia红霞J xing'zhao'wo'qu'zhan'dou*红星照我去战斗D yan红岩L*鸿雁M yang弘扬I zao红枣I zha轰炸K zhao'yuan*红昭愿D
hou 后7候8厚C猴C後D吼E侯E喉E逅I鲎I瘊I骺I篌I堠J糇J bei后背F dai后代I de后的E guo后果G hou厚厚G hui后悔G hui'wu'qi*后会无期D lai*后来C lai'de'wo'men*后来的我们D lai'wo'men*后来我们D long喉咙G mian后面C pai后排N qi后期L tai后台J tian后天F tui后退H xian*后弦D xu后续I yang后仰I yuan后院F zai后再G zhe后者L zi猴子D
hu 湖B虎B护B呼B户C互C胡C乎C忽C狐C葫C蝴D糊D和F壶F弧F瑚F沪F浒G琥G惚G囫G唬H怙I戽I烀I瓠I祜I笏I唿I斛I扈I猢I煳I槲I鹕I滹I醐I觳I冱I岵I轷I鹱J虍T bei湖北K bian湖边H bu互补J die蝴蝶E dong互动M feng'huan'yu呼风唤雨I fu护肤M ge*胡歌D guang湖光N guang'sheng*胡广生D hu乎乎G呼呼G糊糊I huan呼唤H jiao呼叫H lan护栏M le和了H li狐狸E护理K lian互联I lian'wang互联网F lu葫芦D lu'wa*葫芦娃D lun'bei'er'da'cao'yuan*呼伦贝尔大草原D luo'bo胡萝卜F lve忽略K mian湖面H nan湖南M po湖泊J ran忽然C shi护士F忽视I shui湖水F shuo胡说J tong胡同J互通M tu糊涂H wai户外G wei互为I xi呼吸E xi'dao呼吸道K xia*胡夏D xian狐仙F xiang互相D xiao呼啸H xin湖心K xing户型N xu胡须G yan'bin*胡彦斌D ying呼应M zhao护照F zhu互助K zi胡子F
hua 花7话8化8画9华B划B滑B哗D桦F猾G骅I铧I ban花瓣F滑板F bei华北J bi画笔F bing滑冰H cao花草H chen'yu*华晨宇D cheng化成H chuan划船I da'jie花大姐J de化的G duo花朵E fei花费G fen划分J化分N gong化工L gu'duo花骨朵J guo划过I he化合L he'wu化合物M hong花红I hua画画F哗哗H hui花卉K ji滑稽F jia画家G ju话剧M kai花开F kai'wang'you*花开忘忧D la哗啦G le花了F li华丽J luo滑落J mian画面I nan华南M ni花呢I pao花炮J qian花钱F qiao华侨I shan华山M shen'gu'dao'de'jing*化身孤岛的鲸D sheng花生E sheng'dun华盛顿I shi化石G shuo话说G tan化痰F花坛G ti话题H wei华为M wen花纹I xia华夏L xian'zi*花仙子D xiang画像J xin*花心D xing滑行J xue化学E滑雪I xue'fan'ying化学反应L xue'pin化学品I yang花样J yao*花妖D yu话语M yu'jing'dian*华语经典D yu'qun'xing*华语群星D yuan花园C zhou*花粥D zhuang化妆M zuo化作J
huai 坏B怀C淮F徊F槐H踝H an淮安K bao怀抱I chu坏处H jiu'lao'ge*怀旧老歌D le坏了E li怀里G nian怀念I nian'zhan'you*怀念战友D shi坏事H yi怀疑F yun怀孕K zhe怀着J
huan 欢9还A环A换B缓C患D幻D唤D桓F獾F焕G浣H鬟H寰H宦H涣H痪H奂I郇I洹I萑I豢I漶I鲩I圜I缳I逭J锾J擐J bao环保J beng'luan'tiao欢蹦乱跳I bing患病I cheng换成I chong缓冲M ge换个J gei还给I hu欢呼E huan缓缓F jie环节J缓解L jing环境D jing'bao'hu环境保护M jing'zhong环境中J kuai欢快I le欢乐G换了I le'song*欢乐颂D man缓慢H qu换取L rao环绕H xi欢喜H xiang幻想H还乡I xing唤醒J yi'fu换衣服J ying欢迎E yuan还原L zhe患者J
huang 黄A皇D荒D晃D慌E凰E煌F恍F簧G谎G惶G磺H幌H蝗H肓I篁I隍I遑I徨I湟I潢I璜I蟥I鳇I癀J bo*黄渤D di皇帝G荒地J dong晃动I gong皇宫K gua黄瓜F guan皇冠K he黄河G he'da'he'chang*黄河大合唱D hou皇后K huang晃晃G hun黄昏F jia皇家J jia'ju*黄家驹D jin黄金F le黄了H liang荒凉H ling*黄龄D mei'xi*黄梅戏D ni黄泥I pin'yuan*黄品源D qi'shan*黄绮珊D ran'da'wu恍然大悟J se黄色D sha黄沙K shan黄山I shu'jun*黄舒骏D xiao'hu*黄小琥D xiao'yun*黄霄雲D ye黄叶M
hui 会6回6灰C挥C汇D毁D绘E恢E慧E惠E辉E悔E徽F贿F卉G晖G晦G诲G诙H讳H秽H洄H荟H喙H茴I虺I咴I恚I哕I浍I珲I蛔I彗I烩I麾I蕙I隳I蟪I缋T bao汇报K回报M bei会被H ben绘本F bi回避H bu'hui会不会G chang会场H chen灰尘K chu'xian会出现H chun'dan*回春丹D da回答C dao回到D dao'jia回到家G dui会对I fa'sheng会发生H feng会风N fu恢复F回复I gei会给H gu回顾G gu'niang*灰姑娘D gui回归I guo回国G he回合I会合J hu'xi'de'tong*会呼吸的痛D hua绘画G huang辉煌H ji汇集K jia回家B jian会见I ju会聚K汇聚K jue'de会觉得I lai回来B lv汇率F mian会面G mie毁灭I qu回去E rang会让I se灰色F se'gui'ji*灰色轨迹D shang会上F shi会使G回事H shou回收G挥手H回首K tang会堂J tong会通M tou回头G tou'kan回头看I wu会晤I xiang回想J xuan回旋J xuan'ze会选择J yi会议E回忆G会意K ying回应I ying'xiang会影响I you会有E yuan会员I zai会在F zao'cheng会造成M zhan会战J会展M zhang会长I zhi绘制K会址N zhuan回转J
hun 婚C混C昏D浑D魂E荤H诨I馄I阍I溷I an昏暗H dun混沌J he混合F li婚礼F luan混乱G mi昏迷K shen浑身F xiao混淆J yin婚姻J
huo 活8或8火9获C伙C货C和D惑E豁F祸F霍G耠I镬I攉I藿I嚯I蠖I砉I钬I锪J夥J劐J ba火把G ban伙伴E bao火爆N bi货币H chai火柴G che火车D货车J che'zhan火车站F de获得E dong活动C dong'zhong活动中L er活儿G gai活该H guo火锅F hong火红H hua火花H jian火箭F jiang获奖K li火力G活力I mian和面N miao火苗H nong和弄J po活泼H qu获取F re火热J sai活塞K shan火山I shao火烧G sheng获胜G shi或是G wu货物J xi获悉K xia'qu活下去I xiang'zheng'qi'shui藿香正气水F xing火星D xing'tan活性炭L xu或许F yan火焰G yue活跃G yun货运N zai火灾I zhe或者D活着F zhong火种H zi'yin'shua活字印刷N zun*霍尊D
ji 几8机8己8记8计9级A基A极A集A及A积A击A鸡A纪B急B即B激B技B季B际B继B辑C济C既C挤C绩C寄D迹D寂D疾D吉D圾D叽D忌D饥E祭E剂E籍E脊E稽F肌F冀F矶G藉G唧G棘G汲G嫉G姬G跻G畸H暨H骥H羁H鲫H缉H戟H箕H悸H讥H妓H亟H玑I芨I乩I岌I伎I蓟I诘I屐I虮I荠I佶I楫I笈I洎I剞I觊I笄I偈I赍I殛I戢I犄I嵇I蒺I霁I嵴I麂I稷I髻I鲚I蕺I瘠I齑I畿I墼I芰I掎J跽J丌T咭T哜T彐T bai几百G bei脊背I ben基本C ben'yuan'ze基本原则M bian即便K bie级别H bing疾病F bu几步G chang机场F纪昌G cheng继承K集成M chu基础F ci几次F da极大G da'di极大地J da'zhi极大值N dan鸡蛋F de记得E di基地H dian几点F dong激动D机动M du季度I极度K du'jiao基督教G duan极端L duo几朵H e饥饿F fa激发K fen几分F积分L fen'zhong几分钟G feng季风I feng'qi'hou季风气候K fu肌肤N gao极高J ge几个B及格F ge'ren几个人G ge'yue几个月F gou机构F guan机关E鸡冠I guang激光I hao记号G he集合H几何I hu几乎D hu'bu几乎不I hu'mei'you几乎没有H hua计划C huang饥荒J hui机会D集会H ji叽叽F积极G ji'zha'zha叽叽喳喳G jia几家I jian纪检M基建M jiang即将F jiang'dao'lai即将到来I jie季节E jin基金F jing寂静F几经I jiu急救L ju几句H集聚L ke即可L lei积累H li激励H liang计量J剂量M lie激烈F lin吉林L ling机灵H lu记录D纪录H lu'pian纪录片I lv纪律I mang急忙F mo寂寞G mu积木F mu'can'ting*吉姆餐厅D nai挤奶H nan济南H neng技能H既能N nian纪念E几年G nian'bei纪念碑K nian'ce纪念册I nian'ri纪念日F piao机票F qi机器E及其G极其H激起I qi'mao*机器猫D qi'ren机器人G qian几千G qiao技巧G qing激情I qun集群M ran既然F rou鸡肉F肌肉H ru计入K shao极少J shi即使E几十F积食F及时G既是J几时J集市J纪实M即时M即是M基石N shi'nian几十年I shu技术E奇数L shui积水M si祭祀H su激素J急速J suan计算C suan'ji计算机E suan'qi计算器F sui几岁H ta吉他F ta'qu*吉他曲D ti集体G ti'jing'ji集体经济M tian几天D tuan集团J tuo寄托J wei及为G极为J几位K纪委M xiang'san'bao*吉祥三宝D xiao绩效N xie机械F xu继续C急需J积蓄K xue积雪G ya积压J挤压K yao既要M记要N yi记忆F技艺K yi'li记忆力J yin基因I you既有J yu给予G急于J基于M zai记载I zhang几张H机长J zhe记者G zhi几只G机制J zhong集中F几种G击中J zhu记住F zhui脊椎K zhui'dong'wu脊椎动物L zu机组K
jia 家6加7价A假B架C甲C驾D佳D夹D稼E荚F嫁F嘉F颊F贾G钾H戛H迦H茄H葭H枷I郏I岬I胛I珈I浃I痂I蛱I铗I笳I袷I袈I跏I镓I恝I瘕J ao夹袄J ban加班F甲板H bei加倍I bin*嘉宾N can家蚕M chan家产J che驾车K dang家当J dian家电N fa加法F fen加分M fen'shu假分数N feng家风J ge价格F gei嫁给J gong加工H gou架构N gu甲骨G gu'wen甲骨文G gui家规M hao加号N huo家伙G jia家家G jiao夹角K jin加紧J jing家境M ju家具I家居L ke夹克G ke'shan夹克衫H kuai加快G kuai'jian'she加快建设M li家里C men家门F men'kou家门口G meng加盟J na'da加拿大F qi假期F qian价钱H价签N qiang加强I qiao架桥H re加热I ren家人D ri假日G ru加入F假如G shang加上F she假设J shen加深I shi驾驶F shi'yuan驾驶员I shu加数I su加速J ting家庭D ting'zuo'ye家庭作业F wu家务F wu'huo家务活M xiang家乡E yang家养J yi加以J yong家用H yong'dian'qi家用电器M you加油B you'ya*加油鸭D yuan家园I zhang家长F zhi价值E zhi'guan价值观K zhong家中H加重L zhu家住I zhuang假装H zhuang'xian甲状腺K zi架子H zu家族I
jian 见7间7件8建8简A减B剪C监C渐C健C检C践C坚C键C尖C箭C肩D艰E兼E舰E捡F剑F溅F荐F鉴F茧F碱F俭F涧F煎G贱G奸G歼G拣G柬H睑H谏H饯H笕H笺H毽H蒹I枧I牮I菅I謇I锏I犍I腱I湔I裥I缄I搛I缣I戬I鞯I僭I踺I蹇I鲣I戋I趼J楗J谫J翦J鹣J硷T囝T ai*剪爱D bang肩膀F bian简便L cai建材N ce检测H监测M cha检查D监察G检察H cha'ji'guan检察机关M cha'yuan检察院I cheng建成H简称K chi坚持E dan简单D dan'ai*简单爱D dan'hua简单化L dang建党K dao见到D剪刀G de间的D见得H ding坚定G鉴定N du监督H duan间断J fa减法F fei减肥K fu肩负K ge间隔K gu坚固I guan监管K guo见过D hua简化J huo间或I jian渐渐D尖尖H jie见解K简洁M ju间距K jue坚决H kang健康D kang'ge*健康歌D kong监控M ku艰苦G lao见老I li建立F mian见面G nan艰难H pai减排M pan键盘I qi捡起H溅起H qiang坚强H qing减轻J quan健全K shang肩上G shao减少F she建设F shen健身G shen'fang健身房H shi件事D监视I见识J坚实K监事M shou坚守K shu减数K tian见天I ting监听G tou尖头J箭头L wei'xiao'shi'pian健胃消食片F wei'zhi'zhu见微知著J wen见闻N wu间屋H xi间隙M yan检验H yi建议D简易H ying坚硬I yu监狱I鉴于N yue检阅H zao建造F zheng见证J zhi简直F zhu建筑D zhu'shi建筑师J zhu'wu建筑物I zhuang健壮H
jiang 将9讲A江A降C奖D浆E酱E匠E疆F僵F姜G蒋G缰G桨H绛I糨I豇I犟I耩I礓I茳I洚I ai*将爱D bu'chu'zai'jian*讲不出再见D da'wei*蒋大为D dao降到M di降低I diao降调L dong江东L gu'shi讲故事F hu江湖K hua讲话F hui将会I*江蕙J jie讲解H jin将近G奖金K jiu讲究K jun将军G ke讲课K lai将来F li奖励K lin降临I ling将领J luo降落H men江门K nan*江南H shi将是I shu讲述G shui降水H su江苏J tai讲台J tang'yao降糖药F ti讲题F xi江西J xia降下K xiang将相N xiao'hua讲笑话F xin'bi'xin将心比心N xue奖学K ya降压F ya'yao降压药F yang'zhuo'ma*降央卓玛D yao将要G you酱油I yu将于H降雨M yu'heng*姜育恒D zai将在F zhi'yao降脂药F zuo讲座J
jiao 叫8角9教9交9脚A较B觉B焦D骄E浇E郊E胶E蕉E娇E搅F椒F饺F酵F缴F轿F礁F跤F矫G狡G绞G侥H蛟H窖H剿H校H铰H艽H皎I佼I茭I峤I姣I湫I敫I鲛I噍I徼I鹪I醮I僬J挢T ao骄傲F ban搅拌G bu脚步F cai教材G cha交叉K che轿车I cuo交错H da较大G dai交代L dao教导I di较低L dian焦点L du角度H duo较多J fu交付K gao较高K gei交给F教给J han叫喊H hao较好H hua狡猾H huan交换G huan'yu'sheng*交换余生D ji焦急G jing交警N li教历H lian教练G liu交流H luo角落G lv焦虑K mo角膜M na缴纳N nang胶囊F ni胶泥N qiang较强I qu郊区K rang叫嚷H shao较少I sheng叫声F shi教室D教师E shi'jie教师节F shou教授H shui浇水G tan交谈F tang教堂F ti交替L tong交通E tong'shi'gu交通事故H tong'yun'shu交通运输K wai郊外G wang交往H wei较为K wo叫我F xia脚下F xiang'qu交响曲J xiang'yue*交响乐J xiao较小I xing叫醒G xue教学G xue'xiang'zhang教学相长M xun教训I yi交易H you交友L yu教育D zhang较长I zheng矫正L zhi交织J zi饺子F zuo叫做H
jie 接8姐C节C街C解C结C借C界C介C洁C阶D杰D截D届D戒E揭E捷E皆F竭F劫F诫G睫G秸G孑G碣H芥H羯H婕H颉H嗟H讦H疖I拮I疥I蚧I桀I喈I骱J鲒J诘L卩T an结案N bai洁白H bing结冰I cheng结成I chi戒尺J chu杰出F接触H解除K ci介词G da解答H dai接待G dao街道F接到G de界的E di接地J dong解冻K du解读N duan阶段G fang解放F街坊I fang'jun解放军H fang'zhan'zheng解放战争M gei借给G gou结构E gu解雇I guo结果D接过H he结合F结核H he'qi'lai结合起来K hun结婚F hun'ji'nian'ri结婚纪念日F huo结伙I ji阶级I jia'ri节假日F jian借鉴N jiao街角J jie姐姐B jin接近F jing洁净K结晶K ju结局H jue解决D jue'wen'ti解决问题J kai解开H揭开I kou借口I接口N kuan借款M li接力J lian'bu'duan接连不断J lu揭露K lun结论H mei姐妹G mian界面N mu节目F neng节能H qi节气N qu街区I rang接壤H ri节日E ri'kuai'le节日快乐F ru接入K介入N san解散K shang街上E shao介绍E sheng节省G shi解释E结实G节食H届时I揭示J shou接受E接收J shu结束E shu'hou结束后I shui节水M shuo解说K suan结算K tou街头K tuo解脱K wei结尾H xia'lai接下来H xian界限K xiao揭晓K xuan节选J yan*戒烟D yi介意G yong借用H yue节约I ze诘责M zhang结账N zhe接着D zhi戒指H截至J介质K截止N zhu借助H zou节奏G
jin 进8金9今9近9紧A尽A仅C劲D禁D巾D津E锦E晋E浸E斤F筋F谨F襟G矜H瑾H靳H衿H烬H妗I荩I堇I馑I缙I觐I槿I噤I卺I赆I廑J钅T bai近百K bi金币J bu进步G bu'zhu禁不住J chang进场K cheng进程H进城J chi矜持J chu进出I近处J dai近代K ding紧盯K du进度K e金额H er劲儿I进而N gang金刚L gang'shi金刚石M gen紧跟H gong进攻H仅供M guan尽管E hai'xin*金海心D hou今后H hua进化H金华J hua'lun进化论K huang金黄E huo进货N ji紧急G禁忌N jie'zhe紧接着K jin紧紧F仅仅G jin'you'wei津津有味I ju'li近距离I jun进军M ke'neng尽可能G kou进口M kuai尽快H lai进来D le进了D li尽力H li'chao*锦鲤抄D liang尽量G men进门J mi紧密I mo浸没J nian今年E近年I nian'lai近年来J pai金牌K qi近期M qian金钱I qing尽情J qiu进球M qu进去D进取K ri今日H近日M rong金融I ru进入E san近三H se金色E sha*金莎D shan金山G shang'tian'hua锦上添花M she'kuang'wu*金蛇狂舞D shen谨慎K shi近视I进食M shu金属F si近似J tian*今天B tie津贴K tou尽头H劲头K wan今晚E wo紧握G wu进屋G xie近些K xing进行C yi'bu进一步G yin金银N you仅有J yu金鱼F zhan进展I zhang紧张E zhi禁止G zhi'wen*金志文D zhu进驻M zhui'bu'she紧追不舍I zi'ta金字塔E
jing 经8静A景A精A京A惊A睛B境B径B警B镜C净C竟C敬C井C竞D鲸D晶D颈D茎E荆F阱G憬G靓G靖H菁H泾H兢H婧H刭I肼I胫I旌I痉I腈I粳I儆I劲I迳I獍J弪T bu颈部J cai精彩G cha警察E chang经常D chui劲吹I dian经典H景点K dian'lao'ge*经典老歌D dong京东M du经度K fang警方F gao警告I guan景观I guo经过D hua精华K huang惊慌H ji经济E竞技J ji'fa'zhan经济发展J ji'ren经纪人J ji'te'qu经济特区M ji'xue经济学H jie境界H jin京津M jing'di静静地F jing'you'tiao井井有条I ju*京剧G kong'wan'zhuang惊恐万状J lei*惊雷D li经历F精力G井里G经理H ling精灵K mai静脉I mei精美H mi精密K pian镜片M pin精品M qi惊奇F qiao'qiao静悄悄H qu景区I que精确I ran竟然G ran'you'xu井然有序I sai竞赛G se景色G shen精神E shen'wen'ming精神文明M shi竟是H警示M ti警惕K晶体K tian'dong'di惊天动地I tong精通I tou镜头J wai境外N wei警卫F经纬K敬畏L wei'yuan警卫员G wu景物G xi惊喜K xiang景象H xin精心G xuan精选N ya惊讶F yan经验E yang'gang景阳冈H ye敬业L ye'si*静夜思D yi惊异H ying经营H精英N ying'zhe经营者K you精油N yu鲸鱼F zhan精湛K zheng竞争F zhi精致G zhong'bao'guo*精忠报国D zhuang'ti晶状体L zhun精准K zi镜子F精子K
jiong 窘G迥H炯H炅I扃I冂T
jiu 就6九B久B旧C酒C救C究C舅E纠F疚F揪F韭G啾H玖H灸H鸠H鹫H桕H臼H咎I赳I柩I阄I厩I鬏I僦J ba就把D bei就被H bu就不D cai韭菜K de就得G di就地J dian酒店F九点H du就读K fen纠纷L fu舅父I ge九个F gen就跟G gou就够K hao就好F hen就很I hui就会D jia酒家F jin就近K jing究竟I酒精K jiu舅舅F久久K jiu'ba'shi'yi*九九八十一D jiu'yan'yang'tian*九九艳阳天D le久了H lian就连H lian'zhen'ren*九连真人D ling'hou*九零后D ma舅妈F mei就没G ming救命G neng就能E nian九年L ren救人J就任K sheng救生G shi就是A九十G shi'ai'ni*就是爱你D shuo就说G suan就算H xiang就像D就想I xing就行H yang久仰J yao就要D ye就业J you就有E yuan救援G yue九月F就越I zai就在C救灾N zhen就诊K zhou九州K zhu救助F zui'de'hu'die*酒醉的蝴蝶D
ju 句9举B局B具B据C居C剧C巨C聚C距C拒D俱E矩E菊E惧E橘E拘F沮F鞠F锯G炬G雎H狙H苣H咀H桔H驹H趄H讵I踞I苴I遽I莒I倨I疽I掬I菹I琚I椐I锔I犋I飓I榉I龃I裾I屦I踽I鞫I钜I窭J醵J榘T ban举办I bao举报L bei具备H ben剧本M bu局部K chang剧场I ci据此J ci'lang'de'xia'tian*菊次郎的夏天D cuo举措L da巨大E dong举动K hao*句号K he聚合K hua句话E菊花G hua'tai*菊花台D hui聚会F ji聚集H jia居家H jiao聚焦J jing'hui'shen聚精会神I jue拒绝E咀嚼K le'bu俱乐部F li距离D lie剧烈H liu'suo拘留所I luo聚落L mian局面H min居民I qi举起F qing剧情K ran居然H ren巨人E sang沮丧G shi巨石G局势J shu拘束I shuo据说G ti具体E tou巨头N wei'hui居委会M xi据悉N xian局限K xing举行F矩形I巨型J you具有F yuan剧院H zhang局长J zhi举止I zhong剧中J zhu居住F zi句子F橘子F
juan 卷D捐E倦E鹃F眷G绢G娟G圈H镌H隽I狷I涓I鄄I锩I蠲I桊I kuan捐款K xin'cai卷心菜G zeng捐赠I zhu捐助K
jue 决A觉A绝B诀C掘E角F爵F嚼F崛F抉G倔H厥H噘H橛H蕨H孓H珏I桷I獗I镢I谲I撅I噱I攫I蹶I矍I爝I觖J劂J bu决不F绝不F ce决策K da'duo'shu绝大多数J de觉得B de'hen觉得很I de'zi'ji觉得自己G ding决定C dui绝对E jiang*倔强D qi崛起H sai决赛M se角色G shi爵士H shi'yue*爵士乐I wang绝望J xin决心E xing觉醒K yi决议I yuan绝缘L yuan'ti绝缘体M ze抉择H
jun 军9均B菌C君D峻F俊F郡G骏G竣G钧G浚H捃I皲I麇I dui军队G gang'zhi'ye*军港之夜D ge*军歌D gong军工M guan军官F heng均衡J ji'chu军机处M ke均可I ling军令I ling'zhuang军令状J ren军人G shi军事G军士H wei军委I均为L xiao军校M yi军医H yun均匀G zhang军长G zi君子J
ka 卡C咖D咔F喀H胩I佧T cha咔嚓H che卡车H er卡尔J fei咖啡D la卡拉J lu'li*卡路里D nong*卡农D pian卡片H shi'ga'er'hu'yang*喀什噶尔胡杨D tong卡通H
kai 开7凯D楷F慨F恺G铠H揩H忾I剀I锴I垲I蒈J锎J ban开办K bu'liao'kou*开不了口D cai开采K chang开场J che开车F chu开出H chuang开创K da开打N deng开灯F di凯蒂H duan开端J fa开发G fang开放F gong开弓J开工M guan开关I hu开户N hua开花E huang开荒M hui开会H jia'yong'shi*铠甲勇士D jiang开奖M kou开口H kuo开阔I lai开来H lang开朗K le开了C li凯利H men开门F mo楷模J mu开幕J pi开辟G qi开启K qiang开枪H she开设I shi开始A shi'dong'le*开始懂了D shu楷书H shui开水F tian'pi'di开天辟地J tong开通N tou开头F tuo开拓K wan'xiao开玩笑H xin开心B xin'chao'ren*开心超人D xue开学F ye开业N yuan开元L zhan开展I开战J zhe开着E
kan 看6刊E砍E堪E勘F坎G槛G侃G龛I戡I瞰I莰I ba看吧H bing看病F bu'chu看不出H bu'dao看不到I bu'dong看不懂M bu'jian看不见E bu'qing看不清H cheng看成I堪称K chu看出G dai看待K dao看到B de看得E de'qing看得清J deng刊登I dian'shi看电视I dian'ying看电影F fa看法G guo看过G hao看好J jia看家J jian看见A kan看看C lai看来F le看了D le'kan看了看F le'yi看了一G le'yi'yan看了一眼J ni看你H pei'la堪培拉J qi'lai看起来F qing看清G shang'qu看上去D shi看似N shou看守H shu看书F ta看他F tan勘探K wan看完H wu刊物H yang'zi看样子I yi'kan看一看H zhe看着C zhong看重K zuo看作H
kang 康C抗C炕F扛G慷G亢H糠H伉I闶I钪I ding'qing'ge*康定情歌D ji抗击K kai慷慨J lian抗联J ri抗日G sheng'su抗生素L ti抗体L
kao 靠B考B烤D拷H铐H尻H栲I犒I cha考察I考查J gu考古I he考核M jin靠近H lv考虑F lv'dao考虑到I sheng考生K shi考试B yan考验J zhe靠着F
ke 可6课9科A客A刻A克A渴D棵D颗D壳D咳F蝌F磕G柯G坷H瞌H稞H珂H氪H苛H岢I恪I轲I髁I疴I骒I窠I颏I缂I嗑I锞I溘I钶T ai可爱D ben课本F bu可不F bu'ke'yi可不可以F bu'le*克卜勒D cheng课程G chuang科创M da可达K dou蝌蚪H du刻度I fu克服H客服N guan客官H客观K可观M hen刻痕H hu客户F huan科幻I ji科技F ji'guan科技馆F jian可见I课间L jiao科教N kao可靠F ke'tuo'hai'de'mu'yang'ren*可可托海的牧羊人D kou可口H ku刻苦I la克拉J lai克莱G le可乐F li颗粒I lian可怜F lian'ba'ba可怜巴巴J mu科目J neng*可能B neng'hui可能会F neng'xing可能性H ni可逆N pa可怕E pu科普K qi客气G qin可亲J qu可取M ren客人E shi可是B shu棵树F si克斯F si'zhu'yi克思主义J sou咳嗽F sou'tang'jiang咳嗽糖浆F tang课堂G ti课题J ting客厅F tong'guo可通过L wai课外N wang渴望F wei可谓M wen课文E xi可惜F xi'bu'shi'ni*可惜不是你D xi'mei'ru'guo*可惜没如果D xiao可笑I xue科学B xue'fa'zhan科学发展L xue'ji'shu科学技术I xue'jia科学家D xue'yan'jiu科学研究J yan科研J yi可以9可疑M yi'ba可以把G yi'cong可以从J yi'huo'de可以获得I yi'kan'chu可以看出I yi'kan'dao可以看到H yi'rang可以让I yi'shuo可以说H yi'tong'guo可以通过H yi'yong可以用F yong可用H yong'yu可用于I you'ke'wu可有可无M yun客运N zai可在M zhan客栈K zhi可知J zhuo课桌G
ken 肯B恳F啃G垦H裉I龈I ding肯定E ding'hui肯定会I
keng 坑E吭F铿H
kong 空8恐B孔D控D倥I崆I箜I bu恐怖F bu'fen'zi恐怖分子H chu空出I di空地H dong空洞J fan空泛N fu空腹F ge空格N gu控股L han空喊N hua空话K jian空间G ju恐惧F jun空军I kong空空I kou空口N long恐龙E pa恐怕F qi空气D qi'wu'ran空气污染N qi'zhong空气中J que孔雀H tiao空调F xi空隙J xiang空想N xin空心I xu空虚I zhi控制F zhong空中D zi孔子J
kou 口8扣E寇G叩H抠H眍I蔻I芤I筘J an口岸K bei口碑M bu'ze'yan口不择言I dai口袋F fu'ye口服液F gan口感N gan'she'zao口干舌燥I hao口号H jing口径N ke口渴H qi口气E qiang口腔J shui口水H tou口头J wei口味K xin口信J yu口语H zhao口罩F zhong口中I zi扣子K
ku 哭C苦C裤D库D酷F枯F窟F刳I绔I喾I骷I堀T cun库存N gua*苦瓜D he裤和H jiao裤脚J le哭了F li库里K long窟窿F nan苦难J nao苦恼I qi哭泣I zi裤子F
kua 跨E夸E垮H胯H挎H侉I da夸大K guo跨国N jiang夸奖I jing跨境M yue跨越J zhang夸张I
kuai 快8块A会C筷F侩I哙I狯I脍I蒯I郐I can快餐K di快递F jie快捷N lai快来I le快乐B le'de'jie'ri*快乐的节日D san快三M su快速H yao快要F zi筷子F zi'xiong'di*筷子兄弟D
kuan 宽C款C髋I chang宽敞I du宽度L rong宽容L shi款式H xiang款项K
kuang 况C框C狂D矿D旷G筐G眶G匡H哐H邝H圹I夼I诓I贶I诳I纩I feng狂风G feng'nu'hao狂风怒号J huan狂欢J jia框架L qie况且K wu矿物J
kui 亏F葵F奎F愧F馈F溃G盔G窥G匮H魁H聩I岿I悝I逵I喟I馗I隗I揆I喹I愦I暌I跬I睽I蝰I篑I夔I蒉J sun亏损M
kun 困C昆D捆F坤F鲲H琨H阃I髡I锟I醌I悃I bang捆绑K chong昆虫F jing困境I lun昆仑L ming昆明H nan困难E qu*昆曲D rao困扰K
kuo 括C阔D扩D廓G蛞I da扩大G hao括号G san扩散K zhang扩张K
la 拉9啦B垃D腊D落D辣E蜡E喇F剌H旯I瘌I邋I砬I ba腊八G喇叭G ba'zhou腊八粥J bi蜡笔F chang拉长I ding拉丁H ding'mei'zhou拉丁美洲J dong拉动L du'zi拉肚子F ji垃圾E ji'fen'lei垃圾分类L ji'tong垃圾桶H jiao辣椒N kai拉开G la拉拉I le落了H li拉力K lian拉链H shou拉手M si拉斯I xia落下E yue腊月G zhe拉着E zhu蜡烛G
lai 来5莱D赖E睐G籁H崃I徕I涞I赉I铼I濑I癞I dao来到C de来的A来得H dian来电K fang来访K hui来回H jiang来讲L kan来看E kan'kan来看看I le来了A lin来临H sheng'yuan*来生缘D shuo来说D yuan来源G yuan'yu来源于I zhao来找H zhe来着J zhe'li来这里G zi来自E zi'tian'tang'de'mo'gui*来自天堂的魔鬼D zuo来做I
lan 蓝B篮C懒E烂E兰E拦F栏F览F滥F斓G榄G缆G澜G婪G揽G岚H褴I阑I罱I谰I镧I漤J diao*蓝调D gan栏杆H hua兰花I jing'ling*蓝精灵D li栏里H lian'hua*蓝莲花D mu栏目M pi'shu'he'da'lian'mao*蓝皮鼠和大脸猫D qiu篮球E se蓝色D se'duo'nao'he*蓝色多瑙河D tian蓝天G ting'xu*兰亭序D yong滥用J zhou兰州N zi篮子J
lang 狼E浪E朗E郎E廊E琅H榔H啷H螂I莨I阆I锒I稂I蒗I chao浪潮K de'you'huo*郎的诱惑D du朗读F fei浪费G hua浪花G ji狼藉N man浪漫K ren'qing'ge*浪人情歌D song朗诵J
lao 老7劳C牢D酪D姥E捞F烙G佬G涝H唠H潦H栳I崂I铑I痨I耢I醪I铹J bai'xing老百姓H ban老板G bing烙饼J da老大H da'ye老大爷H dong劳动E dong'jie劳动节F dong'zhe劳动者K dong'zui'guang'rong*劳动最光荣D gong老公F gu牢固G han老汉F hu老虎C jia老家F jiang老将N jie*老街D jiu老旧M lang*老狼D lao姥姥F牢牢K lei劳累K nan'hai*老男孩D nian老年I niu老牛E pai老牌K po老婆F po'po老婆婆F ren老人E ren'jia老人家I shao老少I shi老师B老实H shi'men老师们I shu老鼠E tai'tai老太太I tou老头H wu老屋F劳务M xiang老乡K ye老爷F姥爷F
le 了4乐A肋H仂H叻H泐I鳓I guan乐观J qu乐趣G ye乐业M yi乐意I yuan乐园I
lei 累C类C泪C雷C勒E垒F蕾F擂H磊H耒H诔I酹I嘞I嫘I缧I儡I镭I羸I檑J肋J bie类别J da雷达H feng雷锋L gu擂鼓J ji累计M le累了F shui泪水F si类似G雷斯K xing类型D yu雷雨M
leng 冷B愣E棱F楞H塄I dong冷冻I han冷汗J jing冷静K lian冷链M mo冷漠K que冷却L shui冷水G xiao冷笑K yu'ye*冷雨夜D
li 里5理7力8利9例9立9离9丽A礼B历B李B璃C粒C厘C厉D狸D莉D励E黎E梨E哩E隶F篱F沥F栗F俐G鲤G笠G吏G喱G荔G锂G犁G鹂G栎H雳H郦H砺H蛎H俪H溧H枥H砾H痢H漓H苈I呖I戾I骊I疠I俚I疬I黧I莅I逦I猁I娌I唳I粝I跞I詈I傈I蓠I蜊I罹I缡I嫠I鲡I篥I蠡I澧I藜I醴I鳢I坜I轹I ba篱笆H bai礼拜F*李白I bi力臂L bie离别K bu'kai离不开I cai理财K chang立场K cheng历程J chun'bo*李春波D dai历代J de里的A dian力点G fa理发G立法I fang立方H fang'mi立方米J ge*离歌D gong理工J gu'yi*李谷一D hai厉害E hui理会J ji立即F jia离家I jian*李健D jiang丽江L jie理解C jing历经K jiu'zhe*李玖哲D ju例句G kai离开C ke立刻D ke'qin*李克勤D lai历来K liang力量E lun理论I luo篱落N lv利率K mao礼貌E mi厘米E mian里面D立面K mian'you里面有H ming*黎明H nian理念I qi力气F qing沥青I qiu力求K qu离去I rong'hao*李荣浩D ru例如E run利润G run'lv利润率M san离散I sheng'jie*李圣杰D shi历史D理事K历时N shi'shang历史上H shi'xing历史性J shu隶书I栎树J si李四H里斯H tang礼堂H ti立体K tou里头I wai例外H wen*李玟D wu*礼物E wu'pu利物浦J xi利息L xiang*理想H xiang'san'xun*理想三旬D xing理性J ya利亚E yi利益F礼仪K yi'jun*李翊君D yong利用D you理由F yu利于G立于I yu'chun*李宇春D yu'gang*李玉刚D yuan'jie*李袁杰D zhang里长G zheng立正J力争N zhi理智J离职K荔枝K zi梨子F例子F栗子H李子I离子M zong'sheng*李宗盛D zu立足N
lia 俩D
lian 连9脸A联A练B链C廉D莲D炼D恋E怜E帘E敛G涟G镰H奁I濂I琏I潋I殓I裢I楝I鲢I蠊I裣J蔹J臁T ai*恋爱H bang联邦K dong联动N he联合G he'guo联合国I hua莲花J hua'qing'wen连花清瘟F jia廉价H jie连接E链接H联结K lian连连K lian'bu'she恋恋不舍I lian'feng'chen*恋恋风尘D mang连忙E meng联盟K po廉颇F sai联赛M se脸色G shang脸上D suo连锁K tiao链条I tong联通M wang联网H xi*练习E联系E xian连线I xiang联想H xu连续F yi连衣E zhang连长H zheng廉政M
liang 两7量8亮9凉C辆C良D粮D梁D谅F晾G粱G踉H椋I魉I墚J an两岸G ban凉拌J bei两倍H bian两边E bo*梁博D ce两侧H che辆车G ci两次F da两大J di两地N dian两点G亮点K du亮度F duan两端H feng凉风K ge两个B ge'ren两个人F ge'yue两个月H guo两国K hao良好G ji两级M jia两家I jiao'qi量角器L jing'ru*梁静茹D ju两句H kuai凉快F lei两类K liang*凉凉D ming两名F nan两难M nian两年F pang两旁H qian两千I qiang踉跄J ren两人F san两三F shi粮食F shou两手K shuang凉爽H tian两天G tiao两条F tong量筒K tou两头H wei两位G xiang亮相J两项J xing'sheng'zhi两性生殖L yong'qi*梁咏琪D zhe两者H zhi两只D zhi'lao'hu*两只老虎D zhong两种G zhou两周G zhu*梁祝D
liao 了7料9疗D聊D辽F撩G廖H嘹H僚H缭H寥H镣H尥I钌I獠I撂I蓼I燎I寮I鹩I cheng疗程F fa疗法K jie了解D liao聊聊K ning辽宁J tian聊天F
lie 列9烈C猎C裂C劣E咧G冽H趔I洌I埒I捩I躐I鬣I bao猎豹H bian裂变L biao列表F che列车I chu列出I feng裂缝H gou猎狗H ju列举J kai裂开G qiang列强I ren猎人G ru列入M shi烈士I zui咧嘴J
lin 林A临C邻C蔺D淋D琳F鳞F磷G赁G粼G麟G凛G霖G遴H拎H吝H躏H啉I廪I嶙I辚I膦I檩I懔J瞵J chuang临床M feng*林峯D ju邻居E jun'jie*林俊杰D li林里E邻里N liao临了I pian鳞片K shi临时H si林斯G xie林写G ye林业K yi'lian*林忆莲D yi'lun*林依轮D yin林荫H yin'dao林荫道I you'jia*林宥嘉D yu淋浴H yu'qi淋浴器J yu'yi'zhi'zou*淋雨一直走D zhi'xuan*林志炫D zi'xiang*林子祥D
ling 领A另B令B灵C零D龄D凌D铃D岭E陵E菱F伶G玲G聆G羚H翎H泠H苓I呤I囹I瓴I棂I绫I蛉I鲮I酃I柃I che灵车G chen凌晨F dang铃铛H dao领导E dao'ren领导人H dao'xia领导下J er'xiang'ding'dang*铃儿响叮当D gan灵感H hui领会K hun灵魂H huo灵活J jian零件I kong凌空K luan凌乱G lve领略I min灵敏J pai令牌M qu领取N ren令人D shi零食F shou零售L tu领土J wai另外F wu领悟K xian领先F xiu领袖G yi另一C yi'bian另一边F yi'ge另一个E yi'zhong另一种G you另有J yu领域G
liu 六A流A留A刘D柳D溜D榴E浏F硫G琉G瘤G遛H馏H绺H镏I旒I骝I熘I鎏I锍J鹨J bang刘邦N bi'ti流鼻涕F bian'xing六边形J chu流出H chuan流传J da六大J dan榴弹F de'hua*刘德华D dong流动F gan流感H ge六个G ge'yue六个月H gei留给J huan*刘欢D lan浏览H lang流浪K lang'dao'dan'shui*流浪到淡水D lei流泪I li琉璃I liang流量M liu溜溜H luo流落K nian六年G*流年H qi六七H ru流入I ruo'ying*刘若英D sha*流沙D shi六十F流逝K shu柳树F shui流水I si'han*刘思涵D suan硫酸J suo溜索L tang流淌H ti流体M tiao柳条L xi'jun*刘惜君D xia留下D xia'lai留下来H xiang流向I xie流血N xing流行E流星G xing'ge'qu流行歌曲H xing'yin'yue*流行音乐D xue留学I yan留言F yan'ban留言板F yi留意J六一J yu流域M yu'ning*刘宇宁D yue六月F yun流云J zai留在F zhuan流转K
long 龙B笼C隆D拢E窿E咙F聋F胧F垄G珑G茏H陇H泷I栊I砻I癃I垅T duan垄断M gu龙骨H juan'feng*龙卷风D long隆隆H tou龙头J wang龙王H zhao笼罩G zhong隆重K zi笼子F
lou 楼B漏D搂F陋F喽G篓H娄H偻H蒌I露I嵝I镂I瘘I耧I蝼I髅I bao搂抱I ceng楼层K dong漏洞J dou漏斗M fang楼房I lian露脸J pan楼盘N shang楼上F shi楼市N shui漏水M ti楼梯G xia楼下F
lu 路8录8芦B露B陆B鲁C鹿D炉D泸F鹭F卢F碌F噜F庐G赂G橹H禄H漉H颅H卤H麓H璐H虏H垆I栌I轳I胪I鲈I辂I鸬I掳I舻I渌I逯I撸I辘I戮I氇I潞I镥J簏J bian路边H bing'hua*鲁冰花D cheng路程H chu露出E deng路灯H di陆地F duan路段N guang'zhong*卢广仲D guo路过G han*鹿晗D hua芦花D jing路径H jun陆军J kou路口F mian路面K pang路旁I pian录片H qu录取N ren路人M shang路上D shui露水K su鲁肃G tian露天I wei芦苇G xian路线F xiang录像G xu陆续I xun鲁迅G yin录音K ying露营I
luan 乱B卵E孪H峦H栾H銮I娈I挛I鸾I脔I滦I chao卵巢M shi卵石I
lun 论A轮B伦C沦G仑G囵G抡G纶H chuan轮船E dun伦敦E hua轮滑F kuo轮廓J liu轮流G shu论述K tai轮胎K tan论坛L wei沦为M wen论文I xian*沦陷D yu论语J zheng论证L zhou轮轴M
luo 落9罗B络C螺D萝E洛E裸F逻F箩G骆G骡G锣H泺I荦I珞I猡I椤I摞I雒I漯I瘰I倮I脶J蠃J镙T bo萝卜F cha落差L cha'hai'shi*罗刹海市D cheng落成J da'you*罗大佑D dao落到F di落地M fu洛夫K hou落后I hu落户N hua'sheng落花生M ji逻辑K ke'wang'guo*洛克王国D kong*落空D ma罗马J ri落日K ri'fei'che*落日飞车D shan落山J shi落实D shui落水N si罗斯G螺丝K tian'yi*洛天依D wen*罗文D xuan螺旋J落选M yang洛阳L ye落叶G zai落在E zhi'xiang*罗志祥D zi骡子J
lv 绿A旅B律B率B虑D驴E履E缕F滤F铝G侣G吕G氯G屡G榈H捋H褛I闾I膂I稆J bu吕布N cha绿茶K cheng旅程J deng绿灯H dou绿豆L fang*吕方D guan旅馆G guang*绿光D hua绿化K hua'na氯化钠L ke旅客G lei'ta'ding氯雷他定F se绿色D shi律师L shui绿水J shui'qing'shan绿水青山L tu旅途I xing*旅行D履行H xing'tuan*旅行团D ye绿叶G you旅游E
lve 略C掠F锊J
ma 吗8妈8马9嘛F码F麻F骂F玛F蚂F蟆H犸I唛I嬷I杩I bu抹布M che马车H di*马頔D fan麻烦E ke马克E ke'si马克思G la马拉I la'song马拉松I lai马来I lai'xi'ya马来西亚I li玛丽D lu马路F ma妈妈A mu麻木K qi玛琪F que*麻雀F shang马上D shang'jiu马上就G si'wei*马思唯D tou码头H马头I xiu马修H yi蚂蚁D马尾J zha蚂蚱F zui麻醉I
mai 买A卖B麦D脉D迈E埋E霾G劢H荬I bao'ge*卖报歌D cai买菜F che买车N chu卖出I dao买到I de买的K de'qi买得起J diao卖掉I dong'xi买东西F fang卖房H fu埋伏I gei卖给K jin迈进K le买了F luo脉络N mai买卖J zang埋葬J
man 满9慢A漫C曼D蔓F瞒G馒G蛮G幔H谩I墁I缦I颟I螨I镘I鳗I鞔J熳T bu漫步J bu'ren'sheng'lu*漫步人生路D chang漫长G fan'she漫反射N fen满分F hua漫画F huai满怀I le满了C lian曼联H满脸H man*慢慢D满满H man'di慢慢地E tian'xing'chen'bu'ji'ni*满天星辰不及你D tian'xing'dou满天星斗J tou馒头F wen'jun*满文军D yan蔓延H yi满意F zai满载I zu满足F
mang 忙A茫D芒E盲F氓H莽H蟒H邙H硭I漭I guo芒果F lu忙碌H mang茫茫G mu盲目K ran茫然I zhe忙着G zhong*芒种D
mao 毛A猫A帽B冒C貌C茅D贸D茂E矛F髦G锚H卯H牦I茆I峁I泖I昴I耄I旄I铆I袤I瑁I瞀I蝥I懋I蟊I a'min*毛阿敏D bing毛病H bu'yi*毛不易D chu冒出G dun矛盾I fan冒犯J he'lao'shu*猫和老鼠D jin毛巾K mi茂密G猫咪I ning*毛宁D se'dun'kai茅塞顿开N sheng茂盛G tou'ying猫头鹰I wu茅屋G xian冒险G xiang貌相I yan冒烟I yi贸易G毛衣G ze'dong毛泽东G zhe冒着F zhu'xi毛主席D zi帽子C
me 么6 ban么办E
mei 没7美8每8妹C梅C媒E眉E煤E枚E莓E霉F玫F媚F魅F昧G酶G镁H湄H楣H寐I袂I嵋I鹛I浼I镅J猸T ban'fa没办法I ci每次E ci'dou每次都G dang每当H de美的E美德I fa没法G feng每逢G ge每个D每隔I ge'ren每个人E ge'ren'dou每个人都F guan美观H guan'xi没关系B gui*玫瑰F guo美国C guo'ren美国人I hao美好E hao'sheng'huo美好生活M hua梅花F hua'san'nong*梅花三弄D jian'guo没见过G jin没劲J jing美景I jun霉菌L美军M kuang煤矿N le没了E li美丽B魅力J li'de'shen'hua*美丽的神话D mao眉毛H mei妹妹B每每J miao美妙I neng没能H nian每年F nv美女N qian没钱I ren每人F没人G美人H ren'yu*美人鱼D ri每日H ri'tui'jian*每日推荐D rong美容N shen'me没什么H shi没事F美食I shu美术F shu'guan美术馆J tan煤炭I ti媒体J tian每天C tian'ai'ni'duo'yi'xie*每天爱你多一些D tian'dou每天都G tou眉头H wan没完G wei美味G每位H wen'ti没问题G xiang'dao没想到G xue美学K yan'fang*梅艳芳D yi每一D yi'ge每一个G yi'si没意思J yi'wei每一位H you没有8 you'ban'fa没有办法H you'bi'yao没有必要H you'gong'chan'dang'jiu'mei'you'xin'zhong'guo*没有共产党就没有新中国D you'ren没有人F you'ren'he没有任何G you'shen'me没有什么F you'xiang'dao没有想到J yuan美元F yue每月F zhong'bu'zu美中不足J zhou每周F美洲G
men 们5门8闷F焖H扪I懑I钔I chuang门窗I de们的9 dian门店N dou们都C hu门户I kan门槛K ke门课G kou门口D lei闷雷J lia们俩G ling门铃F piao门票F qian门前E shang门上G ting门厅H wai门外G
meng 梦B猛C蒙C盟E朦F孟G萌G檬G锰G懵H虻H勐I甍I蜢I艋I瞢I蠓I艨I礞J di猛地G gu蒙古H gu'bao蒙古包I huan梦幻K jing梦境K lie猛烈I long朦胧H lu'si'te'na孟鲁司特钠F meng蒙蒙H ran猛然I ting'wei*孟庭苇D tuo'shi'san蒙脱石散F xiang梦想E zhao蒙着I zhong梦中H zhong'de'hun'li*梦中的婚礼D
mi 米9蜜C密C迷C秘D弥F眯F泌F谜F幂G觅G咪G靡G猕H汨I宓I祢I弭I脒I谧I嘧I醚I糜I縻I麋I芈I敉I蘼J冖T糸T bu弥补I du密度H fan米饭E feng蜜蜂E密封J gao米糕I huo迷惑J ji密集I jue秘诀K lao'shu*米老鼠D ma密码E man弥漫I mi秘密E密密H niao'xi'tong泌尿系统N qie密切I ren迷人H shi迷失H觅食J shu秘书F xin迷信K
mian 面6免C棉C眠E绵F勉F缅G冕G渑G娩G腼H沔I眄I湎I宀T ao棉袄H bao面包F bei棉被H chi渑池H chu免除K de免得G dian缅甸J dui面对E dui'mian面对面J hong面红H hong'er'chi面红耳赤I hua棉花F ji面积E ji'yue面积约K ju面具F kong面孔J liao面料H lin面临H mao面貌M mu面目K qian面前E棉签F qiang勉强H rong面容H shang面上D shi面试G tiao面条F xiang面向H yi免疫J zi面子J
miao 秒8描D妙D苗D庙E瞄G渺G喵G淼H藐H缈H杪I眇I鹋I邈I hui描绘I庙会I shu描述E xie描写I zhen*秒针D zhong秒钟F zhun瞄准I
mie 灭C蔑G乜H篾I咩I蠛T huo灭火K le灭了F wang灭亡J
min 民9敏D闽G闵H悯H抿H皿H岷I黾I泯I珉I缗I苠I愍J鳘J gan敏感I guo民国J hang民航K jian民间G jian'cha'yuan民检察院J jian'gu'shi民间故事H jie敏捷H jing民警K ju民居N nan'yu*闽南语D nong*悯农D rui敏锐I sheng民生J shi民事K shi'quan'li民事权利N su民俗I yao*民谣D ying民营L yong民用L zhong民众I zhu民主G zhu'dang民主党I zu民族E
ming 名4明7命9鸣E铭F冥G瞑H茗H暝H酩I溟I螟I a命啊H bai明白D chao明朝K cheng名称D ci名词A dai明代I dan名单J ji铭记J jiao名叫F ju名句I lang明朗H liang明亮F liao明了G ling命令E ming明明I命名I ming'jiu*明明就D nian明年F qi名气K qing明清J que明确F ren名人I ri明日K sheng名声H ti命题K tian明天B tian'hui'geng'hao*明天会更好D tian'ni'hao*明天你好D wei名为J xian明显G xin'pian明信片H xing明星I yi名义K yu名誉J yun命运J yun'jiao'xiang'qu*命运交响曲D zhi明治G明智I zhong命中I zhu名著I明珠K zi名字C
miu 谬H
mo 末C摸C默C模C磨D墨D莫D没D膜D魔D漠E摩E陌E抹E寞F蘑F沫F吗F麽G摹H茉H蓦H馍H殁I谟I秣I貊I嫫I瘼I貘I耱I镆J bu莫不I ca摩擦I ca'li摩擦力K di蓦地J duan末端K fa魔法I fang模仿H磨坊J fang'da'sha*魔方大厦D fei莫非I gu蘑菇G gui魔鬼J gui'zhong'de'tian'shi*魔鬼中的天使D guo没过I he'wu'ting*漠河舞厅D hu模糊G kuai模块N li'hua*茉莉花D mo默默G mo'di默默地J ni模拟I qi末期J ren默认F sheng陌生F sheng'ren陌生人G shi模式H shou没收J shu默书H魔术I shu'shi魔术师J shui墨水G si'ke莫斯科H te*模特K tuo摩托J tuo'che摩托车F wang魔王J wei末尾H wen'wei*莫文蔚D xi'ge墨西哥J xie默写F xing模型F
mou 某B谋D哞G眸H牟H缪H侔I鍪I蛑J chu某处G di某地L ge某个K mou某某N qiu谋求K xie某些G yi某一G zhong某种H
mu 木A目A母A姆C幕D慕E牧E墓F拇F募F亩F穆F暮F牡G模G睦G沐G仫H苜I钼I毪I坶T ban木板G biao目标F bu'zhuan'jing目不转睛K cai木材H chai木柴H chang牧场J dan牡丹J di目的E墓地I di'di目的地K du目睹K er木耳K gan木杆I gong木工H guang目光F gun木棍N ji母鸡F lu目录G ma'cheng'shi*牧马城市D qian目前F qian'wei'zhi目前为止G qiao木桥H qin*母亲B qin'jie母亲节F tiao木条K tou木头G xiao母校K yang模样H zhi拇指G
na 那6拿A哪A纳C娜C钠G呐G捺H衲I肭I镎J bian那边E chu拿出D chu'lai拿出来F ci那次K dao拿到G duan那段J er哪儿D那儿D ge那个B哪个B ge'ren那个人G han呐喊I jia哪家I jiu那就F lai拿来F le拿了G li哪里B那里C me那么A me'duo那么多F men纳闷I mi纳米E neng哪能J ni那你H pa哪怕G qi拿起E ren那人G shi那是D那时D shi'hou那时候F tian那天E wei那位F xia拿下J xie那些B哪些G xie'hua'er*那些花儿D xie'ni'hen'mao'xian'de'meng*那些你很冒险的梦D yang那样C yi那一D yi'ge哪一个E yi'ke那一刻I yi'nian*那一年D yi'tian那一天F ying*那英D zha*哪吒D zhe拿着E zhi那只E zhong那种F哪种G
nai 奶A耐E乃E奈F氖H艿H柰I萘I鼐I cha奶茶F fen奶粉N he奈何I lao奶酪F nai奶奶B shi乃是I xin耐心G you奶油G
nan 男A难A南A喃G楠H囡I赧I腩I蝻I ban'qiu南半球L bei南北H bian南边I bu南部G chang南昌L chao南朝N chi难吃F dao难道F de难得I du难度K er'dang'zi'qiang*男儿当自强D fang南方F fang'gu'niang*南方姑娘D fei南非J ge'shou*男歌手D gua南瓜J guo难过E hai男孩C南海H ji南极I jing南京I kan难看G难堪J ling南岭N mei'zhou南美洲J ming男名F ni'wan*南泥湾D nian'de'jing*难念的经D nv男女H nv'lao'shao男女老少J quan'ma'ma*南拳妈妈D ren男人E ren'ku'ba'bu'shi'zui*男人哭吧不是罪D shan南山M shan'nan*南山南D sheng男生F南省J shi男士K shou难受H ti难题F wang难忘H wang'jin'xiao*难忘今宵D wei难为I wei'qing难为情I wen难闻I xing男性K ya南亚I yi难以F yi'zhi'xin难以置信I zheng'bei'zhan*南征北战D zhu男主H zhu'jiao男主角I zi男子E
nang 囊F囔H曩I攮I馕I
nao 脑B闹C恼E挠G瑙H淖H呶I孬I硇I铙I蛲I猱I垴I dai脑袋E zhong闹钟F zi脑子G zi'li脑子里J
ne 呢9哪E讷I疒T zha*哪吒D
nei 内9那C哪E馁H bu内部G de内的H di内地K di'ge'shou*内地歌手D fen'mi内分泌L ge内阁K han内涵M内含N jiu内疚G lu内陆J qie'yuan内切圆K rong内容E wai内外I xin内心I yi内衣I you内忧N zhan内战L
nen 嫩D恁H di恁地J lv嫩绿I
neng 能6 ba能把E bu'neng能不能F da'dao能达到I de'dao能得到I dong能动J fou能否J gan能干I gou能够C kan'chu能看出K kan'dao能看到G li能力D liang能量G nai能耐J rang能让F shi能使I shou能手H yuan能源H zai能在E zhao'dao能找到G
ni 你6呢G泥G尼G拟G逆G腻G妮G匿G溺G霓H昵H倪H旎H坭I怩I铌I睨I鲵I伲I猊J ba泥巴J bu你不D bu'shi'zhen'zheng'de'kuai'le*你不是真正的快乐D de你的A de'bei'bao*你的背包D ding拟定K er尼尔H guang*逆光D hai你还E hai'yao'wo'zen'yang*你还要我怎样D hao你好B hui你会E jiu你就E jue'de你觉得H kan你看D ke尼克H ke'yi你可以E men你们A men'zi'ji你们自己J neng你能D sha泥沙I shi你是E shui泥水J shuo你说F tang泥塘E tu泥土F wan泥丸N xi'huan你喜欢G xiang你想E ya尼亚I yao你要E ye你也H ying'gai你应该F zai你在D zen'me你怎么D zhi'dao你知道G zi'ji你自己G
nian 年1念8黏E碾F撵G辗H拈H捻H廿H埝I辇I鲇I蔫I鲶T chu年初K dai年代F dao念叨I de年的D di年底G du年度M hao年号M hou年后G ji年级D年纪E jian年间I kai'shi年开始J lai年来F ling年龄F lun*年轮D mo年末K nei年内M qi年起M qian年前E qing年轻D qing'ren年轻人F shao'you'wei*年少有为D tou念头J zhang年长H zhi年之H年至K zhong年中I zhong'guo年中国K
niang 娘B酿F
niao 鸟A尿F袅H茑I脲I嬲T lei鸟类G long鸟笼J que鸟雀H su尿素N wo鸟窝F
nie 捏E聂G涅H镍H孽H镊H臬I啮I嗫I颞I蹑I蘖I陧I zhe捏着H zi镊子J
nin 您A de您的G hao您好B ke'yi您可以I
ning 宁C凝D拧F柠G咛H泞H狞H佞H聍J甯J bo宁波L hua凝华L jie凝结L jing宁静G ju凝聚K ke宁可J meng柠檬F shi凝视G xia*宁夏M yuan宁愿J
niu 牛9钮D纽D扭E妞G忸I狃I jiao牛角J lang牛郎D lang'zhi'nv牛郎织女M nai牛奶E peng牛棚G rou牛肉F tou扭头I yue纽约E zai'hen'mang*牛仔很忙D zai'ku牛仔裤H zhuan扭转K
nong 农B弄C浓D脓H侬I哝I chang农场E cun农村F cuo弄错I de弄得I du浓度L fu农夫J hou浓厚J hu农户N jia农家H li农历F min农民E tian农田K ye农业G zuo'wu农作物K
nou 耨I
nu 努D怒D奴F弩G孥H驽I胬I fang'de'sheng'ming*怒放的生命D hou怒吼H li努力D奴隶L qi'chong'chong怒气冲冲I
nuan 暖B feng暖风J huo暖和E nuan*暖暖D qi暖气H
nuo 诺D挪F懦G糯G喏I傩I搦I锘J fu懦夫J mi糯米K wei挪威J wei'de'sen'lin*挪威的森林D ya'fang'zhou*诺亚方舟D
nv 女9钕I衄I恧I er女儿E er'qing*女儿情D ge'shou*女歌手D hai女孩D hai'zi女孩子J ming女名F peng'you女朋友F ren女人E shen女神K sheng女生F shi女士F wa女娲G wa'bu'tian女娲补天N wang女王I xing女性F zhen女真M zhu'ren女主人I zi女子E
nve 虐G疟H ji疟疾M
o 哦E噢F喔G yo喔唷I
ou 欧C偶D鸥G呕G殴H藕H瓯H讴I沤I怄I耦I er偶尔G mei欧美N mei'ge'shou*欧美歌手D meng欧盟M ran偶然F ruo'la*欧若拉D yuan欧元M zhou欧洲E
pa 怕A爬A啪E趴E帕E杷G琶G葩G筢I da啪嗒J shan爬山F shang爬上E ya爬呀H zai趴在F
pai 排A拍C派C牌C湃F徘F哌I俳I蒎J cheng排成G chi排斥L chu排除K派出K排出L da拍打H dui排队G dui'dong'wu*派对动物D fang排放J gu排骨F hang排行M hang'bang*排行榜D huai徘徊H lian排练I lie排列G mai拍卖K ming排名J pai拍拍H qi排气N qian派遣K qiu排球F ren派人H she拍摄H shou'ge*拍手歌D shui排水I tou派头J wai排外N xu排序H yan排演J zhao拍照F zhu派驻K zi牌子H
pan 盘B判B盼D攀E叛G畔G潘H蟠H磐H爿H泮I袢I蹒I襻I拚T bie'shi判别式M deng攀登H ding判定I du判读N duan判断E gu盘古G jue判决J wang盼望F wei'bai*潘玮柏D yue'yun*潘越云D zhe盼着G zi盘子F
pang 旁B胖D庞E乓F螃G彷I逄I滂I耪I bian旁边C guan旁观M guan'zhe'qing旁观者清N long*庞龙D xie螃蟹J
pao 跑9泡C炮D抛E袍G刨G咆G狍I庖I疱I匏I脬I a跑啊G bing炮兵I bu跑步F che跑车H dan炮弹H dao跑到E跑道M huo炮火I le跑了F mo*泡沫J mo'su'liao泡沫塑料M pao泡泡K qi抛弃I qu跑去F
pei 配B培D陪E胚E佩E赔E沛G裴H呸I帔I旆I辔I醅I霈I锫J ban陪伴H bei配备H chang赔偿K dai佩戴J fang配方I fu佩服K he配合H jian配件J liao配料H ou配偶K song配送N tai胚胎J xun培训G yang培养H yu培育K zhe陪着J zhi配置H zhou胚轴M
pen 喷D盆D湓J chu喷出G di盆地J ji喷剂F li盆里H quan喷泉I she喷射J shui喷水I shui'chi喷水池J wu喷雾F yong喷涌J
peng 朋A碰C蓬E棚E捧E烹E篷F澎F膨F砰G彭G怦G鹏G抨H硼I堋I嘭I蟛I bo蓬勃J dao碰到F jia'hui*彭佳慧D jian碰见J pai澎湃H peng'hu*碰碰狐D ren烹饪G song'song蓬松松J tiao烹调I you*朋友B you'men朋友们I zhang膨胀I zhe捧着H zhuang碰撞I
pi 皮B批C披D匹D疲E辟E劈F脾F譬G屁G毗G啤G僻G枇G琵G噼G坯H霹H癖H丕H圮I邳I纰I砒I蚍I铍I郫I埤I淠I痞I睥I媲I蜱I罴I貔I鼙I仳I芘I陴J甓J擗T庀T疋T bei疲惫K fa批发M fu皮肤F gu屁股I jia皮夹J jiu啤酒K juan疲倦G lao疲劳H li'pa'la噼里啪啦I lu披露L ping批评H qi脾气H qiu皮球F ru譬如I sa披萨F xie皮鞋H zhe披着H zhe'yang'pi'de'lang*披着羊皮的狼D zhun批准J
pian 片8篇B偏D便D骗E翩G骈I胼I谝I犏I蹁I duan片段J ju骗局K ke片刻I mian片面N pian偏偏J pian'xi'huan'ni*偏偏喜欢你D qu骗取K片区N shi偏食M wen'zhang篇文章J yi便宜F zhang篇章K
piao 漂B票B飘C瓢F缥I瞟I殍I剽I嘌I嫖I螵I bo漂泊J chong瓢虫G dong飘动G fu漂浮I ju票据K liang漂亮C liu漂流K luo飘落I yang'guo'hai'lai'kan'ni*漂洋过海来看你D
pie 撇G瞥G苤I氕I丿T jian瞥见J
pin 品8频C拼C贫D聘F牝I姘I嫔I颦I榀T chang品尝H dao频道K de品德M fan频繁K ge品格K guan*品冠D kun贫困I lei品类N lv频率H ming拼命G pai品牌I qiong贫穷I shuo频数I tu拼图F wei品位J品味K xie拼写H yin拼音F zhong品种M
ping 平8评C瓶C苹D屏E凭E坪E乒F萍G枰I娉I鲆I俜I an平安G ban平板F chang平常F dan平淡K deng平等H fan平凡K fan'de'yi'tian*平凡的一天D fan'zhi'lu*平凡之路D fang平方E fang'mi平方米H fen平分G feng屏风J gu评估I guo苹果E he平和L heng平衡G hu'qiu'yue*平湖秋月D jia评价H jiao平角K jie凭借K jing平静F ju*评剧D jun平均E jun'mei平均每J jun'shu平均数H jun'shui'ping平均水平M kong凭空J lun评论G mi平米N mian平面G min平民K mu屏幕F pang'qiu乒乓球F ping平平G shen评审N shi平时F shu*评书D tai平台G tan平坦I wei评为M xing平行F xing'xian平行线K xuan评选N yi评议M yu评语L yuan平原G zhang屏障J zhe凭着J zheng平整J zi瓶子F
po 破B婆C坡C迫D颇D泼D泊E珀G魄G粕H叵H钋I笸I鄱I皤I钷I bu'ji'dai迫不及待J chan破产N du坡度K hai迫害I huai破坏F jie破解N jiu破旧H la泼剌J lie破裂H men破门K shi迫使I shui泼水G shui'jie泼水节H sui破碎I you颇有K zhe'hao破折号M
pou 剖G掊I裒I
pu 普B铺C扑C葡C蒲E瀑E仆E谱E朴E浦F脯F埔G菩G噗G曝G圃G莆H璞H匍H蹼I溥I氆I濮I镤J镨J攴T攵T bian普遍G bu瀑布F cha普查N da扑打I gong'ying'de'yue'ding*蒲公英的约定D guo扑过H hu铺户I ji普及F jing普京N ke扑克K lu铺路J qu谱曲N ren仆人I sa菩萨N shan蒲扇J shi朴实K shu*朴树D su朴素H tao葡萄D tao'gan葡萄干H tao'jiu葡萄酒G tao'tang'suan'gai葡萄糖酸钙F tao'tang'suan'xin葡萄糖酸锌F tong普通E tong'peng'you*普通朋友D xie谱写K
qi 起6期8气8其9器9奇A七A汽B齐B骑C旗C启C企C弃D漆D妻D棋D琪E欺E砌E契F祈F岂F淇F戚F凄F泣F歧G栖G迄G绮G鳍G杞G沏G祺G麒G崎H琦H祁H乞H憩H脐H岐H畦H柒H讫H亓H芑I屺I汔I圻I芪I俟I萋I耆I桤I蕲I颀I萁I骐I葺I蛴I碛I綮I綦I嘁I蜞I槭I蹊I ba七八G bing骑兵K bu岂不I齐步I起步K che汽车C骑车F chu起初G chuang起床B ci其次F da七大L dai期待H dao祈祷I起到J di启迪K dian起点J dong启动K e企鹅F fei起飞H fen气氛J feng起风M feng'le*起风了D fu欺负I起伏J gan旗杆H ge七个F guai奇怪D guan器官G奇观J hei漆黑G hong起哄K hou气候F hua汽化N huan奇幻K huo期货M ji奇迹G契机M jian期间F其间I旗舰M jie气节I jin起劲I迄今K kan期刊K lai起来9 le起了C li'xiang*七里香D liang凄凉J ma骑马G起码K miao奇妙G mo期末F na奇纳M nang气囊J nei期内I pai棋牌L pao气泡L pian欺骗H qin*齐秦D qiu气球F quan齐全K se'guang*七色光D shang'ba'xia七上八下H shen起身H sheng齐声I shi其实E七十F气使G气势I骑士K启示M奇事N shi'ju祈使句J su起诉K sui七岁G suo其所K ta其他C te奇特G ti气体G tou起头F tu企图K wang期望I wei气味G wen气温F xi气息H xia旗下L xian期限J xiang气象H xie器械G xing七星H ya气压I ye企业G yi起义H奇异I you汽油I yu其余F*齐豫G yuan起源I yue七月F zhi旗帜H气质N zhong其中D期中F起重K zi妻子F zi'xing'che骑自行车F
qia 恰D洽G掐H髂I葜J hao恰好H ke卡壳N qia恰恰I si'ni'de'wen'rou*恰似你的温柔D
qian 前7千A钱A签C铅D牵D浅D潜D迁E歉E欠F遣F谦F乾F嵌F钳G谴G茜H倩H黔H扦H阡H仟H芊I芡I佥I钎I骞I钤I虔I堑I悭I掮I椠I愆I慊I搴I褰I缱I岍I肷I凵T箝T bao钱包G ben'ying*千本樱D bi铅笔E钱币J cai钱财J ding签订I duan前端K fang前方G gu千古J gua牵挂I hou前后G ji'tian前几天J jin前进E jun'yi'fa千钧一发J ke千克G lai前来F li千里I潜力L li'zhi'wai*千里之外D lie前列L mai钱买H mi千米F mian前面C ming签名H neng潜能K nian千年F nian'deng'yi'hui*千年等一回D nian'zhi'lian*千年之恋D niu'zhi'nv牵牛织女N nv'you'hun*倩女幽魂D pai前排I qi前期K qian'que'ge*千千阙歌D qian'wan'wan千千万万I ren前任K san前三I shi前世M shu签署J shui潜水I浅水J shui'yuan潜水员I si'xi*牵丝戏D suo前所I suo'wei'you前所未有J ti前提J tian前天F ting潜艇K tou前头I牵头N tu前途K wan千万E wan'bie千万别I wan'bu'yao千万不要I wang前往I xi前夕J xian前线J浅显J xing前行K xu谦虚H yan前沿I yi千亿K yi'tian前一天I yuan千元N zai潜在N ze谴责M zhan前瞻M zhao前爪I zhe牵着H前者M zheng签证N zi签字K zi'wen*千字文D
qiang 强A墙A枪C抢D腔E蔷G锵G呛G羌H跄H戗I炝I戕I羟I樯I蜣I嫱I镪I襁I锖J丬T bi墙壁F da强大H diao强调I du强度M guo强国K hua强化H jiao墙角I jie抢劫I jing强劲N jiu抢救J jun'zhan'ge*强军战歌D lie强烈H mian墙面J po强迫J ruo强弱J shang墙上E shi强势N shi'jian抢时间N wei蔷薇H墙围J ying强硬K zhi强制J zhuang强壮G
qiao 桥A巧C敲D瞧D悄D乔E翘F侨F峭G窍G锹G俏G跷H鞘H撬H憔H橇H荞H诮H硗I谯I愀I劁I鞒I樵I缲I bian'gu'niang*桥边姑娘D bu'qi瞧不起J da敲打I dong桥洞H he巧合K hu*巧虎D jian瞧见H ke'li巧克力F ke'shu'shu*乔克叔叔D lan桥栏I liang桥梁H men敲门H qi翘起H qiao悄悄E ran悄然L she'yin翘舌音K shou翘首M tou桥头H yi乔伊G zhi乔治I
qie 切A且B怯F茄F窃F惬H妾H挈H锲I郄I箧I cheng切成H chu切除K dian切点M duan切断J er切尔F ru切入M shi切实M zi茄子F
qin 亲8秦C琴C侵D勤D禽E寝G钦H沁H擒H芹H揿H芩H吣I衾I噙I嗪I溱I檎I锓J螓T bi亲笔J dai亲代N fan侵犯I fen勤奋I guo秦国F hai侵害L he亲和H jin亲近I lao勤劳I ling秦岭K lve侵略F mi亲密G qi亲戚F qie亲切G qin亲亲J quan侵权M re亲热J ren亲人H shen亲身J sheng琴声I shou亲手H shu亲属J wang秦王E wei亲为I wen亲吻H yan亲眼I you亲友K zhan侵占M zi亲自E
qing 请5情8清9轻9青9庆C晴D倾D蜻E氢F擎F顷F卿G磬H苘I圊I氰I箐I檠I罄I黥I鲭J謦T bang请帮H bao请保H情报K bian轻便J bu'zi'jin情不自禁I cao青草G chao清朝L che清澈I chen清晨F chu清楚D清除I chun青春I chun'qi青春期K chun'xiu'lian'shou'ce*青春修炼手册D da'jia请大家K dai清代K dan清单J dao倾倒H青岛L dian庆典J feng轻风I gan情感I ge'dui'chang*情歌对唱D hai青海K hua清华M hua'ci*青花瓷D jia请假M jiao请教I jie情节G清洁H jing情景F情境I kong*清空D kuang情况D kuang'xia情况下I lai青睐N lang晴朗G li清理H liang清凉G ling庆龄G mei'su青霉素F ming清明H ming'jie清明节F ni请你E nian青年G nin请您H qing轻轻D清清G qing'di轻轻地E qiu请求D ren*情人D ren'jie情人节F sao清扫H shan青山H shao'nian青少年G shi青石I shuang清爽J shui清水H si*青丝D song轻松G tai青苔H tian*晴天F ting蜻蜓F倾听H tong青铜E wa青蛙D wang*情网D wei轻微H wen请问F xi清晰G清洗H xiang清香I xie倾斜I xin清新H轻信J xing情形H清醒H xu情绪F xuan'ze请选择H yi轻易G yin'yue*轻音乐D zang'gao'yuan*青藏高原L zao清早G zhong轻重K zhu庆祝E
qiong 穷D琼F穹G邛H芎I茕I筇I蛩I銎J跫T ren穷人J
qiu 求8球9秋A丘E邱F蚯F囚G裘H虬H犰H逑I泅I鳅I俅I酋I赇I遒I巯I楸I糗I蝤J鼽J chang球场H dui球队H fen秋分J feng秋风H he求和M ji秋季I jie求解I mi球迷N qian秋千G ri'si'yu*秋日私语D tian秋天D yi'nong*秋意浓D yin蚯蚓H yuan球员M yun球运H zhu求助J
qu 去6区8取8曲B趣B驱E趋E屈E渠F娶F躯F祛G岖H瞿H劬I朐I鸲I蛆I蛐I阒I衢I蕖I觑I磲I璩I龋I诎I蘧I黢I氍I癯I蠼J麴T bie区别H chu取出G去处I dai取代L dao渠道J de取得E diao去掉J dong驱动J du曲度M fen区分F fu屈服J gan躯干J guo去过H hua区划M huo取火J jian区间M jue'yu取决于I kan去看D kan'kan去看看G kuai区块N le去了B取乐J mai去买F na'er去哪儿I na'li去哪里J nian去年F nuan取暖K qi去骑G sheng取胜M shi去世G趋势I wan去玩F wan'ting*曲婉婷D wei趣味I xian曲线I xian'yun'dong曲线运动N xiang趋向K xiao取消E yi'yuan去医院I yu区域H zhai去摘H zhao去找G zhe曲折J zi曲子G zuo去做H
quan 全8权A圈C泉D拳E劝E券F犬F诠G醛G蜷H痊H颧H鬈H荃I畎I悛I铨I绻I筌I辁I犭T ban全班G bu全部E chang全场H cheng全程J dou全都F gao劝告H gu颧骨J guo全国E guo'ren'da全国人大H guo'ren'min全国人民I jia全家F li权利F权力G全力I mian全面G mian'jian'cheng全面建成K mian'tui'jin全面推进L min全民J nian全年I qiu全球G qiu'hua全球化M qu全区N shen全身F sheng全省M shi全是F全市M shi'ai*全是爱D shi'jie全世界G shui泉水G ti全体E ti'yuan'gong全体员工J tou拳头H wei权威J wen全文H xian权限I全县N xiao全校I yi权益I yu全域M yu'tian'xia*权御天下D zhou泉州M zi圈子I
que 确8缺C却C雀D鹊D阙H瘸H阕I悫I榷I bao确保J bei却被K bu却不G dian缺点G ding确定E fa缺乏H kou缺口J li确立K mei'you却没有H qie确切K ren确认G shao缺少I shi确实E却是G缺失K xi缺席J xian缺陷J xin确信H yi'bu'ke缺一不可M you却又G zhen确诊M
qun 群A裙D逡I dao群岛G li群里H ti群体M xing*群星J zhong群众F zi裙子F
ran 然8染C燃D冉H苒I髯I蚺J er然而D hou然后B hou'zai然后再H liao燃料I se'ti染色体I shao燃烧F shao'dan燃烧弹I shi然是F ting然停G
rang 让9壤E嚷E瓤H攘I禳I穰I da'jia让大家K ni让你F nin让您H ren让人E shi'jie'chong'man'ai*让世界充满爱D ta让他E让它F让她G ta'men让他们H wo让我C wo'huan'xi'rang'wo'you*让我欢喜让我忧D wo'men让我们G wo'men'dang'qi'shuang'jiang*让我们荡起双桨D zi'ji让自己I
rao 绕D扰D饶F娆I桡I荛I zhe绕着G
re 热A惹F ai热爱H chuan'dao热传导N dai热带F ge'bang*热歌榜D liang热量G lie热烈I men热门K nao热闹F qing热情F shui热水F shui'qi热水器F xian热线N xin热心H xue热血J
ren 人4认8任9忍C仁E饪F纫G韧G刃G妊G仞H壬H葚H轫I荏I衽I稔I亻T bu'zhu忍不住F cai人才G cheng人称J da人大G de人的A认得J ding认定I dou人都D ge人格I gong人工J gong'zhi'neng人工智能F he任何C人和G he'ren任何人F he'ren'dou任何人都I he'shi'hou任何时候I he'yi'ge任何一个H jia人家D jian*人间F jian'yan'huo*人间烟火D ju人居J jun人均L ke认可J kou人口E lei人类D li人力K lian人脸I liu人流I men人们A men'dui人们对H mian任免M min人民B min'bi人民币F min'fa'yuan人民法院H min'qun'zhong人民群众J min'zheng'fu人民政府G ming任命I qi人气K任期K qun人群F qun'zhong人群中I ran*任然D ren人人H shen人身I人参K sheng人生F sheng'hai'hai*人生海海D shi认识C人事I人士I shi'dao认识到I shi'jian*人世间D shou忍受G shu人数H ti人体F tong认同K tou人头J wei认为C人为G wen人文I wu任务E人物E xian'qi*任贤齐D xin人心F xing人性K韧性K xing'dao人行道I xuan人选J yi任意I yuan人员E zai人在D zao人造H zhan人占H zhen认真F zhen'de'xue*认真的雪D zheng认证M zhi任职K认知M zhong人种J
reng 仍B扔D jiu仍旧G ran仍然D shi仍是J you仍有L zai仍在H
ri 日3 bao日报K ben日本C ben'ren日本人G bu'luo*日不落D chang日常E chang'sheng'huo日常生活G dian日电N han'ge'shou*日韩歌手D hou日后N ji日记F ji'bu日记簿J ji'yue'lei日积月累J jian日间J jun日军I li日历F nei日内K qi日期E qian日前M shi日食M wan日晚M xun日讯N ye日夜H yi日益H yu日语I yu'ge*日语歌D zai日在N zhi日至N zhong日中N zi日子C
rong 容8融C溶D荣D绒E茸E熔F蓉G榕G戎H冗H狨I嵘I蝾I肜T he融和J融合K hua融化G*绒花G熔化I huo荣获N jie溶解G jie'du溶解度L liang容量G mao绒毛G qi容器J rong容容G ru融入J xing荣幸K yao荣耀M ye溶液H yi容易C yi'shou'shang'de'nv'ren*容易受伤的女人D yu荣誉I zi融资K zu'er*容祖儿D
rou 肉B柔C揉E蹂H糅I鞣I he柔和H lei肉类K ruan柔软G
ru 入6如8乳D辱F儒F汝G茹H蠕H褥H洳I铷I溽I蓐I缛I薷I嚅I濡I孺I襦I颥J chang入场I chang'quan入场券J ci如此E guo如果B guo'bu如果不H guo'mei'you如果没有I guo'ni如果你D guo'ni'xiang如果你想I guo'nin如果您H guo'shuo如果说I guo'wo'men如果我们J guo'you如果有J guo'yun'zhi'dao*如果云知道D hai*入海D he如何D jia儒家M jin如今F jing入境M kou入口H qi如其J qin入侵N she入射J shi如实J shou入手K shui入睡I suan'jun乳酸菌F tong如同F xia如下M xuan入选N xue入学K yan*如烟D you如有J yuan*如愿D zhu入驻N入住N
ruan 软B阮H朊T gao软膏F jian软件F lei软肋K
rui 瑞D锐E蕊F睿G芮H蚋I蕤I枘I bu'ke'dang锐不可当L dian瑞典K jiao锐角I shi瑞士I
run 润D闰E hua润滑J se润色H tu闰土F
ruo 弱C若C箬H偌I gan若干J shi若是H you若有H you'suo'si若有所思J yue'liang'mei'lai*若月亮没来D
sa 萨D撒D洒E飒H挲H卅H仨H脎I jiao撒娇J la萨拉G luo洒落H mu萨姆H
sai 赛B塞D腮G鳃H噻I che赛车M er'hao*赛尔号D guo赛过J hou赛后K ma*赛马D man塞满I pao赛跑G shang塞上K shi赛事M wai塞外K zi塞子N
san 三8散B伞D叁H糁I馓I毵J bai三百H bu散步E散布K ceng三层H ci三次H da三大H da'zhan'yi三大战役M dian三点H fa散发G fang三方J fen三分H fen'zhi'yi三分之一J ge三个D ge'yue三个月K geng三更J guo三国H guo'yan'yi*三国演义D ji三级K jia三家K jiao'ban三角板L jiao'xing三角形E jiao'zhou三角洲L kai散开J lun'che*三轮车D nian三年G nian'ji三年级I qian三千H quan'fen'li三权分立N re散热N ren三人L sheng'san'shi*三生三世D shi三十E三是J散失M shi'nian三十年J shi'sui'de'nv'ren*三十岁的女人D si三四G tian三天E tiao三条I wan三碗F wei三位H wen散文H wen'shi散文诗J xia三峡K xiang三项K xing三星N ya三亚M yue三月F zhi'xiong*三只熊D zhong三种H zi'jing*三字经D
sang 桑C丧E嗓E搡H颡I磉J ming丧命I na桑娜E qi丧气I shi丧失J ye桑叶K zi嗓子H zi'teng嗓子疼F
sao 扫C嫂F骚G搔G臊H埽I瘙I缫I鳋T dang扫荡H di扫地L hei扫黑N miao扫描N yi扫一I zhou扫帚M
se 色7瑟F塞F涩H啬H铯I穑I cai色彩G san色散N su色素J
sen 森C lin森林D
seng 僧G
sha 沙A杀C纱E傻E厦F莎F霎G啥G砂G刹G煞G鲨G唼I铩I痧I歃I裟I bu纱布F chang沙场N di沙地H e沙俄N fa沙发F fa'shang沙发上H hai杀害K jun杀菌I la沙啦H沙拉H le杀了G mo沙漠G mo'luo'tuo*沙漠骆驼D sha沙沙G shi霎时H沙石J shi'jian霎时间I si杀死H tan沙滩E tu沙土I yi纱衣G zi沙子J
shai 晒D筛E酾J
shan 山8闪B善C扇C衫C珊E删F擅F陕F杉G膳G汕G煽H赡H潸H讪H姗H跚H苫I芟I疝I舢I缮I剡I骟I鄯I鳝I嬗I膻I蟮I钐I埏I彡T beng'di'lie山崩地裂K bian*善变D chang擅长I chu删除D cun山村I di山地J dian闪电F ding山顶G dong山洞G扇动I山东I dong'sheng山东省L feng山峰H山风J gu山谷I guo闪过K hu珊瑚H hu'hai*珊瑚海D jiao山脚G liang善良J lu山路J mai山脉I mian扇面J po山坡E qiu*山丘D qu山区I que山雀J shan闪闪F shang山上D shi膳食J shui山水J shuo闪烁F tou山头H xi山西J陕西L xing扇形I yang山羊F yao闪耀I yi善意K yi'chun*单依纯D yu善于H yu'yu'lai山雨欲来N zha山楂I zi扇子G
shang 上4商9伤B赏D尚D裳E晌G殇I垧I绱I墒I觞I熵I an上岸H bai上百I ban上班E bian上边I biao商标N bing伤病J bu'qu上不去J cai上菜I ce'suo上厕所F chang商场F上场I che上车F chuan上传F chuang上床F ci上次G de上的A deng上等G di上帝H dian商店E duan上端J fang上方G feng上风J gan'qing'ge*伤感情歌D gou上钩J hai上海F伤害F hai'tan*上海滩D hang上行H hao上好G huo上火F ji上级I商机K jia上家J商家K jiang上将I jie上街J kan上看E ke上课E kong上空H kou伤口G lai上来E le上了C lian上联L liang商量G liu上流N lu上路K mao商贸N men上门I mian上面C nian上年K pin商品E pu上铺I qian上前F上千I qu上去C ren商人H上人K shan上山G shang'xia'xia上上下下J shen上身I sheng上升F shi上市H shu上书K上述M si上司K tai上台I tian上天F tou上头K wei尚未H上尉J wen'jie*尚雯婕D wu上午E商务L xia上下G xia'wen上下文N xian上线N xin伤心F xin'de'ren'bie'ting'man'ge*伤心的人别听慢歌D xin'tai'ping'yang*伤心太平洋D xiu上绣H xue上学B xue'ge*上学歌D yan上演N ye商业F上夜I yi上衣H yi'shou上一首F you上有D上游I yuan伤员G zhang上涨L zhuang上装J
shao 少9烧B稍C绍C梢E勺F哨F捎H邵H韶H芍H艄I劭I苕I蛸I筲I潲I bang梢棒G ci少次H kao烧烤F le少了G liang少量I lin'si少林寺J nian*少年E nian'he'chang'tuan*少年合唱团D nian'jin'shi*少年锦时D nian'shao'nian'zu'guo'de'chun'tian*少年少年祖国的春天D nian'ta'de'qi'huan'piao'liu*少年他的奇幻漂流D nian'ying'xiong'xiao'na'zha*少年英雄小哪吒D nian'ying'xiong'xiao'ne'zha*少年英雄小哪吒D nian'zhong'guo'shuo*少年中国说D nian'zhuang'zhi'bu'yan'chou*少年壮志不言愁D nv少女J shao稍稍K shi少时N shu少数H shu'min'zu少数民族J wei稍微H xi稍息J xian'dui'dui'ge*少先队队歌D xing绍兴K xu少许J ye少爷K you少有I yu少于J zi勺子F
she 设9社A射B舍C摄D舌E蛇E涉E奢F慑G赦H厍I佘I赊I猞I畲I歙I麝I滠J an涉案N bao社保M bei设备H bu'de舍不得H chi奢侈J chu射出G de舍得K ding设定N fa设法G hui社会C hui'guan'xi社会关系L hui'hua社会化K hui'ze'ren社会责任L hui'zhu'yi社会主义G ji设计D射击H舍己I涉及J ji'fang'an设计方案L jian射箭H舌尖K jiao社交J li设立I men射门I qu社区G舍去N shen'chu'di设身处地N shi设施I shi'du摄氏度H tou舌头F tuan社团G xi社戏L xian射线H涉嫌N xiang设想H摄像K xiang'fu'ren*奢香夫人D ying摄影H you设有K zhi设置E
shei 谁B de谁的F dou谁都H
shen 什7身8深A神A伸B甚C审C申E慎F肾F渗F沈F绅F呻G婶G娠G莘H哂I诜I胂I砷I谂I蜃I矧I椹J渖T bao申报M bian身边D cai身材F cha审查I chang伸长H chu伸出E深处H身处I chuan身穿K du深度I fen身份F fen'zheng身份证J gao身高G he深褐H审核I hou身后F hua神话H深化L ji审计M jing神经G jing'xi'tong神经系统I jing'zhong'shu神经中枢N ke深刻G lan深蓝G li审理L me什么7甚么H me'di'fang什么地方G me'dong'xi什么东西F me'dou什么都E me'dou'bu什么都不I me'ne什么呢F me'shi什么事G me'shi'hou什么时候D me'shi'qing什么事情I me'yang什么样F me'yi'si什么意思F mei审美N mi神秘G mo什麽K pan审判H pang身旁I pi审批L qi神气H神奇H qian深浅J qie深切K qing神情G申请G深情J qu身躯I ru深入H ru'gu'sui深入骨髓J ru'ren'xin深入人心M shang身上C shen深深F婶婶F shen'di深深地H sheng神圣K shi审视J*绅士K shou伸手F深受N su申诉N ti身体C审题M tou渗透N wei身为H xian神仙G xin'jian'kang身心健康I ye深夜G yi审议M ying身影K yuan深远L zhen深圳F zhi甚至D zhi'lian甚至连G zhong慎重K zhou神州L zi身子D
sheng 生6声8升B胜B省B圣C盛C剩C绳D牲E笙H甥H嵊I眚I bing生病F chan生产F chan'li生产力L chan'sheng'huo生产生活L cheng生成E声称K chu牲畜J cun生存H da盛大I dan'jie圣诞节E dao声道K di胜地I diao声调J dong生动I er'zhi'zhi生而知之K fen省份K fu胜负I gao升高I guo胜过J han声喊F hua升华L huan生还J hui盛会K huo生活B huo'fang'shi生活方式J huo'huan'jing生活环境H huo'shui'ping生活水平J huo'zhong生活中F ji生机H升级I jiang升降K kai盛开G kong升空J li胜利E省力J生理M lv'qi'meng*声律启蒙D lve省略I lve'hao省略号K ming生命C声明G ming'zhou'qi生命周期L pa生怕H pang声旁N pi'zi*生僻字D qi生气D升起F qi'bo'bo生气勃勃J qian省钱F ri生日B ri'kuai'le*生日快乐F ru'xia'hua*生如夏花D sheng'shi'shi'ai*生生世世爱D shi省市N si生死N su生素J tai生态G tai'huan'jing生态环境J tai'wen'ming生态文明L tai'xi'tong生态系统I wei省委N wu生物D wu'quan生物圈L wu'xue生物学G xia剩下E*盛夏F xia'guang'nian*盛夏光年D xiang声响G xiao生效K ya生涯K yan盛宴K yi生意F yin声音B yu剩余H生于H声誉K生育M zhang生长E zhang'ji'su生长激素L zhen声震H zhi生殖I zi绳子F生字F
shi 是3时4事7示7失7十8实8市8始8使8式8石9师9世9试A视A士A识A食A室A适B势B释B史B诗B驶C施C湿C狮D匙D氏D似D饰D尸E拾E柿E什F逝F誓F蚀G轼G侍G拭G噬G嗜G虱H矢H屎H仕H恃H豕I莳I贳I炻I埘I铈I舐I豉I弑I筮I谥I蓍I鲥I螫I鲺J饣T礻T ba十八E bai失败C ban石板I bi石壁I势必K bie识别K bing士兵G实并H bu时不H bu'ke'dang势不可当I bu'shi是不是E cai食材K石材K cha视察J chang市场E时常H chang'jing'ji市场经济J chang'ying'xiao市场营销I chen时辰H da十大L dai时代E世代I dai'shao'nian'tuan*时代少年团D dai'zhong'guo时代中国L dang适当H dao食道N dao'gua'zhu失道寡助N de似的C式的G使得J di史蒂F实地I湿地M dian试点L du湿度I适度J duo十多E duo'nian十多年I er十二D事儿K er'ge十二个I er'yue十二月F fan师范H示范K fang释放H fei是非H施肥K fen十分C时分H fen'zhong十分钟G fou是否E fu师傅E师父N ge十个F诗歌I gong施工J gong'qiao石拱桥I gu事故E guan试管L guang*时光H guang'hong'liu*时光洪流D guo驶过H hao嗜好J he适合E he'zi'ji适合自己M hou时候9石猴G事后K hua石化N hui石灰J时会M hun'luo'po失魂落魄I ji世纪D实际E十几F石级I时机J市级N ji'shang实际上F jia世家M石家N jian时间A事件E实践G世间K jian'dou'qu'na'er'le*时间都去哪儿了D jian'jing'yan实践经验I jian'mei'hao'yu'ni'huan'huan'xiang'kou*世间美好与你环环相扣D jian'nei时间内J jian'shi'zhong'ni'hao*世间始终你好D jian'zhong实践中M jiang石匠I jiao视角L jie世界B时节H jie'di'yi'deng*世界第一等D jie'ge'di世界各地H jie'shang世界上E jie'shang'zui世界上最H jie'yu世界语I jin使劲G jing石径J jiu十九F jiu'da十九大M ju诗句K juan试卷F jue视觉I ke时刻F kong时空G kuai石块F lan石栏J li十里G势力I实例I实力I视力J li'tao'hua*十里桃花D liu十六F石榴K luo失落M mao时髦K mian'mai'fu*十面埋伏D min市民K ming使命I mo石墨L nei室内K neng势能J nian*十年E nian'qian十年前I pin视频F食品F饰品I pu食谱I qi时期F十七F使其L qiao石桥G qing事情C qu失去F市区J ren使人F诗人I食人J世人K rui石蕊I run湿润I san十三F shang史上F时尚I世上K shang'zhi'you'ma'ma'hao*世上只有妈妈好D sheng师生I shi事实E试试F实实G时时I实施I逝世J实时L史诗L shi'shang事实上I shu实数K shuo实说J si十四F sui十岁G tai时态F石台I tan试探I tang食堂F ti尸体G试题J实体L ting视听M tou石头D tu试图K wai室外J wan十万F wang失望F狮王H wei视为J市委L wo使我F wu食物D事物E十五E事务G失误K wu'de'yue'liang*十五的月亮D wu'lian食物链L xi实习M xian实现E视线G事先J xiang石像I事项L xin失信I xing实行I时兴I施行K时行M yan实验D试验F食盐L yan'shi实验室G yang式样H ye事业F失业G视野M yi十一E适宜H示意I事宜N yi'yue十一月F ying适应H yong使用C适用I食用K实用L yong'yu适用于M you石油G实有J yu始于I食欲K适于L yu'nian十余年J yue十月F失约M zai实在D zai'shi'tai实在是太J zai'tai实在太G zhang师长I市长K zhe试着J zhen湿疹F zheng市政H zhi食指H实质K市值N zhong始终F zhong'xin市中心J zhuang时装J zi狮子E十字G石子I柿子I虱子I识字I zi'wang*狮子王D zong失踪I zu十足H
shou 手8受9收A首A守B售C兽D瘦D寿D授E狩G绶I艏J扌T bei手背I bi手臂F biao手表J cang收藏I ce手册H chi手持K chu售出H ci首次H dao受到D收到F du首都G duan手段H fa受罚H手法J首发N fei收费K ge首个N收割N gong手工G gou收购M guo受过H hai受害K hou售后M hu守护K huan'ying受欢迎G hui收回L huo收获H ji手机B收集G jia售价I jiao手脚I ke授课K li手里E受理N lian收敛K ling首领K liu'dan手榴弹G mai收买H men'yuan守门员I ming寿命I pi首批N piao售票K qing手轻I qu收取N ren首任G ru收入G shang受伤F手上G shi首诗G收拾H手势I shu手术D si寿司F sun受损K suo收缩J tao手套F ti手提E ti'bao手提包H wei首位K收尾N xia手下J xian首先E受限M xian'yao首先要I xiang首相K受降N xie'de'cong'qian*手写的从前D xin守信I xu手续K yao首要H ye首页H yi手艺I受益K收益K ying'xiang受影响M you手游N yu授予J zai受灾N zhang手掌H zhi手指E zhong手中G zhu守住J zhu'dai'tu守株待兔H
shu 书8数8树8属B术B输B熟C叔C述C束C鼠C舒C竖D殊E疏E暑E薯E蔬E署F梳F枢F蜀G墅G淑G恕G赎G曙G抒H孰H庶H戍H纾H漱H塾I沭I姝I黍I秫I倏I菽I摅I毹I腧I澍I殳I bai数百G bao书包E bu'qing数不清G cai蔬菜F chu输出G ci数词E dao疏导M dian书店H e数额K fa书法F fang书房F fu舒服E叔父J束缚M gan树干H gui书柜J hou术后L hua书画K ji书籍G书记H jia暑假F书架G ju数据B ke'he'bei'ta*舒克和贝塔D le输了K li梳理K树立K lian熟练H liang数量E lie数列L lin树林D luo数落J mian书面K mu树木E数目H niu枢纽M nv淑女K qi竖起H qian数千J ru输入D shao树梢H shi舒适F数十K shu叔叔E数数H song输送M tiao薯条F xi熟悉G xie书写G xing属性H xue数学D ya'zi*数鸭子D ye树叶E yin树荫J yu属于E术语K zhi树枝E数值I zhong书中H zhuo书桌F zi数字F zi'ge*数字歌D
shua 刷C耍E唰I shua刷刷N wan刷完H xin刷新N ya刷牙F ya'ge*刷牙歌D zi刷子F
shuai 摔D甩E蟀E衰E帅F率H dao摔倒I jiao摔跤H jun率军N lao衰老J ling率领H qi帅气F xian率先L
shuan 拴G栓H涮H闩H
shuang 双A霜E爽E孀I chong双重J fang双方G huang'lian双黄连F jiang霜降M jiao双脚H jie'gun*双截棍D qu'xian双曲线M sheng*双笙D shou双手E tui双腿H xue'qian'nian*霜雪千年D yan双眼I ye霜叶J
shui 水7谁B睡B说D税E氵T ba'bao'bei*睡吧宝贝D ban'wo'chuang'dang*谁伴我闯荡D chi水池H dao水稻J di水滴G diao'ge'tou水调歌头N fen水分H guan水管K guo水果F hu'zhuan*水浒传H jia谁家I jiao睡觉B水饺F jing水晶K ku水库N li水利J lian睡莲G liang水量I liu水流I mian水面E睡眠H mu'nian'hua*水木年华D neng谁能G水能J ni水泥G ping水平E qian睡前K qian'gu'shi*睡前故事D qian'yin'yue*睡前音乐D shang水上H shou税收N*水手O tang水塘G wu税务L xian谁先G xun'huan水循环L ya水压N ye谁也F yuan水源J zai'wo'shang'pu'de'xiong'di*睡在我上铺的兄弟D zhao睡着F zhi谁知G水质M zhi'dao谁知道H zhong水中E zhu水珠G zi'yuan水资源J
shun 顺B瞬E吮H舜H bian顺便K jian瞬间F li顺利H shi顺势K xu顺序E zhe顺着F
shuo 说6数9烁E硕F朔H妁I铄I搠I蒴I槊I ai'ni*说爱你D ba说罢H bu'chu说不出G bu'ding说不定I chang*说唱I chu说出D chu'lai说出来H cuo说错M da'hua说大话J dao说道F说到H de说得G de'hua说的话H fa说法F fu说服J guo说过F hao说好I hao'de'xing'fu'ne*说好的幸福呢D hua说话D ju'xin'li'hua*说句心里话D le说了E le'zai'jian*说了再见D li说理K ming说明C ming'shu说明书K ming'wen说明文J qi说起H qing'chu说清楚H san'jiu'san*说散就散D shen'me说什么F shi说是E硕士J si说死N wan说完F wo说我F zhe说着F zi'ji说自己H
si 四9思9斯A死A似A司B丝B私C寺E饲F撕F祀F嘶F肆G巳G厮G泗H嗣H兕H汜I姒I咝I驷I鸶I耜I笥I蛳I缌I锶I澌I纟M厶T ben'dao'yue'qiu*私奔到月球D ceng'xiang'shi似曾相识N chou丝绸H chou'zhi'lu丝绸之路K chu四处I chuan四川K da四大J dun斯顿K fa司法J fang四方I ge四个E hao丝毫J hou死后I hu似乎D ji司机F四季G斯基I ji'yu'ni*四季予你D jiao四角I kao思考F ke斯科G le死了E liao饲料N ling司令G ling'yuan司令员J lu思路K*丝路L ma司马H nian四年G思念J qu死去G ren私人G ren'dian'tai*私人电台D san四散J she四射J she'wu'ru四舍五入K shi四十F四是K shi'gu'ren'lai*似是故人来D si丝丝K suo思索J tan斯坦G te斯特G wang死亡F wei思维H wu四五H xia私下J xiang思想G四项M xu思绪H yang饲养H ying'jing'ji私营经济N yuan寺院K yue四月F zhi四肢H zhong四种J zhou四周E zi私自K
song 送9松A宋C诵D耸F讼G颂G怂H嵩H悚H忪I淞I凇I菘I竦I崧J bai松柏I bie*送别K chi松弛K chu送出M dai宋代K dao送到F dong'ye*宋冬野D du诵读J gei送给E hui送回G huo送货K lai送来G liao送料I ni'yi'duo'xiao'hong'hua*送你一朵小红花D qu送去I san松散N shang送上J shu松鼠D ti宋体H xing送行K zhan'you*送战友D zhi松脂G zu'ying*宋祖英D
sou 搜D艘E嗽F嗖G飕H叟H擞H馊I溲I嗾I螋I薮I瞍J锼J cha搜查I chuan艘船H hu搜狐L ji搜集I suo搜索F
su 速A诉B素B苏C俗D肃D宿D塑D溯F稣G簌G酥G粟G夙H涑I谡I嗉I愫I僳I觫I蔌J cheng俗称J da'lv*苏打绿D du速度C du'kuai速度快I hua'shuo俗话说I lian苏联I liao塑料F lv速率N mu'zhe*苏幕遮D ning苏宁N rui*苏芮D shan苏珊G she宿舍F xing苏醒I xing'jie*苏星婕D yang素养L you'peng*苏有朋D yun'ying*苏运莹D zao塑造N zhou苏州I
suan 算9酸C蒜G狻I de算得H nai酸奶F shi算是G shu算数L
sui 随A岁A虽C碎C穗F隧G髓G隋G遂G绥H祟H荽I谇I眭I邃I睢I燧I濉I bian随便F chu随处K dao隧道I de岁的F feng随风G hou随后H ji随机H随即K pian碎片H ran虽然D shi岁时F碎石K shi'sui'di随时随地I shou随手J ta'ba*随它吧D yi随意G yue岁月K yue'ru'ge*岁月如歌D yue'shen'tou*岁月神偷D zhe随着E zhi随之I
sun 孙C损D笋F隼H荪I狲I飧I榫I bin孙膑G hai损害H huai损坏I nan*孙楠D nv孙女I shang损伤K shi损失G yan'zi*孙燕姿D yao'wei*孙耀威D yue*孙悦D zi孙子J
suo 所8索B锁D缩D梭F琐F蓑G唆H嗦H娑I唢I桫I睃I嗍I羧I de所得I duan缩短M hui缩回J neng所能I shang锁上G shuo所说H wei所谓G xiao缩小I xu所需G xue'xiao所学校M yi所以B yi'shuo所以说M yi'ta所以他J yi'wo所以我H you所有C you'ren所有人J you'zhi所有制K zai所在H zhi所知G
ta 他5她7它7塔B踏E塌E挞H蹋H闼H榻H趿I铊I遢I溻I獭I鳎I ceng他曾J de他的9她的B它的B dui他对F hai他还F hui他会E ji塔基G jia他家I jiu他就E ke'yi它可以I men他们8它们A她们D men'dou他们都G men'hui他们会J men'lia他们俩I men'zi'ji他们自己I ren他人F ren'wei他认为I shan'he*踏山河D shang踏上K shi他是D她是E它是E shuo他说D*她说F tai塔台J ye他也F yi'jing他已经G you他又E zai他在D她在E zhi他指I zhi'dao他知道J zi'ji他自己G
tai 太8台9态A抬C泰D胎E苔F汰G肽H钛H酞H邰I薹I炱I跆I鲐I bei台北M bu台布K da太大G deng台灯F du态度G duo太多G er胎儿K feng台风H guo泰国H he太和G he'dian太和殿H ji台基H jiao'yin'yue*胎教音乐D jie台阶H jiu太久J kong太空E ping太平H ping'yang太平洋I qi抬起F qi'tou抬起头G shan泰山G shang台上E shao太少I shi态势N tai太太E tou抬头E wan台湾G wan'sheng台湾省J xia台下J xian苔藓J yang太阳A yang'neng太阳能K yang'xi太阳系G yuan太原N zi太子N
tan 谈B探B叹D滩D坦D碳E坛E毯E潭E炭F摊F贪F弹G檀G痰H谭H忐H昙H瘫H坍H袒H覃H钽I郯I锬J bu'shang谈不上M ce探测G chu探出G chuang*探窗D dao谈到J gang'qin弹钢琴I hua谈话F huang弹簧I ji谈及K jing*谭晶D jiu探究H ke坦克K lan贪婪J le叹了G le'kou'qi叹了口气H li弹力K lian'ai谈恋爱I lun谈论G pan谈判I qi叹气H谈起H qin弹琴J shang滩上F suan碳酸K suo探索G tan谈谈H tao探讨K te'bu'an忐忑不安J wei'wei*谭维维D xi叹息I xian探险I xing弹性J yong'lin*谭咏麟D zi毯子J摊子J
tang 糖C汤C躺C堂C唐D趟F塘F烫F淌F倘G膛G搪G棠G饧I帑I螳I傥I溏I耥I瑭I樘I羰I镗I铴J螗J醣T chao唐朝K chao'yue'dui*唐朝乐队D dai唐代I ge堂哥F gu'la'shan唐古拉山N guo糖果F huo倘或J jiang糖浆F jie堂姐F lao'ya*唐老鸭D li塘里G mu汤姆F niao糖尿N ruo倘若J shi'san'bai'shou*唐诗三百首D yuan汤圆J zai躺在E zai'chuang'shang躺在床上H zhe躺着H
tao 桃C讨C逃C套C掏F陶F萄F淘F涛F滔G绦H韬H洮I啕I饕I鼗J bao淘宝N chu掏出H ci陶瓷N guan陶罐G hong桃红I hua桃花G hua'nuo*桃花诺D li逃离K lun讨论E pao逃跑H pao'ji'hua*逃跑计划D qi淘气H sheng逃生J shu桃树G tai*淘汰M tao陶陶F tao'bu'jue滔滔不绝J tuo逃脱K yan讨厌E zhe*陶喆D zhuang套装H zi桃子F
te 特9忑H忒H慝I铽J bie特别C dian特点E ding特定G lang特朗N lei特雷G qu特区I quan特权L se'she'hui特色社会I shu特殊F xing特性G yi特意K you特有H zheng特征F zhong特种I
teng 腾D疼D藤E滕H誊H chong腾冲M ge'er*腾格尔D kong腾空J tong疼痛G xun腾讯M
ti 题9体9提9替D踢E梯E剃E啼F屉G蹄G惕G剔G逖G涕G嚏H荑I倜I悌I绨I锑I鹈I缇I醍I裼J biao体表J cai题材N chang提倡L chu提出E dai替代K dao提到G gao提高G gong提供D huan替换K hui体会G hui'dao体会到I ji体积G提及I jian体检J jiao提交H lian提炼N mian*体面J mu题目E nei体内J neng体能K qi提起K qian提前H qiu踢球F qu提取J sheng提升J shi提示F tie体贴G tou剃头G wen体温F提问I wen'ji体温计F xi体系I xian体现H xin'diao'dan提心吊胆H xing提醒F体形J yan体验I yi提议I yu体育E yu'guan体育馆I yu'yun'dong体育运动I zao提早J zhi体制J体质L zhong体重F zi梯子I
tian 天6田B填C甜C添D舔F恬H腆H忝I殄I畋I阗I掭J cai天才G chao天朝N di天地G田地G dian甜点H e天鹅L fen天分I fu天赋G fu'zhen*田馥甄D he天和G天河G hei'hei*天黑黑D hou*天后D hua天花K ji田忌F jia添加E jin天津J kong*天空C kong'zhi'cheng*天空之城D lan'lan*天蓝蓝D lu*天路D mei甜美K mi甜蜜H mi'mi*甜蜜蜜D qi天气C qi'yu'bao天气预报F ran天然J ran'qi天然气J rang'zhi'bie天壤之别J shang天上C sheng天生I shi*天使K shu'qi'tan*天书奇谭D tang*天堂J ti天体H tian天天D甜甜I tian'de*甜甜的D wai'lai'wu*天外来物D wen天文G xia天下E xian'bao'bao*天线宝宝D xie填写M ya*天涯I ye田野E yuan田园I zhen天真H zhi'da*天之大D
tiao 条8跳A调B挑C眺G迢G笤H窕H粜H佻I髫I蜩I鲦I祧J龆J chu跳出G dong跳动I gao跳高J geng调羹I jian条件D jian'xia条件下J jie调节J调解N kuan条款M li条理J条例M liao调料I lou'ji*跳楼机D qi'lai跳起来I sheng跳绳F shi条石N shui跳水J ting调停N wei调味K wen条文J条纹J wu跳舞F xin挑衅J xing条形J xuan挑选G ya跳崖N yuan跳远J yue跳跃G条约H zao跳蚤I zhan挑战H zheng调整I
tie 铁A贴C帖G萜I餮I bi'a'tong'mu*铁臂阿童木D ding铁钉J guan铁罐G ji铁剂F lian铁链H lu铁路F si铁丝F xue'dan'xin*铁血丹心D zhe贴着G
ting 听8停A庭C挺C厅D艇D蜓E亭E廷F婷G霆G汀H町H烃H莛I梃I葶I bo停泊I che停车I che'chang停车场F cong听从I dao听到C de听得F de'dong听得懂M de'jian听得见H fang停放K ge听歌F hai*听海D hao挺好K jian听见C jue听觉I le听了E li听力I liu停留J qi'lai听起来G qu听取N shuo听说F shuo'guo听说过I tai'lou'ge亭台楼阁J ting听听F wan听完I wo'shuo'xie'xie'ni*听我说谢谢你D xia停下E xia'lai停下来F xie听写F yuan庭院H zhe听着G zhi停止F zhong听众J zhu停住G zi亭子I
tong 同7通8统A童B痛B铜C筒E桶E桐F彤F瞳G捅H潼H酮H嗵H佟H茼I恸I砼I僮I仝I an'ge*童安格D ban同伴G同班H bao通报N bi同比K bu同步K chang通常D che通车M cheng同城K统称L chou统筹L dao通道H deng同等M fen通分K feng通风K guo通过D hang同行J hong通红H hua童话G通话J ji统计G jia通假N ku痛苦F kuai痛快H lei同类H meng同盟K ming同名I nian*童年G同年I qi同期K qing同情G ren同人J同仁K ri同日N shi同时D同事L shi'hai同时还J shi'ye同时也J su通俗K tong统统J wang通往J xin通信H同心J xin'xie'li同心协力J xing通行I同性M同形N xue同学B xue'men同学们F xun通讯G xun'yuan通讯员G yang同样F*痛仰F yi同一E同意E统一F yi'ge同一个H yi'shou'ge*同一首歌D yong通用I zhi同志D通知F统治G zhi'men同志们G zhong同种J zhuo同桌F zhuo'de'ni*同桌的你D
tou 头7投B透C偷D骰H钭I亠T bao头孢F bao'ke'wo头孢克肟F bu头部J ding头顶F er头儿J fa头发D gu头骨N guo透过H jin头巾I kui头盔I lu透露K ming透明F nao头脑H pi头皮K piao投票H qi透气K ru投入J shang头上D su投诉K teng头疼F tiao头条M tong头痛H tou偷偷G xian头衔N xiang投向I投降L ying投影H yun头晕K zhu投注M zi头子H投资H骰子J
tu 图8土A突B兔B途C涂D徒E吐E秃F凸F屠F钍I荼I堍I菟I酴J an图案G biao图表M bu徒步N ceng涂层K chu突出I di土地G徒弟I dou土豆F er土耳K er'qi'jin'xing'qu*土耳其进行曲D hong'gang*屠洪刚D hua图画F ji突击G jing途径I liao涂料N pian图片E po突破H po'kou突破口J ran突然C ran'de'zi'wo*突然的自我D ran'hao'xiang'ni*突然好想你D rang土壤G shu'guan图书馆F shuo图说N xiang图像K xing图形F zhong途中G zi兔子F
tuan 团B湍G抟H疃I彖I dui团队M jie团结H jie'jiu'shi'li'liang*团结就是力量D ti团体H yuan团圆K团员K zhang团长I
tui 腿A推B退B颓G蜕G褪H煺I bu腿部J ce推测I chi推迟I chu退出H推出I dong推动H hei'su褪黑素F hou*退后D hui退回K jian推荐J jie推介M jin推进G kai推开G li推理J re'tie退热贴F re'yao退热药F shao退烧F shao'tie退烧贴F shao'yao退烧药F suo退缩J xiang推向M xiao推销K xing推行J xiu退休I yi退役I
tun 吞E屯G臀H豚H饨I暾I氽T shi吞噬J
tuo 脱C托C拖D陀D拓F妥F鸵G驮G驼G唾G椭H坨H砣H佗I柝I沱I跎I庹I酡I橐I鼍I箨J乇T沲T ba拖把M diao脱掉G fei'lun*陀飞轮D li脱离H ling*驼铃D luo陀螺E脱落K ma'si'xiao'huo'che*托马斯小火车D mi托米H niao鸵鸟H shan妥善K yan拖延K
wa 哇D娃E挖E袜E蛙E瓦F娲F洼F佤I腽J ha'ha*娃哈哈D jue挖掘H lan瓦蓝J te瓦特N wa娃娃F zi袜子F
wai 外8歪E崴I biao外表M bu外部I ce外侧N chu外出F di外地G fen'mi外分泌N gong外公F guan外观N guo外国E guo'ren外国人G hui外汇N jiao外角J外交K jie外界K ke外科I lai外来J mai外卖F mian外面D mian'de'shi'jie*外面的世界D po*外婆E po'de'peng'hu'wan*外婆的澎湖湾D sun外孙J tao外套F wei外围K xing外形L yu外语K zi外资M zu'fu外祖父E
wan 完9万9晚9玩A碗B弯C湾D豌D挽F顽F蜿G宛G丸G腕G皖G婉H惋H烷H绾H芄I纨I剜I菀I脘I琬I畹I an晚安B an'bao'bei*晚安宝贝D bao晚报N bi完毕J can晚餐F cheng完成C dou豌豆E duo万多J fan晚饭F fang*万芳D fen万分I ge万个I gong完工K gu*顽固D guo万国J hao完好K hao'wu'que完好无缺K hu万户H hua'tong万花筒J hui晚会I挽回K hun*晚婚D jia玩家J jian晚间I jiang*万疆D jiu碗酒H挽救J ju玩具D kuai碗筷F le完了E li万里G li'chang'cheng'yong'bu'dao*万里长城永不倒D liang万辆M ma'qi'yin万马齐喑N mei完美H mei'sheng'huo*完美生活D mu万亩N neng'qing'nian'lv'dian*万能青年旅店D nian万年G ping'fang'mi万平方米I qi晚期H qiang顽强I qu弯曲G湾区K quan完全C quan'bu'tong完全不同J ren万人G shan完善I shang晚上C shang'hao晚上好F shi万事K shou万寿G shua玩耍F shui'qian'shan'zong'shi'qing*万水千山总是情D sui万岁G wan弯弯G wan'de'yue'liang*弯弯的月亮D wan'qu'qu弯弯曲曲I wu万物G xiang万象K xiao玩笑G yan蜿蜒H yi玩意G万亿K万一K yu万余M yuan万元H zheng完整F zhi万支H
wang 王A往A网A忘B望C亡D汪E旺F妄G枉G罔H惘I辋I魍I bei往北H chao王朝I dian网点N dong'cheng*汪东城D er王二H er'lang*王贰浪D er'ni*王二妮D fan往返K fei*王菲D feng*汪峰D gong王宫I guo王国G he'ye*王赫野D hong网红N hou往后H王后I ji忘记E jia'er*王嘉尔D jie*王杰D jing'wen*王靖雯D jun'kai*王俊凯D lai往来J le忘了F li'hong*王力宏D luo网络F luo're'ge*网络热歌D ming'quan*汪明荃D mu'niang'niang王母娘娘G ning'mei*枉凝眉D qian往前H qing'shui*忘情水D qiu网球E qu望去G shang往上F网上G shi往事J shi'sui'feng*往事随风D su'long*汪苏泷D wai往外F wang往往F汪汪H wang'dui'li'da'gong*汪汪队立大功D xia往下F xiao'min*汪小敏D xin'ling*王心凌D xin'ping*王馨平D yang'bu'lao亡羊补牢M ye网页N yi网易N you网友K网游M yuan*王源D zhan网站F zhe望着D王者M zheng'liang*王铮亮D zhi网址M zi王子G
wei 为5位7未A围A微A味A尾B威B卫B委B维B危C伟C违D唯D胃D喂D谓E苇E魏E慰E猬E巍F桅F伪F薇F纬F畏F蔚F韦G尉G萎G惟G潍G偎G渭H娓H炜H玮H圩H帷H帏I闱I沩I逶I洧I涠I诿I猥I隈I葳I嵬I韪I痿I煨I鲔I艉J囗T軎T ai'chi'kuang*为爱痴狂D ba尾巴C bei'de'qing'chun*违背的青春D bi未必M bo微博K bo'lu微波炉F ceng未曾K cheng未成L chi维持I ci为此H da伟大E da'fu'xing伟大复兴M dao味道D du纬度J维度L er维尔J fa违法H fa'fan'zui违法犯罪L fa'xing'wei违法行为K fan违反H fang潍坊N feng微风G威风H gan桅杆G guan围观J微观L gui违规M hai危害I he为何I hu维护G hui委会H hun未婚K ji危机J违纪M ji'chu为基础I jin围巾F jing未经I ju畏惧K kong为空G唯恐H lai未来F lan蔚蓝H*卫兰I le为了C le'bi'mian为了避免J le'rang为了让J li威力I li'an*韦礼安D lian威廉G liang微量N min为民K ming威名K nan为难I neng未能I ni为你F ni'si威尼斯F nin为您H qiang围墙F qu委屈I quan维权N rao围绕H ren为人F ru'xuan*魏如萱D ruo微弱G shen'me为什么B shen'me'bu为什么不F shen'me'hui为什么会J shen'me'yao为什么要G sheng卫生F为生G sheng'jian卫生间F sheng'su维生素K sheng'wu微生物J shi卫士H tuo委托K wei*微微G wen慰问K wo'men为我们G xian危险D xiao微笑F xie威胁G xin微信F xing卫星G xiu维修M yan威严H yao胃药F yi*唯一F you唯有K yu位于E yuan'hui委员会E zhe围着G zhi位置D为止F为之I zhi'shu未知数H zhong'xin为中心J zhu为主H zhu'ti为主体J zhu'yao为主要M zhuang伪装I zhun为准M zi'ji为自己H
wen 问6文6闻C温C稳C纹D吻D蚊G雯H紊H汶H刎H瘟H璺I玟I阌J ben文本I bie*吻别D bu稳步M cha温差L dao问道F di温迪H ding稳定G ding'xing稳定性L du温度E du'ji温度计L gu稳固K hao问好I问号J he温和G吻合I hou问候I hua文化E hua'yi'chan文化遗产J jian文件C ju文具F问句H ju'he文具盒I lv文旅N ming文明F闻名G nuan温暖D qing温情N rou*温柔F si'bu'dong纹丝不动I ta问他E ti问题B文体K wen问问F wen'de'xing'fu*稳稳的幸福D wo问我F wu文物J xian文献J xin温馨K xue文学G xue'jia文学家I yi文艺H yi'fu'xing文艺复兴M zhang文章E zhong文中H zhou温州N zi文字D蚊子J
weng 嗡E翁F瓮H蓊I蕹J weng嗡嗡G
wo 我4窝C握D卧D沃D蜗E喔G涡G倭H莴H挝H肟I幄I渥I斡I龌I硪J ai'bei'jing'tian'an'men*我爱北京天安门D ai'ni我爱你H ai'ni'zhong'guo*我爱你中国D ba我把D bu我不B bu'nan'guo*我不难过D bu'zhi'dao我不知道F cai我才G dang'shi我当时J de我的9 de'hao'ma'ma*我的好妈妈D de'mi'mi*我的秘密D de'tian'kong*我的天空D de'xin我的心G de'zu'guo*我的祖国D dou我都E dui我对E er沃尔L fa'xian我发现I ge'ren我个人I gua倭瓜K guo我国D hai我还D he我和E he'wo'de'zu'guo*我和我的祖国D hen我很E huai'nian'de*我怀念的D hui我会E jia我家E jian我见G jiu我就C ju莴苣J jue'de我觉得E kan我看C ke'yi我可以F li窝里F ma我妈I mei我没E mei'you我没有F men我们7 men'bi'xu我们必须H men'de'ai*我们的爱D men'de'shi'guang*我们的时光D men'de'tian'ye*我们的田野D men'dou我们都F men'dou'shi'hao'hai'zi*我们都是好孩子D men'hui我们会H men'jiang我们将G men'jiu我们就E men'ke'yi我们可以F men'lia我们俩I men'shi'gong'chan'zhu'yi'jie'ban'ren*我们是共产主义接班人D men'xu'yao我们需要J men'yao我们要G men'ye我们也H men'yi'qi我们一起H men'ying'gai我们应该G men'zi'ji我们自己I nang窝囊J neng我能E niu*蜗牛F niu'yu'huang'li'niao*蜗牛与黄鹂鸟D qu我去G ren'wei我认为G sheng我省N shi我是D卧室F我市M shi'yi'ge'fen'shua'jiang*我是一个粉刷匠D shi'yi'zhi'xiao'xiao'niao*我是一只小小鸟D shou握手K shuo我说D wo喔喔H xi'huan*我喜欢E xi'wang我希望F xiang我想C xin'li我心里H yao我要C yao'de'xing'fu*我要的幸福D ye我也D yi'jing我已经G yi'wei我以为I yi'zhi我一直I you我又E yuan'yi*我愿意D zai我在C zhe握着H zhi'dao我知道F zhi'zai'hu'ni*我只在乎你D zhu握住H zi'ji我自己E
wu 五9无9物9午9舞B屋B务B误B武B雾C乌D污D伍D呜E巫E吴F吾F悟F梧G侮G芜G坞G晤G勿G骛G鹉G恶G妩H诬H戊H捂H蜈H兀H唔H钨H婺H毋H圬I仵I邬I杌I呒I迕I庑I怃I忤I浯I牾I焐I寤I痦I鹜I鋈I鼯I芴I阢T bai五百G*伍佰H bi无比H bu无不K cai五彩H can午餐F cha误差K chang无偿J da五大J dao舞蹈F误导K ding屋顶E fa无法E fan午饭F feng无风J无缝K ge五个F geng五更J gong武功K guan无关G五官M guan'jin'yao无关紧要I gui乌龟F han武汉L hou午后I hua雾化F hua'qi雾化器F hui误会I jia'ke'gui无家可归H jia'zhi'bao无价之宝J jian物件J jiao五角G午觉I jie误解I jing'tian'ze物竞天择N ke无可J乌克N ke'qun*吴克群D lan'ba'tuo'de'ye*乌兰巴托的夜D lan'tu'ya*乌兰图雅D li屋里E物理F无力G li'bian'hua物理变化K li'shu无理数K li'xue物理学H liao无聊F liu五六H物流J lu'mu'qi乌鲁木齐M lun无论D lun'ru'he无论如何H mai雾霾F mei'jia'lian物美价廉H mei'zi'jiang*乌梅子酱D ming'de'ren*无名的人D nai无奈N neng'wei'li无能为力I ni污泥J nian五年G niang*舞娘D pin物品G po巫婆G qi武器I qi'long*吴奇隆D qi'xian*巫启贤D qian五千I qing无情J qing'feng*吴青峰D qiong无穷G qiong'wu'jin无穷无尽I ran污染F ran'wu污染物J ren无人G ru侮辱J sheng无声F shi五十G武士M shu无数F武术I shui午睡F污水K si五四J无私K si'kai*伍思凯D song武松D su'li'jiang乌苏里江N sui五岁H suo无所G suo'wei无所谓I tai舞台E ti物体E tiao'jian无条件N wei五位H wen*无问D wu呜呜H xi无锡I xian无线F无限G xian'dian无线电H xiao无效K xing五星I五行K无形K xing'hong'qi五星红旗I xiu'zhi无休止J xu无需N ya乌鸦G yan'liu'se五颜六色I ye物业K ye'yuan'qu*午夜怨曲D yi无疑G无意H五一I yin'liang'pin*无印良品D ying五英H yu'fei*吴雨霏D yuan务员H yue五月F yue'tian*五月天D zhi物质E zhong雾中H物种J zhuang武装I zhuang'li'liang武装力量J zi屋子E物资I zun*吴尊D zuo五座G
xi 西8喜9洗B系B习B吸B希B细B戏B息B席C溪C析C惜D稀D夕D悉D蟋E膝E袭E牺E晰E嘻E隙F嬉F锡F昔F媳F烯G熄G淅G熙G兮G曦H熹H奚H犀H徙H硒H玺H禧H汐H羲H皙I饩I郗I唏I浠I觋I铣I阋I翕I葸I舄I粞I屣I禊I蜥I僖I螅I隰I樨I檄I醯I穸I菥J舾J蓰J鼷J矽T欷T ai喜爱E ban'ya西班牙G bao细胞D bei西北G bo'li'ya西伯利亚I bu西部G ce西侧N fa洗发J fang西方H feng西风N fu西服J吸附L gai膝盖G gan'jing洗干净J gua西瓜F guan习惯F ha*嘻哈D hai'qing'ge*西海情歌D hao喜好J hong'shi西红柿F hu西湖I hua细化M huan喜欢B huan'chi喜欢吃I huan'ni*喜欢你D ji袭击H jie细节H jin'ping习近平J jin'ping'xin习近平新L ju戏剧F喜剧F ju'zhi'wang*喜剧之王D juan席卷N jun细菌G kan细看H la希腊H希拉H li溪里G lian洗脸F lie系列G liu溪流G nan西南H ni悉尼I细腻J qu*戏曲K吸取K que喜鹊D ru吸入K sha西沙H sha'qun'dao西沙群岛H shao稀少J sheng牺牲F西省L shou洗手F吸收F shou'ge*洗手歌D shou'jian洗手间F shu系数H shua戏耍J shua'shua*洗刷刷D shuai蟋蟀F shui戏水I溪水J si细丝H su习俗I ti'li'qin西替利嗪F tong系统E wang希望C wang'neng希望能I wei细微K xi细细G嘻嘻H xin细心M ya西亚G yan吸烟H yang西洋H夕阳I yang'yang*喜洋洋D yang'yang'yu'hui'tai'lang*喜羊羊与灰太狼D yang'zhi'ge*夕阳之歌D yao西药F yi洗衣G yi'fu洗衣服I yi'ji洗衣机F yin吸引F yin'li吸引力K you'ji*西游记D yu细雨H细语J西域L yuan戏院I yue喜悦H zang西藏I zao洗澡F ze细则J zhi细致J zhuang戏装I西装K zhuo吸着J
xia 下5夏B吓D虾D峡E霞E辖F狭G瞎G侠G瑕G暇G遐H匣H柙I狎I硖I黠I罅I厦K ba下巴K ban下班F chang狭长J che下车G chen下沉H chuang下床I ci下次I de下的C吓得G di下地H fa下发K fang下方K gong'fu下功夫K gu峡谷J hu吓唬J hua下滑H ji夏季G jiang下降G ke下课F lai下来A le下了C lie下列F ling下令H luo下落K men厦门L mian下面C qian下潜N qu下去D辖区M ren吓人H ri夏日J shan*下山D shou下手I tian夏天D tou下头G wu下午D xiang下乡K xue下雪F ye夏夜I yi下一C yi'bu下一步L yi'ge下一个G yi'shou下一首F yi'zhan'tian'hou*下一站天后D you下游I yu下雨D zai下载H zhai狭窄M zhou下周H
xian 现7线8先9县9鲜B险B限B显B仙C闲D陷D献D宪D嫌E衔E弦E纤E掀F腺F羡F馅F咸F贤G痫G舷G娴H藓H冼H酰H苋I岘I氙I锨I祆I籼I涎I蚬I猃I跣I鹇I跹I暹I燹I霰I莶I筅J ba先把G bing馅饼G chang现场H chang'ban*现场版D cheng县城N chu现出F cun现存J dai现代D dai'hua现代化G dai'she'hui现代社会H de显得F du限度M fa宪法F feng先锋I gei'ai'li'si*献给爱丽丝D guan县官G hong鲜红F hou先后J hua鲜花G huo现货N jie衔接J jin现今H现金H先进I jing陷阱J仙境K li'ti线粒体M lu线路H显露J mei鲜美I ming鲜明G mu羡慕H nen鲜嫩I nv仙女G qi掀起K限期K qi'ni'de'gai'tou'lai*掀起你的盖头来D qian先前I qu先驱H quan线圈L ran显然H ru陷入G san闲散I shang线上F sheng先生C shi显示E现实G先是H suo线索L tian先天M tiao线条G wei纤维K wei'su纤维素M xi纤细H xia线下L xian显现I xiang现象F xing现行L先行N xue鲜血J yan鲜艳G yi现已K you现有J zai现在A zai'yi'jing现在已经H zhang县长M zhi限制H zhu显著H zhuang现状K zi*弦子D
xiang 想7相8像8向8象9项A响A香A乡A箱B享C详C橡E祥E翔E镶F湘F厢G襄G巷G芗I饷I庠I缃I飨I鲞I骧I葙J蟓T ai相爱J ban'fa想办法J bi相比I想必K bu'dao想不到H cha相差J chang香肠H chen相称J cheng相乘I chu相处J cun乡村E cun'yin'yue*乡村音乐D dang相当E dang'yu相当于H dao想到D de'yi'zhang相得益彰M deng相等E di向敌G dong向东G du响度M dui相对G dui'lun相对论M dui'yu相对于M fa想法E fan相反G fan'shu相反数I fu相符K gang香港E ge像个G guan相关F guo想过I he祥和N hu相互F ji相机F相继K jian相见J jian'de'xiao'lu*乡间的小路D jiao香蕉F相交I jie相接I jin相近I ju相聚K相距N le想了F le'xiang想了想H lian项链I相连J lin相邻J lve详略L mao相貌J mu项目F ni想你F nian想念G pei相配I pen'pen香喷喷K pi橡皮F qi想起D响起F香气H qi'lai想起来H qian向前D镶嵌K qin乡亲F qing详情I qu想去F ri'kui向日葵F shang向上F shang'pa向上爬J sheng响声F*相声G shi像是E相识I shou享受G si相似G ti'bing'lun相提并论H tian香甜H tong相同E相通H wai向外I wang向往I wei香味F wo'zhe'yang'de'ren*像我这样的人D xi详细H xia乡下F向下G xiang想象D想想H想像K xiang'li想象力I xin相信D xing象形F yao想要F ying相应J响应L yong享用K you享有K yu相遇I享誉K yun'duan*向云端D zhe想着G向着J zheng象征G zhi'dao想知道H zhu相助K zhuang相撞J zi箱子E
xiao 小4笑9消9校A效B销C晓E啸F宵F萧F肖F哮G淆G孝G潇G硝G箫G逍G嚣G霄H筱H枭H枵I哓I骁I崤I绡I魈I削I a'qi*小阿七D bai小白D bai'chuan*小白船D bai'tu*小白兔D bai'yang*小白杨D bao'bei*小宝贝D bei'lou*小背篓D ben'di'ping硝苯地平F bian小编K cao小草F ce'zi小册子H chai'hu小柴胡F che小车H cheng'gu'shi*小城故事D chi小吃J chou*消愁D chu消除K dao笑道F de晓得K ding'dang*小叮当D du消毒L er小儿H er'an'fen'huang'na'min小儿氨酚黄那敏F fang消防H*小芳I fei消费H fu校服J gou小狗E gu'niang小姑娘G gui校规K guo效果G hai小孩D hai'zi小孩子E hao消耗H小号I hong'chen*笑红尘D hong'mao*小红帽D hu小狐F hu'dui*小虎队D hua笑话F消化G hua'dao消化道M hua'yao消化药F huan小獾G huang'qi*萧煌奇D hui销毁K huo小伙F huo'ban小伙伴G huo'ban'men小伙伴们I huo'zi小伙子G ji小鸡F消极J ji'bi'bi*小鸡哔哔D ji'kuai'pao*小鸡快跑D jia'huo小家伙H jie小姐H jing'teng*萧敬腾D jiu'wo*小酒窝D kang小康I kang'she'hui小康社会K ke'dou'zhao'ma'ma*小蝌蚪找妈妈D le笑了E le'xiao笑了笑H li效力I li'yu'li'xian'ji*小鲤鱼历险记D lian笑脸H liang小梁H销量K long小龙M long'ren*小龙人D luo'hao*小螺号D lv效率I ma'bao'li*小马宝莉D ma'guo'he*小马过河D mai小麦H mao小猫F mao'lv*小毛驴D mei'man*小美满D mei'ren'yu*小美人鱼D men校门I mi小米J mi'mi笑眯眯I mie消灭G mo消磨J na*笑纳D nan'hai小男孩E niao小鸟D nv小女F nv'hai小女孩G pang小胖G peng'you小朋友F pi削皮J pin*小品D ping'guo*小苹果D qi'e*小企鹅D qiao小巧K qing'wa*小青蛙D qiu小丘H qu小区F小曲I校区N rong笑容H sa潇洒K sheng笑声G shi小时C消失E小事I shi'hou小时候E shi'nei小时内I shou销售F shou'la'da'shou*小手拉大手D shou'pai'pai*小手拍拍D shu小数F shu'dian小数点I shuo小说E song'shu*小松树D ti'qin小提琴G ti'qin'qu*小提琴曲D tiao'wa*小跳蛙D ting小艇F tu小兔F tu'zi'guai'guai*小兔子乖乖D wei小微M wu'ya'ai'ma'ma*小乌鸦爱妈妈D xi消息E小溪E xia小虾G xiang肖像K xiao小小E xiao'shuo小小说M xin小心D xin'yi'yi小心翼翼I xing小型I xing'xing小行星M*小星星N xing'yun*小幸运D xiong小熊F xiong'wei'ni*小熊维尼D xue小学D xue'sheng小学生F ya小鸭F ya'tou小丫头J ya'xuan*萧亚轩D ya'zi*小鸭子D yan'yao消炎药F yan'zi*小燕子D ye'qu*小夜曲D yi笑意K效益K ying效应J yu小鱼E小雨G小渔G小于H yu'sha'sha*小雨沙沙D yuan校园F zhang校长F zhe笑着E zhe'shuo笑着说G zhen小镇G zhen'gu'niang*小镇姑娘D zhi小智B zhu'pei'qi*小猪佩奇D zhuan小传N zi小子K zu小组H
xie 写8谢B些B鞋B协C斜C械D歇E谐E胁F携F泻F泄F邪F屑F蟹F懈G蝎G卸G挟H榭I血I偕I绁I勰I亵I渫I燮I楔I撷I缬I薤I獬I邂I廨I瀣I躞I榍J chu写出F dai携带H dao写道H de写的D di鞋底I*谢帝J ding协定K fa解法M gei'huang'huai*写给黄淮D hui协会G jing写景M le写了F lou泄露J qi泄气J shang协商J shen'me些什么F shou携手N tiao协调I ting'feng*谢霆锋D tong协同L xia写下F xiao些小F xiao'dong*解晓东D xie谢谢B xie'ni谢谢你F xin写信L yi协议I zhe写着G zhu协助K zi写字F鞋子F蝎子H zi'tai写字台I zuo写作F协作L zuo'ye写作业B
xin 新6心6信7欣D辛D薪F馨F芯G衅G锌G鑫H昕H忻H囟I寻I歆I忄T ban新版K bu'liao'qing*新不了情D che新车H cheng新城N chun新春K dai信贷N de新的C心得M de'xin'tiao*新的心跳D de'yi新的一J di心地E心底K dong心动K fang新房I feng信封G ge'bang*新歌榜D guan新冠K hao信号I hua新华K jia'po新加坡I jian信件I jiang新疆H kai新开J ku辛苦F ku'le辛苦了F ku'zi*新裤子D lai信赖H lang新浪L li心里D心理H lv心率F mu心目K neng'yuan新能源L nian新年F nian'hao*新年好D nian'kuai'le*新年快乐F niang新娘I pian芯片F pin新品N qi新奇I qing心情G qu新区M ren信任F新人M shang欣赏F心上J sheng新生I shi'dai新时代I shi'ji新世纪K shou新手N si心思H寻思I tai'ruan*心太软D teng心疼I tian'you信天游M tiao心跳I tou心头I tuo信托N wei欣慰K wen新闻F wen'hua新文化L wen'ji'zhe新闻记者J xi信息C欣喜H xi'lan新西兰J xi'ruo'kuang欣喜若狂J xi'she'hui信息社会M xian新鲜E xiang心想F信箱M xiao'qi*辛晓琪D xin信心G xing新型L新兴M xue'guan心血管M yang*信仰N yi新衣H心意I ying新颖I yong信用H yu新雨J信誉M yue'tuan*信乐团D zang心脏F zang'bing心脏病G zeng新增I zheng'cheng新征程L zhi心智K zhong心中G zhong'guo新中国H
xing 行7形8星8性9型9兴A醒B幸C姓C刑D杏D腥G邢G猩H悻H硎H荇H陉I荥I惺I擤I bie性别J bu'xing行不行F chen星辰I chen'da'hai*星辰大海D cheng形成E行程H de性的E dong行动E fa刑法J fen兴奋D fu幸福F ge性格F guang星光I hao幸好I he性和H hong're猩红热N hua杏花I hui行贿J ji星级M jia性价N jin行进F jun行军J kong*星空H lai醒来F le醒了G li行李H ming姓名G性命H neng性能I pang形旁N qi星期B兴起I qi'er星期二F qi'liu星期六F qi'ri星期日F qi'san星期三F qi'si星期四F qi'tian星期天F qi'wu星期五E qi'yi星期一F qie行窃K qing*星晴D qu兴趣E qu'ban兴趣班F ren行人F sheng行省N shi行驶E形式F形势G姓氏H行使H刑事K行事K shi'an'jian刑事案件M shu杏树H tai形态H ti形体I wang兴旺K wei行为G xiang形象G xing星星D行星E xing'dian'deng*星星点灯D yi行医J yu'xin'yuan*星语心愿D yun幸运E zhe行者I zheng行政E zheng'bu'men行政部门M zheng'ji'guan行政机关G zheng'qu行政区I zhi性质G兴致I zhi'bo'bo兴致勃勃I zhong'hui兴中会L zhou行舟M zhuang形状E zou行走F zuo星座L
xiong 熊C雄C兄D胸D凶D汹G匈G chu'mo*熊出没D di兄弟F e雄鹅G凶恶I huai胸怀K kou胸口I mao熊猫F mei兄妹G meng凶猛G nu匈奴K pu胸脯I qian胸前I tian'ping*熊天平D wei雄伟H yong汹涌H yong'peng'pai汹涌澎湃J
xiu 修8休C秀D羞D袖E绣F锈F嗅F朽H岫I咻I庥I貅I馐I溴I髹I鸺J bu修补F gai修改C hao修好K jian修建G修剪K li修理G秀丽I lian修炼N lian'ai'qing*修炼爱情D mian休眠N shen修身I shi修饰J xi休息D xian休闲M xing修行N yang修养K zhu修筑H zi袖子G
xu 许9序A需A须B续B虚D绪D徐E蓄E叙F吁G恤G絮G戌H旭H嘘H墟H栩H酗H胥H诩H婿H盱I洫I顼I勖I溆I煦I蓿I糈J醑J畜L bing'long*徐秉龙D duo许多A duo'ren许多人G fei*许飞D gou虚构I guan'jie*许冠杰D jia虚假K jia'ying*徐佳莹D jiu许久J ke许可G ke'zheng许可证J liang*徐良D mu序幕M mu'ye畜牧业M ru'yun*许茹芸D ruo虚弱H shan恤衫H shu序数J叙述J shu'ci序数词K song*许嵩D wei*许巍D xia许下J xiao'feng*徐小凤D yao需要B须要J zhi'an*许志安D
xuan 选9宣C旋D悬E绚F炫F轩F喧F玄G渲G眩H萱H璇H癣H漩I泫I铉I谖I楦I暄I煊I痃I碹J儇J揎T镟T ba选拔N bu宣布E cheng宣称N chu选出H chuan宣传H ding选定J du宣读I gao宣告H gou选购N gua悬挂I ju选举G li绚丽G li'duo'cai绚丽多彩H lv旋律K mu*旋木D ni*悬溺D qu选取M ran渲染K rang喧嚷J shou选手J xiang选项F ya悬崖H yan宣言K yao炫耀H yong选用J yuan轩辕M ze选择D zhuan旋转F
xue 学7雪A血C削E穴F靴G薛H谑I踅I鳕I泶T bai雪白F bu'hui*学不会D cheng学成K dao学到I di雪地G fei学费K gao雪糕F guan血管I hao学好K hong'dan'bai血红蛋白N hua雪花H hui学会E jia学家C jian削减J jiang血浆N kai'qi*薛凯琪D ke学科G li学历M liu血流N luo'xia'de'sheng'yin*雪落下的声音D mao'jiao*学猫叫D po血泊I qi学期G rong'hua*雪绒花D ruo削弱K se血色K shan雪山H sheng学生B sheng'men学生们J shu学术K shuo学说H tang学堂K血糖L wei学位G wen学问G xi学习C xi'bao血细胞L xi'yin'yue*学习音乐D xiao学校B xiao'ban血小板N xiao'men'kou学校门口F ya血压M ye血液H yuan学院G学员M zhe学者H zhi'qian*薛之谦D zhong'song'tan雪中送炭M
xun 询B寻C迅D训D逊D讯E循E巡E熏F旬G汛G勋G驯H殉H荀H薰H徇I荨I洵I峋I浔I恂I埙I巽I曛I鲟I窨I蕈I醺I獯J huan循环H lian训练F qi汛期L qiu寻求J shi巡视N su迅速E wen询问F zhao寻找D
ya 呀C牙C鸭C压C雅D亚D芽D鸦E崖E丫E讶E衙E涯F押F蚜G哑G娅G轧G伢I迓I岈I揠I垭I氩I睚I琊I吖I砑I桠I痖T chi牙齿F chong蚜虫G hei雅黑H li压力G ma亚麻H miao'zhu'zhang揠苗助长N pian鸦片J pian'zhan'zheng鸦片战争J po压迫I qiang压强I que'wu'sheng鸦雀无声H suo压缩J suo'kong'qi压缩空气M tou丫头G ya呀呀J yi衙役F压抑J zhou亚洲F zi鸭子E
yan 眼9言A颜B演C盐D烟D验D严D研D沿D燕D岩D厌D延D炎D淹E艳E掩E雁E焰E宴E咽F鼹F檐F蜒G阎G衍G焉G堰G奄G嫣G腌H谚H砚H晏H彦H妍H唁H闫H俨H偃H胭H芫I酽I兖I滟I恹I郾I崦I阉I琰I筵I焱I湮I鄢I罨I魇I餍I谳I赝I厣J讠T菸T an延安K bian演变I cao烟草K chang延长J演唱K chu演出D cong烟囱K fa研发J fan厌烦H ge严格G guang眼光I hai沿海H he*言和J hong嫣红J hou咽喉I hua演化I烟花L hua'yi'leng*烟花易冷D huang'zi'sun炎黄子孙J hui宴会I ji演技K jiang演讲J岩浆L jiao眼角K jin严谨K严禁M jing眼睛B眼镜G jiu研究C jiu'ren'yuan研究人员H jun严峻I kan眼看G lei眼泪F li严厉G眼里G艳丽I liao颜料F lun言论I mi严密L mo淹没G qian眼前E qiu眼球I re炎热F se颜色D se'ge*颜色歌D shen眼神H延伸J shi岩石E掩饰K shuo言说J演说J si淹死H su严肃F tao研讨M tu沿途I wei'wen*阎维文D wu烟雾H厌恶I xi演戏G xia檐下I xian沿线N xing言行K xu延续J yan奄奄J yao'gao眼药膏F yao'shui眼药水F yi演绎K yu言语G烟雨M yuan*演员E zhe沿着E zheng验证G zhi研制I颜值N zhong严重D眼中I zhu眼珠H zi燕子D zou演奏G
yang 样7阳9羊A养B洋B扬C杨C央C氧C仰C痒F秧G漾G疡G鸯H殃H佯H烊H炀I徉I泱I怏I鞅I恙I蛘I ben样本I cheng养成I cheng'lin*杨丞琳D cong*洋葱G de样的B guang阳光C hang央行N he'su*杨和苏D hua氧化F jiao仰角M juan羊圈H kun*杨坤D lao养老K li阳历F mei杨梅F mian仰面I mu仰慕H pei'an*杨培安D qi氧气G仰起G qian'hua*杨千嬅D qun羊群H rou羊肉F sheng养生L shi样式K央视N仰视N shu杨树H tai阳台F tao杨桃G wang仰望I wo仰卧G yang扬扬H洋洋H yang'de'yi扬扬得意I yu'ying*杨钰莹D zhi养殖L zhou扬州K zi样子D zong'wei*杨宗纬D
yao 要5摇A药B腰C耀D咬D邀D钥D遥D吆F妖F肴G谣G姚G窑G瑶G舀G尧H窈H幺H夭H曜H爻H杳H珧I徭I鹞I繇I鳐I轺I崾J ba要把D bai摇摆G bei'na*姚贝娜D bi要比H bu要不F bu'ran要不然J bu'yao要不要F cai药材H dao要道J de要得N dian药店F gao药膏F gun*摇滚I hai要害H hao要好G hao'hao要好好J he吆喝G huang摇晃G jin要紧G kan要看G kong'qi遥控器F lan'qu*摇篮曲D le摇了F le'yao'tou摇了摇头I me要么F ming要命J pian药片F pin药品K pu药铺J qian要钱H qing邀请E qiu要求C qu要去E ren要人H shi要是C钥匙D shi'san*尧十三D shui药水F shuo要说G si要死H su要素J suan腰酸N tou摇头E tou'huang'nao摇头晃脑H wan药丸F wu药物F xiang要想E药箱F yan耀眼I yao摇摇E yong要用F you要有E yuan遥远G yuan'de'ta*遥远的她D yue邀约K要约M zai要在F zhi'dao要知道H zhu'yi要注意K zuo要做F zuo'dao要做到J
ye 也7夜9叶9业A爷B野B页B液C耶F冶G椰H烨H邺H腋H掖H曳H噎I晔I揶I谒I靥I铘J bei也被I*叶蓓J bu也不A cai野菜G can野餐F ceng也曾K de'di'qi'zhang*夜的第七章D de'gang'qin'qu*夜的钢琴曲D dou也都F fen夜分N hao也好G hen也很F hua野花G hua'xiang*野花香D hui也会G ji业绩K jian夜间H jiang也将J jie业界N jiu也就F ke也可G kong夜空H kong'zhong'zui'liang'de'xing*夜空中最亮的星D li夜里E mei也没C mian页面E nei业内M neng也能G pian叶片K qian'wen*叶倩文D qu*夜曲D rang也让K sheng野生H sheng'dong'wu野生动物J shi也是D shou野兽H suan叶酸F tai业态M ti液体G tu野兔H wai野外I wan夜晚E wu业务I xiao夜宵F夜校I xing夜行K xu也许D yao也要F ye爷爷B ye'pao'de'cha*爷爷泡的茶D ye'ye'ye*夜夜夜夜D you也有D zai也在G zhu业主M zi叶子C
yi 一2以6已8意8衣9医A义B易B议B移B异B艺B依B亿B疑C益C遗C蚁D椅D宜D忆D伊D仪D役D疫E姨E翼E谊E乙E溢F抑F毅F亦F译F矣F颐F倚G弈G咦G羿G胰G屹G夷G绎G逸G驿G沂G裔G懿G奕H怡H邑H熠H壹H漪H弋H咿H贻H诣H彝H迤H刈H圯I旖I钇I苡I呓I佚I诒I怿I峄I佾I饴I薏I轶I挹I眙I悒I埸I揖I铱I猗I痍I翊I翌I噫I肄I缢I蜴I翳I臆I镒I殪I劓I嶷I黟I癔I舣I酏I欹J瘗J镱J衤T an议案K ba一把D ba'zhua一把抓H bai一百D bai'duo一百多G ban一般D*一半E bao一包F医保N bei一杯E一倍H已被J bei'zi一辈子H ben一本C ben'shu一本书F ben'zheng'jing一本正经H bi一笔G bian一边B一遍E以便J bo一波N bu一部E一步E bu'bu一步步J bu'fen一部分F bu'xiao'xin一不小心I bu'yi'bu一步一步H ce一侧I ceng一层E chan遗产H chang一场D异常G宜昌M chu一处G chuan遗传G ci一次B依次H以此M ci'ci一次次I da一大E一打H da'li意大利E dai一袋F一带G一代I dai'yi'lu一带一路J dan一旦H dao一道E移到G一刀K dao'su胰岛素F di易地I dian一点B dian'dian一点点H dian'er一点儿C dian'ye'bu一点也不I ding一定B ding'hui一定会G ding'neng一定能H ding'yao一定要D dong移动E dong'bu'dong一动不动G du一度H duan一段D duan'shi'jian一段时间F dui一对E一堆G dun一顿F duo一朵E er一二H fa依法G一发I fan一番H fang一方G以防J fang'mian一方面L fen一份E一分G fen'qian*一分钱D fen'zhong一分钟H feng一封G feng'xin一封信G fu衣服C一副E一幅F fu'zhi'ming*以父之名D ge一个7 ge'duo一个多I ge'ge一个个F ge'jin一个劲I ge'ren一个人C ge'xiao一个小D ge'xiao'shi一个小时I ge'xing'qi一个星期H ge'yue一个月G gen一根D gong一共F gu一股F遗骨J gu'lu一骨碌J han*遗憾G hao一号K he议和M he'tuan义和团L he'yuan颐和园H hou以后C hui一会B议会I hui'er一会儿B hun'yi'su*一荤一素D huo疑惑H ji以及E一级I遗迹K jia一家D一架H jia'ren一家人K jian一件D一间E意见E jian'mei*一剪梅D jian'shi一件事G jian'shi'qing一件事情I jiao一角G一脚H移交K jing已经A意境J jing'bei已经被J jing'you已经有G jiu依旧G ju一句B依据H一举J ju'hua一句话F juan一卷I kai'shi一开始I kan一看C kao依靠H ke一棵D一颗E一刻G kou一口E kou'qi一口气G kuai一块B kuan一款M la伊拉J lai以来F依赖I lang伊朗N lei一类F li一粒F毅力I lian一脸N liang一辆F liao医疗G liu遗留J一流J liu'yan一溜烟K lou一楼K遗漏M lu一路F lu'shang一路上H lu'shang'you'ni*一路上有你D lu'sheng'hua*一路生花D lu'shun'feng*一路顺风D lu'xiang'bei*一路向北D lun一轮H议论I lun'wen议论文M lv一律I mei一枚F men一门H mi'xian一米线M mian一面D以免N miao疫苗K min移民H ming一名E mo一抹K mu'yi'yang一模一样I nan疑难K nei以内H nian一年C nian'ji一年级G nian'yi'du一年一度I pi一匹G一批H pian一片B一篇E pian'hun'luan一片混乱I ping一瓶G qi一起A一齐F仪器H一汽M一期N qi'lai一起来J qi'qu一起去H qi'zou'guo'de'ri'zi*一起走过的日子D qian以前C一千F qian'ge'shang'xin'de'li'you*一千个伤心的理由D qian'nian'yi'hou*一千年以后D qie一切D qie'dou一切都F qing疫情J quan一圈F qun一群D ran依然G毅然J ren一人F ren'min以人民M ren'min'wei以人民为M ri一日H ru'ji'wang一如既往J se以色K shan一闪H shang衣裳E以上G shen一身G sheng一声C医生C一生G sheng'bu'keng一声不吭H sheng'he'qiu*一生何求D sheng'jun益生菌F sheng'yuan益生元F sheng'zhong'zui'ai*一生中最爱D shi意识F一是G一时G仪式G一世I衣食J已是M shi'dao意识到G shi'zhu'xing衣食住行K shou一首F一手H shu艺术C shu'jia艺术家G shuang一双C shun'jian一瞬间H si意思B一丝G伊斯J si'bu'gou一丝不苟J si'lan'jiao伊斯兰教M sou一艘G suo一所G ta'hu'tu一塌糊涂J tai一台H tang一趟G tao一套F ti一体I议题K tian一天A tiao一条B ting一听G tong一同J tou一头E tu意图I tuan一团G tuo依托K wai以外F*意外G wan一万F一碗G亿万K wang以往I遗忘J wei一位B以为D意味G一味J wei'zhe意味着H wen疑问F wen'ju疑问句H wu义务F衣物M wu'suo'zhi一无所知J wu'yi'shi一五一十J xi'lie一系列I xia一下B以下F xia'zi一下子F xian一线K xian'shen'shou一显身手J xiang一项E一向H意向N xiao一小E一笑H xiao'jiang'hu*一笑江湖D xiao'qing'cheng*一笑倾城D xie一些B xin一心I xing一行G xiu'ge*一休哥D xue医学G yan一眼E yang一样A yang'hua'tan一氧化碳L yang'qian'xi*易烊千玺D yao医药J ye一夜E一页F ye'zhi'qiu一叶知秋I yi意义F一一G yi'xi'bie依依惜别N yong'jun'jin'xing'qu*义勇军进行曲D you已有G yu异于J抑郁M yuan医院E议院H亿元I意愿K yue一月F ze一则H zhang一张C zhao依照I zhen一阵D zhen'feng一阵风H zhi一只B一直B一致F一支F意志H医治I遗址K抑制M zhi'dao一直到G zhi'mei'you一直没有J zhi'shou一只手G zhi'yu以至于J zhong一种B zhou一周H zi椅子E一字H zu一组F zuo一座C
yin 音9因9引B银C印C隐C阴C饮D荫E吟F蚓F茵G姻G殷G淫G尹H寅H胤H瘾H垠H吲I茚I喑I洇I氤I堙I狺I铟I鄞I夤I霪I廴T bi隐蔽G cang隐藏G ci因此E dao引导H diao音调J du印度F du'yang印度洋L er因而J fa引发J印发N guang银光H guo因果L hang银行F hao引号K he银河I hua印花J huan隐患M jie音节I jin引进I jiu饮酒I lai引来I le'hui音乐会H li引力I liang音量F阴凉K liao饮料G lin*银临D man隐瞒L mou阴谋N qi引起F que'shi'ting*音阙诗听D ru引入I shi饮食G shu因数H shua印刷H shui饮水K si隐私I su因素I tian阴天F tian'kuai'le*阴天快乐D wei因为A wei'ai'qing*因为爱情D wei'ni因为你I wei'ta因为它F因为他F因为她I wei'ta'men因为他们H wei'wo因为我F wei'wo'men因为我们I xiang音箱F印象G音响H xiang'shen'ke印象深刻J xing隐形K xing'de'chi'bang*隐形的翅膀D xiu'mei*殷秀梅D xu音序L yin隐隐H yin'yue'yue隐隐约约J ying阴影I yong引用L yu阴雨I yue音乐C隐约H zhang印章J zi银子I
ying 应8英9影9营B迎C硬C映C赢C婴E盈E鹰E蝇F莹F颖F樱F莺F萤G荧G鹦G萦H膺H瑛H颍H缨H茔I郢I嬴I嘤I媵I蓥I楹I滢I撄I罂I瀛I璎I瘿I潆J bang英镑E bi硬币H chi英尺H cun英寸H dang应当F de赢得F di营地H du硬度M dui应对K er婴儿F feng迎风J fu应付G gai应该C gai'zen'me应该怎么M ge'lan英格兰G guo英国D ji应急L jian硬件K jie迎接F lai迎来I li盈利K pian影片F shan'hong*映山红J sheng应声J shi影视L shi'jin'qu*影视金曲D shou营收N tao樱桃F wen英文I wen'ge*英文歌D wu鹦鹉F xiang影响D影像K xiang'li影响力I xiong英雄E yang营养H ye营业F影业K yong应用G英勇J you应有I yu英语D yuan影院G yun应运N zai应在G zao营造K zhao映照H zi影子F
yo 哟F唷H
yong 用4拥C勇C永C泳D涌E佣F庸G咏G俑G雍H踊H甬H蛹H恿H痈I邕I喁I墉I慵I壅I镛I臃I鳙I饔I bao*拥抱G bie永别J bu永不I can用餐K chang用场K che用车J chi泳池H chu用处H涌出N dian用电G e*咏鹅D gan勇敢E gong用工K hu用户B拥护H ji拥挤H lai用来F le用了G li用力G liang用量K pin用品I qi*勇气F ren用人M sheng用绳H shi勇士J shou用手F shui用水I tu用途H xin用心N xin'liang'ku*用心良苦D yao用药L you拥有E yu用于E用语G勇于K yuan永远E
you 有4又8游9由9友A右A邮B油B优B悠D尤D幽D幼E犹E忧E诱E佑F黝G柚H酉H釉H攸H呦H卣I侑I囿I疣I宥I莠I莜I莸I铀I蚰I蚴I鱿I猷I蝣I牖I鼬I尢I铕J bei又被J bi右臂J bian右边F bing有病H bu'shao有不少H ce右侧K cheng有成H又称M ci由此I dai有待K de有的A de'ren有的人H di邮递G di'yuan邮递员G dian有点E优点I du有毒L duo有多D duo'da有多大G duo'me有多么J duo'shao有多少E er幼儿H er'yuan*幼儿园F fang有方M gan有感I ge有个C guan有关D guo有过H hai有害H hao友好F又好K he有何K hen'duo有很多F heng有恒N hong'ming*游鸿明D hua油画H hui优惠J ji有机E邮寄I ji'dui'ge*游击队歌D ji'ge有几个F ji'hui有机会G ji'wu有机物J jia'zhi有价值I jian邮件E jiu悠久M ju邮局F有据L ke游客F ke'li'lin*优客李林D ke'neng有可能G kong有空G lan游览J le有了C游乐K le'chang游乐场F le'yuan游乐园F li有力F有礼F有理G有利G li'shu有理数I li'yu有利于H liang油亮H优良J liang'ge有两个F lv忧虑I mei优美G mei'you有没有F men友们J ming有名G mo幽默H na'xie有哪些I neng又能J neng'li有能力G piao邮票G qi尤其F有气I油漆I qian有钱G qing友情J qu有趣D quan有权I ren有人B诱人I ren'he有任何G ren'shuo有人说G ru有如H犹如H shan友善K shen'me有什么C sheng有生F有声G sheng'zhi'nian*有生之年D shi有时C又是E优势G有事H有识N shi'hou有时候E shou右手G shu有数J suo有所G wan游玩K wang有望N wei有味H有为K尤为M wen'ti有问题J wu有无H xi游戏D有喜J xi'yin'yue*游戏音乐D xi'zhong游戏中J xian悠闲I有限I优先J xiang邮箱H xiao有效F xiao'qi有效期I xie有些C xie'ren有些人H xing有幸K xing'qu有兴趣J xing'sheng'zhi有性生殖M xiu优秀G xu有序H xu'duo有许多E yan右眼H yao又要H yi有一9有意G友谊G有益H优异I yi'ci有一次E又一次G yi'dian有一点H yi'ge有一个C yi'ge'gu'niang*有一个姑娘D yi'si有意思H yi'tian有一天D yi'wei有一位F yi'xie有一些F yi'yi有意义K yi'zhi有一只E yi'zhong有一种F yong有用D游泳E you又有G悠悠H yu由于E犹豫H有余J游鱼J优于K yu'bu'jue犹豫不决I zha油炸J zhe有着G zheng邮政I zhi尤指H优质I有志J幼稚K油脂M zhong有种K zhu'yu有助于J
yu 鱼A雨A语A与A于A玉C遇C育C余C预C宇C域C渔D欲D羽D浴D愉D予D誉E愈E娱E裕E瑜E喻E御E寓E於E郁E狱F豫F愚F榆F屿G舆G禹G逾G瘀G驭G淤G臾H渝H峪H虞H迂H俞H毓H芋H钰H煜H昱H隅H萸H盂H谕H伛H纡H妪I聿I欤I饫I妤I禺I竽I俣I圄I雩I狳I谀I圉I庾I阈I揄I嵛I鹆I腴I觎I瘐I蜮I鬻I龉I蝓I窳I燠I鹬I舁I蓣J窬J馀O肀T an预案M bei预备G bing语病M ce预测G cheng'qing*庾澄庆D chuan渔船G ci与此K于此K dao遇到E de'yin'ji*雨的印记D di雨滴H dian雨点E diao语调K ding预定I预订J e余额N fa语法F fang预防G fu渔夫H gan'you鱼肝油F gao预告J gong与共N gou鱼钩H hai遇害H hang'yuan宇航员H ji预计J雨季L jia愈加I jian*遇见J预见M jiao余角K jing预警L语境L ju语句N*豫剧O ke'wei*郁可唯D kuai愉快E le娱乐G lei鱼类G liao预料I long'gui'zi'yao*御龙归字谣D lun舆论M mao羽毛E mao'qiu羽毛球F mi玉米F min渔民G mou*预谋D nan遇难K nong愚弄J qi预期H与其H语气J qi'ci语气词M quan*羽泉D ren余人N rou鱼肉F san雨伞F shang遇上I sheng*雨声D shi于是C浴室E玉石K shi'wo于是我I shu余数J shui雨水G suan预算M tang鱼汤H tian*雨天D wang欲望N wen语文F xi预习F xi'tan*虞兮叹D xu语序K xue雨雪M yan语言D预言J yi雨衣F yi'zhi'xia*雨一直下D yin语音F yue预约J愉悦K zhong与众K zhou宇宙D zhou'chang'wan*渔舟唱晚D
yuan 远9元9原9园A圆A员A院A愿B源B援D缘E怨E渊F袁G猿G冤G辕G鸢H鸳H苑H媛H垣H沅I爰I垸I鼋I掾I瑗I塬I箢I橼I螈I眢I bao元宝N ben原本H chang*原唱D cheng远程N chu远处E原处H chuang原创M chuang'bang*原创榜D dan元旦F di远地G园地H原地H源地N fang远方H fen缘分K gong员工I hang远航M jia原价N jin远近L lai原来C li园里D原理H远离I lian圆脸J liang原谅H liao原料H lin园林I man圆满I qian元钱G qu园区K quan圆圈H shi原始H院士M远视N su元素H tiao远眺J tou源头J wang愿望H远望H wen原文H xian原先J xiao院校L xiao'jie元宵节F xing圆形H原型K ya'wei*袁娅维D yang远洋K yi愿意E yin原因E you原有J原油N you'hui*园游会D yu源于H yuan远远F圆圆F ze原则G zhang院长K zhou'lv圆周率J zhu援助G圆珠H zi院子D原子G zi'he原子核J zi'li院子里E zu远足G
yue 月4越9约A乐B阅C跃D曰E悦E岳F粤F刖I钺I樾I龠I瀹J ban'xiao'ye'qu*月半小夜曲D bing月饼H chan月产I chu月初I da越大F ding*约定H du阅读E dui乐队G duo越多F fa越发H fen月份F约分L fu乐府M gao越高H guang月光E guang'zou'ming'qu*月光奏鸣曲D guo越过F han约翰F hao越好J hui约会K jing月经M ju*越剧D lai'yue越来越D lai'yue'da越来越大I lai'yue'duo越来越多G lai'yue'shao越来越少J li阅历K liang月亮C liang'dai'biao'wo'de'xin*月亮代表我的心D liang're'de'huo*月亮惹的祸D liang'zhi'shang*月亮之上D mo约莫J nan越南I pu乐谱J qi乐器H qiu月球F qu乐曲F shu约束I tai月台H tan月潭H wei约为I xia月下K ya'wan*月牙湾D yu*粤语D yu'ge*粤语歌D yu'jing'dian*粤语经典D zhan约占K zheng'ling*乐正绫D zhong月中L
yun 运A云A允D匀E韵E晕E孕F蕴F耘G陨G酝H熨H芸H狁I纭I昀I郓I郧I恽I韫I筠I殒I愠I氲I cai云彩G chen匀称I dong运动C dong'hui运动会H dong'yin'yue*运动音乐D dong'yuan运动员G duo*云朵F fu孕妇N he运河G云和K jing匀净J liang云量K nan云南K qi运气G shi陨石J shu运输G song运送I suan运算H tou'zhuan'xiang晕头转向J xing运行J xu允许F yong运用H zai运载J zhuan运转I zuo运作J
za 杂C砸F咋G咂H匝H扎I拶I ban'er杂拌儿I wu杂物I zhi杂志G杂质K
zai 在4再8载9灾D栽D仔E哉F宰F崽H甾I bu再不H chang在场I chao在朝H ci再次H在此J dao再到K du在读L再度N du'chong'xiang'feng*再度重相逢D fen再分L hai灾害I hang在行H hu在乎I jia在家D jia'shang再加上J jian*再见B jian'li'xiang*再见理想D jiao在教H lai再来H na在哪C na'yao'yuan'de'di'fang*在那遥远的地方D nan灾难H nei在内J qi在其J qu再去G sheng再生H sheng'neng'yuan再生能源L shi再试H shou在手G shu栽树I shuo再说G ta在他D wai在外F wo在我B xi'wang'de'tian'ye'shang*在希望的田野上D xian在线G ye再也E ye'bu再也不H ye'mei'you再也没有H yi在一B在意G yi'ci再一次H you再有J yu在于H zhe在这B载着H zhong栽种J载重J zhong'liang载重量M
zan 赞D咱D暂E攒G簪I昝I糌I錾I瓒I趱I cheng赞成G mei赞美J men咱们D men'cong'xiao'jiang'li'mao*咱们从小讲礼貌D shang赞赏K shi暂时I tan赞叹J ting暂停F tong赞同K yang赞扬I zhu暂住J
zang 脏D葬E藏F赃H奘H臧H驵I xi藏戏G
zao 早A造A枣C糟D遭D燥E皂E灶E澡E噪E躁F藻G凿G蚤G唣I an早安B can早餐F cao早操H chen早晨D cheng造成F chuan造船K dao遭到G dian早点F fan早饭F fu造福I gao糟糕G he枣核E jiu早就G la糟啦G qi早期H shang早上E shang'hao早上好F sheng噪声H shou遭受H shu枣树F wan早晚H xing造型M yi早已H yin噪音I yu遭遇I zai早在J zao早早J zhi造纸G zi枣子H
ze 则A责B择C泽D啧H仄H昃H迮I帻I笮I舴I箦I赜I guo则国G ren责任E ren'xin责任心J shi则是K
zei 贼D
zen 怎8谮I de怎的J di怎地I me怎么A me'ban怎么办E me'hui怎么会G me'hui'shi怎么回事I me'kan怎么看K me'neng怎么能G me'shuo怎么说H me'yang怎么样B me'zuo怎么做F neng怎能K yang怎样C
zeng 增A赠E憎G锃H罾I缯I甑I da增大H duo增多J jia增加E jin增进L qiang增强H song赠送H su增速L tian增添I wu憎恶J yi'ke*曾轶可D yu赠予I zhang增长G zhang'lv增长率L zhi增值L增殖N
zha 炸D扎D喳E眨E蚱F诈F栅F渣G榨G铡G楂H闸H札H乍H柞I咤I吒I砟I揸I哳I痄I齄T dan炸弹I gen扎根J hui炸毁K ji炸鸡F lan栅栏G pian诈骗K shi扎实L yan眨眼H yao'bao炸药包G ying扎营J
zhai 摘D债E宅E窄F寨F斋H瘵I砦T quan债权M债券N xia摘下G yao摘要K
zhan 站9战9展A占C粘E沾F盏F绽F詹F斩F湛F瞻F蘸G毡G崭G栈G旃I谵I搌J bi占比L chang战场I che战车I di占地J ding'jie'tie斩钉截铁I dou战斗E guo战国H hui展会N huo战火N ji战机K ju占据G kai展开F lan展览G lan'hui展览会I li站立H ling占领H lve战略I pin展品K qi'lai站起来F sheng战胜H shi战士D展示G shu战术N tai站台K xian展现J yan展演K yang瞻仰J yi战役H yong占用L you战友G占有L zai站在C zhang站长K zhe站着F zheng战争E
zhang 长9张9章B掌C账D丈D障D涨D仗E胀F漳F帐F杖F彰G樟H璋H仉H幛I獐I嶂I瘴I蟑I鄣J嫜J ai障碍H bei长辈J bi'chen*张碧晨D cheng长成I chu长出F da长大D长达K dan账单H de长得E dong'liang*张栋梁D fu丈夫E涨幅N guan长官I guan'li'dai张冠李戴K guo'rong*张国荣D hao账号F he漳河G he'xuan*张赫宣D hong'liang*张洪量D hu账户M hui'mei*张惠妹D jia涨价K jie章节H*张杰I jing'xuan*张敬轩D lao长老K le涨了F lei*张磊D liang'ying*张靓颖D peng帐篷I qing'fang*张清芳D shao'han*张韶涵D sheng掌声G shi'jian长时间F tie张贴K wo掌握G xian'sheng张先生F xiao长效M xin'zhe*张信哲D xue'you*张学友D ya'wu'zhao张牙舞爪H ye*张也D yi'xing*张艺兴D yu*张宇D yu'sheng*张雨生D yuan*张远D yue长约H yun'jing*张芸京D zhen'yue*张震岳D zhi'lin*张智霖D
zhao 找9照A着A招C朝C赵C召E罩E爪E肇F钊G兆G昭G诏H沼H笊I啁I棹I biao招标N bu'dao找不到E chu找出E chuan*赵传D dai招待I dao找到D feng着风G ge找个H gu照顾F guo赵国G hu招呼F hui找回K huo着火F ji着急F召集J kai召开H kan照看I le找了I lei*赵雷D liang照亮G liao照料I ming照明H pai招牌H peng'you*找朋友D pian照片E pin招聘K shang招商L she照射J sheng招生M shi肇事J wang赵王E xiang'ji照相机I yang照样H朝阳J yao照耀G ying'jun*赵英俊D zhe照着F
zhe 这5着6者8折B哲F遮F浙F蔗G褶H辙H蜇I柘I谪I辄I蛰I锗I赭I磔I鹧I摺T ben'shu这本书G bi这笔H bian这边J bu这部F bu'dian'ying这部电影I cai这才I chang这场H chi折尺K ci这次D de者的G dian这点H die折叠H duan这段I折断J dui这对H er这儿D fang'mian这方面I fen这份F gai遮盖I ge这个A ge'ren这个人H ge'shi'hou这个时候I ge'shi'jie这个世界J ge'wen'ti这个问题F hua这话I hui'er这会儿J ji这几G ji'ge这几个I jia这家G jia'huo这家伙J jian这件E jian'shi这件事F jian'shi'qing这件事情I jiang浙江I ju*谪居D ju'hua这句话G kou折扣J kuai这块H kuan这款L lei这类H li这里B li'mian这里面J li'you这里有J liang这两F liang'ge这两个H liang'zhong这两种M me这么C me'da这么大G me'duo这么多F me'shuo这么说H me'zhe这么着H ming这名J mo折磨I pian这篇F这片H qun这群K san'ge这三个K she折射K shi这是A这时C着实I shi'hou这时候D shi'jie'na'me'duo'ren*这世界那么多人D shi'wo这是我E shi'wo'men这是我们G shi'yi'ge这是一个G shou这首G shui着水H ta着他D tao这套K teng折腾J tiao这条E tiao'lu这条路H wei这位E xian折线J xiang这项G xie这些B xie'dong'xi这些东西K xie'ren这些人F xie'wen'ti这些问题J xue哲学K yang这样A yang'shuo这样说I yang'yi这样一F yang'yi'lai这样一来J yang'zuo这样做H ye这也G yi这一B yi'ci这一次H yi'dian这一点G yi'nian这一年H yi'qie这一切G yi'tian这一天G zhang这张F zhi这只E这支I zhong这种C zhong'fang'shi这种方式I zhong'qing'kuang这种情况I zuo这座E zuo'cheng'shi这座城市J
zhei 这B
zhen 真9阵B镇B珍C震C针C振D诊E侦F圳F枕F贞G榛G臻H斟H甄H朕H疹H砧H桢H帧H祯H轸I胗I鸩I畛I赈I蓁I缜I箴I浈I稹J ai真爱K bang真棒F bao珍宝H cang珍藏H cha侦察K cheng真诚I de真的C de'ai'ni*真的爱你D di阵地F ding镇定F ding'zi'ruo镇定自若J dong震动G振动I duan诊断N dui针对H fen振奋I fen'shu真分数M ge真个H guan贞观M guan'zhi'zhi贞观之治N gui珍贵G han震撼I jia真假M jing震惊G镇静H jun真菌H kong真空J li真理H liao诊疗N long'fa'kui振聋发聩M ni*甄妮D qie真切K qing真情K ren真人H rong阵容N shang镇上E shi真是D真实F suo诊所K tan侦探I tian'dong'di震天动地J tou枕头F xi珍惜J xiang真相G xin'ying'xiong*真心英雄D xing振兴K ya镇压M zhen阵阵H zheng真正E zhi针织K zhu珍珠G zi阵子J
zheng 正7整9证A政A争B征C筝C蒸D睁D挣E症E郑E拯F怔G徵H铮H峥H钲H狰H诤I bi正比I bi'li正比例J can正餐H ce政策F chang正常F chao争吵G dang正当G政党J dian正电L duo争夺K duo'bian'xing正多边形K fa蒸发I fang正方E fang'xing正方形E fen'duo'miao争分夺秒H fu政府D征服K gai整改L ge整个D ge'ren整个人I gui正规K hao正好F he整合L ji征集K正极M jian证件K证监N jie整洁F jiu拯救G ju证据F jun*郑钧D li整理G liu蒸馏N lun争论H mang正忙G mian正面G ming证明E qi整齐G蒸汽I qi'ji'che蒸汽机车J qian挣钱I qiao正巧I qie正切L qiu征求H qu争取H quan政权H证券K que正确B ru正如I shi正是E正式G证实G shou征收M shu整数G正数I ti整体H tian整天F wei政委H wen正文I wu正午I政务K xiang正像J争相L xie政协K xiu'wen*郑秀文D yao正要G yi正义I争议N yi'jian*郑伊健D yue正月H yun'long*郑云龙D zai正在B zai'jin'xing正在进行M zha挣扎G zhao征召J zheng整整G zheng'qi'qi整整齐齐J zhi政治E整治L zhi'hua*郑智化D zhong正中G郑重I zhong'ji*郑中基D zhou郑州M zhuang症状K
zhi 只7知7之8纸A直A指A至B制B置B值B支B治B质B志B织B址B止B植B枝B职B致B智C执D蜘D殖D脂D汁E旨E吱E肢E秩E芝F掷F稚F帜F滞G郅G侄G祉G窒H挚H炙H酯H峙H趾H芷H栀H卮H豸I帙I枳I栉I祗I陟I胝I咫I贽I桎I轾I埴I鸷I痔I跖I蛭I雉I痣I骘I彘I摭I踬I踯I觯I忮I轵I絷J黹J夂T膣T a织啊H ai'li'si*致爱丽丝D an治安K ban值班K bei植被K biao指标M bing治病I bo直播K bu织布I支部J bu'guo只不过G bu'ji织布机J chang职场N cheng支撑G制成H织成H之称K之城K chi支持E直尺J chu之处G指出H支出I chuan纸船F ci至此I da直达J dao知道9直到D指导F之道I dao'yuan指导员H dao'zi'ji知道自己J de值得G只得H di质的G之地I dian指点I ding制定H指定J du制度F dui支队K fa执法J fang脂肪H fu制服G支付G致富L gan枝干I gong职工I gu只顾H guan只管I直观L hao只好D治好H hou之后D之後N hui指挥F智慧F只会H hui'bu指挥部J ji之际K jia指甲J支架K jia'ge芝加哥H jian之间C只见E jiao直角F执教K jie直接E jin至今G jing直径G致敬J jue知觉I ke'tang'jiang止咳糖浆F ke'yao止咳药F lei之类F li治理I之力I智力I致力J liang质量F liao治疗G ling指令L liu直流K lu之路J ma芝麻I mi'bu'hui*执迷不悔D min殖民J min'di殖民地L ming致命K nan指南I nan'zhen指南针I nei之内H neng只能E智能I职能L nv织女E nv'xing织女星K pa只怕J pei支配I pin制品I qian之前C qing之情M qing'chun*致青春D quan职权H ren之人K shang纸上E之上I shang'li'he*至上励合D shao至少F she直射I shen置身J sheng只剩G sheng'ji直升机J sheng'xia只剩下H shi只是C知识E指示F之势K shi'fen'zi知识分子M shi'yi'ge只是一个I shu指数I植树K质数K ti肢体K tiao枝条H tong'yao止痛药F tou枝头G指头J wai之外H wang指望I wei职位I只为K wu植物C职务J wu'yuan植物园F xia之下H xia'shi直辖市L xian直线F xiang只想H指向I xiang'yi'sheng'gen'ni'zou*只想一生跟你走D xie'yao止泻药F xin之心K xing执行F xu秩序G只需G xu'yao只需要J xue止血L yao只要D制药N yao'ni只要你H yao'you只要有J ye职业E枝叶H yi之一C之意I质疑J yin指引J you只有C you'yi'ge只有一个G yu至于F yuan志愿F职员I支援K yuan'zhe志愿者H zai旨在G zao制造E ze职责H指责I zhan之战J zhe指着F zheng执政K zhi吱吱J直至K纸质M制止M zhi'dao只知道I zhong之中E zhu蜘蛛D支柱K zhuo执着K zi侄子I zu*知足D zuo制作E
zhong 中5种8重8钟A众B终B忠E衷F仲F肿F冢H盅I踵I锺I螽I舯I bu中部H can中餐F chang中长J中常K cheng忠诚K cheng'yao中成药F da重大F de中的B deng中等G di重地H种地I dian重点I中点J终点K duan中断I终端N duo众多G e中俄M fang中方M fen中分K gong中共I guo中国B guo'hua中国话J guo'meng中国梦K guo'ren*中国人E guo'ren'min中国人民F guo'shao'nian'xian'feng'dui'dui'ge*中国少年先锋队队歌D guo'shi'chang中国市场M guo'te'se中国特色I he中和I hou众猴H hua中华E种花H hua'min'guo中华民国K hua'min'zu中华民族H hua'ren'min中华人民G hua'wen'hua中华文化M jian中间D jie中介M终结N kao中考F lei种类E li重力I liang重量F liu肿瘤N mei中美I qi中期N qiao钟敲H qiu中秋H qiu'jie中秋节F ren众人F重任K shang重伤I shen终身K shi重视I shu种树I中枢J众数L tai'yang*种太阳D tou钟头G tu中途I wai中外H wan'qi中晚期J wen中文D wu中午F重物K xia'you中下游L xiao中小I xin中心D重心J xing重型K xue中学F yang中央E yao重要C中药K yi中医M yin重音K you中有E yu终于D yuan中原K zheng重整K zhi种植F终止I zhong种种I zi种子F zu种族J zui中最H
zhou 周9州B洲B轴D宙D舟E粥E皱E骤E昼E肘F咒G帚G纣I诌I胄I妯I绉I荮I籀I酎I bi'chang*周笔畅D bian周边L chang周长H chuan'xiong*周传雄D dui'chen轴对称I en'lai周恩来G er周二F hua'jian*周华健D hui*周蕙D hui'min*周慧敏D jie'lun*周杰伦D kan周刊K liu周六F mo周末B nian周年M qi周期G ri周日F san周三F shen*周深D shi州市K si周四F sui周岁J wei周围C wen皱纹I wu周五F xing'zhe*周兴哲D ye昼夜I yi周一F yu周瑜F zhi'ping*周治平D zhuan周转K
zhu 主8住8注9猪A助A竹B珠B筑C诸C著C逐D祝D蛛D柱D朱D煮E株E烛E驻E铸F嘱F拄G瞩G蛀H渚H竺H贮H伫H诛H茱H侏H杼H箸H洙I苎I邾I炷I铢I瘃I翥I槠I潴I麈I躅I疰I舳J橥J丶T bei珠被M bo主播N bu逐步J ce注册G chang主场N chi主持H dao主导J de朱德H dong主动H dong'ci助动词G dong'mai主动脉N duo诸多L fang住房J fei煮沸H fu*祝福F gan竹竿F ge逐个N ge'liang诸葛亮D guan主管K主观M guang'li'de'ma'ma*烛光里的妈妈D he祝贺I hou诸侯M ji逐级N jian逐渐F jiang珠江M ju主句L jue主角H le住了C li主力H助理I助力M ming著名F ni'ping'an*祝你平安D qi朱漆J quan主权I ren主人D主任I ren'gong主人公J ren'jia主人家H rou猪肉F ru诸如H注入K ru'zheng侏儒症M she注射L she'qi注射器N shi注视F shou助手H su住宿N suo住所G ti主题G主体H tui助推N wei助威J xi主席B朱熹K xi'tai主席台H yan主演N yao主要C yao'bao'kuo主要包括M yao'mao'dun主要矛盾K yao'nei'rong主要内容L yao'you主要有M yao'yuan'yin主要原因I ye竹叶J yi注意C主义D主意E逐一I yi'dao注意到F yi'li注意力I yi'si'xiang主义思想L yi'zhe主义者H yu主语J茱萸M zai住在C主宰I zhai住宅G zhang主张H zhi住址I zhong注重L zhu'xia*猪猪侠D zi竹子F柱子G zuo著作H
zhua 抓C爪G hao抓好N jin抓紧K zhu抓住E zi爪子G
zhuai 拽E
zhuan 转9专B传E砖E赚G篆G撰G啭I颛I馔I bian转变J dong转动G fa转发J hua转化G hua'wei转化为H huan转换H ji*专辑I传记L jia专家F lai'zhuan'qu转来转去I li专利L mai专卖J men专门G pan转盘L qian赚钱K rang转让L ru转入J shen转身F ti专题G wan转弯I xiang转向H专项K专享N xin专心I xing转型K xue转学N yan转眼G yan'jian转眼间H ye专业G yi转移G yi'dao转移到I yong专用N you转悠J zai转载K zhe转折J zhu专注K
zhuang 装A状B壮C庄C撞C妆F桩F ban装扮I bei装备G da壮大J guan壮观I ji撞击I jia庄稼F装甲K jia'di庄稼地J jian撞见I jin装进H kuang状况G li壮丽I man装满H pei装配M shi装饰G tai状态D xin'yan*庄心妍D xiu装修K yan庄严I zai装载K zhi装置I
zhui 追B坠F锥F缀F赘H骓I惴I缒I椎I隹I bu追捕I dao'hui追悼会I gan追赶H luo坠落K meng'chi'zi'xin*追梦赤子心D qiu追求G wen追问K xun追寻L zhu追逐G
zhun 准A谆H肫I窀I bei准备C bei'gong'zuo准备工作I bei'hao准备好E shi准时I准是J xu准许H ze准则M
zhuo 着9桌B捉D啄F卓F拙G浊G灼H茁H酌H镯H斫I倬I浞I诼I涿I擢I濯I琢I禚J bi着笔J li着力K lu着陆G mian桌面J mo琢磨J ni'qiu*捉泥鳅D qian桌前H shang桌上E shou着手F yan着眼G yi桌椅K yue卓越K zhong着重I zhuang着装H zi桌子D zi'shang桌子上F
zi 字7自7子7资B紫C姿D滋D仔D咨F兹F籽F淄G姊H梓H渍H孜H龇I秭I眦I恣I滓I缁I辎I嵫I孳I趑I訾I锱I髭I鲻I耔I赀I笫I粢J觜J吱J谘T ben资本H ben'lun资本论J ben'zhu'yi资本主义K cheng自称L ci自此J cong自从F dai自带K dan子弹F dian字典F dong自动G duan字段F fu字符F ge资格J hao自豪F字号M ji自己9 ji'xi'huan自己喜欢L jia自家I自驾K jin资金I jin'cheng紫禁城G jue自觉L lai'shui自来水J li子里B自理M liao资料G lv自律K mao自贸M mu字母F mu'ge*字母歌D niu吱扭J nv子女K qiang自强I qiang'bu'xi自强不息K ran自然D ran'er自然而J ran'jie自然界I ran'ke'xue自然科学J ran'zai'hai自然灾害K ran'zi'yuan自然资源H ru自如I run滋润I se紫色F shen自身H资深I shi姿势H si自私K sun子孙H tai姿态G ti字体I wei滋味G wo自我G xi仔细D自习N xin自信G xing自行D字形E xing'che自行车E xun资讯M yan'zi'yu自言自语G yang滋养K ye子叶K you自由E自有K you'fei'xiang*自由飞翔D yuan资源E自愿G yuan'pei'zhi资源配置L zai自在H zhi自治G自制H资质K zhi'qu自治区L zhu自主H资助J自助N zhuan自转H
zong 总9综D宗D纵D棕E粽E踪E偬I鬃I腙J bu总部I cai总裁N de总的H dei总得I e总额K gong总共H guan纵观K guan'xian*纵贯线D he综合G总和I he'guo'li综合国力M heng纵横J hui总会J jia总价K jian总监N jiao宗教G jie总结J li总理F liang总量I mian'ji总面积M se棕色F shen纵身J shi总是C shu总数G si'ling总司令I suan总算I ti总体I tong总统F yi综艺M you总有G zhi总之I宗旨L zi粽子G zuo'biao纵坐标I
zou 走8奏D揍G邹G诹I陬I驺I鄹J鲰J楱T ba走吧H bian走遍I chu走出E chu'qu走出去I dao走到D de走得H fang走访M guo走过D jin走进E走近G lang走廊G le走了C lu走路F qu走去F shang走上G shi走势L si走私M tai走台N xiang走向J zai走在F
zu 组A足A祖B族B阻D租D卒G诅I俎I镞I ai阻碍I cheng组成E cheng'bu'fen组成部分L dang阻挡J fang租房K fu祖父D fu'mu祖父母H gou足够F guo祖国E he*组合I ji足迹K jian组建M jin租金K li阻力I lin租赁L mu祖母F qiu足球E xian祖先G yi足以I zhang组长M zhi组织F阻止H zhuang组装I zu足足J
zuan 钻D攥H纂I缵I躜I jie钻戒J jin钻进G shi钻石K
zui 最7嘴B罪C醉E蕞I ai最爱I ba嘴巴F bian嘴边G chang'de'dian'ying*最长的电影D chi'bi*醉赤壁D chu最初G chun嘴唇G da最大D di最低H duo最多F gao最高E hao最好E he'shi最合适K hou最后C最後N hou'yi最后一E hou'yi'ci最后一次J hou'yi'ge最后一个J jia最佳F jiao嘴角I jin最近E jin'bo'fang*最近播放D ju最具N kuai最快I li嘴里E mei最美I mei'de'tai'yang*最美的太阳D nan最难J rong'yi最容易H shao最少I shi'he最适合J wei最为K wei'da'de'zuo'pin*最伟大的作品D xi最喜F xi'huan最喜欢F xian最先I xiao最小G xuan'min'zu'feng*最炫民族风D you最有G最优J zao最早G zhang最长I zhong最终F zhu'yao最主要L
zun 尊D遵E樽I撙I鳟I jing尊敬I shou遵守G xun遵循K yan尊严I zhong尊重G
zuo 作6做7坐A座A左B昨C佐G琢H祚I怍I胙I唑I阼I bi作弊I bian左边F biao坐标G biao'zhou坐标轴L bu'dao做不到K ce左侧I che坐车F cheng做成E座城F chu作出E做出F da作答H dao做到G de做的D做得E de'shi做的事G de'shi'qing做的事情K fa做法D fan做饭F feng作风J ge做个K gong做工H guo做过G hao做好F座号N hao'shi做好事J jia作家F le做了D作了G luo坐落I meng做梦H pin作品F qi做起L qiang做强M qiao座桥G qu'jia*作曲家D ren做人H ri昨日K shan座山G shang坐上I shen'me做什么D sheng'yi做生意I shi做事G shou左手G tan座谈L tian昨天B wan做完G昨晚I wei作为F座位F wei'yi'ge作为一个J wen作文F wu作物I xi作息I xia坐下E ye作业B yi'ge做一个E yong作用D you左右D zai坐在C zhan作战H zhe作者C坐着F zhuan左转J左传L zuo'ye做作业F`;
  }

  window.ThinkSmartKeyboard = {
    create, hide, auto: true,
    // the letters being spelled in the focused field: typed as their first candidates / dropped
    commit() { if (kb && field) kb.commit(); },
    cancel() { if (kb) kb.cancel(); },
    pinyin: {
      candidates: buf => engine().candidates(buf),
      // 'music': the singers, bands and songs of the dictionary come first in this page
      prefer(tag) {
        if (tag !== 'music' || pyPrefer) return;
        pyPrefer = PREFER_COST;
        if (pyEngine) pyEngine.prefer(pyPrefer);
      },
      // words this page knows (song titles, singers); before the dictionary is parsed they wait for it
      addWords(list, cost) {
        list = Array.isArray(list) ? list.slice(0, 2000) : [];
        cost = typeof cost === 'number' && cost >= 3 ? cost : PREFER_COST;
        if (pySaved.reduce((a, x) => a + x[0].length, 0) < 4000) pySaved.push([list, cost]);
        if (pyEngine) return pyEngine.addWords(list, cost);
        if (pyPending.reduce((a, x) => a + x[0].length, 0) < 4000) pyPending.push([list, cost]);
        return 0;
      },
    },
  };
})();
