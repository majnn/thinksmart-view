"""The page the kiosk shows (127.0.0.1 only): static files, an event stream and button actions."""
import asyncio
import contextlib
import gzip
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import aiohttp
from aiohttp import web

from . import __version__, alarms, net_ctl, plugins as _plugins, settings_api, update
from .app import ROOT, Client, local_ip

for _disp_dir in ('/usr/local/bin', str(ROOT.parent / 'kiosk')):
    if os.path.isdir(_disp_dir) and _disp_dir not in sys.path:
        sys.path.append(_disp_dir)
try:
    import thinksmart_display as _ts_display
except Exception:
    _ts_display = None

from thinksmart_http import accepts_gzip, etag_matches

log = logging.getLogger(__name__)
WEB = ROOT / 'web'
# changes on every restart (every deploy restarts the client): the page reloads itself when it
# reconnects to a different run, so the kiosk never keeps running an old app.js
BUILD = str(int(time.time()))
_BUILD_MEMO = {'at': 0.0, 'val': ''}


def _current_build() -> str:
    now_m = time.monotonic()
    if _BUILD_MEMO['val'] and now_m - _BUILD_MEMO['at'] < 10.0:
        return _BUILD_MEMO['val']
    acc = [BUILD]
    for fn in ('index.html', 'app.css', 'app.js', 'settings.js'):
        try:
            st = os.lstat(WEB / 'v2' / fn)
            acc.append(f'{st.st_ino}:{st.st_mtime_ns}:{st.st_size}')
        except OSError:
            pass
    val = BUILD if len(acc) == 1 else f"{BUILD}-{hashlib.blake2b('|'.join(acc).encode(), digest_size=4).hexdigest()}"
    _BUILD_MEMO['at'] = now_m
    _BUILD_MEMO['val'] = val
    return val


def _make_client_display(client: Client):
    if _ts_display is None:
        return None

    class _ClientDisplayControl(_ts_display.DisplayControl):
        async def manual(self, level):
            await client.set_brightness(level)
            try:
                self.save({'auto': False})
            except OSError:
                pass
            self.clear_preview()

    return _ClientDisplayControl(core_url=f"http://127.0.0.1:{client.cfg.get('port', 8090)}")


def _is_loopback_host(hostname: str | None) -> bool:
    return (hostname or '').strip('[]').lower() in ('127.0.0.1', 'localhost', '::1')


def _local_host_ok(request) -> bool:
    host = (request.headers.get('Host') or '').strip()
    if not host:
        return True
    try:
        ph = urlsplit(f'http://{host}')
        port = ph.port
    except ValueError:
        return False
    return _is_loopback_host(ph.hostname) and (port is None or 1 <= port <= 65535)


def _local_origin_ok(request) -> bool:
    sfs = (request.headers.get('Sec-Fetch-Site') or '').strip().lower()
    if sfs and sfs not in ('same-origin', 'same-site', 'none'):
        return False
    origin = (request.headers.get('Origin') or '').strip()
    if not origin:
        return True
    if origin.lower() == 'null':
        return False
    try:
        po = urlsplit(origin)
    except ValueError:
        return False
    return po.scheme in ('http', 'https') and _is_loopback_host(po.hostname)


def _reject_json_const(token: str):
    raise ValueError(f'non-finite JSON constant: {token}')


async def _json_dict(request) -> tuple[dict | None, web.Response | None]:
    try:
        raw = await request.text()
    except Exception:
        return None, web.json_response({'ok': False, 'error': '请求内容无法解析'}, status=400)
    if not raw or not raw.strip():
        return None, web.json_response({'ok': False, 'error': '请求内容不能为空'}, status=400)
    try:
        data = json.loads(raw, parse_constant=_reject_json_const)
    except (ValueError, TypeError):
        return None, web.json_response({'ok': False, 'error': '请求内容无法解析'}, status=400)
    if not isinstance(data, dict):
        return None, web.json_response({'ok': False, 'error': '无效参数'}, status=400)
    return data, None


