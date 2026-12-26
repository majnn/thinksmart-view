"""Local Wi-Fi (NetworkManager nmcli) and AirPlay (thinksmart-airplay user unit) controls.

Runs Blocking CLI calls in a worker thread off the asyncio event loop. Mirrors thinksmart-kiosk.py's
nmcli escaping and saved-profile rollback so Settings -> Network works identically whether called
through WebKit's message handler or over 127.0.0.1 HTTP.
"""
import json
import os
import re
import subprocess
import threading
import time

HANDSHAKE_GIVE_UP = 5.0
STAGES = {
    'scanning': 'scan',
    'authenticating': 'join',
    'associating': 'join',
    'associated': 'join',
    '4way_handshake': 'auth',
    'group_handshake': 'auth',
    'completed': 'ip',
}
_SUPPLICANT_PATH = ''


def _nmcli(*args, timeout=10):
    return subprocess.run(['nmcli', *args], capture_output=True, text=True, timeout=timeout)


_ORIG_NMCLI_CODE = _nmcli.__code__
_ORIG_SUBPROCESS_RUN = subprocess.run
_WIFI_STATUS_MEMO = {'at': 0.0, 'val': None}
_WIFI_SCAN_MEMO = {'at': 0.0, 'val': None}
_WIFI_PROFILES_MEMO = {'at': 0.0, 'val': None}
_AIRPLAY_MEMO = {'at': 0.0, 'available': False, 'active': False, 'unit_enabled': False}


def nmcli_fields(line: str) -> list[str]:
    """Split one line of `nmcli -t` output (':' separated, '\\:' escaped)."""
    if '\\' not in line:
        return line.split(':')
    fields, field = [], []
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '\\' and i + 1 < len(line) and line[i + 1] in ('\\', ':'):
            i += 1
            field.append(line[i])
        elif ch == ':':
            fields.append(''.join(field))
            field.clear()
        else:
            field.append(ch)
        i += 1
    fields.append(''.join(field))
    return fields


def _unescape_nmcli_single(val: str) -> str:
    out = []
    i = 0
    while i < len(val):
        if val[i] == '\\' and i + 1 < len(val):
            out.append(val[i + 1])
            i += 2
        else:
            out.append(val[i])
            i += 1
    return ''.join(out)


def _connection_uuids(active: bool = False) -> dict[str, str]:
    r = _nmcli('-t', '-f', 'UUID,TYPE', 'connection', 'show', *(['--active'] if active else []))
    if r.returncode != 0:
        raise subprocess.CalledProcessError(r.returncode, r.args, r.stdout, r.stderr)
    return {f[0]: f[1] for f in map(nmcli_fields, r.stdout.splitlines()) if len(f) >= 2}


def _nmcli_multi_ssid(wifi_uuids: list[str]) -> list[str]:
    if not wifi_uuids:
        return []
    raw = _nmcli('-g', 'connection.uuid,802-11-wireless.ssid', 'connection', 'show', 'uuid', *wifi_uuids).stdout
    uuid_set = set(wifi_uuids)
    by_uuid = {}
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        u = lines[i]
        if u in uuid_set and u not in by_uuid:
            nxt = lines[i + 1] if i + 1 < len(lines) else ''
            if nxt in uuid_set:
                by_uuid[u] = ''
                i += 1
            else:
                by_uuid[u] = nxt
                i += 2
        else:
            i += 1
    return [by_uuid.get(u, '') for u in wifi_uuids]


def _active_wifi_ssid() -> str:
    act = [u for u, kind in _connection_uuids(active=True).items() if kind == '802-11-wireless']
    if not act:
        return ''
    raw = _nmcli_multi_ssid(act[:1])
    return _unescape_nmcli_single(raw[0]) if raw and raw[0] else ''


