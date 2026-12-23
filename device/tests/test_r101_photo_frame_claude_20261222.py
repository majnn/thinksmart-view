#!/opt/thinksmart-addons/venv/bin/python
"""电子相框 r101（Claude 2026-12-22）：屏保里的相框也有磨砂玻璃底；全屏相框和屏保相框一起深度检查。

真的执行 index.html（全屏相框）和 home_overlay.js（屏保相框）里的函数，不是只查文字：
1. 磨砂玻璃两处是同一段代码，不用模糊滤镜；两张并排时各铺一半。
2. 屏保每次接着放没放过的照片，正在屏幕上的那张不会因为换清单被换掉。
3. 说明、日期、那年今日：两处规则一样。
4. 语音指令按序号只做一次；换相册、开关、上一张下一张都从同一个入口走。
5. 清单变了、转了屏、藏了照片：正在看的留着，看过的还在前面，没看的顺序不变。
6. 下一组照片先取好攥着，只用一次；没取到就重取。
7. 主页服务：重启后序号不倒退；空相册不切换；只有一张照片时「下一张」说实话；屏保能马上知道照片库变了。
8. 照片库文件读不出来时不许写回空的（以前会把所有照片的记录清掉）。

JS 引擎：有 node 用 node，Mac 用系统自带的 jsc，设备上用系统 python3 的 JavaScriptCore；都没有就跳过。
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parent.parent
IN_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()
PATHS = {
    'home': ('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html'),
    'overlay': ('/usr/local/share/thinksmart-monitor/home_overlay.js', 'monitor/web/home_overlay.js'),
    'service': ('/usr/local/bin/thinksmart-home', 'home/thinksmart-home.py'),
    'photos': ('/usr/local/sbin/thinksmart_photos.py', 'system/bin/thinksmart_photos.py'),
}


def path_of(key):
    live, repo = PATHS[key]
    return DEV / repo if IN_REPO else Path(live)


def read(key):
    return path_of(key).read_text('utf-8')


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- run page code
GI_EVAL = """
import sys
try:
    import gi
    for v in ('4.1', '4.0', '6.0'):
        try:
            gi.require_version('JavaScriptCore', v)
            break
        except ValueError:
            pass
    from gi.repository import JavaScriptCore
except Exception:
    print('NOENGINE')
    sys.exit(0)
ctx = JavaScriptCore.Context()
ctx.evaluate(open(sys.argv[1], encoding='utf-8').read(), -1)
exc = ctx.get_exception()
if exc:
    print('JSERROR ' + exc.report())
    sys.exit(0)
