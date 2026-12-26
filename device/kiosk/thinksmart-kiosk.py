#!/usr/bin/env python3
"""Full-screen single-page browser for the ThinkSmart kiosk session (runs inside Weston).

Reads URL= from /etc/thinksmart-kiosk.conf. Cookies and site data persist in
~/.local/share/thinksmart-kiosk so logins survive reboots.

While the URL can't be loaded (nothing installed there yet, the service is starting or
was removed, no network) the built-in welcome page is shown instead of WebKit's error
page, and the URL is retried in the background until it answers. A device that has never
been on a network (fresh image: no saved Wi-Fi, no address) also stays on the welcome page,
where Wi-Fi is set up on the screen, even though the local voice client would load.
"""
import ctypes
import gc
import hmac
import json
import math
import os
import secrets
import shlex
import shutil
import signal
import stat
import socket
import subprocess
import sys
import threading
try:
    threading.stack_size(1048576)
except (RuntimeError, ValueError):
    pass
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import gi

gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
gi.require_version('WebKit2', '4.1')
from gi.repository import Gdk, GLib, Gtk, WebKit2  # noqa: E402

CONF = '/etc/thinksmart-kiosk.conf'
SHARE = '/usr/local/share/thinksmart-kiosk'
WELCOME = SHARE + '/welcome.html'
KEYBOARD = SHARE + '/keyboard.js'
TAP_GUARD = SHARE + '/tapguard.js'      # one touch = one press: drops the mouse events WebKitGTK adds after a handled touch
BOOT_WAIT_SECONDS = 10.0
RETRY_FAST_SECONDS = 1
RETRY_SECONDS = 3
_HOSTNAME = socket.gethostname()
_IIO_DIR = None
_IIO_FDS = None
_IIO_LOCK = threading.Lock()


def _close_iio_fds():
    global _IIO_FDS
    old = _IIO_FDS
    _IIO_FDS = None
    if old:
        for fd in old:
            try:
                os.close(fd)
            except OSError:
                pass


def read_conf():
    conf = {}
    try:
        with open(CONF) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                v = value.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                    v = v[1:-1]
                conf[key.strip()] = v
    except OSError:
        pass
    return conf


def read_orient():
    """Read BMA253 gravity orientation ('l', 'p90', 'p270'); fallback 'l'."""
    global _IIO_DIR, _IIO_FDS
    try:
        with _IIO_LOCK:
            if _IIO_DIR is None:
                _close_iio_fds()
                base = Path('/sys/bus/iio/devices')
                if base.is_dir():
                    for cand in sorted(base.iterdir()):
                        if (cand / 'in_accel_x_raw').exists() and (cand / 'in_accel_y_raw').exists():
                            _IIO_DIR = cand
                            break
            if _IIO_DIR is None:
                return 'l'
            if _IIO_FDS is None and isinstance(_IIO_DIR, Path) and str(_IIO_DIR).startswith('/sys/'):
                opened = []
                flags = os.O_RDONLY | getattr(os, 'O_CLOEXEC', 0)
                try:
                    for a in ('x', 'y', 'z'):
                        opened.append(os.open(str(_IIO_DIR / f'in_accel_{a}_raw'), flags))
                    _IIO_FDS = tuple(opened)
                except OSError:
                    for fd_c in opened:
                        try:
                            os.close(fd_c)
                        except OSError:
                            pass
                    _IIO_FDS = None
            if _IIO_FDS is not None:
                x, y, z = (int(os.pread(fd, 32, 0).strip()) for fd in _IIO_FDS)
            else:
                x, y, z = (int((_IIO_DIR / f'in_accel_{a}_raw').read_text().strip()) for a in ('x', 'y', 'z'))
        ax, ay = abs(x), abs(y)
        g = math.sqrt(x * x + y * y + z * z)
        if g < 400 or g > 640 or max(ax, ay) < 150 or abs(ax - ay) < 100:
            return 'l'
        if ay > ax:
            return 'p90' if y < 0 else 'p270'
        return 'l'
    except (OSError, ValueError):
        with _IIO_LOCK:
            _close_iio_fds()
            _IIO_DIR = None
        return 'l'


def device_status(include_ssid=True):
    """What the welcome page shows about the device: addresses, host name, Wi-Fi, orientation."""
    addrs = []
    try:
        out = subprocess.run(['ip', '-4', '-o', 'addr', 'show', 'scope', 'global'],
                             capture_output=True, text=True, timeout=2).stdout
        addrs = [(line.split()[1], line.split()[3].split('/')[0]) for line in out.splitlines()]
    except (OSError, subprocess.SubprocessError, IndexError):
        pass
    # usb0 is the USB-cable network (the computer on the other end gets 172.16.42.2); it is
    # always up, so it doesn't mean the device is online and is shown only as a rescue hint
    ips = [ip for iface, ip in addrs if not iface.startswith('usb')]
    usb = next((ip for iface, ip in addrs if iface.startswith('usb')), '')
    ssid = ''
    if include_ssid:
        try:
            out = subprocess.run(['nmcli', '-t', '-f', 'ACTIVE,SSID', 'dev', 'wifi', 'list', '--rescan', 'no'],
                                 capture_output=True, text=True, timeout=2).stdout
            ssid = next((nmcli_fields(line)[1] for line in out.splitlines() if line.startswith('yes:')), '')
            if not ssid:
                ssid = _active_wifi_ssid()
        except (OSError, subprocess.SubprocessError):
            pass
    return {'ip': ','.join(ips), 'usb': usb, 'host': _HOSTNAME, 'ssid': ssid, 'orient': read_orient()}


def nmcli(*args, timeout=10):
    return subprocess.run(['nmcli', *args], capture_output=True, text=True, timeout=timeout)


def nmcli_fields(line):
    """Split one line of `nmcli -t` output (':' separated, '\\:' escaped)."""
    if '\\' not in line:
        return line.split(':')
    fields, field = [], []
    i = 0
    while i < len(line):
        char = line[i]
        if char == '\\' and i + 1 < len(line) and line[i + 1] in ('\\', ':'):
            i += 1
            field.append(line[i])
        elif char == ':':
            fields.append(''.join(field))
            field.clear()
        else:
            field.append(char)
        i += 1
    fields.append(''.join(field))
    return fields


def _unescape_nmcli_single(val):
    """Unescape a single-field `nmcli -g` value without splitting on unescaped colons."""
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


def connection_uuids(active=False):
    r = nmcli('-t', '-f', 'UUID,TYPE', 'connection', 'show', *(['--active'] if active else []))
    if r.returncode != 0:
        raise subprocess.CalledProcessError(r.returncode, r.args, r.stdout, r.stderr)
    return {f[0]: f[1] for f in map(nmcli_fields, r.stdout.splitlines()) if len(f) >= 2}


def _nmcli_multi_ssid(wifi_uuids):
    raw = nmcli('-g', 'connection.uuid,802-11-wireless.ssid', 'connection', 'show', 'uuid', *wifi_uuids).stdout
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


def _active_wifi_ssid():
    act = [u for u, kind in connection_uuids(active=True).items() if kind == '802-11-wireless']
    if not act:
        return ''
    raw = _nmcli_multi_ssid(act[:1])
    return _unescape_nmcli_single(raw[0]) if raw and raw[0] else ''


def wifi_profiles(uuids=None):
    """Saved Wi-Fi networks (NetworkManager keeps their passwords): SSID -> profile UUID."""
    wifi_uuids = [u for u, kind in (uuids if uuids is not None else connection_uuids()).items()
                  if kind == '802-11-wireless']
    if not wifi_uuids:
        return {}
    out = _nmcli_multi_ssid(wifi_uuids)
    return {_unescape_nmcli_single(s): u for u, s in zip(wifi_uuids, out) if s}


def needs_network_setup():
    """Fresh device: no saved Wi-Fi network and no address on any other interface (USB aside)."""
    try:
        return not device_status(include_ssid=False)['ip'] and '802-11-wireless' not in connection_uuids().values()
    except (OSError, subprocess.SubprocessError):
        return False


_WIFI_LOCK = threading.Lock()
_WIFI_SCAN_LOCK = threading.Lock()
_WIFI_SCAN_MEMO = {'at': 0.0, 'res': None}
_WIFI_STATUS_MEMO = {'at': 0.0, 'res': None}


def _invalidate_wifi_memo():
    _WIFI_SCAN_MEMO['at'] = 0.0
    _WIFI_SCAN_MEMO['res'] = None
    _WIFI_STATUS_MEMO['at'] = 0.0
    _WIFI_STATUS_MEMO['res'] = None


