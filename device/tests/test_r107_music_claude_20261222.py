#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-22 Claude（r107）：音乐模块深度检查补上的漏洞。

连不上和「没有」分开说
- QQ 音乐没回应时，搜索、榜单、歌单以前都答「没有歌」，还把这个空结果存起来；现在照实说原因，也不存；
- 歌放不出来时说得出为什么：断网、登录过期、可能要会员、文件不在了；只是断网就在同一首上多试几次，不再连跳五首；
- 主页的卡片、频谱主题、弹出的卡片、后台、小智和 Muse 都看得到这个原因。

放歌
- 听一次电台，「随机播放」「单曲循环」以前就永久变成列表循环，现在电台放完回到原来的模式；
- 随机播放：每首都轮到了才重复，「上一首」退回刚才那首；
- 歌单最多读 1000 首（以前 160），本机和 U 盘最多列 2000 首（以前 500）；
- 备用音源的视频要歌名对得上、时长差不多，不再拿同一个歌手的另一首顶替。

小智
- 「我喜欢你」是一首歌，不是「我喜欢」歌单；自己的歌单说名字就能放；
- 「三国演义评书第十二回」放标题写着第 12 回的那一集，节目单里没有就说最近的是哪一集；
- 断网时说「随便放点歌」就放机器里存的歌；
- 「从头播放」「快进一分钟」「放第三首」「继续讲故事」说的是正在放的东西，以前会拿这几个字去搜歌，换成别的歌；
- 「继续听西游记」「三国演义第三回」去故事电台，光说「西游记」还是歌。