print(ctx.evaluate('JSON.stringify(globalThis.out)', -1).to_string())
"""
JSC_MAC = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc'


def run_js(case, src):
    """Run src, which puts its answer in globalThis.out, and return that answer."""
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / 't.js'
        node, jsc = shutil.which('node'), shutil.which('jsc') or (JSC_MAC if Path(JSC_MAC).is_file() else '')
        if node:
            f.write_text(src + '\n;setTimeout(() => console.log(JSON.stringify(globalThis.out)), 0);\n', 'utf-8')
            cmd = [node, str(f)]
        elif jsc:
            f.write_text(src + '\n;drainMicrotasks(); print(JSON.stringify(globalThis.out));\n', 'utf-8')
            cmd = [jsc, str(f)]
        else:
            f.write_text(src, 'utf-8')
            cmd = ['/usr/bin/python3', '-c', GI_EVAL, str(f)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    text = r.stdout.strip()
    if text == 'NOENGINE':
        case.skipTest('没有 JS 引擎')
    case.assertEqual(r.returncode, 0, (r.stderr or text)[-800:])
    case.assertFalse(text.startswith('JSERROR'), text[:800])
    return json.loads(text.splitlines()[-1])


def fn(src, name, pad=''):
    """The source of one top-level function (pad: its indentation in the file)."""
    lines = src.splitlines()
    at = [i for i, ln in enumerate(lines) if re.match(rf'{pad}(?:async )?function {re.escape(name)}\(', ln)]
    assert len(at) == 1, (name, len(at))
    i = at[0]
    if lines[i].count('{') == lines[i].count('}'):
        return lines[i]
    j = next(k for k in range(i + 1, len(lines)) if lines[k] == pad + '}')
    return '\n'.join(lines[i:j + 1])


def frost(key):
    m = re.search(r'^ *(/\* tsFrost 开始.*?/\* tsFrost 结束 \*/)$', read(key), re.S | re.M)
    assert m, key
    return m.group(0)


TODAY = time.localtime()
MEMO = f'{TODAY.tm_year - 3}-{TODAY.tm_mon:02d}-{TODAY.tm_mday:02d}'
# land / port / square photos with fixed ids
PHOTOS = """
const P = (id, o, more) => ({ id, orientation: o, w: o === 'portrait' ? 3 : 4, h: o === 'portrait' ? 4 : 3, album: 'default', ...more });
const ids = list => list.map(s => s.items.map(p => p.id).join('+')).join(' ');
"""
HOME_STUB = """
globalThis.clearTimeout = globalThis.clearTimeout || (() => {});      // the Mac's jsc has no timers
const DOM = {};
const $ = id => (DOM[id] = DOM[id] || { id, textContent: '', hidden: false, style: { display: '' }, classList: { contains: () => false, remove() {}, toggle() {}, add() {} } });
const setText = (e, t) => { if (e) e.textContent = t; }, setDisp = (e, d) => { if (e) e.style.display = d; };
const window = globalThis; window.innerWidth = 1280; window.innerHeight = 800;
let pfPhotos = [], pfAlbums = [], pfSlides = [], pfIdx = 0, pfShownItems = [], pfTotal = 0, pfReady = new Map(), pfCmdSeq = null, pfPaused = false, pfTimer = 0, pfFailedCurrent = false;
let pfSettings = { fit_mode: 'collage', order: 'newest', active_album: '', show_caption: true };
"""


class Frost(unittest.TestCase):
    def test_same_code_in_both_pages_and_no_blur_filter(self):
        self.assertEqual(textwrap.dedent(frost('home')), textwrap.dedent(frost('overlay')))
        for key, cls in (('home', r'\.pf-'), ('overlay', r'\.ts-svp-')):
            for rule in re.findall(rf'^[^\n{{]*{cls}[^\n{{]*\{{[^\n}}]*\}}', read(key), re.M):
                self.assertNotRegex(rule, r'backdrop-filter|filter:\s*blur', key)

    def test_one_photo_fills_all_and_two_share_the_glass(self):
        got = run_js(self, """
const calls = [];
const document = { createElement: () => { const c = { width: 0, height: 0 }; c.getContext = () => ({ canvas: c, drawImage: (im, ...a) => { if (im.photo) calls.push([im.photo, ...a.map(Math.round)]); } }); return c; } };
""" + textwrap.dedent(frost('home')) + """
const A = { photo: 'a', naturalWidth: 1000, naturalHeight: 1000 }, B = { photo: 'b', naturalWidth: 900, naturalHeight: 1600 }, r = {};
const go = (name, imgs, w, h) => { calls.length = 0; const c = tsFrost(imgs, w, h); r[name] = { size: c && [c.width, c.height], calls: calls.slice() }; };
go('one', [A], 1280, 800); go('two', [A, B], 1280, 800); go('twoPortrait', [A, B], 800, 1280); go('none', [], 1280, 800); go('broken', [{ photo: 'x', naturalWidth: 0, naturalHeight: 0 }], 1280, 800);
globalThis.out = r;
""")
        self.assertEqual(got['one']['size'], [320, 200])
        self.assertEqual(got['one']['calls'], [['a', 0, 188, 1000, 625, 0, 0, 320, 200]])        # cut to the screen's shape, not stretched
        self.assertEqual([c[5:] for c in got['two']['calls']], [[0, 0, 160, 200], [160, 0, 160, 200]])
        self.assertEqual(got['twoPortrait']['size'], [200, 320])
        self.assertEqual([c[5:] for c in got['twoPortrait']['calls']], [[0, 0, 200, 160], [0, 160, 200, 160]])
        self.assertIsNone(got['none']['size'])
        self.assertIsNone(got['broken']['size'])

    def test_screensaver_uses_it_for_every_photo_with_a_gap(self):
        show = fn(read('overlay'), 'svpShow', '  ')
        self.assertRegex(show, r"kind === 'cover' \? null : tsFrost\(")
        self.assertIn('tsFrostGrainUrl()', show)
        self.assertIn('tsFrostFree()', fn(read('overlay'), 'svpStop', '  '))


class Saver(unittest.TestCase):
    def js(self, tail):
        src = read('overlay')
        return run_js(self, PHOTOS + """