def wifi_status(_msg, _progress):
    """The network Wi-Fi is on now (empty ssid: none), for the client's settings page."""
    use_memo = (nmcli.__code__ is _ORIG_NMCLI_CODE) if '_ORIG_NMCLI_CODE' in globals() else False
    now_m = time.monotonic()
    if use_memo and _WIFI_STATUS_MEMO['res'] is not None and (now_m - _WIFI_STATUS_MEMO['at']) < 2.0:
        return dict(_WIFI_STATUS_MEMO['res'])
    try:
        out = nmcli('-t', '-f', 'ACTIVE,SSID,SIGNAL', 'dev', 'wifi', 'list', '--rescan', 'no', timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return {'ok': False}
    for f in map(nmcli_fields, out.splitlines()):
        if len(f) >= 3 and f[0] == 'yes':
            ssid = f[1] or _active_wifi_ssid()
            res = {'ok': True, 'ssid': ssid, 'signal': int(f[2]) if f[2].isdigit() else 0}
            if use_memo:
                _WIFI_STATUS_MEMO.update(at=time.monotonic(), res=res)
            return dict(res)
    ssid = _active_wifi_ssid()
    res = {'ok': True, 'ssid': ssid, 'signal': 0}
    if use_memo:
        _WIFI_STATUS_MEMO.update(at=time.monotonic(), res=res)
    return dict(res)


def wifi_band(freq):
    """'5200 MHz' -> '5G' (Claude r141: one name often stands for a 2.4G and a 5G network)"""
    num = freq.split()[0] if freq.split() else ''
    mhz = int(num) if num.isdigit() else 0
    return '' if not mhz else '2.4G' if mhz < 3000 else '5G' if mhz < 5925 else '6G'


def wifi_scan(_msg, _progress):
    rescan = 'no' if isinstance(_msg, dict) and _msg.get('rescan') is False else 'yes'
    use_memo = (nmcli.__code__ is _ORIG_NMCLI_CODE) if '_ORIG_NMCLI_CODE' in globals() else False
    now_m = time.monotonic()
    if use_memo and _WIFI_SCAN_MEMO['res'] is not None and (now_m - _WIFI_SCAN_MEMO['at']) < (3.0 if rescan == 'no' else 2.0):
        return {'ok': True, 'networks': [dict(x) for x in _WIFI_SCAN_MEMO['res']]}
    with _WIFI_SCAN_LOCK:
        now_m = time.monotonic()
        if use_memo and _WIFI_SCAN_MEMO['res'] is not None and (now_m - _WIFI_SCAN_MEMO['at']) < (3.0 if rescan == 'no' else 2.0):
            return {'ok': True, 'networks': [dict(x) for x in _WIFI_SCAN_MEMO['res']]}
        try:
            r = nmcli('-t', '-f', 'IN-USE,SSID,SIGNAL,SECURITY,FREQ', 'dev', 'wifi', 'list', '--rescan', rescan,
                      timeout=8 if rescan == 'no' else 25)
            if r.returncode:
                return {'ok': False}
            saved = wifi_profiles()
        except (OSError, subprocess.SubprocessError):
            return {'ok': False}
        best = {}  # one entry per SSID: the connected one, else the strongest access point
        bands = {}
        for line in r.stdout.splitlines():
            f = nmcli_fields(line)
            if len(f) < 4:
                continue
            ssid = f[1] or (_active_wifi_ssid() if f[0] == '*' else '')
            if not ssid:
                continue
            n = {'ssid': ssid, 'signal': int(f[2]) if f[2].isdigit() else 0, 'secure': f[3] not in ('', '--'),
                 'active': f[0] == '*', 'saved': ssid in saved}
            bands.setdefault(ssid, set()).add(wifi_band(f[4]) if len(f) > 4 else '')
            old = best.get(n['ssid'])
            if old is None or n['active'] or (not old['active'] and n['signal'] > old['signal']):
                best[n['ssid']] = n
        for ssid, n in best.items():
            n['band'] = '/'.join(sorted(bands[ssid] - {''}))
        nets = sorted(best.values(), key=lambda n: (not n['active'], not n['saved'], -n['signal']))
        if use_memo:
            _WIFI_SCAN_MEMO.update(at=time.monotonic(), res=nets)
        return {'ok': True, 'networks': [dict(x) for x in nets]}


_ORIG_NMCLI_CODE = nmcli.__code__


def reconnect_later(uuid):
    """After a failed attempt, bring the previous network back without making the user wait for it."""
    def work():
        try:
            nmcli('connection', 'up', 'uuid', uuid, timeout=45)
        except (OSError, subprocess.SubprocessError):
            pass
    threading.Thread(target=work, daemon=True).start()


def supplicant_state(path):
    """wpa_supplicant's state for wlan0 (scanning, associating, 4way_handshake, completed, ...)."""
    try:
        out = subprocess.run(['busctl', 'get-property', 'fi.w1.wpa_supplicant1', path,
                              'fi.w1.wpa_supplicant1.Interface', 'State'],
                             capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return ''
    return out.split('"')[1] if out.count('"') >= 2 else ''


_SUPPLICANT_PATH = ''


def supplicant_path(refresh=False):
    global _SUPPLICANT_PATH
    if _SUPPLICANT_PATH and not refresh:
        return _SUPPLICANT_PATH
    try:
        out = subprocess.run(['busctl', 'call', 'fi.w1.wpa_supplicant1', '/fi/w1/wpa_supplicant1',
                              'fi.w1.wpa_supplicant1', 'GetInterface', 's', 'wlan0'],
                             capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return ''
    _SUPPLICANT_PATH = out.split('"')[1] if out.count('"') >= 2 else ''
    return _SUPPLICANT_PATH


# A good password finishes the 4-way handshake in ~0.1 s (17 joins on this device: median 0.10 s,
# slowest 0.83 s); with a wrong one wpa_supplicant waits 10 s before giving up. Access points
# resend a lost handshake frame about once a second and give up after ~4 tries, so a handshake
# still stuck after 5 s won't succeed whatever the signal: call it a wrong password then.
HANDSHAKE_GIVE_UP = 5.0
STAGES = {'scanning': 'scan', 'authenticating': 'join', 'associating': 'join', 'associated': 'join',
          '4way_handshake': 'auth', 'group_handshake': 'auth', 'completed': 'ip'}


def run_nmcli_watched(cmd, progress):
    """Run an nmcli activation while reporting wpa_supplicant's stages through progress(stage).

    Returns (ok, error text). Stops early once the handshake hangs (wrong password).
    """
    path = supplicant_path()
    p = subprocess.Popen(['nmcli', *cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 50
    stage = handshake_since = None
    left_old = False  # 'completed' only counts once the old network has been dropped
    while p.poll() is None:
        state = supplicant_state(path) if path else ''
        if not state and path:
            path = supplicant_path(refresh=True)
            state = supplicant_state(path) if path else ''
        left_old = left_old or (state not in ('', 'completed'))
        new_stage = STAGES.get(state) if left_old else None
        if new_stage and new_stage != stage:
            stage = new_stage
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
            nmcli('device', 'disconnect', 'wlan0')  # stop the activation NetworkManager is still running
        except (OSError, subprocess.SubprocessError):
            pass
        return False, 'Secrets were required' if wrong else 'Timeout'
    out, err = p.communicate()
    return p.returncode == 0, (err or out).strip()


def wifi_connect(msg, progress):
    """Join a network: with the saved password when no new one is given, else with the new one."""
    with _WIFI_LOCK:
        return _wifi_connect_locked(msg, progress)


def _wifi_connect_locked(msg, progress):
    ssid, password = str(msg.get('ssid') or ''), str(msg.get('password') or '')
    pw_b = len(password.encode('utf-8'))
    pw_ok = (not password) or (8 <= pw_b <= 63) or (len(password) == 64 and all(c in '0123456789abcdefABCDEF' for c in password))
    if not 0 < len(ssid.encode()) <= 32 or ssid.startswith('-') or not pw_ok:
        return {'ok': False, 'reason': 'invalid'}
    try:
        before = connection_uuids()
        previous = next((u for u, t in connection_uuids(active=True).items() if t == '802-11-wireless'), None)
        saved = wifi_profiles(before).get(ssid)
        # `dev wifi connect` writes a typed password into the saved profile; keep the old one so a
        # typo doesn't cost the network that was working
        # 2026-11-07 Claude: an empty psk read does not mean an open network (a failed read or an
        # agent-owned secret also reads empty); decide by key-mgmt, which needs no secrets, so a
        # failed join never strips the security off a WPA network that was working
        old_psk = None
        old_km = None
        was_open = False
        if saved and (password or msg.get('hidden')):
            km = nmcli('-g', '802-11-wireless-security.key-mgmt', 'connection', 'show', 'uuid', saved)
            if km.returncode == 0 and not km.stdout.strip():
                was_open = True
            elif km.returncode == 0:
                old_km = km.stdout.strip()
                r = nmcli('-s', '-g', '802-11-wireless-security.psk', 'connection', 'show', 'uuid', saved)
                raw_psk = r.stdout.rstrip('\r\n') if r.returncode == 0 else ''
                old_psk = _unescape_nmcli_single(raw_psk) if raw_psk else None
    except (OSError, subprocess.SubprocessError):
        return {'ok': False, 'reason': 'failed'}
    if saved and not password and not msg.get('hidden'):
        cmd = ['--wait', '40', 'connection', 'up', 'uuid', saved]
    else:
        cmd = ['--wait', '40', 'dev', 'wifi', 'connect', ssid]
        if password:
            cmd += ['password', password]
        if msg.get('hidden'):
            cmd += ['hidden', 'yes']
    ok, err = run_nmcli_watched(cmd, progress)
    _invalidate_wifi_memo()
    if ok:
        _call_net_ctl('apply-active', timeout=10.0)
        return {'ok': True}
    reason =('password' if 'Secrets were required' in err or 'no-secrets' in err or 'password' in err.lower() else
              'notfound' if 'No network with SSID' in err else
              'timeout' if 'Timeout' in err or 'timed out' in err else 'failed')
    # Don't keep a new profile with a wrong password around; put a saved one's password back
    try:
        after_u = connection_uuids()
        new_uuids = [u for u, kind in after_u.items() if u not in before and kind == '802-11-wireless']
        if new_uuids:
            nmcli('connection', 'delete', 'uuid', *new_uuids)
        if old_km and old_psk:
            nmcli('connection', 'modify', 'uuid', saved, 'wifi-sec.key-mgmt', old_km, 'wifi-sec.psk', old_psk)
        elif old_psk:
            nmcli('connection', 'modify', 'uuid', saved, 'wifi-sec.psk', old_psk)
        elif was_open:
            nmcli('connection', 'modify', 'uuid', saved, 'remove', '802-11-wireless-security')
    except (OSError, subprocess.SubprocessError):
        pass
    if previous and (previous != saved or password or msg.get('hidden')):
        reconnect_later(previous)
    return {'ok': False, 'reason': reason, 'detail': err.splitlines()[-1][:120] if err else ''}


def wifi_forget(msg, _progress):
    ssid = str(msg.get('ssid') or '')
    if not ssid:
        return {'ok': False}
    with _WIFI_LOCK:
        try:
            wifi_uuids = [u for u, kind in connection_uuids().items() if kind == '802-11-wireless']
            if not wifi_uuids:
                return {'ok': True}
            out = _nmcli_multi_ssid(wifi_uuids)
            del_uuids = [u for u, s in zip(wifi_uuids, out) if s and _unescape_nmcli_single(s) == ssid]
            if del_uuids and nmcli('connection', 'delete', 'uuid', *del_uuids).returncode != 0:
                return {'ok': False}
            _invalidate_wifi_memo()
        except (OSError, subprocess.SubprocessError):
            return {'ok': False}
        _call_net_ctl('apply-active', timeout=10.0)
        return {'ok': True}


_NET_CTL_SCRIPT = '/usr/local/sbin/thinksmart-net-ctl'
_ALLOWED_NET_CTL = ('status', 'set-dns', 'test-dns', 'set-proxy', 'test-proxy', 'apply-active')


def _call_net_ctl(action, payload=None, timeout=22.0):
    if action not in _ALLOWED_NET_CTL:
        return {'ok': False, 'error': '未知网络操作'}
    script = os.environ.get('TS_NET_CTL_BIN', _NET_CTL_SCRIPT)
    cmd = [script, action] if os.geteuid() == 0 else ['sudo', '-n', script, action]
    try:
        r = subprocess.run(cmd, input=json.dumps(payload or {}, ensure_ascii=False), capture_output=True, text=True, timeout=timeout)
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


def wifi_detail(msg, _progress):
    return _call_net_ctl('status', {'ssid': str(msg.get('ssid') or '') if isinstance(msg, dict) else ''}, timeout=10.0)


def wifi_set_dns(msg, _progress):
    with _WIFI_LOCK:
        _invalidate_wifi_memo()
        return _call_net_ctl('set-dns', msg if isinstance(msg, dict) else {}, timeout=70.0)


def wifi_test_dns(msg, _progress):
    return _call_net_ctl('test-dns', msg if isinstance(msg, dict) else {}, timeout=12.0)


def wifi_set_proxy(msg, _progress):
    with _WIFI_LOCK:
        _invalidate_wifi_memo()
        return _call_net_ctl('set-proxy', msg if isinstance(msg, dict) else {}, timeout=70.0)


def wifi_test_proxy(msg, _progress):
    return _call_net_ctl('test-proxy', msg if isinstance(msg, dict) else {}, timeout=20.0)


_WEBKIT_PROXY_APPLIED_SIG = {'sig': object()}


def _proxy_env_sig(env_p='/etc/thinksmart-wifi-proxy.env'):
    try:
        if os.path.islink(env_p) or not os.path.isfile(env_p):
            return None
        st = os.stat(env_p)
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _parse_proxy_env_file(env_p='/etc/thinksmart-wifi-proxy.env'):
    vals = {}
    try:
        if os.path.islink(env_p) or not os.path.isfile(env_p):
            return vals
        with open(env_p, encoding='utf-8') as f:
            for line in f:
                k, sep, raw_v = line.strip().partition('=')
                if not sep or not k:
                    continue
                v = raw_v.strip()
                if v:
                    try:
                        parts = shlex.split(v)
                        v = parts[0] if parts else ''
                    except ValueError:
                        v = v.strip('\'"')
                vals[k.strip()] = v
    except OSError:
        return {}
    return vals


def _apply_webkit_wifi_proxy(context, force=False):
    if context is None:
        return
    cur_sig = _proxy_env_sig()
    if not force and cur_sig == _WEBKIT_PROXY_APPLIED_SIG['sig']:
        return
    target = context.get_website_data_manager() if hasattr(context, 'get_website_data_manager') else None
    if target is None or not hasattr(target, 'set_network_proxy_settings'):
        target = context
    if target is None or not hasattr(target, 'set_network_proxy_settings'):
        return
    vals = _parse_proxy_env_file()
    try:
        if vals.get('TS_WIFI_PROXY_MODE') == 'manual' and vals.get('TS_WIFI_PROXY_URL'):
            uri = vals['TS_WIFI_PROXY_URL']
            if uri.startswith('socks5h://'):
                uri = 'socks5://' + uri[len('socks5h://'):]
            raw_np = vals.get('NO_PROXY', '')
            ignore = []
            for tok in ('127.0.0.1', 'localhost', '::1', '*.local', '192.168.0.0/16', '10.0.0.0/8', '172.16.0.0/12', *raw_np.split(',')):
                s = tok.strip()
                norm = ('*' + s if s.startswith('.') else s) if s else ''
                if norm and norm not in ignore:
                    ignore.append(norm)
            settings_obj = WebKit2.NetworkProxySettings.new(uri, ignore)
            target.set_network_proxy_settings(WebKit2.NetworkProxyMode.CUSTOM, settings_obj)
        else:
            target.set_network_proxy_settings(WebKit2.NetworkProxyMode.DEFAULT, None)
        _WEBKIT_PROXY_APPLIED_SIG['sig'] = cur_sig
    except Exception as exc:
        print(f'thinksmart-kiosk: webkit proxy sync skipped: {exc}', flush=True)


def run_command(handler, msg, progress):
    try:
        r = handler(msg, progress)
        return r if isinstance(r, dict) else {'ok': bool(r)}
    except Exception as e:
        return {'ok': False, 'reason': 'failed', 'detail': str(e)[:120]}


LOOPBACK = ('127.0.0.1', 'localhost', '::1')
WIFI_COMMANDS = {
    'wifi_status': wifi_status,
    'scan': wifi_scan,
    'connect': wifi_connect,
    'forget': wifi_forget,
    'wifi_detail': wifi_detail,
    'set_dns': wifi_set_dns,
    'test_dns': wifi_test_dns,
    'set_proxy': wifi_set_proxy,
    'test_proxy': wifi_test_proxy,
}
WELCOME_COMMANDS = dict(WIFI_COMMANDS, orient=lambda _m, _p: {'ok': True, 'orient': read_orient()})


def is_loopback_url(u):
    if not u:
        return False
    try:
        return urllib.parse.urlparse(u).hostname in LOOPBACK
    except ValueError:
        return False


def page_commands(uri, url):
    if uri.startswith('file://' + WELCOME):
        return WELCOME_COMMANDS
    page, conf = urllib.parse.urlparse(uri), urllib.parse.urlparse(url or '')
    if (page.scheme in ('http', 'https') and (page.scheme, page.hostname, page.port) == (conf.scheme, conf.hostname, conf.port)
            and page.hostname in LOOPBACK):
        return WIFI_COMMANDS
    return {}


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def reachable(url):
    """True once something answers at url (any HTTP status counts: the page itself decides)."""
    if not url:
        return False
    if url.startswith('file://'):
        return os.path.exists(urllib.parse.urlparse(url).path)
    try:
        with _NO_PROXY_OPENER.open(url, timeout=2):
            return True
    except urllib.error.HTTPError as e:
        e.close()
        return True
    except (OSError, ValueError):
        return False



def prune_webkit_cache(cache_dir, conf=None):
    """Cap WebKit HTTP/CacheStorage disk cache on eMMC without touching cookies/localStorage in data_dir."""
    try:
        max_mb = max(4, int((conf or {}).get('CACHE_MAX_MB', '16')))
    except (TypeError, ValueError):
        max_mb = 16
    dirs = []
    total = 0
    for sub in ('WebKitCache', 'CacheStorage'):
        dp = os.path.join(cache_dir, sub)
        try:
            st = os.lstat(dp)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            continue
        dirs.append(dp)
        stack = [dp]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            est = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISDIR(est.st_mode):
                            stack.append(entry.path)
                        elif stat.S_ISREG(est.st_mode):
                            total += est.st_size
            except OSError:
                continue
    if total <= max_mb * 1024 * 1024 or not dirs:
        return False
    for dp in dirs:
        shutil.rmtree(dp, ignore_errors=True)
    return True



def configure_webkit_memory(conf=None):
    """Configure WebKit2GTK memory pressure thresholds sized for 2 GiB RAM (never kills tab)."""
    mp_cls = getattr(WebKit2, 'MemoryPressureSettings', None)
    set_fn = getattr(WebKit2.WebsiteDataManager, 'set_memory_pressure_settings', None)
    if mp_cls is None or set_fn is None:
        return False
    try:
        limit_mb = max(256, min(1024, int((conf or {}).get('WEBKIT_MEM_LIMIT_MB', '480'))))
    except (TypeError, ValueError):
        limit_mb = 480
    try:
        cons = max(0.30, min(0.90, float((conf or {}).get('WEBKIT_MEM_CONS', '0.45'))))
    except (TypeError, ValueError):
        cons = 0.45
    try:
        strict = max(round(cons + 0.05, 2), min(0.95, float((conf or {}).get('WEBKIT_MEM_STRICT', '0.70'))))
    except (TypeError, ValueError):
        strict = max(round(cons + 0.05, 2), 0.70)
    try:
        mp = mp_cls.new()
        mp.set_memory_limit(limit_mb)
        mp.set_strict_threshold(strict)
        mp.set_conservative_threshold(cons)
        mp.set_kill_threshold(0.0)
        mp.set_poll_interval(30.0)
        set_fn(mp)
        return mp
    except Exception:
        return False


# 2026-12-06 Claude r26: home-page self-check. On 12-05 the screen sat on the 8090 base page (「主页正在打开…」) for a
# day (first the overlays were not injected, then the overlay threw before it loaded the home page) and nothing noticed.
# Every HOME_CHECK_SECONDS the kiosk asks the 8090 page (a few reads, nothing written) whether the home page is up:
# - the answer goes to $XDG_RUNTIME_DIR/thinksmart-kiosk-home.json (status start / ok / wait / bad / paused / other),
#   which tests/test_kiosk_selfcheck_claude_20261206.py reads on the device;
# - a bad page gets one error line in the journal (journalctl -t thinksmart-kiosk-session -p err: kiosk output is
#   logged under the PAM session scope, not under -u thinksmart-kiosk), one automatic reload per
#   bad spell (not within HOME_TOUCH_QUIET s of a touch, at most one per HOME_RELOAD_GAP s), and, when the overlay
#   itself is the problem, a note on the base page for the family.
# A home service that is down is the overlay's job (it retries and says so on screen); here it only becomes an error
# after HOME_RETRY_ALARM s. A web process the idle blanker has stopped (dark screen, AirPlay, intercom) is "paused".
HOME_CHECK_SECONDS = 20
HOME_CHECK_GRACE = 60.0      # s after the page loaded before a missing home page counts
HOME_RETRY_ALARM = 300.0     # s the overlay may keep retrying a home service that is down
HOME_NO_ANSWER = 25.0        # s without an answer before we look at the web process
HOME_HUNG_ALARM = 120.0      # s a running (not stopped) web process may stay silent
HOME_RESEND = 60.0           # s between questions while the page is silent (in case an answer got lost)
HOME_RELOAD_GAP = 600.0      # s between automatic reloads
HOME_TOUCH_QUIET = 30.0      # s after the last touch before an automatic reload
HOME_STATUS_FILE = 'thinksmart-kiosk-home.json'
HOME_NOTE = '主页没有正常打开，已自动记下。下面的可以先用'
HOME_BAD_TEXT = {
    'overlay-missing': '8090 页面上没有主页脚本（home_overlay.js 没注入）',
    'overlay-stuck': '主页脚本在，但主页一直没打开（脚本出错？）',
    'home-unreachable': '主页服务 8095 一直打不开，页面在重试',
    'page-unresponsive': '页面不回应（网页进程卡住？）',
}
HOME_PROBE_JS = r"""(function () {
  var r = {v: 1};
  try {
    var de = document.documentElement, n = document.getElementById('baseNote');
    var f = document.querySelector('#tsHomeLayer iframe'), s = f ? String(f.getAttribute('src') || '') : '';
    r.ready = document.readyState;
    r.overlay = window.__tsHomeOverlay === true;
    r.qq = window.__tsQqVoiceBridge === true;
    r.home = !!(de && de.classList.contains('ts-home'));
    r.frame = !f ? 'none' : (!s ? 'empty' : (s.indexOf('?t=') >= 0 ? 'retry' : 'first'));
    r.note = n ? String(n.textContent || '').slice(0, 40) : null;
  } catch (e) { r.err = String((e && e.name) || 'Error'); }
  return JSON.stringify(r);
})()"""
HOME_NOTE_JS = ("(function (t) { var n = document.getElementById('baseNote');"
                " if (n && n.textContent !== t) n.textContent = t; return !!n; })(%s)")


def home_check_verdict(obs, grace=HOME_CHECK_GRACE, retry_alarm=HOME_RETRY_ALARM,
                       no_answer=HOME_NO_ANSWER, hung_alarm=HOME_HUNG_ALARM):
    """One look at the screen -> (status, reason); pure, so the test feeds it cases. obs: page (the kiosk shows the
    configured URL), where (what it shows instead), paused (the web process is stopped), silent (s the page has not
    answered), age (s since the page loaded), probe (the page's answer to HOME_PROBE_JS)."""
    if not obs.get('page'):
        return 'other', obs.get('where') or 'not-home-url'
    if obs.get('paused'):
        return 'paused', 'screen-dark'
    silent = obs.get('silent') or 0.0
    if silent >= no_answer:
        return ('bad', 'page-unresponsive') if silent >= hung_alarm else ('wait', 'no-answer')
    probe = obs.get('probe')
    if not isinstance(probe, dict):
        return 'wait', 'no-answer'
    if probe.get('err'):
        return 'wait', 'probe-error'
    if probe.get('home'):
        return 'ok', 'home'
    age = obs.get('age') or 0.0
    if age < grace:
        return 'wait', 'loading'
    if not probe.get('overlay'):
        return 'bad', 'overlay-missing'
    if probe.get('frame') == 'retry':
        return ('bad', 'home-unreachable') if age >= retry_alarm else ('wait', 'home-retrying')
    return 'bad', 'overlay-stuck'


def web_process_paused(parent=None, proc='/proc'):
    """True when a WebKitWebProcess descendant of this process is stopped (T): the idle blanker SIGSTOPs it while the
    screen is dark and keeps it stopped during AirPlay/intercom. Only read when the page has not answered."""
    parent = str(os.getpid() if parent is None else parent).encode()
    try:
        names = os.listdir(proc)
    except OSError:
        return False
    procs = {}
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc, name, 'stat'), 'rb') as f:
                raw = f.read(512)
        except OSError:
            continue
        lp, rp = raw.find(b'('), raw.rfind(b')')
        if lp < 0 or rp < lp:
            continue
        fields = raw[rp + 1:].split()
        if len(fields) >= 2:
            procs[name.encode()] = (raw[lp + 1:rp], fields[0], fields[1])
    for comm, st, ppid in procs.values():
        if not (comm.startswith(b'WebKitWebProces') and st in (b'T', b't')):
            continue
        cur = ppid
        for _ in range(4):
            if cur == parent:
                return True
            info = procs.get(cur)
            if not info:
                break
            cur = info[2]
    return False


def home_status_path():
    return os.path.join(os.environ.get('XDG_RUNTIME_DIR') or '/run/user/%d' % os.getuid(), HOME_STATUS_FILE)


NIGHT_RECYCLE_MB_DEFAULT = 420
NIGHT_RECYCLE_WINDOW = ((3, 30), (5, 0))
NIGHT_RECYCLE_TOUCH_IDLE = 1800.0
NIGHT_RECYCLE_COOLDOWN = 82800.0
NIGHT_RECYCLE_CHECK_SECONDS = 300
NIGHT_BACKLIGHT_PATH = '/sys/class/backlight/backlight/brightness'


def webkit_web_process_rss_kb(parent=None, proc='/proc'):
    """Return (pid, rss_kb) for the largest WebKitWebProcess descendant of parent, else (0, 0)."""
    parent_b = str(os.getpid() if parent is None else parent).encode()
    try:
        names = os.listdir(proc)
    except OSError:
        return (0, 0)
    procs = {}
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc, name, 'stat'), 'rb') as f:
                raw = f.read(512)
        except OSError:
            continue
        lp, rp = raw.find(b'('), raw.rfind(b')')
        if lp < 0 or rp < lp:
            continue
        fields = raw[rp + 1:].split()
        if len(fields) >= 2:
            procs[name.encode()] = (raw[lp + 1:rp], fields[0], fields[1])
    best_pid, best_rss = 0, 0
    for pid_b, (comm, st, ppid) in procs.items():
        if not comm.startswith(b'WebKitWebProces') or st in (b'Z', b'X'):
            continue
        cur = ppid
        owned = False
        for _ in range(4):
            if cur == parent_b:
                owned = True
                break
            info = procs.get(cur)
            if not info:
                break
            cur = info[2]
        if not owned:
            continue
        pid_s = pid_b.decode('ascii', 'ignore')
        rss_kb = 0
        try:
            with open(os.path.join(proc, pid_s, 'status'), 'r', encoding='utf-8', errors='replace') as f:
                for line in f:
                    if line.startswith('VmRSS:'):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            rss_kb = int(parts[1])
                        break
        except OSError:
            continue
        pid_i = int(pid_s)
        if rss_kb > best_rss or (rss_kb == best_rss and pid_i > best_pid):
            best_pid, best_rss = pid_i, rss_kb
    return (best_pid, best_rss)


def _stamp_webkit_oom_scores(parent=None, proc='/proc'):
    """Raise WebKit child oom_score_adj above user/audio daemons (always allowed as ubuntu)."""
    parent_b = str(os.getpid() if parent is None else parent).encode()
    try:
        names = os.listdir(proc)
    except OSError:
        return 0
    procs = {}
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc, name, 'stat'), 'rb') as f:
                raw = f.read(512)
        except OSError:
            continue
        lp, rp = raw.find(b'('), raw.rfind(b')')
        if lp < 0 or rp < lp:
            continue
        fields = raw[rp + 1:].split()
        if len(fields) >= 2:
            procs[name.encode()] = (raw[lp + 1:rp], fields[0], fields[1])
    stamped = 0
    for pid_b, (comm, st, ppid) in procs.items():
        if st in (b'Z', b'X'):
            continue
        if comm.startswith(b'WebKitWebProces'):
            target = 350
        elif comm.startswith(b'WebKitNetworkPr'):
            target = 250
        else:
            continue
        cur = ppid
        owned = False
        for _ in range(4):
            if cur == parent_b:
                owned = True
                break
            info = procs.get(cur)
            if not info:
                break
            cur = info[2]
        if not owned:
            continue
        adj_path = os.path.join(proc, pid_b.decode('ascii', 'ignore'), 'oom_score_adj')
        try:
            with open(adj_path, 'r', encoding='utf-8', errors='replace') as rf:
                cur_adj = int(rf.read().strip())
            if cur_adj < target:
                with open(adj_path, 'w', encoding='utf-8') as wf:
                    wf.write(f'{target}\n')
                stamped += 1
        except (OSError, ValueError):
            pass
    return stamped


