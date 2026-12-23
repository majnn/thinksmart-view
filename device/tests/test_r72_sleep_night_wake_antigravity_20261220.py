#!/usr/bin/env python3
"""Regression tests for sleep-mode night-view wake & screen-wake /run/user access (2026-12-20)."""

import os
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
OVERRIDE_PATH = pathlib.Path(
    os.environ.get(
        'SCREEN_WAKE_OVERRIDE',
        str(REPO_ROOT / 'device/configs/systemd-system/screen-wake.service.d/override.conf'),
    )
)
OVERLAY_PATH = pathlib.Path(
    os.environ.get(
        'HOME_OVERLAY_JS',
        str(REPO_ROOT / 'device/monitor/web/home_overlay.js'),
    )
)
HOME_HTML_PATH = pathlib.Path(
    os.environ.get(
        'HOME_INDEX_HTML',
        str(REPO_ROOT / 'device/home/web/index.html'),
    )
)


class SleepNightWakeTests(unittest.TestCase):
    def test_01_screen_wake_override_exposes_run_user(self):
        txt = OVERRIDE_PATH.read_text(encoding='utf-8')
        # systemd 255+ ProtectHome=yes mounts /run/user inaccessible, breaking
        # /run/user/1000/thinksmart-night-view, thinksmart-screen.json and thinksmart-display.sock.
        self.assertNotRegex(txt, r'(?m)^\s*ProtectHome\s*=\s*(yes|true|read-only|tmpfs)\s*$')
        self.assertRegex(txt, r'(?m)^\s*ProtectHome\s*=\s*no\s*$')
        self.assertRegex(txt, r'(?m)^\s*InaccessiblePaths\s*=.*-/home.*-/root')
        self.assertIn('ProtectSystem=strict', txt)
        self.assertIn('MemoryMax=64M', txt)
        self.assertIn('TasksMax=16', txt)

    def test_02_overlay_notifies_home_on_blank_to_awake(self):
        js = OVERLAY_PATH.read_text(encoding='utf-8')
        m = re.search(
            r"(?:else )?if \(prevPhase === 'blank'(?: && svPhase !== 'blank')?\) \{([\s\S]{0,600})\}",
            js,
        )
        self.assertIsNotNone(m, 'blank->awake transition block missing in home_overlay.js')
        block = m.group(1)
        self.assertIn("svPhase === 'awake'", block)
        self.assertIn("screenWake: true", block)

    def test_03_home_night_view_reveals_controls_and_guards_wake_tap(self):
        html = HOME_HTML_PATH.read_text(encoding='utf-8')
        self.assertIn('function ntOnScreenWake()', html)
        self.assertIn('if (d.screenWake) ntOnScreenWake();', html)
        m = re.search(r'function ntOnScreenWake\(\) \{([\s\S]{0,400})\}', html)
        self.assertIsNotNone(m)
        body = m.group(1)
        self.assertIn('ntWakeCtlUntil = monoNow() + 1800', body)
        self.assertIn('ntShowCtl(true)', body)
        self.assertIn('ntArmOff(20000)', body)
        # Ensure waking tap does not immediately hide the just-shown controls
        self.assertIn('if (ntCtlOn && monoNow() < ntWakeCtlUntil)', html)


if __name__ == '__main__':
    unittest.main()
