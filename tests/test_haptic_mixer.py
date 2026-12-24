"""Tests for the host haptic mixer (real HapticSynth + fake inbox)."""
import json
import os
import sys
import threading
import time
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.event_proto import Control, Event, Layer, SessionClosed  # noqa: E402
from ds5.event_synth import HOP, RATE, HapticSynth  # noqa: E402
from ds5.haptic_mixer import HapticMixer  # noqa: E402
from ds5.sample_clock import SampleClock  # noqa: E402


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


    # -- sample clock / timeline scheduling ------------------------------
    def test_constructor_clock_validation_and_synth_rate(self):
        with self.assertRaises(ValueError):
            HapticMixer(clock=SampleClock(44100))
        with self.assertRaises(ValueError):
            HapticMixer(clock=object())
        synth = HapticSynth(24000)
        mixer = HapticMixer(synth=synth)
        self.assertEqual(mixer.status()['sample_pos'], 0)
        # hold/release derived from synth.rate (24000), not the 48k global.
        self.assertEqual(mixer._hold_samples,
                         max(1, int(round(0.120 * 24000))))
        mixer.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual(mixer.status()['sample_pos'], HOP)

    def test_constructor_validates_injected_synth_interface(self):
        class NoRate:
            def seek(self, start):
                return start

            def render_at(self, start, n):
                return None

        class NoSeek:
            rate = 48000

            def render_at(self, start, n):
                return None

        class NoRender:
            rate = 48000

            def seek(self, start):
                return start

        class BadRate:
            rate = 0

            def seek(self, start):
                return start

            def render_at(self, start, n):
                return None

        class BoolRate:
            rate = True

            def seek(self, start):
                return start

            def render_at(self, start, n):
                return None

        for bad in (object(), NoRate(), NoSeek(), NoRender()):
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(TypeError):
                    HapticMixer(synth=bad)
        for bad in (BadRate(), BoolRate()):
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(ValueError):
                    HapticMixer(synth=bad)

    def test_schedule_event_due_sample_accurate_and_asap_equivalence(self):
        # due_sample == cursor behaves exactly like ASAP (due_sample=None).
        a = HapticMixer()
        b = HapticMixer(inbox=FakeInbox())
        a.schedule(1, event_cmd(event='weapon.fire', variant='pistol', intensity=0.8, pan=0.1),
                   due_sample=0)
        b.inbox.push(1, event_cmd(event='weapon.fire', variant='pistol', intensity=0.8, pan=0.1))
        al, ar = a.process(zeros(1), zeros(1), enabled=True)
        bl, br = b.process(zeros(1), zeros(1), enabled=True)
        np.testing.assert_array_equal(al, bl)
        np.testing.assert_array_equal(ar, br)
        self.assertEqual(a.status()['events'], 1)
        self.assertEqual(b.status()['events'], 1)

        # Offset k inside a block equals advancing an idle mixer by k samples
        # and triggering ASAP there (shift equivalence, not first-sample).
        for k in (1, 123, 300):
            with self.subTest(k=k):
                m_a = HapticMixer()
                m_a.schedule(2, event_cmd(event='weapon.fire', variant='pistol', intensity=0.9, pan=0.2),
                             due_sample=k)
                out_l, out_r = m_a.process(zeros(1), zeros(1), enabled=True)
                np.testing.assert_array_equal(
                    out_l[:k], np.zeros(k, dtype=np.float32))
                np.testing.assert_array_equal(
                    out_r[:k], np.zeros(k, dtype=np.float32))
                self.assertGreater(float(np.max(np.abs(out_l[k:]))), 0.0)

                m_b = HapticMixer(inbox=FakeInbox())
                idle_l, idle_r = m_b.process(
                    np.zeros(k, dtype=np.float32),
                    np.zeros(k, dtype=np.float32), enabled=True)
                np.testing.assert_array_equal(
                    idle_l, np.zeros(k, dtype=np.float32))
                m_b.inbox.push(
                    2, event_cmd(event='weapon.fire', variant='pistol', intensity=0.9, pan=0.2))
                ref_l, ref_r = m_b.process(
                    np.zeros(HOP - k, dtype=np.float32),
                    np.zeros(HOP - k, dtype=np.float32), enabled=True)
                np.testing.assert_array_equal(out_l[k:], ref_l)
                np.testing.assert_array_equal(out_r[k:], ref_r)
                self.assertEqual(m_a.status()['sample_pos'], HOP)
                self.assertEqual(m_b.status()['sample_pos'], HOP)

    def test_schedule_event_future_block_and_late(self):
        m = HapticMixer()
        due = HOP + 100
        self.assertTrue(m.schedule(1, event_cmd(event='ui.tick', variant='move', intensity=1.0, pan=0.0),
                                   due_sample=due))
        l0, r0 = m.process(zeros(1), zeros(1), enabled=True)
        np.testing.assert_array_equal(l0, zeros(1))
        np.testing.assert_array_equal(r0, zeros(1))
        st0 = m.status()
        self.assertEqual(st0['events'], 0)
        self.assertEqual(st0['timeline_pending'], 1)
        self.assertEqual(st0['timeline_late'], 0)
        self.assertEqual(st0['sample_pos'], HOP)

        l1, r1 = m.process(zeros(1), zeros(1), enabled=True)
        np.testing.assert_array_equal(
            l1[:100], np.zeros(100, dtype=np.float32))
        np.testing.assert_array_equal(
            r1[:100], np.zeros(100, dtype=np.float32))
        self.assertGreater(float(np.max(np.abs(l1[100:]))), 0.0)
        st1 = m.status()
        self.assertEqual(st1['events'], 1)
        self.assertEqual(st1['timeline_pending'], 0)
        self.assertEqual(st1['timeline_late'], 0)
        self.assertEqual(st1['sample_pos'], 2 * HOP)

        # Late due (clock already past it) resolves to block start and counts
        # late samples; an externally supplied clock is not advanced.
        clock = SampleClock(RATE)
        clock.advance(HOP)
        ext = HapticMixer(clock=clock)
        ext.schedule(1, event_cmd(event='ui.tick', variant='move', intensity=1.0, pan=0.0),
                     due_sample=100)
        ol, or_ = ext.process(zeros(1), zeros(1), enabled=True)
        self.assertGreater(float(np.max(np.abs(ol))), 0.0)
        st = ext.status()
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['timeline_late'], 1)
        self.assertEqual(st['timeline_late_samples'], HOP - 100)
        self.assertEqual(st['timeline_late'], 1)
        self.assertEqual(st['timeline_pending'], 0)
        self.assertEqual(clock.position, HOP)
        self.assertEqual(st['sample_pos'], HOP)

    def test_schedule_same_due_sorted_by_admission_seq(self):
        m = HapticMixer()
        m.schedule(11, event_cmd(event='ui.tick', variant='move',
                                 intensity=1.0, pan=0.0), due_sample=100)
        m.schedule(22, event_cmd(event='ui.tick', variant='move',
                                 intensity=1.0, pan=0.0), due_sample=100)
        m.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual([v.session_id for v in m.synth._voices], [11, 22])
        st = m.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['timeline_pending'], 0)

        # Effective due dominates admission order within a block.
        m2 = HapticMixer()
        m2.schedule(33, event_cmd(event='ui.tick', variant='move',
                                  intensity=1.0, pan=0.0), due_sample=100)
        m2.schedule(44, event_cmd(event='ui.tick', variant='move',
                                  intensity=1.0, pan=0.0), due_sample=50)
        m2.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual([v.session_id for v in m2.synth._voices], [44, 33])

    def test_schedule_rejects_due_for_non_events_and_invalid_values(self):
        m = HapticMixer()
        for cmd in (Layer(id='rain', on=True, event='ambience.weather',
                          variant='rain', intensity=0.5, pan=0.0),
                    Layer(id='rain', on=False, event=None, variant='default',
                          intensity=0.0, pan=0.0),
                    Control('clear'), SessionClosed(), SessionClosed):
            with self.subTest(cmd=cmd):
                with self.assertRaises(ValueError):
                    m.schedule(1, cmd, due_sample=0)
                with self.assertRaises(ValueError):
                    m.schedule(1, cmd, due_sample=100)
                # due_sample=None is allowed (block-level ASAP).
                self.assertTrue(m.schedule(1, cmd))
        self.assertGreater(m.status()['timeline_pending'], 0)
        m.clear()
        for bad in (-1, True, False, 1.0, 10.0, '10'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    m.schedule(1, event_cmd(), due_sample=bad)
        self.assertEqual(m.status()['timeline_pending'], 0)

        # Timeline capacity rejection is reported through status.
        m2 = HapticMixer()
        accepted = [m2.schedule(1, event_cmd(event='ui.tick', variant='move'),
                                due_sample=100000 + i) for i in range(512)]
        self.assertTrue(all(accepted))
        self.assertFalse(m2.schedule(1, event_cmd(event='ui.tick', variant='move'),
                                     due_sample=200000))
        st = m2.status()
        self.assertEqual(st['timeline_pending'], 512)
        self.assertEqual(st['timeline_rejected_capacity'], 1)

    def test_clear_cutoff_order_counts_and_event_cap(self):
        # Legacy same-block Event -> clear for the same session: event is
        # applied/counted, then clear removes the voice before rendering.
        inbox = FakeInbox()
        m = HapticMixer(inbox=inbox)
        inbox.push(5, event_cmd(event='weapon.fire', variant='pistol', intensity=1.0, pan=0.0))
        inbox.push(5, Control('clear'))
        ol, or_ = m.process(zeros(1), zeros(1), enabled=True)
        np.testing.assert_array_equal(ol, zeros(1))
        np.testing.assert_array_equal(or_, zeros(1))
        st = m.status()
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['sessions_cleared'], 1)
        self.assertEqual(st['dropped_events'], 0)
        self.assertEqual(st['timeline_cancelled'], 0)
        self.assertFalse(m.synth.active())

        # Pending future events for the cleared session are cancelled.
        m2 = HapticMixer()
        m2.schedule(5, event_cmd(event='ui.tick', variant='move'), due_sample=4800)
        m2.schedule(6, event_cmd(event='ui.tick', variant='move'), due_sample=4800)
        m2.schedule(5, Control('clear'))
        m2.process(zeros(1), zeros(1), enabled=True)
        st2 = m2.status()
        self.assertEqual(st2['sessions_cleared'], 1)
        self.assertEqual(st2['events'], 0)
        self.assertEqual(st2['timeline_cancelled'], 1)
        self.assertEqual(st2['timeline_pending'], 1)  # session 6 kept
        # Session 6's future event still triggers at its due sample.
        for _ in range(9):
            m2.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual(m2.status()['events'], 0)
        self.assertEqual(m2.status()['timeline_pending'], 1)
        m2.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual(m2.status()['events'], 1)
        self.assertEqual(m2.status()['timeline_pending'], 0)

        # Clear cutoff inside the same due batch: later-due events admitted
        # before the clear are skipped (not counted in events/dropped), while
        # events admitted after the clear are kept.  Skipped events do not
        # consume the per-block event cap.
        m3 = HapticMixer()
        m3.schedule(5, event_cmd(event='ui.tick', variant='move'), due_sample=100)  # seq1 skip
        m3.schedule(5, Control('clear'))                              # seq2
        m3.schedule(5, event_cmd(event='ui.tick', variant='move'), due_sample=100)  # seq3 keep
        m3.schedule(5, event_cmd(event='ui.tick', variant='move'), due_sample=100)  # seq4 keep
        m3.schedule(5, event_cmd(event='ui.tick', variant='move'), due_sample=100)  # seq5 cap
        out_l, out_r = m3.process(zeros(1), zeros(1), enabled=True)
        st3 = m3.status()
        self.assertEqual(st3['sessions_cleared'], 1)
        self.assertEqual(st3['events'], 2)
        self.assertEqual(st3['dropped_events'], 1)
        self.assertEqual(st3['timeline_cancelled'], 1)
        self.assertEqual(st3['timeline_pending'], 0)
        self.assertGreater(float(np.max(np.abs(out_l[100:]))), 0.0)

        # All events admitted before a clear are skipped without dropped count.
        m4 = HapticMixer()
        for _ in range(5):
            m4.schedule(7, event_cmd(event='ui.tick', variant='move'), due_sample=100)
        m4.schedule(7, SessionClosed())
        m4.process(zeros(1), zeros(1), enabled=True)
        st4 = m4.status()
        self.assertEqual(st4['events'], 0)
        self.assertEqual(st4['dropped_events'], 0)
        self.assertEqual(st4['timeline_cancelled'], 5)
        self.assertEqual(st4['sessions_cleared'], 1)

    def test_event_burst_five_capped_to_two(self):
        inbox = FakeInbox()
        for i in range(5):
            inbox.push(1, event_cmd(seq=i, intensity=0.9))
        mixer = HapticMixer(inbox=inbox)
        mixer.process(zeros(1), zeros(1), enabled=True)
        st = mixer.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['dropped_events'], 3)
        self.assertEqual(st['timeline_cancelled'], 0)
        self.assertEqual(len(inbox), 0)

    def test_inbox_commands_apply_when_timeline_is_full(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        for i in range(300):
            self.assertTrue(mixer.schedule(
                1, event_cmd(event='ui.tick', variant='move'),
                due_sample=50000 + i))
        for i in range(200):
            self.assertTrue(mixer.schedule(
                2, event_cmd(event='ui.tick', variant='move'),
                due_sample=60000 + i))
        for i in range(12):
            self.assertTrue(mixer.schedule(
                3, event_cmd(event='ui.tick', variant='move'),
                due_sample=70000 + i))
        self.assertFalse(mixer.schedule(
            3, event_cmd(event='ui.tick', variant='move'),
            due_sample=80000))
        before = mixer.status()
        self.assertEqual(before['timeline_pending'], 512)
        self.assertEqual(before['timeline_rejected_capacity'], 1)

        inbox.push(1, Control('clear'))
        inbox.push(2, SessionClosed())
        inbox.push(3, layer_on('rain'))
        inbox.push(4, event_cmd(seq=1, event='weapon.fire',
                                variant='pistol', intensity=1.0))
        out_l, out_r = mixer.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual(len(inbox), 0)
        st = mixer.status()
        self.assertEqual(st['sessions_cleared'], 2)
        self.assertEqual(st['layers'], 1)
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['dropped_events'], 0)
        self.assertEqual(st['timeline_pending'], 12)
        self.assertEqual(st['timeline_cancelled'], 500)
        self.assertGreater(float(np.max(np.abs(out_l))), 0.0)
        self.assertTrue(mixer.synth.has_active_layers())
        self.assertTrue(mixer.synth.has_active_voices())
        self.assertIn((3, 'rain'), mixer.synth._layers)
        self.assertEqual([v.session_id for v in mixer.synth._voices], [4])

    def test_batch_clear_skips_same_block_due_timeline_ops(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        mixer.schedule(5, event_cmd(event='ui.tick', variant='move'),
                       due_sample=100)
        mixer.schedule(6, event_cmd(event='ui.tick', variant='move'),
                       due_sample=100)
        inbox.push(5, Control('clear'))
        out_l, out_r = mixer.process(zeros(1), zeros(1), enabled=True)
        st = mixer.status()
        self.assertEqual(st['sessions_cleared'], 1)
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['dropped_events'], 0)
        self.assertEqual(st['timeline_cancelled'], 1)
        self.assertEqual(st['timeline_pending'], 0)
        self.assertEqual([v.session_id for v in mixer.synth._voices], [6])
        self.assertGreater(float(np.max(np.abs(out_l[100:]))), 0.0)

    def test_event_cap_shared_between_timeline_and_inbox(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        mixer.schedule(1, event_cmd(event='ui.tick', variant='move'),
                       due_sample=0)
        for sid in (2, 3, 4):
            inbox.push(sid, event_cmd(event='ui.tick', variant='move'))
        mixer.process(zeros(1), zeros(1), enabled=True)
        st = mixer.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['dropped_events'], 2)
        self.assertEqual(st['timeline_cancelled'], 0)
        self.assertEqual([v.session_id for v in mixer.synth._voices], [1, 2])

    def test_zero_length_block_applies_commands_without_rendering(self):
        e = np.zeros(0, dtype=np.float32)
        inbox = FakeInbox()
        m = HapticMixer(inbox=inbox)
        inbox.push(1, event_cmd(event='ui.tick', variant='move'))
        ol, or_ = m.process(e, e, enabled=True)
        self.assertEqual(ol.shape, (0,))
        self.assertEqual(or_.shape, (0,))
        self.assertEqual(ol.dtype, np.float32)
        self.assertEqual(ol.dtype, np.float32)
        st = m.status()
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['sample_pos'], 0)
        self.assertEqual(m.synth.sample_pos, 0)
        self.assertEqual(len(m.synth._voices), 1)
        # Voice still starts at the cursor and renders next block from 0.
        wl, wr = m.process(zeros(1), zeros(1), enabled=True)
        self.assertGreater(float(np.max(np.abs(wl))), 0.0)
        self.assertEqual(m.status()['sample_pos'], HOP)

        # Zero-length block resolves due == start (ASAP semantics), not > start.
        m2 = HapticMixer()
        m2.schedule(1, event_cmd(event='ui.tick', variant='move'), due_sample=0)
        m2.schedule(1, event_cmd(event='ui.tick', variant='move'), due_sample=480)
        ol, or_ = m2.process(e, e, enabled=True)
        st2 = m2.status()
        self.assertEqual(st2['events'], 1)
        self.assertEqual(st2['timeline_pending'], 1)
        self.assertEqual(st2['sample_pos'], 0)

        # Clear/session-closed on an empty block still applies its counters.
        inbox3 = FakeInbox()
        m3 = HapticMixer(inbox=inbox3)
        inbox3.push(3, Control('clear'))
        inbox3.push(4, SessionClosed())
        m3.process(e, e, enabled=True)
        self.assertEqual(m3.status()['sessions_cleared'], 2)

    def test_clock_advances_exactly_once_per_path(self):
        m = HapticMixer()
        self.assertEqual(m.status()['sample_pos'], 0)
        m.process(zeros(1), zeros(1), enabled=True)          # idle -> 480
        self.assertEqual(m.status()['sample_pos'], 480)
        m.inbox = FakeInbox()
        m.inbox.push(1, event_cmd(event='weapon.fire', variant='pistol'))
        m.process(zeros(1), zeros(1), enabled=True)          # active -> 960
        self.assertEqual(m.status()['sample_pos'], 960)
        e = np.zeros(0, dtype=np.float32)
        m.process(e, e, enabled=True)                        # n<=0 -> 960
        self.assertEqual(m.status()['sample_pos'], 960)
        m.process(zeros(1), zeros(1), enabled=False)         # disabled -> 1440
        self.assertEqual(m.status()['sample_pos'], 1440)
        m.process(e, e, enabled=False)                       # n<=0 disabled -> 1440
        self.assertEqual(m.status()['sample_pos'], 1440)
        m.process(np.zeros(137, dtype=np.float32),
                  np.zeros(137, dtype=np.float32), enabled=True)  # 1577
        self.assertEqual(m.status()['sample_pos'], 1577)
        self.assertFalse(m.synth.active())

        # External clock is owned by the caller and never advanced by mixer.
        clock = SampleClock(RATE)
        ext = HapticMixer(clock=clock)
        ext.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual(clock.position, 0)
        self.assertEqual(ext.status()['sample_pos'], 0)
        clock.advance(HOP)
        ext.process(zeros(1), zeros(1), enabled=True)
        self.assertEqual(clock.position, HOP)
        self.assertEqual(ext.status()['sample_pos'], HOP)
        ext.process(zeros(1), zeros(1), enabled=False)
        self.assertEqual(clock.position, HOP)
        self.assertEqual(ext.status()['sample_pos'], HOP)

    def test_disabled_idle_clear_discard_and_set_inbox(self):
        inbox = FakeInbox()
        m = HapticMixer(inbox=inbox)
        # Disabled drops inbox + pending timeline, clears synth/duck, advances
        # the private clock and returns zeros.
        m.schedule(1, event_cmd(event='ui.tick', variant='move'), due_sample=4800)
        inbox.push(2, layer_on('rain'))
        ol, or_ = m.process(tone(1), tone(1), enabled=False)
        np.testing.assert_array_equal(ol, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(or_, np.zeros(HOP, dtype=np.float32))
        self.assertEqual(len(inbox), 0)
        st = m.status()
        self.assertEqual(st['timeline_pending'], 0)
        self.assertEqual(st['timeline_cancelled'], 1)
        self.assertFalse(m.synth.active())
        self.assertEqual(st['duck'], 1.0)
        self.assertEqual(st['sample_pos'], HOP)
        self.assertEqual(st['events'], 0)
        self.assertEqual(st['layers'], 0)

        # set_inbox swaps only the inbox; timeline pending survives.
        inbox2 = FakeInbox()
        m2 = HapticMixer(inbox=inbox2)
        m2.schedule(1, event_cmd(event='ui.tick', variant='move'), due_sample=4800)
        new_inbox = FakeInbox()
        m2.set_inbox(new_inbox)
        self.assertIs(m2.inbox, new_inbox)
        self.assertEqual(m2.status()['timeline_pending'], 1)
        self.assertEqual(len(new_inbox), 0)
        m2.clear()
        self.assertEqual(m2.status()['timeline_pending'], 0)
        self.assertEqual(m2.status()['timeline_cancelled'], 1)

        # discard_pending clears queued/active/timeline/duck but not counters
        # or the sample clock.
        inbox3 = FakeInbox()
        m3 = HapticMixer(inbox=inbox3)
        inbox3.push(1, event_cmd(event='weapon.fire', variant='pistol'))
        m3.process(zeros(1), zeros(1), enabled=True)
        events_before = m3.status()['events']
        pos_before = m3.status()['sample_pos']
        m3.schedule(1, event_cmd(event='ui.tick', variant='move'), due_sample=pos_before + 4800)
        inbox3.push(1, layer_on('rain'))
        m3.discard_pending()
        st3 = m3.status()
        self.assertEqual(len(inbox3), 0)
        self.assertFalse(m3.synth.active())
        self.assertEqual(st3['duck'], 1.0)
        self.assertEqual(st3['events'], events_before)
        self.assertEqual(st3['timeline_pending'], 0)
        self.assertEqual(st3['timeline_cancelled'], 1)
        self.assertEqual(st3['sample_pos'], pos_before)

        # Idle blocks advance the clock and pass audio through bit-exact.
        inbox4 = FakeInbox()
        m4 = HapticMixer(inbox=inbox4)
        for n in (480, 137, 960):
            l = np.linspace(-0.2, 0.2, n, dtype=np.float32)
            r = np.linspace(0.3, -0.1, n, dtype=np.float32)
            ol, or_ = m4.process(l, r, enabled=True)
            np.testing.assert_array_equal(ol, l)
            np.testing.assert_array_equal(or_, r)
        self.assertEqual(m4.status()['sample_pos'], 480 + 137 + 960)

    def test_schedule_is_thread_safe(self):
        m = HapticMixer()
        errors = []
        barrier = threading.Barrier(4)

        def worker(sid):
            try:
                barrier.wait()
                for i in range(50):
                    m.schedule(sid, event_cmd(event='ui.tick', variant='move'),
                               due_sample=100000 + i)
            except Exception as exc:  # pragma: no cover - failure detail
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(sid,))
                   for sid in (1, 2, 3, 4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        st = m.status()
        self.assertEqual(st['timeline_pending'], 200)
        self.assertEqual(st['timeline_rejected_capacity'], 0)

    def test_schedule_event_due_field_conflict_and_single_use(self):
        # Event.due_sample is honoured when the schedule argument is omitted.
        m = HapticMixer(scheduler_enabled=True)
        ev = Event(event='ui.tick', variant='move', intensity=1.0,
                   pan=0.0, due_sample=100)
        self.assertTrue(m.schedule(1, ev))
        self.assertEqual(m.status()['timeline_pending'], 1)
        out_l, out_r = m.process(zeros(1), zeros(1), enabled=True)
        self.assertGreater(float(np.max(np.abs(out_l[100:]))), 0.0)
        st = m.status()
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['timeline_pending'], 0)
        self.assertEqual(st['due_scheduler']['late'], 0)

        # Matching Event.due_sample and explicit argument is accepted once.
        m2 = HapticMixer()
        ev2 = Event(event='ui.tick', variant='move', intensity=1.0,
                    pan=0.0, due_sample=100)
        self.assertTrue(m2.schedule(1, ev2, due_sample=100))
        self.assertEqual(m2.status()['timeline_pending'], 1)
        m2.process(zeros(1), zeros(1), enabled=True)
        st2 = m2.status()
        self.assertEqual(st2['events'], 1)
        self.assertEqual(st2['timeline_pending'], 0)

        # Conflicting values raise before touching the timeline.
        m3 = HapticMixer()
        with self.assertRaises(ValueError):
            m3.schedule(1, Event('ui.tick', 'move', 1.0, 0.0,
                                 due_sample=100), due_sample=200)
        self.assertEqual(m3.status()['timeline_pending'], 0)
        self.assertEqual(m3.status()['timeline_rejected_capacity'], 0)
        # Same-value zero still works once.
        self.assertTrue(m3.schedule(
            1, Event('ui.tick', 'move', 1.0, 0.0, due_sample=0),
            due_sample=0))
        self.assertEqual(m3.status()['timeline_pending'], 1)

        # Invalid Event.due_sample flows through Timeline validation.
        for bad in (-1, True, False, 1.0, '10'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    m3.schedule(
                        1, Event('ui.tick', 'move', 1.0, 0.0,
                                 due_sample=bad))
        # Non-Event due rejection is unchanged even when the Event field is
        # absent.
        with self.assertRaises(ValueError):
            m3.schedule(1, Control('clear'), due_sample=10)

    def test_status_default_keys_and_conditional_due_scheduler(self):
        default_keys = {
            'events', 'layers', 'dropped_events', 'inbox_dropped',
            'sessions_cleared', 'duck', 'synth', 'latency_p50_ms',
            'latency_p95_ms', 'latency_samples', 'sample_pos',
            'timeline_pending', 'timeline_late', 'timeline_late_samples',
            'timeline_rejected_capacity', 'timeline_cancelled',
        }
        m = HapticMixer(inbox=FakeInbox())
        st = m.status()
        self.assertEqual(set(st), default_keys)
        self.assertNotIn('due_scheduler', st)
        self.assertNotIn('inbox_due_rejected', st)
        m2 = HapticMixer(inbox=FakeInbox(), scheduler_enabled=False)
        self.assertEqual(set(m2.status()), default_keys)

        enabled = HapticMixer(inbox=FakeInbox(), scheduler_enabled=True)
        st = enabled.status()
        self.assertEqual(set(st), default_keys | {'due_scheduler'})
        self.assertEqual(set(st['due_scheduler']), {
            'inbox_due_rejected', 'timeline_rejected_capacity',
            'late', 'late_samples', 'dropped',
        })
        self.assertEqual(st['due_scheduler'], {
            'inbox_due_rejected': 0,
            'timeline_rejected_capacity': 0,
            'late': 0,
            'late_samples': 0,
            'dropped': 0,
        })
        json.dumps(st, allow_nan=False)

    def test_status_new_fields_are_json_safe(self):
        m = HapticMixer()
        m.schedule(1, event_cmd(event='ui.tick', variant='move'), due_sample=1000)
        m.process(zeros(1), zeros(1), enabled=True)
        st = m.status()
        for key in ('events', 'layers', 'dropped_events', 'inbox_dropped',
                    'sessions_cleared', 'duck', 'synth', 'latency_p50_ms',
                    'latency_p95_ms', 'latency_samples', 'sample_pos',
                    'timeline_pending', 'timeline_late',
                    'timeline_late_samples', 'timeline_rejected_capacity',
                    'timeline_cancelled'):
            self.assertIn(key, st)
        self.assertEqual(st['timeline_pending'], 1)
        self.assertEqual(st['sample_pos'], HOP)
        self.assertIsInstance(st['sample_pos'], int)
        json.dumps(st, allow_nan=False)


if __name__ == '__main__':
    unittest.main(verbosity=2)