_oom_scan = None


def _schedule_webkit_oom_scores():
    # Both callers run on GTK's main loop. A walk of /proc on a View can
    # block two display frames. Only the file access runs on this worker.
    global _oom_scan
    if _oom_scan is not None and _oom_scan.is_alive():
        return

    def scan():
        try:
            _stamp_webkit_oom_scores()
        except Exception as exc:
            print(f'<4>thinksmart-kiosk: WebKit OOM scan: {type(exc).__name__}', flush=True)

    _oom_scan = threading.Thread(target=scan, name='webkit-oom', daemon=True)
    try:
        _oom_scan.start()
    except RuntimeError as exc:
        print(f'<4>thinksmart-kiosk: WebKit OOM worker: {exc}', flush=True)


def night_recycle_verdict(obs):
    """True only during 03:30-05:00 while blanked/paused, untouched >=30m, unbusy, cooled down, and RSS >= limit."""
    hm = obs.get('hm')
    if not (isinstance(hm, tuple) and len(hm) == 2 and NIGHT_RECYCLE_WINDOW[0] <= hm < NIGHT_RECYCLE_WINDOW[1]):
        return False
    if not obs.get('paused'):
        return False
    bl = obs.get('brightness')
    if bl is None or bl > 10:
        return False
    if obs.get('welcome') or obs.get('busy_flags'):
        return False
    if (obs.get('touch_idle') or 0.0) < NIGHT_RECYCLE_TOUCH_IDLE:
        return False
    if (obs.get('recycle_gap') or 0.0) < NIGHT_RECYCLE_COOLDOWN:
        return False
    if (obs.get('pid') or 0) <= 0:
        return False
    limit_kb = int(obs.get('limit_kb') or (NIGHT_RECYCLE_MB_DEFAULT * 1024))
    return (obs.get('rss_kb') or 0) >= limit_kb


