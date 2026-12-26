#!/opt/thinksmart/client/current/.venv/bin/python
"""2026-12-23 Claude（r110）：声音通道停了，先就地救活，不再一停就把整个语音程序重启（重启有 16～30 秒叫不醒）。

声音系统（PipeWire）靠一次次「叫醒」让我们的程序去取、去放声音。偶尔有一次叫醒丢了，它以为已经叫过，再也不叫第二次：
通道看着还开着，其实已经死了。8 寸屏大约每天一次。

第一道  晚了 0.3 秒左右就替它补发一次叫醒。喇叭由麦克风那边看着，麦克风由喇叭那边看着；整个程序一起停顿时不乱发
第二道  3 秒还没动静：只把死掉的那条通道关掉重开，另一条不停；再看一眼确实还死着才动手
第三道  十几秒都救不回来，或者 5 分钟里反复死，才像以前那样退出重启；重启也没用时留着页面和屏幕，隔一阵再试
        （以前这一步有漏洞：通道开着但没声音时，永远轮不到再试）

全部用假的声音系统，不碰麦克风、喇叭和在跑的服务。在 Linux 上另外用真的线程和真的叫醒机制走一遍。
"""
from __future__ import annotations

import __future__
import ast
import asyncio
import contextlib
import functools
import importlib
import json
import logging
import math
import os
from pathlib import Path
import platform
import select
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parent.parent
IS_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()
CLIENT = ((DEV / 'xiaozhi-client') if IS_REPO else Path('/opt/thinksmart/client/current')) / 'thinksmart_client'

try:
    import numpy as np
except ImportError:
    np = None


class NoEcho:
    """The echo canceller's place: nothing plays in these tests that would have to be taken out."""
    _far_pending, _linear_far, linear = 0, (), None

    def __init__(self, *_rates):
        pass

    def feed_far(self, *_a, **_k):
        pass

    def skip_far(self):
        pass

    def process_near(self, block, **_k):
        self.linear = block
        return block


def load_audio():
    """The client's audio.py with its real mixer; the sound library, the resampler and the echo canceller need the device."""
    name = 'r110_client'
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(CLIENT)]
    aec = types.ModuleType(f'{name}.aec')
    aec.Aec = NoEcho
    with mock.patch.dict(sys.modules, {name: pkg, aec.__name__: aec, 'soxr': types.ModuleType('soxr'),
                                       'sounddevice': types.ModuleType('sounddevice')}):
        return importlib.import_module(f'{name}.audio')


