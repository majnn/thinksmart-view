#!/opt/thinksmart-addons/venv/bin/python
"""世界时钟功能自动化测试：静态/样式校验、插件开关与语音导航、/api/home/worldclock 持久化 API 集成测试。"""
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_DEVICE = pathlib.Path(__file__).resolve().parent.parent


def _asset(live: str, repo_rel: str) -> pathlib.Path:
    # GitHub 的测试机有一个不让进的 /home/ubuntu：Path.exists() 会直接报错，os.path.exists() 只回 False。
    return pathlib.Path(live) if os.path.exists(live) else (REPO_DEVICE / repo_rel)


HOME_HTML = pathlib.Path(os.environ.get('HOME_HTML', str(_asset('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html'))))
HOME_SHARE = HOME_HTML.parent
HOME_PY = pathlib.Path(os.environ.get('HOME_PY', str(_asset('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py'))))
PLUGINS_PY = _asset('/usr/local/bin/thinksmart_plugins.py', 'system/bin/thinksmart_plugins.py')
OVERLAY_JS = _asset('/usr/local/share/thinksmart-monitor/home_overlay.js', 'monitor/web/home_overlay.js')
MCP_PY = _asset('/opt/thinksmart/client/1.0.0-self/thinksmart_client/mcp.py', 'xiaozhi-client/thinksmart_client/mcp.py')
APP_PY = _asset('/opt/thinksmart/client/1.0.0-self/thinksmart_client/app.py', 'xiaozhi-client/thinksmart_client/app.py')
ADMIN_PY = _asset('/usr/local/bin/thinksmart-admin.py', 'admin/thinksmart-admin.py')
FAST_TIME_PY = _asset('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/agent/fast_time.py', 'xiaozhi-hub/main/xiaozhi-server/core/agent/fast_time.py')