def _read_backlight_int(path=NIGHT_BACKLIGHT_PATH):
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
        try:
            return int(os.read(fd, 64).decode('ascii', errors='replace').strip())
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None


def _night_recycle_busy(runtime_dir):
    for name in ('uxplay-mirroring-active', 'intercom-call-active', 'uxplay-audio-active'):
        if os.path.lexists(os.path.join(runtime_dir, name)):
            return True
    now = time.time()
    sr = os.path.join(runtime_dir, 'thinksmart-sunrise.json')
    try:
        if not os.path.islink(sr) and os.path.isfile(sr):
            with open(sr, 'r', encoding='utf-8', errors='replace') as f:
                d = json.load(f)
            if isinstance(d, dict):
                st = d.get('start')
                ramp = d.get('ramp')
                hold = d.get('hold')
                if isinstance(st, (int, float)) and isinstance(ramp, (int, float)) and isinstance(hold, (int, float)):
                    if st <= now < st + ramp + hold:
                        return True
    except (OSError, ValueError):
        pass
    return False


def _write_recycle_flag(runtime_dir, web_pid, rss_kb, seconds=25.0):
    target = os.path.join(runtime_dir, 'thinksmart-kiosk-recycle')
    tmp = os.path.join(runtime_dir, f'.thinksmart-kiosk-recycle.{os.getpid()}.tmp')
    try:
        if os.path.islink(target) or os.path.islink(tmp):
            return False
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(tmp, flags, 0o644)
        try:
            payload = json.dumps({'until': time.time() + float(seconds), 'pid': int(web_pid), 'rss_kb': int(rss_kb)})
            os.write(fd, payload.encode('utf-8'))
        finally:
            os.close(fd)
        os.replace(tmp, target)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def same_origin(a, b):
    try:
        x, y = urllib.parse.urlsplit(a), urllib.parse.urlsplit(b)
        return bool(x.scheme) and (x.scheme, x.hostname, x.port) == (y.scheme, y.hostname, y.port)
    except ValueError:
        return False


