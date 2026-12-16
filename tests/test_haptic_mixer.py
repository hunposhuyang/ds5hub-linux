"""Tests for the host haptic mixer (real HapticSynth + fake inbox)."""
import os
import sys
import time
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.event_proto import Control, Event, Layer, SessionClosed  # noqa: E402
from ds5.event_synth import HOP, RATE, HapticSynth  # noqa: E402
from ds5.haptic_mixer import HapticMixer  # noqa: E402


class FakeInbox:
    """Thread-free stand-in for EventInbox with the frozen drain(max_items) API."""

    def __init__(self, items=None):
        self._items = list(items or [])
        self.drain_calls = []

    def push(self, session_id, cmd):
        self._items.append((session_id, cmd))

    def drain(self, max_items=64):
        self.drain_calls.append(max_items)
        batch = self._items[:max_items]
        del self._items[:max_items]
        return batch

    def __len__(self):
        return len(self._items)


def event_cmd(seq=1, event='weapon.fire', variant='pistol', intensity=1.0, pan=0.0):
    return Event(event=event, variant=variant, intensity=intensity, pan=pan, seq=seq)


def layer_on(ident='rain', event='ambience.weather', variant='rain',
             intensity=0.8, pan=0.0):
    return Layer(id=ident, on=True, event=event, variant=variant,
                 intensity=intensity, pan=pan)


def layer_off(ident='rain'):
    return Layer(id=ident, on=False, event=None, variant='default',
                 intensity=0.0, pan=0.0)


def tone(blocks=1, freq=440.0, amp=0.5, phase_blocks=True):
    n = blocks * HOP
    if phase_blocks:
        t = np.arange(n, dtype=np.float64) / RATE
    else:
        t = (np.arange(n, dtype=np.float64) % HOP) / RATE
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def zeros(blocks=1):
    return np.zeros(blocks * HOP, dtype=np.float32)


def block_slices(x):
    return [x[i:i + HOP] for i in range(0, len(x), HOP)]


