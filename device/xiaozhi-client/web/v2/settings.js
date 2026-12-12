// 设置页里属于整机的部分（2026-11-27）：小智的唤醒 / 音色 / 记忆、天气（城市搜索）、音乐、学习、系统。
// 一栏打开时才去读（GET /api/settings?part=…），改一项存一项（POST /api/settings），界面先变、没存上再变回来。
// 亮度、主题、音量、熄屏、Wi-Fi、蓝牙、AirPlay、清除、关机、对话在 app.js 里。
(() => {
  const PART = { voice: 'assistant', weather: 'home', music: 'music', plugins: 'plugins', sys: 'system' };
  const D = {};            // last known values per part: assistant, voice, music, home, system
  const loadedAt = {};
  const pending = {};      // part -> { values, timer }: changes waiting to be sent
  const inflight = {};
  const advOpen = { wake: false, listen: false, edgeVoices: false, study: false };
  let cur = 'display';
  let saveBadgeTimer = 0;
  const elTarget = e => { const t = e && e.target; return t && t.nodeType === 3 ? t.parentElement : t; };

  function setSaveBadge(mode) {
    const el = $('setSavePill');
    if (!el) return;
    clearTimeout(saveBadgeTimer);
    saveBadgeTimer = 0;
    if (mode === 'busy') {
      el.textContent = '保存中…';
      el.className = 'save-pill on busy';
    } else if (mode === 'ok') {
      el.textContent = '已保存';
      el.className = 'save-pill on';
      saveBadgeTimer = setTimeout(() => { el.className = 'save-pill'; }, 1600);
    } else {
      el.className = 'save-pill';
    }
  }
  addEventListener('ts-settings-save', e => setSaveBadge(e.detail || 'ok'));

  const getCache = {};
  const api = async (path, body, opts = {}) => {
    const ctl = new AbortController(), t = setTimeout(() => ctl.abort(), opts.timeoutMs || 25000);
    try {
      const prev = !body ? getCache[path] : null;
      const r = await fetch(path, body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: ctl.signal, keepalive: !!opts.keepalive }
                                       : { cache: 'no-store', headers: prev ? { 'If-None-Match': prev.etag } : {}, signal: ctl.signal });
      if (body) {
        for (const k in getCache) delete getCache[k];
      } else if (r.status === 304 && prev) {
        return prev.json;
      }
      const j = await r.json().catch(() => null);
      if (!body && r.ok && j && j.ok) {
        const et = r.headers.get('etag');
        if (et) getCache[path] = { etag: et, json: j };
      }
      if (opts.throwOnNetErr && !r.ok && !j) throw new Error('HTTP ' + r.status);
      return j || { ok: false, error: '没有响应，稍后再试' };
    } catch (e) {
      if (opts.throwOnNetErr) throw e;
      return { ok: false, error: '没有响应，稍后再试' };
    } finally { clearTimeout(t); }
  };
  const take = j => { for (const k of ['assistant', 'voice', 'music', 'home', 'system']) if (k in j && (j.ok || j[k] !== null || D[k] === undefined)) D[k] = j[k]; };

  const failedPart = {};
  const loadReq = {};
  async function load(part, force) {
    const partReady = part === 'assistant' ? (D.assistant && D.voice) : (D[part] != null);
    if (!force && loadedAt[part] && Date.now() - loadedAt[part] < 45000 && partReady) return;
    if (!force && loadReq[part]) return loadReq[part];
    const req = (async () => {
      try {
        const j = await api('/api/settings?part=' + part);
        if (j.ok) { take(j); if (part === 'assistant' ? (D.assistant && D.voice) : (D[part] != null)) loadedAt[part] = Date.now(); delete failedPart[part]; } else if (!(part in loadedAt)) { D[part === 'assistant' ? 'assistant' : part] = null; failedPart[part] = true; }
        paint();
      } finally {
        if (loadReq[part] === req) delete loadReq[part];
      }
    })();
    loadReq[part] = req;
    return req;
  }
  function change(part, values, ms = 0) {
    const p = pending[part] || (pending[part] = { values: {}, timer: 0 });
    Object.assign(p.values, values);
    clearTimeout(p.timer);
    setSaveBadge('busy');
    p.timer = setTimeout(() => flush(part), ms);
    paint();
  }
  const inflightVals = {};
  const inflightProm = {};
  async function flush(part) {
    const p = pending[part];
    if (!p || inflight[part]) return inflightProm[part];
    clearTimeout(p.timer);
    delete pending[part];
    inflight[part] = true;
    inflightVals[part] = p.values;
    setSaveBadge('busy');
    const run = (async () => {
      try {
        const j = await api('/api/settings', { part, values: p.values });
        take(j);
        if (!j.ok) { setSaveBadge(''); toast(j.error || '没保存上', 'error'); }
        else {
          if (!pending[part]) setSaveBadge('ok');
          if (j.note) toast(j.note);
        }
        if (!j.ok && !(part in j)) load(part, true);
      } finally {
        delete inflight[part];
        delete inflightVals[part];
        delete inflightProm[part];
        paint();
        if (pending[part]) return flush(part);
      }
    })();
    inflightProm[part] = run;
    return run;
  }
  async function syncPendingAssistant() {
    while (pending.assistant || inflightProm.assistant) {
      if (inflightProm.assistant) await inflightProm.assistant;
      else if (pending.assistant) await flush('assistant');
    }
  }
  const val = (part, key, fallback) => (
    pending[part] && key in pending[part].values ? pending[part].values[key]
      : inflightVals[part] && key in inflightVals[part] ? inflightVals[part][key] : fallback
  );

  /* ---- 控件 ---- */
  const SIGN = ['M6 12h12', 'M12 6v12M6 12h12'].map(d => `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="${d}"/></svg>`);
  const chev = open => `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="${open ? 'M5 15l7-7 7 7' : 'M5 9l7 7 7-7'}"/></svg>`;
  const sw = (part, key, on, label) => `<button class="switch" role="switch" aria-checked="${!!val(part, key, on)}" aria-label="${esc(label)}" data-p="${part}" data-k="${key}" data-c="sw"><i></i></button>`;
  const seg = (part, key, now, opts) => `<div class="seg" role="group">${opts.map(([v, t]) => `<button type="button" class="${String(val(part, key, now)) === String(v) ? 'on' : ''}" data-p="${part}" data-k="${key}" data-v="${esc(v)}" data-c="seg">${esc(t)}</button>`).join('')}</div>`;
  const step = (part, key, now, lo, hi, by, fmt) => {
    const v = val(part, key, now);
    return `<div class="step"><button type="button" data-p="${part}" data-k="${key}" data-c="step" data-d="${-by}" data-lo="${lo}" data-hi="${hi}" data-now="${v}" aria-label="减"${v <= lo + 1e-6 ? ' disabled' : ''}>${SIGN[0]}</button><b>${esc(fmt(v))}</b><button type="button" data-p="${part}" data-k="${key}" data-c="step" data-d="${by}" data-lo="${lo}" data-hi="${hi}" data-now="${v}" aria-label="加"${v >= hi - 1e-6 ? ' disabled' : ''}>${SIGN[1]}</button></div>`;
  };
  const row = (title, sub, ctl, cls = '') => `<div class="rw ${cls}"><div class="lb"><b>${esc(title)}</b>${sub ? `<span>${esc(sub)}</span>` : ''}</div>${ctl}</div>`;
  const grp = (t, small) => `<div class="grp">${esc(t)}${small ? `<small>${esc(small)}</small>` : ''}</div>`;
  // 标题右边带一颗按钮的（和插件中心的分组标题一个样式）
  const grpBtn = (t, small, btn) => `<div class="grp plg-grp"><div class="plg-grp-l">${esc(t)}${small ? `<small>${esc(small)}</small>` : ''}</div><div class="plg-grp-r">${btn}</div></div>`;
  const box = inner => `<div class="box">${inner}</div>`;
  const adv = (key, title, summary, inner) => `<button type="button" class="adv-toggle" data-c="adv" data-v="${key}" aria-expanded="${!!advOpen[key]}"><span>${esc(title)}<small>${esc(summary)}</small></span>${chev(!!advOpen[key])}</button><div class="adv-body${advOpen[key] ? ' open' : ''}">${inner}</div>`;
  const put = (id, html) => { const el = $(id); if (el && el.__html !== html) { el.__html = html; el.innerHTML = html; } };
  const down = what => `<div class="loading">${esc(what)}没有响应，过一会儿再打开</div>`;

  /* ---- 小智 ---- */
  const THR_LO = .10, THR_HI = .60;
  const thrToPct = t => Math.round((THR_HI - t) / (THR_HI - THR_LO) * 100);
  const pctToThr = p => Math.round((THR_HI - p / 100 * (THR_HI - THR_LO)) * 100) / 100;
  const thrWord = t => t <= .17 ? '很灵敏' : t <= .24 ? '灵敏' : t <= .34 ? '适中' : '不易误醒';
  function syncThrPresets(t) {
    const rowEl = $('thrRow');
    if (!rowEl) return;
    const grpIdx = t > 0.34 ? '0.40' : t > 0.19 ? '0.25' : '0.16';
    for (const b of rowEl.querySelectorAll('button[data-c="thr-preset"]')) {
      b.classList.toggle('on', b.dataset.v === grpIdx);
    }
  }
  const wkCustom = { text: '', readings: null, preview: null, busy: false, composing: false, seq: 0, timer: 0, armedDel: null };
  let wkTestActive = false, wkTestLeft = 0, wkTestTick = 0, wkTestMsg = '', wkTestKind = '';
  let wkTestId = '';

  function stopWakeTest(notifyServer) {
    clearInterval(wkTestTick);
    wkTestTick = 0;
    const id = wkTestId;
    wkTestId = '';
    wkTestActive = false;
    wkTestLeft = 0;
    if (notifyServer && id) {
      api('/api/settings/wake/test', { action: 'stop', test_id: id }, { keepalive: true });
    }
    paintWakeTest();
  }
  function paintWakeTest() {
    const btn = $('wkTestBtn'), msgEl = $('wkTestMsg');
    if (!btn || !msgEl) return;
    const starting = !!wkTestId && !wkTestActive;
    btn.disabled = starting;
    if (wkTestActive) {
      btn.textContent = `停止检测 (${wkTestLeft}s)`;
      btn.classList.add('armed');
      msgEl.className = 'wk-test-msg on';
      msgEl.textContent = `正在聆听，请对着屏幕喊一声唤醒词…（${wkTestLeft} 秒后自动结束）`;
    } else {
      btn.textContent = starting ? '正在准备…' : '试喊检测';
      btn.classList.remove('armed');
      msgEl.className = `wk-test-msg${wkTestKind ? ' ' + wkTestKind : ''}`;
      msgEl.textContent = wkTestMsg || '保存唤醒词后可点「试喊检测」，对着屏幕喊一声直接验证（不会触发对话）';
    }
  }
  async function startWakeTest() {
    if (wkTestActive) { stopWakeTest(true); return; }
    if (wkTestId) return;
    const id = crypto.getRandomValues(new Uint32Array(4)).join('-');
    wkTestId = id;
    wkTestMsg = '';
    wkTestKind = '';
    paintWakeTest();
    try {
      await syncPendingAssistant();
      if (wkTestId !== id) return;
      const startedAt = performance.now();
      const j = await api('/api/settings/wake/test', { action: 'start', test_id: id }, { timeoutMs: 8000 });
      if (wkTestId !== id) return;
      if (!j || !j.ok || j.test_id !== id) {
        throw new Error((j && j.error) || '暂时无法开启试喊检测');
      }
      const deadline = startedAt + 1000 * Number(j.seconds || 18);
      function tick() {
        wkTestLeft = Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
        if (!wkTestLeft) {
          wkTestMsg = '本次试喊检测已结束，可确认麦克风开关或调高灵敏度';
          stopWakeTest(true);
          return;
        }
        paintWakeTest();
      }
      wkTestActive = true;
      wkTestTick = setInterval(tick, 1000);
      tick();
    } catch (e) {
      if (wkTestId !== id) return;
      wkTestKind = 'bad';
      wkTestMsg = e.message || '暂时无法开启试喊检测';
      stopWakeTest(true);
      toast(wkTestMsg, 'error');
    }
  }
  addEventListener('pagehide', () => stopWakeTest(true));
  addEventListener('ts-wake-test', e => {
    const d = e && e.detail;
    if (!wkTestId || !d || d.test_id !== wkTestId) return;
    if (d.ok) {
      wkTestKind = 'ok';
      wkTestMsg = `检测成功！已命中「${d.label || '唤醒词'}」${d.text ? '（复核识别：' + d.text + '）' : ''}`;
      toast(`唤醒测试通过：「${d.label || '唤醒词'}」`);
    } else if (d.verification_unavailable) {
      wkTestKind = 'bad';
      wkTestMsg = `初筛命中「${d.label || '唤醒词'}」。语音复核暂不可用，请稍后再试`;
    } else {
      wkTestKind = 'bad';
      wkTestMsg = `初筛触发「${d.label || '唤醒词'}」，但二次复核未确认${d.text ? '（识别：' + d.text + '）' : ''}`;
    }
    stopWakeTest(false);
  });

  function paintWakePreview() {
    const box = $('wkPreviewBox'), addBtn = $('wkAddBtn');
    if (!box) return;
    const raw = wkCustom.text.trim();
    if (!raw) {
      box.innerHTML = '<span class="wk-hint">输入汉字后自动显示声调拼音与多音字切换项</span>';
      if (addBtn) addBtn.disabled = true;
      return;
    }
    const pr = wkCustom.preview;
    if (!pr || pr._for !== raw) {
      box.innerHTML = '<span class="wk-hint">正在校验汉字与声调拼音…</span>';
      if (addBtn) addBtn.disabled = true;
      return;
    }
    const charsHtml = Array.isArray(pr.chars) && pr.chars.length
      ? `<div class="wk-chars">${pr.chars.map((c, idx) =>
          c.poly
            ? `<button type="button" class="wk-char poly" data-c="wk-poly" data-i="${idx}" title="点击切换多音字读音"><b>${esc(c.ch)}</b><small>${esc(c.pinyin)} ↻</small></button>`
            : `<span class="wk-char"><b>${esc(c.ch)}</b><small>${esc(c.pinyin)}</small></span>`
        ).join('')}</div>`
      : '';
    if (!pr.ok) {
      box.innerHTML = `${charsHtml}<div class="wk-msg bad">${esc(pr.error || '不符合唤醒词规则')}</div>`;
      if (addBtn) addBtn.disabled = true;
      return;
    }
    const warnTxt = Array.isArray(pr.warnings) && pr.warnings.length
      ? `<div class="wk-msg warn">提示：${esc(pr.warnings[0])}${pr.has_polyphone ? ' · 蓝色字为多音字，点击可切换读音' : ''}</div>`
      : `<div class="wk-msg ok">${pr.has_polyphone ? '校对完成（蓝色多音字可点击切换声调）' : '校验通过，支持免重启热生效'}</div>`;
    box.innerHTML = `${charsHtml}${warnTxt}`;
    if (addBtn) addBtn.disabled = wkCustom.busy;
  }

  function requestWakePreview(immediate) {
    const inp = $('wkCustomInp');
    const raw = (inp ? inp.value : wkCustom.text).trim();
    wkCustom.text = raw;
    clearTimeout(wkCustom.timer);
    if (!raw) {
      ++wkCustom.seq;
      wkCustom.readings = null;
      wkCustom.preview = null;
      paintWakePreview();
      return Promise.resolve();
    }
    const exec = async () => {
      const mySeq = ++wkCustom.seq;
      const body = { text: raw };
      if (Array.isArray(wkCustom.readings) && wkCustom.readings.length === raw.length) body.readings = wkCustom.readings;
      const j = await api('/api/settings/wake/preview', body);
      if (mySeq !== wkCustom.seq) return;
      if (j && typeof j === 'object') {
        j._for = raw;
        wkCustom.preview = j;
        if (Array.isArray(j.chars) && j.chars.length === raw.length) {
          wkCustom.readings = j.chars.map(c => c.pinyin);
        }
      }
      paintWakePreview();
    };
    paintWakePreview();
    if (immediate) return exec();
    wkCustom.timer = setTimeout(exec, 140);
  }

  async function addCustomWakeWord() {
    if (wkCustom.busy) return;
    const inp = $('wkCustomInp');
    const raw = (inp ? inp.value : wkCustom.text).trim();
    if (!raw) return toast('请先输入 4～5 个汉字唤醒词');
    if (!wkCustom.preview || wkCustom.preview._for !== raw) {
      await requestWakePreview(true);
    }
    if (!wkCustom.preview || !wkCustom.preview.ok) {
      return toast((wkCustom.preview && wkCustom.preview.error) || '请先修正唤醒词格式', 'error');
    }
    wkCustom.busy = true;
    paintWakePreview();
    setSaveBadge('busy');
    try {
      await syncPendingAssistant();
      const j = await api('/api/settings/wake/custom', {
        action: 'add',
        text: raw,
        readings: wkCustom.readings,
        activate: true,
      });
      if (j && j.ok) {
        if (j.assistant) { D.assistant = j.assistant; loadedAt.assistant = Date.now(); }
        wkCustom.text = '';
        wkCustom.readings = null;
        wkCustom.preview = null;
        if ($('wkCustomInp')) $('wkCustomInp').value = '';
        blurSheetInput();
        setSaveBadge('ok');
        toast(j.note || '已添加自定义唤醒词');
        paintVoice();
      } else {
        setSaveBadge('');
        if (j && j.assistant) D.assistant = j.assistant;
        toast((j && j.error) || '添加唤醒词失败', 'error');
      }
    } finally {
      wkCustom.busy = false;
      paintWakePreview();
    }
  }

  async function deleteCustomWakeWord(rawVal) {
    if (wkCustom.busy) return;
    wkCustom.busy = true;
    setSaveBadge('busy');
    try {
      if (pending.assistant && pending.assistant.values && Array.isArray(pending.assistant.values.wake_words)) {
        const filtered = pending.assistant.values.wake_words.filter(w => w !== rawVal);
        if (filtered.length) pending.assistant.values.wake_words = filtered;
        else delete pending.assistant.values.wake_words;
        if (!Object.keys(pending.assistant.values).length) {
          clearTimeout(pending.assistant.timer);
          delete pending.assistant;
        }
      }
      await syncPendingAssistant();
      const j = await api('/api/settings/wake/custom', { action: 'delete', raw: rawVal });
      if (j && j.ok) {
        if (j.assistant) { D.assistant = j.assistant; loadedAt.assistant = Date.now(); }
        setSaveBadge('ok');
        toast(j.note || '已删除自定义唤醒词');
        paintVoice();
      } else {
        setSaveBadge('');
        toast((j && j.error) || '删除唤醒词失败', 'error');
      }
    } finally {
      wkCustom.busy = false;
    }
  }

  function paintVoice() {
    const r0 = $('thrRange');
    if (r0 && r0.__drag) return;
    const a = D.assistant, v = D.voice;
    if (!a) return put('voiceBody', (loadedAt.assistant || failedPart.assistant) ? (a === null ? down('语音助手') : '<div class="loading">正在读取…</div>') : '<div class="loading">正在读取…</div>');
    const words = val('assistant', 'wake_words', a.wake_words.filter(w => w.on).map(w => w.raw));
    const maxAct = Number(a.max_active_wake_words || 2);

    if (!$('wkWordsHost') || !$('wkCustomHost') || !$('wkSensHost') || !$('wkVoiceRestHost')) {
      put('voiceBody', grp('唤醒')
        + box('<div id="wkWordsHost"></div><div id="wkCustomHost"></div><div id="wkSensHost"></div>')
        + '<div id="wkVoiceRestHost"></div>');
      put('wkCustomHost', `<div class="rw col wk-custom">`
        + `<div class="lb"><b>自定义唤醒词</b><span id="wkCustomSub">最多保存 5 个 · 添加后免重启热生效</span></div>`
        + `<div class="wk-inp-row"><input class="sub-inp" id="wkCustomInp" type="text" maxlength="24" data-kb-lang="zh" enterkeyhint="done" data-kb-enter="添加" autocomplete="off" spellcheck="false" placeholder="输入 4～5 个常用简体汉字"><button type="button" class="bt solid" id="wkAddBtn" disabled>添加并启用</button></div>`
        + `<div class="wk-rules">`
        + `<div><b>字数限制：</b>固定 4 或 5 个汉字（其他字数不可用）</div>`
        + `<div><b>字符限制：</b>仅限常用简体汉字，不支持英文、数字、空格或标点</div>`
        + `<div><b>防误醒：</b>禁止全同字、连续 3 个同音字及高频日常口语（允许 ABAB 叠词）</div>`
        + `<div><b>读音与数量：</b>蓝色多音字可点击切换声调；最多同时启用 2 个唤醒词</div>`
        + `</div>`
        + `<div class="wk-prev" id="wkPreviewBox"></div>`
        + `<div class="wk-test-row"><button type="button" class="bt" id="wkTestBtn">试喊检测</button><span class="wk-test-msg" id="wkTestMsg"></span></div>`
        + `</div>`);
      $('wkCustomInp').addEventListener('compositionstart', () => { wkCustom.composing = true; });
      $('wkCustomInp').addEventListener('compositionend', () => {
        wkCustom.composing = false;
        wkCustom.readings = null;
        requestWakePreview(false);
      });
      $('wkCustomInp').addEventListener('input', e => {
        if (wkCustom.composing || (e && e.isComposing)) return;
        wkCustom.readings = null;
        requestWakePreview(false);
      });
      $('wkCustomInp').addEventListener('keydown', e => {
        if (e.key === 'Enter') {
          if (wkCustom.composing || e.isComposing || e.keyCode === 229) return;
          e.preventDefault();
          addCustomWakeWord();
        }
      });
      $('wkAddBtn').addEventListener('click', addCustomWakeWord);
      $('wkTestBtn').addEventListener('click', startWakeTest);
      if (wkCustom.text) $('wkCustomInp').value = wkCustom.text;
      paintWakePreview();
      paintWakeTest();
    }
    const maxCust = Number(a.max_custom_wake_words || 5);
    const customCnt = a.wake_words.filter(w => w.custom).length;
    if ($('wkCustomSub')) $('wkCustomSub').textContent = `已保存 ${customCnt} / ${maxCust} 个 · 添加后免重启热生效`;

    const wordsHtml = `<div class="rw col"><div class="lb"><b>唤醒词</b><span>已选 ${words.length} / ${maxAct} 个 · 最多同时启用 ${maxAct} 个，至少留 1 个</span></div>`
      + `<div class="wk-grid">${a.wake_words.map(w => {
        const isOn = words.includes(w.raw);
        const isArmed = wkCustom.armedDel && wkCustom.armedDel.raw === w.raw && Date.now() < wkCustom.armedDel.until;
        const subPin = w.pinyin ? `<small>${esc(w.pinyin)}</small>` : '';
        const delBtn = w.custom ? `<button type="button" class="wk-del${isArmed ? ' armed' : ''}" data-c="word-del" data-v="${esc(w.raw)}" aria-label="删除 ${esc(w.label)}">${isArmed ? '确认删' : '×'}</button>` : '';
        return `<div class="wk-chip-wrap${isOn ? ' on' : ''}${w.custom ? ' custom' : ''}"><button type="button" class="wk-chip${isOn ? ' on' : ''}" data-c="word" data-v="${esc(w.raw)}"><b>${esc(w.label)}</b>${subPin}</button>${delBtn}</div>`;
      }).join('')}</div></div>`;
    put('wkWordsHost', wordsHtml);

    const curThr = val('assistant', 'kws_threshold', a.kws_threshold);
    const kwsGain = val('assistant', 'kws_gain_db', a.kws_gain_db);
    const kwsScore = val('assistant', 'kws_score', a.kws_score);
    const kwsPaths = val('assistant', 'kws_paths', a.kws_paths);
    const sensHtml = `<div class="rw col" id="thrRow"><div class="bar-hd" style="margin:0"><b>灵敏度</b><span id="thrTxt"></span></div><div class="bar"><input type="range" class="range" id="thrRange" min="0" max="100" step="1" aria-label="唤醒灵敏度" data-pad="14"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M8 8.5v7M16 8.5v7M4 11v2M20 11v2"/></svg><span class="bv" id="thrNum"></span></div><div class="opts three" role="group" aria-label="灵敏度预设"><button type="button" data-c="thr-preset" data-v="0.40" class="${curThr > 0.34 ? 'on' : ''}">防误醒</button><button type="button" data-c="thr-preset" data-v="0.25" class="${curThr > 0.19 && curThr <= 0.34 ? 'on' : ''}">平衡推荐</button><button type="button" data-c="thr-preset" data-v="0.16" class="${curThr <= 0.19 ? 'on' : ''}">高灵敏</button></div></div>`
      + row('唤醒二次确认', '醒来前再听一遍，更准但慢 2 秒左右', sw('assistant', 'wake_verify', a.wake_verify, '唤醒二次确认'))
      + adv('wake', '高级唤醒调优', `放大 ${kwsGain} dB · 加权 ${Number(kwsScore).toFixed(1)} · 细致 ${kwsPaths}`,
        row('远处说话放大', '离得远、声音小时调大', step('assistant', 'kws_gain_db', a.kws_gain_db, 0, 24, 2, x => x + ' dB'))
        + row('唤醒词加权', '越大越容易醒', step('assistant', 'kws_score', a.kws_score, 1, 4, .5, x => Number(x).toFixed(1)))
        + row('识别细致度', '越大越不漏听，也多用点处理器', step('assistant', 'kws_paths', a.kws_paths, 4, 16, 2, x => x)));
    if (!$('thrRange')) {
      put('wkSensHost', sensHtml);
    } else {
      const thrEl = $('thrRow');
      const nextBox = document.createElement('div');
      nextBox.innerHTML = sensHtml;
      const newNodes = Array.from(nextBox.children).slice(1);
      if (thrEl && thrEl.parentNode) {
        const parent = thrEl.parentNode;
        const buttons = parent.querySelectorAll('#thrRow [data-c="thr-preset"]');
        buttons.forEach(btn => {
          const valNum = Number(btn.dataset.v);
          const onPreset = (valNum === 0.40 && curThr > 0.34) || (valNum === 0.25 && curThr > 0.19 && curThr <= 0.34) || (valNum === 0.16 && curThr <= 0.19);
          btn.classList.toggle('on', onPreset);
        });
        while (thrEl.nextSibling) thrEl.nextSibling.remove();
        for (const nd of newNodes) parent.appendChild(nd);
      }
    }

    let h = grp('听和答');
    const fu = val('assistant', 'follow_up_seconds', a.follow_up_seconds);
    const asr = v && v.asr && v.asr.engines.length > 1 ? `<div class="rw col"><div class="lb"><b>听写用谁</b><span>把说的话转成文字</span></div><div class="opts">${v.asr.engines.map(e => `<button type="button" class="${e.id === val('assistant', 'asr_engine', v.asr.selected) ? 'on' : ''}" data-c="seg" data-p="assistant" data-k="asr_engine" data-v="${esc(e.id)}">${esc(e.label)}<small>${esc(e.note)}</small></button>`).join('')}</div></div>` : '';
    const listenAdv = v ? adv('listen', '高级收音与断句',
      `停顿 ${(val('assistant', 'silence_ms', v.vad.silence_ms) / 1000).toFixed(1)} 秒 · 门槛 ${Number(val('assistant', 'vad_threshold', v.vad.threshold)).toFixed(2)} · 结束 ${val('assistant', 'no_voice_close_sec', v.session.no_voice_close_sec)} 秒`,
      row('说完停多久算说完', '停顿多、说得慢就调长', step('assistant', 'silence_ms', v.vad.silence_ms, 300, 2000, 100, x => (x / 1000).toFixed(1) + ' 秒'))
      + row('收音门槛', '环境吵就调高，免得把杂音当说话', step('assistant', 'vad_threshold', v.vad.threshold, .2, .8, .05, x => Number(x).toFixed(2)))
      + row('多久没说话算聊完', '聊完后再叫，从新的话题开始', step('assistant', 'no_voice_close_sec', v.session.no_voice_close_sec, 30, 300, 30, x => x + ' 秒'))) : '';
    h += box(row('应答提示音', '喊醒时的声音', seg('assistant', 'wake_sound', a.wake_sound, [['zai', '叮＋在'], ['chime', '只叮一声'], ['off', '不出声']]))
      + row('回答完继续听', fu ? '这段时间里不用再喊小智' : '每次都要先喊小智', step('assistant', 'follow_up_seconds', a.follow_up_seconds, 0, 30, 2, x => x ? x + ' 秒' : '不听'))
      + asr + listenAdv);
    if (v) {
      const t = v.tts, eng = val('assistant', 'tts_engine', t.selected);
      h += grp('音色', '改完下一次对话生效');
      let tb = t.engines.length > 1 ? `<div class="rw col"><div class="lb"><b>用哪个声音</b></div><div class="opts${t.engines.length === 3 ? ' three' : ''}">${t.engines.map(e => `<button type="button" class="${e.id === eng ? 'on' : ''}" data-c="seg" data-p="assistant" data-k="tts_engine" data-v="${esc(e.id)}">${esc(e.label)}<small>${esc(e.id === 'IndexStreamTTS' ? '最自然' : e.id === 'EdgeTTS' ? '音色多' : '自定义')}</small></button>`).join('')}</div></div>` : '';
      if (eng === 'EdgeTTS' && t.edge) {
        const edgeList = Array.isArray(t.edge_voices) ? t.edge_voices : [];
        const ev = val('assistant', 'edge_voice', t.edge.voice);
        const curV = edgeList.find(x => x.value === ev) || edgeList[0];
        const curVSub = curV ? (curV.group === '普通话' ? curV.gender + '声 · ' + String(curV.style || '').split(/[，、]/)[0] : curV.group) : '';
        tb += `<button type="button" class="rw tap" data-c="adv" data-v="edgeVoices" aria-expanded="${!!advOpen.edgeVoices}"><div class="lb"><b>选择音色</b><span>点开可换普通话、粤语或方言</span></div><span class="val"><b>${esc(curV ? curV.name : ev)}</b>${curVSub ? ' · ' + esc(curVSub) : ''}${chev(!!advOpen.edgeVoices)}</span></button>`
          + `<div class="adv-body${advOpen.edgeVoices ? ' open' : ''}"><div class="rw col"><div class="opts">${edgeList.map(x => `<button type="button" class="${x.value === ev ? 'on' : ''}" data-c="seg" data-p="assistant" data-k="edge_voice" data-v="${esc(x.value)}">${esc(x.name)}<small>${esc(x.group === '普通话' ? x.gender + '声 · ' + String(x.style || '').split(/[，、]/)[0] : x.group)}</small></button>`).join('')}</div></div></div>`
          + row('语速', '', step('assistant', 'edge_rate', t.edge.rate, -50, 50, 5, x => (x > 0 ? '+' : '') + x + '%'))
          + row('音调', '', step('assistant', 'edge_pitch', t.edge.pitch, -50, 50, 5, x => (x > 0 ? '+' : '') + x))
          + row('说话音量', '', step('assistant', 'edge_volume', t.edge.volume, -50, 100, 10, x => (x > 0 ? '+' : '') + x + '%'));
      } else if (eng === 'OpenAITTS' && t.openai) tb += row('语速', '', step('assistant', 'openai_speed', t.openai.speed, .5, 2, .1, x => Number(x).toFixed(1) + ' 倍'));
      h += box(tb || row('音色', '', `<span class="val"><b>${esc(t.voice || '默认')}</b></span>`));
      const histOn = !!val('assistant', 'history', v.history.enabled);
      h += grp('记忆');
      h += box(row('记住聊过的', '断开、重启后还接得上', sw('assistant', 'history', v.history.enabled, '记住聊过的'))
        + row('每次带上最近几句', '越多越连贯，也越慢', step('assistant', 'max_messages', v.history.max_messages, 2, 40, 2, x => x + ' 句'), histOn ? '' : 'off')
        + row('总结成长期记忆', '更早的对话自动浓缩', sw('assistant', 'summary', v.history.summary, '总结成长期记忆'), histOn ? '' : 'off')
        + row('叫名字换模型', '说出模型名就换它来答', sw('assistant', 'call_names', v.call_names, '叫名字换模型')));
    } else h += `<p class="note">语音网关正在启动，音色和记忆过一会儿再看。</p>`;
    put('wkVoiceRestHost', h);
    const r = $('thrRange');
    if (r && !r.__bound) {
      r.__bound = true;
      bindSmartSlider(r, p => { r.__drag = true; r.value = p; setBarPos(r, p); thrLabel(pctToThr(p)); syncThrPresets(pctToThr(p)); },
                      p => { r.__drag = false; r.value = p; setBarPos(r, p); thrLabel(pctToThr(p)); syncThrPresets(pctToThr(p)); change('assistant', { kws_threshold: pctToThr(p) }, 250); });
    }
    if (r && !r.__drag) { const t = val('assistant', 'kws_threshold', a.kws_threshold); r.value = thrToPct(t); setBarPos(r, thrToPct(t)); thrLabel(t); syncThrPresets(t); }
  }
  function thrLabel(t) { $('thrTxt').textContent = thrWord(t) + (t <= .14 ? '，可能会误醒' : ''); $('thrNum').textContent = thrToPct(t); }

  /* ---- 天气：输入搜索找城市（拼音 / 中文均可，不重建输入框以保住焦点与虚拟键盘） ---- */
  const wxSearch = {
    main: { q: '', items: [], busy: false, err: '', seq: 0, timer: 0 },
    extra: { q: '', items: [], busy: false, err: '', seq: 0, timer: 0 },
  };
  async function runCitySearch(slot, immediate) {
    const st = wxSearch[slot];
    const inp = $(slot === 'main' ? 'wxMainInp' : 'wxExtraInp');
    const clr = $(slot === 'main' ? 'wxMainClear' : 'wxExtraClear');
    const q = (inp ? inp.value : '').trim();
    st.q = q;
    if (clr) clr.hidden = !inp || !inp.value.length;
    clearTimeout(st.timer);
    if (!q) {
      ++st.seq;
      st.items = [];
      st.busy = false;
      st.err = '';
      paintWeatherResults(slot);
      return;
    }
    const exec = async () => {
      const mySeq = ++st.seq;
      st.busy = true;
      st.err = '';
      paintWeatherResults(slot);
      const j = await api('/api/settings/cities?q=' + encodeURIComponent(q));
      if (mySeq !== st.seq) return;
      st.busy = false;
      if (j && j.ok) {
        st.items = Array.isArray(j.items) ? j.items : [];
        st.err = st.items.length ? '' : `没找到与「${q}」匹配的城市，可试试拼音（如 beijing）或区县名`;
      } else {
        st.items = [];
        st.err = (j && j.error) || '搜索失败，请稍后再试';
      }
      paintWeatherResults(slot);
    };
    if (immediate) exec();
    else st.timer = setTimeout(exec, 260);
  }
  function clearCitySearch(slot) {
    const st = wxSearch[slot];
    clearTimeout(st.timer);
    ++st.seq;
    st.q = '';
    st.items = [];
    st.busy = false;
    st.err = '';
    const inp = $(slot === 'main' ? 'wxMainInp' : 'wxExtraInp');
    const clr = $(slot === 'main' ? 'wxMainClear' : 'wxExtraClear');
    if (inp && inp.value) inp.value = '';
    if (clr) clr.hidden = true;
    paintWeatherResults(slot);
  }
  function paintWeatherResults(slot) {
    const h0 = D.home;
    if (!h0) return;
    const city = val('home', 'city', h0.city) || '';
    const ex = val('home', 'extra_cities', h0.extra_cities) || [];
    const st = wxSearch[slot];
    const resId = slot === 'main' ? 'wxMainRes' : 'wxExtraRes';
    if (st.busy) {
      put(resId, '<div class="city-empty">正在搜索匹配的城市…</div>');
      return;
    }
    if (st.err) {
      put(resId, `<div class="city-empty">${esc(st.err)}</div>`);
      return;
    }
    if (!st.items.length) {
      put(resId, '');
      return;
    }
    const act = slot === 'main' ? 'pick-main-city' : 'add-extra-city';
    const html = st.items.map(it => {
      const name = String(it.name || '');
      const on = slot === 'main' ? (name === city) : (ex.includes(name) || name === city);
      const sub = slot === 'main'
        ? (name === city ? '当前主城市' : (it.sub || '点击设为主页天气'))
        : (name === city ? '已是主页城市' : ex.includes(name) ? '已在常看列表' : (it.sub ? '＋ ' + it.sub : '＋ 点击添加'));
      return `<button type="button" class="city-hit${on ? ' on' : ''}" data-c="${act}" data-v="${esc(name)}"><b>${esc(name)}</b><small>${esc(sub)}</small></button>`;
    }).join('');
    put(resId, html);
  }
  let rmCityArmed = null;
  function paintWeather() {
    const h0 = D.home;
    const msgEl = $('wxStateMsg'), bodyEl = $('weatherBody');
    if (!msgEl || !bodyEl) return;
    if (h0 === undefined) {
      msgEl.hidden = false;
      bodyEl.hidden = true;
      put('wxStateMsg', '正在读取…');
      return;
    }
    if (h0 === null) {
      msgEl.hidden = false;
      bodyEl.hidden = true;
      put('wxStateMsg', (loadedAt.home || failedPart.home) ? '主页服务没有响应，过一会儿再打开' : '正在读取…');
      return;
    }
    msgEl.hidden = true;
    bodyEl.hidden = false;
    const city = val('home', 'city', h0.city) || '—';
    const ex = val('home', 'extra_cities', h0.extra_cities) || [];
    if ($('wxMainCur').textContent !== city) $('wxMainCur').textContent = city;
    const cntTxt = `${ex.length} / 8`;
    if ($('wxExtraCount').textContent !== cntTxt) $('wxExtraCount').textContent = cntTxt;
    const tagsHtml = ex.length
      ? ex.map(c => {
          const isArmed = rmCityArmed && rmCityArmed.city === c && Date.now() < rmCityArmed.until;
          return `<button type="button" class="city-tag${isArmed ? ' armed' : ''}" data-c="rm-extra-city" data-v="${esc(c)}" aria-label="移除 ${esc(c)}"><span>${esc(isArmed ? '确认移除 ' + c : c)}</span><i>×</i></button>`;
        }).join('')
      : '<span class="city-empty">还没有常看城市，在下方输入搜索即可添加</span>';
    put('wxExtraTags', tagsHtml);
    paintWeatherResults('main');
    paintWeatherResults('extra');
  }
  for (const [slot, inpId, btnId, clrId] of [
    ['main', 'wxMainInp', 'wxMainBtn', 'wxMainClear'],
    ['extra', 'wxExtraInp', 'wxExtraBtn', 'wxExtraClear'],
  ]) {
    $(inpId).addEventListener('input', () => runCitySearch(slot, false));
    $(inpId).addEventListener('keydown', e => {
      if (e.key === 'Enter') {
        e.preventDefault();
        runCitySearch(slot, true);
      }
    });
    $(btnId).addEventListener('click', () => runCitySearch(slot, true));
    $(clrId).addEventListener('click', () => clearCitySearch(slot));
  }

  /* ---- 音乐：播放设置，和自己的三种曲库（NAS音乐 / 飞牛音乐 / SMB共享，各管各的） ----
     2026-12-10 Claude 重排：三种曲库合成一张卡，一种一行，点名字展开填写，右边是开关；一次只展开一种。
     地址栏先填好开头（http:// 或 smb://），光标停在后面接着输，键盘先出数字，回车跳到下一格；
     没打开时按钮是「保存并打开」，不用回头再按开关。行里的小圆点是服务器当时真实的连接情况。 */
  const NAS_ORDER = ['subsonic', 'fnmusic', 'smb'];
  const NAS_META = {
    subsonic: {
      defName: 'NAS音乐', what: 'Navidrome 等音乐服务器', head: 'http://', eg: '例如 http://192.168.1.10:4533', userPh: '登录用户名', passPh: '登录密码',
      ico: '<rect x="3.5" y="4" width="17" height="6.5" rx="2"/><rect x="3.5" y="13.5" width="17" height="6.5" rx="2"/><path d="M7.5 7.2h.01M7.5 16.8h.01M12 7.2h4.5M12 16.8h4.5"/>',
    },
    fnmusic: {
      defName: '飞牛音乐', what: '飞牛 NAS 自带的「音乐」', head: 'http://', eg: '例如 http://192.168.1.10:5666', userPh: '飞牛用户名', passPh: '飞牛密码',
      ico: '<path d="M6.5 18.5h11a4 4 0 0 0 .8-7.9A5.5 5.5 0 0 0 7.7 9a3.8 3.8 0 0 0-1.2 9.5z"/><path d="M10.8 11.8v4.2M10.8 11.8l3.6-.8v3.6"/><circle cx="9.6" cy="16" r="1.2"/><circle cx="13.2" cy="14.7" r="1.2"/>',
    },
    smb: {
      defName: 'SMB共享', what: 'NAS 或电脑上的共享文件夹', head: 'smb://', eg: '例如 smb://192.168.1.10/music，最后是共享文件夹名', userPh: '没有就留空', passPh: '没有就留空',
      ico: '<path d="M3.5 7a2 2 0 0 1 2-2h3.8l1.8 2h7.4a2 2 0 0 1 2 2v5.5a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"/><path d="M12 16.5v3M7.5 19.5h9"/>',
    },
  };
  const nasDrafts = Object.fromEntries(NAS_ORDER.map(src => [src, {
    dirty: false, enabled: false, name: NAS_META[src].defName, url: '', username: '',
    password: '', hasPassword: false, savedUrl: '', savedUsername: '',
    rawStream: true, passVisible: false, busy: '', expanded: false, statusMsg: '', statusKind: '',
  }]));
  const nasLive = {};        // src -> { ok, error, detail, at }：服务器最近一次的回答（打开这一栏时问一次，测试和保存也算）
  let nasInputsBuilt = false;
  let nasWant = '';          // 音乐页点「设置」过来的：数据到了就展开这一种
  // 只剩开头算没填；把整条地址接在开头后面输的，以后面那个开头为准
  function nasUrlValue(raw) {
    const v = String(raw || '').trim().replace(/^(?:(?:https?|smb|cifs):[\/\\]*)+(?=(?:https?|smb|cifs):[\/\\]{2})/i, '');
    return /^(?:https?|smb|cifs):[\/\\]*$/i.test(v) ? '' : v;
  }
  function nasUrlShown(src, raw) {
    const v = nasUrlValue(raw), head = NAS_META[src].head;
    return !v ? head : /^[a-z]+:/i.test(v) && /^[a-z]+:[\/\\]{2}/i.test(v) ? v : head + v.replace(/^[\/\\]+/, '');
  }
  const nasErr = r => String((r && r.error) || '没有回应，请检查地址和密码').replace(/^无法连接服务器[：:]\s*/, '');
  const nasSaved = src => {
    const map = D.music && D.music.nas_sources;
    return (map && typeof map === 'object' ? map[src] : src === 'subsonic' && D.music && D.music.subsonic) || {};
  };
  function nasRead(src) {    // 输入框 → 草稿；改回原样就不算改过
    const d = nasDrafts[src], s = nasSaved(src), def = NAS_META[src].defName;
    if (!$('nasUrl_' + src)) return d;
    d.url = nasUrlValue($('nasUrl_' + src).value);
    d.name = $('nasName_' + src).value;
    d.username = $('nasUser_' + src).value;
    d.password = $('nasPass_' + src).value;
    d.dirty = !!d.password || d.url !== (s.url || '') || d.username.trim() !== (s.username || '')
      || (d.name.trim() || def) !== (s.name || def) || d.rawStream !== (s.raw_stream !== false);
    return d;
  }
  function nasCanKeepSavedPw(src) {
    const d = nasDrafts[src];
    return !!(d.hasPassword && d.url.trim() === d.savedUrl.trim() && d.username.trim() === d.savedUsername.trim());
  }
  const nasPassPh = src => nasCanKeepSavedPw(src) ? '已保存，不改就留空' : NAS_META[src].passPh;
  const nasReady = src => {
    const d = nasDrafts[src];
    return src === 'smb' ? !!d.url : !!(d.url && d.username.trim() && (d.password || nasCanKeepSavedPw(src)));
  };
  function syncNasDraftsFromData() {
    for (const src of NAS_ORDER) {
      const d = nasDrafts[src], s = nasSaved(src);
      d.savedUrl = s.url || '';
      d.savedUsername = s.username || '';
      d.hasPassword = !!s.has_password;
      if (!d.dirty && !d.busy) {
        d.enabled = !!s.enabled;
        d.name = s.name || NAS_META[src].defName;
        d.url = s.url || '';
        d.username = s.username || '';
        d.password = '';
        d.rawStream = s.raw_stream !== false;
      }
    }
  }
  function nasRowState(src) {       // [圆点颜色, 一句话]
    const s = nasSaved(src), live = nasLive[src], meta = NAS_META[src];
    const as = s.name && s.name !== meta.defName ? `，显示为「${s.name}」` : '';
    if (s.active) return live && live.ok === false ? ['bad', '已打开，现在连不上'] : live && live.ok ? ['ok', '连接正常' + as] : ['', '已打开' + as];
    return s.configured ? ['', '填好了，没打开'] : ['none', meta.what];
  }
  function nasMsgText(src) {
    const d = nasDrafts[src], s = nasSaved(src), live = nasLive[src];
    if (d.statusMsg) return [d.statusKind, d.statusMsg];
    if (d.dirty) return ['', !d.url && s.url ? '清除后，要听得重新填写' : '改了还没保存'];
    if (s.active && live && live.ok === false) return ['bad', live.error];
    if (s.active) return live && live.ok ? ['ok', '连接正常' + (live.detail ? ' · ' + live.detail : '')] : ['', '已打开'];
    return ['', s.configured ? '打开后在音乐页「本地曲库」里听' : src === 'smb' ? '填好地址就能打开' : '填好这三项就能打开'];
  }
  // 右边那颗主按钮跟着情况变：改过是保存，连不上是重新连接，都好就直接去听；地址删空了是清掉这一项
  function nasMainBtn(src) {
    const d = nasDrafts[src], live = nasLive[src];
    if (d.busy === 'save') return ['nas-save', '请稍等…'];
    if (!d.url && nasSaved(src).url) return ['nas-clear', '清除这项设置'];
    if (d.enabled && !d.dirty) return live && live.ok === false ? ['nas-save', '重新连接'] : ['nas-play', '去听歌'];
    return ['nas-save', d.enabled ? '保存' : '保存并打开'];
  }
  const nasField = (src, pfx, label, attrs, cls = '', extra = '') => `<div class="sub-field ${cls}"><small>${label}</small>${extra ? '<div class="sub-pass-wrap">' : ''}<input class="sub-inp" id="${pfx}${src}" autocomplete="off" spellcheck="false" ${attrs}>${extra ? extra + '</div>' : ''}</div>`;
  function nasRowHtml(src) {
    const meta = NAS_META[src];
    return `<div class="rw nas-row" id="nasCard_${src}">`
      + `<button type="button" class="nas-open" id="nasExpBtn_${src}" data-c="nas-exp" data-src="${src}" aria-expanded="false"><i class="nas-ico"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${meta.ico}</svg></i>`
      + `<span class="lb"><b>${esc(meta.defName)}</b><span class="nas-st" id="nasHdSub_${src}"><i></i><em></em></span></span><span class="nas-set"><em>设置</em>${chev(false)}</span></button>`
      + `<button type="button" class="switch" id="nasEnSw_${src}" role="switch" aria-checked="false" aria-label="打开${esc(meta.defName)}" data-c="nas-en" data-src="${src}"><i></i></button></div>`
      + `<div class="nas-body" id="nasBody_${src}" hidden>`
      + nasField(src, 'nasUrl_', `服务器地址<em>${esc(meta.eg)}</em>`, `type="text" inputmode="decimal" maxlength="256" enterkeyhint="next" placeholder="${meta.head}"`, 'full')
      + nasField(src, 'nasUser_', '用户名', `type="text" maxlength="128" data-kb-lang="en" enterkeyhint="next" placeholder="${esc(meta.userPh)}"`)
      + nasField(src, 'nasPass_', '密码', 'type="password" maxlength="128" data-kb-lang="en" data-kb-enter="连接"', '', `<button type="button" class="sub-eye" id="nasEyeBtn_${src}">显示</button>`)
      + nasField(src, 'nasName_', '曲库里显示的名字', `type="text" maxlength="32" data-kb-lang="zh" enterkeyhint="done" placeholder="${esc(meta.defName)}"`, 'wide')
      + (src === 'subsonic' ? `<div class="nas-raw full"><div class="lb"><b>原样播放无损</b><span>FLAC、WAV 不让服务器转码，音质最好</span></div><button type="button" class="switch" id="nasRawSw_subsonic" role="switch" aria-checked="true" aria-label="原样播放无损" data-c="nas-raw" data-src="subsonic"><i></i></button></div>` : '')
      + `<div class="sub-foot full"><span class="sub-msg" id="nasMsg_${src}" role="status"></span><div class="sub-acts"><button type="button" class="bt" id="nasTestBtn_${src}" data-c="nas-test" data-src="${src}">测试连接</button><button type="button" class="bt solid" id="nasSaveBtn_${src}" data-c="nas-save" data-src="${src}">保存并打开</button></div></div></div>`;
  }
  function bindNasInputs(src) {
    const d = nasDrafts[src], u = $('nasUrl_' + src), usr = $('nasUser_' + src), pw = $('nasPass_' + src), nm = $('nasName_' + src);
    for (const el of [u, usr, pw, nm]) el.addEventListener('input', () => {
      nasRead(src);
      d.statusMsg = '';
      paintSubsonic();
    });
    const toEnd = () => { if (!nasUrlValue(u.value)) u.setSelectionRange(u.value.length, u.value.length); };
    u.addEventListener('focus', () => { if (!u.value) u.value = NAS_META[src].head; requestAnimationFrame(toEnd); });
    u.addEventListener('click', toEnd);
    u.addEventListener('blur', () => { u.value = nasUrlShown(src, u.value); });
    const onEnter = (el, go) => el.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); go(); } });
    onEnter(u, () => usr.focus());
    onEnter(usr, () => pw.focus());
    onEnter(pw, () => nasSave(src));
    onEnter(nm, () => blurSheetInput());
    $('nasEyeBtn_' + src).addEventListener('pointerdown', e => {
      e.preventDefault();
      d.passVisible = !d.passVisible;
      paintSubsonic();
    });
  }
  function paintSubsonic() {
    const host = $('musicSubBox');
    if (!host) return;
    if (!D.music) { host.innerHTML = ''; nasInputsBuilt = false; return; }
    // 只在音乐服务明确缺少接口时收起表单；连接超时不应丢掉编辑中的配置。
    if (D.music.nas_supported === false) {
      nasInputsBuilt = false;
      host.innerHTML = grpBtn('NAS 和共享文件夹', '当前音乐服务暂不支持网络曲库，可播放本地或 U 盘音乐', '');
      return;
    }
    syncNasDraftsFromData();
    if (!nasInputsBuilt || !$('nasUrl_' + NAS_ORDER[0])) {
      nasInputsBuilt = true;
      host.innerHTML = '<div id="nasGrp"></div>' + box(NAS_ORDER.map(nasRowHtml).join(''));
      for (const src of NAS_ORDER) bindNasInputs(src);
    }
    const anyOn = NAS_ORDER.some(src => nasSaved(src).active);
    put('nasGrp', grpBtn('NAS 和共享文件夹', (anyOn ? '' : '打开后') + '在音乐页「本地曲库」里听', anyOn ? '<button type="button" class="plg-grp-btn" data-c="nas-play">打开曲库</button>' : ''));
    const ae = document.activeElement;
    const setVal = (id, v) => { const el = $(id); if (el && el !== ae && el.value !== v) el.value = v; };
    const setText = (el, v) => { if (el && el.textContent !== v) el.textContent = v; };
    const setSw = (el, on, busy) => { el.setAttribute('aria-checked', on ? 'true' : 'false'); el.dataset.next = on ? '0' : '1'; el.disabled = !!busy; };
    for (const src of NAS_ORDER) {
      const d = nasDrafts[src], [dot, line] = nasRowState(src), [kind, msg] = nasMsgText(src), [act, label] = nasMainBtn(src);
      const st = $('nasHdSub_' + src), exp = $('nasExpBtn_' + src), save = $('nasSaveBtn_' + src), pw = $('nasPass_' + src);
      $('nasCard_' + src).classList.toggle('on', !!nasSaved(src).active);
      st.className = 'nas-st ' + dot;
      setText(st.lastElementChild, line);
      exp.setAttribute('aria-expanded', d.expanded ? 'true' : 'false');
      setText(exp.querySelector('.nas-set em'), d.expanded ? '收起' : '设置');
      $('nasBody_' + src).hidden = !d.expanded;
      setSw($('nasEnSw_' + src), d.enabled, d.busy);
      if (src === 'subsonic') setSw($('nasRawSw_subsonic'), d.rawStream, d.busy);
      setVal('nasUrl_' + src, nasUrlShown(src, d.url));
      setVal('nasName_' + src, d.name);
      setVal('nasUser_' + src, d.username);
      setVal('nasPass_' + src, d.password);
      if (pw.type !== (d.passVisible ? 'text' : 'password')) pw.type = d.passVisible ? 'text' : 'password';
      if (pw.placeholder !== nasPassPh(src)) pw.placeholder = nasPassPh(src);
      setText($('nasEyeBtn_' + src), d.passVisible ? '隐藏' : '显示');
      $('nasMsg_' + src).className = 'sub-msg ' + kind;
      setText($('nasMsg_' + src), msg);
      $('nasTestBtn_' + src).hidden = act === 'nas-clear' || label === '重新连接';
      $('nasTestBtn_' + src).disabled = !!d.busy;
      setText($('nasTestBtn_' + src), d.busy === 'test' ? '测试中…' : '测试连接');
      save.disabled = !!d.busy;
      save.dataset.c = act;
      setText(save, label);
    }
    if (nasWant) { const src = nasWant; nasWant = ''; openNasForm(src); }
  }
  // 展开一种，别的收起来；横屏放不下整张表单时把这一行滚到最上面
  function openNasForm(src, on = true) {
    if (!D.music || !nasInputsBuilt) { nasWant = on ? src : ''; return; }
    for (const k of NAS_ORDER) nasDrafts[k].expanded = on && k === src;
    paintSubsonic();
    if (on) requestAnimationFrame(() => {
      const p = $('settingsPanel'), y = el => el.offsetTop - p.offsetTop, body = $('nasBody_' + src);
      if (y(body) + body.offsetHeight > p.scrollTop + p.clientHeight) p.scrollTop = y($('nasCard_' + src)) - 8;
    });
  }
  addEventListener('ts-settings-part', e => {
    const { section, part } = (e && e.detail) || {};
    if (section === 'music' && nasDrafts[part]) openNasForm(part);
  });
  function nasPlay(src) {
    $('settingsClose').click();
    if (window.__tsOpenSub) window.__tsOpenSub('http://127.0.0.1:8091/', src ? 'openLib-' + src : 'openLib');
  }
  // 打开这一栏时，开着的曲库各问一次：圆点说的是现在的情况，不是上次保存时的
  function nasCheckLive() {
    if (cur !== 'music' || !D.music || D.music.nas_supported === false) return;
    for (const src of NAS_ORDER) {
      const s = nasSaved(src), d = nasDrafts[src], live = nasLive[src];
      if (!s.active || d.busy || d.dirty || (live && Date.now() - live.at < 60000)) continue;
      const seq = { ...live, at: Date.now() };
      nasLive[src] = seq;
      api('/api/settings/music/subsonic', { action: 'test', source: src, protocol: src, url: s.url, username: s.username }).then(j => {
        if (nasLive[src] !== seq || nasDrafts[src].busy) return;
        nasLive[src] = { ok: !!j.ok, error: nasErr(j), detail: j.detail || '', at: Date.now() };
        paintSubsonic();
      });
    }
  }
  function nasSave(src) {
    const d = nasRead(src);
    if (d.busy) return;
    if (!nasReady(src)) {
      const miss = !d.url ? 'nasUrl_' : !d.username.trim() ? 'nasUser_' : 'nasPass_';
      d.statusKind = 'bad';
      d.statusMsg = miss === 'nasUrl_' ? '还没填服务器地址' : miss === 'nasUser_' ? '还没填用户名' : '还没填密码';
      paintSubsonic();
      return $(miss + src).focus();
    }
    const was = d.enabled;
    d.enabled = true;
    postNasSource(src, 'save', was);
  }
  async function postNasSource(src, action, revertEnabled = undefined) {
    if (!D.music || D.music.nas_supported === false) return;
    const d = nasRead(src), meta = NAS_META[src];
    if (d.busy) return;
    blurSheetInput();
    d.busy = action === 'test' ? 'test' : 'save';
    d.statusKind = '';
    d.statusMsg = action === 'save' && !d.enabled ? '正在关闭…' : '正在连接…';
    if (action === 'save') setSaveBadge('busy');
    paintSubsonic();
    const payload = {
      action, source: src, protocol: src, enabled: !!d.enabled, name: (d.name || '').trim() || meta.defName,
      url: d.url, username: d.username.trim(), raw_stream: !!d.rawStream, test: action === 'save' && !!d.enabled,
    };
    if (!d.url && action === 'save') Object.assign(payload, { username: '', clear_password: true });
    if (d.password) payload.password = d.password;
    const j = await api('/api/settings/music/subsonic', payload);
    const test = action === 'test' ? j : j.ok && j.test;
    d.busy = '';
    d.statusMsg = d.statusKind = '';
    if (test && (action === 'save' || (!d.dirty && d.enabled))) nasLive[src] = { ok: !!test.ok, error: nasErr(test), detail: test.detail || '', at: Date.now() };
    if (!j.ok) {
      if (typeof revertEnabled === 'boolean') d.enabled = revertEnabled;
      d.statusKind = 'bad';
      d.statusMsg = nasErr(j);
      setSaveBadge('');
    } else if (action === 'test') {
      d.statusKind = 'ok';
      d.statusMsg = '能连上' + (j.detail ? ' · ' + j.detail : '') + (d.dirty || !d.enabled ? '，点右边保存' : '');
    } else {
      if (j.music) { D.music = j.music; loadedAt.music = Date.now(); }
      d.dirty = false;
      d.password = '';
      setSaveBadge('ok');
      if (test && !test.ok) {
        d.statusKind = 'bad';
        d.statusMsg = '保存了，但连不上：' + nasErr(test);
      } else toast(d.enabled ? `${payload.name}已打开，在音乐页「本地曲库」里听` : d.url ? `${payload.name}已关闭` : '已清除');
    }
    paintSubsonic();
  }
  function paintMusic() {
    const m = D.music;
    if (m === undefined) return;
    let h = '';
    if (m) {
      const accounts = [];
      if (m.netease_logged_in) accounts.push('网易云音乐');
      if (m.logged_in) accounts.push(m.vip ? 'QQ 音乐会员' : 'QQ 音乐');
      const summary = accounts.length ? '已登录 · ' + accounts.join('、') : '登录后同步歌单';
      h += grpBtn('播放与音质', summary,
        `<button type="button" class="plg-grp-btn" data-c="open-music"${accounts.length ? '>打开音乐' : ' data-v="openAccount">扫码登录'}</button>`);
      h += box(row('在线音质', '', seg('music', 'quality_level', m.quality_level, [['lossless', '无损'], ['hq', '高品质'], ['standard', '标准']]))
        + row('播放顺序', '', seg('music', 'play_mode', m.play_mode, [['loop', '列表循环'], ['single', '单曲'], ['shuffle', '随机']]))
        + row('电台和听书', '', seg('music', 'radio_audio_mode', m.radio_audio_mode, [['hifi', '高保真'], ['voice', '听人声'], ['raw', '原声']]))
        + row('缓存上限', '超过就清掉最早的', step('music', 'max_cache_mb', m.max_cache_mb, 50, 500, 50, x => x + ' MB')));
    } else if ((failedPart.music && m === null) || (loadedAt.music && m === null)) h += down('音乐服务');
    put('musicBody', h || '<div class="loading">正在读取…</div>');
    paintSubsonic();
  }

  /* ---- 系统 ---- */
  const gb = n => (n / 1073741824).toFixed(1) + ' GB';
  function paintSys() {
    const s = D.system;
    if (!s) return;
    const up = s.uptime == null ? '—' : s.uptime >= 86400 ? `${Math.floor(s.uptime / 86400)} 天 ${Math.floor(s.uptime % 86400 / 3600)} 小时` : s.uptime >= 3600 ? `${Math.floor(s.uptime / 3600)} 小时 ${Math.floor(s.uptime % 3600 / 60)} 分` : `${Math.floor(s.uptime / 60)} 分钟`;
    const f = (k, v, cls = '', extra = '') => `<div class="fact"><small>${esc(k)}</small><b class="${cls}">${esc(v)}</b>${extra}</div>`;
    let diskText = '—', diskBar = '';
    if (s.disk && s.disk.total > 0) {
      const pct = Math.min(100, Math.max(0, Math.round(s.disk.used / s.disk.total * 100)));
      const bcls = pct >= 85 ? 'bad' : pct >= 70 ? 'warn' : '';
      diskText = `${gb(s.disk.used)} / ${gb(s.disk.total)} · ${pct}%`;
      diskBar = `<div class="fact-bar"><i class="${bcls}" style="width:${pct}%"></i></div>`;
    }
    put('facts', f('语音', s.audio && s.hub ? '正常' : s.audio ? '网关没响应' : '音频异常', s.audio && s.hub ? 'ok' : 'bad')
      + f('麦克风', s.mic === false ? '机身开关已关' : '已打开', s.mic === false ? 'bad' : 'ok')
      + f('地址', s.ip || '没有联网') + f('开机', up)
      + f('存储', diskText, '', diskBar)
      + f('内存 · 温度', `${s.mem ? '空闲 ' + gb(s.mem.available) : '—'}${s.temp != null ? ` · ${s.temp}°` : ''}`));
  }

  /* ---- 插件中心（独立设置页签：4 大分类 + 15 项可控制开关） ---- */
  function paint() {
    if (!$('settings').classList.contains('on')) return;
    if (cur === 'voice') paintVoice();
    else if (cur === 'weather') paintWeather();
    else if (cur === 'music') paintMusic();
    else if (cur === 'plugins') paintPlugins();
    else if (cur === 'sys') { paintSys(); }
  }

  let plgState = null, plgLoadedAt = 0, plgBusy = false, selfPlgEmit = false;
  function emitPluginsChanged(flags) {
    selfPlgEmit = true;
    try { dispatchEvent(new CustomEvent('ts-plugins-changed', { detail: flags || {} })); }
    finally { selfPlgEmit = false; }
  }
  async function loadPlugins(force) {
    if (!force && plgState && Date.now() - plgLoadedAt < 20000) { paintPlugins(); return; }
    try {
      const r = await fetch('/api/plugins', { cache: 'no-store' });
      const j = await r.json().catch(() => null);
      if (j && j.ok) {
        plgState = j;
        plgLoadedAt = Date.now();
        window.__tsPlugins = j.flags || {};
        emitPluginsChanged(j.flags || {});
        if ($('settings').classList.contains('on') && cur === 'plugins') paintPlugins();
      }
    } catch (e) {}
  }
  function paintPlugins() {
    const host = $('pluginsBox');
    if (!host) return;
    if (!plgState || !Array.isArray(plgState.plugins)) {
      host.innerHTML = '<div class="loading">正在读取插件…</div>';
      return;
    }
    const rawFlags = plgState.raw_flags || plgState.flags || {};
    const effFlags = plgState.flags || rawFlags;
    const actMb = plgState.active_service_mb;
    const savedMb = Number(plgState.saved_est_mb || 0);
    const statParts = [];
    if (actMb != null) statParts.push(`运行 ${actMb} MB`);
    if (savedMb > 0) statParts.push(`已省约 ${savedMb} MB`);
    else statParts.push('全部后台已开启');
    const rowHtml = it => {
      const notInst = it.kind === 'service' && it.installed === false;
      const on = !notInst && !!it.enabled && effFlags[it.id] !== false;
      let sub = it.desc || '';
      if (it.kind === 'service') {
        if (notInst) sub = '本机未安装该可选服务 · ' + sub;
        else if (it.active === true && it.pss_mb != null) sub = `运行中 · ${it.pss_mb} MB · ` + sub;
        else if (!on) sub = `已关闭（省约 ${it.est_mb || 0} MB）· ` + sub;
        else if (it.id === 'tutor' && it.active === false) sub = '按需待命 · ' + sub;
        if (it.warn && on) sub += `（${it.warn}）`;
      }
      const missTag = notInst ? '<em class="plg-miss">未安装</em>' : '';
      return `<div class="rw${plgBusy ? ' off' : ''}"><div class="lb"><b>${esc(it.name)}${missTag}</b><span>${esc(sub)}</span></div><button type="button" class="switch" role="switch" aria-checked="${on ? 'true' : 'false'}" aria-label="${esc(it.name)}" data-c="plg-sw" data-v="${esc(it.id)}" data-next="${on ? '0' : '1'}" ${plgBusy ? 'disabled' : ''}><i></i></button></div>`;
    };
    const groups = Array.isArray(plgState.groups) && plgState.groups.length
      ? plgState.groups
      : [
          { id: 'services', name: '后台独立服务', desc: '关掉可停进程省内存', bulk_toggle: false },
          { id: 'toolbox', name: '学习工具箱', desc: '', bulk_toggle: true },
          { id: 'focus_sleep', name: '专注与睡眠', desc: '', bulk_toggle: true },
          { id: 'family', name: '家庭生活与沟通', desc: '', bulk_toggle: true },
        ];
    const groupSections = groups.map(g => {
      const items = plgState.plugins.filter(x => (x.group || (x.kind === 'service' ? 'services' : 'family')) === g.id);
      if (!items.length) return '';
      const onCount = items.filter(it => !!it.enabled).length;
      const bulkBtn = g.bulk_toggle
        ? `<button type="button" class="plg-grp-btn" data-c="plg-grp" data-v="${esc(g.id)}" data-next="${onCount > 0 ? '0' : '1'}" ${plgBusy ? 'disabled' : ''}>${onCount > 0 ? '全部关闭' : '全部开启'}</button>`
        : '';
      const subDesc = g.id === 'services' ? (statParts.join(' · ') || g.desc) : (g.desc || '');
      const head = `<div class="grp plg-grp"><div class="plg-grp-l"><span>${esc(g.name)}</span>${subDesc ? `<small>${esc(subDesc)}</small>` : ''}</div><div class="plg-grp-r"><span class="plg-grp-cnt${onCount === items.length ? ' all' : ''}">${onCount} / ${items.length}</span>${bulkBtn}</div></div>`;
      return head + box(items.map(rowHtml).join(''));
    }).join('');
    const cores = Array.isArray(plgState.core) ? plgState.core : [];
    const lockSvg = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="11" width="16" height="9" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>';
    const coreHtml = cores.length
      ? grp('系统核心与桌面常驻', '永久保护，维持统一桌面美观与底座稳定')
        + `<div class="box pad"><div class="plg-cores">${cores.map(c => `<span class="plg-core">${lockSvg}${esc(c.name)}</span>`).join('')}</div></div>`
      : '';
    host.innerHTML = groupSections + coreHtml;
  }
  async function applyPluginPost(body, label) {
    if (plgBusy) return;
    plgBusy = true;
    setSaveBadge('busy');
    paintPlugins();
    try {
      const j = await api('/api/plugins', body);
      plgBusy = false;
      if (j && j.ok) {
        plgState = j;
        plgLoadedAt = Date.now();
        window.__tsPlugins = j.flags || {};
        emitPluginsChanged(j.flags || {});
        setSaveBadge('ok');
        toast(label);
      } else {
        setSaveBadge('');
        toast((j && j.error) || '插件切换失败', 'error');
        await loadPlugins(true);
      }
      paintPlugins();
    } catch (e) {
      plgBusy = false;
      setSaveBadge('');
      paintPlugins();
      toast('没有响应，稍后再试', 'error');
    }
  }

  /* ---- 打开 / 换栏：读这一栏要的 ---- */
  addEventListener('ts-settings-section', e => {
    cur = e.detail;
    if (cur !== 'voice') stopWakeTest(true);
    if (cur === 'plugins') loadPlugins(false);
    else {
      for (const p of [].concat(PART[cur] || [])) load(p).then(() => { if (p === 'music') nasCheckLive(); });
    }
    paint();
  });
  addEventListener('ts-voice-tool', e => {
    const t = e && e.detail;
    if (!t || t.source === 'hub') return;
    for (const k of Object.keys(loadedAt)) delete loadedAt[k];
    if ($('settings').classList.contains('on') && cur !== 'plugins') {
      for (const p of [].concat(PART[cur] || [])) load(p, true);
    }
  });
  addEventListener('ts-plugins-changed', () => {
    if (selfPlgEmit) return;
    plgLoadedAt = 0;
    if ($('settings').classList.contains('on') && cur === 'plugins' && !plgBusy) {
      loadPlugins(true);
    }
  });
  addEventListener('ts-assistant-changed', e => {
    const d = e && e.detail;
    if (!d || typeof d !== 'object') return;
    if (pending.assistant || inflight.assistant) return;
    D.assistant = d;
    loadedAt.assistant = Date.now();
    delete failedPart.assistant;
    if ($('settings').classList.contains('on') && cur === 'voice') paintVoice();
  });
  let sysTimer = 0;
  new MutationObserver(() => {
    const on = $('settings').classList.contains('on');
    clearInterval(sysTimer); sysTimer = 0;
    if (on) {
      if (cur === 'plugins') loadPlugins(false);
      else {
        for (const p of [].concat(PART[cur] || [])) load(p);
      }
      sysTimer = setInterval(() => { if (cur === 'sys' && !document.hidden) load('system', true); }, 10000);
      paint();
    } else {
      stopWakeTest(true);
      for (const p of Object.keys(pending)) flush(p);
      clearCitySearch('main');
      clearCitySearch('extra');
      subDraft.dirty = false;
      subDraft.password = '';
      subDraft.statusMsg = '';
      subDraft.statusKind = '';
      subDraft.passVisible = false;
      advOpen.wake = advOpen.listen = advOpen.edgeVoices = advOpen.study = false;
      setSaveBadge('');
    }
  }).observe($('settings'), { attributes: true, attributeFilter: ['class'] });
  function stepOnce(b) {
    if (!b || b.disabled) return false;
    const { p, k } = b.dataset;
    const lo = +b.dataset.lo, hi = +b.dataset.hi, d = +b.dataset.d, now = +val(p, k, +b.dataset.now);
    const next = Math.max(lo, Math.min(hi, Math.round((now + d) * 100) / 100));
    if (next === now) return false;
    change(p, { [k]: next }, p === 'assistant' ? 900 : 500);
    return true;
  }
  let stepT1 = 0, stepT2 = 0, stepHeldUntil = 0;
  const stopStepHold = () => { clearTimeout(stepT1); clearInterval(stepT2); stepT1 = 0; stepT2 = 0; };
  $('settingsPanel').addEventListener('pointerdown', e => {
    if (e.button != null && e.button > 0) return;
    const t = elTarget(e);
    const b = t && t.closest && t.closest('[data-c="step"]');
    if (!b || b.disabled) return;
    stopStepHold();
    const { p, k, d } = b.dataset;
    const findCur = () => $('settingsPanel').querySelector(`[data-c="step"][data-p="${p}"][data-k="${k}"][data-d="${d}"]`);
    stepT1 = setTimeout(() => {
      stepHeldUntil = performance.now() + 500;
      if (!stepOnce(findCur())) { stopStepHold(); return; }
      stepT2 = setInterval(() => {
        stepHeldUntil = performance.now() + 300;
        if (!stepOnce(findCur())) stopStepHold();
      }, 110);
    }, 400);
    const up = () => {
      stopStepHold();
      window.removeEventListener('pointerup', up, true);
      window.removeEventListener('pointercancel', up, true);
    };
    window.addEventListener('pointerup', up, true);
    window.addEventListener('pointercancel', up, true);
  });
  $('settingsPanel').addEventListener('click', e => {
    const t = elTarget(e);
    const b = t && t.closest && t.closest('[data-c]');
    if (!b) return;
    const { c, p, k } = b.dataset;
    if (c === 'sw') change(p, { [k]: b.getAttribute('aria-checked') !== 'true' });
    else if (c === 'seg') {
      if (p === 'assistant' && k === 'edge_voice') advOpen.edgeVoices = false;
      if (!b.classList.contains('on')) change(p, { [k]: b.dataset.v });
      else if (p === 'assistant' && k === 'edge_voice') paint();
    } else if (c === 'thr-preset') {
      const thr = Number(b.dataset.v);
      change('assistant', { kws_threshold: thr }, 120);
    } else if (c === 'adv') {
      advOpen[b.dataset.v] = !advOpen[b.dataset.v];
      paint();
    } else if (c === 'step') {
      if (performance.now() < stepHeldUntil) { stepHeldUntil = 0; return; }
      stepOnce(b);
    } else if (c === 'word') {
      const maxAct = Number((D.assistant && D.assistant.max_active_wake_words) || 2);
      const on = val('assistant', 'wake_words', D.assistant.wake_words.filter(w => w.on).map(w => w.raw));
      const next = on.includes(b.dataset.v) ? on.filter(w => w !== b.dataset.v) : [...on, b.dataset.v];
      if (!next.length) return toast('至少要留一个唤醒词');
      if (next.length > maxAct) return toast(`最多同时启用 ${maxAct} 个唤醒词，请先取消一个`, 'error');
      change('assistant', { wake_words: D.assistant.wake_words.map(w => w.raw).filter(w => next.includes(w)) }, 900);
    } else if (c === 'word-del') {
      const targetRaw = b.dataset.v;
      if (!targetRaw) return;
      const already = !!(wkCustom.armedDel && wkCustom.armedDel.raw === targetRaw && Date.now() < wkCustom.armedDel.until);
      if (!already) {
        wkCustom.armedDel = { raw: targetRaw, until: Date.now() + 4000 };
        paintVoice();
        setTimeout(() => {
          if (wkCustom.armedDel && wkCustom.armedDel.raw === targetRaw && Date.now() >= wkCustom.armedDel.until) {
            wkCustom.armedDel = null;
            if (cur === 'voice') paintVoice();
          }
        }, 4100);
        return toast('再点一下「确认删」即可删除该自定义唤醒词');
      }
      wkCustom.armedDel = null;
      deleteCustomWakeWord(targetRaw);
    } else if (c === 'wk-poly') {
      const idx = Number(b.dataset.i);
      const pr = wkCustom.preview;
      if (!pr || !Array.isArray(pr.chars) || !pr.chars[idx] || !Array.isArray(pr.chars[idx].options)) return;
      const opts = pr.chars[idx].options;
      if (opts.length < 2) return;
      const curP = pr.chars[idx].pinyin;
      const nextP = opts[(opts.indexOf(curP) + 1) % opts.length];
      wkCustom.readings = pr.chars.map((c, j) => (j === idx ? nextP : c.pinyin));
      requestWakePreview(true);
    } else if (c === 'pick-main-city') {
      const chosen = b.dataset.v;
      if (!chosen) return;
      blurSheetInput();
      clearCitySearch('main');
      change('home', { city: chosen });
    } else if (c === 'add-extra-city') {
      const chosen = b.dataset.v;
      if (!chosen || !D.home) return;
      const mainCity = val('home', 'city', D.home.city) || '';
      if (chosen === mainCity) return toast(`「${chosen}」已经是主页天气城市`);
      const ex = (val('home', 'extra_cities', D.home.extra_cities) || []).slice();
      if (ex.includes(chosen)) return toast(`「${chosen}」已在常看城市里`);
      if (ex.length >= 8) return toast('最多 8 个，请先点 × 移除一个');
      ex.push(chosen);
      blurSheetInput();
      clearCitySearch('extra');
      change('home', { extra_cities: ex });
    } else if (c === 'rm-extra-city') {
      if (!D.home) return;
      const cityVal = b.dataset.v;
      const hitClose = !!(t && t.closest && t.closest('i'));
      const alreadyArmed = !!(rmCityArmed && rmCityArmed.city === cityVal && Date.now() < rmCityArmed.until);
      if (!hitClose && !alreadyArmed) {
        rmCityArmed = { city: cityVal, until: Date.now() + 3500 };
        paintWeather();
        setTimeout(() => {
          if (rmCityArmed && rmCityArmed.city === cityVal && Date.now() >= rmCityArmed.until) {
            rmCityArmed = null;
            if (cur === 'weather') paintWeather();
          }
        }, 3600);
        return;
      }
      rmCityArmed = null;
      const ex = (val('home', 'extra_cities', D.home.extra_cities) || []).filter(x => x !== cityVal);
      change('home', { extra_cities: ex }, 200);
    } else if (c === 'tutor') { $('settingsClose').click(); if (window.__tsOpenSub) window.__tsOpenSub('http://127.0.0.1:8096/'); }
    else if (c === 'open-music') { $('settingsClose').click(); if (window.__tsOpenSub) window.__tsOpenSub('http://127.0.0.1:8091/', b.dataset.v || ''); }
    else if (c === 'open-weather') { $('settingsClose').click(); if (window.__tsOpenHomeWeather) window.__tsOpenHomeWeather(val('home', 'city', D.home && D.home.city) || ''); }
    else if (c === 'open-focus') { $('settingsClose').click(); if (window.__tsOpenHomeFocus) window.__tsOpenHomeFocus(); }
    else if (c === 'plg-sw') {
      const pid = b.dataset.v, next = b.dataset.next === '1';
      const item = (plgState && plgState.plugins || []).find(x => x.id === pid);
      applyPluginPost({ plugins: { [pid]: next } }, `${item ? item.name : pid} 已${next ? '开启' : '关闭'}`);
    } else if (c === 'plg-grp') {
      const gid = b.dataset.v, wantOn = b.dataset.next === '1';
      const items = (plgState && plgState.plugins || []).filter(x => x.group === gid);
      const upd = {};
      for (const it of items) upd[it.id] = wantOn;
      if (!Object.keys(upd).length) {
        toast('该分类下暂无可切换项目');
        return;
      }
      const grpMeta = (plgState && plgState.groups || []).find(g => g.id === gid);
      const gName = grpMeta ? grpMeta.name : gid;
      applyPluginPost({ plugins: upd }, `${gName} 已全部${wantOn ? '开启' : '关闭'}`);
    } else if (c === 'nas-exp') {
      openNasForm(b.dataset.src, !nasDrafts[b.dataset.src].expanded);
    } else if (c === 'nas-en') {
      const src = b.dataset.src, d = nasRead(src);
      if (d.busy) return;
      if (!d.enabled) {
        if (nasReady(src)) return nasSave(src);
        openNasForm(src);
        return toast(src === 'smb' ? '先填好服务器地址，再点「保存并打开」' : '先填好地址、用户名和密码，再点「保存并打开」');
      }
      d.enabled = false;
      postNasSource(src, 'save', true);
    } else if (c === 'nas-raw') {
      const d = nasDrafts.subsonic;
      d.rawStream = !d.rawStream;
      nasRead('subsonic').statusMsg = '';
      paintSubsonic();
    } else if (c === 'nas-play') {
      nasPlay(b.dataset.src);
    } else if (c === 'nas-test') {
      postNasSource(b.dataset.src, 'test');
    } else if (c === 'nas-save') {
      nasSave(b.dataset.src);
    } else if (c === 'nas-clear') {
      const d = nasRead(b.dataset.src), was = d.enabled;
      d.enabled = false;
      postNasSource(b.dataset.src, 'save', was);
    }
  });
  // 重启：点两下
  const armed = new WeakMap();
  for (const b of document.querySelectorAll('#settingsPanel [data-act]')) b.addEventListener('click', async () => {
    if (!(armed.get(b) > Date.now())) {
      armed.set(b, Date.now() + 5000); b.textContent = '确认重启'; b.classList.add('armed');
      return setTimeout(() => { if (!(armed.get(b) > Date.now())) { b.textContent = '重启'; b.classList.remove('armed'); } }, 5100);
    }
    armed.delete(b); b.textContent = '重启'; b.classList.remove('armed'); b.disabled = true;
    const j = await api('/api/settings', { part: 'system', values: { action: b.dataset.act } });
    toast(j.ok ? j.note : (j.error || '没能重启'), j.ok ? '' : 'error');
    setTimeout(() => { b.disabled = false; }, 8000);
  });

  /* ---- 全栏设置静默常驻预热 ---- */
  let prewarmed = false;
  async function prewarmAllSettings() {
    if (prewarmed) return;
    prewarmed = true;
    loadPlugins(false);
    loadOta(false);
    const j = await api('/api/settings?part=all');
    if (j && j.ok) {
      take(j);
      const now = Date.now();
      for (const p of ['assistant', 'home', 'music', 'study', 'system']) {
        if (p === 'assistant' && !D.voice) continue;
        if (D[p] !== undefined && D[p] !== null) loadedAt[p] = now;
      }
      if ($('settings').classList.contains('on')) paint();
    } else {
      prewarmed = false;
    }
  }
  const setObsWarm = new MutationObserver(() => {
    if ($('settings').classList.contains('on')) {
      setObsWarm.disconnect();
      prewarmAllSettings();
    }
  });
  setObsWarm.observe($('settings'), { attributes: true, attributeFilter: ['class'] });
  setTimeout(prewarmAllSettings, 10000);
})();