class HomeSelfCheck:
    """The kiosk's home-page self-check (see HOME_CHECK_SECONDS). Everything runs on the GTK main thread."""

    def __init__(self, view, url, state, reload_page, path=None, log=None, every=HOME_CHECK_SECONDS,
                 grace=HOME_CHECK_GRACE, retry_alarm=HOME_RETRY_ALARM, no_answer=HOME_NO_ANSWER,
                 hung_alarm=HOME_HUNG_ALARM, resend=HOME_RESEND, reload_gap=HOME_RELOAD_GAP,
                 touch_quiet=HOME_TOUCH_QUIET):
        self.view, self.url, self.state, self.reload_page = view, url, state, reload_page
        self.path = path or home_status_path()
        self.log = log or (lambda line: print(line, flush=True))
        self.every, self.grace, self.retry_alarm = every, grace, retry_alarm
        self.no_answer, self.hung_alarm, self.resend = no_answer, hung_alarm, resend
        self.reload_gap, self.touch_quiet = reload_gap, touch_quiet
        now = time.monotonic()
        self.started = time.time()
        self.gen = 0              # pages loaded; an answer from an older page is dropped
        self.load_at = now        # when the current page started (then finished) loading
        self.sent_at = 0.0        # first question the page has not answered yet (0: none out)
        self.last_send = 0.0
        self.probe = None
        self.was_paused = False
        self.touch_at = -1e9
        self.reload_at = -1e9
        self.reloads = 0
        self.spell = False        # inside a bad spell (until the next ok)
        self.reloaded = False     # this spell already had its reload
        self.logged = ''          # bad reason already logged in this spell
        self.ok_logged = False    # "home is up" logged for this page
        self.errors = 0
        self.status, self.reason, self.since = 'start', 'kiosk-started', time.time()
        self._write()

    def start(self):
        GLib.timeout_add_seconds(self.every, self.tick)

    def touched(self):
        self.touch_at = time.monotonic()

    def load_changed(self, load_event):
        if load_event == WebKit2.LoadEvent.STARTED:
            self.gen += 1
            self.sent_at = 0.0
            self.probe = None
            self.ok_logged = False
            self.load_at = time.monotonic()
        elif load_event == WebKit2.LoadEvent.FINISHED:
            self.load_at = time.monotonic()

    def tick(self):
        try:
            self._tick()
        except Exception as e:  # noqa: BLE001 - the self-check must never take the kiosk down
            self.errors += 1
            if self.errors <= 3:
                self.log('<4>thinksmart-kiosk: 自检出错 %s' % type(e).__name__)
        return True

    def _where(self):
        if self.state.get('welcome'):
            return 'welcome'
        if self.state.get('waiting'):
            return 'waiting'
        return '' if same_origin(self.view.get_uri() or '', self.url) else 'not-home-url'

    def _tick(self):
        now = time.monotonic()
        where = self._where()
        if where:
            self.sent_at = 0.0
            self._apply({'page': False, 'where': where})
            return
        if not self.sent_at:
            self._ask(now)
            return
        silent = now - self.sent_at
        if silent < self.no_answer:
            return
        paused = web_process_paused()
        if paused:
            self.was_paused = True
        elif self.was_paused:        # the screen just woke up: start the clocks again
            self.was_paused = False
            self.sent_at = self.load_at = now
            silent = 0.0
        self._apply({'page': True, 'paused': paused, 'silent': silent, 'age': now - self.load_at,
                     'probe': self.probe})
        if not paused and now - self.last_send >= self.resend:
            self._ask(now)           # any answer for this page counts

    def _ask(self, now):
        gen = self.gen
        if not self.sent_at:
            self.sent_at = now
        self.last_send = now

        def done(obj, res, *_args):
            try:
                val = obj.evaluate_javascript_finish(res)
                answer = json.loads(val.to_string()) if val is not None else None
            except Exception as e:  # noqa: BLE001 - e.g. the page went away while it was asked
                answer = {'err': type(e).__name__}
            self._answer(gen, answer)
        self.view.evaluate_javascript(HOME_PROBE_JS, -1, None, None, None, done)

    def _answer(self, gen, answer):
        if gen != self.gen:
            return
        now = time.monotonic()
        prev_sent = self.sent_at
        self.sent_at = 0.0
        if self.was_paused:          # stopped while the screen was dark: the page gets its grace again
            self.was_paused = False
            self.load_at = now
        elif prev_sent and (now - prev_sent) >= 5.0:
            self.load_at = min(now, self.load_at + (now - prev_sent))
        self.probe = answer if isinstance(answer, dict) else {'err': 'not-an-object'}
        where = self._where()
        if where:
            self._apply({'page': False, 'where': where})
            return
        self._apply({'page': True, 'age': now - self.load_at, 'probe': self.probe})

    def _apply(self, obs):
        status, reason = home_check_verdict(obs, self.grace, self.retry_alarm, self.no_answer, self.hung_alarm)
        if status != self.status:
            self.since = time.time()
        self.status, self.reason = status, reason
        if status == 'ok':
            if self.spell:
                self.log('<5>thinksmart-kiosk: 自检 ok：主页恢复正常')
            elif not self.ok_logged:
                self.log('<6>thinksmart-kiosk: 自检 ok：主页正常')
            self.ok_logged = True
            self.spell = self.reloaded = False
            self.logged = ''
        elif status == 'bad':
            self.spell = True
            if self.logged != reason:
                self.logged = reason
                self.log('<3>thinksmart-kiosk: 自检 bad %s：%s%s' % (
                    reason, HOME_BAD_TEXT.get(reason, reason),
                    '（已自动重新加载过一次，还是这样）' if self.reloaded else ''))
            if reason in ('overlay-missing', 'overlay-stuck'):
                self.view.evaluate_javascript(HOME_NOTE_JS % json.dumps(HOME_NOTE, ensure_ascii=False),
                                              -1, None, None, None, None, None)
                self._reload_once()
        self._write(obs)

    def _reload_once(self):
        now = time.monotonic()
        if self.reloaded or now - self.reload_at < self.reload_gap or now - self.touch_at < self.touch_quiet:
            return
        self.reloaded = True
        self.reload_at = now
        self.reloads += 1
        self.logged = ''             # say it again if the reload does not help
        self.log('<5>thinksmart-kiosk: 自检：自动重新加载一次')
        self.reload_page()

    def _write(self, obs=None):
        probe = (obs or {}).get('probe')
        doc = {
            'v': 1, 'status': self.status, 'reason': self.reason,
            'since': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.since)),
            'checked': time.strftime('%Y-%m-%d %H:%M:%S'), 'checked_ts': int(time.time()),
            'started_ts': int(self.started), 'pid': os.getpid(), 'every': self.every,
            'page_age': int(obs['age']) if obs and obs.get('age') is not None else None,
            'reloads': self.reloads,
            'probe': ({k: probe.get(k) for k in ('overlay', 'qq', 'home', 'frame', 'ready', 'note', 'err')}
                      if isinstance(probe, dict) else None),
        }
        tmp = '%s.%d.tmp' % (self.path, os.getpid())
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(doc, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def main():
    conf = read_conf()
    url = conf.get('URL', '')
    # Extra environment for the WebKit/Mesa renderer, e.g. WEBKIT_ENV="WEBKIT_FORCE_VBLANK_TIMER=1";
    # set before the web process is spawned so it inherits them
    for item in conf.get('WEBKIT_ENV', '').split():
        key, _, value = item.partition('=')
        if key:
            os.environ[key] = value

    data_dir = os.path.expanduser('~/.local/share/thinksmart-kiosk')
    cache_dir = os.path.expanduser('~/.cache/thinksmart-kiosk')
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(cache_dir, exist_ok=True)
    prune_webkit_cache(cache_dir, conf)
    mp = configure_webkit_memory(conf)
    manager = WebKit2.WebsiteDataManager(base_data_directory=data_dir,
                                         base_cache_directory=cache_dir)
    manager.get_cookie_manager().set_persistent_storage(
        os.path.join(data_dir, 'cookies.sqlite'), WebKit2.CookiePersistentStorage.SQLITE)
    mp_cls = getattr(WebKit2, 'MemoryPressureSettings', None)
    if mp_cls is not None and isinstance(mp, mp_cls):
        try:
            context = WebKit2.WebContext(website_data_manager=manager, memory_pressure_settings=mp)
        except Exception:
            context = WebKit2.WebContext.new_with_website_data_manager(manager)
    else:
        context = WebKit2.WebContext.new_with_website_data_manager(manager)
    _apply_webkit_wifi_proxy(context, force=True)
    if hasattr(context, 'set_cache_model') and hasattr(WebKit2, 'CacheModel'):
        try:
            context.set_cache_model(WebKit2.CacheModel.DOCUMENT_VIEWER)
        except Exception:
            pass

    # A kiosk has nobody to click "play": allow media with sound to autoplay
    policies = WebKit2.WebsitePolicies(autoplay=WebKit2.AutoplayPolicy.ALLOW)
    # The welcome page talks to us through window.webkit.messageHandlers.thinksmart (Wi-Fi setup)
    ucm = WebKit2.UserContentManager()
    ucm.register_script_message_handler('thinksmart')
    ipc_token = secrets.token_hex(16)
    # 2026-12-06 Claude r26: WebKitGTK 2.52 user-script URL patterns cannot carry a port. The r25 (12-05) lists with
    # :8090/:8091/:8092 matched nothing, so after a kiosk restart neither overlay was injected and the screen stayed on the
    # 8090 base page (「主页正在打开…」). Host-only patterns match every port; both scripts check the port themselves
    # (kiosk_overlay: 8090; home_overlay: 8090/8091/8092). The same limit means kb_block_list below blocks nothing.
    local_pages = ['http://127.0.0.1/*', 'http://localhost/*']
    try:
        from thinksmart_spectrum import Spectrum
    except ImportError:
        Spectrum = None
    spectrum_layer = None
    addon_scripts = (
        ('/usr/local/share/thinksmart-qqmusic/kiosk_overlay.js', local_pages),
        ('/usr/local/share/thinksmart-monitor/home_overlay.js', local_pages),
        ('/usr/local/share/thinksmart-kiosk/spectrum_layer.js', local_pages),
    )
    kb_allow_list = ['file:///*', 'http://127.0.0.1/*', 'http://localhost/*']
    ipc_guard_js = (
        "(function(){"
        "var tok=" + json.dumps(ipc_token) + ";"
        "var mhs=window.webkit&&window.webkit.messageHandlers;"
        "var mh=mhs&&mhs.thinksmart;"
        "if(!mh||typeof mh.postMessage!=='function')return;"
        "var topOk=(window===window.top)&&("
        "location.protocol==='file:'||"
        "((location.hostname==='127.0.0.1'||location.hostname==='localhost'||location.hostname==='[::1]')&&(location.port==='8090'||location.port===''))"
        ");"
        "if(topOk){"
        "var orig=mh.postMessage.bind(mh);"
        "var wrap=function(p){"
        "var o=(typeof p==='string')?JSON.parse(p):((p&&typeof p==='object')?Object.assign({},p):null);"
        "if(!o||typeof o!=='object')return;"
        "o._token=tok;"
        "return orig(JSON.stringify(o));"
        "};"
        "try{Object.defineProperty(mh,'postMessage',{value:wrap,configurable:false,writable:false});return;}catch(e1){}"
        "try{mh.postMessage=wrap;}catch(e2){}"
        "if(mh.postMessage!==wrap){"
        "try{Object.defineProperty(mhs,'thinksmart',{value:{postMessage:wrap},configurable:false,writable:false});}catch(e3){"
        "try{mhs.thinksmart={postMessage:wrap};}catch(e4){}"
        "}"
        "}"
        "}else{"
        "var noop=function(){};"
        "try{delete mhs.thinksmart;}catch(e1){}"
        "try{Object.defineProperty(mh,'postMessage',{value:noop,configurable:false,writable:false});}catch(e2){"
        "try{mh.postMessage=noop;}catch(e3){}"
        "}"
        "try{Object.defineProperty(mhs,'thinksmart',{value:{postMessage:noop},configurable:false,writable:false});}catch(e4){}"
        "}"
        "})();"
    )
    script_stamps = {'sig': None, 'checked_mono': 0.0}

    def sync_user_scripts():
        now_m = time.monotonic()
        if script_stamps['sig'] is not None and (now_m - script_stamps['checked_mono']) < 2.0:
            return
        script_stamps['checked_mono'] = now_m
        cur_sig = []
        for sp in (KEYBOARD, *(p for p, _ in addon_scripts)):
            try:
                st = os.lstat(sp)
                cur_sig.append((sp, st.st_ino, st.st_mtime_ns, st.st_size))
            except OSError:
                cur_sig.append((sp, None))
        cur_sig_t = tuple(cur_sig)
        if script_stamps['sig'] == cur_sig_t:
            return
        script_stamps['sig'] = cur_sig_t
        ucm.remove_all_scripts()
        ucm.add_script(WebKit2.UserScript.new(ipc_guard_js, WebKit2.UserContentInjectedFrames.ALL_FRAMES,
                                              WebKit2.UserScriptInjectionTime.START, kb_allow_list, None))
        try:
            with open(TAP_GUARD, encoding='utf-8') as f:      # first on every local page, before the page's own listeners
                ucm.add_script(WebKit2.UserScript.new(f.read(), WebKit2.UserContentInjectedFrames.ALL_FRAMES,
                                                      WebKit2.UserScriptInjectionTime.START, kb_allow_list, None))
        except OSError:
            pass
        shell_body = 'window.thinksmartShell = {version: 2, keyboard: true, wifi: true};'
        try:
            with open(KEYBOARD, encoding='utf-8') as f:
                shell_body += '\n' + f.read()
        except OSError:
            shell_body = shell_body.replace('keyboard: true', 'keyboard: false')
        if Spectrum:
            shell_body += '\nwindow.thinksmartShell.spectrum = true;'
        kb_block_list = ['http://127.0.0.1:8092/*', 'http://localhost:8092/*']
        shell = (
            "(function(){if((location.protocol==='file:'||location.hostname==='127.0.0.1'"
            "||location.hostname==='localhost'||location.hostname==='[::1]')&&location.port!=='8092'){\n"
            + shell_body + "\n}})();"
        )
        ucm.add_script(WebKit2.UserScript.new(shell, WebKit2.UserContentInjectedFrames.ALL_FRAMES,
                                              WebKit2.UserScriptInjectionTime.START, kb_allow_list, kb_block_list))
        for addon, allow in addon_scripts:
            try:
                with open(addon, encoding='utf-8') as script:
                    ucm.add_script(WebKit2.UserScript.new(script.read(), WebKit2.UserContentInjectedFrames.TOP_FRAME,
                                                          WebKit2.UserScriptInjectionTime.END, allow, None))
            except OSError:
                pass

    sync_user_scripts()
    view = WebKit2.WebView(web_context=context, website_policies=policies, user_content_manager=ucm)
    if hasattr(view, 'set_background_color'):
        view.set_background_color(Gdk.RGBA(10 / 255.0, 16 / 255.0, 28 / 255.0, 1.0))
    settings = view.get_settings()
    # Developer tools only when profiling: WEBKIT_ENV="... WEBKIT_INSPECTOR_HTTP_SERVER=127.0.0.1:9222",
    # then open http://127.0.0.1:9222 through an ssh tunnel
    settings.set_enable_developer_extras(bool(os.environ.get('WEBKIT_INSPECTOR_HTTP_SERVER')))
    settings.set_enable_smooth_scrolling(True)
    settings.set_media_playback_requires_user_gesture(False)
    if hasattr(settings, 'set_enable_page_cache'):
        settings.set_enable_page_cache(False)
    for prop_name in ('enable-java', 'enable-back-forward-navigation-gestures', 'enable-dns-prefetching'):
        if hasattr(settings, 'find_property') and settings.find_property(prop_name) is not None:
            try:
                settings.set_property(prop_name, False)
            except Exception:
                pass
    # GPU=never|on-demand|always in the conf. CPU rendering is the fallback default; GPU needs
    # the freedreno GMEM fix (kernel-build/mesa) or FD_MESA_DEBUG=sysmem, see README.
    policy = {
        'on-demand': WebKit2.HardwareAccelerationPolicy.ON_DEMAND,
        'always': WebKit2.HardwareAccelerationPolicy.ALWAYS,
    }.get(conf.get('GPU', 'never'), WebKit2.HardwareAccelerationPolicy.NEVER)
    settings.set_hardware_acceleration_policy(policy)
    # WEBKIT_FEATURES="-Name +Name": switch WebKit feature flags (names from
    # WebKit2.Settings.get_all_features()), e.g. to turn off partial-repaint damage tracking
    feat_items = conf.get('WEBKIT_FEATURES', '').split()
    if feat_items:
        features = {}
        all_features = WebKit2.Settings.get_all_features()
        for i in range(all_features.get_length()):
            features[all_features.get(i).get_identifier()] = all_features.get(i)
        for item in feat_items:
            name = item.lstrip('+-')
            if name in features:
                settings.set_feature_enabled(features[name], not item.startswith('-'))
            else:
                print(f'thinksmart-kiosk: unknown WebKit feature {name}', flush=True)

    # busy: the Wi-Fi sheet is open on the welcome page, don't switch pages under the user's fingers
    state = {
        'welcome': False, 'tries': 0, 'checking': False, 'busy': False,
        'grace_until': time.monotonic() + BOOT_WAIT_SECONDS,
        'waiting': False, 'wait_probing': False, 'retry_interval': 0, 'wait_src': 0,
        'term_src': 0, 'reload_seq': 0,
    }

    def run_js(fn, obj):
        view.evaluate_javascript('window.%s && %s(%s)' % (fn, fn, json.dumps(obj, ensure_ascii=False)),
                                 -1, None, None, None, None, None)

    def on_message(_ucm, result):
        uri = view.get_uri() or ''
        commands = page_commands(uri, url)
        try:
            msg = json.loads(result.get_js_value().to_string())
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if not hmac.compare_digest(str(msg.get('_token') or ''), ipc_token):
            return
        if msg.get('cmd') == 'spectrum':
            if spectrum_layer and commands is WIFI_COMMANDS:
                spectrum_layer.receive(msg)
            return
        if msg.get('cmd') == 'busy' and commands is WELCOME_COMMANDS:
            state['busy'] = bool(msg.get('value'))
            run_js('thinksmartReply', {'id': msg.get('id'), 'ok': True})
            if not state['busy'] and state['welcome']:
                check_target()
            return
        handler = commands.get(msg.get('cmd'))
        if handler is None:
            if commands:
                run_js('thinksmartReply', {'id': msg.get('id'), 'ok': False, 'reason': 'unknown'})
            return
        if msg.get('cmd') == 'orient':
            run_js('thinksmartReply', {'id': msg.get('id'), 'ok': True, 'orient': read_orient()})
            return

        def progress(stage):
            GLib.idle_add(run_js, 'thinksmartProgress', {'id': msg.get('id'), 'stage': stage})

        def work():
            r = run_command(handler, msg, progress)
            r['id'] = msg.get('id')
            # the address and Wi-Fi name may have just changed on the welcome page (skip on orient poll)
            st = page_status() if (commands is WELCOME_COMMANDS and msg.get('cmd') != 'orient') else None

            def done():
                if r.get('ok') and msg.get('cmd') in ('set_proxy', 'connect', 'forget'):
                    _apply_webkit_wifi_proxy(context, force=True)
                if view.get_uri() != uri:
                    return False
                run_js('thinksmartReply', r)
                if st and commands is WELCOME_COMMANDS:
                    run_js('thinksmartStatus', st)
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()

    ucm.connect('script-message-received::thinksmart', on_message)

    def page_status():
        st = device_status()
        st.update(target=url, tries=state['tries'], help=conf.get('HELP_URL', ''))
        return st

    def stop_retry_timer():
        if state.get('retry_src'):
            GLib.source_remove(state['retry_src'])
            state['retry_src'] = 0
            state['retry_interval'] = 0

    def stop_wait_timer():
        if state.get('wait_src'):
            GLib.source_remove(state['wait_src'])
            state['wait_src'] = 0

    def stop_term_timer():
        if state.get('term_src'):
            GLib.source_remove(state['term_src'])
            state['term_src'] = 0

    def ensure_retry_timer():
        want = RETRY_FAST_SECONDS if state['tries'] < 15 else RETRY_SECONDS
        if state.get('retry_src') and state.get('retry_interval') == want:
            return
        if state.get('retry_src'):
            GLib.source_remove(state['retry_src'])
        state['retry_interval'] = want
        state['retry_src'] = GLib.timeout_add_seconds(want, check_target)

    def show_welcome(st=None):
        try:
            from thinksmart_themes import spectrum_active
            spectrum = int(spectrum_active())
        except ImportError:
            spectrum = 0
        state['reload_seq'] += 1
        state['waiting'] = False
        stop_wait_timer()
        stop_term_timer()
        state['welcome'] = True
        state['busy'] = False
        ensure_retry_timer()
        if st is None:
            fast_st = {
                'spectrum': spectrum,
                'ip': '', 'usb': '', 'host': _HOSTNAME, 'ssid': '',
                'orient': read_orient(), 'target': url,
                'tries': state['tries'], 'help': conf.get('HELP_URL', ''),
            }
            sync_user_scripts()
            view.load_uri('file://' + WELCOME + '?' + urllib.parse.urlencode(fast_st))

            def _fill_welcome():
                full_st = page_status()

                def _apply():
                    if state['welcome']:
                        full_st['tries'] = state['tries']
                        run_js('thinksmartStatus', full_st)
                    return False
                GLib.idle_add(_apply)
                GLib.timeout_add(350, _apply)
            threading.Thread(target=_fill_welcome, daemon=True).start()
        else:
            sync_user_scripts()
            view.load_uri('file://' + WELCOME + '?' + urllib.parse.urlencode(dict(st, spectrum=spectrum)))

    def _wait_tick():
        if not state['waiting'] or state['welcome']:
            state['wait_src'] = 0
            return False
        if state['wait_probing']:
            return True
        state['wait_probing'] = True

        def work():
            ok = reachable(url)
            now_m = time.monotonic()
            if ok:
                need_net = False
            elif now_m - state.get('net_chk_at', 0.0) < 1.5:
                need_net = bool(state.get('net_chk_val', False))
            else:
                need_net = needs_network_setup()
                state['net_chk_at'] = now_m
                state['net_chk_val'] = need_net

            def done():
                state['wait_probing'] = False
                if not state['waiting'] or state['welcome']:
                    return False
                if need_net:
                    show_welcome()
                    return False
                if ok:
                    state['waiting'] = False
                    stop_wait_timer()
                    state['tries'] = 0
                    sync_user_scripts()
                    view.load_uri(url)
                    return False
                if time.monotonic() >= state['grace_until']:
                    show_welcome()
                    return False
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()
        return True

    def wait_and_load():
        stop_wait_timer()
        state['waiting'] = True
        _wait_tick()
        if state['waiting'] and not state['welcome']:
            state['wait_src'] = GLib.timeout_add(200, _wait_tick)

    def on_load_failed(_view, _event, failing_uri, error):
        # Cancelled loads are our own navigations (e.g. switching to the welcome page)
        if (failing_uri.startswith('file://' + WELCOME) or
                error.matches(WebKit2.NetworkError.quark(), WebKit2.NetworkError.CANCELLED)):
            return False
        if state['welcome']:
            return True
        seq = state['reload_seq']

        def work():
            loopback = is_loopback_url(url)
            need_net = needs_network_setup() if loopback else True
            st = page_status() if need_net else None

            def done():
                if state['reload_seq'] != seq or state['welcome']:
                    return False
                if loopback and not need_net:
                    if not state['waiting']:
                        state['waiting'] = True
                        state['grace_until'] = max(state['grace_until'], time.monotonic() + 4.0)
                        wait_and_load()
                    return False
                show_welcome(st)
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()
        return True  # no WebKit error page

    def check_target():
        """Every few seconds while the welcome page is up: retry the URL off the main thread."""
        if state['welcome'] and not state['checking']:
            state['checking'] = True

            def work():
                ok = reachable(url) and not needs_network_setup()
                st = page_status() if (not ok or state['busy']) else None

                def done():
                    state['checking'] = False
                    if not state['welcome']:
                        return False
                    if ok and not state['busy']:
                        state['welcome'] = False
                        state['tries'] = 0
                        stop_retry_timer()
                        sync_user_scripts()
                        view.load_uri(url)
                    elif not ok:
                        state['tries'] += 1
                        ensure_retry_timer()
                        st['tries'] = state['tries']
                        run_js('thinksmartStatus', st)
                    elif st:
                        st['tries'] = state['tries']
                        run_js('thinksmartStatus', st)
                    return False
                GLib.idle_add(done)
            threading.Thread(target=work, daemon=True).start()
        if not state['welcome']:
            state['retry_src'] = 0
            state['retry_interval'] = 0
            return False
        return True

    def reload():
        stop_term_timer()
        state['reload_seq'] += 1
        seq = state['reload_seq']
        if not url:
            show_welcome()
            return False

        def work():
            need_net = needs_network_setup()
            if need_net:
                st = page_status()
                ok = False
            else:
                st = None
                ok = (not is_loopback_url(url)) or reachable(url)

            def done():
                if state['reload_seq'] != seq:
                    return False
                if not need_net:
                    state['welcome'] = False
                    state['busy'] = False
                    stop_retry_timer()
                    stop_wait_timer()
                    state['grace_until'] = time.monotonic() + BOOT_WAIT_SECONDS
                    if not ok:
                        wait_and_load()
                    else:
                        state['waiting'] = False
                        sync_user_scripts()
                        view.load_uri(url)
                else:
                    show_welcome(st)
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()
        return False

    def _on_term_fire():
        state['term_src'] = 0
        return reload()

    def on_terminated(*_args):
        if spectrum_layer:
            spectrum_layer.stop(False)
        if not state.get('term_src'):
            state['term_src'] = GLib.timeout_add_seconds(2, _on_term_fire)

    # 2026-12-06 Claude r26: home-page self-check (HomeSelfCheck, above main)
    selfcheck = HomeSelfCheck(view, url, state, reload)

    def on_load_changed(_view, load_event):
        if load_event == WebKit2.LoadEvent.STARTED:
            if spectrum_layer:
                spectrum_layer.stop(False)
            sync_user_scripts()
        elif load_event == WebKit2.LoadEvent.FINISHED:
            _schedule_webkit_oom_scores()
        selfcheck.load_changed(load_event)

    view.connect('load-changed', on_load_changed)
    view.connect('load-failed', on_load_failed)
    view.connect('web-process-terminated', on_terminated)
    view.connect('context-menu', lambda *_args: True)  # no long-press menu
    # No pinch zoom on any page: WebKitGTK zooms with its own two-finger gesture on the view,
    # whatever the page's viewport tag or touch-action say (both are iOS-only in WebKit). GDK
    # marks the first finger on the screen as emulating the pointer; touches that land while
    # it is down are dropped before WebKit and its gestures see them, so the zoom gesture never
    # gets a second finger. Taps, scrolling and dragging with one finger are unchanged.
    # (The field, not event.get_pointer_emulated(): that flag is lost in the copy Python gets.)
    # selfcheck.touched(): the self-check never reloads the page right after a touch.

    def on_touch(_view, event):
        selfcheck.touched()
        return not event.touch.emulating_pointer
    view.connect('touch-event', on_touch)

    css = Gtk.CssProvider()
    css.load_from_data(b'window { background-color: #0a101c; }')
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    window = Gtk.Window(title='ThinkSmart Kiosk')
    window.add(view)
    if Spectrum:
        spectrum_layer = Spectrum(window, GLib, run_js)
        window.connect('unmap', lambda *_: spectrum_layer.stop(False))
    window.connect('destroy', Gtk.main_quit)
    window.fullscreen()
    window.show_all()
    for _sig in (signal.SIGTERM, signal.SIGINT):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, _sig, lambda *_: (Gtk.main_quit(), False)[1])
    def _trim_boot_heap():
        gc.collect()
        try:
            ctypes.CDLL('libc.so.6').malloc_trim(0)
        except OSError:
            pass
        return False

    try:
        night_recycle_mb = max(256, min(900, int(conf.get('WEBKIT_NIGHT_RECYCLE_MB', str(NIGHT_RECYCLE_MB_DEFAULT)) or NIGHT_RECYCLE_MB_DEFAULT)))
    except (TypeError, ValueError):
        night_recycle_mb = NIGHT_RECYCLE_MB_DEFAULT
    night_state = {'last_at': -NIGHT_RECYCLE_COOLDOWN}
    hung_state = {'bad_since': None, 'last_kill': -1800.0}

    def night_recycle_tick():
        try:
            runtime_dir = os.environ.get('XDG_RUNTIME_DIR') or '/run/user/%d' % os.getuid()
            lt = time.localtime()
            hm = (lt.tm_hour, lt.tm_min)
            # The same conditions are checked by night_recycle_verdict. Avoid
            # two process walks while the screen is in use.
            if not NIGHT_RECYCLE_WINDOW[0] <= hm < NIGHT_RECYCLE_WINDOW[1]:
                return True
            brightness = _read_backlight_int()
            if brightness is None or brightness > 10:
                return True
            paused = web_process_paused()
            if not paused:
                return True
            now_m = time.monotonic()
            web_pid, rss_kb = webkit_web_process_rss_kb()
            obs = {
                'hm': hm,
                'paused': paused,
                'brightness': brightness,
                'welcome': bool(state.get('welcome')),
                'busy_flags': _night_recycle_busy(runtime_dir),
                'touch_idle': now_m - float(getattr(selfcheck, 'touch_at', now_m)),
                'recycle_gap': now_m - night_state['last_at'],
                'pid': web_pid,
                'rss_kb': rss_kb,
                'limit_kb': night_recycle_mb * 1024,
            }
            if night_recycle_verdict(obs):
                if _write_recycle_flag(runtime_dir, web_pid, rss_kb, seconds=45.0):
                    night_state['last_at'] = now_m
                    try:
                        dt = getattr(WebKit2, 'WebsiteDataTypes', None)
                        if dt is not None and hasattr(manager, 'clear'):
                            manager.clear(dt.DISK_CACHE, 0, None, None, None)
                    except Exception:
                        pass
                    print(
                        f'<5>thinksmart-kiosk: 夜间息屏维护：WebKitWebProcess (pid={web_pid}) '
                        f'内存 {rss_kb // 1024} MB 超过阈值 {night_recycle_mb} MB，静默回收重建',
                        flush=True,
                    )
                    os.kill(web_pid, signal.SIGCONT)
                    os.kill(web_pid, signal.SIGTERM)

                    def _ensure_old_web_gone(old_pid=web_pid):
                        try:
                            with open(f'/proc/{old_pid}/stat', 'rb') as f:
                                raw_st = f.read(256)
                            lp, rp = raw_st.find(b'('), raw_st.rfind(b')')
                            if lp >= 0 and rp > lp and raw_st[lp + 1:rp].startswith(b'WebKitWebProces'):
                                fields_st = raw_st[rp + 1:].split()
                                if fields_st and fields_st[0] not in (b'Z', b'X'):
                                    if hasattr(view, 'terminate_web_process'):
                                        try:
                                            view.terminate_web_process()
                                        except Exception:
                                            pass
                                    os.kill(old_pid, signal.SIGKILL)
                        except OSError:
                            pass
                        return False

                    GLib.timeout_add_seconds(6, _ensure_old_web_gone)
        except Exception as exc:
            print(f'<4>thinksmart-kiosk: night_recycle_tick error: {type(exc).__name__}', flush=True)
        return True

    def hung_watchdog_tick():
        try:
            _schedule_webkit_oom_scores()
            _apply_webkit_wifi_proxy(context)
            now_m = time.monotonic()
            if selfcheck.status == 'bad' and selfcheck.reason == 'page-unresponsive' and not web_process_paused():
                if hung_state['bad_since'] is None:
                    hung_state['bad_since'] = now_m
                elif (
                    (now_m - hung_state['bad_since']) >= 180.0
                    and (now_m - float(getattr(selfcheck, 'touch_at', now_m))) >= 30.0
                    and (now_m - hung_state['last_kill']) >= 1800.0
                ):
                    hung_state['last_kill'] = now_m
                    hung_state['bad_since'] = None
                    web_pid, _ = webkit_web_process_rss_kb()
                    print('<3>thinksmart-kiosk: 网页渲染进程持续无响应超过 5 分钟，强制终止重建自愈', flush=True)
                    if hasattr(view, 'terminate_web_process'):
                        try:
                            view.terminate_web_process()
                        except Exception:
                            pass
                    if web_pid > 0:
                        try:
                            os.kill(web_pid, signal.SIGKILL)
                        except OSError:
                            pass
            else:
                hung_state['bad_since'] = None
        except Exception as exc:
            print(f'<4>thinksmart-kiosk: hung_watchdog_tick error: {type(exc).__name__}', flush=True)
        return True

    # Started while the screen is dark (an update at night): idle-blanker stops the web process 2 s later and
    # the home page would stay half loaded until the first touch. Ask for the same 45 s as the night recycle.
    _write_recycle_flag(os.environ.get('XDG_RUNTIME_DIR') or '/run/user/%d' % os.getuid(), 0, 0, seconds=45.0)
    reload()
    selfcheck.start()
    GLib.timeout_add_seconds(NIGHT_RECYCLE_CHECK_SECONDS, night_recycle_tick)
    GLib.timeout_add_seconds(60, hung_watchdog_tick)
    GLib.timeout_add_seconds(5, _trim_boot_heap)
    Gtk.main()


if __name__ == '__main__':
    main()