全部用假数据：不连网、不出声、不碰在跑的服务。
"""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from unittest import mock

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
DEV = HERE.parent
IN_REPO = (DEV / 'qqmusic' / 'thinksmart-qqmusic.py').is_file()
CLIENT = (DEV / 'xiaozhi-client') if IN_REPO else Path('/opt/thinksmart/client/current')
PATHS = {
    'music': ('/usr/local/bin/thinksmart-qqmusic.py', 'qqmusic/thinksmart-qqmusic.py'),
    'page': ('/usr/local/share/thinksmart-qqmusic/index.html', 'qqmusic/web/index.html'),
    'home': ('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py'),
    'card': ('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html'),
    'spectrum': ('/usr/local/share/thinksmart-home/spectrum.js', 'home/web/spectrum.js'),
    'buddy': ('/usr/local/share/thinksmart-home/buddy.js', 'home/web/buddy.js'),
    'gallery': ('/usr/local/share/thinksmart-home/gallery.js', 'home/web/gallery.js'),
    'overlay': ('/usr/local/share/thinksmart-monitor/home_overlay.js', 'monitor/web/home_overlay.js'),
    'admin': ('/usr/local/bin/thinksmart-admin.py', 'admin/thinksmart-admin.py'),
    'hub': ('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/plugins_func/functions/play_music.py', 'xiaozhi-hub/main/xiaozhi-server/plugins_func/functions/play_music.py'),
    'muse': ('/etc/musegadget/commands.d/thinksmart.device.music.json', 'configs/etc/musegadget/commands.d/thinksmart.device.music.json'),
    'muse_hook': ('/usr/local/bin/thinksmart-muse-hook', 'system/bin/thinksmart-muse-hook'),
}
for _p in (str(HERE), str(DEV / 'system' / 'bin') if IN_REPO else '/usr/local/bin', str(CLIENT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_r101_photo_frame_claude_20261222 import fn, run_js  # noqa: E402

try:
    from aiohttp.test_utils import TestClient, TestServer
except Exception:       # pragma: no cover
    TestClient = TestServer = None


def path_of(key):
    live, repo = PATHS[key]
    return DEV / repo if IN_REPO else Path(live)


def text_of(key):
    return path_of(key).read_text('utf-8')


_CFG = tempfile.TemporaryDirectory()


def load(key, name, env=None):
    with mock.patch.dict(os.environ, env or {}):
        spec = importlib.util.spec_from_file_location(name, str(path_of(key)))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


qq = load('music', 'ts_qqmusic_r107', {'QQMUSIC_CFG_DIR': _CFG.name})
REAL_SLEEP = time.sleep


class Resp:
    status = 200
    headers = {}

    def __init__(self, obj):
        self.b = obj if isinstance(obj, bytes) else json.dumps(obj).encode()

    def read(self, *_a):
        b, self.b = self.b, b''
        return b

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def raw_song(i, title=None):
    return {'mid': f'm{i:05d}', 'name': title or f'歌{i}', 'title': title or f'歌{i}', 'interval': 200, 'singer': [{'name': '甲'}], 'album': {'mid': 'a', 'name': '集'}}


def song(i, **kw):
    return {'mid': f'm{i}', 'title': f'歌{i}', 'artist': '甲', 'duration': 200, 'url': '', **kw}


class FakeQQ:
    """Answers like QQ does, or not at all (down = an exception to raise)."""

    def __init__(self, fav=3, lists=None, search=None, chart=2):
        self.fav = [raw_song(i) for i in range(fav)]
        self.lists = lists or {}
        self.found = search if search is not None else [raw_song(900, '找到的歌')]
        self.chart = [raw_song(700 + i) for i in range(chart)]
        self.down = None
        self.down_for = ()
        self.code = 0
        self.asked = []

    def __call__(self, req, timeout=5, **_kw):
        url = req if isinstance(req, str) else req.full_url
        body = json.loads(req.data) if not isinstance(req, str) and req.data else {}
        what = ('created' if 'fcg_user_created_diss' in url else 'list' if 'fcg_ucc_getcdinfo' in url else 'smartbox' if 'search_for_qq_cp' in url
                else 'chart' if 'req_1' in body else 'search' if 'DoSearch' in str(body) else 'fav' if 'uniform_get_Dissinfo' in str(body) else 'other')
        self.asked.append((what, body, url))
        if self.down is not None and (not self.down_for or what in self.down_for):
            raise self.down
        if what == 'created':
            return Resp({'code': 0, 'data': {'disslist': [{'tid': k, 'diss_name': n, 'song_cnt': len(s)} for k, (n, s) in self.lists.items()]}})
        if what == 'list':
            p = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            songs = self.lists[p['disstid']][1]
            a = int(p.get('song_begin', 0))
            return Resp({'code': 0, 'cdlist': [{'songlist': songs[a:a + int(p.get('song_num', 10**6))]}]})
        if what == 'fav':
            p = body['req']['param']
            a = int(p.get('song_begin', 0))
            return Resp({'code': 0, 'req': {'code': self.code, 'data': {'dirinfo': {'songnum': len(self.fav), 'id': 5}, 'songlist': self.fav[a:a + int(p.get('song_num', 10**6))]}}})
        if what == 'chart':
            return Resp({'code': 0, 'req_1': {'code': self.code, 'data': {'songInfoList': self.chart}}})
        if what == 'smartbox':
            return Resp({'code': self.code, 'data': {'song': {'list': []}}})
        return Resp({'code': 0, 'req': {'code': self.code, 'data': {'body': {'song': {'list': self.found}}, 'meta': {'sum': len(self.found)}}}})


GONE = urllib.error.URLError('Network is unreachable')


class Base(unittest.TestCase):
    """Every test starts with an empty configuration of its own and a network that refuses everything."""

    CFG = {'uin': '10001', 'qm_keyst': 'demo-key', 'cookies_str': '', 'quality_level': 'lossless', 'play_mode': 'loop'}

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        d = Path(self.td.name)
        self.net = FakeQQ()
        for name, val in (('CONFIG_PATH', d / 'config.json'), ('SESSION_PATH', d / 'session.json'), ('RADIO_PROG_PATH', d / 'radio.json'),
                          ('_CFG_CACHE', None), ('_CFG_SIG', None), ('_DIR201_CACHE', None), ('LOCAL_DIRS', [d / 'music']),
                          ('_USER_PLS_CACHE', {'key': None, 'ts': 0.0, 'ttl': 180.0, 'val': None})):
            self.patch(qq, name, val)
        # the same object under both names: the code then keeps its caches, as with the real network
        self.patch(qq, '_safe_urlopen', self.net)
        self.patch(qq, '_ORIG_SAFE_URLOPEN', self.net)
        self.patch(qq, '_refresh_musickey_from_cookies', lambda *_a, **_k: False)
        self.patch(qq, 'resolve_hires_fallback', lambda *_a, **_k: None)
        (d / 'music').mkdir()
        self.music = d / 'music'
        for c in (qq._SEARCH_CACHE, qq._SEARCH_HAS_MORE, qq._RADIO_CH_CACHE):
            c.clear()
        qq.save_config(dict(self.CFG))

    def patch(self, obj, name, val):
        p = mock.patch.object(obj, name, val)
        p.start()
        self.addCleanup(p.stop)

    def engine(self, songs=None, **kw):
        e = qq.QQMusicEngine()
        self.addCleanup(lambda: e._defer_save_timer and e._defer_save_timer.cancel())
        self.started = []
        e._start_decoder = lambda gen, track, sec: self.started.append((track.get('title'), sec))
        e._start_current_track = lambda *_a, **_k: None         # it looks up an address in a thread of its own
        e._prefetch_next_track = lambda gen: None
        e._send_aec_flush = lambda: None
        if songs:
            e.queue, e.index, e.playing = [dict(s) for s in songs], 0, True
        for k, v in kw.items():
            setattr(e, k, v)
        return e

    def settle(self, want=1):
        for _ in range(200):
            if len(self.started) >= want:
                return
            REAL_SLEEP(0.01)


# ------------------------------------------------------------------------------------------------ away is not empty
class AwayIsNotEmpty(Base):
    def ask(self, f, *a, **k):
        return qq._qq_checked(f, *a, **k)

    def test_search(self):
        got, why = self.ask(qq.qq_search, '晴天')
        self.assertEqual(([t['title'] for t in got], why), (['找到的歌'], ''))
        self.net.found = []
        self.assertEqual(self.ask(qq.qq_search, '没有这首'), ([], ''), '问到了、确实没有')
        self.net.down, self.net.down_for = GONE, ('smartbox',)
        self.assertEqual(self.ask(qq.qq_search, '也没有这首'), ([], ''), '只是备用的搜索没回应')
        self.net.down_for = ()
        for exc in (GONE, TimeoutError('timed out'), ConnectionResetError()):
            self.net.down = exc
            self.assertEqual(self.ask(qq.qq_search, '断网时搜'), ([], qq._QQ_AWAY_TEXT))
        self.net.down = None
        self.net.found = [raw_song(1)]
        self.assertEqual(len(self.ask(qq.qq_search, '断网时搜')[0]), 1, '断网时的空结果不能存下来')

    def test_a_login_key_that_is_too_old_and_a_qq_that_wants_a_check(self):
        # 2001 comes in both cases (seen on the real service on 2026-12-22); only the first one is about the login
        asked, renewed, says = [], [], {}

        def answer(req, timeout=5):
            url = req.full_url
            who = 'other' if 'shc.y.qq.com' in url else 'login' if req.get_header('Cookie') else 'no login'
            asked.append(who)
            code, songs = says[who]
            if who == 'other':
                return Resp({'code': code, 'data': {'song': {'list': songs}}})
            return Resp({'code': 0, 'req': {'code': code, 'data': {'body': {'song': {'list': songs}}, 'meta': {'sum': len(songs)}}}})
        self.patch(qq, '_safe_urlopen', answer)
        self.patch(qq, '_refresh_musickey_from_cookies', lambda *_a: renewed.append(1) or True)
        one, none = [raw_song(1)], []

        def search(word, **answers):
            asked.clear(), renewed.clear(), says.clear()
            says.update({k.replace('_', ' '): v for k, v in answers.items()})
            got, why = self.ask(qq.qq_search, word)
            return len(got), why, list(asked), len(renewed)
        self.assertEqual(search('甲', login=(2001, none), no_login=(0, one)), (1, '', ['login', 'no login'], 1), '凭证旧了：搜得到，顺手续上')
        self.assertEqual(search('乙', login=(2001, none), no_login=(2001, none), other=(0, one)), (1, '', ['login', 'no login', 'other'], 0),
                         'QQ 要安全验证：换凭证没有用')
        self.assertEqual(search('丙', login=(2001, none), no_login=(2001, none), other=(0, none)), (0, '', ['login', 'no login', 'other'], 0),
                         '备用的搜索说没有，就是没有这首歌')
        self.assertEqual(search('丁', login=(2001, none), no_login=(2001, none), other=(500, none))[:2], (0, qq._QQ_ODD_TEXT))
        self.assertEqual(search('戊', login=(0, one)), (1, '', ['login'], 0))

    def test_answers_that_make_no_sense(self):
        self.net.code, self.net.found = 2000, []
        self.assertEqual(self.ask(qq.qq_search, '甲'), ([], qq._QQ_ODD_TEXT))
        self.net.chart = []
        self.assertEqual(self.ask(qq.qq_toplist, 26), ([], qq._QQ_ODD_TEXT), '榜单不会是空的')
        self.net.down = urllib.error.HTTPError('https://u.y.qq.com/', 502, 'x', {}, None)
        self.assertEqual(self.ask(qq.qq_toplist, 26)[1], qq._QQ_ODD_TEXT, '连上了，只是对方出错')

    def test_lists(self):
        self.assertEqual(self.ask(qq.qq_playlist_tracks, 'dir_201')[1], '')
        qq._DIR201_CACHE = None
        self.net.down = GONE
        self.assertEqual(self.ask(qq.qq_playlist_tracks, 'dir_201'), ([], qq._QQ_AWAY_TEXT))
        self.assertEqual(self.ask(qq.qq_playlist_tracks, '123'), ([], qq._QQ_AWAY_TEXT))
        self.assertEqual(self.ask(qq.qq_user_playlists), ([], qq._QQ_AWAY_TEXT))

    def test_the_reason_belongs_to_one_question(self):
        self.net.down = GONE

        def outer():
            self.assertEqual(self.ask(qq.qq_search, '里面')[1], qq._QQ_AWAY_TEXT)
            return 'x'
        self.assertEqual(self.ask(outer), ('x', ''))
        seen = []
        t = threading.Thread(target=lambda: seen.append(getattr(qq._QQ_ERR_TLS, 'text', '')))
        qq._note_qq_error(GONE)
        t.start()
        t.join()
        qq._note_qq_ok()
        self.assertEqual(seen, [''])


class LongPlaylists(Base):
    def test_both_kinds_are_read_page_by_page(self):
        self.net.fav = [raw_song(i) for i in range(620)]
        self.net.lists = {'77': ('长歌单', [raw_song(i) for i in range(1300)])}
        got = qq.qq_playlist_tracks('dir_201')
        self.assertEqual((len(got), got[-1]['mid']), (620, 'm00619'))
        self.assertEqual([a[1]['req']['param']['song_begin'] for a in self.net.asked if a[0] == 'fav'], [0, 500])
        got = qq.qq_playlist_tracks('77')
        self.assertEqual((len(got), got[-1]['mid']), (qq._PL_LIMIT, 'm00999'), '最多 1000 首')
        self.assertEqual(len(qq.qq_playlist_tracks('77', limit=30)), 30)

    def test_a_page_that_fails_does_not_empty_the_list(self):
        page = [raw_song(i) for i in range(500)]
        self.assertEqual(len(qq._rest_of_playlist(page, 1000, mock.Mock(side_effect=GONE))), 500)
        self.assertEqual(len(qq._rest_of_playlist(page, 1000, lambda n: page)), 500, '对方不理会页码时不能重复')
        self.assertEqual(len(qq._rest_of_playlist(page, 1000, lambda n: [])), 500)
        fetch = mock.Mock()
        self.assertEqual(len(qq._rest_of_playlist(page[:499], 1000, fetch)), 499)
        fetch.assert_not_called()

    def test_half_an_answer(self):
        self.net.lists = {'77': ('自己的', [raw_song(1)]), '78': ('另一张', [raw_song(2)])}
        self.assertEqual([p['name'] for p in qq.qq_user_playlists()], ['❤️ 我喜欢', '🎵 自己的', '🎵 另一张'])
        self.net.down, self.net.down_for = GONE, ('created',)
        got, why = qq._qq_checked(qq.qq_user_playlists, force=True)
        self.assertEqual((len(got), why), (3, ''), '只回来一半时，用上次完整的那份')
        self.assertEqual(len(qq._known_playlists()), 3)
        qq._USER_PLS_CACHE.update(key=None, val=None)
        got, why = qq._qq_checked(qq.qq_user_playlists, force=True)
        self.assertEqual((len(got), why), (1, qq._QQ_AWAY_TEXT))
        self.assertLess(qq._USER_PLS_CACHE['ttl'], 60, '半份的结果很快重新问')

    def test_known_lists_belong_to_the_account(self):
        qq.qq_user_playlists()
        self.assertEqual(len(qq._known_playlists()), 1)
        qq.save_config({**self.CFG, 'uin': '10002'})
        self.assertEqual(qq._known_playlists(), [])


class HttpAnswers(Base):
    HOST = {'Host': '127.0.0.1:8091'}

    def run_app(self, body):
        if TestClient is None:
            self.skipTest('no aiohttp')

        async def quiet(*_a, **_k):
            return
        e = self.engine()

        async def go():
            with mock.patch.object(qq, 'engine', e), mock.patch.object(qq, 'watch_xiaozhi_events', quiet), \
                    mock.patch.object(qq, 'login_watcher', quiet), mock.patch.object(qq, '_prewarm_live_radio_hosts', lambda: None):
                async with TestClient(TestServer(qq.make_app())) as c:
                    async def ask(method, path, data=None, **hdrs):
                        async with c.request(method, path, json=data, headers={**self.HOST, **hdrs}) as r:
                            return r.status, (json.loads(await r.read() or b'null')), r.headers
                    await body(ask, e)
        asyncio.run(go())

    def test_search(self):
        async def body(ask, _e):
            st, j, _ = await ask('POST', '/api/music/search', {'query': '甲', 'source': 'qq'})
            self.assertEqual((st, len(j['tracks'])), (200, 1))
            self.net.down = GONE
            st, j, _ = await ask('POST', '/api/music/search', {'query': '乙', 'source': 'qq'})
            self.assertEqual((st, j['ok'], j['error']), (502, False, qq._QQ_AWAY_TEXT))
            (self.music / '丙.mp3').write_bytes(b'x')
            st, j, _ = await ask('POST', '/api/music/search', {'query': '丙', 'source': 'all'})
            self.assertEqual((st, [t['title'] for t in j['tracks']], j['away']), (200, ['丙'], ['QQ 音乐']))
            self.net.down = None
            self.net.found = []
            st, j, _ = await ask('POST', '/api/music/search', {'query': '丁', 'source': 'qq'})
            self.assertEqual((st, j['ok'], j['tracks']), (200, True, []), '问到了、没有这首')
        self.run_app(body)

    def test_chart(self):
        async def body(ask, _e):
            self.net.down = GONE
            st, j, _ = await ask('GET', '/api/music/toplist?id=62')
            self.assertEqual((st, j['error'], bool(j['toplists'])), (502, qq._QQ_AWAY_TEXT, True))
            self.net.down = None
            st, j, hdr = await ask('GET', '/api/music/toplist?id=62')
            self.assertEqual((st, len(j['tracks'])), (200, 2), '上一次没连上不能记住')
            self.net.down = GONE
            st, j, _ = await ask('GET', '/api/music/toplist?id=62&refresh=1')
            self.assertEqual((st, len(j['tracks'])), (200, 2), '有旧榜单就先给旧的')
            self.net.down = None
            self.net.chart = [raw_song(700), raw_song(790), raw_song(701)]
            st, j, new = await ask('GET', '/api/music/toplist?id=62&refresh=1')
            self.assertEqual([t['mid'] for t in j['tracks']], ['m00700', 'm00790', 'm00701'])
            self.net.chart = [raw_song(700), raw_song(791), raw_song(701)]
            st, j, newer = await ask('GET', '/api/music/toplist?id=62&refresh=1')
            self.assertEqual(j['tracks'][1]['mid'], 'm00791', '头尾一样、中间换了歌也算新的')
            self.assertEqual(len({hdr['ETag'], new['ETag'], newer['ETag']}), 3)
        self.run_app(body)

    def test_playlists(self):
        self.net.lists = {'77': ('长歌单', [raw_song(i) for i in range(1200)])}

        async def body(ask, _e):
            st, j, _ = await ask('GET', '/api/music/playlists?nas=0')
            self.assertEqual((st, len(j['playlists']), 'qq_error' in j, 'usb_max' in j), (200, 2, False, False))
            st, j, _ = await ask('POST', '/api/music/playlist/tracks', {'id': '77'})
            self.assertEqual((st, len(j['tracks']), j['max']), (200, 1000, 1000))
            st, j, _ = await ask('POST', '/api/music/playlist/tracks', {'id': 'dir_201'})
            self.assertEqual((st, len(j['tracks']), 'max' in j), (200, 3, False))
            self.net.down = GONE
            qq._DIR201_CACHE = None
            st, j, _ = await ask('POST', '/api/music/playlist/tracks', {'id': 'dir_201'})
            self.assertEqual((st, j['ok'], j['error']), (502, False, qq._QQ_AWAY_TEXT))
            qq._USER_PLS_CACHE.update(key=None, val=None)
            st, j, _ = await ask('GET', '/api/music/playlists?nas=0&refresh=1')
            self.assertEqual((st, j['playlists'], j['qq_error']), (200, [], qq._QQ_AWAY_TEXT))
            with mock.patch.object(qq, '_LOCAL_LIST_MAX', 2):
                for n in range(3):
                    (self.music / f'{n}.mp3').write_bytes(b'x%d' % n)
                st, j, _ = await ask('GET', '/api/music/playlists?qq=0&nas=0&refresh=1')
            self.assertEqual((len(j['usb_tracks']), j['usb_max']), (2, 2))
        self.run_app(body)

    def test_status_says_why_and_forgets_the_skipped_song(self):
        async def body(ask, e):
            e.queue, e.index, e.playing, e.paused = [song(1), song(2)], 1, True, True
            _, plain, tag0 = await ask('GET', '/api/music/status')
            self.assertNotIn('problem', plain['track'])
            e._play_problem = ('qq:m2', '原因', False)
            e._skipped = (time.monotonic(), '歌1', '放不了')
            _, j, tag1 = await ask('GET', '/api/music/status')
            self.assertEqual((j['track']['problem'], j['skipped']['title'], j['skipped']['text']), ('原因', '歌1', '放不了'))
            self.assertNotEqual(tag0['ETag'], tag1['ETag'])
            e._skipped = (time.monotonic() - 13, '歌1', '放不了')
            _, j, tag2 = await ask('GET', '/api/music/status')
            self.assertNotIn('skipped', j, '过了十几秒再打开页面，不能还说刚才跳过了一首')
            self.assertNotEqual(tag1['ETag'], tag2['ETag'])
            _, j, _ = await ask('GET', '/api/music/status?lite=1')
            self.assertEqual(j['track']['problem'], '原因')
        self.run_app(body)


# ------------------------------------------------------------------------------------------------ playing
class ModeAndOrder(Base):
    def test_a_station_only_borrows_the_mode(self):
        e = self.engine()
        e.set_play_mode('shuffle')
        self.assertTrue(e.play_radio('cnr_yyzs')['ok'])
        self.assertEqual((e.play_mode, qq.load_config()['play_mode']), ('loop', 'shuffle'), '电台不能改掉用户选的模式')
        self.assertTrue(e.play_radio('xm_2629')['ok'])
        e.play_tracks([song(1), song(2), song(3)], 0)
        self.assertEqual(e.play_mode, 'shuffle')

    def test_the_mode_chosen_during_a_station_wins(self):
        e = self.engine()
        e.set_play_mode('shuffle')
        e.play_radio('cnr_yyzs')
        e.set_play_mode('single')
        e.play_tracks([song(1), song(2)], 0)
        self.assertEqual((e.play_mode, qq.load_config()['play_mode']), ('single', 'single'))

    def test_after_a_restart(self):
        e = self.engine()
        e.set_play_mode('shuffle')
        e.play_radio('cnr_yyzs')
        e.save_session()
        again = self.engine()
        self.assertEqual((again.queue[0]['radio_id'], again.play_mode), ('cnr_yyzs', 'loop'))
        again.play_tracks([song(1), song(2)], 0)
        self.assertEqual(again.play_mode, 'shuffle')

    def test_every_song_has_its_turn(self):
        for n in (2, 3, 8, 12):
            e = self.engine([song(i) for i in range(n)], play_mode='shuffle', index=1)
            way = [e.index]
            for _ in range(4 * (n - 1)):
                self.assertTrue(e.control('next')['ok'])
                way.append(e.index)
            for a in range(0, len(way) - 1, n - 1):         # the last song of a round is the first of the next one
                self.assertEqual(sorted(way[a:a + n]), list(range(n)), '一轮里每首一次')
            for a, s in enumerate(way):
                self.assertNotIn(s, way[a + 1:a + 1 + n // 3], '刚听过的不能马上又来')

    def test_back_the_way_it_came(self):
        e = self.engine([song(i) for i in range(6)], play_mode='shuffle')
        way = [e.index]
        for _ in range(3):
            e.control('next')
            way.append(e.index)
        for want in (way[2], way[1], way[0]):
            e.control('prev')
            self.assertEqual(e.index, want)
        e.control('next')
        self.assertEqual(e.index, way[1])
        e.control('jump', index=(set(range(6)) - set(way)).pop())
        picked = e.index
        e.control('prev')
        self.assertEqual(e.index, way[1])
        e.control('next')
        self.assertEqual(e.index, picked)
        first = self.engine([song(i) for i in range(4)], play_mode='shuffle')
        first.control('prev')
        self.assertNotEqual(first.index, 0)
        first.control('next')
        self.assertEqual(first.index, 0, '一开始就按上一首，再按下一首要回得来')

    def test_songs_whose_file_is_out_keep_their_turn(self):
        usb = {'is_local': True, 'url': '/mnt/usb/a.mp3', 'mid': ''}
        e = self.engine([song(0), song(1, **usb), song(2), song(3)], play_mode='shuffle')
        with mock.patch.object(qq, '_usb_mounted', lambda: False):
            seen = {e.index}
            for _ in range(2):
                e.control('next')
                seen.add(e.index)
        self.assertEqual(seen, {0, 2, 3})
        with mock.patch.object(qq, '_usb_mounted', lambda: True):
            e.control('next')
        self.assertEqual(e.index, 1, 'U 盘插回来了，还没放过的那首接着轮')

    def test_the_song_made_ready_is_the_one_that_follows(self):
        e = self.engine([song(i) for i in range(9)], play_mode='shuffle')
        for _ in range(8):
            ahead = e._shuffle_next_locked(move=False)
            e.control('next')
            self.assertEqual(e.index, ahead)
        self.assertEqual(e._shuffle_next_locked(move=False), -1, '新的一轮还没排好')

    def test_the_queue_was_changed_under_it(self):
        e = self.engine([song(i) for i in range(5)], play_mode='shuffle')
        e.control('next')
        e.queue, e.index = e.queue[:3], 2
        e.control('next')
        self.assertIn(e.index, (0, 1))
        e.index = 7
        self.assertIn(e._shuffle_next_locked([0, 1, 2]), (0, 1, 2))


class NetworkAway(Base):
    def rig(self, songs, **kw):
        e = self.engine(songs, **kw)
        del e._start_current_track
        self.waits = []

        def nap(s):
            self.waits.append(s)
        p = mock.patch.object(qq.time, 'sleep', nap)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(setattr, e, '_shutting_down', True)
        return e

    def test_the_same_song_is_tried_again_and_then_it_says_why(self):
        self.net.down = GONE
        e = self.rig([song(i) for i in range(6)], index=2, elapsed_base=33.0)
        said = []
        real = e._start_current_track
        e._start_current_track = lambda *a: (said.append(e.status(lite=True)['track'].get('problem')), real(*a))
        e._start_current_track(33.0, e._gen)
        self.assertEqual((e.index, e.paused, self.started), (2, True, []), '不能一路跳过去')
        self.assertEqual([w for w in self.waits if w in e._AWAY_WAITS], [1.5, 3.0, 6.0, 10.0])
        self.assertEqual(said, [None] + [qq._QQ_AWAY_TEXT] * 4, '正在再试的时候就说')
        for lite in (True, False):
            st = e.status(lite=lite)
            self.assertEqual((st['track']['problem'], round(st['elapsed'])), (qq._QQ_AWAY_TEXT, 33), '停在原来的位置')
        self.net.down = None
        e._start_current_track = lambda *_a: None
        e.control('resume')
        self.assertNotIn('problem', e.status(lite=True)['track'], '重新按播放就先不提了')

    def test_the_network_comes_back(self):
        self.net.down = GONE
        e = self.rig([song(1), song(2)], elapsed_base=12.0)

        def after_two(req, timeout=5, **kw):
            if len([w for w in self.waits if w in e._AWAY_WAITS]) < 2:
                raise GONE
            names = json.loads(req.data)['req_0']['param']['filename']
            return Resp({'code': 0, 'req_0': {'data': {'sip': ['https://dl.stream.qqmusic.qq.com/'], 'midurlinfo': [{'purl': n + '?x=1', 'filename': n} for n in names]}}})
        with mock.patch.object(qq, '_safe_urlopen', after_two), mock.patch.object(qq, '_ORIG_SAFE_URLOPEN', after_two):
            e._start_current_track(12.0, e._gen)
            self.settle()
        self.assertEqual((self.started, e.paused), ([('歌1', 12.0)], False), '接着原来的位置放')

    def test_one_song_without_an_address_is_skipped_and_named(self):
        with mock.patch.object(qq, 'resolve_qq_vkey', lambda mid, *_a, **_k: {'url': 'https://x/' + mid} if mid == 'm2' else None), \
                mock.patch.object(qq, 'login_health', lambda: {'state': 'ok'}):
            e = self.rig([song(1), song(2)])
            e._start_current_track(0.0, e._gen)
            self.settle()
        self.assertEqual((e.index, self.started), (1, [('歌2', 0.0)]))
        skipped = e.status(lite=False)['skipped']
        self.assertEqual((skipped['title'], skipped['text']), ('歌1', '这首歌放不了，可能要会员或已下架'))
        self.assertNotIn('problem', e.status()['track'], '不是现在这首的事')

    def test_login_expired(self):
        with mock.patch.object(qq, 'resolve_qq_vkey', lambda *_a, **_k: None), mock.patch.object(qq, 'login_health', lambda: {'state': 'expired'}):
            e = self.rig([song(1)])
            e._start_current_track(0.0, e._gen)
        self.assertEqual((e.paused, e.status()['track']['problem']), (True, 'QQ 音乐登录过期了，重新扫码后再试'))

    def test_nothing_came_from_the_address(self):
        for online, live, text, only in ((True, False, '说明', True), (False, False, qq._QQ_AWAY_TEXT, False), (True, True, '说明', False), (False, True, qq._NET_AWAY_TEXT, False)):
            e = self.engine([song(1, **({'is_live': True, 'radio_id': 'cnr_yyzs'} if live else {}))])
            with mock.patch.object(qq, '_qq_online', lambda online=online: online):
                e._note_no_sound(e._gen, e.queue[0], '说明')
            self.assertEqual(e._play_problem[1:], (text, only))
        e._play_problem = None
        e._note_play_problem(e._gen - 1, e.queue[0], '迟到的', True)
        self.assertIsNone(e._play_problem, '已经换歌了')

    def test_sound_clears_the_note(self):
        src = text_of('music')
        at = src.index('if not got_any:\n                    got_any = True')
        self.assertIn('self._play_problem = None', src[at:at + 420])

    def test_files(self):
        gone = {'is_local': True, 'mid': '', 'duration': 0}
        e = self.engine([song(1, url='/mnt/usb/a.mp3', **gone), song(2, url=str(self.music / 'b.mp3'), **gone)])
        with mock.patch.object(qq, '_usb_mounted', lambda: False):
            for lite in (True, False):
                t = e.status(lite=lite)['track']
                self.assertEqual((t['missing'], t['problem']), (True, 'U盘已拔出 · 插回 U 盘或换一首'))
            e.index = 1
            self.assertEqual(e.status()['track']['problem'], '这个文件已经不在了 · 换一首', '本机删掉的歌不能说成 U 盘拔了')
            (self.music / 'b.mp3').write_bytes(b'x')
            self.assertNotIn('problem', e.status()['track'])


# ------------------------------------------------------------------------------------------------ stations
class Episodes(Base):
    EPS = [{'mid': f'e{n}', 'title': f'三国演义 第{n}回', 'artist': '甲', 'duration': 1700, 'url': 'https://x/' + str(n)} for n in (3, 7, 12, 40, 343)]

    def test_numbers(self):
        for title, want in (('第12期 春天', 12), ('第 十二 回', 12), ('第343回', 343), ('第一百零八集', 108)):
            self.assertEqual(qq._extract_ep_num(title), want, title)

    def test_find(self):
        f = qq._find_episode
        self.assertEqual(f(self.EPS, 12), (2, ''), '标题写着第 12 回的，不是第 12 个')
        self.assertEqual(f(self.EPS, 1), (0, ''))
        self.assertEqual(f(self.EPS, 13), (None, '现在的节目单里没有第 13 集，最近的是第 12 集'))
        plain = [{'title': t} for t in ('小红帽', '三只小猪', '丑小鸭')]
        self.assertEqual((f(plain, 2), f(plain, 9)), ((1, ''), (None, '一共只有 3 集')))

    def play(self, e, *a, **k):
        with mock.patch.object(qq, 'resolve_radio_channel_tracks', lambda *_a, **_k: [dict(x, radio_id='ct_sanguo', _ep_idx=i) for i, x in enumerate(self.EPS)]):
            return e.play_radio('ct_sanguo', *a, **k)

    def test_play(self):
        e = self.engine()
        r = self.play(e, episode=12)
        self.assertEqual((r['ok'], e.index), (True, 2))
        self.assertTrue(r['message'].startswith('正在播放第 12 集'), r['message'])
        r = self.play(e, episode=99)
        self.assertFalse(r['ok'])
        self.assertIn('最近的是第 40 集', r['error'])
        self.assertEqual(self.play(e, track_index=4)['radio']['index'], 4, '页面上点第几个就是第几个')

    def test_a_saved_episode_that_is_gone(self):
        e = self.engine()
        e._radio_prog['ct_sanguo'] = {'mid': 'old', 'title': '没有了的一集', 'idx': 3, 'sec': 800.0, 'dur': 1700, 'updated': 1}
        r = self.play(e)
        self.assertEqual((e.index, e.elapsed_base), (3, 0.0), '换成别的一集就从头放，不能从半截开始')
        e = self.engine()
        e._radio_prog['ct_sanguo'] = {'mid': 'e40', 'title': 'x', 'idx': 0, 'sec': 800.0, 'dur': 1700, 'updated': 1}
        r = self.play(e)
        self.assertEqual((e.index, r['radio']['sec']), (3, 800.0))
        self.assertIn('第 40 集', r['message'])

    def test_a_list_read_by_half_is_not_kept_for_long(self):
        st = qq.RADIO_BY_ID['ct_sanguo']
        full = [raw_song(i, f'三国演义 第{i}回 袁阔成评书') for i in range(1, 9)]
        for s in full:
            s['interval'] = 1700
        self.net.found = full
        whole = qq.resolve_radio_channel_tracks(st)
        self.assertTrue(whole)
        self.net.down = GONE
        qq._SEARCH_CACHE.clear()
        got, why = qq._qq_checked(qq.resolve_radio_channel_tracks, st, force_refresh=True)
        self.assertEqual((len(got), why), (len(whole), ''), '以前读到过，就用以前的')
        self.assertGreater(time.monotonic() - qq._RADIO_CH_CACHE['ct_sanguo'][0], 1700, '一分钟后就再问')
        qq._RADIO_CH_CACHE.clear()
        self.assertEqual(qq._qq_checked(qq.resolve_radio_channel_tracks, st, force_refresh=True), ([], qq._QQ_AWAY_TEXT))
        e = self.engine()
        self.assertEqual(e.play_radio('ct_sanguo'), {'ok': False, 'error': qq._QQ_AWAY_TEXT})
        self.assertEqual(e.radio_episodes_public('ct_sanguo'), {'ok': False, 'error': qq._QQ_AWAY_TEXT})


# ------------------------------------------------------------------------------------------------ 小智
class SpokenRequests(Base):
    LISTS = [('dir_201', '❤️ 我喜欢'), ('11', '🎵 KPOP'), ('12', '🎵 好听'), ('13', '🎵 纯音乐'), ('14', '🎵 英语听力 A'), ('15', '🎵 放松')]

    def rig(self, known=True):
        lists = [{'id': k, 'name': n, 'count': 2} for k, n in self.LISTS]
        self.patch(qq, 'qq_user_playlists', lambda force=False: list(lists))
        self.patch(qq, '_known_playlists', lambda: list(lists) if known else [])
        self.patch(qq, 'qq_playlist_tracks', lambda pid, limit=1000: [song(1, title='L:' + pid)])
        self.patch(qq, 'qq_search', lambda s, limit=20, page=1: [song(1, title='S:' + str(s))])
        self.patch(qq, 'qq_toplist', lambda i, limit=35: [song(1, title=f'T:{i}')])
        e = self.engine()
        e.play_tracks = lambda tr, i=0, **k: {'ok': True, 'title': tr[0]['title']}
        e.play_radio = lambda rid, **k: {'ok': True, 'title': f'R:{rid}:{k.get("episode") or ""}'}
        return lambda said: (lambda r: r.get('title') or r.get('error'))(e.play_query(said))

    def test_words(self):
        say = self.rig()
        for said, want in {
            '播放我喜欢的歌': 'L:dir_201', '我喜欢': 'L:dir_201', '播放我的收藏': 'L:dir_201', '播放红心歌单': 'L:dir_201', '播放我的歌单': 'L:dir_201',
            '随机播放我喜欢的音乐': 'L:dir_201', '播放我喜欢你': 'S:我喜欢你', '播放我喜欢上你时的内心活动': 'S:我喜欢上你时的内心活动',
            '播放kpop': 'L:11', '播放KPOP歌单': 'L:11', '放纯音乐': 'L:13', '播放英语歌单': 'L:14', '放松': 'L:15',
            '播放周杰伦的歌单': 'S:周杰伦', '晴天': 'S:晴天', '播放热歌榜': 'T:26', '随便放点歌': 'T:26', '来点音乐': 'T:26',
            '播放三国演义评书第十二回': 'R:ct_sanguo:12',
        }.items():
            self.assertEqual(say(said), want, said)

    def test_a_list_nobody_has_read_yet(self):
        say = self.rig(known=False)
        self.assertEqual(say('播放KPOP歌单'), 'L:11', '说了「歌单」就去问一次')
        self.assertEqual(say('播放kpop'), 'S:kpop')

    def test_not_logged_in(self):
        say = self.rig()
        qq.save_config({**self.CFG, 'uin': '', 'qm_keyst': ''})
        self.assertIn('还没有登录 QQ 音乐', say('播放我喜欢的歌'))

    def test_without_the_internet(self):
        self.net.down = GONE
        e = self.engine()
        self.assertEqual(e.play_query('播放晴天')['error'], qq._QQ_AWAY_TEXT + '。大屏上存的歌里也没有「晴天」')
        self.assertEqual(e.play_query('播放我喜欢的歌')['error'], qq._QQ_AWAY_TEXT)
        self.assertEqual(e.play_query('随便放点歌')['error'], qq._QQ_AWAY_TEXT)
        for n in ('甲 - 晴天', '乙 - 雨天'):
            (self.music / f'{n}.mp3').write_bytes(n.encode())
        r = e.play_query('随便放点歌')
        self.assertTrue(r['ok'], '机器里存着歌，就放存着的')
        self.assertEqual({t['title'] for t in e.queue}, {'晴天', '雨天'})
        self.assertTrue(e.play_query('播放晴天')['ok'])
        self.assertEqual([t['title'] for t in e.queue], ['晴天'])


class AboutWhatPlays(Base):
    """Words about the song that is playing are not the name of a song."""

    def test_what_is_meant(self):
        for words, want in (
            ('从头播放 从头放 从头开始放 把这首歌从头放一遍 重新播放这首歌 再放一遍 再来一遍 这个故事从头讲 重播 请帮我从头播放。', ('control', 'restart')),
            ('继续 继续播放 接着放', ('control', 'resume')), ('下一首 换首歌 下一集', ('control', 'next')), ('上一首 上一集', ('control', 'prev')),
            ('暂停', ('control', 'pause')), ('快进 快进一点', ('control', 'forward')), ('快退', ('control', 'rewind')),
            ('第五集 放第5集 从第五集开始放', ('number', ('集', 5))), ('放第三首 播放第三首歌', ('number', ('首', 3))), ('第一百零八回', ('number', ('回', 108))),
            ('继续讲故事 接着给孩子讲故事 继续放上次的故事', ('go_on', '故事')), ('继续听相声', ('go_on', '相声')), ('继续听书', ('go_on', '书')),
        ):
            for said in words.split():
                self.assertEqual(qq._said_about_playback(said), want, said)
        for song_name in ('从头再来', '重新开始', '从头开始', '下一首歌叫晴天', '继续播放晴天', '第七感', '第一次爱的人', '第一首情歌', '再来一首', '换一首周杰伦的歌', '快进人生', '这首歌', '晴天', ''):
            self.assertIsNone(qq._said_about_playback(song_name), song_name)

    def test_from_the_beginning(self):
        e = self.engine([song(1), song(2)], index=1, elapsed_base=120.0)
        r = e.play_query('从头播放')
        self.assertEqual((r['ok'], r['message'], e.index, e.elapsed_base, e.playing), (True, '从头播放《歌2》', 1, 0.0, True))
        self.assertNotIn('search', [a[0] for a in self.net.asked], '不许拿这几个字去搜歌')
        e.paused, e.elapsed_base = True, 50.0
        self.assertTrue(e.control('restart')['ok'])
        self.assertEqual((e.paused, e.elapsed_base), (False, 0.0), '暂停着也从头放起来')
        e = self.engine([song(1, is_live=True, radio_id='cnr_zgzs')])
        self.assertEqual(e.control('restart'), {'ok': False, 'error': '直播电台不能从头放'})
        self.assertEqual(self.engine(queue=[]).control('restart'), {'ok': False, 'error': '现在没有在放的歌'})

    def test_forward_and_back(self):
        e = self.engine([song(1, duration=400)], elapsed_base=100.0)
        for action, seconds, want, words in (
            ('forward', None, 110.0, '已跳到 1 分 50 秒'), ('rewind', None, 100.0, '已退回到 1 分 40 秒'), ('forward', 80, 180.0, '已跳到 3 分钟'),
            ('rewind', '60', 120.0, '已退回到 2 分钟'), ('rewind', -20, 100.0, '已退回到 1 分 40 秒'), ('seek', 200, 200.0, '已跳到 3 分 20 秒'),
            ('forward', True, 210.0, '已跳到 3 分 30 秒'), ('forward', float('nan'), 220.0, '已跳到 3 分 40 秒'), ('rewind', 999, 0.0, '已退回到开头'),
            ('seek', 9999, 399.0, '已跳到 6 分 39 秒'), ('seek', 0, 0.0, '已跳到开头'),
        ):
            r = e.control(action, seconds=seconds)
            self.assertEqual((r['ok'], e.elapsed_base, r['message']), (True, want, words), (action, seconds))
        self.assertEqual(e.control('seek'), {'ok': False, 'error': '没说跳到第几秒'})
        e.paused = True
        self.assertEqual(e.control('forward')['message'], '已跳到 10 秒，现在是暂停的')
        e.playing = e.paused = False
        self.assertFalse(e.control('forward')['ok'], '没在放就不动')
        self.assertIn('直播', self.engine([song(1, is_live=True)]).control('forward')['error'])

    def test_which_one(self):
        e = self.engine([song(1), song(2), song(3)])
        r = e.play_query('放第三首')
        self.assertEqual((e.index, r['message']), (2, '正在播放甲的《歌3》'))
        self.assertEqual(e.play_query('放第九首'), {'ok': False, 'error': '现在的列表里只有 3 首'})
        e = self.engine([song(i, title=f'西游记 第{i:02d}集') for i in (4, 5, 6)])
        self.assertTrue(e.play_query('放第六集')['ok'])
        self.assertEqual(e.index, 2, '一个文件夹里编了号的故事')
        e = self.engine([dict(x, radio_id='ct_sanguo') for x in Episodes.EPS])
        asked = []
        e.play_radio = lambda sid, **k: asked.append((sid, k)) or {'ok': True}
        e.play_query('放第十二集')
        self.assertEqual(asked, [('ct_sanguo', {'episode': 12})])

    def test_next_and_go_on(self):
        e = self.engine([song(1), song(2)])
        self.assertEqual((e.play_query('下一首')['message'], e.index), ('正在播放甲的《歌2》', 1))
        self.assertEqual((e.play_query('暂停')['message'], e.paused), ('已暂停', True))
        self.assertEqual((e.play_query('继续播放')['ok'], e.paused), (True, False))
        self.assertEqual(self.engine(queue=[]).play_query('下一首'), {'ok': False, 'error': '播放列表为空'})
        asked = []
        e.play_radio = lambda sid, **k: asked.append(sid) or {'ok': True}
        e._radio_prog = {k: {'mid': 'x', 'title': 'x', 'idx': 0, 'sec': 9.0, 'dur': 99, 'updated': at}
                         for k, at in (('kids_xiyou', 5), ('kids_oxford', 9), ('kids_why', 3), ('ct_guodegang', 4), ('ct_sanguo', 8))}
        for said in ('继续讲故事', '继续听英语', '接着听相声', '继续听评书', '继续听书'):
            e.play_query(said)
        self.assertEqual(asked, ['kids_xiyou', 'kids_oxford', 'ct_guodegang', 'ct_sanguo', 'kids_oxford'], '最近听过的那一个')
        e._radio_prog = {}
        e.play_query('继续讲故事')
        self.assertEqual(asked[-1], 'kids_kaishu', '没听过就从常听的开始')

    def test_a_typed_search_stays_a_search(self):
        e = self.engine([song(1), song(2)])
        e.play_query('下一首', source='qq')
        e.play_query('播放《下一首》')
        self.assertEqual([a[0] for a in self.net.asked if a[0] == 'search'], ['search', 'search'])

    def test_a_book_by_its_bare_name(self):
        e = self.engine()
        asked = []
        e.play_radio = lambda sid, **k: asked.append((sid, k['episode'], k['restart'])) or {'ok': True}
        for said, want in (('继续听西游记', ('kids_xiyou', None, False)), ('三国演义第三回', ('ct_sanguo', 3, False)), ('从头播放三国演义', ('ct_sanguo', None, True)),
                           ('从第五集开始播放西游记', ('kids_xiyou', 5, False)), ('水浒传从头开始放', ('ct_shuihu', None, True)), ('继续听三国', ('ct_sanguo', None, False)),
                           ('继续讲西游记的故事', ('kids_xiyou', None, False)), ('接着听隋唐演义', ('ct_shantianfang', None, False))):
            asked.clear()
            e.play_query(said)
            self.assertEqual(asked, [want], said)
        for said, word in (('播放西游记', '西游记'), ('继续播放晴天', '晴天'), ('从头播放晴天', '晴天'), ('接着放孙燕姿的歌', '孙燕姿')):
            asked.clear()
            with mock.patch.object(qq, 'qq_search', return_value=[]) as looked:
                e.play_query(said)
            self.assertEqual(asked, [], said)
            self.assertTrue(looked.call_args_list and looked.call_args_list[0].args[0].startswith(word), (said, looked.call_args_list))

    def test_the_assistants_know_the_words(self):
        new = {'restart', 'forward', 'rewind', 'seek'}
        b, m = load_client('bridge'), load_client('muse_hook_handlers')
        tool = next(t for t in b.MUSIC_TOOLS if t['name'] == 'self.music.control')
        self.assertLessEqual(new, set(tool['inputSchema']['properties']['action']['enum']))
        self.assertLessEqual(new, m._VALID_MUSIC_CONTROLS)
        self.assertLessEqual(m._VALID_MUSIC_CONTROLS, set(tool['inputSchema']['properties']['action']['enum']), 'Muse 会的，工具都要认')
        sent = []
        with mock.patch.object(b, '_call_qqmusic_api', lambda path, body: sent.append((path, body)) or '{"ok": true}'):
            for args in ({'action': 'forward', 'seconds': 60}, {'action': 'forward'}, {'action': 'next', 'seconds': 5}, {'action': 'seek', 'seconds': 0}):
                asyncio.run(b.dispatch_ecosystem_tool('self.music.control', args))
        self.assertEqual(sent, [('/api/music/control', x) for x in ({'action': 'forward', 'seconds': 60}, {'action': 'forward'}, {'action': 'next'}, {'action': 'seek', 'seconds': 0})])
        spec = json.loads(text_of('muse'))
        for a in m._VALID_MUSIC_ACTIONS:
            self.assertIn(a, spec['description'])
            self.assertIn(a, spec['required']['action']['description'])
        self.assertIn('seconds', spec['optional'])
        self.assertIn('"cancel", "seconds"):', text_of('muse_hook'))
        hub = text_of('hub')
        for w in ('"从头播放": "restart"', '"快进": "forward"', '"快退": "rewind"'):
            self.assertIn(w, hub)


# ------------------------------------------------------------------------------------------------ songs on the device
class LocalSearch(Base):
    def files(self, *names):
        for n in names:
            p = self.music / n
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(n.encode())

    def found(self, q, limit=50):
        return [Path(t['url']).relative_to(self.music.resolve()).as_posix() for t in qq.search_local(q, limit)]

    def test_words_in_any_order(self):
        self.files('甲 - 晴天.mp3', '甲/七里香.mp3', '甲/0 晴天（现场）.mp3', '乙 - 遇见.mp3', '儿歌/小星星.mp3')
        for said in ('甲 晴天', '晴天 甲', '甲的晴天'):
            self.assertEqual(set(self.found(said)), {'甲 - 晴天.mp3', '甲/0 晴天（现场）.mp3'}, said)
        self.assertEqual(self.found('晴天')[0], '甲 - 晴天.mp3', '歌名正好的在最前')
        self.assertEqual(set(self.found('甲')), {'甲 - 晴天.mp3', '甲/七里香.mp3', '甲/0 晴天（现场）.mp3'})
        self.assertEqual(self.found('没有的歌'), [])
        self.assertTrue(all('_rank' not in t for t in qq.search_local('晴天')))

    def test_the_last_resort_does_not_dilute_real_hits(self):
        self.files('甲 - 我的.mp3', '我的天空.mp3', '天空.mp3', '我.mp3')
        self.assertEqual(self.found('我的天空'), ['我的天空.mp3'])

    def test_circled_numbers_and_order(self):
        self.files('①.mp3', '².mp3', '10.mp3', '2.mp3', '第1集①.mp3')
        got = self.found('')
        self.assertEqual(len(got), 5)
        self.assertLess(got.index('2.mp3'), got.index('10.mp3'))
        admin = load('admin', 'ts_admin_r107')
        self.assertEqual(sorted(['10.mp3', '2.mp3', '①.mp3'], key=admin._natural_key)[:2], ['2.mp3', '10.mp3'])

    def test_more_than_five_hundred(self):
        self.files(*[f'{i}.mp3' for i in range(620)])
        self.assertEqual(len(qq.search_local('', qq._LOCAL_LIST_MAX)), 620)


class BackupSource(Base):
    """The same song, or none at all."""

    def setUp(self):
        super().setUp()
        self.real = REAL_FALLBACK

    def ask(self, videos, **hints):
        search = {'data': {'result': [{'bvid': f'BV1ab411c7m{chr(65 + i)}', 'title': t, 'duration': d} for i, (t, d) in enumerate(videos)]}}
        asked = []

        def opened(req, timeout=4):
            u = req if isinstance(req, str) else req.full_url
            asked.append(u)
            if 'search/type' in u:
                return Resp(search)
            if 'web-interface/view' in u:
                return Resp({'data': {'cid': 5, 'duration': 230}})
            return Resp({'data': {'dash': {'duration': 230, 'audio': [{'bandwidth': 192000, 'baseUrl': 'https://upos-sz-mirror.bilivideo.com/a.m4s'}]}}})
        with mock.patch.object(qq.urllib.request, 'build_opener', return_value=mock.Mock(open=opened)), \
                mock.patch.object(qq, '_has_only_global_ips', return_value=True), mock.patch.object(qq, '_is_safe_stream_url', return_value=True):
            got = self.real('甲 晴天', **{'title_hint': '晴天', 'artist_hint': '甲', 'duration_hint': 230, **hints})
        bv = [re.search(r'bvid=(\w+)', u).group(1)[-1] for u in asked if 'web-interface/view' in u]
        return got, bv

    def test_right_song(self):
        got, bv = self.ask([('甲 七里香 无损', '3:50'), ('甲《晴 天》官方', '3:52')])
        self.assertEqual(bv, ['B'])
        self.assertEqual((got['quality'], got['source']), ('AAC 192k', '备用音源·B站'), '不能自称 Hi-Res')
        self.assertEqual(self.ask([('晴天 伴奏', '3:50'), ('乙翻唱 晴天', '3:50'), ('晴天 完整版', '3:49')])[1], ['C'])

    def test_wrong_song(self):
        self.assertIsNone(self.ask([('甲 七里香', '3:50'), ('甲 新歌', '3:51')])[0], '同一个歌手的另一首不行')
        self.assertIsNone(self.ask([('甲 晴天', '5:10')])[0], '时长差太多')
        self.assertIsNone(self.ask([('晴天', '3:50')], duration_hint=0)[0], '不知道时长时要对得上歌手')
        self.assertIsNotNone(self.ask([('甲 晴天 Live', '3:50')], duration_hint=0)[0])


REAL_FALLBACK = qq.resolve_hires_fallback


# ------------------------------------------------------------------------------------------------ what others show
class WhatOthersShow(unittest.TestCase):
    def test_home_service(self):
        home = load('home', 'ts_home_r107')
        pub = lambda **t: home._music_public({'paused': True, 'track': {'title': 'a', **t}})['track']  # noqa: E731
        self.assertEqual(pub()['problem'], '')
        self.assertEqual(pub(problem='连不上 QQ 音乐，请检查大屏的网络')['problem'], '连不上 QQ 音乐，请检查大屏的网络')
        long = '连不上 http://192.168.1.20:4533，请确认 NAS 开着、地址没有变'
        self.assertEqual(pub(problem=long, is_subsonic=True, source='客厅NAS')['problem'], '连不上「客厅NAS」，这首歌放不了')
        self.assertLessEqual(len(pub(problem='长' * 200)['problem']), 60)

    def test_card_lines(self):
        src = text_of('card')
        got = run_js(self, fn(src, 'problemLines') + """