@functools.lru_cache
def watch_code():
    """The part of the client that watches the sound: some methods of Client and the AUDIO_ constants."""
    tree = ast.parse((CLIENT / 'app.py').read_text('utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Client')
    keep = {'_audio_stall_path', '_read_stall_restarts', '_write_stall_restarts', '_clear_stall_state', '_handle_audio_stall',
            '_watch_audio', '_open_audio', '_revive_audio', '_try_recover_audio', '_on_audio_healthy', 'health'}
    cls.body, cls.bases = [n for n in cls.body if getattr(n, 'name', '') in keep], []
    assert {n.name for n in cls.body} == keep
    body = [n for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', '').startswith('AUDIO_')] + [cls]
    return compile(ast.Module(body, []), 'app.py', 'exec', __future__.annotations.compiler_flag)


def load_watch(exits, **constants):
    fake_os = types.ModuleType('os')
    fake_os.__dict__.update({**os.__dict__, '_exit': exits.append})
    ns = {'asyncio': asyncio, 'contextlib': contextlib, 'json': json, 'log': logging.getLogger('r110.app'), 'math': math,
          'os': fake_os, 'Path': Path, 'time': time}
    exec(watch_code(), ns)
    assert set(constants) <= set(ns), constants
    ns.update(constants)
    return ns


class Clock:
    """The test's own time."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class Ended(Exception):
    pass


class End:
    """The last block for the worker: a thread may leave by SystemExit without a word."""

    def __len__(self):
        raise SystemExit


class Plain:
    """A stream that only notes what is done to it."""

    def __init__(self, callback=None, blocksize=0, channels=1, **_kw):
        self.callback, self.blocksize, self.channels, self.did, self.active = callback, blocksize, channels, [], False

    def start(self):
        self.did.append('start')
        self.active = True

    def stop(self):
        self.did.append('stop')
        self.active = False

    def abort(self):
        self.did.append('abort')
        self.active = False

    def close(self):
        self.did.append('close')


def silence(blocksize, channels):
    return np.zeros((blocksize, channels), dtype=np.float32)


@unittest.skipIf(np is None, 'numpy missing')
class LostWakeUp(unittest.TestCase):
    """First step, on a clock of its own: who is sent a wake-up, when, and what the log says."""

    @classmethod
    def setUpClass(cls):
        cls.A = load_audio()

    def setUp(self):
        self.clock = Clock()
        self.A.time = self.clock
        self.A.sd = types.SimpleNamespace(RawInputStream=Plain, RawOutputStream=Plain)
        self.audio = self.A.Audio(lambda *_a: None)
        self.audio._work, work = (lambda: None), self.audio._work   # (no worker thread: the test runs its loop itself)
        self.audio.start()
        self.audio._work = work
        self.ends = {}
        for which in (self.A.MIC, self.A.SPEAKER):
            r, w = os.pipe()
            os.set_blocking(r, False)
            self.addCleanup(os.close, r)
            self.addCleanup(os.close, w)
            self.ends[which] = (r, w)
            self.audio._tids[which] = which
        self.A._poll_fd = lambda tid: self.ends[tid][1] if tid is not None else None
        self.sent = []    # (which, when)

    def mic(self):
        self.audio._in_cb(np.zeros((320, 1), dtype=np.float32).tobytes(), 320, None, None)

    def speaker(self):
        self.audio._out_cb(silence(960, 2), 960, None, None)

    def run_for(self, seconds, *, mic=lambda now: True, speaker=lambda now: True):
        """Both callbacks every 20 ms as long as these functions of the time say so; the worker's loop is the real one."""
        end, test = self.clock.now + seconds, self

        class Turn:
            def get(self):
                while True:
                    if test.clock.now >= end:
                        raise Ended
                    test.clock.now = round(test.clock.now + 0.02, 6)
                    for which, (r, _w) in test.ends.items():
                        with contextlib.suppress(BlockingIOError):
                            data = os.read(r, 64)
                            test.assertEqual(data, (1).to_bytes(8, sys.byteorder))   # exactly one, as an eventfd wants it
                            test.sent.append((which, round(test.clock.now - test.begin, 2)))
                    if speaker(test.clock.now - test.begin):
                        test.speaker()
                    if mic(test.clock.now - test.begin):
                        test.audio.last_mic = test.clock.now
                        return np.zeros(320, dtype=np.float32).tobytes()

            def qsize(self):
                return 0

        self.begin = getattr(self, 'begin', self.clock.now)
        self.audio._q = Turn()
        with self.assertRaises(Ended):
            self.audio._work()

    def test_the_microphone_side_wakes_the_speaker(self):
        woken = lambda now: now <= 1 or bool(self.sent)
        with self.assertLogs(self.A.log, 'WARNING') as said:
            self.run_for(4, speaker=woken)
        self.assertEqual([w for w, _ in self.sent], [self.A.SPEAKER])
        self.assertAlmostEqual(self.sent[0][1], 1.4, delta=0.05)   # 0.25 s late, looked at again after 0.1 s
        self.assertEqual(len(said.output), 1, said.output)
        self.assertIn('speaker: no callback for 0.4 s, sent it a wake-up: it runs again', said.output[0])
        self.assertIsNone(self.audio.stalled())

    def test_the_speaker_side_wakes_the_microphone(self):
        woken = lambda now: now <= 1 or bool(self.sent)
        with self.assertLogs(self.A.log, 'WARNING') as said:
            self.run_for(4, mic=woken)
        self.assertEqual([w for w, _ in self.sent], [self.A.MIC])
        self.assertAlmostEqual(self.sent[0][1], 1.4, delta=0.05)
        self.assertEqual(len(said.output), 1, said.output)
        self.assertIn('microphone: no callback for 0.4 s, sent it a wake-up: it runs again', said.output[0])

    def test_nothing_is_sent_when_all_is_well_or_everything_stood_still(self):
        self.run_for(3)
        self.clock.now += 6                     # the whole program was held up, then the microphone is the first to go on ...
        self.audio.last_mic = self.clock.now
        first = self.clock.now - self.begin
        self.run_for(2, speaker=lambda now: now > first + 0.06)
        self.clock.now += 6                     # ... or the speaker is
        first2 = self.clock.now - self.begin
        self.speaker()
        self.run_for(2, mic=lambda now: now > first2 + 0.06)
        self.assertEqual(self.sent, [])

    def test_a_callback_that_is_a_little_late_is_left_alone(self):
        self.run_for(6, speaker=lambda now: now % 0.3 < 0.05)
        self.assertEqual(self.sent, [])

    def test_what_does_not_help_is_said_and_repeated_less_and_less(self):
        with self.assertLogs(self.A.log, 'WARNING') as said:
            self.run_for(20, speaker=lambda now: now <= 1)
        at = [when for _which, when in self.sent]
        self.assertEqual([round(b - a, 1) for a, b in zip(at, at[1:])], [0.5, 1.0, 2.0, 4.0, 8.0])
        self.assertEqual(len(said.output), len(at))
        self.assertTrue(all('that did not help' in line for line in said.output), said.output)
        self.assertRegex(self.audio.stalled(), r'^no speaker callback for \d+ s$')

    def test_a_second_loss_later_is_mended_just_as_fast(self):
        gone = {1: 0, 5: 1, 9: 2}               # a wake-up is lost at these seconds
        with self.assertLogs(self.A.log, 'WARNING'):
            self.run_for(12, speaker=lambda now: all(now <= at or len(self.sent) > n for at, n in gone.items()))
        self.assertEqual(len(self.sent), 3)
        for (_which, when), at in zip(self.sent, gone):
            self.assertAlmostEqual(when, at + 0.4, delta=0.05)

    def test_hands_off_while_streams_are_opened_or_closed(self):
        with self.audio._audio_op_lock:
            self.run_for(2, speaker=lambda now: False)
        self.assertEqual(self.sent, [])

    def test_a_thread_that_is_not_waiting_this_instant_is_looked_at_again_soon(self):
        looks, find = [], self.A._poll_fd
        self.A._poll_fd = lambda tid: looks.append(tid) or (find(tid) if len(looks) > 3 else None)
        with self.assertLogs(self.A.log, 'WARNING'):
            self.run_for(3, speaker=lambda now: now <= 1 or bool(self.sent))
        self.assertEqual([w for w, _ in self.sent], [self.A.SPEAKER])
        self.assertAlmostEqual(self.sent[0][1], 1.46, delta=0.05)

    def test_a_thread_that_never_waits_gets_no_wake_up_and_costs_little(self):
        looks = []
        self.A._poll_fd = lambda tid: looks.append(tid)
        self.run_for(60, speaker=lambda now: False)
        self.assertEqual((self.sent, self.audio._nudges), ([], []))
        self.assertLess(len(looks), 120)

    def test_an_error_while_sending_does_not_end_the_callback_or_the_worker(self):
        self.A._poll_fd = mock.Mock(side_effect=RuntimeError('surprise'))
        with self.assertLogs(self.A.log, 'ERROR') as said:
            self.run_for(20, speaker=lambda now: False)
        self.assertEqual(len(said.output), 1)
        self.assertFalse(self.audio._audio_op_lock.locked())


@unittest.skipIf(np is None, 'numpy missing')
class OneStreamAlone(unittest.TestCase):
    """Second step, inside audio.py: name the dead stream, open only that one again."""

    @classmethod
    def setUpClass(cls):
        cls.A = load_audio()

    def setUp(self):
        self.clock = self.A.time = Clock()
        self.A.sd = types.SimpleNamespace(RawInputStream=Plain, RawOutputStream=Plain)
        self.audio = self.A.Audio(lambda *_a: None)
        self.audio._worker_started = True
        self.audio.start()
        self.mic, self.speaker = self.audio._streams
        self.audio._tids = [11, 12]

    def silent(self, seconds, *which):
        self.clock.now += seconds
        now = self.clock.now
        if self.A.MIC not in which:
            self.audio.last_in = self.audio.last_mic = now
        if self.A.SPEAKER not in which:
            self.audio.last_out = now

    def test_the_dead_one_is_named(self):
        self.silent(2.9, self.A.SPEAKER)
        self.assertEqual(self.audio.dead(), {})
        self.silent(0.6, self.A.SPEAKER)
        self.assertEqual(self.audio.dead(), {self.A.SPEAKER: 'no speaker callback for 4 s'})
        self.assertEqual(self.audio.stalled(), 'no speaker callback for 4 s')
        self.audio.last_out = self.clock.now
        self.silent(4, self.A.MIC)
        self.assertEqual(self.audio.dead(), {self.A.MIC: 'no microphone block for 4 s'})
        self.speaker.active = False
        self.assertEqual(self.audio.stalled(), 'no microphone block for 4 s, speaker stream stopped')

    def test_only_the_dead_one_is_opened_again_and_never_waited_for(self):
        self.silent(4, self.A.SPEAKER)
        self.audio._in_ticks = self.audio._out_ticks = 500
        self.audio.reopen((self.A.SPEAKER,))
        self.assertEqual(self.speaker.did, ['start', 'abort', 'close'])   # stop() would wait 41 s for its thread
        self.assertEqual(self.mic.did, ['start'])
        self.assertIs(self.audio._streams[self.A.MIC], self.mic)
        new = self.audio._streams[self.A.SPEAKER]
        self.assertIsNot(new, self.speaker)
        self.assertEqual((new.did, new.channels, new.blocksize), (['start'], 2, 960))
        self.assertEqual(self.audio.dead(), {})
        self.assertEqual((self.audio._in_ticks, self.audio._out_ticks), (500, 0))
        self.assertFalse(self.audio.callbacks_healthy())                  # not before its first callback
        self.assertEqual(self.audio._tids, [11, None])                    # the new stream has another thread

    def test_closing_at_the_end_does_not_wait_either(self):
        self.audio.stop()
        self.assertEqual((self.mic.did, self.speaker.did), (['start', 'abort', 'close'],) * 2)
        self.assertEqual(self.audio._streams, [])

    def test_a_failed_opening_can_be_tried_again(self):
        self.silent(4, self.A.SPEAKER)
        with mock.patch.object(self.A.sd, 'RawOutputStream', side_effect=RuntimeError('no such device')):
            with self.assertRaises(RuntimeError):
                self.audio.reopen((self.A.SPEAKER,))
        self.assertEqual(self.audio.dead(), {self.A.SPEAKER: 'speaker stream stopped'})
        self.assertFalse(self.audio._audio_op_lock.locked())
        self.audio.reopen((self.A.SPEAKER,))
        self.assertEqual(self.audio.dead(), {})
        self.assertEqual(self.mic.did, ['start'])

    def test_sound_that_goes_on_is_faded_in(self):
        tone = np.full((9600, 2), 0.5, dtype=np.float32)
        out = silence(960, 2)
        self.audio.player.push(tone)
        self.audio._out_cb(out, 960, None, None)
        self.assertEqual(float(out[-1, 0]), 0.5)
        self.silent(4, self.A.SPEAKER)
        self.audio.reopen((self.A.SPEAKER,))
        out = silence(960, 2)
        self.audio._out_cb(out, 960, None, None)
        self.assertLess(abs(float(out[0, 0])), 0.01)                      # no jump in the wave: that would click
        self.assertAlmostEqual(float(out[self.A.FADE, 0]), 0.5, places=5)
        self.assertAlmostEqual(self.audio.player.buffered(), (9600 - 2 * 960) / 48000)   # nothing of it was lost

    def test_music_that_goes_on_is_faded_in(self):
        self.A.bridge._pcm_q.put(np.full((9600, 2), 0.5, dtype=np.float32))
        out = silence(960, 2)
        self.audio._out_cb(out, 960, None, None)
        self.assertEqual((float(out[0, 0]), float(out[-1, 0])), (0.5, 0.5))
        self.silent(4, self.A.SPEAKER)
        self.audio.reopen((self.A.SPEAKER,))
        out = silence(960, 2)
        self.audio._out_cb(out, 960, None, None)
        self.assertLess(abs(float(out[0, 0])), 0.01)
        self.assertAlmostEqual(float(out[-1, 0]), 0.5, places=2)
        self.audio._out_cb(out, 960, None, None)
        self.assertEqual((float(out[0, 0]), float(out[-1, 0])), (0.5, 0.5))

    def test_a_silent_speaker_begins_without_a_fade(self):
        self.audio.reopen((self.A.SPEAKER,))
        self.assertFalse(self.audio.player._fade_in)
        self.audio.player.push(np.full((960, 2), 0.5, dtype=np.float32))
        out = silence(960, 2)
        self.audio._out_cb(out, 960, None, None)
        self.assertEqual(float(out[0, 0]), 0.5)

    def test_the_log_tells_a_dead_stream_from_a_hanging_worker(self):
        self.silent(4, self.A.MIC)
        self.audio.last_mic = self.clock.now
        self.assertIn('our own worker', self.audio.waiting_in(self.A.MIC))
        self.audio._tids = [None, None]
        self.audio.last_mic = 0.0
        self.assertEqual(self.audio.waiting_in(self.A.MIC), 'gone')


class Sound:
    """A sound system: calls every open stream's callback every few ms, except those that died."""

    def __init__(self, A):
        self.A, self.streams, self.opened, self.refuse, self.deaf = A, [], [], 0, 0
        self.answers = threading.Event()
        self.answers.set()
        self.ended = False
        A.sd = types.SimpleNamespace(RawInputStream=lambda **kw: self.open(A.MIC, kw), RawOutputStream=lambda **kw: self.open(A.SPEAKER, kw))
        threading.Thread(target=self.run, daemon=True).start()

    def open(self, which, kw):
        self.answers.wait(5)
        self.opened.append(which)
        if self.refuse:
            self.refuse -= 1
            raise RuntimeError('device unavailable')
        stream = Plain(**kw)
        stream.which, stream.alive = which, not self.deaf
        self.deaf = max(0, self.deaf - 1)
        self.streams.append(stream)
        return stream

    def run(self):
        while not self.ended:
            for s in list(self.streams):
                if s.active and s.alive:
                    if s.which == self.A.MIC:
                        s.callback(bytes(4 * s.blocksize), s.blocksize, None, None)
                    else:
                        s.callback(silence(s.blocksize, 2), s.blocksize, None, None)
            time.sleep(0.004)


@unittest.skipIf(np is None, 'numpy missing')
class ReviveOrRestart(unittest.IsolatedAsyncioTestCase):
    """Second and third step, in the client: open again in place, restart only when that does not help."""

    @classmethod
    def setUpClass(cls):
        cls.A = load_audio()
        cls.A.STALL = 0.15
        watch_code()

    async def asyncSetUp(self):
        self.sound = Sound(self.A)
        self.blocks = 0
        self.exits = []
        self.ns = load_watch(self.exits, AUDIO_LOOK_AGAIN_S=0.05, AUDIO_REVIVE_S=1.2, AUDIO_REVIVE_TRY_S=0.2, AUDIO_REVIVE_PAUSE_S=0.05)
        self.audio = self.A.Audio(self.count)
        self.tmp = tempfile.TemporaryDirectory()
        cli = self.cli = object.__new__(self.ns['Client'])
        cli.audio, cli.hub_seen = self.audio, 0
        cli._audio_degraded = cli._audio_healthy_cleared = cli._audio_reviving = False
        cli._audio_error, cli._audio_revived = '', []
        cli._audio_stall_state_path = Path(self.tmp.name) / 'stall.json'
        self.audio.start()
        await self.until(self.audio.callbacks_healthy)
        self.ticker = asyncio.create_task(self.tick())
        self.said = self.enterContext(self.assertLogs('r110.app', 'DEBUG'))
        self.ns['log'].debug('begin')

    async def asyncTearDown(self):
        self.ticker.cancel()
        self.sound.ended = True
        self.sound.answers.set()
        self.audio._q.put(End())
        self.tmp.cleanup()

    def count(self, *_a):
        self.blocks += 1

    async def tick(self):
        self.ticks = 0
        while True:
            self.cli._watch_audio(time.monotonic())
            self.ticks += 1
            await asyncio.sleep(0.01)

    async def until(self, true, limit=4):
        end = time.monotonic() + limit
        while not true():
            self.assertLess(time.monotonic(), end, 'took too long')
            await asyncio.sleep(0.005)

    def kill(self, which):
        for s in self.sound.streams:
            if s.which == which:
                s.alive = False

    def lines(self, text):
        return [line for line in self.said.output if text in line]

    async def test_a_dead_speaker_comes_back_without_a_restart_and_the_microphone_goes_on(self):
        mic = self.audio._streams[self.A.MIC]
        self.kill(self.A.SPEAKER)
        await self.until(lambda: self.audio.stalled())
        self.assertFalse(self.cli.health()['audio'])
        heard = self.blocks
        await self.until(lambda: self.cli._audio_revived)
        self.assertGreater(self.blocks, heard)
        self.assertIs(self.audio._streams[self.A.MIC], mic)
        self.assertEqual(self.sound.opened, [self.A.MIC, self.A.SPEAKER, self.A.SPEAKER])
        await asyncio.sleep(0.05)
        self.assertEqual((self.exits, self.cli.health()['audio'], self.cli.health()['audio_error']), ([], True, None))
        self.assertEqual(len(self.lines('opened again in place after')), 1, self.said.output)
        self.assertIn('no speaker callback', self.lines('opened again in place after')[0])
        self.assertFalse(self.cli._audio_reviving)

    async def test_a_dead_microphone_and_both_at_once(self):
        self.kill(self.A.MIC)
        await self.until(lambda: self.cli._audio_revived)
        self.kill(self.A.MIC)
        self.kill(self.A.SPEAKER)
        await self.until(lambda: len(self.cli._audio_revived) == 2)
        self.assertEqual(self.sound.opened[2:4], [self.A.MIC, self.A.MIC])
        self.assertEqual(sorted(set(self.sound.opened[3:])), [self.A.MIC, self.A.SPEAKER])
        self.assertTrue(self.audio.callbacks_healthy())
        self.assertEqual(self.exits, [])

    async def test_what_comes_back_by_itself_is_left_alone(self):
        self.ns['AUDIO_LOOK_AGAIN_S'] = 0.3
        self.kill(self.A.SPEAKER)
        await self.until(lambda: self.cli._audio_reviving)
        self.sound.streams[-1].alive = True
        await self.until(lambda: not self.cli._audio_reviving)
        self.assertEqual((self.sound.opened, self.cli._audio_revived, self.exits), ([self.A.MIC, self.A.SPEAKER], [], []))

    async def test_it_is_tried_again_until_it_works(self):
        self.sound.refuse, self.sound.deaf = 2, 1          # refused twice, then opened but silent, then it works
        self.kill(self.A.SPEAKER)
        await self.until(lambda: self.cli._audio_revived)
        self.assertEqual(self.sound.opened.count(self.A.SPEAKER), 1 + 4)
        self.assertEqual((self.exits, self.audio.stalled()), ([], None))
        self.assertIn('(try 4)', self.lines('opened again in place after')[0])

    async def test_when_nothing_helps_it_restarts_once(self):
        self.sound.refuse = 10 ** 6
        began = time.monotonic()
        self.kill(self.A.SPEAKER)
        await self.until(lambda: self.exits)
        self.ticker.cancel()                               # (the real program is gone now)
        self.assertEqual(self.exits, [1])
        self.assertLess(time.monotonic() - began, 0.15 + 1.2 + 0.8)
        self.assertIn('opening it again did not help: device unavailable', self.lines('exiting to be restarted')[0])
        self.assertEqual(len(json.loads(self.cli._audio_stall_state_path.read_text())['restarts']), 1)

    async def test_a_sound_system_that_does_not_answer(self):
        self.sound.answers.clear()
        self.kill(self.A.SPEAKER)
        await self.until(lambda: self.cli._audio_reviving)
        before = self.ticks
        await self.until(lambda: self.exits)
        self.ticker.cancel()
        self.assertGreater(self.ticks - before, 20)        # the client itself went on all the time
        self.assertEqual(self.exits, [1])
        self.assertTrue(self.lines('PipeWire does not answer'), self.said.output)

    async def test_a_stream_that_keeps_dying_gets_a_fresh_process(self):
        now = time.monotonic()
        self.cli._audio_revived = [now - 400, now - 30, now - 20, now - 10]
        self.kill(self.A.SPEAKER)
        await self.until(lambda: self.exits)
        self.ticker.cancel()
        self.assertEqual(self.sound.opened, [self.A.MIC, self.A.SPEAKER])
        self.assertTrue(self.lines('already opened again 3 times'), self.said.output)

    async def test_old_repairs_do_not_count(self):
        now = time.monotonic()
        self.cli._audio_revived = [now - 900, now - 600, now - 301, now - 10]
        self.kill(self.A.SPEAKER)
        await self.until(lambda: len(self.cli._audio_revived) == 2)
        self.assertEqual(self.exits, [])

    async def give_up(self):
        """Neither opening it again nor two restarts within five minutes helped: the client stays, without sound."""
        now = time.monotonic()
        self.cli._write_stall_restarts([now - 60, now - 30])
        self.cli._audio_revived = [now - 30, now - 20, now - 10]
        self.kill(self.A.SPEAKER)
        await self.until(lambda: self.cli._audio_degraded)
        self.assertEqual((self.exits, self.sound.opened), ([], [self.A.MIC, self.A.SPEAKER]))

    async def test_without_sound_it_is_tried_again_although_the_dead_streams_are_still_open(self):
        await self.give_up()
        await asyncio.sleep(0.05)
        self.assertEqual(self.sound.opened, [self.A.MIC, self.A.SPEAKER])         # not yet: 30 s
        self.assertFalse(self.cli.health()['audio'])
        self.sound.deaf = 2                                                        # opened, but both stay silent
        self.cli._audio_recover_next_at = 0.0
        await self.until(lambda: self.cli._audio_recover_attempt == 1)
        self.assertTrue(self.cli._audio_degraded)
        self.assertGreater(self.cli._audio_recover_next_at, time.monotonic() + 50)
        opened = len(self.sound.opened)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.sound.opened), opened)                           # not again before its time
        self.cli._audio_recover_next_at = 0.0
        await self.until(lambda: not self.cli._audio_degraded)
        self.assertTrue(self.audio.callbacks_healthy())
        self.assertEqual((self.exits, self.cli.health()['audio_error']), ([], None))

    async def test_without_sound_it_notices_when_the_streams_run_again_by_themselves(self):
        await self.give_up()
        for s in self.sound.streams:
            s.alive = True
        await self.until(lambda: not self.cli._audio_degraded)
        self.assertEqual((self.sound.opened, self.exits), ([self.A.MIC, self.A.SPEAKER], []))

    def test_the_client_really_calls_it(self):
        tree = ast.parse((CLIENT / 'app.py').read_text('utf-8'))
        ticker = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == '_ticker')
        calls = [ast.unparse(n) for n in ast.walk(ticker) if isinstance(n, ast.Call)]
        self.assertIn('self._watch_audio(now)', calls)


