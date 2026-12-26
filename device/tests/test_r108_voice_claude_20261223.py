#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-23 Claude（r108）：小智这一侧的补漏。

时间 「纽约现在几点」「东京和我们差几个小时」按系统时区表直接答，夏令时不会差一小时；说不准是哪儿的、还问了别的事的照旧交给大模型
汇率 「100 美元是多少人民币」用汇率页的同一份数据，不去翻网页；股价、走势、手机卖多少美元照旧上网搜；主页服务没开也照旧上网搜
计时 灶上一个、面条一个，问「还剩多久」两个都报
天气 有预警先说预警；天气是昨天取到的要说清楚是什么时候的

全部用假数据：不连网、不出声、不碰在跑的服务。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import importlib
import importlib.util
import os
from pathlib import Path
import re
import sys
import time
import types
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
DEV = HERE.parent
IN_REPO = (DEV / 'xiaozhi-hub').is_dir()
HUB = DEV / 'xiaozhi-hub/main/xiaozhi-server' if IN_REPO else Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server')
SH, TORONTO = ZoneInfo('Asia/Shanghai'), ZoneInfo('America/Toronto')
NOW = datetime(2026, 12, 23, 10, 7, tzinfo=SH)
JULY = datetime(2026, 7, 23, 10, 7, tzinfo=SH)
AWAY = datetime(2026, 12, 22, 21, 7, tzinfo=TORONTO)


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, HUB / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class Sandbox:
    """Loading a service brings stand-ins for packages that are not installed, paths and settings along.
    CI runs all files in one process, so everything is put back when the tests of a file are done.
    own: the modules a file loads for itself (a regular expression), whatever is loaded already."""

    def __init__(self, own):
        self.own = re.compile(own)

    def open(self, *paths):
        self.env, self.path, self.meta, self.mods = dict(os.environ), list(sys.path), list(sys.meta_path), dict(sys.modules)
        for n in [n for n in sys.modules if self.own.match(n)]:
            del sys.modules[n]
        sys.path[:0] = [str(p) for p in paths]

    def close(self):
        os.environ.clear()
        os.environ.update(self.env)
        sys.path[:], sys.meta_path[:] = self.path, self.meta
        for n, m in list(sys.modules.items()):
            spec = getattr(m, '__spec__', None)      # none: a stand-in; or one from a finder that is gone again
            if self.mods.get(n) is not m and (self.own.match(n) or spec is None or getattr(spec.loader, 'stand_in', False)):
                del sys.modules[n]
        for n, m in self.mods.items():
            sys.modules.setdefault(n, m)


BOX = Sandbox(r'(core|config|plugins_func)(\.|$)|test_r47_fast_time|ts_(fx_quote|get_weather)_r108')
fast_time = world_time = fx = None      # there while the tests of this file run


def setUpModule():
    global fast_time, world_time, fx
    BOX.open(HUB, DEV / 'system/bin' if IN_REPO else '/usr/local/bin', HERE)
    r47 = importlib.import_module('test_r47_fast_time_direct_tts_antigravity_20261210')      # its stand-ins for the hub's packages
    r47._install_minimal_stubs_if_needed()
    fast_time, world_time = (importlib.import_module('core.agent.' + n) for n in ('fast_time', 'world_time'))
    fx = load('ts_fx_quote_r108', 'core/utils/fx_quote.py')


def tearDownModule():
    BOX.close()


class WorldTimeTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(fast_time, '_clock_ready', lambda now: True)
        p.start()
        self.addCleanup(p.stop)

    def say(self, q, now=NOW):
        kind = fast_time.classify(q, now=now)
        if not str(kind).startswith('world_time:'):
            return kind
        return asyncio.run(fast_time.resolve_reply(kind, now=now))

    def test_the_clock_of_another_place(self):
        for q, want in {
            '纽约现在几点了': '纽约现在是昨天晚上9点零7分，比这边慢13个小时',
            '请问多伦多现在几点呢': '多伦多现在是昨天晚上9点零7分，比这边慢13个小时',
            '东京时间': '东京现在是上午11点零7分，比这边快1个小时',
            '印度现在几点': '印度现在是早上7点37分，比这边慢两个半小时',
            '尼泊尔现在几点': '尼泊尔现在是早上7点52分，比这边慢2小时15分钟',
            '香港现在几点': '香港现在是上午10点零7分，和这边时间一样',
            '日本东京现在几点': '东京现在是上午11点零7分，比这边快1个小时',
            '伦敦比北京慢几个小时': '伦敦现在是凌晨两点零7分，比这边慢8个小时',
            '我们和纽约时差多少': '纽约现在是昨天晚上9点零7分，比这边慢13个小时',
            '纽约今天几号': '纽约现在是12月22日，星期二，晚上9点零7分，比这边慢13个小时',
            '美国时间几点了': '美国东部现在是昨天晚上9点零7分，比这边慢13个小时；西部是昨天晚上6点零7分，慢16个小时',
        }.items():
            with self.subTest(q=q):
                self.assertEqual(self.say(q), want)

    def test_summer_time_is_counted(self):
        self.assertIn('慢12个小时', self.say('纽约现在几点', JULY))
        self.assertIn('慢7个小时', self.say('伦敦现在几点', JULY))
        self.assertIn('快两个小时', self.say('悉尼现在几点', JULY))

    def test_a_screen_in_another_zone(self):
        self.assertEqual(self.say('北京现在几点', AWAY), '北京现在是明天上午10点零7分，比这边快13个小时')
        self.assertEqual(self.say('北京时间几点', AWAY), 'time_beijing')
        self.assertIsNone(self.say('北京和东京时差几小时', AWAY))      # not the gap to this screen

    def test_anything_else_stays_with_the_model(self):
        for q in ('纽约', '中国', '纽约明天几点', '纽约天气怎么样', '圣地亚哥现在几点', '新疆现在几点了', '纽约股市几点开盘', '明天去北京几点的飞机',
                  '帮我定一个纽约时间八点的闹钟', '日本人几点睡觉', '巴黎圣母院几点关门', '纽约现在几度', '飞纽约要几个小时', '北京到上海几个小时',
                  '国内几点开始', '伦敦几号出发', '加拿大几号放假', '国庆节是几号', '我们几点吃饭'):
            with self.subTest(q=q):
                self.assertFalse(str(self.say(q)).startswith('world_time:') or '比这边' in str(self.say(q)), self.say(q))
        self.assertEqual(self.say('几点了'), 'time')

    def test_every_place_has_a_real_zone(self):
        world_time._state.clear()
        places = world_time._places()
        self.assertGreater(len(places), 150)
        for name, rows in places.items():
            for _label, tz in rows:
                ZoneInfo(tz)
        for name in world_time._SKIP:
            self.assertNotIn(name, places)