def _load_mod(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class WorldClockStaticAndPluginTests(unittest.TestCase):
    def test_01_html_css_js_pins(self):
        html = HOME_HTML.read_text('utf-8')
        css = (HOME_SHARE / 'study_tools.css').read_text('utf-8')
        js = (HOME_SHARE / 'study_tools.js').read_text('utf-8')

        for needle in (
            'body.no-worldclock #tlTabs [data-tl="worldclock"] { display: none; }',
            'data-tl="worldclock"',
            'id="tlWcPane"',
            "['calc', 'dict', 'sched', 'fx', 'worldclock', 'tide']",
            "document.body.classList.toggle('no-worldclock', !pluginOn('worldclock'));",
            "document.querySelector('#clockCard .h-left')",
            "openToolPage('worldclock')",
        ):
            self.assertIn(needle, html)

        # CSS adheres to toolbox typography rules
        sizes = [int(x) for x in re.findall(r'font-size:\s*(\d+)px', css)]
        self.assertGreaterEqual(min(sizes), 15)
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [])
        self.assertLessEqual(set(re.findall(r'font-weight:\s*(\d+)', css)), {'400', '700'})
        self.assertNotIn('font:', css)
        for needle in (
            '.tl-tabs .tp-md[data-tl="worldclock"].on',
            '.tool-page[data-tool="worldclock"] #tlWcPane',
            '.wc-grid',
            '.wc-scrub-card',
            '.wc-slider',
            '.wc-pick-grid',
        ):
            self.assertIn(needle, css)

        for needle in (
            'const WC_CITIES = [',
            'function wcCompute(',
            'function wcIsDst(',
            'function updateWcTimes(',
            'function renderWcPane(',
            "apiGetCached('/api/home/worldclock')",
            "api('/api/home/worldclock', payload)",
            'id="wcSlider"',
            'id="wcNowBtn"',
            'data-wch12="1"',
            'stopWcTimer()',
        ):
            self.assertIn(needle, js)
        self.assertNotIn('AudioContext', js)
        self.assertNotIn("fastTap(pane, '[data-wcstep]'", js)
        self.assertIn("fastTap($('wcScrubBtns'), '[data-wcstep]'", js)

        node_bin = shutil.which('node')
        if node_bin:
            r = subprocess.run([node_bin, '--check', str(HOME_SHARE / 'study_tools.js')], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_02_plugin_and_voice_navigation(self):
        tp = _load_mod('ts_plugins_wc_test', PLUGINS_PY)
        self.assertIn('worldclock', tp.PLUGIN_BY_ID)
        self.assertIn('worldclock', tp.GROUP_ALIASES['toolbox'])
        self.assertEqual(tp.PLUGIN_BY_ID['worldclock']['group'], 'toolbox')

        wc_aliases = (
            'worldclock', 'wc', 'world_clock', 'world-clock', 'timezone',
            '世界时钟', '世界时间', '全球时间', '全球时钟', '时区', '时区换算', '查时差', '时差',
        )
        app_src = APP_PY.read_text('utf-8')
        for alias in wc_aliases:
            self.assertEqual(tp.plugin_for_nav_page(alias), 'worldclock', alias)
            self.assertIn(f"'{alias}': 'worldclock'", app_src, alias)

        overlay = OVERLAY_JS.read_text('utf-8')
        self.assertIn("else if (p === 'worldclock') window.__tsOpenHomeTools('worldclock');", overlay)
        self.assertIn("'worldclock'", MCP_PY.read_text('utf-8'))
        self.assertIn("'home/worldclock.json'", ADMIN_PY.read_text('utf-8'))

        if FAST_TIME_PY.is_file():
            xz_root = str(FAST_TIME_PY.parents[2])
            if xz_root not in sys.path:
                sys.path.insert(0, xz_root)
            ft = _load_mod('ts_fast_time_wc_test', FAST_TIME_PY)
            from datetime import datetime
            sample_now = datetime.now().astimezone()
            for phrase in ('打开世界时钟', '打开全球时钟', '查时差'):
                self.assertIsNone(ft.classify(phrase, now=sample_now), phrase)
            for phrase in ('查一下东京时间', '纽约现在几点'):   # r108: answered on the device, and never with the local time
                self.assertTrue(str(ft.classify(phrase, now=sample_now)).startswith('world_time:'), phrase)

    def test_03_js_worldclock_logic(self):
        node_bin = shutil.which('node')
        if not node_bin:
            self.skipTest('node not installed')
        js_path = str(HOME_SHARE / 'study_tools.js')
        script = r"""
const fs = require('fs');
const assert = require('assert');
const src = fs.readFileSync(process.argv[1], 'utf8');
const i0 = src.indexOf('  const WC_LOCAL_TZ =');
const i1 = src.indexOf('\n  async function ensureWorldClock(');
assert(i0 > 0 && i1 > i0, 'worldclock helpers slice not found');
const code = 'const WC_MAP = new Map();\n' + src.slice(i0, i1) + '\nmodule.exports = { wcCompute, wcIsDst, wcFmtHours, wcParts };';
const m = { exports: {} };
const stTool = {wcServerLocalTz: 'America/New_York'};
new Function('module', 'exports', 'stTool', code)(m, m.exports, stTool);
const { wcCompute, wcIsDst, wcFmtHours, wcParts } = m.exports;

assert.strictEqual(wcFmtHours(45), '45 分钟');
assert.strictEqual(wcFmtHours(90), '1.5 小时');
assert.strictEqual(wcFmtHours(120), '2 小时');

const summerNy = new Date('2026-07-01T12:00:00Z');
const winterNy = new Date('2026-01-15T12:00:00Z');
assert.strictEqual(wcIsDst(summerNy, 'America/New_York', wcParts(summerNy, 'America/New_York').offsetMin), true);
assert.strictEqual(wcIsDst(winterNy, 'America/New_York', wcParts(winterNy, 'America/New_York').offsetMin), false);
assert.strictEqual(wcIsDst(summerNy, 'Africa/Casablanca', wcParts(summerNy, 'Africa/Casablanca').offsetMin), false);

const pNy = wcParts(summerNy, 'America/New_York');
const rP2 = wcCompute(summerNy, 'America/New_York', false, pNy.dayNum - 2, -240, true);
assert(rP2.dateStr.startsWith('后天 · '), rP2.dateStr);
assert.strictEqual(rP2.dst, true);
assert.strictEqual(rP2.diffStr, '本地时间');
stTool.wcServerLocalTz = 'Asia/Kathmandu';
const inNepal = wcCompute(summerNy, 'America/New_York', false, pNy.dayNum, 345);
assert.strictEqual(inNepal.isLocal, false);
assert.strictEqual(inNepal.diffStr, '慢 ' + wcFmtHours(585));
const rM2 = wcCompute(summerNy, 'America/New_York', false, pNy.dayNum + 2, -240, true);
assert(rM2.dateStr.startsWith('前天 · '), rM2.dateStr);
const rM3 = wcCompute(summerNy, 'America/New_York', false, pNy.dayNum + 3, -240, true);
assert(!rM3.dateStr.includes(' · '), rM3.dateStr);
"""
        r = subprocess.run([node_bin, '-e', script, js_path], capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr or r.stdout)


try:
    from aiohttp.test_utils import AioHTTPTestCase
    _HAS_AIOHTTP = True
except ImportError:
    AioHTTPTestCase = unittest.TestCase
    _HAS_AIOHTTP = False


@unittest.skipUnless(_HAS_AIOHTTP, 'aiohttp not installed in this python environment')
class WorldClockApiTests(AioHTTPTestCase):
    async def get_application(self):
        self._td = tempfile.TemporaryDirectory()
        self._tpath = pathlib.Path(self._td.name)
        self._old_plg = os.environ.get('THINKSMART_PLUGINS_FILE')
        self._plg_cfg = self._tpath / 'plugins.json'
        os.environ['THINKSMART_PLUGINS_FILE'] = str(self._plg_cfg)

        if str(PLUGINS_PY.parent) not in sys.path:
            sys.path.insert(0, str(PLUGINS_PY.parent))
        import thinksmart_plugins
        thinksmart_plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})
        self.home_mod = _load_mod('ts_home_wc_test', HOME_PY)
        self.home_mod.STATE = self._tpath
        self.home_mod.MSG_PATH = self._tpath / 'messages.json'
        self.inbox = self.home_mod.Inbox(self._tpath / 'messages.json')
        self.cd_store = self.home_mod.CountdownStore(self._tpath / 'countdowns.json')
        return self.home_mod.make_app(self.inbox, self.cd_store)

    async def asyncTearDown(self):
        await super().asyncTearDown()
        import thinksmart_plugins
        thinksmart_plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})
        if self._old_plg is None:
            os.environ.pop('THINKSMART_PLUGINS_FILE', None)
        else:
            os.environ['THINKSMART_PLUGINS_FILE'] = self._old_plg
        self._td.cleanup()

    async def test_worldclock_crud_etag_and_plugin_gate(self):
        h = {'Host': '127.0.0.1:8095'}

        # 1. Default GET + ETag 304
        r = await self.client.get('/api/home/worldclock', headers=h)
        self.assertEqual(r.status, 200)
        etag = r.headers.get('ETag')
        self.assertTrue(etag)
        j = await r.json()
        self.assertTrue(j['ok'])
        self.assertFalse(j['hour12'])
        self.assertEqual(len(j['cities']), 6)
        self.assertEqual(j['cities'][0], 'Asia/Shanghai')

        r304 = await self.client.get('/api/home/worldclock', headers={**h, 'If-None-Match': etag})
        self.assertEqual(r304.status, 304)

        # 2. Add city + idempotent duplicate + invalid tz rejected
        r_add = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'add', 'tz': 'Asia/Singapore'})
        self.assertEqual(r_add.status, 200)
        j_add = await r_add.json()
        self.assertIn('Asia/Singapore', j_add['cities'])
        self.assertEqual(len(j_add['cities']), 7)

        r_dup = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'add', 'tz': 'Asia/Singapore'})
        self.assertEqual(r_dup.status, 200)
        self.assertEqual(len((await r_dup.json())['cities']), 7)

        r_bad = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'add', 'tz': '../etc/passwd'})
        self.assertEqual(r_bad.status, 400)

        # 3. Move city
        r_mv = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'move', 'tz': 'Asia/Singapore', 'to': 0})
        self.assertEqual(r_mv.status, 200)
        self.assertEqual((await r_mv.json())['cities'][0], 'Asia/Singapore')

        # 4. Toggle 12h/24h & check persistence on disk
        r_h12 = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'set_hour12', 'hour12': True})
        self.assertEqual(r_h12.status, 200)
        self.assertTrue((await r_h12.json())['hour12'])
        saved = json.loads((self._tpath / 'worldclock.json').read_text('utf-8'))
        self.assertTrue(saved['hour12'])
        self.assertEqual(saved['cities'][0], 'Asia/Singapore')

        # 5. Remove city & reset
        r_rm = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'remove', 'tz': 'Asia/Singapore'})
        self.assertEqual(r_rm.status, 200)
        self.assertNotIn('Asia/Singapore', (await r_rm.json())['cities'])

        r_rst = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'reset'})
        self.assertEqual(r_rst.status, 200)
        self.assertEqual(len((await r_rst.json())['cities']), 6)

        # 6. Plugin disabled gate
        self._plg_cfg.write_text(json.dumps({'version': 2, 'plugins': {'worldclock': False}}), encoding='utf-8')
        import thinksmart_plugins
        thinksmart_plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})
        r_off = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'add', 'tz': 'Australia/Sydney'})
        self.assertEqual(r_off.status, 503)

    async def test_worldclock_validation_and_disk_reload(self):
        h = {'Host': '127.0.0.1:8095'}

        # Invalid IANA timezones rejected cleanly
        for bad_tz in ('Foo/Bar', 'Asia/FakeCity', 123, ''):
            r_bad = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'add', 'tz': bad_tz})
            self.assertEqual(r_bad.status, 400, f'expected 400 for {bad_tz!r}')

        # Strict type checks on move and set_hour12
        for bad_move in (
            {'action': 'move', 'tz': 'Asia/Tokyo', 'to': True},
            {'action': 'move', 'tz': 'Asia/Tokyo', 'dir': True},
            {'action': 'move', 'tz': 'Asia/Tokyo', 'dir': 1.5},
            {'action': 'move', 'tz': 'Asia/Tokyo', 'dir': '1'},
        ):
            r_m = await self.client.post('/api/home/worldclock', headers=h, json=bad_move)
            self.assertEqual(r_m.status, 400, bad_move)

        r_mv = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'move', 'tz': 'Asia/Tokyo', 'dir': -1})
        self.assertEqual(r_mv.status, 200)
        self.assertEqual((await r_mv.json())['cities'][0], 'Asia/Tokyo')

        for bad_h12 in ('false', 1, None):
            r_h = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'set_hour12', 'hour12': bad_h12})
            self.assertEqual(r_h.status, 400, repr(bad_h12))

        # set_cities rejects invalid entries and enforces 16-city limit
        r_sc_bad = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'set_cities', 'cities': ['Asia/Shanghai', 'Invalid/Zone']})
        self.assertEqual(r_sc_bad.status, 400)

        sixteen = [
            'Asia/Shanghai', 'Asia/Tokyo', 'Asia/Seoul', 'Asia/Singapore',
            'Asia/Dubai', 'Europe/London', 'Europe/Paris', 'Europe/Berlin',
            'America/New_York', 'America/Los_Angeles', 'America/Chicago', 'America/Toronto',
            'Australia/Sydney', 'Pacific/Auckland', 'America/Sao_Paulo', 'Africa/Cairo',
        ]
        r_16 = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'set_cities', 'cities': sixteen})
        self.assertEqual(r_16.status, 200)
        self.assertEqual(len((await r_16.json())['cities']), 16)
        r_17 = await self.client.post('/api/home/worldclock', headers=h, json={'action': 'add', 'tz': 'Asia/Bangkok'})
        self.assertEqual(r_17.status, 400)

        # External file replacement (e.g. backup restore) invalidates in-memory cache and updates ETag
        r1 = await self.client.get('/api/home/worldclock', headers=h)
        self.assertEqual(r1.status, 200)
        et1 = r1.headers.get('ETag')
        wc_file = self._tpath / 'worldclock.json'
        wc_file.write_text(json.dumps({'version': 1, 'hour12': True, 'cities': ['Asia/Shanghai', 'Europe/London']}), encoding='utf-8')
        r2 = await self.client.get('/api/home/worldclock', headers={**h, 'If-None-Match': et1})
        self.assertEqual(r2.status, 200)
        j2 = await r2.json()
        self.assertTrue(j2['hour12'])
        self.assertEqual(j2['cities'], ['Asia/Shanghai', 'Europe/London'])
        self.assertNotEqual(r2.headers.get('ETag'), et1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