globalThis.out = ['连不上 QQ 音乐，请检查大屏的网络', 'U盘已拔出 · 插回 U 盘或换一首', '说不清'].map(problemLines);""")
        self.assertEqual(got, [['连不上 QQ 音乐', '请检查大屏的网络'], ['U盘已拔出', '插回 U 盘或换一首'], ['说不清', '点播放键再试一次']])

    def test_card(self):
        src = text_of('card')
        stub = """
const DOM = {}; const $ = id => (DOM[id] = DOM[id] || { textContent: '', className: '', style: {}, classList: { remove() {}, contains: () => false } });
const setText = (e, t) => { e.textContent = t; }, replay = () => {}, ambMeta = () => null, fitLyric = () => {}, liveMusicSec = () => 0, lyricIdxAtSec = () => -1;
let homeLyrics = [], lastLrcText = '', mBase = null, st = { music: null };
"""
        got = run_js(self, stub + fn(src, 'problemLines') + fn(src, 'paintHomeLyric') + """
const show = music => { st.music = music; paintHomeLyric(); return [$('mLyric').textContent, $('mLyric2').textContent]; };
globalThis.out = [show({ paused: true, track: { title: 'a', problem: '连不上 QQ 音乐，请检查大屏的网络' } }), show({ playing: true, track: { title: 'a', problem: '连不上 QQ 音乐，请检查大屏的网络' } }),
  show({ paused: true, track: { title: 'a' } }), show({ playing: true, track: { title: 'a', is_live: true } })];""")
        self.assertEqual(got[0], ['连不上 QQ 音乐', '请检查大屏的网络'])
        self.assertEqual(got[1], ['连不上 QQ 音乐', '正在自己再试'])
        self.assertEqual(got[2][0], '轻触卡片打开播放页')
        self.assertIn('可喊“你好小智”随时换台', got[3][1])

    def test_other_places(self):
        self.assertIn("t.problem || (t.missing ? 'U盘已拔出' : t.artist || '')", text_of('overlay'))
        spectrum = text_of('spectrum')
        self.assertIn('t.problem ? problemLines(t.problem)', spectrum)
        self.assertIn("lyric(one('.l-word span'), trouble || now,", spectrum, '歌词一刷新，原因就被盖掉')
        self.assertIn('first = trouble ||', spectrum)
        for key in ('buddy', 'gallery'):
            self.assertIn("artist = t.problem ? problemLines(t.problem)[0] : t.artist || ''", text_of(key))
        self.assertIn('!t.missing && !t.problem && !m.ambient', text_of('buddy'), '没有声音时球球不能跟着跳')
        for key in ('music', 'page', 'card'):
            self.assertNotIn('可喊“小智”', text_of(key), '唤醒词是「你好小智」')

    def test_xiaozhi_can_say_it(self):
        b = load_client('bridge')
        with mock.patch.object(b, '_open_local_bytes', lambda *_a, **_k: json.dumps({'paused': True, 'track': {'title': '晴天', 'artist': '甲', 'problem': '连不上 QQ 音乐，请检查大屏的网络'}}).encode()):
            self.assertEqual(json.loads(b._call_music_fav_or_status('status'))['message'], '已暂停：甲的《晴天》。连不上 QQ 音乐，请检查大屏的网络')
        with mock.patch.object(b, '_open_local_bytes', lambda *_a, **_k: json.dumps({'playing': True, 'track': {'title': '晴天', 'artist': '甲'}}).encode()):
            self.assertEqual(json.loads(b._call_music_fav_or_status('status'))['message'], '正在播放：甲的《晴天》')


def load_client(name):
    name = f'thinksmart_client.{name}'
    if name in sys.modules:
        return sys.modules[name]
    import importlib
    return importlib.import_module(name)


# ------------------------------------------------------------------------------------------------ the playback page
class Page(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = text_of('page')
        m = re.search(r'^const errText = .*?(?=^function fmtTime)', cls.src, re.S | re.M)
        assert m, 'errText … retryList'
        cls.helpers = m.group(0)

    STUB = """