class CurrencyTests(unittest.TestCase):
    RATES = {'CNY': 1, 'USD': 0.14918693, 'EUR': 0.13990906, 'JPY': 24.13009793, 'HKD': 1.16864998, 'GBP': 0.11677999, 'CAD': 0.21509998}

    def data(self, **k):
        return {'ok': True, 'rates': self.RATES, 'updated_at': int(time.time()) - 600, **k}

    def test_numbers_as_they_are_said(self):
        self.assertEqual([fx.number(s) for s in ('100', '1.5万', '一百', '两千五', '三万五千', '一万五', '十五', '一百零五', '1,000', '一点五万', '两亿', '三千零五十')],
                         [100, 15000, 100, 2500, 35000, 15000, 15, 105, 1000, 15000, 200000000, 3050])

    def test_what_is_asked(self):
        for q, want in {
            '100美元等于多少人民币': (100, [('USD', 'CNY')]), '一万日元换算人民币': (10000, [('JPY', 'CNY')]), '1000人民币换多少日元': (1000, [('CNY', 'JPY')]),
            '多少人民币能换100美元': (100, [('USD', 'CNY')]), '美元兑人民币汇率': (None, [('USD', 'CNY')]), '500加币是多少钱': (500, [('CAD', 'CNY')]),
            '100 USD to CNY': (100, [('USD', 'CNY')]), '100元人民币等于多少美元': (100, [('CNY', 'USD')]),
        }.items():
            with self.subTest(q=q):
                a = fx.parse(q)
                self.assertEqual((a['amount'], a['pairs']), want)
        self.assertEqual(len(fx.parse('今天的汇率')['pairs']), len(fx.MAIN))

    def test_the_answer(self):
        self.assertIn('100 美元 = 670.30 人民币', fx.render(fx.parse('100美元是多少人民币'), self.data()))
        self.assertIn('100 日元 = 4.1442 人民币', fx.render(fx.parse('日元汇率'), self.data()))
        self.assertIn('没连上网，这是', fx.render(fx.parse('美元汇率'), self.data(offline=True)))
        self.assertEqual(fx.render(fx.parse('美元汇率'), self.data(offline=True, builtin=True, updated_at=0)), '')      # a price from the program: search instead
        self.assertEqual(fx.render(fx.parse('美元汇率'), {}), '')

    def test_other_questions_still_search_the_web(self):
        for q in ('美元指数', 'iPhone 17 在美国卖多少美元', '特斯拉Model Y多少钱人民币', '人民币为什么升值', '美元走势', '黄金价格 美元', '英伟达股价多少美元',
                  '美元存款利率多少', '换美元去哪个银行', '昨天美元汇率', '北京到上海高铁多少钱', '人民币', '一百块钱能买什么', '一美元'):
            with self.subTest(q=q):
                self.assertIsNone(fx.parse(q))

    def test_no_home_service_means_the_web(self):
        ask = fx.parse('100美元是多少人民币')
        seen = []

        async def ok(url, timeout):
            seen.append(url)
            return self.data()

        async def gone(url, timeout):
            return None

        async def broken(url, timeout):
            raise OSError('x')
        for fetch, want in ((ok, True), (gone, False), (broken, False)):
            with mock.patch.object(fast_time, '_fetch_json', fetch):
                self.assertEqual(bool(asyncio.run(fx.quote(ask))), want, fetch.__name__)
        self.assertIn('max_age=1800', seen[0])

    def test_it_is_asked_before_the_web_search(self):
        src = (HUB / 'plugins_func/functions/web_search.py').read_text('utf-8')
        a, b = src.index('fx_quote.parse(query)'), src.index('# 快返 1')
        self.assertLess(a, b)
        self.assertLess(src.index('needs_deep_web = '), a)


class TimerTests(unittest.TestCase):
    def ask(self, home, alarms, kind='timer_left'):
        async def fetch(url, timeout=None):
            return home if ':8095/' in url else alarms
        with mock.patch.object(fast_time, '_fetch_json', fetch):
            return asyncio.run(fast_time._resolve_timer_reply(kind, NOW))

    def test_all_countdowns_are_told(self):
        at = NOW.timestamp()
        al = {'ok': True, 'synced': True, 'items': [{'kind': 'timer', 'label': '煮汤', 'at': at + 1200}, {'kind': 'timer', 'label': '', 'at': at + 60}, {'kind': 'alarm', 'label': '起床', 'at': at + 5}]}
        ring = {'ok': True, 'timer': {'phase': 'running', 'mode': 'countdown', 'label': '面条', 'remaining': 180, 'total': 240}}
        got = self.ask(ring, al)
        self.assertTrue(got.startswith('面条还剩3分钟，另一个倒计时还剩1分钟'), got)
        self.assertIn('煮汤还剩20分钟', got)
        self.assertNotIn('起床', got)
        got = self.ask({'ok': True, 'timer': None}, al)
        self.assertIn('煮汤还剩20分钟', got)
        self.assertEqual(self.ask(ring, None), '面条还剩3分钟')
        self.assertEqual(self.ask({'ok': True, 'timer': None}, {'ok': True, 'items': []}), '当前没有运行中的计时器')


class WeatherReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        names = ('plugins_func', 'plugins_func.register', 'httpx')
        saved = {n: sys.modules.get(n) for n in names}
        reg = types.ModuleType('plugins_func.register')
        reg.register_function = lambda *a, **k: (lambda f: f)
        reg.ToolType = types.SimpleNamespace(SYSTEM_CTL=1)
        reg.Action = types.SimpleNamespace(REQLLM=1)
        reg.ActionResponse = lambda *a: a
        pkg = types.ModuleType('plugins_func')
        pkg.__path__ = []
        hx = types.ModuleType('httpx')
        hx.Timeout, hx.AsyncClient, hx.HTTPError, hx.Response = (lambda *a, **k: None), object, Exception, object
        sys.modules.update({'plugins_func': pkg, 'plugins_func.register': reg, 'httpx': hx})
        try:
            cls.gw = load('ts_get_weather_r108', 'plugins_func/functions/get_weather.py')
        finally:
            for n, m in saved.items():
                sys.modules.pop(n, None)
                if m is not None:
                    sys.modules[n] = m

    def data(self, age=0, alerts=(), hourly=()):
        now = time.time()
        today = datetime.now(SH).date()
        return {
            'ok': True, 'city': '某地', 'tz': 'Asia/Shanghai', 'updated': int(now - age), 'now': {'temp': 3, 'text': '晴', 'feels': 1, 'humidity': 40},
            'daily': [{'date': (today + timedelta(days=i)).isoformat(), 'text': '晴', 'min': -2, 'max': 5} for i in range(3)],
            'hourly': list(hourly), 'air': {}, 'indices': [], 'alerts': list(alerts), 'alerts_at': int(now),
        }

    def test_a_warning_is_part_of_the_report(self):
        got = self.gw._format_home_weather_report(self.data(alerts=[{'title': '发布暴雪红色预警', 'short': '暴雪红色预警', 'color': 'red', 'text': '停课', 'lifted': False, 'ends': 0}]))
        self.assertRegex(got.splitlines()[1], '^气象预警（正在生效.*暴雪红色预警.*停课')
        self.assertNotIn('预警', self.gw._format_home_weather_report(self.data()))
        lifted = [{'title': '解除暴雪红色预警', 'short': '暴雪红色预警', 'color': 'red', 'lifted': True}]
        self.assertNotIn('预警', self.gw._format_home_weather_report(self.data(alerts=lifted)))

    def test_old_data_says_when_it_is_from(self):
        fresh, old = (self.gw._format_home_weather_report(self.data(age=a)) for a in (60, 9 * 3600))
        self.assertRegex(fresh, r'现在（\d\d:\d\d）：晴，3°C')
        self.assertIn('最近一次实况（9 小时前', old)
        self.assertNotIn('现在（', old)

    def test_hours_that_are_over_say_nothing_about_the_next_ones(self):
        now = int(time.time())
        rows = lambda start: [{'ts': start + i * 3600, 'time': '08:00', 'temp': 1, 'text': '晴', 'pop': 0} for i in range(12)]
        self.assertIn('基本不会下雨', self.gw._format_home_weather_report(self.data(hourly=rows(now + 60))))
        self.assertNotIn('接下来', self.gw._format_home_weather_report(self.data(age=20 * 3600, hourly=rows(now - 20 * 3600))))

    def test_days_that_are_over_are_not_read_out(self):
        d = self.data()
        gone = datetime.now(SH).date() - timedelta(days=1)
        d['daily'].insert(0, {'date': gone.isoformat(), 'text': '暴雨', 'min': 0, 'max': 1})
        self.assertNotIn('暴雨', self.gw._format_home_weather_report(d))


if __name__ == '__main__':
    unittest.main(verbosity=2)
