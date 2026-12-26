"""Exercise the real blanker with a virtual clock, backlight and input stream."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'kiosk'))
import test_r45_screensaver_antigravity_20261210 as rig
from thinksmart_display import (idle_window, in_idle_window, normalize_screen_off,
                                normalize_screensaver, stored_rule)

NIGHT = [23 * 60, 390]
DAY = NIGHT[::-1]


class LocalRules(unittest.TestCase):
    def test_every_minute_and_boundary(self):
        for minute in range(1440):
            daytime = 390 <= minute < 1380
            self.assertEqual(in_idle_window(NIGHT, minute), not daytime)
            self.assertEqual(in_idle_window(DAY, minute), daytime)
            self.assertTrue(in_idle_window(None, minute))
            self.assertFalse(in_idle_window([0, 0], minute))
        for invalid in ('bad', [], [10], [0, False], [-1, 1], [0, 1440]):
            self.assertFalse(in_idle_window(invalid, 0))

    def test_old_devices_keep_their_own_choices(self):
        for on, minutes, style in ((True, 1, 'flip'), (False, 2, 'muse'), (False, 2, 'flip')):
            off = normalize_screen_off(dict(enabled=on, minutes=3))
            sv = normalize_screensaver(dict(enabled=False, minutes=minutes, style=style, night_skip=True))
            self.assertEqual((off['enabled'], off['minutes'], sv['enabled'], sv['minutes'], sv['style']),
                             (on, 3, False, minutes, style))
            self.assertIsNone(idle_window(off))
            self.assertIsNone(idle_window(sv))
            self.assertNotIn('night_skip', sv)
            self.assertEqual(idle_window(normalize_screen_off(off, dict(scheduled=True))), NIGHT)
            self.assertEqual(idle_window(normalize_screensaver(sv, dict(scheduled=True))), DAY)

    def test_invalid_or_corrupt_window_cannot_enable_all_day(self):
        for norm in (normalize_screen_off, normalize_screensaver):
            for invalid in ({'start': '12:60'}, {'end': 123}, {'end': '00:10', 'start': '00:10'},
                            {'scheduled': 1}, {'start': '2:00'}, {'start': '１２:３０'}, {'enabled': 'false'}):
                with self.assertRaises(ValueError):
                    norm(None, invalid)
                self.assertFalse(stored_rule(norm, invalid)['enabled'])
        for invalid in ({'brightness': 101}, {'brightness': True}, {'brightness_mode': 'broken'}):
            with self.assertRaises(ValueError):
                normalize_screensaver(None, invalid)


class DeviceLoop(unittest.TestCase):
    def simulate(self, start, events, *, init=3100, previous=None, lost=0, mono=1000.0, **overrides):
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            m, bl = rig._isolated_blanker(Path(tmp), init_bl=init)
            hint = dict(seq=1, hold=False, brightness=70, idle=180, idle_window=NIGHT, wake_at_end=True,
                        saver_after=120, saver_window=DAY, saver_style='flip', saver_night_skip=True)
            hint.update(overrides)
            path = Path(tmp) / 'thinksmart-screen-phase.json'
            if previous is not None:
                path.write_text(json.dumps(previous))
                m.HINT_PATH.write_text(json.dumps(hint))
            wall = time.mktime((2026, 12, 21, *start, 0, 0, 0, -1))
            changes, record = [], []

            def push(phase, **data):
                nonlocal lost
                if lost:
                    lost -= 1
                    return False
                changes.append(phase)
                return True

            def snap():
                phase = json.loads(path.read_text())
                record.append((phase['phase'], bl[0], phase.get('scheduled', False)))

            def event(step, action):
                def run(_m, _bl):
                    if step:
                        snap()
                    if isinstance(action, dict):
                        hint.update(action)
                    if not step or isinstance(action, dict):
                        m.HINT_PATH.write_text(json.dumps(hint))
                    if action == 'sunrise':
                        _m.SUNRISE_PATH.write_text(json.dumps({'start': time.time(), 'ramp': 120,
                                                               'hold': 5, 'max': 45}))
                        _m.drain.fs_event = True
                    if action == 'fail_light' or (isinstance(action, dict) and action.get('sysfs_error')):
                        # One transient sysfs error. The next tick can write again.
                        original = _m.set_brightness.side_effect

                        remaining = int(action.get('sysfs_error', 1)) if isinstance(action, dict) else 1

                        def fail_write(value):
                            nonlocal remaining
                            remaining -= 1
                            if not remaining:
                                _m.set_brightness.side_effect = original
                            return False
                        _m.set_brightness.side_effect = fail_write
                    if action == 'external':
                        _bl[0] = 10
                    if action == 'call':
                        _m.INTERCOM_FLAG_PATH.touch()
                    if action == 'airplay':
                        _m.MIRROR_FLAG_PATH.touch()
                    if action == 'hangup':
                        _m.INTERCOM_FLAG_PATH.unlink(missing_ok=True)
                        _m.MIRROR_FLAG_PATH.unlink(missing_ok=True)
                    return action == 'touch'
                return run

            steps = []
            for i, item in enumerate(events):
                dt, action = item if isinstance(item, tuple) else (item, None)
                steps.append((wall + dt, mono + dt, event(i, action)))
            with mock.patch.object(m, 'notify_screen_phase', side_effect=push):
                pauses = rig._drive(m, bl, wall, mono, steps, als_readings=lambda: 0.01)
            snap()
            self.transitions, self.pauses, self.snapshots = changes, pauses, record
            self.final_state = json.loads(path.read_text())
            return [r[0] for r in record]

    def test_saver_never_adds_to_off_delay(self):
        seq = self.simulate((13, 0), [0, 119, 120, 179, 180, 181, 240], idle_window=None)
        self.assertEqual(seq, ['awake', 'awake', 'saver', 'saver', 'blank', 'blank', 'blank'])
        self.assertEqual(self.snapshots[-1][1], 0)
        self.assertIn((True, True), self.pauses)
        self.assertEqual(self.pauses.count((False, False)), 1)
        self.assertNotIn((False, True), self.pauses)  # music doesn't need a renderer clock pulse

    def test_off_wins_before_or_at_saver_deadline(self):
        for wait in (60, 120):
            self.assertEqual(self.simulate((13, 0), [0, wait, 900], idle_window=None, idle=wait),
                             ['awake', 'blank', 'blank'])
            self.assertNotIn('saver', self.transitions)

    def test_enter_night_from_long_idle_no_flash(self):
        self.assertEqual(self.simulate((22, 30), [0, 120, 1799, 1800, 5400, 28799, 28800]),
                         ['awake', 'saver', 'saver', 'blank', 'blank', 'blank', 'saver'])
        self.assertEqual(self.transitions, ['saver', 'blank', 'saver'])
        self.assertEqual(self.snapshots[-1], ('saver', 1400, False))

    def test_use_at_2259_and_night_touch(self):
        self.assertEqual(self.simulate((22, 59), [0, 60, 120, 179, 180, (7200, 'touch'), 7379, 7380]),
                         ['awake', 'awake', 'awake', 'awake', 'blank', 'awake', 'awake', 'blank'])

    def test_manual_external_and_opt_out_do_not_wake(self):
        for manual in ('external', {'blank_seq': 5}):
            self.assertEqual(self.simulate((6, 20), [0, (10, manual), 600, 760]), ['awake','blank','blank','blank'])
        self.assertEqual(self.simulate((6, 20), [0, 180, (330, {'blank_seq': 7}), 600])[-1], 'blank')
        self.assertEqual(self.simulate((6, 20), [0, 180, 600], wake_at_end=False)[-1], 'blank')
        self.assertEqual(self.simulate((6, 20), [0, 180, 600], saver_after=0)[-1], 'awake')

    def test_auto_wake_survives_service_restart_but_manual_dark_stays(self):
        for ours in (True, False):
            seq = self.simulate((6, 25), [0, 299, 300], init=0, previous=dict(phase='blank', scheduled=ours))
            self.assertEqual(seq, ['blank', 'blank', 'saver' if ours else 'blank'])

    def test_legacy_blank_and_manual_power_off_do_not_pulse_or_auto_wake(self):
        for init, event in ((10, None), (3000, {'blank_seq': 12}), (3000, 'external')):
            seq = self.simulate((6, 28), [0, (1, event), 61, 120, (130, 'touch')], init=init,
                                previous=dict(phase='blank') if init == 10 else None)
            self.assertEqual(seq[1:], ['blank', 'blank', 'blank', 'awake'])
            self.assertEqual(self.snapshots[1:4], [('blank', 0, False)] * 3)
            self.assertNotIn((False, True), self.pauses)

    def test_2330_window_for_three_displays(self):
        night = idle_window(normalize_screen_off(None, dict(scheduled=True, start='23:30', end='06:30')))
        self.assertEqual(night, [1410, 390])
        # Saver disabled, long daytime idle, night wake by touch and an exact 3 minute timeout.
        phases = self.simulate((23, 0), [0, 1799, 1800, (1900, 'touch'), 2079, 2080, 26999, 27000, 43200],
                               saver_after=0, idle_window=night)
        self.assertEqual(phases, ['awake','awake','blank','awake','awake','blank','blank','awake','awake'])
        self.assertEqual(self.simulate((23, 29), [0, 60, 179, 180], saver_after=0, idle_window=night),
                         ['awake','awake','awake','blank'])

    def test_day_dark_and_disabled_off(self):
        for style in ('black', 'classic', 'flip', 'market', 'muse', 'photo'):
            self.assertEqual(self.simulate((12, 0), [0, 120, 2000], saver_style=style), ['awake','saver','saver'])
            self.assertGreater(self.snapshots[-1][1], 10)
        self.assertEqual(self.simulate((22, 55), [0, 120, 300, 7200], idle=0), ['awake','saver','awake','awake'])

    def test_held_display_and_style_switch(self):
        seq = self.simulate((23, 30), [0, (160, {'hold': True}), 300, (301, {'hold': False}), 480, 481])
        self.assertEqual(seq, ['awake']*5+['blank'])
        seq = self.simulate((23, 30), [0, (170, 'call'), 500, (501, 'hangup'), 679, 681])
        self.assertEqual(seq, ['awake']*5+['blank'])
        self.assertEqual(self.simulate((13, 0), [0, 120, (160, {'saver_style':'black'}), 180], idle_window=None),
                         ['awake','saver','saver','blank'])

    def test_changes_to_saver_delay_apply_without_postponing_screen_off(self):
        # Extending the delay removes an early saver, not the original screen-off deadline.
        seq = self.simulate((13, 0), [0, 120, (125, {'saver_after': 300}), 179, 180], idle_window=None)
        self.assertEqual(seq, ['awake','saver','awake','awake','blank'])
        self.assertEqual(self.simulate((13, 0), [0, (50, {'saver_preview_seq': 1}),
                         (55, {'saver_after': 300}), 229, 230], idle_window=None),
                         ['awake','saver','saver','saver','blank'])

    def test_full_screen_photo_suppresses_only_automatic_saver(self):
        seq = self.simulate((13, 0), [0, 120, (128, {'saver_suspended': True}), 179, 180],
                            idle_window=None)
        self.assertEqual(seq, ['awake','saver','awake','awake','blank'])
        self.assertEqual(self.snapshots[2][1], self.snapshots[0][1])
        self.assertEqual(self.simulate((6, 20), [0, 180, 600, 720], saver_suspended=True),
                         ['awake','blank','awake','awake'])
        self.assertEqual(self.simulate((13, 0), [0, 120, (125, {'saver_preview_seq': 2})],
                                      saver_suspended=True), ['awake','awake','saver'])

    def test_ui_release_starts_a_full_delay(self):
        # No touches while the focus timer runs. The release is between two sensor polls.
        seq = self.simulate((23, 40), [0, 300, (305, {'ui_hold': False}), 480, 484, 485], ui_hold=True)
        self.assertEqual(seq, ['awake'] * 5 + ['blank'])

    def test_projection_or_call_release_preserves_voice_hold(self):
        # Call and projection services also write hold. A killed service may only
        # remove the marker. Its old hint cannot keep the screen lit forever.
        for why in ('call', 'airplay'):
            seq = self.simulate((23, 40), [0, (130, why), (131, {'hold': True, 'client_hold': False, 'why': why}),
                                           320, (325, 'hangup'), 504, 505])
            self.assertEqual(seq, ['awake'] * 6 + ['blank'])
        seq = self.simulate((23, 40), [0, (110, 'call'), (120, {'client_hold': True, 'hold': True}),
            (300, 'hangup'), (301, {'hold': False, 'why': 'call'}), 690, (700, {'client_hold': False}),
            879, 880])
        self.assertEqual(seq, ['awake'] * 8 + ['blank'])

    def test_no_premature_resume_if_wake_rule_is_corrupt(self):
        self.assertEqual(self.simulate((6, 20), [0, 180, (185, {'idle_window': [2000, 390]}), 200]),
                         ['awake', 'blank', 'blank', 'blank'])

    def test_wake_failure_preserves_scheduled_blank_for_retry(self):
        for wait, phase in [(0, 'awake'), (120, 'saver')]:
            with self.subTest(wait=wait):
                seq = self.simulate((6, 20), [0, 180, (600, 'fail_light'), 601, 610], saver_after=wait)
                self.assertEqual(self.snapshots[2], ('blank', 0, True))
                self.assertEqual(seq, ['awake', 'blank', 'blank', phase, phase])
                self.assertEqual(self.transitions, ['blank', phase])
                self.assertGreater(self.snapshots[-1][1], 10)

    def test_manual_off_cancels_scheduled_retry(self):
        seq = self.simulate((6, 20), [0, 180, (600, 'fail_light'), (601, {'blank_seq': 1}), 620])
        self.assertEqual(seq, ['awake', 'blank', 'blank', 'blank', 'blank'])
        self.assertEqual(self.snapshots[-1], ('blank', 0, False))
        self.assertEqual(self.transitions, ['blank'])

    def test_old_call_snapshot_does_not_replay_wake_on_restart(self):
        for scheduled in (True, False):
            seq = self.simulate((6, 25), [0, 20, 300], init=0, hold=True, client_hold=False,
                                previous=dict(phase='blank', scheduled=scheduled))
            self.assertEqual(seq, ['blank', 'blank', 'saver' if scheduled else 'blank'])

    def test_failed_preview_keeps_original_blank_and_wake_rule(self):
        for scheduled in (True, False):
            seq = self.simulate((6,20), [0, 180 if scheduled else (180, {'blank_seq': 1}),
                (240, {'saver_preview_seq': 2, 'sysfs_error': True}), 245, 600], saver_after=0)
            self.assertEqual(self.snapshots[2], ('blank', 0, scheduled))
            self.assertEqual(seq[-1], 'awake' if scheduled else 'blank')
            self.assertNotIn('saver', self.transitions)

    def test_missed_phase_is_retried_without_replaying_old_commands(self):
        self.simulate((12,0), [0, 120, 122, 124, 128], lost=2)
        self.assertEqual(self.transitions, ['saver'])
        self.simulate((12,0), [0, 120, (121, 'touch'), 124], lost=1)
        self.assertEqual(self.transitions, ['awake'])
        self.simulate((12,0), [0, 120, 180, 181, 182], lost=1, idle_window=None)
        self.assertEqual(self.transitions, ['blank'])
        self.simulate((6,29), [0, 60, 62, 63], init=0, previous=dict(phase='blank',scheduled=True),
                      lost=1, saver_after=0)
        self.assertEqual(self.transitions, ['awake'])

    def test_saver_backlight_recovers_without_delaying_power_off(self):
        seq = self.simulate((12,0), [0, (120,'fail_light'), 122, 180], idle_window=None)
        self.assertEqual(self.snapshots[2], ('saver', 1400, False))
        self.assertEqual(seq[-1], 'blank')
        self.simulate((12,0), [0,120,(125,{'saver_after':0, 'sysfs_error':True}),127])
        self.assertEqual(self.snapshots[-1], self.snapshots[0])

    def test_sunrise_resumes_renderer_and_releases_scheduled_blank(self):
        seq = self.simulate((6,20), [0,180,(240,'sunrise'), 300, 366, 600], saver_after=0)
        self.assertEqual(seq[:4], ['awake', 'blank', 'awake', 'awake'])
        self.assertEqual(self.snapshots[2][2], False)
        self.assertGreater(self.snapshots[2][1], 10)
        self.assertEqual(self.transitions[:2], ['blank','awake'])

    def test_restart_keeps_original_idle_deadlines(self):
        # Feed the next instance the tmpfs record from the previous run.
        self.simulate((6, 20), [0, 180])
        saved = self.final_state
        seq = self.simulate((6, 29), [0, 60, 61], init=0, previous=saved, mono=1540)
        self.assertEqual(seq, ['blank', 'saver', 'saver'])
        self.assertEqual(self.transitions, ['saver'])
        self.simulate((13, 0), [0, 120], idle_window=None)
        saved = self.final_state
        self.assertEqual(saved['phase'], 'saver')
        # 165 seconds have elapsed on the same monotonic clock.
        seq = self.simulate((13, 2), [0, 14, 15], init=1400, previous=saved, idle_window=None, mono=1165)
        self.assertEqual(seq, ['saver', 'saver', 'blank'])
        self.assertEqual(self.transitions, ['saver', 'blank'])
        self.assertEqual(self.snapshots[0][1], 1400)

    def test_restart_after_swipe_keeps_saver_until_the_new_idle_deadline(self):
        self.simulate((12, 0), [0, 120, (130, {'saver_keep_seq': 3})], idle_window=None)
        seq = self.simulate((12, 3), [0, 100, 129, 130], init=1400, previous=self.final_state,
                            mono=1180, idle_window=None, saver_keep_seq=3)
        self.assertEqual(seq, ['saver', 'saver', 'saver', 'blank'])

    def test_restart_drops_stale_saver_and_does_not_replay_preview(self):
        self.simulate((13, 0), [0, 120], idle_window=None)
        saved = self.final_state
        for change in ({'activity_seq': 8}, {'idle_since': 1800}, {'idle_since': False},
                       {'preview': True}, {'idle_since': -100}):
            seq = self.simulate((13, 2), [0, 5], init=1400, previous={**saved, **change},
                                idle_window=None, mono=1165)
            self.assertEqual(seq, ['awake', 'awake'])
            self.assertEqual(self.transitions, ['awake'])
        self.assertEqual(self.simulate((13, 2), [0, 14, 15], init=1400, previous=saved,
                         idle_window=None, mono=1165, saver_after=0), ['awake', 'awake', 'blank'])

    def test_coalesced_commands_only_apply_the_latest(self):
        # The watcher may see only the last rename. Do not briefly wake a
        # dark panel on the way to preview, or replay on a settings edit.
        for newest, expected in [('seq', 'awake'), ('blank_seq', 'blank'), ('saver_preview_seq', 'saver')]:
            for older in ('seq', 'blank_seq', 'saver_preview_seq'):
                if newest == older:
                    continue
                with self.subTest(newest=newest, older=older):
                    self.simulate((6, 20), [0, 180, (190, {older: 21, newest: 22}),
                                  (191, {'brightness': 76}), 192], saver_after=0)
                    self.assertEqual(self.snapshots[-1][0], expected)
                    self.assertFalse(self.snapshots[-1][2])
                    self.assertEqual(self.transitions, ['blank'] + ([] if expected == 'blank' else [expected]))

    def test_manual_request_at_deadline_does_not_become_a_morning_wake(self):
        for errors in (1, 2, 3, 4):
            with self.subTest(errors=errors):
                self.simulate((6, 20), [0, (180, {'blank_seq': 7, 'sysfs_error': errors}),
                                       181, 183, 187, 600], saver_after=0)
                self.assertEqual(self.snapshots[-1], ('blank', 0, False))
                self.assertEqual(self.transitions, ['blank'])

    def test_power_off_failure_never_replays_over_new_activity(self):
        failure = {'blank_seq': 7, 'sysfs_error': 2}
        self.simulate((6, 20), [0, (180, failure), (180.5, 'touch'), 182, 360, 361, 600], saver_after=0)
        self.assertEqual(self.snapshots[1:5], [self.snapshots[0]] * 4)
        self.assertEqual(self.snapshots[5], ('blank', 0, True))
        self.assertEqual(self.snapshots[-1][0], 'awake')
        self.assertEqual(self.simulate((12, 0), [0, (20, failure), 21, 23, 300], saver_after=0),
                         ['awake'] * 5)
        self.assertEqual(self.simulate((6, 20), [0, (180, failure), (181, {'idle': 0}), 185, 600],
                                       saver_after=0), ['awake'] * 5)

    def test_auto_blank_failure_backs_off_and_stops_at_end_of_window(self):
        self.simulate((6, 20), [0, (180, {'sysfs_error': 2}), 180.5, 181, 182, 183, 600], saver_after=0)
        self.assertEqual(self.snapshots[4][0], 'awake')
        self.assertEqual(self.snapshots[5], ('blank', 0, True))
        self.assertEqual(self.simulate((6, 26), [0, (239.5, 'fail_light'), 240, 241], saver_after=0),
                         ['awake'] * 4)

    def test_interactive_wake_retries_without_replaying_after_manual_off(self):
        self.simulate((6, 20), [0, 180, (185, {'seq': 22, 'sysfs_error': True}), 186,
                               (187, {'blank_seq': 23}), 190, 600], saver_after=0)
        self.assertEqual(self.snapshots[3][0], 'awake')
        self.assertEqual(self.snapshots[-1], ('blank', 0, False))
        self.assertEqual(self.transitions, ['blank', 'awake', 'blank'])

    def test_live_alarm_hold_retries_without_a_second_wake_command(self):
        for attempt in ({'seq': 12, 'sysfs_error': 3}, {}):
            # A failed hint file write is retried with the hold, not a new seq.
            alarm = dict(attempt, client_hold=True, hold=True, why='alarm')
            seq = self.simulate((23, 40), [0, 180, (181, alarm), 182, 185, 190, 240,
                                (250, {'client_hold': False, 'hold': False}), 429, 430], saver_after=0)
            self.assertEqual(seq[-5:], ['awake'] * 4 + ['blank'])
            self.assertEqual(self.snapshots[5][2], False)
            self.assertGreater(self.snapshots[5][1], 10)

    def test_preview_rejected_during_sunrise_corrects_the_page(self):
        # The client sends an optimistic preview to the page.
        self.simulate((6, 20), [0, (1, 'sunrise'), (3, {'saver_preview_seq': 21}), 11, 140], saver_after=0)
        self.assertEqual(self.transitions, ['awake'])
        self.assertTrue(all(s[0] == 'awake' for s in self.snapshots))

    def test_adjust_brightness_then_return_to_original(self):
        self.simulate((12, 0), [0, 120, (125, {'saver_level': 45}), (135, {'saver_level':'system'}),
                                 (140, {'saver_level':0}), (150,'touch')])
        self.assertEqual([x[1] for x in self.snapshots], [3286, 1400, 2613, 3286, 1400, 3286])


if __name__ == '__main__':
    unittest.main()