globalThis.clearTimeout = globalThis.clearTimeout || (() => {});
const timers = []; let now = 1000;
const setTimeout_ = globalThis.setTimeout;
const later = (f, ms) => timers.push([f, ms]);
const DOM = {}; const $ = id => (DOM[id] = DOM[id] || { id, textContent: '', innerHTML: '', style: {}, classList: { add() {}, remove() {}, toggle() {} }, querySelectorAll: () => [], querySelector: () => null, scrollTop: 0 });
const document = { getElementById: $, querySelectorAll: () => [], body: { classList: { remove() {}, add() {}, contains: () => false } } };
const esc = s => String(s).replace(/</g, '&lt;'), cleanName = s => s, monoNow = () => now;
let active = true; const isPageActive = () => active;
const setListEmpty = (el, h) => { el.innerHTML = h; };
const huds = []; const favHud = (t, on, ms) => huds.push(t);
const tick = async () => { const run = timers.splice(0); for (const [f] of run) await f(); };
"""

    def js(self, names, tail, extra=''):
        body = '\n'.join(fn(self.src, n) for n in names)
        body = (self.helpers + body).replace('setTimeout(', 'later(')
        return run_js(self, self.STUB + extra + body + tail)

    def test_reason_or_a_plain_word(self):
        got = self.js([], """
