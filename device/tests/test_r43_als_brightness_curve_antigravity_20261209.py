#!/opt/thinksmart-addons/venv/bin/python
"""Regression tests for R43: Calibrated ALS auto-brightness curve across all display daemons (2026-12-09)."""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

HERE = pathlib.Path(__file__).resolve().parent
IS_REPO = (HERE.parent / "kiosk" / "idle-blanker.py").is_file()
DEV_DIR = HERE.parent if IS_REPO else None

EXPECTED_CURVE = ((0.1, 0), (0.35, 25), (1.0, 45), (4.0, 70), (15.0, 100))


def _resolve(installed: str, repo_rel: str) -> pathlib.Path:
    if IS_REPO and DEV_DIR is not None:
        p = DEV_DIR / repo_rel
        if p.exists():
            return p
    return pathlib.Path(installed)


def _load_mod(name: str, path: pathlib.Path):
    for d in (_resolve("/usr/local/bin", "kiosk"), _resolve("/usr/local/bin", "system/bin"), path.parent):
        if str(d) not in sys.path:
            sys.path.insert(0, str(d))
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestAlsBrightnessCurve(unittest.TestCase):
    def test_01_all_five_daemons_share_exact_curve(self):
        literal = repr(EXPECTED_CURVE)
        targets = (
            ("/usr/local/bin/idle-blanker.py", "kiosk/idle-blanker.py"),
            ("/usr/local/bin/screen-wake-daemon.py", "system/bin/screen-wake-daemon.py"),
            ("/usr/local/bin/vcnl4200-proximity-daemon.py", "system/bin/vcnl4200-proximity-daemon.py"),
            ("/usr/local/bin/thinksmart-airplay.py", "system/bin/thinksmart-airplay.py"),
            ("/usr/local/bin/thinksmart-intercom.py", "intercom/thinksmart-intercom.py"),
        )
        for installed, rel in targets:
            p = _resolve(installed, rel)
            src = p.read_text(encoding="utf-8")
            self.assertIn(literal, src, f"Missing {literal} in {p}")

    def test_02_idle_blanker_anchors_and_monotonicity(self):
        ib = _load_mod("ts_r43_ib", _resolve("/usr/local/bin/idle-blanker.py", "kiosk/idle-blanker.py"))
        self.assertEqual(ib.AUTO_CURVE, EXPECTED_CURVE)

        # Anchors
        self.assertAlmostEqual(ib.lux_to_level(0.0), 0.0, places=3)
        self.assertAlmostEqual(ib.lux_to_level(0.1), 0.0, places=3)
        self.assertAlmostEqual(ib.lux_to_level(0.35), 25.0, places=3)
        self.assertAlmostEqual(ib.lux_to_level(1.0), 45.0, places=3)
        self.assertAlmostEqual(ib.lux_to_level(4.0), 70.0, places=3)
        self.assertAlmostEqual(ib.lux_to_level(15.0), 100.0, places=3)
        self.assertAlmostEqual(ib.lux_to_level(50.0), 100.0, places=3)

        # Exact PWM at key anchors (1400..4095)
        self.assertEqual(ib.lux_to_brightness(0.1), 1400)
        self.assertEqual(ib.lux_to_brightness(0.35), 1400 + round((4095 - 1400) * 0.25))
        self.assertEqual(ib.lux_to_brightness(1.0), 1400 + round((4095 - 1400) * 0.45))
        self.assertEqual(ib.lux_to_brightness(4.0), 1400 + round((4095 - 1400) * 0.70))  # 3287
        self.assertEqual(ib.lux_to_brightness(15.0), 4095)

        # Strict monotonicity across sweep
        samples = [0.05, 0.1, 0.2, 0.35, 0.6, 1.0, 2.0, 4.0, 8.0, 15.0]
        levels = [ib.lux_to_level(x) for x in samples]
        for a, b in zip(samples[1:], samples[2:]):
            self.assertLess(ib.lux_to_level(a), ib.lux_to_level(b), (a, b, levels))

    def test_03_wake_daemons_match_idle_blanker_pwm(self):
        ib = _load_mod("ts_r43_ib_cmp", _resolve("/usr/local/bin/idle-blanker.py", "kiosk/idle-blanker.py"))
        wake = _load_mod("ts_r43_wake", _resolve("/usr/local/bin/screen-wake-daemon.py", "system/bin/screen-wake-daemon.py"))
        prox = _load_mod(
            "ts_r43_prox",
            _resolve("/usr/local/bin/vcnl4200-proximity-daemon.py", "system/bin/vcnl4200-proximity-daemon.py"),
        )

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            hp = tdp / "thinksmart-screen.json"
            mp = tdp / "display.json"
            ap = tdp / "thinksmart-als.json"
            ub = tdp / "user_brightness"
            hp.write_text(json.dumps({"brightness": 36}), encoding="utf-8")
            mp.write_text(json.dumps({"auto": True, "anchor": 36}), encoding="utf-8")
            ub.write_text("2500\n", encoding="utf-8")

            orig_w = (wake.HINT_PATH, wake.MODE_PATH, wake.ALS_PATH, wake.USER_BRIGHTNESS_PATH, wake.should_wake_night_low)
            orig_p = (prox.HINT_PATH, prox.MODE_PATH, prox.ALS_RESULT, prox.USER_BRIGHTNESS_PATH, prox.should_wake_night_low)
            wake.HINT_PATH, wake.MODE_PATH, wake.ALS_PATH, wake.USER_BRIGHTNESS_PATH, wake.should_wake_night_low = (
                hp, mp, ap, ub, (lambda _n=None: False)
            )
            prox.HINT_PATH, prox.MODE_PATH, prox.ALS_RESULT, prox.USER_BRIGHTNESS_PATH, prox.should_wake_night_low = (
                hp, mp, ap, ub, (lambda _n=None: False)
            )
            try:
                for lux in (0.05, 0.35, 1.0, 4.0, 20.0):
                    ap.write_text(json.dumps({"lux": lux, "at": 1000.0}), encoding="utf-8")
                    expected_pwm = ib.lux_to_brightness(lux)
                    self.assertEqual(wake.read_wake_brightness(now=1002.0), expected_pwm, lux)
                    self.assertEqual(prox.read_wake_brightness(now=1002.0), expected_pwm, lux)
            finally:
                (
                    wake.HINT_PATH,
                    wake.MODE_PATH,
                    wake.ALS_PATH,
                    wake.USER_BRIGHTNESS_PATH,
                    wake.should_wake_night_low,
                ) = orig_w
                (
                    prox.HINT_PATH,
                    prox.MODE_PATH,
                    prox.ALS_RESULT,
                    prox.USER_BRIGHTNESS_PATH,
                    prox.should_wake_night_low,
                ) = orig_p


if __name__ == "__main__":
    unittest.main()
