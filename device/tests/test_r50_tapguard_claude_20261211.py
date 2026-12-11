#!/usr/bin/env python3
"""Claude 2026-12-11：一次触摸只算一次（kiosk/web/tapguard.js）。

真屏上量到的毛病：按下就重画掉自己的按钮（工具箱「编辑排课」「排序删除」），手指抬起后 WebKitGTK 会在原处
再补一组「鼠标」按下、松开、点击，开关开了又关，大约一半点不动。
1. 把 tapguard.js 放进假的窗口里跑：手指按下被页面接管过，补来的那一组全部丢掉；普通按钮的点击、真鼠标、
   页面自己发的 click 照旧；下一次触摸不受上一次影响。
2. 外壳在每个本机页面的最前面放它，比键盘脚本早；文件没有时外壳照样能开。"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
DEV = pathlib.Path(__file__).resolve().parent.parent


def _first(env, live, repo):
    p = pathlib.Path(os.environ.get(env) or live)
    return p if p.exists() else DEV / repo


KIOSK_PY = _first('KIOSK_PY', '/usr/local/bin/thinksmart-kiosk.py', 'kiosk/thinksmart-kiosk.py')
GUARD_JS = _first('TAPGUARD_JS', '/usr/local/share/thinksmart-kiosk/tapguard.js', 'kiosk/web/tapguard.js')
JSC_MAC = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc'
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
    sys.stdout.write('NOENGINE')
    sys.exit(0)
ctx = JavaScriptCore.Context()
val = ctx.evaluate(open(sys.argv[1], encoding='utf-8').read() + '\\n__out', -1)
exc = ctx.get_exception()
sys.stdout.write('JSERROR ' + exc.get_message() if exc else val.to_string())
"""
WINDOW = r"""
var R = { fails: [], n: 0 }, T = 1000, L = [], seen = [], takes = false;
function check(ok, msg) { R.n++; if (!ok) R.fails.push(String(msg)); }
var performance = { now: () => T };
var addEventListener = (type, fn, cap) => { check(cap === true, type + ' 要在最外层先接到'); L.push([type, fn]); };
"""
CASES = r"""
// 发一个事件：先过防护，没被拦下才轮到页面。takes = 页面按下时接管（preventDefault）
function fire(type, pointerType, trusted) {
  const e = { type, pointerType, isTrusted: trusted !== false, cancelable: true, defaultPrevented: false, stopped: false,
    preventDefault() { this.defaultPrevented = true; }, stopImmediatePropagation() { this.stopped = true; } };
  for (const [t, fn] of L) if (t === type && !e.stopped) fn(e);
  if (e.stopped) return false;
  seen.push(type + '/' + (pointerType || ''));
  if (type === 'pointerdown' && takes) e.preventDefault();
  return true;
}
const GHOST = [['pointerdown', 'mouse'], ['mousedown', ''], ['pointerup', 'mouse'], ['mouseup', ''], ['click', 'mouse']];
function finger(hold) { fire('pointerdown', 'touch'); T += hold || 90; fire('pointerup', 'touch'); }
function after(ms) { T += ms; seen = []; for (const [t, p] of GHOST) { fire(t, p); T += 2; } return seen.length; }

takes = true; finger(); check(after(40) === 0, '按下已经处理过，补来的这一组一个都不能到页面：' + seen);
finger(900); check(after(5) === 0, '按得久一点也一样：' + seen);
finger(); check(after(700) === 0, '页面忙，补得晚一点也要拦：' + seen);
takes = false; finger(); check(after(6) === 5, '普通按钮靠这一组点击，不能拦：' + seen);
takes = true; finger(); T += 5000; seen = []; takes = false;
check(after(0) === 5, '过了很久才来的是真鼠标：' + seen);
takes = true; finger(); takes = false; T += 30; finger(); check(after(6) === 5, '上一次被接管，不影响下一次普通点击：' + seen);
takes = true; finger(); T += 30; fire('pointerdown', 'mouse');
check(fire('click', '', false), '页面自己发的 click 不拦');
takes = false; T += 4000; check(after(0) === 5 && after(50) === 5, '一直用鼠标也正常：' + seen);
// 手指抬起没送到页面（按钮已经不在了）：按下那次照样算数
takes = true; fire('pointerdown', 'touch'); T += 120; check(after(0) === 0, '没收到抬起也要拦：' + seen);
takes = true; fire('pointerdown', 'touch'); T += 60; fire('pointercancel', 'touch'); check(after(30) === 0, '手势取消以后也要拦：' + seen);
var __out = JSON.stringify(R);
"""


def run_js(src):
    """没有 JS 引擎返回 NOENGINE"""
    with tempfile.TemporaryDirectory(prefix='claude-r50-') as d:
        f = pathlib.Path(d) / 't.js'
        f.write_text(src, 'utf-8')
        for py in dict.fromkeys((sys.executable, '/usr/bin/python3')):
            if py and os.path.exists(py):
                r = subprocess.run([py, '-I', '-c', GI_EVAL, str(f)], capture_output=True, text=True, timeout=60)
                if r.stdout.strip() != 'NOENGINE':
                    return r.stdout.strip() or 'JSERROR ' + r.stderr[-400:]
        if not os.path.exists(JSC_MAC):
            return 'NOENGINE'
        f.write_text(src + 'print(__out);\n', 'utf-8')
        r = subprocess.run([JSC_MAC, str(f)], capture_output=True, text=True, timeout=60)
        return r.stdout.strip() or 'JSERROR ' + r.stderr[-400:]


class TapGuard(unittest.TestCase):
    def test_01_one_touch_counts_once(self):
        out = run_js(WINDOW + GUARD_JS.read_text('utf-8') + CASES)
        if out == 'NOENGINE':
            self.skipTest('没有 JavaScript 引擎')
        self.assertFalse(out.startswith('JSERROR') or not out, out[:400])
        r = json.loads(out)
        self.assertEqual(r['fails'], [])
        self.assertGreater(r['n'], 14)

    def test_02_first_script_on_every_local_page(self):
        s = KIOSK_PY.read_text('utf-8')
        self.assertIn("TAP_GUARD = SHARE + '/tapguard.js'", s)
        body = s[s.index('def sync_user_scripts():'):s.index('    sync_user_scripts()\n    view = ')]
        i, j, k = body.index('open(TAP_GUARD'), body.index('open(KEYBOARD'), body.index('ucm.remove_all_scripts()')
        self.assertTrue(k < i < j, '换脚本时先清空，再放防护，然后才是键盘')
        part = body[i:body.index('shell_body =')]
        self.assertIn('WebKit2.UserContentInjectedFrames.ALL_FRAMES', part)
        self.assertIn('WebKit2.UserScriptInjectionTime.START, kb_allow_list', part)
        self.assertIn('except OSError:', part, '文件没有时不能影响开机')


if __name__ == '__main__':
    unittest.main()