globalThis.out = [errText(new Error('连不上 QQ 音乐，请检查大屏的网络'), 'x'), errText(new Error('HTTP 502'), 'x'), errText(new Error('signal is aborted without reason'), 'x'), errText(null, 'x')];""")
        self.assertEqual(got, ['连不上 QQ 音乐，请检查大屏的网络', 'x', 'x', 'x'])

    LISTS = """
let answers = []; const calls = [];
const api = async (p, b) => { calls.push(b ? b.id : p); const a = answers.shift(); if (a instanceof Error) throw a; return a; };
const apiCached = async (k, p) => { calls.push(p); const a = answers.shift(); if (a instanceof Error) throw a; return { data: a }; };
const tracksSig = ts => ts.map(t => t.mid).join(), drawn = [];
const renderSongRows = (ts, box) => { drawn.push(ts.length); $(box).innerHTML = ts.length + ' rows'; };
const plTracksCache = new Map(), topTracksCache = new Map(), toplistMeta = {};
let myPlaylists = [{ id: '7', name: '长歌单', count: 1300 }], mySubsonicPlaylists = [], myPlaylistSongs = [], selectedPlId = '', plReqSeq = 0, toplistTracks = [];
let selectedTopId = 26, topReqSeq = 0, topLoading = false;
const updateMineBackBtn = () => {}, three = [{ mid: 'a' }, { mid: 'b' }, { mid: 'c' }], gone = new Error('连不上 QQ 音乐，请检查大屏的网络');
"""

    def test_a_playlist_is_loaded_again_by_itself(self):
        got = self.js(['selectMyPlaylist'], """