def make_app(client: Client, display_ctl=None):
    @web.middleware
    async def _security_mw(request, handler):
        if request.remote and request.remote not in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            return web.json_response({'ok': False, 'error': '仅限本机访问'}, status=403)
        if not _local_host_ok(request):
            return web.json_response({'ok': False, 'error': '非法 Host 头'}, status=403)
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '非法来源请求'}, status=403)
        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            ctype = (request.content_type or '').strip().lower()
            if ctype in ('application/x-www-form-urlencoded', 'multipart/form-data', 'text/plain'):
                return web.json_response({'ok': False, 'error': '不支持的 Content-Type'}, status=415)
        resp = await handler(request)
        if not getattr(resp, 'prepared', False):
            resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
        return resp

    app = web.Application(client_max_size=32768, middlewares=[_security_mw])
    display = display_ctl if display_ctl is not None else _make_client_display(client)
    client.display = display
    _http_sess = None
    _timeout_cache = {}

    def _timeout_for(sec: float):
        t = _timeout_cache.get(sec)
        if t is None:
            t = aiohttp.ClientTimeout(total=sec)
            _timeout_cache[sec] = t
        return t

    def _get_session() -> aiohttp.ClientSession:
        nonlocal _http_sess
        if _http_sess is None or _http_sess.closed:
            conn_cls = getattr(aiohttp, 'TCPConnector', None)
            if callable(conn_cls):
                _http_sess = aiohttp.ClientSession(
                    connector=conn_cls(limit=16, keepalive_timeout=60),
                    trust_env=False,
                )
            else:
                _http_sess = aiohttp.ClientSession(trust_env=False)
        return _http_sess

    app['_ts_get_http_session'] = _get_session
    app['_ts_timeout_for'] = _timeout_for

    async def _close_session(_app):
        if _http_sess is not None and not _http_sess.closed:
            await _http_sess.close()
        cli_sess = getattr(client, '_http_sess', None)
        if cli_sess is not None and not cli_sess.closed:
            await cli_sess.close()
        if display is not None and callable(getattr(display, 'close', None)):
            await display.close()
        if callable(getattr(client, '_close_phase_socket', None)):
            client._close_phase_socket()

    app.on_cleanup.append(_close_session)

    _INDEX_CSP = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self' data:; "
        "media-src 'self' data: blob: http://127.0.0.1:* http://localhost:*; "
        "img-src 'self' data: blob: http://127.0.0.1:* http://localhost:* "
        "https://*.gtimg.cn http://*.gtimg.cn https://gtimg.cn "
        "https://*.qq.com http://*.qq.com https://qq.com "
        "https://*.qpic.cn http://*.qpic.cn "
        "https://*.qlogo.cn http://*.qlogo.cn; "
        "connect-src 'self' http://127.0.0.1:* http://localhost:* ws://127.0.0.1:*; "
        "frame-src 'self' about: http://127.0.0.1:* http://localhost:*; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
    )
    _V2_MIMES = {
        '.html': ('text/html', 'utf-8'),
        '.css': ('text/css', 'utf-8'),
        '.js': ('text/javascript', 'utf-8'),
        '.json': ('application/json', 'utf-8'),
        '.svg': ('image/svg+xml', None),
        '.png': ('image/png', None),
    }
    _static_ram: dict[Path, tuple[tuple[int, int, int], float, bytes, bytes | None, str, str]] = {}
    _COMPRESS_EXTS = frozenset({'.html', '.css', '.js', '.json', '.svg'})

    def _prime_ram_file(path: Path):
        now_m = time.monotonic()
        is_prod_asset = False
        with contextlib.suppress(Exception):
            is_prod_asset = (WEB == ROOT / 'web') and str(path).startswith((str(WEB), '/usr/local/share/thinksmart-kiosk/'))
        hit = _static_ram.get(path)
        if is_prod_asset and hit is not None and (now_m - hit[1]) < 2.0:
            return hit
        try:
            st = path.stat()
            if st.st_size > 1024 * 1024:
                return None
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
            if hit is None or hit[0] != sig:
                raw = path.read_bytes()
                etag = f'"{hashlib.blake2b(raw, digest_size=8).hexdigest()}"'
                gz = None
                if path.suffix.lower() in _COMPRESS_EXTS and len(raw) >= 512:
                    comp = gzip.compress(raw, compresslevel=6, mtime=0)
                    if len(comp) < len(raw):
                        gz = comp
                gz_etag = f'"{etag[1:-1]}-gz"' if gz is not None else etag
                hit = (sig, now_m, raw, gz, etag, gz_etag)
                _static_ram[path] = hit
            elif is_prod_asset:
                _static_ram[path] = (sig, now_m, hit[2], hit[3], hit[4], hit[5])
            return _static_ram[path]
        except OSError:
            return None

    def _serve_ram_file(request, path: Path, content_type: str, charset: str | None = 'utf-8', extra_headers: dict | None = None):
        if 'Range' in request.headers:
            if not path.is_file():
                raise web.HTTPNotFound()
            hdrs = {'Cache-Control': 'no-cache', **(extra_headers or {})}
            return web.FileResponse(path, headers=hdrs)
        hit = _prime_ram_file(path)
        if hit is None:
            if path.is_file():
                hdrs = {'Cache-Control': 'no-cache', **(extra_headers or {})}
                return web.FileResponse(path, headers=hdrs)
            raise web.HTTPNotFound()
        _, _, raw, gz, etag, gz_etag = hit
        want_gz = gz is not None and accepts_gzip(request.headers.get('Accept-Encoding'))
        out_etag = gz_etag if want_gz else etag
        hdrs = {'Cache-Control': 'no-cache', 'ETag': out_etag}
        if gz is not None:
            hdrs['Vary'] = 'Accept-Encoding'
        if extra_headers:
            hdrs.update(extra_headers)
        inm = request.headers.get('If-None-Match')
        if etag_matches(inm, out_etag):
            return web.Response(status=304, headers=hdrs)
        if want_gz:
            hdrs['Content-Encoding'] = 'gzip'
            return web.Response(body=gz, content_type=content_type, charset=charset, headers=hdrs)
        return web.Response(body=raw, content_type=content_type, charset=charset, headers=hdrs)

    for _warm_p in (
        WEB / 'v2' / 'index.html',
        WEB / 'v2' / 'app.css',
        WEB / 'v2' / 'app.js',
        WEB / 'v2' / 'settings.js',
        Path('/usr/local/share/thinksmart-kiosk/qrcode.js'),
        ROOT.parent / 'kiosk' / 'web' / 'qrcode.js',
        *sorted((WEB / 'logos').glob('*.svg')),
    ):
        _prime_ram_file(_warm_p)

    async def index(request):
        # the second design (orb with a face) is the UI since 2026-10-31; /v1 keeps the first one
        return _serve_ram_file(request, WEB / 'v2' / 'index.html', 'text/html', 'utf-8', {
            'Content-Security-Policy': _INDEX_CSP,
        })

    async def static_v2(request):
        name = request.match_info.get('name') or ''
        if not name or '/' in name or '\\' in name or name in ('.', '..'):
            raise web.HTTPNotFound()
        ext = os.path.splitext(name)[1].lower()
        mime, cs = _V2_MIMES.get(ext, ('application/octet-stream', None))
        return _serve_ram_file(request, WEB / 'v2' / name, mime, cs)

    async def static_logos(request):
        name = request.match_info.get('name') or ''
        if not name or '/' in name or '\\' in name or name in ('.', '..'):
            raise web.HTTPNotFound()
        ext = os.path.splitext(name)[1].lower()
        mime, cs = _V2_MIMES.get(ext, ('application/octet-stream', None))
        return _serve_ram_file(request, WEB / 'logos' / name, mime, cs)

    def _client_snap(brief_flag: bool) -> dict:
        try:
            return dict(client.snapshot(brief=brief_flag))
        except TypeError:
            s = dict(client.snapshot())
            if brief_flag:
                s.pop('thread', None)
                s.pop('models', None)
            return s

    _last_sse = [None, None, b'']

    async def events(request):
        cur_build = _current_build()
        brief = request.query.get('brief') == '1'
        no_level = request.query.get('nolevel') == '1'
        if request.query.get('once') == '1':
            snap = _client_snap(brief)
            payload = {**snap, 'build': cur_build, 'version': __version__, 'update': update.read()}
            body = f'event: snapshot\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n'.encode('utf-8')
            hdrs = {'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache'}
            req_origin = (request.headers.get('Origin') or '').strip()
            if req_origin and _local_origin_ok(request):
                hdrs['Access-Control-Allow-Origin'] = req_origin
            return web.Response(body=body, headers=hdrs)
        resp = web.StreamResponse(headers={'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache'})
        try:
            await resp.prepare(request)
        except (ConnectionError, OSError, RuntimeError):
            return resp
        q = asyncio.Queue()
        no_lvl_set = getattr(client.events, 'no_level_queues', None)
        while len(client.events.queues) >= 16:
            victim = next(iter(client.events.queues))
            client.events.queues.discard(victim)
            if isinstance(no_lvl_set, set):
                no_lvl_set.discard(victim)
            with contextlib.suppress(Exception):
                victim.put_nowait((None, None))
        client.events.queues.add(q)
        if no_level and isinstance(no_lvl_set, set):
            no_lvl_set.add(q)
        try:
            q.put_nowait(('snapshot', {**_client_snap(brief), 'build': cur_build, 'version': __version__,
                                       'update': update.read()}))
            while True:
                try:
                    event, data = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    if request.transport is None or request.transport.is_closing():
                        break
                    is_blanked = False
                    force_ka = request.query.get('keepalive') == '1'
                    try:
                        if not force_ka and display is not None:
                            snap_d = display.snapshot()
                            is_blanked = isinstance(snap_d, dict) and not snap_d.get('screen_on', True)
                    except Exception:
                        is_blanked = False
                    if not is_blanked:
                        await asyncio.wait_for(resp.write(b': keepalive\n\n'), timeout=10.0)
                    continue
                if event is None:
                    break
                if no_level and event == 'level':
                    continue
                if event == _last_sse[0] and data is _last_sse[1]:
                    frame = _last_sse[2]
                else:
                    frame = f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'.encode()
                    _last_sse[0] = event
                    _last_sse[1] = data
                    _last_sse[2] = frame
                await asyncio.wait_for(resp.write(frame), timeout=10.0)
        except (ConnectionError, OSError, asyncio.CancelledError, asyncio.TimeoutError):
            pass
        finally:
            client.events.queues.discard(q)
            if isinstance(no_lvl_set, set):
                no_lvl_set.discard(q)
        return resp

    def action(coro_fn):
        async def handler(_request):
            asyncio.create_task(coro_fn())
            return web.json_response({'ok': True})
        return handler

    def ptt_action(coro_fn):
        async def handler(request):
            seq, page = None, ''
            if request.body_exists:
                body, error = await _json_dict(request)
                if error is not None:
                    return error
                seq, page = body.get('seq'), body.get('page', '')
                if (type(seq) is not int or not 0 < seq <= 2**53 - 1
                        or not isinstance(page, str) or len(page) > 64):
                    return web.json_response({'ok': False, 'error': '无效的按键序号'}, status=400)
            if seq is None and getattr(client, '_ptt_active', None) not in (None, ('', None)):
                return web.json_response({'ok': False, 'error': '按键会话已变更'}, status=409)
            asyncio.create_task(coro_fn(seq, page))
            return web.json_response({'ok': True})
        return handler

    async def text(request):
        body, err = await _json_dict(request)
        if err is not None:
            return err
        asyncio.create_task(client.say(body.get('text', '')))
        return web.json_response({'ok': True})

    async def model(request):
        body, err = await _json_dict(request)
        if err is not None:
            return err
        return web.json_response(await client.set_model(body.get('kind'), body.get('vendor'), body.get('entry')))

    async def brightness(request):
        body, err = await _json_dict(request)
        if err is not None:
            return err
        try:
            value = await client.set_brightness(body.get('level'))
        except (TypeError, ValueError, OverflowError) as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        if display is not None:
            if getattr(client, 'display', None) is not display:
                try:
                    await asyncio.to_thread(display.save, {'auto': False})
                except OSError:
                    pass
                display.clear_preview()
            if getattr(client, 'display', None) is None and hasattr(client, 'events') and callable(getattr(display, 'snapshot', None)):
                client.events.publish('display', display.snapshot())
        return web.json_response({'ok': True, 'brightness': value})

    async def display_state(request):
        if display is None:
            b = client.brightness()
            snap = {
                'auto': False, 'level': b.get('level', 100), 'lux': None,
                'sensor_ok': False, 'dimmed': bool(b.get('dimmed')), 'screen_off': False, 'screen_on': True,
            }
        else:
            snap = display.snapshot()
        raw = json.dumps(snap, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        etag = f'"dp-{hashlib.blake2b(raw, digest_size=6).hexdigest()}"'
        hdrs = {'Cache-Control': 'no-store', 'ETag': etag}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=hdrs)

    async def display_change(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面调节屏幕设置'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        is_preview = request.path.endswith('/preview')
        if display is None:
            if 'level' not in body:
                return web.json_response({'ok': False, 'error': '当前环境不支持光线感应自动调光'}, status=400)
            try:
                val = await client.set_brightness(body.get('level'))
            except (TypeError, ValueError, OverflowError) as e:
                return web.json_response({'ok': False, 'error': str(e)}, status=400)
            return web.json_response({'ok': True, 'level': val.get('level', body.get('level')), 'auto': False, 'dimmed': bool(val.get('dimmed'))},
                                     headers={'Cache-Control': 'no-store'})
        try:
            value = await (display.preview(body) if is_preview else display.change(body))
        except ValueError as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        except (RuntimeError, OSError) as e:
            return web.json_response({'ok': False, 'error': str(e) or '暂时无法保存屏幕设置'}, status=503)
        return web.json_response({'ok': True, **value}, headers={'Cache-Control': 'no-store'})

    _local_etag_cache: dict[str, tuple[str, dict]] = {}

    async def _fetch_local_json(url: str, host_hdr: str, method: str = 'GET', payload: dict | None = None, timeout_s: float = 3.0):
        try:
            sess = _get_session()
            hdrs = {'Host': host_hdr}
            can_etag = (method == 'GET' and payload is None)
            hit_e = _local_etag_cache.get(url) if can_etag else None
            if hit_e is not None:
                hdrs['If-None-Match'] = hit_e[0]
            if payload is not None:
                hdrs['Content-Type'] = 'application/json'
            req_fn = sess.post if method == 'POST' else sess.get
            kw = {'headers': hdrs, 'timeout': _timeout_for(timeout_s)}
            if payload is not None:
                kw['json'] = payload
            async with req_fn(url, **kw) as r:
                if can_etag and r.status == 304 and hit_e is not None:
                    return dict(hit_e[1])
                if r.status == 200:
                    data = await r.json(content_type=None)
                    if can_etag and isinstance(data, dict):
                        et = r.headers.get('ETag') if hasattr(r, 'headers') else None
                        if et:
                            if len(_local_etag_cache) >= 24 and url not in _local_etag_cache:
                                _local_etag_cache.clear()
                            _local_etag_cache[url] = (et, data)
                    elif method == 'POST':
                        _local_etag_cache.clear()
                    return data
        except Exception:
            return None
        return None

    async def rich_context(request):
        """What a rich card needs besides the words (the capsule's cards, home_overlay.js): only this
        device's own services are asked, read-only, and only for the card's kind."""
        kind = str(request.query.get('kind') or 'all').strip().lower()
        city = str(request.query.get('city') or '').strip()[:40]
        need_bright = kind in ('device', 'brightness', 'all')
        alarm_v = client.alarm_view() if kind in ('device', 'schedule', 'timer', 'all') else {'items': []}
        b_snap = None
        if need_bright:
            b_snap = dict(display.snapshot()) if display is not None else dict(client.brightness())
            if time.monotonic() - getattr(client, '_brightness_set_at', 0.0) < 2.5:
                cb = client.brightness()
                if isinstance(cb, dict) and cb.get('level') is not None:
                    b_snap['level'] = cb['level']
                    b_snap['auto'] = False
        out = {
            'ok': True,
            'device': {
                'volume': client.volume,
                'alarm_volume': client.alarm_volume,
                'brightness': b_snap if b_snap is not None else {'level': 50, 'auto': False},
                'alarms': sorted(alarm_v.get('items') or [], key=lambda i: str(i.get('label') or '').startswith('吃药提醒 · '))[:4],
            },
        }
        need_home = kind in ('timer', 'message', 'all')
        need_mus = kind in ('music', 'all')
        need_cd = kind == 'countdown'
        need_wx = kind in ('weather', 'all')
        need_sb = kind in ('server', 'all') and _plugins.is_plugin_enabled('monitor')
        need_srv = kind == 'server' and _plugins.is_plugin_enabled('monitor')
        hs = ms = cj = wj = sb = sj = None
        if need_home or need_mus or need_cd or need_wx or need_sb or need_srv:
            w_url = ('http://127.0.0.1:8095/api/home/weather/detail?' + urlencode({'city': city})
                     if city else 'http://127.0.0.1:8095/api/home/weather/detail')
            slots = []
            coros = []
            if need_home:
                slots.append('hs'); coros.append(_fetch_local_json('http://127.0.0.1:8095/api/home/state', '127.0.0.1:8095', timeout_s=2.5))
            if need_mus:
                slots.append('ms'); coros.append(_fetch_local_json('http://127.0.0.1:8091/api/music/status?omit_heavy=1', '127.0.0.1:8091', timeout_s=2.2))
            if need_cd:
                slots.append('cj'); coros.append(_fetch_local_json('http://127.0.0.1:8095/api/home/countdowns', '127.0.0.1:8095', timeout_s=2.5))
            if need_wx:
                slots.append('wj'); coros.append(_fetch_local_json(w_url, '127.0.0.1:8095', timeout_s=4.5))
            if need_sb:
                slots.append('sb'); coros.append(_fetch_local_json('http://127.0.0.1:8092/api/badge', '127.0.0.1:8092', timeout_s=2.5))
            if need_srv:
                slots.append('sj'); coros.append(_fetch_local_json('http://127.0.0.1:8092/api/state', '127.0.0.1:8092', timeout_s=4.0))
            fetched = dict(zip(slots, await asyncio.gather(*coros)))
            hs = fetched.get('hs')
            ms = fetched.get('ms')
            cj = fetched.get('cj')
            wj = fetched.get('wj')
            sb = fetched.get('sb')
            sj = fetched.get('sj')
        if need_home and isinstance(hs, dict):
            out['home'] = {k: hs.get(k) for k in ('music', 'timer', 'countdowns', 'messages')}
        if need_mus and isinstance(ms, dict):
            out.setdefault('home', {})['music'] = ms
        if need_cd and isinstance(cj, dict):
            out['countdowns'] = [c for c in (cj.get('items') or cj.get('countdowns') or []) if isinstance(c, dict)][:4]
        if need_wx:
            if not city and not (isinstance(wj, dict) and wj.get('ok')):
                wj = await _fetch_local_json('http://127.0.0.1:8095/api/home/weather', '127.0.0.1:8095', timeout_s=2.5)
            if isinstance(wj, dict) and wj.get('ok'):
                now_w = wj.get('now') or {}
                air = wj.get('air') if isinstance(wj.get('air'), dict) else {}
                # 主页服务已经把最严重的排在最前；「解除」的不算预警
                alert = next((a for a in (wj.get('alerts') or []) if isinstance(a, dict) and not a.get('lifted') and '解除' not in str(a.get('title') or '')), None)
                out['weather'] = {
                    'city': wj.get('city') or city or '本地',
                    'now': {k: now_w.get(k) for k in ('temp', 'text', 'icon', 'wind_dir', 'wind_scale', 'humidity', 'feels')},
                    'daily': [{k: d.get(k) for k in ('date', 'max', 'min', 'text', 'icon')} for d in (wj.get('daily') or [])[:5] if isinstance(d, dict)],
                    'hourly': [{k: h.get(k) for k in ('time', 'temp', 'icon', 'pop')} for h in (wj.get('hourly') or [])[:8] if isinstance(h, dict)],
                    'air': {k: air.get(k) for k in ('aqi', 'category')} if air else None,
                    'alert': str(alert.get('short') or alert.get('title') or '')[:40] if alert else '',
                }
        if need_sb and isinstance(sb, dict):
            out['server'] = {'text': sb.get('text') or '', 'amber': bool(sb.get('amber')), 'bad': bool(sb.get('bad'))}
        if need_srv and isinstance(sj, dict):
            tr = sj.get('traffic') if isinstance(sj.get('traffic'), dict) else {}
            out['servers'] = {
                'nodes': [{'name': str(v.get('name') or '')[:16], 'alive': bool(v.get('alive')), 'cpu': v.get('cpu'),
                           'up': v.get('net_out_speed'), 'down': v.get('net_in_speed')}
                          for v in (sj.get('servers') or [])[:16] if isinstance(v, dict)],
                'carriers': [{'name': c.get('name'), 'ms': c.get('latest_ms'), 'status': c.get('status')}
                             for c in (sj.get('carriers') or [])[:3] if isinstance(c, dict)],
                'traffic': {'used': tr.get('used_bytes'), 'limit': tr.get('limit_bytes')} if tr.get('available') else None,
            }
        raw = json.dumps(out, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        etag = f'"rc-{hashlib.blake2b(raw, digest_size=8).hexdigest()}"'
        hdrs = {'Cache-Control': 'no-store', 'ETag': etag}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=hdrs)

    async def rich_music_control(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        act = str(body.get('action') or '').strip().lower()
        if act not in ('pause', 'resume', 'stop', 'next', 'prev'):
            return web.json_response({'ok': False, 'error': '不支持的控制动作'}, status=400)
        res = await _fetch_local_json('http://127.0.0.1:8091/api/music/control', '127.0.0.1:8091',
                                      method='POST', payload={'action': act}, timeout_s=4.0)
        ms = await _fetch_local_json('http://127.0.0.1:8091/api/music/status?omit_heavy=1', '127.0.0.1:8091', timeout_s=2.5)
        return web.json_response({'ok': bool(res and res.get('ok', True)), 'music': ms}, headers={'Cache-Control': 'no-store'})

    async def screen_off(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        try:
            changes = {k: body[k] for k in ('enabled', 'minutes', 'scheduled', 'start', 'end', 'wake_at_end') if k in body}
            if not changes:
                raise ValueError('缺少息屏参数')
            value = await client.set_screen_off(**changes)
        except (TypeError, ValueError, OverflowError) as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '设置未保存，请检查设备存储后重试'}, status=503)
        result = {'ok': True, 'screen_off': value}
        if getattr(getattr(client, 'screen', None), 'sync_pending', False) is True:
            result['pending'] = True
        return web.json_response(result)

    async def screensaver_set(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        changes = {k: body[k] for k in ('enabled', 'minutes', 'style', 'night_skip', 'scheduled', 'start', 'end',
                                        'brightness_mode', 'brightness') if k in body}
        if not changes:
            return web.json_response({'ok': False, 'error': '缺少屏保参数'}, status=400)
        try:
            value = await client.set_screensaver(**changes)
        except (TypeError, ValueError, OverflowError) as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '设置未保存，请检查设备存储后重试'}, status=503)
        result = {'ok': True, 'screensaver': value}
        if getattr(getattr(client, 'screen', None), 'sync_pending', False) is True:
            result['pending'] = True
        return web.json_response(result)

    async def screensaver_preview(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        raw = await request.text()
        style = None
        if raw and raw.strip():
            try:
                body = json.loads(raw, parse_constant=_reject_json_const)
            except (ValueError, TypeError):
                return web.json_response({'ok': False, 'error': '请求内容无法解析'}, status=400)
            if not isinstance(body, dict):
                return web.json_response({'ok': False, 'error': '无效参数'}, status=400)
            style = body.get('style')
        try:
            res = await client.preview_screensaver(style=style)
        except (TypeError, ValueError) as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        except OSError as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=503)
        return web.json_response({'ok': True, **res})

    async def screensaver_wake(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        try:
            res = await client.wake_screensaver()
        except OSError as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=503)
        return web.json_response({'ok': True, **res})

    async def screensaver_keep(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        try:
            res = await client.keep_screensaver()
        except OSError as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=503)
        return web.json_response({'ok': True, **res})

    async def screensaver_hold(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        raw_hold = body.get('hold', False)
        if not isinstance(raw_hold, bool):
            return web.json_response({'ok': False, 'error': 'hold must be a bool'}, status=400)
        why = str(body.get('why') or '').strip()[:24]
        try:
            res = await client.set_screensaver_hold(raw_hold, why=why)
        except ValueError as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        except OSError as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=503)
        return web.json_response({'ok': True, **res})

    async def volume(request):
        body, err = await _json_dict(request)
        if err is not None:
            return err
        try:
            value = await client.set_volume(body.get('volume'))
        except (TypeError, ValueError, OverflowError) as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        return web.json_response({'ok': True, 'volume': value})

    async def alarm_volume(request):
        body, err = await _json_dict(request)
        if err is not None:
            return err
        try:
            value = await client.set_alarm_volume(body.get('volume'))
        except (TypeError, ValueError, OverflowError) as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        return web.json_response({'ok': True, 'volume': value})

    async def alarm_tone(request):
        body, err = await _json_dict(request)
        if err is not None:
            return err
        try:
            if body.get('stop'):
                await client._stop_preview()      # the settings closed while a tone was being tried
            elif body.get('preview'):
                await client.preview_tone(body.get('tone'))
            else:
                client.set_alarm_tone(body.get('tone'))
        except ValueError as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        return web.json_response({'ok': True})

    async def alarm_delete(request):
        body, err = await _json_dict(request)
        if err is not None:
            return err
        try:
            raw_id = body.get('id')
            if isinstance(raw_id, bool):
                raise ValueError('bool id')
            item = await client.delete_alarm(int(raw_id))
        except (TypeError, ValueError, OverflowError):
            return web.json_response({'ok': False, 'error': 'id must be a number'}, status=400)
        return web.json_response({'ok': bool(item), **({} if item else {'error': '这一条已经没有了'})})

    async def alarm_update(request):
        """改一条闹钟：传了什么改什么，repeat 传空字符串是改成只响一次。"""
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        if type(body.get('id')) is not int:
            return web.json_response({'ok': False, 'error': '参数不对'}, status=400)
        change = {k: body[k] for k in ('hours', 'minutes', 'seconds', 'time', 'date', 'days_from_today') if body.get(k) not in (None, '')}
        if 'repeat' in body:
            rule = str(body.get('repeat') or '').strip()
            change['repeat'] = {'type': rule, 'days': body.get('weekdays'), 'day': body.get('month_day')} if rule else None
        change.update({k: str(body[k]) for k in ('label', 'say') if isinstance(body.get(k), str)})
        if not change:
            return web.json_response({'ok': False, 'error': '没有说要改什么'}, status=400)
        try:
            return web.json_response({'ok': True, 'item': await client.update_alarm(body['id'], **change)})
        except (ValueError, TypeError, OverflowError) as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)

    async def alarm_skip(request):
        """主页的吃药提醒：打了勾，这一次不再响（until 之前）；不传 until 是撤销打勾。"""
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机服务操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        raw_id, until = body.get('id'), body.get('until')
        if type(raw_id) is not int or not (until is None or type(until) in (int, float)):
            return web.json_response({'ok': False, 'error': '参数不对'}, status=400)
        try:
            item = await client.skip_alarm(raw_id, until)
        except (TypeError, ValueError, OverflowError) as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        return web.json_response({'ok': bool(item), **({} if item else {'error': '这一条已经没有了'})})

    async def alarm_taken(request):
        """响铃画面上的「已吃」：停下来，并在吃药提醒里打勾。"""
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        ids = [i['id'] for i in ((client.ring or {}).get('items') or []) if str(i.get('label') or '').startswith(alarms.MED_PREFIX)]
        await client.stop_alarm()
        if not ids:
            return web.json_response({'ok': False, 'error': '没有正在响的吃药提醒'})
        from . import bridge
        try:
            r = await asyncio.get_running_loop().run_in_executor(
                None, lambda: bridge._home_json('/api/home/checkins', {'action': 'punch_alarms', 'alarm_ids': ids}))
        except Exception as e:
            log.warning('吃药打勾没有记上: %s', type(e).__name__)
            return web.json_response({'ok': False, 'error': '铃停了，勾没有打上，到吃药提醒里点一下'})
        done = [str(x)[:40] for x in (r.get('punched') or []) if x][:6] if isinstance(r, dict) else []
        return web.json_response({'ok': bool(done), 'punched': done, **({} if done else {'error': '没有找到对应的药，到吃药提醒里点一下'})})

    async def alarm_snooze(_request):
        found = await client.snooze_alarm()
        return web.json_response({'ok': bool(found), **({} if found else {'error': '没有刚响过的闹钟'})})

    async def alarm_stop(_request):
        return web.json_response({'ok': await client.stop_alarm()})

    async def alarm_missed_clear(_request):
        client.clear_missed()
        return web.json_response({'ok': True})

    _alarms_memo = {'key': None, 'etag': '', 'raw': b''}

    async def alarms_list(request):
        day = request.query.get('day')
        if day is not None:
            offsets = {'all': None, 'today': 0, 'tomorrow': 1}
            if day not in offsets:
                return web.json_response({'ok': False, 'error': '无效的闹钟日期'}, status=400)
            synced = bool(client.clock_ok)
            items = client.alarms.scheduled_alarms(offsets[day]) if synced else []
            if items is None:
                return web.json_response({'ok': False, 'error': '暂时无法读取闹钟'}, status=503)
            return web.json_response({'ok': True, 'synced': synced, 'items': items},
                                     headers={'Cache-Control': 'no-store'})
        fast_key = None
        if (
            isinstance(client, Client)
            and getattr(client, 'alarms', None) is not None
            and not getattr(client, 'ring', None)
            and getattr(client.alarm_view, '__func__', None) is Client.alarm_view
        ):
            al_obj = client.alarms
            al_obj._sync_external()
            now_s = time.time()
            day_ord = int((now_s + 28800) // 86400)
            item_key = tuple(
                (i['id'], i.get('at'), i.get('snooze'), i.get('label'), i.get('kind'),
                 max(0, round(t - now_s)) if t - now_s < 301 else round(t - now_s) // 60)
                for i in al_obj.items
                for t in (alarms.due(i),)
                if t is not None
            )
            miss_l = al_obj.missed
            miss_key = (len(miss_l), miss_l[-1].get('noted') if miss_l else 0)
            fast_key = (
                getattr(al_obj, '_rev', 0), day_ord, bool(client.clock_ok),
                client.alarm_volume, client.alarm_tone, item_key, miss_key,
            )
            if fast_key == _alarms_memo['key'] and _alarms_memo['etag']:
                etag = _alarms_memo['etag']
                hdrs = {'ETag': etag, 'Cache-Control': 'no-store'}
                if etag_matches(request.headers.get('If-None-Match'), etag):
                    return web.Response(status=304, headers=hdrs)
                return web.Response(body=_alarms_memo['raw'], content_type='application/json', charset='utf-8', headers=hdrs)
        view = client.alarm_view()
        items = [
            {k: i[k] for k in ('id', 'kind', 'type', 'label', 'at', 'when', 'in', 'repeat', 'snoozed', 'time', 'rule')
             if i.get(k) not in (None, '', False)}
            for i in (view.get('items') or [])[:alarms.MAX_ITEMS]
        ]
        missed = [
            {k: m[k] for k in ('kind', 'label', 'at', 'why', 'noted') if m.get(k) not in (None, '')}
            for m in (view.get('missed') or [])[:alarms.MAX_MISSED]
        ]
        payload = {
            'ok': True,
            'synced': bool(view.get('synced')),
            'ringing': bool(view.get('ringing')),
            'ringing_info': None,
            'volume': view.get('volume', 70),
            'tone': view.get('tone', 'coffee'),
            'tones': view.get('tones') or {},
            'missed': missed,
            'items': items,
        }
        payload['ringing_info'] = view.get('ringing')
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        etag = f'"al-{hashlib.sha1(raw).hexdigest()[:16]}"'
        if fast_key is not None:
            _alarms_memo['key'] = fast_key
            _alarms_memo['etag'] = etag
            _alarms_memo['raw'] = raw
        hdrs = {'ETag': etag, 'Cache-Control': 'no-store'}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=hdrs)

    async def alarm_create(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        kind = str(body.get('kind') or 'alarm').strip()
        rule = str(body.get('repeat') or '').strip() or None
        repeat = rule and {'type': rule, 'days': body.get('weekdays'), 'day': body.get('month_day')}
        when = {k: body[k] for k in ('hours', 'minutes', 'seconds', 'time', 'date', 'days_from_today')
                if body.get(k) is not None and body.get(k) != ''}
        try:
            created = await client.create_alarm(
                kind=kind,
                label=str(body.get('label') or '').strip()[:60],
                say=str(body.get('say') or '').strip()[:200],
                repeat=repeat,
                **when,
            )
        except (ValueError, TypeError, OverflowError) as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        return web.json_response({'ok': True, 'item': created})

    async def clear_history(request):
        body, err = await _json_dict(request)
        if err is not None:
            return err
        return web.json_response(await client.clear_history(bool(body.get('memory_only'))))

    async def bluetooth(request):
        body, err = await _json_dict(request)
        if err is not None:
            return err
        args = {k: body[k] for k in ('enabled', 'window', 'remove', 'disconnect') if k in body}
        ok = await client.bluetooth(**args)
        return web.json_response({'ok': bool(ok), **({} if ok else {'error': '蓝牙没有响应'})})

    _wifi_lock = asyncio.Lock()

    async def airplay_get(request):
        st = await client.refresh_airplay()
        raw = json.dumps(st, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        etag = f'"ap-{hashlib.blake2b(raw, digest_size=6).hexdigest()}"'
        hdrs = {'ETag': etag, 'Cache-Control': 'no-store'}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=hdrs)

    async def airplay_post(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        if body.get('reconnect') is True:   # [Claude r141] from the mirroring service: it had to cut a Mac off once
            client.screen.poke('airplay')
            client.events.publish('toast', {'kind': 'info', 'text': '已换成适合 Mac 的画面，请在 Mac 上再选一次这块屏幕'})
            return web.json_response({'ok': True}, headers={'Cache-Control': 'no-store'})
        if 'enabled' not in body or not isinstance(body.get('enabled'), bool):
            return web.json_response({'ok': False, 'error': '参数需要布尔值 enabled'}, status=400)
        st = await client.set_airplay(body['enabled'])
        return web.json_response(st, status=200 if st.get('ok') else 502, headers={'Cache-Control': 'no-store'})

    async def plugins_get(request):
        if request.query.get('lite') == '1':
            flags = _plugins.effective_flags()
            raw = json.dumps({'ok': True, 'lite': True, 'flags': flags}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            return web.Response(body=raw, content_type='application/json', charset='utf-8', headers={'Cache-Control': 'no-store'})
        res = await _plugins.call_plugin_ctl_async({'action': 'status'})
        raw = json.dumps(res, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        return web.Response(body=raw, content_type='application/json', charset='utf-8', headers={'Cache-Control': 'no-store'})

    async def plugins_post(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        payload, verr = _plugins.validate_ctl_payload(body)
        if verr is not None or payload is None:
            return web.json_response({'ok': False, 'error': verr or '参数格式错误'}, status=400, headers={'Cache-Control': 'no-store'})
        res = await _plugins.call_plugin_ctl_async(payload, timeout=35.0)
        if res.get('ok'):
            if hasattr(client, 'sync_plugins_now'):
                client.sync_plugins_now(res.get('flags'), sync_airplay=True)
            else:
                client.events.publish('plugins', {'flags': res.get('flags', {})})
            if (payload.get('action') == 'preset' or 'airplay' in (payload.get('plugins') or {})) and not isinstance(getattr(client, 'airplay_state', None), dict):
                asyncio.create_task(client.refresh_airplay(force=True))
        raw = json.dumps(res, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        return web.Response(status=200 if res.get('ok') else 502, body=raw, content_type='application/json', charset='utf-8', headers={'Cache-Control': 'no-store'})

    async def wifi_get(request):
        cmd = (request.query.get('cmd') or 'wifi_status').strip()
        loop = asyncio.get_running_loop()
        if cmd == 'wifi_status':
            res = await loop.run_in_executor(None, net_ctl.wifi_status_sync)
        elif cmd == 'scan':
            rescan = request.query.get('rescan') != '0'
            res = await loop.run_in_executor(None, net_ctl.wifi_scan_sync, rescan)
        elif cmd == 'detail':
            ssid = request.query.get('ssid') or ''
            res = await loop.run_in_executor(None, net_ctl.wifi_detail_sync, ssid)
        else:
            return web.json_response({'ok': False, 'reason': 'unknown'}, status=400)
        return web.json_response(res, headers={'Cache-Control': 'no-store'})

    async def wifi_post(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        cmd = str(body.get('cmd') or '').strip()
        loop = asyncio.get_running_loop()
        if cmd == 'wifi_status':
            res = await loop.run_in_executor(None, net_ctl.wifi_status_sync)
        elif cmd == 'scan':
            res = await loop.run_in_executor(None, net_ctl.wifi_scan_sync, body.get('rescan') is not False)
        elif cmd in ('wifi_detail', 'detail'):
            res = await loop.run_in_executor(None, net_ctl.wifi_detail_sync, str(body.get('ssid') or ''))
        elif cmd == 'connect':
            async with _wifi_lock:
                res = await loop.run_in_executor(None, net_ctl.wifi_connect_sync, body, None)
        elif cmd == 'forget':
            async with _wifi_lock:
                res = await loop.run_in_executor(None, net_ctl.wifi_forget_sync, body)
        elif cmd == 'set_dns':
            async with _wifi_lock:
                res = await loop.run_in_executor(None, net_ctl.wifi_set_dns_sync, body)
        elif cmd == 'test_dns':
            res = await loop.run_in_executor(None, net_ctl.wifi_test_dns_sync, body)
        elif cmd == 'set_proxy':
            async with _wifi_lock:
                res = await loop.run_in_executor(None, net_ctl.wifi_set_proxy_sync, body)
        elif cmd == 'test_proxy':
            res = await loop.run_in_executor(None, net_ctl.wifi_test_proxy_sync, body)
        else:
            return web.json_response({'ok': False, 'reason': 'unknown'}, status=400)
        return web.json_response(res, headers={'Cache-Control': 'no-store'})

    async def health(_request):
        return web.json_response({'version': __version__, 'ringing': bool(client.ring), **client.health()})

    async def prewarm(_request):
        intercom_busy = bool(callable(getattr(client, '_intercom_active', None)) and client._intercom_active())
        if (
            not getattr(getattr(client, 'hub', None), 'connected', True)
            and getattr(client, 'state', '') == 'idle'
            and getattr(client, 'mic_on', True) is not False
            and not getattr(client, 'ring', None)
            and not intercom_busy
            and hasattr(client, 'ensure_connected')
            and callable(getattr(getattr(client, 'hub', None), 'connect', None))
        ):
            try:
                coro = client.ensure_connected(quiet=True)
            except TypeError:
                coro = client.ensure_connected()
            asyncio.create_task(coro)
        return web.json_response({'ok': True})

    async def power_off(_request):
        return web.json_response(await client.power_off())

    async def qrcode_js(request):
        # the settings' 管理后台 QR code uses the kiosk shell's own generator (MIT, Kazuhiko Arase)
        for f in (Path('/usr/local/share/thinksmart-kiosk/qrcode.js'), ROOT.parent / 'kiosk' / 'web' / 'qrcode.js'):
            if f.is_file():
                return _serve_ram_file(request, f, 'text/javascript', 'utf-8')
        raise web.HTTPNotFound()

    async def network(_request):
        return web.json_response({'ip': local_ip()})

    async def restart_client(request):
        if request.remote not in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            return web.json_response({'ok': False, 'error': '仅限本机调用'}, status=403)
        if client.state != 'idle' or client.ring:
            return web.json_response({'ok': False, 'error': '大屏正在对话或响铃中，请结束后再重启'}, status=409)
        asyncio.get_running_loop().call_later(0.15, os._exit, 0)
        return web.json_response({'ok': True})

    async def listening_finish(request):
        if request.remote not in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            return web.json_response({'ok': False, 'error': '仅限本机调用'}, status=403)
        finished = await client.finish_follow_up()
        return web.json_response({'ok': True, 'finished': finished})

    async def navigate_page(request):
        if not _local_origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        target_page = body.get('page', 'home')
        nav_pid = _plugins.plugin_for_nav_page(target_page)
        if nav_pid and not _plugins.is_plugin_enabled(nav_pid):
            return web.json_response({'ok': False, 'error': '该功能已在插件中心关闭'}, status=409,
                                     headers={'Cache-Control': 'no-store'})
        try:
            q_val = body.get('query')
            if q_val is not None:
                try:
                    res = client.navigate_screen(target_page, body.get('section'), body.get('city'), q_val)
                except TypeError:
                    res = client.navigate_screen(target_page, body.get('section'), body.get('city'))
            else:
                res = client.navigate_screen(target_page, body.get('section'), body.get('city'))
        except ValueError as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=400)
        return web.json_response({'ok': True, **res})

    async def internal_voice_say(request):
        if request.remote not in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            return web.json_response({'ok': False, 'error': '仅限本机调用'}, status=403)
        if request.headers.get('Origin') is not None or request.headers.get('X-TS-Internal') != '1':
            return web.json_response({'ok': False, 'error': '仅限内部服务调用'}, status=403)
        body, err = await _json_dict(request)
        if err is not None:
            return err
        if body.get('clear_cache') is True:
            return web.json_response({'ok': True, 'cleared': 0})
        if isinstance(body.get('cancel_tag'), str):
            ctag = body['cancel_tag'].strip()[:40]
            if not ctag:
                return web.json_response({'ok': False, 'error': 'cancel_tag 不能为空'}, status=400)
            cancelled = client.cancel_internal_say(ctag) if hasattr(client, 'cancel_internal_say') else 0
            return web.json_response({'ok': True, 'cancelled': cancelled})
        text = body.get('text')
        from_duck = body.get('from_duck') is True
        tag = body.get('tag').strip()[:40] if isinstance(body.get('tag'), str) else ''
        if not isinstance(text, str) or not text.strip():
            return web.json_response({'ok': False, 'error': '缺少播报文本'}, status=400)
        if hasattr(client, 'say_internal'):
            asyncio.create_task(client.say_internal(text.strip()[:240], tag=tag, from_duck=from_duck))
            return web.json_response({'ok': True, 'queued': True})
        return web.json_response({'ok': False, 'error': '语音客户端未就绪'}, status=503)

    app.router.add_get('/', index)
    app.router.add_get('/v2', index)
    app.router.add_get('/events', events)
    app.router.add_get('/api/alarms', alarms_list)
    app.router.add_post('/api/alarms/create', alarm_create)
    app.router.add_post('/api/alarms/update', alarm_update)
    app.router.add_post('/api/alarms/skip', alarm_skip)
    app.router.add_post('/api/alarms/taken', alarm_taken)
    app.router.add_post('/api/wake', action(lambda: client.wake('button')))
    app.router.add_post('/api/end', action(client.end))
    app.router.add_post('/api/listening/finish', listening_finish)
    app.router.add_post('/api/navigate', navigate_page)
    app.router.add_post('/api/voice/say', internal_voice_say)
    app.router.add_post('/api/abort', action(client.abort))
    app.router.add_post('/api/ptt/start', ptt_action(client.ptt_start))
    app.router.add_post('/api/ptt/stop', ptt_action(client.ptt_stop))
    app.router.add_post('/api/model', model)
    app.router.add_post('/api/text', text)
    app.router.add_post('/api/brightness', brightness)
    app.router.add_get('/api/display', display_state)
    app.router.add_post('/api/display', display_change)
    app.router.add_post('/api/display/preview', display_change)
    app.router.add_get('/api/rich/context', rich_context)
    app.router.add_post('/api/rich/music', rich_music_control)
    app.router.add_post('/api/screen-off', screen_off)
    app.router.add_post('/api/screensaver', screensaver_set)
    app.router.add_post('/api/screensaver/preview', screensaver_preview)
    app.router.add_post('/api/screensaver/wake', screensaver_wake)
    app.router.add_post('/api/screensaver/keep', screensaver_keep)
    app.router.add_post('/api/screensaver/hold', screensaver_hold)
    app.router.add_post('/api/volume', volume)
    app.router.add_post('/api/alarm-volume', alarm_volume)
    app.router.add_post('/api/alarm-tone', alarm_tone)
    app.router.add_post('/api/alarms/delete', alarm_delete)
    app.router.add_post('/api/alarms/snooze', alarm_snooze)
    app.router.add_post('/api/alarms/stop', alarm_stop)
    app.router.add_post('/api/alarms/missed/clear', alarm_missed_clear)
    app.router.add_post('/api/history/clear', clear_history)
    app.router.add_post('/api/bluetooth', bluetooth)
    app.router.add_get('/api/airplay', airplay_get)
    app.router.add_post('/api/airplay', airplay_post)
    app.router.add_get('/api/plugins', plugins_get)
    app.router.add_post('/api/plugins', plugins_post)
    app.router.add_get('/api/wifi', wifi_get)
    app.router.add_post('/api/wifi', wifi_post)
    settings_api.register(app, client, _local_origin_ok)   # 设置页的全部参数
    app.router.add_get('/api/health', health)
    app.router.add_post('/api/prewarm', prewarm)
    app.router.add_get('/api/network', network)
    app.router.add_get('/qrcode.js', qrcode_js)
    app.router.add_post('/api/power-off', power_off)
    app.router.add_post('/api/restart', restart_client)
    app.router.add_get('/static/v2/{name}', static_v2)
    app.router.add_get('/static/logos/{name}', static_logos)
    app.router.add_static('/static/', WEB)

    async def revalidate(request, response):
        # the kiosk keeps a disk cache; without this it goes on running the old app.js/css after
        # an update (heuristic freshness from Last-Modified). no-cache = check the ETag every load.
        if request.path.startswith('/static/'):
            response.headers['Cache-Control'] = 'no-cache'
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    async def _close_sse_streams(_app):
        for q in list(client.events.queues):
            try:
                q.put_nowait((None, None))
            except Exception:
                pass

    app.on_response_prepare.append(revalidate)
    app.on_shutdown.append(_close_sse_streams)
    return app
