"""Settings: DEFAULTS, overridden by ~/.config/thinksmart-client/config.json.

The file holds only what belongs to this device or its user (ids, settings changed on the page or
by voice), never copies of the defaults, so a client update can change a default."""
import fcntl
import json
import logging
import os
import pathlib
import stat
import tempfile
import uuid

log = logging.getLogger(__name__)

PATH = pathlib.Path.home() / '.config' / 'thinksmart-client' / 'config.json'
_LOCK_PATH = PATH.with_name('.config.lock')

DEFAULTS = {
    'hub_ws': 'ws://127.0.0.1:16689/xiaozhi/v1/',
    'hub_http': 'http://127.0.0.1:16688',
    'token': 'test-token',
    'device_id': '',      # filled from the Wi-Fi MAC; the hub remembers the model per device id
    'client_id': '',
    # sherpa-onnx keywords: pinyin initials/finals with tones, then @label
    # 2026-10-31: renamed 小二 -> 小麦. Tested with 10 edge-tts voices x 3 speeds: 小麦小麦 and
    # 哈喽小麦 30/30 each, no false wakes on 20 confusable sentences x 10 voices (小麦色, 小卖部,
    # 晓梅...). 小麦 alone woke on nearly every sentence containing it. 小麦同学 added the same day:
    # 30/30, the other two unchanged, 1/10 false wake on 小美同学. 你好小麦 left out: 你好小妹 woke it
    # 8-9/10 at any threshold (the model can't tell 麦 from 妹 there).
    'wake_words': ['n ǐ h ǎo x iǎo zh ì @你好小智'],
    'custom_wake_words': [],
    'kws_score': 2.0,
    'kws_threshold': 0.25,
    # beam width: with 2 a keyword easily loses its path before it is finished (哈喽阿满 woke only
    # 6/30, 你好小二 25/30 instead of 30/30); 8 costs ~6% more decoding CPU, only while there is sound
    'kws_paths': 8,
    # digital gain in front of the wake word model (not its quiet gate): it misses more at low
    # levels; with 10 dB eval/wake missed 15% -> 7% at -30 dBFS, 39% -> 32% across the room
    'kws_gain_db': 10,
    # second look at each wake word hit (wake_verify.py): 'hub' asks the hub's speech recogniser
    # whether the wake word is really there, '' trusts the wake word model. Off for now: the hub
    # takes 2-2.5 s here, which delays the answer to "小麦小麦今天天气怎么样" said in one go by ~4 s
    'wake_verify': '',
    'follow_up_seconds': 10,   # after a reply: keep listening this long for a follow-up (0: don't)
    'wake_sound': 'zai',       # what a wake answers with: 'zai' (the chime and 在), 'chime', 'off'
    'port': 8090,
    'brightness': 100,    # the screen's 0-100, set on the page or by voice (no automatic brightness: the user asked)
    # blank this long after the last touch or conversation (device.SCREEN_OFF_MINUTES); off: never
    'screen_off': {'enabled': True, 'minutes': 5},
    # Missing time windows are all-day, including on upgrades.
    'screensaver': {'enabled': True, 'minutes': 2, 'style': 'flip'},
    'alarm_volume': 70,   # countdowns, alarms and reminders ring at this, whatever the device volume (alarms.py)
    'alarm_tone': 'coffee',   # alarms.TONES
    'bluetooth': True,    # the Bluetooth speaker switch (bt.py): off powers the adapter down
}


def _mac():
    for iface in ('wlan0', 'eth0', 'end0'):
        try:
            return pathlib.Path(f'/sys/class/net/{iface}/address').read_text().strip()
        except OSError:
            continue
    return ''


def load():
    cfg = dict(DEFAULTS)
    try:
        if PATH.is_symlink():
            raise OSError(f'refusing symlink config: {PATH}')
        loaded = json.loads(PATH.read_text(encoding='utf-8'))
        if not isinstance(loaded, dict):
            raise ValueError(f'config must be a JSON object: {type(loaded).__name__}')
        cfg.update(loaded)
    except FileNotFoundError:
        pass
    except (ValueError, TypeError, OSError):
        log.error('%s is not valid JSON, using defaults', PATH)
    changed = False
    ww = cfg.get('wake_words')
    if not isinstance(ww, list) or not ww or not all(isinstance(w, str) and w.strip() for w in ww):
        cfg['wake_words'] = list(DEFAULTS['wake_words'])
    else:
        dedup_ww = []
        for w in ww:
            s = w.strip()
            if s and s not in dedup_ww:
                dedup_ww.append(s)
        cfg['wake_words'] = (dedup_ww or list(DEFAULTS['wake_words']))[:2]
    cw = cfg.get('custom_wake_words')
    if not isinstance(cw, list):
        cfg['custom_wake_words'] = []
    else:
        cfg['custom_wake_words'] = [w.strip() for w in cw if isinstance(w, str) and w.strip()][:5]
    wv = cfg.get('wake_verify')
    if isinstance(wv, bool):
        cfg['wake_verify'] = 'hub' if wv else ''
    elif not isinstance(wv, str):
        cfg['wake_verify'] = ''
    if not isinstance(cfg.get('device_id'), str) or not cfg['device_id']:
        cfg['device_id'], changed = _mac() or uuid.uuid4().hex[:12], True
    if not isinstance(cfg.get('client_id'), str) or not cfg['client_id']:
        cfg['client_id'], changed = str(uuid.uuid4()), True
    if changed:
        save(device_id=cfg['device_id'], client_id=cfg['client_id'])
    return cfg


def save(*, _merge=None, **values):
    """Store these keys. Optional _merge computes edits under the shared file lock."""
    PATH.parent.mkdir(parents=True, exist_ok=True)
    if PATH.is_symlink():
        raise OSError(f'refusing symlink config: {PATH}')
    lock_path = PATH.with_name('.config.lock')
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        mode = 0o644
        data = {}
        try:
            st = os.lstat(PATH)
        except FileNotFoundError:
            st = None
        if st is not None:
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f'refusing non-regular config: {PATH}')
            if st.st_mode & 0o777:
                mode = st.st_mode & 0o777
            try:
                rfd = os.open(PATH, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
                with os.fdopen(rfd, 'r', encoding='utf-8') as f:
                    loaded = json.loads(f.read())
                if isinstance(loaded, dict):
                    data = loaded
                elif _merge is not None:
                    raise ValueError('expected settings object')
            except (ValueError, OSError) as exc:
                if _merge is not None:
                    raise OSError('cannot safely merge unreadable device settings') from exc
                data = {}
        if _merge is not None:
            values.update(_merge(data))
        data.update(values)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp_fd, tmp_name = tempfile.mkstemp(dir=PATH.parent, prefix='.config.', suffix='.tmp')
        try:
            try:
                os.fchmod(tmp_fd, mode)
            except OSError:
                pass
            with os.fdopen(tmp_fd, 'w', encoding='utf-8') as tf:
                tf.write(payload)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_name, PATH)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        try:
            dfd = os.open(PATH.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    if _merge is not None:
        return values