(async () => {
  const r = {}, box = () => $('myPlaylistSongsBox').innerHTML;
  answers = [gone, new Error('HTTP 500'), { ok: true, tracks: three, max: 1000 }];
  await selectMyPlaylist('7', '', null); r.first = box(); r.wait = timers.map(t => t[1]);
  await tick(); r.second = box();
  active = false; await tick(); r.hidden = calls.length; active = true;
  await tick(); r.third = box(); r.sub = $('curPlSub').textContent; r.left = timers.length; r.calls = calls.length;
  answers = [gone, { ok: true, tracks: three }];
  await selectMyPlaylist('8', '', null);
  await selectMyPlaylist('9', '', null); await tick(); r.other = calls.slice(-2);      // another list was opened: the first is not asked for again
  globalThis.out = r;
})();""", self.LISTS)
        self.assertIn('连不上 QQ 音乐，请检查大屏的网络<br>稍后会自己再试', got['first'])
        self.assertEqual(got['wait'], [10000])
        self.assertIn('歌单加载失败', got['second'])
        self.assertEqual((got['hidden'], got['calls'], got['left']), (2, 3, 0), '页面没在前面时不去问')
        self.assertEqual((got['third'], got['sub']), ('3 rows', '前 3 首（共 1300 首）'))
        self.assertEqual(got['other'], ['8', '9'])

    def test_a_chart_too(self):
        got = self.js(['loadToplist'], """
