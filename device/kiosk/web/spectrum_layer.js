// Injected into the local kiosk host only. The home iframe never receives a privileged handler.
(() => {
  'use strict';
  if (
    window !== window.top ||
    location.port !== '8090' ||
    !['127.0.0.1', 'localhost'].includes(location.hostname)
  )
    return;
  const root = document.documentElement;
  const channel = window.webkit?.messageHandlers?.thinksmart;
  if (!channel) return;
  let owner = null;
  function reply(data) {
    if (!owner || owner.seq !== data.seq) return;
    owner.source.postMessage(
      {
        ts: 'spectrumReply',
        seq: data.seq,
        ok: data.ok,
        state: data.state,
        disabled: data.disabled,
        readout: data.readout
      },
      owner.origin
    );
    if (!data.ok) owner = null;
  }
  window.tsSpectrumAck = reply;
  function stop() {
    if (!owner) return;
    const seq = owner.seq;
    channel.postMessage({ cmd: 'spectrum', seq, stop: true });
    reply({ seq, ok: false });
  }
  function available() {
    return (
      !document.hidden &&
      root.classList.contains('ts-home') &&
      !root.matches('.ts-sub,.ts-sub-opaque,.ts-saver-on,.ts-homeload,.ts-rotating') &&
      !document.querySelector(
        '#settings.on,#wifi.on,#sheet.on,#ring.on,#powerOff.on,#tsMsgCard.show,#tsMuseActCard.show,#tsVoiceCard.show,#tsVoicePill.show,#tsNotice.show,#hud.on,#tsRotCover.on'
      )
    );
  }
  window.addEventListener('message', e => {
    if (
      e.data?.ts !== 'spectrumFrame' ||
      !['http://127.0.0.1:8095', 'http://localhost:8095'].includes(e.origin) ||
      !e.source ||
      e.source !== document.querySelector('#tsHomeLayer iframe')?.contentWindow
    )
      return;
    const { seq, levels, seed, mode, dark, palette, portrait, info } = e.data;
    if (!Number.isInteger(seq)) return;
    if (e.data.stop) {
      if (owner?.seq === seq) stop();
      return;
    }
    const rotation = root.classList.contains('ts-portrait')
      ? root.classList.contains('ts-rot270')
        ? -1
        : 1
      : 0;
    if (!available() || portrait !== !!rotation) {
      stop();
      return;
    }
    if (seq !== owner?.seq) owner = { source: e.source, origin: e.origin, seq };
    channel.postMessage({ cmd: 'spectrum', seq, levels, seed, mode, dark, palette, rotation, info });
  });
  window.addEventListener('pagehide', stop);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stop();
  });
  new MutationObserver(() => {
    if (owner && !available()) stop();
  }).observe(root, {
    attributes: true,
    attributeFilter: ['class'],
    subtree: true
  });
})();