class HapticMixerTests(unittest.TestCase):
    def test_passthrough_when_idle(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        rng = np.random.default_rng(1234)
        for _ in range(8):
            left = (0.45 * rng.standard_normal(HOP)).astype(np.float32)
            right = (0.45 * rng.standard_normal(HOP)).astype(np.float32)
            out_l, out_r = mixer.process(left, right, enabled=True)
            self.assertEqual(out_l.dtype, np.float32)
            self.assertEqual(out_r.dtype, np.float32)
            self.assertEqual(out_l.shape, left.shape)
            self.assertEqual(out_r.shape, right.shape)
            np.testing.assert_array_equal(out_l, left)
            np.testing.assert_array_equal(out_r, right)

        left = tone(1, freq=220.0, amp=0.9)
        right = tone(1, freq=660.0, amp=0.7)
        out_l, out_r = mixer.process(left, right, enabled=True)
        np.testing.assert_allclose(out_l, left, rtol=0, atol=1e-7)
        np.testing.assert_allclose(out_r, right, rtol=0, atol=1e-7)
        self.assertEqual(float(mixer.duck), 1.0)
        self.assertFalse(mixer.synth.active())
        self.assertEqual(len(inbox), 0)
        self.assertEqual(mixer.status()['events'], 0)
        self.assertEqual(mixer.status()['layers'], 0)

    def test_disabled_zeroes_and_discards_pending(self):
        inbox = FakeInbox()
        for i in range(5):
            inbox.push(1, event_cmd(seq=i))
        inbox.push(1, layer_on('rain'))
        self.assertGreater(len(inbox), 0)  # non-empty sanity
        mixer = HapticMixer(inbox=inbox)
        left = tone(1, freq=330.0, amp=0.8)
        right = tone(1, freq=550.0, amp=0.8)
        out_l, out_r = mixer.process(left, right, enabled=False)
        self.assertEqual(out_l.dtype, np.float32)
        self.assertEqual(out_r.dtype, np.float32)
        self.assertEqual(out_l.shape, left.shape)
        self.assertEqual(out_r.shape, right.shape)
        np.testing.assert_array_equal(out_l, np.zeros_like(left))
        np.testing.assert_array_equal(out_r, np.zeros_like(right))
        self.assertEqual(len(inbox), 0)
        self.assertFalse(mixer.synth.has_active_voices())
        self.assertFalse(mixer.synth.has_active_layers())
        self.assertFalse(mixer.synth.active())
        self.assertEqual(float(mixer.duck), 1.0)
        self.assertEqual(mixer.status()['events'], 0)
        self.assertEqual(mixer.status()['layers'], 0)

        # Re-enabling must not burst stale queued events.
        z = zeros(1)
        out_l, out_r = mixer.process(z, z, enabled=True)
        np.testing.assert_array_equal(out_l, np.zeros_like(z))
        np.testing.assert_array_equal(out_r, np.zeros_like(z))

        # Empty input is handled without changing length/dtype.
        e = np.zeros(0, dtype=np.float32)
        out_l, out_r = mixer.process(e, e, enabled=False)
        self.assertEqual(out_l.dtype, np.float32)
        self.assertEqual(out_r.dtype, np.float32)
        self.assertEqual(out_l.shape, (0,))
        self.assertEqual(out_r.shape, (0,))

    def test_event_command_is_mixed(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        inbox.push(7, event_cmd(seq=1, intensity=1.0))
        out_l, out_r = [], []
        for _ in range(40):
            z = zeros(1)
            wl, wr = mixer.process(z, z, enabled=True)
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
            self.assertLessEqual(float(np.max(np.abs(wl))), 1.0 + 1e-6)
            self.assertLessEqual(float(np.max(np.abs(wr))), 1.0 + 1e-6)
            out_l.append(wl)
            out_r.append(wr)
        all_l = np.concatenate(out_l)
        all_r = np.concatenate(out_r)
        self.assertGreater(max(float(np.max(np.abs(all_l))),
                               float(np.max(np.abs(all_r)))), 1e-4)
        self.assertEqual(len(inbox), 0)
        self.assertIn(32, inbox.drain_calls)
        self.assertFalse(mixer.synth.has_active_voices())
        self.assertFalse(mixer.synth.active())
        st = mixer.status()
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['layers'], 0)
        self.assertEqual(st['sessions_cleared'], 0)
        self.assertEqual(st['synth'], mixer.synth.status())
        self.assertIsInstance(st['duck'], float)

    def test_layer_ducks_audio_then_releases(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        inbox.push(3, layer_on('rain'))
        tone_l = tone(1, freq=440.0, amp=0.5, phase_blocks=False)
        tone_r = tone(1, freq=550.0, amp=0.5, phase_blocks=False)
        for _ in range(30):
            wl, wr = mixer.process(tone_l, tone_r, enabled=True)
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
        self.assertTrue(mixer.synth.has_active_layers())
        self.assertLess(float(mixer.duck), 0.30)
        self.assertLess(mixer.status()['duck'], 0.30)
        self.assertEqual(mixer.status()['layers'], 1)

        # Stop the layer; duck must rise smoothly and settle at exactly 1.0.
        inbox.push(3, layer_off('rain'))
        prev = float(mixer.duck)
        reached = False
        for i in range(400):
            mixer.process(tone_l, tone_r, enabled=True)
            cur = float(mixer.duck)
            self.assertGreaterEqual(cur, prev - 1e-6)
            self.assertLess(abs(cur - prev), 0.1)
            prev = cur
            if cur == 1.0 and not mixer.synth.has_active_layers():
                reached = True
                break
        self.assertTrue(reached, f'duck did not return to 1.0 (duck={mixer.duck})')
        self.assertEqual(float(mixer.duck), 1.0)
        self.assertFalse(mixer.synth.has_active_layers())

        # Once idle, output is the untouched audio path again.
        out_l, out_r = mixer.process(tone_l, tone_r, enabled=True)
        np.testing.assert_array_equal(out_l, tone_l)
        np.testing.assert_array_equal(out_r, tone_r)
        # And no layer tail remains.
        z = zeros(1)
        tail_l, tail_r = mixer.process(z, z, enabled=True)
        np.testing.assert_array_equal(tail_l, z)

    def test_clear_and_session_closed_are_session_scoped(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        inbox.push(11, layer_on('rain-a'))
        inbox.push(22, layer_on('rain-b'))
        for _ in range(5):
            mixer.process(zeros(1), zeros(1), enabled=True)
        self.assertTrue(mixer.synth.has_active_layers())
        self.assertLess(float(mixer.duck), 0.30)

        inbox.push(11, Control('clear'))
        mixer.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual(mixer.status()['sessions_cleared'], 1)
        self.assertTrue(mixer.synth.has_active_layers(),
                        'clearing session 11 must not clear session 22')
        wl, wr = mixer.process(zeros(1), zeros(1), enabled=True)
        self.assertGreater(max(float(np.max(np.abs(wl))),
                               float(np.max(np.abs(wr)))), 1e-5)

        inbox.push(22, SessionClosed())
        mixer.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual(mixer.status()['sessions_cleared'], 2)
        self.assertFalse(mixer.synth.has_active_layers())

        # Voices follow the same per-session clearing rule.
        inbox.push(101, event_cmd(seq=1, intensity=1.0))
        inbox.push(202, event_cmd(seq=2, intensity=1.0))
        mixer.process(zeros(1), zeros(1), enabled=True)
        inbox.push(101, Control('clear'))
        inbox.push(202, event_cmd(seq=3, intensity=1.0))
        mixer.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual(mixer.status()['sessions_cleared'], 3)
        self.assertTrue(mixer.synth.has_active_voices(),
                        'clearing session 101 must not clear session 202')
        inbox.push(202, SessionClosed())
        mixer.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual(mixer.status()['sessions_cleared'], 4)
        self.assertFalse(mixer.synth.has_active_voices())

    def test_event_plus_layer_bounded_finite_and_smooth(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        tone_l = tone(1, freq=330.0, amp=1.4, phase_blocks=False)
        tone_r = tone(1, freq=510.0, amp=1.4, phase_blocks=False)
        inbox.push(1, layer_on('rain', intensity=1.0))
        inbox.push(1, event_cmd(seq=1, intensity=1.0))
        prev = float(mixer.duck)
        max_step = 0.0
        for i in range(80):
            if i == 30:
                inbox.push(2, event_cmd(seq=2, intensity=1.0))
            wl, wr = mixer.process(tone_l, tone_r, enabled=True)
            self.assertEqual(wl.dtype, np.float32)
            self.assertEqual(wr.dtype, np.float32)
            self.assertEqual(len(wl), HOP)
            self.assertEqual(len(wr), HOP)
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
            self.assertLessEqual(float(np.max(np.abs(wl))), 1.0 + 1e-6)
            self.assertLessEqual(float(np.max(np.abs(wr))), 1.0 + 1e-6)
            cur = float(mixer.duck)
            max_step = max(max_step, abs(cur - prev))
            prev = cur
        self.assertLess(max_step, 0.5)

        # Release after stopping the layer and letting events decay.
        inbox.push(1, layer_off('rain'))
        inbox.push(1, Control('clear'))
        inbox.push(2, SessionClosed())
        prev = float(mixer.duck)
        steps = []
        for _ in range(400):
            wl, wr = mixer.process(tone_l, tone_r, enabled=True)
            cur = float(mixer.duck)
            steps.append(abs(cur - prev))
            prev = cur
            if cur == 1.0 and not mixer.synth.active():
                break
        self.assertTrue(steps, 'no release blocks processed')
        self.assertLess(max(steps), 0.5)
        self.assertEqual(float(mixer.duck), 1.0)

    def test_discard_pending_clears_queued_and_active_state(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        # Queued commands only.
        inbox.push(5, event_cmd(seq=1))
        inbox.push(5, layer_on('rain'))
        mixer.discard_pending()
        self.assertEqual(len(inbox), 0)
        self.assertFalse(mixer.synth.active())
        self.assertEqual(float(mixer.duck), 1.0)
        z = zeros(1)
        out_l, out_r = mixer.process(z, z, enabled=True)
        np.testing.assert_array_equal(out_l, z)

        # Active layer plus a queued event: discard resets both.
        inbox.push(5, layer_on('rain'))
        for _ in range(20):
            mixer.process(zeros(1), zeros(1), enabled=True)
        self.assertTrue(mixer.synth.has_active_layers())
        self.assertLess(float(mixer.duck), 0.30)
        inbox.push(5, event_cmd(seq=2))
        mixer.discard_pending()
        self.assertEqual(len(inbox), 0)
        self.assertFalse(mixer.synth.has_active_layers())
        self.assertFalse(mixer.synth.has_active_voices())
        self.assertFalse(mixer.synth.active())
        self.assertEqual(float(mixer.duck), 1.0)
        out_l, out_r = mixer.process(z, z, enabled=True)
        np.testing.assert_array_equal(out_l, z)

    def test_multiblock_multi_event_scenario_budget(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        blocks = 100
        stream_l = tone(blocks, freq=220.0, amp=0.5)
        stream_r = tone(blocks, freq=440.0, amp=0.5)
        queues = [[] for _ in range(blocks)]
        for i in range(blocks):
            if i == 0:
                queues[i].extend([(1, layer_on('rain', intensity=0.9)),
                                  (2, event_cmd(seq=1, intensity=1.0))])
            if i % 5 == 2:
                queues[i].append((1, event_cmd(seq=i + 2, intensity=0.8)))
            if i % 7 == 3:
                queues[i].append((2, event_cmd(seq=i + 2, event='impact',
                                               variant='blunt', intensity=0.9)))
            if i == 45:
                queues[i].append((2, Control('clear')))
            if i == 60:
                queues[i].append((1, layer_off('rain')))
            if i == 80:
                queues[i].append((1, SessionClosed()))

        start = time.perf_counter()
        for i, (xl, xr) in enumerate(zip(block_slices(stream_l), block_slices(stream_r))):
            for sid, cmd in queues[i]:
                inbox.push(sid, cmd)
            wl, wr = mixer.process(xl, xr, enabled=True)
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
            self.assertLessEqual(float(np.max(np.abs(wl))), 1.0 + 1e-6)
            self.assertLessEqual(float(np.max(np.abs(wr))), 1.0 + 1e-6)
            self.assertEqual(wl.dtype, np.float32)
            self.assertEqual(wr.dtype, np.float32)
        elapsed = time.perf_counter() - start
        st = mixer.status()
        print(f'\n1 s multi-event mix (100 blocks): {elapsed:.4f} s wall clock; '
              f'events={st["events"]} layers={st["layers"]} '
              f'sessions_cleared={st["sessions_cleared"]} duck={st["duck"]:.4f}')
        self.assertLess(elapsed, 0.5)
        self.assertEqual(len(inbox), 0)
        self.assertEqual(mixer.status()['events'], 35)
        self.assertGreater(mixer.status()['layers'], 0)
        self.assertGreaterEqual(mixer.status()['sessions_cleared'], 2)

    def test_event_burst_is_capped_per_block(self):
        inbox = FakeInbox()
        for i in range(6):
            inbox.push(1, event_cmd(seq=i, intensity=0.9))
        mixer = HapticMixer(inbox=inbox)
        left = tone(1, freq=180.0, amp=0.1)
        right = tone(1, freq=180.0, amp=0.1)
        wl, wr = mixer.process(left, right, enabled=True)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        st = mixer.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['dropped_events'], 4)
        self.assertEqual(len(inbox), 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
