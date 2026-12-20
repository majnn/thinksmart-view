#!/opt/thinksmart/client/current/.venv/bin/python
"""r89 (Claude, 2026-12-18): 画报主题的天气画报换成真照片。

用户 12-18：「画报主页的图片好丑。能不能找点好点的图片。」——原来没有相框照片（或后台选了「只用天气画报」）时，
铺的是代码画的山和湖。现在换成 18 张 Wikimedia Commons 精选风景照（CC BY / CC BY-SA）：

- 7 种天气 × 清晨/白天/傍晚/夜晚，每一格都有照片：没有单独照片的借同一种天气的另一张，再盖一层夜色 / 暗色；
- 照片在 home/web/wx/<天气>-<时段>.webp，至少 1920×1280（横屏 1.5 倍、竖屏 800×1280 都不放大），每张不超过 800 KB；
- 每张都署名：大屏左上角写「地方 / 摄影 作者 · 许可」，wx/CREDITS.md 里有 Commons 链接、许可链接和改动说明；
- 主页服务 /wx/{name}.webp 只认「字母-字母」这种名字，只给普通文件；gallery.js 换照片时改 ?v=；
- 照片打不开退回代码画的那套；新加的类名都带 gal- 前缀（主页有全局的 .wx 天气卡片和 .night / .dim，
  第一次写成 .wx 时署名框被天气卡片的样式撑成 326 宽、右对齐）。
"""
from __future__ import annotations

