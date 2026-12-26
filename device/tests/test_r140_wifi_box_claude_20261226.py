"""r140 (Claude, 2026-12-26): 在屏幕上连 Wi-Fi。GitHub 的 PR 35、36（morecrazyang）指出的两个毛病。

- 密码框带着 data-ts-num，屏幕键盘把它当数字框：只收数字和 . + -，字母、符号点了没反应；键盘收起时还会把它改成
  type=number，密码变成明文，末尾的点也会被删掉。
- 连上或忘记一个网络以后，列表没有重画：旧网络还写着「已连接」，按序号点选还会错开一位，点到别的网络。
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
DEV = TESTS_DIR.parent
IS_REPO = (DEV / 'xiaozhi-client' / 'web' / 'v2' / 'index.html').is_file()
V2 = DEV / 'xiaozhi-client' / 'web' / 'v2'


@unittest.skipUnless(IS_REPO, 'reads the pages of the source tree')
class WifiBoxTest(unittest.TestCase):
    def test_a_password_is_never_a_number(self):
        boxes = 0
        for p in sorted(DEV.rglob('*.html')) + sorted(DEV.rglob('*.js')):
            if 'node_modules' in p.parts:
                continue
            for tag in re.findall(r'<input\b[^>]*type="password"[^>]*>', p.read_text(encoding='utf-8', errors='replace')):
                boxes += 1
                self.assertNotIn('data-ts-num', tag, f'{p.relative_to(DEV)}: {tag[:120]}')
                self.assertNotRegex(tag, r'inputmode="(?:numeric|decimal|tel)"', f'{p.relative_to(DEV)}: {tag[:120]}')
        self.assertGreater(boxes, 5)
        wifi = re.search(r'<input id="wPw"[^>]*>', (V2 / 'index.html').read_text(encoding='utf-8')).group()
        self.assertIn('type="password"', wifi)
        self.assertIn('maxlength="64"', wifi)

    def test_the_list_is_drawn_again_when_its_networks_change(self):
        js = (V2 / 'app.js').read_text(encoding='utf-8')
        changes = [m.start() for m in re.finditer(r'wifi\.nets = wifi\.nets\.map\(', js)]
        self.assertEqual(len(changes), 2, '连接成功、忘记网络')
        for at in changes:
            after = js[at:at + 900]
            self.assertIn('renderNets();', after)
            self.assertLess(after.index('renderNets();'), after.index('renderWifiCard();'))
        close = js[js.index('function closeWifi()'):]
        close = close[:close.index('\n}\n')]
        self.assertIn('  renderNets();\n', close)


if __name__ == '__main__':
    unittest.main()