const root = { classList: { contains: () => false } };
const el = () => ({ textContent: '', hidden: false });
const svpCap = el(), svpSub = el(), svpMem = el(), svpSeen = new Set();
let svpPhotos = [], svpAlbums = [], svpCfg = { fit_mode: 'blur', order: 'newest', active_album: '', show_caption: true };
""" + re.search(r'^  const svpTaken = .*?^  };$', src, re.S | re.M).group(0) + '\n' + '\n'.join(fn(src, n, '  ') for n in (
            'svpOri', 'svpPairList', 'svpShuffle', 'svpMemYears', 'svpBuildSlides', 'svpRenderMeta')) + tail)

    def test_every_saver_goes_on_with_photos_not_shown_yet(self):
        got = self.js("""
svpPhotos = ['a', 'b', 'c', 'd'].map(i => P(i, 'landscape')); const r = {};
r.first = ids(svpBuildSlides()); ['a', 'b'].forEach(i => svpSeen.add(i)); r.next = ids(svpBuildSlides());
r.keep = ids(svpBuildSlides(['b'])); ['c', 'd'].forEach(i => svpSeen.add(i)); r.round = ids(svpBuildSlides()); r.cleared = svpSeen.size;
svpCfg.order = 'shuffle'; ['a', 'b', 'c'].forEach(i => svpSeen.add(i)); r.shuffleFirst = new Set(Array.from({ length: 30 }, () => svpBuildSlides()[0].items[0].id)).size;
svpPhotos.push(P('m', 'landscape', { taken_at: '%s' })); r.memory = svpBuildSlides()[0].items[0].id;
globalThis.out = r;
""" % MEMO)
        self.assertEqual(got['first'], 'a b c d')
        self.assertEqual(got['next'], 'c d a b')            # not a again
        self.assertEqual(got['keep'], 'b c d a')            # the one on the screen stays first
        self.assertEqual((got['round'], got['cleared']), ('a b c d', 0))
        self.assertEqual(got['shuffleFirst'], 1)            # only d is left in this round, whatever the shuffle
        self.assertEqual(got['memory'], 'm')                # today in an earlier year goes first

    def test_pairs_and_captions(self):
        got = self.js("""
svpPhotos = [P('a', 'portrait'), P('b', 'landscape'), P('c', 'portrait')]; svpCfg.fit_mode = 'collage'; const r = {};
r.pair = ids(svpBuildSlides()); svpRenderMeta([]); r.empty = [svpCap.textContent, svpSub.hidden, svpMem.hidden]; globalThis.out = r;
""")
        self.assertEqual(got['pair'], 'a+c b')
        self.assertEqual(got['empty'], ['', True, True])

    def test_library_change_and_voice_reach_the_screen_at_once(self):
        src = read('overlay')
        self.assertIn('window.__tsSaverPhotoRev(Number(j?.photo_rev) || 0)', src)
        self.assertRegex(src, r'window\.__tsSaverPhotoRev = rev => \{ if \(rev && svpActive && !svpFetching && rev !== svpRev\) svpCheckRevRefresh\(\); \}')
        self.assertIn('photoCmd: phAct, photoSeq: phSeq, photoAlbum:', src)

    def test_same_caption_rules_as_the_full_screen_frame(self):
        cases = [
            [dict(id='a', album='x', caption='湖边', taken_at='2025-09-30')],
            [dict(id='a', album='x', caption='湖边', taken_at='2025-09-30'), dict(id='b', album='x', caption='湖边', taken_at='2025-09-30')],
            [dict(id='a', album='x', caption='湖边', taken_at='2025-09-30'), dict(id='b', album='y', caption='雪', taken_at='2023-12')],
            [dict(id='a', album='y', caption='  ', taken_at='')],
            [dict(id='a', album='x', caption='', taken_at=MEMO)],
            [],
        ]
        albums = [dict(id='x', name='甲', count=2), dict(id='y', name='乙', count=1), dict(id='z', name='空的', count=0)]
        confs = [dict(active_album='', show_caption=True), dict(active_album='x', show_caption=True), dict(active_album='__fav__', show_caption=True), dict(active_album='', show_caption=False)]
        data = f'const CASES = {json.dumps(cases)}, ALB = {json.dumps(albums)}, CONF = {json.dumps(confs)};'
        saver = self.js(data + """