def _wifi_profiles(uuids=None) -> dict[str, str]:
    can_cache = uuids is None and getattr(_nmcli, '__code__', None) is _ORIG_NMCLI_CODE and subprocess.run is _ORIG_SUBPROCESS_RUN
    if can_cache:
        now_m = time.monotonic()
        if _WIFI_PROFILES_MEMO['val'] is not None and now_m - _WIFI_PROFILES_MEMO['at'] < 15.0:
            return dict(_WIFI_PROFILES_MEMO['val'])
    wifi_uuids = [
        u for u, kind in (uuids if uuids is not None else _connection_uuids()).items()
        if kind == '802-11-wireless'
    ]
    if not wifi_uuids:
        if can_cache:
            _WIFI_PROFILES_MEMO['at'] = time.monotonic()
            _WIFI_PROFILES_MEMO['val'] = {}
        return {}
    out = _nmcli_multi_ssid(wifi_uuids)
    prof = {_unescape_nmcli_single(s): u for u, s in zip(wifi_uuids, out) if s}
    if can_cache:
        _WIFI_PROFILES_MEMO['at'] = time.monotonic()
        _WIFI_PROFILES_MEMO['val'] = dict(prof)
    return prof


def wifi_status_sync() -> dict:
    can_cache = getattr(_nmcli, '__code__', None) is _ORIG_NMCLI_CODE and subprocess.run is _ORIG_SUBPROCESS_RUN
    if can_cache:
        now_m = time.monotonic()
        if _WIFI_STATUS_MEMO['val'] is not None and now_m - _WIFI_STATUS_MEMO['at'] < 6.0:
            return dict(_WIFI_STATUS_MEMO['val'])
    try:
        out = _nmcli('-t', '-f', 'ACTIVE,SSID,SIGNAL', 'dev', 'wifi', 'list', '--rescan', 'no', timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return {'ok': False}
    res = None
    for f in map(nmcli_fields, out.splitlines()):
        if len(f) >= 3 and f[0] == 'yes':
            ssid = f[1] or _active_wifi_ssid()
            res = {'ok': True, 'ssid': ssid, 'signal': int(f[2]) if f[2].isdigit() else 0}
            break
    if res is None:
        ssid = _active_wifi_ssid()
        res = {'ok': True, 'ssid': ssid, 'signal': 0}
    if can_cache:
        _WIFI_STATUS_MEMO['at'] = time.monotonic()
        _WIFI_STATUS_MEMO['val'] = dict(res)
    return res


def wifi_band(freq: str) -> str:
    """'5200 MHz' -> '5G' (the same as in the kiosk shell)"""
    num = freq.split()[0] if freq.split() else ''
    mhz = int(num) if num.isdigit() else 0
    return '' if not mhz else '2.4G' if mhz < 3000 else '5G' if mhz < 5925 else '6G'


def wifi_scan_sync(rescan: bool = True) -> dict:
    can_cache = (not rescan) and getattr(_nmcli, '__code__', None) is _ORIG_NMCLI_CODE and subprocess.run is _ORIG_SUBPROCESS_RUN
    if can_cache:
        now_m = time.monotonic()
        if _WIFI_SCAN_MEMO['val'] is not None and now_m - _WIFI_SCAN_MEMO['at'] < 10.0:
            return {'ok': True, 'networks': [dict(x) for x in _WIFI_SCAN_MEMO['val']]}
    try:
        r = _nmcli(
            '-t', '-f', 'IN-USE,SSID,SIGNAL,SECURITY,FREQ', 'dev', 'wifi', 'list',
            '--rescan', 'yes' if rescan else 'no',
            timeout=25 if rescan else 6,
        )
        if r.returncode:
            return {'ok': False}
        saved = _wifi_profiles()
    except (OSError, subprocess.SubprocessError):
        return {'ok': False}
    best = {}
    bands = {}
    for line in r.stdout.splitlines():
        f = nmcli_fields(line)
        if len(f) < 4:
            continue
        ssid = f[1] or (_active_wifi_ssid() if f[0] == '*' else '')
        if not ssid:
            continue
        n = {
            'ssid': ssid,
            'signal': int(f[2]) if f[2].isdigit() else 0,
            'secure': f[3] not in ('', '--'),
            'active': f[0] == '*',
            'saved': ssid in saved,
        }
        bands.setdefault(ssid, set()).add(wifi_band(f[4]) if len(f) > 4 else '')
        old = best.get(ssid)
        if old is None or n['active'] or (not old['active'] and n['signal'] > old['signal']):
            best[ssid] = n
    for ssid, n in best.items():
        n['band'] = '/'.join(sorted(bands[ssid] - {''}))
    nets = sorted(best.values(), key=lambda x: (not x['active'], not x['saved'], -x['signal']))
    if getattr(_nmcli, '__code__', None) is _ORIG_NMCLI_CODE and subprocess.run is _ORIG_SUBPROCESS_RUN:
        _WIFI_SCAN_MEMO['at'] = time.monotonic()
        _WIFI_SCAN_MEMO['val'] = [dict(x) for x in nets]
    return {'ok': True, 'networks': nets}


def _supplicant_path(refresh: bool = False) -> str:
    global _SUPPLICANT_PATH
    if _SUPPLICANT_PATH and not refresh:
        return _SUPPLICANT_PATH
    try:
        out = subprocess.run(
            ['busctl', 'call', 'fi.w1.wpa_supplicant1', '/fi/w1/wpa_supplicant1',
             'fi.w1.wpa_supplicant1', 'GetInterface', 's', 'wlan0'],
            capture_output=True, text=True, timeout=2,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ''
    _SUPPLICANT_PATH = out.split('"')[1] if out.count('"') >= 2 else ''
    return _SUPPLICANT_PATH


def _supplicant_state(path: str) -> str:
    try:
        out = subprocess.run(
            ['busctl', 'get-property', 'fi.w1.wpa_supplicant1', path,
             'fi.w1.wpa_supplicant1.Interface', 'State'],
            capture_output=True, text=True, timeout=2,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ''
    return out.split('"')[1] if out.count('"') >= 2 else ''


def _run_nmcli_watched(cmd: list[str], progress=None) -> tuple[bool, str]:
    path = _supplicant_path()
    p = subprocess.Popen(['nmcli', *cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 50
    stage = handshake_since = None
    left_old = False
    while p.poll() is None:
        state = _supplicant_state(path) if path else ''
        if not state and path:
            path = _supplicant_path(refresh=True)
            state = _supplicant_state(path) if path else ''
        left_old = left_old or (state not in ('', 'completed'))
        new_stage = STAGES.get(state) if left_old else None
        if new_stage and new_stage != stage:
            stage = new_stage
            if progress:
                progress(stage)
        if state in ('4way_handshake', 'group_handshake'):
            handshake_since = handshake_since or time.monotonic()
            if time.monotonic() - handshake_since > HANDSHAKE_GIVE_UP:
                break
        else:
            handshake_since = None
        if time.monotonic() > deadline:
            break
        time.sleep(0.25)
    if p.poll() is None:
        wrong = handshake_since is not None
        p.terminate()
        try:
            p.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
        try:
            _nmcli('device', 'disconnect', 'wlan0')
        except (OSError, subprocess.SubprocessError):
            pass
        return False, 'Secrets were required' if wrong else 'Timeout'
    out, err = p.communicate()
    return p.returncode == 0, (err or out).strip()


def _reconnect_later(uuid: str):
    def work():
        try:
            _nmcli('connection', 'up', 'uuid', uuid, timeout=45)
        except (OSError, subprocess.SubprocessError):
            pass
    threading.Thread(target=work, daemon=True).start()


def wifi_connect_sync(msg: dict, progress=None) -> dict:
    _WIFI_STATUS_MEMO['at'] = 0.0
    _WIFI_SCAN_MEMO['at'] = 0.0
    _WIFI_PROFILES_MEMO['at'] = 0.0
    ssid = str(msg.get('ssid') or '')
    password = str(msg.get('password') or '')
    hidden = bool(msg.get('hidden'))
    pw_bytes = password.encode('utf-8')
    pw_ok = (not password) or (8 <= len(pw_bytes) <= 63) or bool(re.fullmatch(r'[0-9a-fA-F]{64}', password))
    if not 0 < len(ssid.encode('utf-8')) <= 32 or ssid.startswith('-') or not pw_ok:
        return {'ok': False, 'reason': 'invalid'}
    try:
        before = _connection_uuids()
        previous = next((u for u, t in _connection_uuids(active=True).items() if t == '802-11-wireless'), None)
        saved = _wifi_profiles(before).get(ssid)
        old_psk = None
        old_km = None
        was_open = False
        if saved and (password or hidden):
            km = _nmcli('-g', '802-11-wireless-security.key-mgmt', 'connection', 'show', 'uuid', saved)
            if km.returncode == 0 and not km.stdout.strip():
                was_open = True
            elif km.returncode == 0:
                old_km = km.stdout.strip()
                r = _nmcli('-s', '-g', '802-11-wireless-security.psk', 'connection', 'show', 'uuid', saved)
                raw_psk = r.stdout.rstrip('\r\n') if r.returncode == 0 else ''
                old_psk = _unescape_nmcli_single(raw_psk) if raw_psk else None
    except (OSError, subprocess.SubprocessError):
        return {'ok': False, 'reason': 'failed'}
    if saved and not password and not hidden:
        cmd = ['--wait', '40', 'connection', 'up', 'uuid', saved]
    else:
        cmd = ['--wait', '40', 'dev', 'wifi', 'connect', ssid]
        if password:
            cmd += ['password', password]
        if hidden:
            cmd += ['hidden', 'yes']
    ok, err = _run_nmcli_watched(cmd, progress)
    if ok:
        wifi_apply_active_proxy_sync()
        return {'ok': True}
    reason = (
        'password' if 'Secrets were required' in err or 'no-secrets' in err or 'password' in err.lower() else
        'notfound' if 'No network with SSID' in err else
        'timeout' if 'Timeout' in err or 'timed out' in err else 'failed'
    )
    try:
        after_u = _connection_uuids()
        new_uuids = [u for u, kind in after_u.items() if u not in before and kind == '802-11-wireless']
        if new_uuids:
            _nmcli('connection', 'delete', 'uuid', *new_uuids)
        if old_km and old_psk:
            _nmcli('connection', 'modify', 'uuid', saved, 'wifi-sec.key-mgmt', old_km, 'wifi-sec.psk', old_psk)
        elif old_psk:
            _nmcli('connection', 'modify', 'uuid', saved, 'wifi-sec.psk', old_psk)
        elif was_open:
            _nmcli('connection', 'modify', 'uuid', saved, 'remove', '802-11-wireless-security')
    except (OSError, subprocess.SubprocessError):
        pass
    if previous and (previous != saved or password or hidden):
        _reconnect_later(previous)
    return {'ok': False, 'reason': reason, 'detail': err.splitlines()[-1][:120] if err else ''}


def wifi_forget_sync(msg: dict) -> dict:
    _WIFI_STATUS_MEMO['at'] = 0.0
    _WIFI_SCAN_MEMO['at'] = 0.0
    _WIFI_PROFILES_MEMO['at'] = 0.0
    ssid = str(msg.get('ssid') or '')
    if not ssid:
        return {'ok': False}
    try:
        wifi_uuids = [u for u, kind in _connection_uuids().items() if kind == '802-11-wireless']
        if not wifi_uuids:
            return {'ok': True}
        out = _nmcli_multi_ssid(wifi_uuids)
        del_uuids = [u for u, s in zip(wifi_uuids, out) if s and _unescape_nmcli_single(s) == ssid]
        if del_uuids and _nmcli('connection', 'delete', 'uuid', *del_uuids).returncode != 0:
            return {'ok': False}
    except (OSError, subprocess.SubprocessError):
        return {'ok': False}
    wifi_apply_active_proxy_sync()
    return {'ok': True}


_NET_CTL_SCRIPT = '/usr/local/sbin/thinksmart-net-ctl'
_ALLOWED_NET_CTL_ACTIONS = ('status', 'set-dns', 'test-dns', 'set-proxy', 'test-proxy', 'apply-active')


def _call_net_ctl(action: str, payload: dict | None = None, timeout: float = 22.0) -> dict:
    if action not in _ALLOWED_NET_CTL_ACTIONS:
        return {'ok': False, 'error': '未知网络操作'}
    script = os.environ.get('TS_NET_CTL_BIN', _NET_CTL_SCRIPT)
    cmd = [script, action] if os.geteuid() == 0 else ['sudo', '-n', script, action]
    raw_in = json.dumps(payload or {}, ensure_ascii=False)
    try:
        r = subprocess.run(cmd, input=raw_in, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'error': f'网络助手调用失败：{str(exc)[:80]}'}
    out = (r.stdout or '').strip()
    if out:
        try:
            data = json.loads(out.splitlines()[-1])
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    err = (r.stderr or out or '网络助手没有响应').strip()
    return {'ok': False, 'error': err.splitlines()[-1][:120] if err else '网络助手没有响应'}


def wifi_detail_sync(ssid: str = '') -> dict:
    return _call_net_ctl('status', {'ssid': str(ssid or '')}, timeout=10.0)


def wifi_set_dns_sync(msg: dict) -> dict:
    _WIFI_STATUS_MEMO['at'] = 0.0
    return _call_net_ctl('set-dns', msg if isinstance(msg, dict) else {}, timeout=70.0)


def wifi_test_dns_sync(msg: dict) -> dict:
    return _call_net_ctl('test-dns', msg if isinstance(msg, dict) else {}, timeout=12.0)


def wifi_set_proxy_sync(msg: dict) -> dict:
    _WIFI_STATUS_MEMO['at'] = 0.0
    return _call_net_ctl('set-proxy', msg if isinstance(msg, dict) else {}, timeout=70.0)


def wifi_test_proxy_sync(msg: dict) -> dict:
    return _call_net_ctl('test-proxy', msg if isinstance(msg, dict) else {}, timeout=20.0)


def wifi_apply_active_proxy_sync() -> dict:
    return _call_net_ctl('apply-active', {}, timeout=10.0)


# ---- AirPlay (ubuntu user systemd unit: thinksmart-airplay.service) ----

AIRPLAY_UNIT = 'thinksmart-airplay.service'


def _user_bus_env() -> tuple[str, dict]:
    uid = os.getuid()
    rt = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{uid}'
    bus = os.environ.get('DBUS_SESSION_BUS_ADDRESS') or f'unix:path={rt}/bus'
    env = {**os.environ, 'XDG_RUNTIME_DIR': rt, 'DBUS_SESSION_BUS_ADDRESS': bus}
    return rt, env


def airplay_display_name() -> str:
    def _clean(raw: object) -> str:
        s = str(raw or '').strip()
        s = ''.join(ch for ch in s if ord(ch) >= 32 and ch != '\x7f').strip()
        if not s or s.startswith('-'):
            return ''
        return s[:48]

    cfg_p = os.path.expanduser('~/.config/thinksmart-client/config.json')
    try:
        if os.path.isfile(cfg_p) and not os.path.islink(cfg_p):
            with open(cfg_p, 'r', encoding='utf-8') as fh:
                cfg = json.load(fh)
            if isinstance(cfg, dict):
                nm = _clean(cfg.get('airplay_name'))
                if nm:
                    return nm
    except Exception:
        pass
    env_nm = _clean(os.environ.get('THINKSMART_AIRPLAY_NAME', ''))
    if env_nm:
        return env_nm
    hw_p = '/etc/thinksmart-hardware.json'
    try:
        if os.path.isfile(hw_p) and not os.path.islink(hw_p):
            with open(hw_p, 'r', encoding='utf-8') as fh:
                hw = json.load(fh)
            if isinstance(hw, dict) and str(hw.get('model') or '').strip().lower() == 'sd-x501f':
                return 'ThinkSmart M10'
    except Exception:
        pass
    return 'ThinkSmart'


def airplay_status_sync(force: bool = False) -> dict:
    rt, env = _user_bus_env()
    can_cache = subprocess.run is _ORIG_SUBPROCESS_RUN
    now_m = time.monotonic()
    query_ok = True
    if not force and can_cache and _AIRPLAY_MEMO['at'] > 0.0 and (now_m - _AIRPLAY_MEMO['at']) < 5.0:
        available = _AIRPLAY_MEMO['available']
        active = _AIRPLAY_MEMO['active']
        unit_enabled = _AIRPLAY_MEMO['unit_enabled']
    else:
        available = os.path.isfile('/usr/local/bin/uxplay') or os.path.isfile('/usr/bin/uxplay')
        active = False
        unit_enabled = False
        query_ok = False
        try:
            r_show = subprocess.run(
                ['systemctl', '--user', 'show', '-p', 'ActiveState', '-p', 'UnitFileState', AIRPLAY_UNIT],
                capture_output=True, text=True, timeout=3, env=env,
            )
            props = dict(ln.split('=', 1) for ln in (r_show.stdout or '').splitlines() if '=' in ln)
            if r_show.returncode == 0 and 'ActiveState' in props and 'UnitFileState' in props:
                active = props['ActiveState'] == 'active'
                unit_enabled = active or (props['UnitFileState'] not in ('disabled', 'masked', 'masked-runtime', 'not-found', ''))
                query_ok = True
            else:
                r_act = subprocess.run(
                    ['systemctl', '--user', 'is-active', AIRPLAY_UNIT],
                    capture_output=True, text=True, timeout=3, env=env,
                )
                active = r_act.returncode == 0
                r_en = subprocess.run(
                    ['systemctl', '--user', 'is-enabled', AIRPLAY_UNIT],
                    capture_output=True, text=True, timeout=3, env=env,
                )
                en_txt = (r_en.stdout or '').strip()
                unit_enabled = active or (bool(en_txt) and en_txt not in ('disabled', 'masked', 'masked-runtime', 'not-found'))
                query_ok = True
        except (OSError, subprocess.SubprocessError):
            query_ok = False
        if can_cache and query_ok:
            _AIRPLAY_MEMO['at'] = time.monotonic()
            _AIRPLAY_MEMO['available'] = available
            _AIRPLAY_MEMO['active'] = active
            _AIRPLAY_MEMO['unit_enabled'] = unit_enabled
    mirroring = os.path.exists(os.path.join(rt, 'uxplay-mirroring-active'))
    streaming = os.path.exists(os.path.join(rt, 'uxplay-audio-active'))
    return {
        'ok': bool(query_ok or not available),
        'available': available,
        'enabled': unit_enabled,
        'running': active,
        'unit_enabled': unit_enabled,
        'mirroring': active and mirroring,
        'streaming': active and streaming,
        'name': airplay_display_name(),
    }


def set_airplay_sync(enabled: bool) -> dict:
    _AIRPLAY_MEMO['at'] = 0.0
    rt, env = _user_bus_env()
    want = bool(enabled)
    try:
        if want:
            subprocess.run(['systemctl', '--user', 'unmask', AIRPLAY_UNIT],
                           capture_output=True, text=True, timeout=4, env=env)
            r = subprocess.run(['systemctl', '--user', 'enable', '--now', AIRPLAY_UNIT],
                               capture_output=True, text=True, timeout=10, env=env)
        else:
            try:
                r = subprocess.run(['systemctl', '--user', 'disable', '--now', AIRPLAY_UNIT],
                                   capture_output=True, text=True, timeout=15, env=env)
            finally:
                for flag in ('uxplay-mirroring-active', 'uxplay-audio-active'):
                    try:
                        os.unlink(os.path.join(rt, flag))
                    except FileNotFoundError:
                        pass
                    except OSError:
                        pass
    except (OSError, subprocess.SubprocessError) as e:
        st = airplay_status_sync()
        st.update(ok=False, error=str(e)[:120])
        return st
    st = airplay_status_sync()
    if r.returncode != 0:
        err = (r.stderr or r.stdout or 'AirPlay 服务操作失败').strip()
        st.update(ok=False, error=err.splitlines()[-1][:120] if err else 'AirPlay 服务操作失败')
    return st