WAIT = {'aarch64': '73', 'x86_64': '7'}.get(platform.machine())   # how the kernel numbers poll() here


@unittest.skipUnless(np is not None and WAIT and hasattr(os, 'eventfd') and os.path.exists(f'/proc/self/task/{threading.get_native_id()}/syscall'),
                     'needs Linux')
class RealWakeUps(unittest.TestCase):
    """The same with real threads that sleep in poll() on a real eventfd, as PortAudio's do on PipeWire."""

    class Stream(Plain):
        """`lose` swallows one wake-up; nobody sends another, because the other side thinks its last one is still waiting."""

        def __init__(self, **kw):
            super().__init__(**kw)
            self.fd, self.told, self.lose, self.gaps, self.last = os.eventfd(0, os.EFD_NONBLOCK), False, False, [], 0.0

        def start(self):
            super().start()
            threading.Thread(target=self.run, daemon=True).start()
            threading.Thread(target=self.feed, daemon=True).start()

        def feed(self):
            while self.active:
                time.sleep(0.02)
                if not self.told:
                    self.told = True
                    if self.lose:
                        self.lose = False
                    else:
                        os.eventfd_write(self.fd, 1)

        def run(self):
            waiting = select.poll()
            waiting.register(self.fd, select.POLLIN)
            while self.active:
                if waiting.poll(500):
                    os.eventfd_read(self.fd)
                    self.told = False
                    now = time.monotonic()
                    self.gaps.append(now - (self.last or now))
                    self.last = now
                    self.callback(bytes(4 * self.blocksize) if self.channels == 1 else silence(self.blocksize, 2), self.blocksize, None, None)

    @classmethod
    def setUpClass(cls):
        cls.A = load_audio()
        cls.A._PPOLL = WAIT
        cls.A.sd = types.SimpleNamespace(RawInputStream=cls.Stream, RawOutputStream=cls.Stream)

    def setUp(self):
        self.audio = self.A.Audio(lambda *_a: None)
        self.audio.start()
        self.addCleanup(self.end)
        time.sleep(0.3)

    def end(self):
        streams = list(self.audio._streams)
        self.audio.stop()
        self.audio._q.put(End())
        time.sleep(0.05)
        for s in streams:
            os.close(s.fd)

    def test_a_lost_wake_up_is_mended_within_half_a_second(self):
        for which, name in ((self.A.SPEAKER, 'speaker'), (self.A.MIC, 'microphone')):
            stream = self.audio._streams[which]
            with self.subTest(name), self.assertLogs(self.A.log, 'WARNING') as said:
                for _ in range(3):
                    del stream.gaps[:]
                    stream.lose = True
                    time.sleep(0.8)
                    self.assertGreater(max(stream.gaps), 0.3)          # (it really had died)
                    self.assertLess(max(stream.gaps), 0.7)
                    self.assertGreater(len(stream.gaps), 10)           # and runs on as before
            self.assertEqual(len([line for line in said.output if f'{name}: no callback' in line and 'it runs again' in line]), 3, said.output)
        self.assertEqual(self.audio.dead(), {})

    def test_needless_wake_ups_do_no_harm(self):
        speaker = self.audio._streams[self.A.SPEAKER]
        before = self.audio._out_ticks
        for _ in range(100):
            fd = self.A._poll_fd(self.audio._tids[self.A.SPEAKER])
            self.assertIn(fd, (None, speaker.fd))
            time.sleep(0.002)
        self.assertGreater(self.audio._out_ticks, before)

    def test_only_an_eventfd_that_a_thread_waits_for_is_ever_written_to(self):
        self.assertIsNone(self.A._poll_fd(None))
        self.assertIsNone(self.A._poll_fd(threading.get_native_id()))   # (this thread is not waiting)
        self.assertIsNone(self.A._poll_fd(2 ** 22 + 1))
        r, w = os.pipe()
        told, tid = threading.Event(), []

        def wait():
            tid.append(threading.get_native_id())
            told.set()
            p = select.poll()
            p.register(r, select.POLLIN)
            p.poll(2000)

        t = threading.Thread(target=wait)
        t.start()
        told.wait(2)
        time.sleep(0.1)
        self.assertIsNone(self.A._poll_fd(tid[0]))                      # waits in poll(), but for a pipe
        os.write(w, b'x')
        t.join()
        os.close(r)
        os.close(w)


if __name__ == '__main__':
    unittest.main()