const r = []; for (const alb of [ALB, ALB.slice(0, 1)]) for (const c of CONF) for (const items of CASES) { svpAlbums = alb; Object.assign(svpCfg, c); svpRenderMeta(items); r.push([svpCap.textContent, svpSub.hidden ? '' : svpSub.textContent, svpMem.hidden ? '' : svpMem.textContent]); } globalThis.out = r;
""")
        home_src = read('home')
        page = run_js(self, HOME_STUB + '\n'.join(fn(home_src, n) for n in ('pfFmtTaken', 'pfMemoryYears', 'pfRenderSlideMeta')) + data + """
const r = []; for (const alb of [ALB, ALB.slice(0, 1)]) for (const c of CONF) for (const items of CASES) { pfAlbums = alb; Object.assign(pfSettings, c); pfRenderSlideMeta(items); r.push([$('pfCap').textContent, $('pfSub').hidden ? '' : $('pfSub').textContent, $('pfMem').hidden ? '' : $('pfMem').textContent]); } globalThis.out = r;
""")
        self.assertEqual(saver, page)
        self.assertEqual(page[0], ['湖边', '2025年9月30日 · 甲', ''])
        self.assertEqual(page[1][:2], ['湖边', '2025年9月30日 · 甲'])                      # the same words and day are written once
        self.assertEqual(page[2][:2], ['湖边 / 雪', '2025年9月30日 / 2023年12月 · 甲'])
        self.assertEqual(page[4][2], '那年今日 · 3 年前')
        self.assertEqual(page[len(cases)][1], '2025年9月30日')                              # one album is playing: no need to name it
        self.assertEqual(page[len(cases) * len(confs)][1], '2025年9月30日')                 # there is only one album


class Frame(unittest.TestCase):
    def js(self, names, tail, extra=''):
        src = read('home')
        return run_js(self, HOME_STUB + PHOTOS + extra + '\n'.join(fn(src, n) for n in names) + tail)

    def test_command_is_done_once_whoever_brings_it(self):
        got = self.js(('pfCommand', 'handlePhotoStateSync'), """
const r = []; const st = (seq, act, album, fresh = true) => ({ rev: 0, cmd_seq: seq, cmd_action: act, cmd_album: album || '', cmd_fresh: fresh });
const step = (name, f) => { log.length = 0; f(); r.push([name, log.join(' ')]); };
step('first sight', () => handlePhotoStateSync(st(100, 'open')));
step('shell brings open', () => pfCommand('open', 101, ''));
step('poll has the same', () => handlePhotoStateSync(st(101, 'open')));
step('poll first', () => handlePhotoStateSync(st(102, 'next')));
step('shell late', () => pfCommand('next', 102));
step('prev', () => pfCommand('prev', 103));
step('pause', () => { pfCommand('pause', 104); log.push(String(pfPaused)); });
step('resume', () => { pfCommand('resume', 105); log.push(String(pfPaused)); });
step('same album', () => pfCommand('open', 106, ''));
step('other album', () => pfCommand('open', 107, 'x'));
step('old command', () => handlePhotoStateSync(st(108, 'close', '', false)));
step('close', () => pfCommand('close', 109));
step('next opens it', () => pfCommand('next', 110));
step('no number', () => { on = true; pfCommand('close'); });
globalThis.out = Object.fromEntries(r);
""", """
let on = false, visible = true, pfRev = 0, pfSeenRev = 0, pfMutating = 0, pfFetching = false; const log = [];
const pluginOn = () => true, pfOpen = () => on, openPhotoFrame = () => { on = true; log.push('open'); }, closePhotoFrame = () => { on = false; log.push('close'); };
const pfShowSlide = i => { log.push('show' + (i > pfIdx ? '+' : i < pfIdx ? '-' : '=')); }, pfLoadData = k => { log.push('load' + k); }, pfSyncControls = () => {}, pfScheduleNext = () => { log.push('timer'); };
""")
        self.assertEqual(got, {
            'first sight': '', 'shell brings open': 'open', 'poll has the same': '', 'poll first': 'show+', 'shell late': '', 'prev': 'show-',
            'pause': 'true', 'resume': 'timer false', 'same album': 'open', 'other album': 'open loadfalse', 'old command': '', 'close': 'close',
            'next opens it': 'open', 'no number': 'close'})

    def test_changes_keep_the_photo_and_the_order(self):
        got = self.js(('pfIsPortraitScreen', 'pfPhotoOri', 'pfPairUp', 'pfShuffle', 'pfArrange'), """
