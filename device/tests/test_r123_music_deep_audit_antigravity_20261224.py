from __future__ import annotations

import gzip
import importlib.util
import io
import ipaddress
import pathlib
import sys
import threading
import unittest
import urllib.error
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[2]
DEV = REPO / 'device'


def _load_mod(name: str, rel_path: str):
    path = DEV / rel_path
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _syncsafe_int(n: int) -> bytes:
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def _make_id3v24_with_huge_apic_and_uslt(apic_len: int, lyric_text: str) -> bytes:
    apic_payload = b'\x00image/jpeg\x00\x03\x00' + (b'\xFF\xD8' + b'A' * max(0, apic_len - 2))
    apic_frame = b'APIC' + _syncsafe_int(len(apic_payload)) + b'\x00\x00' + apic_payload
    uslt_payload = b'\x03eng\x00' + lyric_text.encode('utf-8')
    uslt_frame = b'USLT' + _syncsafe_int(len(uslt_payload)) + b'\x00\x00' + uslt_payload
    body = apic_frame + uslt_frame
    return b'ID3\x04\x00\x00' + _syncsafe_int(len(body)) + body


class _CountingStream(io.BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.bytes_read = 0

    def read(self, n: int = -1) -> bytes:
        chunk = super().read(n)
        self.bytes_read += len(chunk)
        return chunk


class TestBatch2NasMusicSources(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bin_dir = str(DEV / 'system/bin')
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
        cls.smb = _load_mod('ts_r123_smb', 'system/bin/thinksmart_smb_music.py')
        cls.sub = _load_mod('ts_r123_sub', 'system/bin/thinksmart_subsonic.py')
        cls.fn = _load_mod('ts_r123_fn', 'system/bin/thinksmart_fnmusic.py')

    def test_smb_admin_share_and_traversal_blocked(self):
        for bad in (
            'smb://192.168.1.5/IPC$',
            'smb://192.168.1.5/ADMIN$/music',
            'smb://192.168.1.5/print$',
            'smb://192.168.1.5/C$/Users',
            'smb://192.168.1.5/FAX$',
        ):
            self.assertIsNotNone(self.smb.validate_smb_url(bad)[1], bad)
            with self.assertRaises(self.smb.SmbError):
                self.smb._parse_smb_target(bad)
        self.assertIsNone(self.smb.validate_smb_url('smb://192.168.1.5/Music/Lossless')[1])
        with self.assertRaises(self.smb.SmbError):
            self.smb._smb_path('192.168.1.5', 'Music', '../secret')
        with self.assertRaises(self.smb.SmbError):
            self.smb._smb_path('192.168.1.5', 'Music', 'bad\x00name')

    def test_smb_disc_regex_and_starred_playlist(self):
        for name in ('CD1', 'CD 2', 'Disc_1', 'disc-02', '碟2', 'CD1_国语', 'CD2中文'):
            self.assertIsNotNone(self.smb._DISC_RE.match(name), name)
        tracks, err = self.smb.get_playlist_tracks_checked({'url': 'smb://192.168.1.5/Music'}, 'smb:starred')
        self.assertEqual(tracks, [])
        self.assertIsNone(err)

    def test_smb_streaming_id3_skips_huge_apic_payload(self):
        raw = _make_id3v24_with_huge_apic_and_uslt(2 * 1024 * 1024, '[00:01.00]Streaming test line')
        stream = _CountingStream(raw)
        text = self.smb._read_id3_lyrics(stream)
        self.assertIn('Streaming test line', text)
        # Must seek past the 2 MB APIC instead of reading it into RAM
        self.assertLess(stream.bytes_read, 8192)

        raw_small = _make_id3v24_with_huge_apic_and_uslt(64 * 1024, '[00:01.00]Line')
        stream2 = _CountingStream(raw_small)
        pic = self.smb._read_id3_picture_stream(stream2)
        self.assertIsNotNone(pic)
        data, mime = pic
        self.assertEqual(mime, 'image/jpeg')
        self.assertTrue(data.startswith(b'\xFF\xD8'))

    def test_smb_stream_response_seek_retry_and_deferred_close(self):
        calls = {'reads': 0, 'seeks': [], 'closed': False}

        class FakeFile:
            def read(self, n):
                calls['reads'] += 1
                if calls['reads'] == 1:
                    raise OSError('Not enough credits are available')
                return b'hello'

            def seek(self, pos, whence=0):
                calls['seeks'].append((pos, whence))

            def close(self):
                calls['closed'] = True

        f1 = FakeFile()
        resp = self.smb._SmbStreamResponse(f1, 5, 200, 0, 4, 'audio/mpeg')
        self.assertEqual(resp.read(16), b'hello')
        self.assertEqual(calls['seeks'], [(0, 0)])
        resp.close()
        self.assertTrue(calls['closed'])

    def test_subsonic_away_lock_bom_and_redaction(self):
        self.assertIsInstance(self.sub._AWAY_LOCK, type(threading.Lock()))
        cfg_sub = {'protocol': 'subsonic', 'url': 'http://192.168.1.2:4533', 'username': 'u'}
        cfg_fn = {'protocol': 'fnmusic', 'url': 'http://192.168.1.3:5666', 'username': 'u'}
        self.sub._note_reach(cfg_sub, 'timeout', 2.0)
        self.sub._note_reach(cfg_fn, 'timeout', 2.0)
        self.assertTrue(self.sub.is_away(cfg_sub))
        self.assertTrue(self.sub.is_away(cfg_fn))
        self.sub.clear_caches(source='subsonic')
        self.assertFalse(self.sub.is_away(cfg_sub))
        self.assertTrue(self.sub.is_away(cfg_fn))
        self.sub.clear_caches()

        # BOM stripped in LRC parsing
        parsed = self.sub._parse_lrc_lines('\ufeff[00:05.00]First line\n[00:10.00]Second')
        self.assertEqual(parsed[0]['time'], 5.0)
        self.assertEqual(parsed[0]['text'], 'First line')

        # Secret redaction
        red = self.sub._redact_err_text('GET /rest/ping?u=a&p=enc:deadbeef&t=123456&token=abc&Authorization=Bearer xyz')
        self.assertNotIn('deadbeef', red)
        self.assertNotIn('123456', red)
        self.assertNotIn('xyz', red)

    def test_fnmusic_cue_preserves_restricted_offset_and_rejects_html_stream(self):
        spec = {'path': '/a/disc.flac', 'size': 123456789}
        songs = [
            {'guid': 'g1', 'title': 'T1', 'duration': 100000, 'accessStatus': 0, 'trackNumber': 1, 'isCue': True, 'audioSpec': spec},
            {'guid': 'g2', 'title': 'Restricted', 'duration': 200000, 'accessStatus': 1, 'trackNumber': 2, 'isCue': True, 'audioSpec': spec},
            {'guid': 'g3', 'title': 'T3', 'duration': 150000, 'accessStatus': 0, 'trackNumber': 3, 'isCue': True, 'audioSpec': spec},
        ]
        cfg = {'url': 'http://192.168.1.9:5666', 'username': 'u', 'password': 'p'}
        self.fn.clear_caches()
        with mock.patch.object(self.fn, '_api', return_value={'list': songs}), \
             mock.patch.object(self.fn, '_resolve_image_duration', return_value=450.0):
            # g3 must start at 100 + 200 = 300s (not 100s!), and g2 must be omitted
            rng3 = self.fn.get_cue_range(cfg, 'g3', album_id='alb1')
            self.assertIsNotNone(rng3)
            self.assertAlmostEqual(rng3['start'], 300.0, places=2)
            self.assertAlmostEqual(rng3['duration'], 150.0, places=2)
            self.assertIsNone(self.fn.get_cue_range(cfg, 'g2', album_id='alb1'))

        # HTML error page in open_stream must be rejected
        class FakeResp:
            status = 200
            headers = {'Content-Type': 'text/html; charset=utf-8'}
            def read(self, n=-1):
                return b'<html>login</html>'
            def close(self):
                pass

        with mock.patch.object(self.fn, '_get_token', return_value='tok'), \
             mock.patch.object(self.fn, '_open_checked', return_value=FakeResp()):
            with self.assertRaises(RuntimeError):
                self.fn.open_stream(cfg, 'g1')


class TestBatch1CoreMusicService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bin_dir = str(DEV / 'system/bin')
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
        cls.qq = None
        if importlib.util.find_spec('aiohttp') is not None:
            cls.qq = _load_mod('ts_r123_qqmusic', 'qqmusic/thinksmart-qqmusic.py')

    def test_ssrf_public_unicast_and_noncanonical_ip(self):
        if self.qq is None:
            self.skipTest('aiohttp not installed in local python')
        fn = self.qq._is_public_unicast_ip
        self.assertTrue(fn(ipaddress.ip_address('1.1.1.1')))
        self.assertTrue(fn(ipaddress.ip_address('2606:4700:4700::1111')))
        for bad_ip in (
            '127.0.0.1',
            '10.0.0.1',
            '192.168.1.1',
            '169.254.169.254',
            '224.0.0.1',
            'ff02::1',
            '64:ff9b::10.0.0.1',
            '64:ff9b:1::1',
            '::ffff:127.0.0.1',
            '::1',
        ):
            self.assertFalse(fn(ipaddress.ip_address(bad_ip)), bad_ip)

        self.assertEqual(self.qq._resolve_global_ips('fe80::1%eth0'), ())
        self.assertEqual(self.qq._resolve_global_ips('0177.0.0.1'), ())
        self.assertEqual(self.qq._resolve_global_ips('2130706433'), ())
        self.assertFalse(self.qq._has_only_global_ips('0177.0.0.1'))

    def test_gunzip_bounded_multimember_and_bomb(self):
        if self.qq is None:
            self.skipTest('aiohttp not installed in local python')
        part1 = gzip.compress(b'hello ')
        part2 = gzip.compress(b'world')
        self.assertEqual(self.qq._gunzip_bounded(part1 + part2, 64), b'hello world')
        bomb = gzip.compress(b'A' * 50000)
        with self.assertRaises(urllib.error.URLError):
            self.qq._gunzip_bounded(bomb, 1024)

    def test_extract_ep_num_ordering_and_positional_chinese(self):
        if self.qq is None:
            self.skipTest('aiohttp not installed in local python')
        self.assertEqual(self.qq._extract_ep_num('01-02 第15回 三顾茅庐'), 15)
        self.assertEqual(self.qq._extract_ep_num('三国演义 第一零五集'), 105)
        self.assertEqual(self.qq._extract_ep_num('评书 第23回'), 23)

    def test_engine_aec_decoupling_sleep_guards_and_systemd(self):
        src = (DEV / 'qqmusic/thinksmart-qqmusic.py').read_text(encoding='utf-8')
        self.assertIn('self._aec_io_lock = threading.Lock()', src)
        self.assertIn('def _aec_send_block(', src)
        self.assertIn('def _vol_sync_loop(', src)
        self.assertIn("'graph_p_skey'", src)
        self.assertIn('def _next_sleep_restore_at(', src)
        self.assertIn('self._prefetch_timer', src)
        self.assertIn("if not _plg_on('sleep')", src)
        self.assertIn('nas_cover_limit', src)

        unit = (DEV / 'configs/systemd-system/thinksmart-qqmusic.service').read_text(encoding='utf-8')
        self.assertIn('TasksMax=64', unit)
        for directive in (
            'ProtectKernelLogs=yes',
            'ProtectClock=yes',
            'ProtectHostname=yes',
            'RestrictSUIDSGID=yes',
            'LockPersonality=yes',
            'RestrictRealtime=yes',
            'CapabilityBoundingSet=',
        ):
            self.assertIn(directive, unit)


class TestBatch3VoiceClientMuseHomeAdmin(unittest.TestCase):
    def test_app_release_speaker_frees_the_speaker_first(self):
        app_src = (DEV / 'xiaozhi-client/thinksmart_client/app.py').read_text(encoding='utf-8')
        self.assertIn("await self._hold_speaker(self.alarm_volume, owner='preview')", app_src)
        self.assertIn("asyncio.create_task(self._release_speaker(owner='preview'))", app_src)
        rel_start = app_src.index('async def _release_speaker(')
        rel_body = app_src[rel_start:rel_start + 900]
        # else a release cut short leaves the volume keys and the music waiting for the next ring
        self.assertLess(rel_body.index('self.held_volume = self.held_volume, None'), rel_body.index('await mcp.set_volume(volume)'))
        self.assertLess(rel_body.index('await mcp.set_volume(volume)'), rel_body.index('_ring_state_path().unlink()'))

    def test_play_music_voice_tool_fixes(self):
        src = (DEV / 'xiaozhi-hub/main/xiaozhi-server/plugins_func/functions/play_music.py').read_text(encoding='utf-8')
        self.assertIn('"night"', src)
        self.assertIn('"until"', src)
        self.assertIn('res.get("ok")', src)
        self.assertIn('mode_only', src)
        self.assertLess(src.index('if q_clean in ctrl_map:'), src.index('if timer:'))

    def test_muse_hook_and_home_proxy_and_admin_fixes(self):
        muse_src = (DEV / 'xiaozhi-client/thinksmart_client/muse_hook_handlers.py').read_text(encoding='utf-8')
        self.assertIn('sleep_message', muse_src)
        self.assertIn('an_val is True', muse_src)
        self.assertIn('_int_strict', muse_src)

        home_src = (DEV / 'home/thinksmart-home.py').read_text(encoding='utf-8')
        self.assertIn("if st.get('disabled') is True:", home_src)
        self.assertIn('math.isfinite', home_src)
        self.assertIn("_ts_plugins.is_plugin_enabled('qqmusic')", home_src)
        self.assertIn("_ts_plugins.is_plugin_enabled('sleep')", home_src)

        admin_src = (DEV / 'admin/thinksmart-admin.py').read_text(encoding='utf-8')
        self.assertIn('self.space_lock', admin_src)
        self.assertIn('inflight_bytes', admin_src)
        self.assertIn('cleanup_partials, 0)', admin_src)

        vista_css = (DEV / 'home/web/vista.css').read_text(encoding='utf-8')
        spec_css = (DEV / 'home/web/spectrum.css').read_text(encoding='utf-8')
        self.assertNotIn('.m-lyric { color: var(--vs-2) !important;', vista_css)
        self.assertIn('.sp-go.quiet', vista_css)
        self.assertIn('.sp-try.stop', vista_css)
        self.assertIn('.sp-go.quiet', spec_css)
        self.assertIn('.sp-try.stop', spec_css)

        admin_html = (DEV / 'admin/web/index.html').read_text(encoding='utf-8')
        self.assertIn("q.xhr.abort()", admin_html)
        self.assertIn("$('qqBindInp').type = 'password'", admin_html)


class TestBatch4TouchscreenUiAndOverlay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (DEV / 'qqmusic/web/index.html').read_text(encoding='utf-8')
        cls.ko = (DEV / 'qqmusic/web/kiosk_overlay.js').read_text(encoding='utf-8')

    def test_p0_touchscreen_search_controls_pointer_handling(self):
        self.assertIn('onclick="if(!event.detail)kbdClear()"', self.html)
        self.assertIn('onclick="if(!event.detail)toggleTouchKbd()"', self.html)
        self.assertIn('onclick="if(!event.detail)doSearch()"', self.html)
        self.assertIn('onclick="if(!event.detail)replaceAndSearch(this.dataset.q)"', self.html)
        self.assertIn("const KEEP_SEL = '#btnToggleKbd, #btnSearchGo, #searchClearBtn, .sug-row, #searchSourceChips .chip';", self.html)
        self.assertIn("if (t.id === 'btnToggleKbd') { toggleTouchKbd(); return; }", self.html)
        self.assertIn("if (tap.el.classList.contains('sug-row')) replaceAndSearch(tap.el.dataset.q);", self.html)

    def test_p1_p2_opt_music_ui_contracts(self):
        self.assertIn('const seekHold = seekDragging || seekPumping || seekInFlight || pendingSeekSec !== null || monoNow() < seekOptimisticUntil;', self.html)
        ds_start = self.html.index('async function drainSeekQueue()')
        ds_body = self.html[ds_start:ds_start + 1200]
        self.assertLess(ds_body.index('seekPumping = false;'), ds_body.index('await pollStatus(true);'))

        self.assertIn('let mutInFlight = 0;', self.html)
        self.assertIn('if (!force && mutInFlight > 0) return;', self.html)
        self.assertIn('function beginCtrlOp(', self.html)
        self.assertGreaterEqual(self.html.count('closeTouchKbd();'), 5)
        self.assertIn("if (!String(k).includes(':')) plTracksCache.delete(k);", self.html)
        self.assertIn("_qqEtagCache.delete('localLibrary');", self.html)
        self.assertIn('html.tskb-open #searchSongs, html.tskb-open #singerGrid { padding-bottom: var(--tskb-height, 316px); }', self.html)

        self.assertIn('esc(a.year)', self.html)
        self.assertIn('function safeQrImg(', self.html)
        self.assertIn("const qrSrc = safeQrImg(res.qr_img || '');", self.html)

        self.assertIn("let lastProgKey = '';", self.html)
        self.assertIn('if (seq !== volReqSeq) return;', self.html)
        self.assertIn('function clearListRetryTimers()', self.html)
        self.assertIn("setListEmpty(document.getElementById('radioEpList'), '');", self.html)
        self.assertIn("let subActiveAlbumNameBySrc = { subsonic: '', fnmusic: '', smb: '' };", self.html)
        self.assertIn("if (!res || res.ok === false) throw new Error((res && res.error) || 'search failed');", self.html)
        self.assertIn('.song-row.playing .row-title', self.html)
        self.assertIn('#radioChips .chip.active', self.html)
        self.assertNotIn('.song-row.playing .row-name', self.html)
        self.assertNotIn('void el.offsetWidth', self.html)
        self.assertIn('clamp(480px, 42vw, 720px)', self.html)
        self.assertIn('repeat(auto-fill, minmax(280px, 1fr))', self.html)

    def test_kiosk_overlay_plugin_enforcement(self):
        self.assertGreaterEqual(self.ko.count('window.__tsPlugins && window.__tsPlugins.qqmusic === false'), 5)
        self.assertIn('clearTimeout(pendingOpenTimer);', self.ko)


if __name__ == '__main__':
    unittest.main()