(async () => {
  const r = {}, box = () => $('toplistSongs').innerHTML;
  answers = [gone, { ok: true, tracks: three, toplists: [] }];
  await loadToplist(62, null); r.first = box(); r.loading = topLoading;
  await tick(); r.second = box(); r.left = timers.length;
  globalThis.out = r;
})();""", self.LISTS)
        self.assertIn('连不上 QQ 音乐', got['first'])
        self.assertEqual((got['loading'], got['second'], got['left']), (False, '3 rows', 0))

    def test_while_nothing_plays(self):
        """The status answers 304 then: what had failed must be tried again all the same."""
        got = self.js(['retryWhileIdle'], """
let mineRetryAfter = 0, qrRetryAfter = 0, favRetryMid = '', favRetryAfter = 0, state = {}; const did = [];
const updateAccountUi = () => did.push('acc'), syncFav = () => did.push('fav');
retryWhileIdle(); const none = did.length;
mineRetryAfter = 5000; retryWhileIdle(); const early = did.length;
now = 5000; retryWhileIdle(); mineRetryAfter = 0; qrRetryAfter = 4000; retryWhileIdle(); qrRetryAfter = 0; favRetryMid = 'm'; retryWhileIdle();
globalThis.out = [none, early, did];""")
        self.assertEqual(got, [0, 0, ['acc', 'acc', 'fav']])
        poll = fn(self.src, 'pollStatus')
        self.assertRegex(poll, r'stRes\.notModified && state\) \{[^}]*retryWhileIdle\(\);\s*return;')

    def test_words_on_the_page(self):
        s = self.src
        for want in ("`没有找到「${q}」，换个歌名或歌手试试`", "现在连不上，没搜到那边的歌", "libTracks.length ? '，更多请搜索' : ''", "favHud(`《${st.skipped.title}》没放："):
            self.assertIn(want, s)
        for gone in ('歌单加载失败，请稍后再试', '榜单加载失败，请稍后再试', '搜索失败，请稍后再试'):
            self.assertNotIn(gone, s)


class Private(unittest.TestCase):
    def test_no_account_in_the_log(self):
        bad = []
        for node in ast.walk(ast.parse(text_of('music'))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and getattr(node.func.value, 'id', '') == 'log':
                for arg in node.args[1:]:
                    if isinstance(arg, ast.Name) and arg.id in ('uin', 'nick', 'nickname') or isinstance(arg, ast.Subscript) and 'nickname' in ast.dump(arg):
                        bad.append(node.lineno)
        self.assertEqual(bad, [], 'QQ 号和昵称不写进日志')


if __name__ == '__main__':
    unittest.main()