const r = {}, set = (fit, order, list, slides, idx) => { pfSettings = { fit_mode: fit, order }; pfPhotos = list; pfSlides = slides.map(s => ({ mode: fit === 'collage' ? (s.length > 1 ? 'pair' : 'auto') : fit, items: s.map(i => list.find(p => p.id === i) || P(i, 'portrait')) })); pfIdx = idx; pfShownItems = pfSlides[idx].items.slice(); };
const L = 'abcdefgh'.split('').map(i => P(i, 'landscape')), at = () => pfIdx + '|' + ids(pfSlides);
// shuffled: seen d b, looking at g; h is new, e is gone
set('blur', 'shuffle', L.filter(p => p.id !== 'e' && p.id !== 'h'), ['d', 'b', 'g', 'a', 'e', 'f', 'c'].map(i => [i]), 2); pfPhotos = L.filter(p => p.id !== 'e'); pfArrange(); r.shuffle = at();
set('blur', 'newest', L, L.map(p => [p.id]), 3); pfPhotos = [P('n', 'landscape'), ...L.slice(1)]; pfArrange(); r.newest = at();
// the photo on the screen is gone: the next one takes its place
set('blur', 'newest', L, L.map(p => [p.id]), 3); pfPhotos = L.filter(p => p.id !== 'd'); pfArrange(); r.gone = at();
// a pair loses its left photo: the right one stays and gets a new neighbour
const Q = 'pqrs'.split('').map(i => P(i, 'portrait')); set('collage', 'newest', Q, [['p', 'q'], ['r', 's']], 0); pfPhotos = Q.slice(1); pfArrange(); r.pair = at();
// hold: what is on the screen is left as it is, even a photo that could be paired now
set('collage', 'newest', Q, [['p'], ['q', 'r'], ['s']], 0); pfArrange({ hold: true }); r.hold = at(); pfArrange(); r.noHold = at();
set('blur', 'newest', L, L.map(p => [p.id]), 2); pfPhotos = []; pfArrange(); r.empty = at();
window.innerWidth = 800; window.innerHeight = 1280; set('collage', 'newest', [...Q, ...L.slice(0, 2)], [['p', 'q'], ['r', 's'], ['a'], ['b']], 1); pfArrange(); r.turned = at();
globalThis.out = r;
""")
        self.assertEqual(got['shuffle'], '2|d b g h a f c')
        self.assertEqual(got['newest'], '2|b c d n e f g h')
        self.assertEqual(got['gone'], '3|a b c e f g h')
        self.assertEqual(got['pair'], '0|q+r s')
        self.assertEqual(got['hold'], '0|p q+r s')
        self.assertEqual(got['noHold'], '0|p+q r+s')
        self.assertEqual(got['empty'], '0|')
        self.assertEqual(got['turned'], '2|p q r s a+b')

    def test_next_photos_are_held_and_used_once(self):
        got = self.js(('pfPhotoUrl', 'pfHoldNext', 'pfTake'), """