import json
import re
import struct
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
HOME_PY = (DEV_DIR / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
HOME_WEB = (DEV_DIR / 'home' / 'web') if IS_REPO else Path('/usr/local/share/thinksmart-home')
GALLERY_JS = HOME_WEB / 'gallery.js'
WX_DIR = HOME_WEB / 'wx'

KINDS = ('clear', 'partly', 'cloudy', 'rain', 'storm', 'snow', 'fog')
LICENSES = {'CC BY 2.0', 'CC BY 3.0', 'CC BY 4.0', 'CC BY-SA 3.0', 'CC BY-SA 4.0'}


def _webp_size(b: bytes) -> tuple[int, int]:
    assert b[:4] == b'RIFF' and b[8:12] == b'WEBP', 'not a WebP file'
    if b[12:16] == b'VP8X':
        return 1 + int.from_bytes(b[24:27], 'little'), 1 + int.from_bytes(b[27:30], 'little')
    if b[12:16] == b'VP8L':
        v = int.from_bytes(b[21:25], 'little')
        return 1 + (v & 0x3FFF), 1 + ((v >> 14) & 0x3FFF)
    if b[12:16] == b'VP8 ':
        w, h = struct.unpack('<HH', b[26:30])
        return w & 0x3FFF, h & 0x3FFF
    raise AssertionError('unknown WebP chunk')


def _photos(js: str) -> dict:
    body = js.split('const WX_PHOTO = {', 1)[1].split('};', 1)[0]
    out = {}
    for m in re.finditer(r"'([\w-]+)':\s*\{ place: '([^']+)', by: '([^']+)', lic: '([^']+)', l: '([^']+)', p: '([^']+)' \},", body):
        out[m.group(1)] = dict(place=m.group(2), by=m.group(3), lic=m.group(4), l=m.group(5), p=m.group(6))
    return out


def _pick(js: str) -> dict:
    body = js.split('const WX_PICK = {', 1)[1].split('};', 1)[0]
    return {m.group(1): re.findall(r"'([^']+)'", m.group(2)) for m in re.finditer(r'^\s*(\w+): \[([^\]]+)\],?$', body, re.M)}


class GalleryWxPhotoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = GALLERY_JS.read_text(encoding='utf-8')
        cls.photos = _photos(cls.js)
        cls.pick = _pick(cls.js)

    def test_01_every_scene_has_a_photo(self):
        self.assertEqual(len(self.photos), 18, '18 张照片，WX_PHOTO 每行的格式要能读出来')
        self.assertEqual(tuple(self.pick), KINDS, '7 种天气，顺序和代码画的那套一样')
        weather = re.search(r'const WEATHER = \{(.*?)\n  \};', self.js, re.S)
        self.assertIsNotNone(weather)
        self.assertEqual(set(re.findall(r'^\s{4}(\w+):\s+\{', weather.group(1), re.M)), set(KINDS), '照片表和备用画法的天气要一样')
        used = set()
        for kind, row in self.pick.items():
            self.assertEqual(len(row), 4, f'{kind}：清晨 / 白天 / 傍晚 / 夜晚')
            for ent in row:
                name, _, tint = ent.partition(':')
                self.assertIn(name, self.photos, ent)
                self.assertIn(tint, ('', 'night', 'dim'), ent)
                used.add(name)
        self.assertEqual(used, set(self.photos), '每张照片都用得上')
        # 有自己照片的格子直接用自己的
        for name in self.photos:
            kind, per = name.split('-')
            idx = ('dawn', 'day', 'dusk', 'night').index(per)
            self.assertEqual(self.pick[kind][idx], name, f'{name} 要用在 {kind} 的 {per}')

    def test_02_photo_files(self):
        files = sorted(p.name for p in WX_DIR.iterdir() if not p.name.startswith('.'))
        self.assertEqual(files, sorted([f'{n}.webp' for n in self.photos] + ['CREDITS.md']), 'wx/ 里只有用到的照片和署名文件')
        for name in self.photos:
            f = WX_DIR / f'{name}.webp'
            b = f.read_bytes()
            w, h = _webp_size(b[:40])
            self.assertGreaterEqual(h, 1280, f'{name}：竖屏 800×1280 不能放大')
            self.assertGreaterEqual(w, 1920, f'{name}：横屏 1.5 倍不能放大')
            self.assertLessEqual(w, 3000, name)
            self.assertTrue(60_000 < len(b) < 800_000, f'{name}：{len(b)} 字节')
            self.assertNotIn(b'EXIF', b[:4096], f'{name}：不带 EXIF')

    def test_03_credits_and_caption(self):
        credits = (WX_DIR / 'CREDITS.md').read_text(encoding='utf-8')
        for name, ph in self.photos.items():
            self.assertIn(ph['lic'], LICENSES, name)
            row = next((ln for ln in credits.splitlines() if ln.startswith(f'| `{name}.webp` |')), '')
            self.assertTrue(row, f'CREDITS.md 少了 {name}')
            self.assertIn(f"| {ph['by']} |", row, f'{name}：作者')
            self.assertIn(f"[{ph['lic']}](https://creativecommons.org/licenses/", row, f'{name}：许可和链接')
            self.assertIn('](https://commons.wikimedia.org/wiki/File:', row, f'{name}：Commons 原图页面')
            self.assertIn(f"| {ph['place']} |", row, f'{name}：地方')
        self.assertIn('改了什么', credits)
        self.assertIn('CC BY-SA 许可发布', credits, 'ShareAlike：改过的文件按同样的许可发布')
        # 大屏上的署名：地方 + 「摄影 作者 · 许可」，相框照片在放时让给照片自己的说明
        self.assertIn("cap.innerHTML = m ? `<em>${escH(m.place)}</em><span>摄影 ${escH(m.by)} · ${escH(m.lic)}</span>` : '';", self.js)
        self.assertRegex(self.js, r"function paintPosterCap\(\) \{\n\s+const cap = byId\('galCap'\);\n\s+if \(!cap \|\| photoShown\) return;")
        clear_layers = self.js.split('function clearPhotoLayers() {', 1)[1].split('\n  }', 1)[0]
        self.assertIn('paintPosterCap();', clear_layers, '相框照片停了，换回天气照片的署名')

    def test_04_crop_positions(self):
        for name, ph in self.photos.items():
            for key in ('l', 'p'):
                m = re.fullmatch(r'(\d{1,3})% (\d{1,3})%', ph[key])
                self.assertIsNotNone(m, f'{name}.{key} = {ph[key]}')
                self.assertTrue(all(0 <= int(v) <= 100 for v in m.groups()), f'{name}.{key}')
        css = re.search(r'const CSS = `(.*?)`;', self.js, re.S).group(1)
        self.assertIn('object-position: var(--lp, 50% 50%);', css)
        portrait = css.split('@media (orientation: portrait) {', 1)[1]
        self.assertIn('.gal-wimg { object-position: var(--pp, 50% 50%); }', portrait, '竖屏用每张单独挑的取景')
        # 竖屏左上角的署名和右上角的提示不叠在一起：24 + 说明 + 12 + 提示 + 24 ≤ 800
        cap_w = int(re.search(r'\.gal-cap \{ left: 24px; top: 24px; max-width: (\d+)px; \}', portrait).group(1))
        chip_w = int(re.search(r'\.gal-chip \{ max-width: (\d+)px; \}', portrait).group(1))
        self.assertLessEqual(24 + cap_w + 12 + chip_w + 24, 800)

    def test_05_class_names_stay_in_the_gallery_namespace(self):
        code = re.sub(r'/\*.*?\*/', '', self.js, flags=re.S)
        added = set(re.findall(r"classList\.(?:add|toggle|remove)\('([\w-]+)'", code))
        added |= {c for s in re.findall(r"className = `([^`]+)`", code) for c in re.findall(r'[\w-]+', re.sub(r'\$\{[^}]*\}', ' ', s))}
        added |= {c for s in re.findall(r"className = '([^']+)'", code) for c in s.split()}
        for c in ('gal-capwx', 'gal-wp', 'gal-wimg', 'gal-wt'):
            self.assertIn(c, added | set(re.findall(r"'(gal-[\w-]+)'", code)), c)
        self.assertEqual(added & {'wx', 'night', 'dim'}, set(), '主页有全局的 .wx / .night / .dim，画报的元素不能用这些名字')
        self.assertIn("pk.tint === 'night' ? 'gal-wtn' : 'gal-wtd'", code)

    def test_06_loading_and_fallback(self):
        self.assertRegex(self.js, r"const WX_VER = '\d{4}';")
        self.assertIn('img.src = `/wx/${pk.name}.webp?v=${WX_VER}`;', self.js)
        poster = self.js.split('function paintPoster(kind, per, W, H) {', 1)[1].split('\n  }\n', 1)[0]
        self.assertIn('img.onerror = () => {', poster)
        self.assertIn('wxFail[pk.name] = Date.now();', poster)
        self.assertEqual(poster.count('sceneSvg('), 2, '没有照片 / 照片打不开都退回代码画的那套')
        self.assertIn("if (slot === wxSlot && box.querySelector('.gal-wp')) return;", poster, '转屏不重新载照片')
        self.assertIn('img.decode().then(show, show)', poster, '解码好再淡入')
        refresh = self.js.split('function refreshScene(force) {', 1)[1].split('\n  }\n', 1)[0]
        self.assertIn('paintPoster(kind, per, W, H);', refresh)
        self.assertNotIn("byId('galScene').innerHTML = sceneSvg", self.js)

    def test_07_route(self):
        src = HOME_PY.read_text(encoding='utf-8')
        self.assertIn("app.router.add_get('/wx/{name}.webp', get_wx_photo)", src)
        m = re.search(r"wx_photo_re = re\.compile\(r'([^']+)'\)", src)
        self.assertIsNotNone(m)
        rx = re.compile(m.group(1))
        for name in self.photos:
            self.assertTrue(rx.fullmatch(name), name)
        for bad in ('../gallery', 'clear-day.webp', 'CLEAR-day', 'clear', 'clear-day/x', 'clear_day', 'a-b', '.clear-day'):
            self.assertIsNone(rx.fullmatch(bad), bad)
        handler = src.split('async def get_wx_photo(request):', 1)[1].split('\n    csp = (', 1)[0]
        for must in ("path = SHARE / 'wx' / f'{name}.webp'", 'st = path.lstat()', 'stat.S_ISREG(st.st_mode)',
                     "content_type='image/webp'", "'Cache-Control': 'public, max-age=604800'", 'etag_matches('):
            self.assertIn(must, handler, must)

    @unittest.skipIf(IS_REPO, '只在设备上：问一下正在跑的主页服务')
    def test_08_device_serves_the_photos(self):
        try:
            with urllib.request.urlopen('http://127.0.0.1:8095/wx/clear-day.webp?v=t', timeout=5) as r:
                body, ctype = r.read(), r.headers.get('Content-Type', '')
        except OSError as e:
            self.skipTest(f'主页服务没开：{e}')
        self.assertTrue(ctype.startswith('image/webp'), ctype)
        self.assertEqual(body, (WX_DIR / 'clear-day.webp').read_bytes())
        for bad in ('/wx/CREDITS.md', '/wx/..%2Fgallery.webp', '/wx/nope-nope.webp'):
            try:
                with urllib.request.urlopen('http://127.0.0.1:8095' + bad, timeout=5) as r:
                    self.fail(f'{bad} 不该给：{r.status}')
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 404, bad)


if __name__ == '__main__':
    unittest.main()