const pfPreload = (u, ms, track) => { asked.push(u.slice(-1) + (track ? '!' : '')); return Promise.resolve(bad.has(u.slice(-1)) ? { ok: false, img: null } : { ok: true, img: { u } }); };
const asked = [], bad = new Set(), r = {}, U = i => pfPhotoUrl({ id: i, remote: true });
pfSlides = [['a'], ['b', 'c'], ['d'], ['e']].map(s => ({ items: s.map(i => P(i, 'portrait', { remote: true })) }));
(async () => {
  pfHoldNext(); pfHoldNext(); r.held = asked.join(''); asked.length = 0;
  const b = await pfTake(U('b')), c = await pfTake(U('c')); r.used = [b.ok, c.ok, asked.join('')]; await pfTake(U('b')); r.onlyOnce = asked.join(''); asked.length = 0;
  pfIdx = 1; pfHoldNext(); pfIdx = 2; pfHoldNext(); r.moved = [asked.join(''), Array.from(pfReady.keys()).map(u => u.slice(-1)).join('')]; asked.length = 0;
  pfReady.clear(); bad.add('e'); pfHoldNext(); await null; bad.clear(); const e = await pfTake(U('e')); r.retry = [e.ok, asked.join('')];
  pfIdx = 3; pfHoldNext(); r.end = pfReady.size;
  globalThis.out = r;
})();
""")
        self.assertEqual(got['held'], 'bc')                     # asked for once although two callers want them held
        self.assertEqual(got['used'], [True, True, ''])         # shown without a second request
        self.assertEqual(got['onlyOnce'], 'b!')                 # an <img> can sit in one place only
        self.assertEqual(got['moved'], ['de', 'e'])             # photos that are no longer next are let go
        self.assertEqual(got['retry'], [True, 'ee!'])           # failed ahead of time: asked for again when its turn comes
        self.assertEqual(got['end'], 0)

    def test_other_voice_pages_survive_a_service_restart_too(self):
        self.assertIn('cdOpenSeq !== lastLocalCdOpenSeq', read('home'))
        self.assertIn('cdCloseSeq !== lastLocalCdCloseSeq', read('home'))
        self.assertIn('cdSeq !== lastCdOpenSeq', read('overlay'))
        self.assertIn('cdCloseSeq !== lastCdCloseSeq', read('overlay'))
        self.assertIn('seq !== lastSrvOpenSeq', read('overlay'))

    def test_page_details(self):
        src = read('home')
        show = fn(src, 'pfShowSlide')
        self.assertIn('box.appendChild(okPairs[i].res.img)', show)             # the held picture itself, not a second copy
        self.assertIn('if (!pfFailedCurrent) toast(', show)                     # one line per outage
        self.assertIn('last.includes(p.id)', show)
        load_fn = fn(src, 'pfLoadData')
        self.assertIn('pfArrange({ reshuffle: was.order !== pfSettings.order, hold: still })', load_fn)
        self.assertIn('隐藏哪一张？', src)
        self.assertIn('items.every(p => p.favorite)', fn(src, 'pfSyncControls'))
        self.assertRegex(src, r"\$\('pfPick'\)\?\.classList\.contains\('show'\)\) pfScheduleNext\(\)")


# ---------------------------------------------------------------- service and library
def photo_bytes(size=(400, 300), tint=90):
    import io
    from PIL import Image
    b = io.BytesIO()
    Image.new('RGB', size, (tint, 120, 160)).save(b, 'JPEG')
    return b.getvalue()


class Service(unittest.TestCase):
    def setUp(self):
        try:
            import aiohttp  # noqa: F401
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest('需要 aiohttp 和 Pillow')

    def test_voice_commands(self):
        from aiohttp.test_utils import TestClient, TestServer
        sys.path.insert(0, str(path_of('photos').parent))
        self.addCleanup(sys.path.remove, str(path_of('photos').parent))
        home = load('thinksmart_home_r101', path_of('service'))
        ph = load('thinksmart_photos_r101', path_of('photos'))

        async def go():
            with tempfile.TemporaryDirectory() as td:
                st = Path(td)
                pid = ph.ingest_photo_bytes(photo_bytes(), filename='a.jpg', home_state=st)['id']
                with mock.patch.object(home, 'STATE', st), mock.patch.object(home, 'CONFIG_PATH', st / 'config.json'), \
                        mock.patch.object(home, 'MSG_PATH', st / 'messages.json'), mock.patch.object(home, 'COUNTDOWN_PATH', st / 'countdowns.json'):
                    async with TestClient(TestServer(home.make_app())) as cli:
                        hdr = {'Host': '127.0.0.1:8095'}

                        async def tool(**b):
                            return await (await cli.post('/api/home/photos/tool', json=b, headers={**hdr, 'X-TS-Internal': '1'})).json()

                        async def inbox():
                            return await (await cli.get('/api/home/inbox', headers=hdr)).json()

                        box = await inbox()
                        self.assertGreater(box['photo_cmd_seq'], 1_700_000_000)          # never below a number the page has seen before a restart
                        self.assertFalse(box['photo_cmd_fresh'])                         # nothing was asked yet
                        rev0 = box['photo_rev']
                        self.assertGreaterEqual(rev0, 1)

                        for act in ('next', 'prev'):
                            r = await tool(action=act)
                            self.assertFalse(r['ok'])
                            self.assertIn('只有一张照片', r['text'])
                        self.assertEqual((await inbox())['photo_cmd_seq'], box['photo_cmd_seq'])

                        r = await tool(action='album', album='收藏')
                        self.assertFalse(r['ok'])
                        self.assertIn('还没有收藏的照片', r['text'])
                        self.assertEqual((await (await cli.get('/api/home/photos', headers=hdr)).json())['settings']['active_album'], '')

                        self.assertTrue((await (await cli.post('/api/home/photos/favorite', json={'id': pid, 'favorite': True}, headers=hdr)).json())['ok'])
                        lst = await (await cli.get('/api/home/photos', headers=hdr)).json()
                        self.assertEqual((lst['total_visible'], lst['favorite_count']), (1, 1))
                        self.assertEqual((await inbox())['photo_rev'], lst['rev'])       # the screensaver learns it from here
                        self.assertGreater(lst['rev'], rev0)

                        self.assertTrue((await tool(action='album', album='收藏'))['ok'])
                        now = await inbox()
                        self.assertEqual((now['photo_cmd_seq'], now['photo_cmd_action'], now['photo_cmd_album'], now['photo_cmd_fresh']), (box['photo_cmd_seq'] + 1, 'open', '__fav__', True))

        asyncio.run(go())

    def test_unreadable_library_is_never_overwritten(self):
        ph = load('thinksmart_photos_r101b', path_of('photos'))
        with tempfile.TemporaryDirectory() as td, self.assertLogs(ph.LOG, 'WARNING'):
            st = Path(td)
            pid = ph.ingest_photo_bytes(photo_bytes(), filename='a.jpg', home_state=st)['id']
            ix = st / 'photos' / 'index.json'
            good = ix.read_bytes()

            real = Path.read_text

            def busy(self, *a, **k):
                if self.name == 'index.json':
                    raise OSError(24, 'Too many open files')
                return real(self, *a, **k)

            with mock.patch.object(Path, 'read_text', busy):
                with self.assertRaises(ph.PhotoError) as e:
                    ph.update_settings({'interval': 30}, home_state=st)
                self.assertEqual(e.exception.status, 503)
                with self.assertRaises(ph.PhotoError):
                    ph.ingest_photo_bytes(photo_bytes(tint=10), filename='b.jpg', home_state=st)
            self.assertEqual(ix.read_bytes(), good)
            self.assertEqual([p['id'] for p in ph.list_playback(st)['photos']], [pid])

            ix.write_bytes(good[:len(good) // 2])                                         # half a file
            self.assertEqual(ph.list_playback(st)['photos'], [])
            ph.update_settings({'interval': 30}, home_state=st)
            aside = list((st / 'photos').glob('index.broken-*.json'))
            self.assertEqual([p.read_bytes() for p in aside], [good[:len(good) // 2]])
            self.assertNotIn('_unread', ix.read_text('utf-8'))
            self.assertEqual(json.loads(ix.read_text('utf-8'))['settings']['interval'], 30)


if __name__ == '__main__':
    unittest.main(verbosity=2 if os.environ.get('V') else 1)
