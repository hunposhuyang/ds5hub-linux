"""Tests for ds5.haptic_bus: limiter, HapticBus and PcmStreamSource."""
import os
import sys
import threading
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.haptic_bus import (  # noqa: E402
    HapticBus,
    PcmStreamSource,
    WaveformSource,
    limiter,
)


def expected_limiter(x):
    arr = np.asarray(x, dtype=np.float64)
    magnitude = np.abs(arr)
    over = magnitude > 0.9
    limited = 0.9 + 0.1 * np.tanh((magnitude - 0.9) / 0.1)
    out = np.where(over, np.sign(arr) * limited, arr)
    return out.astype(np.float32)


class ConstantSource:
    def __init__(self, value, start_sample=0):
        self.value = value
        self.calls = []
        self.starts = []
        self.returns_none = False

    def render_at(self, start_sample, n):
        self.starts.append(start_sample)
        self.calls.append(n)
        if self.returns_none:
            return None
        left = np.full(n, self.value, dtype=np.float32)
        return left, left.copy()


class MutableSource:
    """Returns a valid block until ``fail`` mode is selected."""

    def __init__(self, value=0.6):
        self.value = value
        self.mode = 'valid'
        self.calls = 0

    def render_at(self, start_sample, n):
        self.calls += 1
        if self.mode == 'valid':
            left = np.full(n, self.value, dtype=np.float32)
            return left, left.copy()
        if self.mode == 'None':
            return None
        if self.mode == 'raise':
            raise RuntimeError('boom')
        if self.mode == 'nan':
            return (np.full(n, np.nan, np.float32),
                    np.full(n, np.nan, np.float32))
        if self.mode == 'inf':
            return (np.full(n, np.inf, np.float32),
                    np.full(n, -np.inf, np.float32))
        if self.mode == 'short':
            return (np.zeros(n - 1, np.float32), np.zeros(n - 1, np.float32))
        if self.mode == 'long':
            return (np.zeros(n + 1, np.float32), np.zeros(n + 1, np.float32))
        if self.mode == '2d':
            return (np.zeros((n, 1), np.float32),
                    np.zeros((n, 1), np.float32))
        if self.mode == 'single':
            return np.zeros(n, np.float32)
        if self.mode == 'triple':
            return (np.zeros(n, np.float32), np.zeros(n, np.float32),
                    np.zeros(n, np.float32))
        if self.mode == 'nonnumeric':
            return (['a'] * n, ['b'] * n)
        if self.mode == 'none_elem':
            return (None, np.zeros(n, np.float32))
        raise AssertionError(self.mode)


class ResetProbeSource:
    def __init__(self, has_reset=True, has_clear=True):
        if has_reset:
            self.reset = self._reset
        if has_clear:
            self.clear = self._clear
        self.reset_calls = 0
        self.clear_calls = 0

    def _reset(self):
        self.reset_calls += 1

    def _clear(self):
        self.clear_calls += 1

    def render_at(self, start_sample, n):
        return None


class LimiterTests(unittest.TestCase):
    def test_linear_region_and_boundaries_unchanged(self):
        values = np.array([-0.9, -0.5, 0.0, 0.5, 0.9], dtype=np.float32)
        out = limiter(values)
        self.assertEqual(out.dtype, np.float32)
        self.assertEqual(out.shape, values.shape)
        np.testing.assert_array_equal(out, values)
        self.assertEqual(float(limiter(0.5)), 0.5)
        self.assertEqual(float(limiter(-0.9)), float(np.float32(-0.9)))
        self.assertEqual(float(limiter(0.0)), 0.0)

    def test_knee_formula_above_headroom(self):
        values = np.array(
            [-100.0, -1.5, -0.91, 0.91, 1.0, 1.2, 100.0],
            dtype=np.float64)
        out = limiter(values)
        self.assertEqual(out.dtype, np.float32)
        np.testing.assert_allclose(
            out, expected_limiter(values), rtol=0, atol=1e-6)
        for value, result in zip(values, out):
            want = np.sign(value) * (
                0.9 + 0.1 * np.tanh((abs(value) - 0.9) / 0.1))
            self.assertAlmostEqual(float(result), float(want), places=6)
            self.assertLessEqual(abs(float(result)), 1.0)

    def test_scalar_and_special_values(self):
        self.assertEqual(np.asarray(limiter(0.5)).dtype, np.float32)
        self.assertIsInstance(limiter(0.5), np.floating)
        self.assertEqual(float(limiter(1.2)), float(expected_limiter(1.2)))
        self.assertEqual(float(limiter(-1.5)), float(expected_limiter(-1.5)))
        self.assertTrue(np.isnan(float(limiter(np.nan))))
        self.assertAlmostEqual(float(limiter(np.inf)), 1.0, places=6)
        self.assertAlmostEqual(float(limiter(-np.inf)), -1.0, places=6)

    def test_continuity_at_knee(self):
        below = np.float32(0.9)
        above = np.float32(0.9001)
        self.assertLessEqual(
            abs(float(limiter(above)) - float(limiter(below))), 2e-4)


class WaveformSourceProtocolTests(unittest.TestCase):
    def test_constant_source_satisfies_protocol(self):
        self.assertIsInstance(ConstantSource(0.1), WaveformSource)

    def test_object_without_render_at_not_protocol(self):
        self.assertNotIsInstance(object(), WaveformSource)


class HapticBusBasicsTests(unittest.TestCase):
    def test_no_sources_returns_same_bed_objects_and_dtype(self):
        bus = HapticBus()
        bed_l = np.linspace(-0.4, 0.4, 48, dtype=np.float32)
        bed_r = np.linspace(0.3, -0.3, 48, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 0)
        self.assertIs(out_l, bed_l)
        self.assertIs(out_r, bed_r)
        self.assertEqual(out_l.dtype, np.float32)
        np.testing.assert_array_equal(out_l, bed_l)
        np.testing.assert_array_equal(out_r, bed_r)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 0)
        self.assertFalse(snap['prev_active'])
        self.assertFalse(snap['paused'])
        self.assertEqual(snap['errors'], 0)
        self.assertEqual(snap['error'], 0)

        # Idle passthrough also preserves non-float beds bit-for-bit.
        bed_i16 = np.arange(-10, 10, dtype=np.int16)
        out_l2, out_r2 = bus.render(bed_i16, -bed_i16, 480)
        self.assertIs(out_l2, bed_i16)
        np.testing.assert_array_equal(out_l2, bed_i16)

    def test_snapshot_has_no_side_effects_and_is_stable(self):
        bus = HapticBus()
        first = bus.status()
        second = bus.snapshot()
        self.assertEqual(first, second)
        self.assertEqual(bus.status(), second)
        expected_keys = {
            'rate', 'crossfade_frames', 'sources', 'paused', 'm',
            'residual_left', 'residual_start', 'residual_start_left',
            'residual_start_right', 'prev_active', 'last_active_raw',
            'last_active_raw_left', 'last_active_raw_right',
            'last_wave_out', 'last_wave_out_left', 'last_wave_out_right',
            'blocks', 'active_blocks', 'inactive_blocks', 'idle_blocks',
            'paused_blocks', 'errors', 'error',
        }
        self.assertEqual(set(first), expected_keys)

    def test_constructor_and_registry_validation(self):
        with self.assertRaises(ValueError):
            HapticBus(rate=0)
        with self.assertRaises(ValueError):
            HapticBus(rate=True)
        with self.assertRaises(ValueError):
            HapticBus(crossfade_frames=0)
        with self.assertRaises(TypeError):
            HapticBus().add_source(object())
        bus = HapticBus()
        a = ConstantSource(0.1)
        b = ConstantSource(0.2)
        h1 = bus.add_source(a)
        h2 = bus.add_source(b)
        self.assertNotEqual(h1, h2)
        self.assertEqual(bus.snapshot()['sources'], 2)
        self.assertTrue(bus.remove_source(h2))
        self.assertFalse(bus.remove_source(h2))
        self.assertEqual(bus.snapshot()['sources'], 1)
        h3 = bus.add_source(b)
        self.assertEqual(h3, h2 + 1)

    def test_single_source_five_ms_fade_in_and_priority(self):
        bus = HapticBus()
        source = ConstantSource(0.5)
        bus.add_source(source)
        n = 240
        bed_l = np.full(n, 0.25, dtype=np.float32)
        bed_r = np.full(n, -0.25, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 1000)
        self.assertEqual(source.starts, [1000])
        self.assertEqual(out_l.dtype, np.float32)
        frames = np.arange(1, n + 1, dtype=np.float64) / 240.0
        exp_l = (0.5 * frames + 0.25 * (1.0 - frames)).astype(np.float32)
        exp_r = (0.5 * frames + -0.25 * (1.0 - frames)).astype(np.float32)
        np.testing.assert_allclose(out_l, exp_l, rtol=0, atol=1e-6)
        np.testing.assert_allclose(out_r, exp_r, rtol=0, atol=1e-6)
        # Frame 1 is 1/240 of the waveform and frame 240 is full waveform.
        self.assertAlmostEqual(
            float(out_l[0]), 0.5 / 240.0 + 0.25 * 239.0 / 240.0, places=6)
        self.assertAlmostEqual(float(out_l[-1]), 0.5, places=6)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 1.0)
        self.assertTrue(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 0)
        self.assertEqual(snap['last_active_raw'], (0.5, 0.5))
        self.assertEqual(snap['last_wave_out'], (0.5, 0.5))

    def test_multiple_sources_sum_before_single_limiter(self):
        bus = HapticBus()
        bus.add_source(ConstantSource(0.6))
        bus.add_source(ConstantSource(0.6))
        bed = np.zeros(240, dtype=np.float32)
        # First block completes the fade-in; next block runs at m = 1.0.
        bus.render(bed, bed, 0)
        out_l, out_r = bus.render(bed, bed, 240)
        want = float(limiter(1.2))
        # Sum is 1.2, limited once; a double limiter would be visibly lower.
        self.assertNotAlmostEqual(want, float(limiter(want)), places=3)
        np.testing.assert_allclose(out_l, want, rtol=0, atol=1e-6)
        np.testing.assert_allclose(out_r, want, rtol=0, atol=1e-6)
        snap = bus.snapshot()
        self.assertAlmostEqual(snap['last_active_raw_left'], 1.2, places=6)
        self.assertAlmostEqual(snap['last_wave_out_left'], want, places=6)

    def test_source_end_only_affects_itself(self):
        bus = HapticBus()
        a = ConstantSource(0.3)
        b = ConstantSource(0.4)
        bus.add_source(a)
        hb = bus.add_source(b)
        n = 480
        bed = np.zeros(n, dtype=np.float32)
        # Pre-roll a 240-frame block to settle the fade-in at m = 1.0.
        bus.render(bed[:240], bed[:240], 0)
        out, _ = bus.render(bed, bed, 0)
        np.testing.assert_allclose(out, 0.7, atol=1e-6, rtol=0)
        self.assertEqual(bus.snapshot()['m'], 1.0)
        # Source B stops contributing; A keeps the block active with m=1.
        b.returns_none = True
        out2, _ = bus.render(bed, bed, n)
        np.testing.assert_allclose(out2, 0.3, atol=1e-6, rtol=0)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 1.0)
        self.assertTrue(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 0)
        self.assertAlmostEqual(snap['last_active_raw_left'], 0.3, places=6)
        # Removing the remaining source triggers the normal safety tail.
        self.assertTrue(bus.remove_source(1))
        out3, _ = bus.render(np.zeros(1, dtype=np.float32),
                             np.zeros(1, dtype=np.float32), 2 * n)
        snap = bus.snapshot()
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 239)
        self.assertAlmostEqual(snap['residual_start_left'], 0.3, places=6)
        self.assertAlmostEqual(float(out3[0]), 0.3 * 239.0 / 240.0, places=6)


class HapticBusPauseResetTests(unittest.TestCase):
    def test_pause_and_resume_with_pcm_source_preserves_queue(self):
        source = PcmStreamSource(rate=48000, max_frames=1920)
        left = np.arange(480, dtype=np.float32) / 480.0
        right = -left
        source.push(left, right)
        bus = HapticBus(sources=[source])
        bed = np.zeros(240, dtype=np.float32)
        out, _ = bus.render(bed, bed, 0)
        np.testing.assert_allclose(out, left[:240] * (np.arange(1, 241) / 240.0),
                                   atol=1e-6, rtol=0)
        self.assertEqual(source.status()['queued_frames'], 240)
        self.assertEqual(bus.snapshot()['m'], 1.0)

        bus.pause()
        snap = bus.snapshot()
        self.assertTrue(snap['paused'])
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 0)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['last_active_raw'], (0.0, 0.0))
        self.assertEqual(snap['last_wave_out'], (0.0, 0.0))
        bed_l = np.full(240, 0.125, dtype=np.float32)
        bed_r = np.full(240, -0.125, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 240)
        self.assertIs(out_l, bed_l)
        self.assertIs(out_r, bed_r)
        # Paused render neither calls nor consumes the source.
        self.assertEqual(source.status()['queued_frames'], 240)
        self.assertEqual(source.status()['rendered_frames'], 240)
        self.assertEqual(source.status()['underrun_events'], 0)

        bus.resume()
        self.assertFalse(bus.snapshot()['paused'])
        self.assertEqual(bus.snapshot()['m'], 0.0)
        out_l, out_r = bus.render(bed_l, bed_r, 240)
        frames = np.arange(1, 241, dtype=np.float64) / 240.0
        exp_l = (expected_limiter(left[240:]).astype(np.float64) * frames
                 + 0.125 * (1.0 - frames))
        exp_r = (expected_limiter(right[240:]).astype(np.float64) * frames
                 - 0.125 * (1.0 - frames))
        np.testing.assert_allclose(out_l, exp_l.astype(np.float32),
                                   atol=1e-6, rtol=0)
        np.testing.assert_allclose(out_r, exp_r.astype(np.float32),
                                   atol=1e-6, rtol=0)
        self.assertEqual(source.status()['queued_frames'], 0)
        self.assertEqual(bus.snapshot()['m'], 1.0)

    def test_render_waveform_false_is_a_non_destructive_pause_step(self):
        source = PcmStreamSource()
        source.push(np.full(100, 0.5, np.float32),
                    np.full(100, -0.5, np.float32))
        bus = HapticBus(sources=[source])
        bed = np.zeros(48, dtype=np.float32)
        bus.render(bed, bed, 0)
        self.assertEqual(bus.snapshot()['m'], 48.0 / 240.0)
        self.assertEqual(source.status()['rendered_frames'], 48)

        bed_l = np.full(48, 0.2, dtype=np.float32)
        bed_r = np.full(48, 0.3, dtype=np.float32)
        # Before the disable/hold call the bus is processed; after it the
        # state is reset and the bed objects pass through untouched.
        out_l, out_r = bus.render(bed_l, bed_r, 48, render_waveform=False)
        self.assertIs(out_l, bed_l)
        self.assertIs(out_r, bed_r)
        snap = bus.snapshot()
        self.assertFalse(snap['paused'])
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 0)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['last_active_raw'], (0.0, 0.0))
        self.assertEqual(snap['last_wave_out'], (0.0, 0.0))
        self.assertEqual(source.status()['rendered_frames'], 48)
        self.assertEqual(source.status()['queued_frames'], 52)

        # Next enabled block resumes from a fresh fade-in using saved data.
        bed_zero = np.zeros(1, dtype=np.float32)
        out_l, _ = bus.render(bed_zero, bed_zero, 96)
        self.assertAlmostEqual(float(out_l[0]), 0.5 / 240.0, places=6)
        self.assertEqual(source.status()['rendered_frames'], 49)

    def test_reset_clear_sources_resets_sources_and_counters(self):
        source = PcmStreamSource()
        source.push(np.full(100, 0.5, np.float32),
                    np.full(100, 0.5, np.float32))
        bus = HapticBus(sources=[source])
        bed = np.zeros(48, dtype=np.float32)
        bus.render(bed, bed, 0)
        # Inject an error so we also verify counter clearing.
        failing = MutableSource(0.1)
        failing.mode = 'raise'
        bus.add_source(failing)
        bus.render(bed, bed, 48)
        self.assertEqual(bus.snapshot()['errors'], 1)
        self.assertEqual(source.status()['queued_frames'], 4)
        bus.reset(clear_sources=True)
        snap = bus.snapshot()
        self.assertEqual(snap['sources'], 2)
        self.assertEqual(snap['errors'], 0)
        self.assertEqual(snap['error'], 0)
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['prev_active'], False)
        self.assertFalse(snap['paused'])
        self.assertEqual(snap['blocks'], 0)
        self.assertEqual(snap['active_blocks'], 0)
        self.assertEqual(snap['inactive_blocks'], 0)
        self.assertEqual(snap['idle_blocks'], 0)
        self.assertEqual(snap['paused_blocks'], 0)
        status = source.status()
        self.assertEqual(status['queued_frames'], 0)
        self.assertEqual(status['pushed_frames'], 0)
        self.assertEqual(status['rendered_frames'], 0)
        self.assertEqual(status['underrun_events'], 0)
        self.assertFalse(status['started'])

    def test_reset_without_clearing_sources_preserves_queue(self):
        source = PcmStreamSource()
        source.push(np.full(48, 0.25, np.float32),
                    np.full(48, -0.25, np.float32))
        bus = HapticBus(sources=[source])
        bed = np.zeros(48, dtype=np.float32)
        bus.render(bed, bed, 0)
        self.assertEqual(source.status()['queued_frames'], 0)
        source.push(np.full(48, 0.5, np.float32),
                    np.full(48, -0.5, np.float32))
        bus.render(bed, bed, 48)
        source.push(np.full(72, 0.75, np.float32),
                    np.full(72, -0.75, np.float32))
        out_l, _ = bus.render(bed, bed, 96)
        # Consumed 48 of the 72 queued frames; reset only the bus state.
        self.assertEqual(source.status()['queued_frames'], 24)
        bus.reset(clear_sources=False)
        self.assertEqual(source.status()['queued_frames'], 24)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['blocks'], 0)
        self.assertEqual(snap['sources'], 1)
        out_l, _ = bus.render(np.zeros(24, dtype=np.float32),
                              np.zeros(24, dtype=np.float32), 96)
        frames = np.arange(1, 25, dtype=np.float64) / 240.0
        np.testing.assert_allclose(
            out_l, (0.75 * frames).astype(np.float32), atol=1e-6, rtol=0)
        self.assertEqual(source.status()['queued_frames'], 0)

    def test_reset_calls_source_reset_or_clear(self):
        both = ResetProbeSource(has_reset=True, has_clear=True)
        clear_only = ResetProbeSource(has_reset=False, has_clear=True)
        neither = ResetProbeSource(has_reset=False, has_clear=False)
        bus = HapticBus(sources=[both, clear_only, neither])
        bus.reset(clear_sources=True)
        self.assertEqual(both.reset_calls, 1)
        self.assertEqual(both.clear_calls, 0)
        self.assertEqual(clear_only.clear_calls, 1)
        self.assertEqual(clear_only.reset_calls, 0)
        self.assertEqual(neither.reset_calls, 0)
        self.assertEqual(neither.clear_calls, 0)
        # clear_sources=False must not touch sources.
        bus.reset(clear_sources=False)
        self.assertEqual(both.reset_calls, 1)
        self.assertEqual(clear_only.clear_calls, 1)


class HapticBusErrorFallbackTests(unittest.TestCase):
    MODES = (
        'raise', 'nan', 'inf', 'short', 'long', '2d', 'single', 'triple',
        'nonnumeric', 'none_elem',
    )

    def test_source_errors_fall_back_to_bed_and_reset_state(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                source = MutableSource(0.6)
                bus = HapticBus(sources=[source])
                bed = np.full(48, 0.1, dtype=np.float32)
                out, _ = bus.render(bed, bed, 0)
                self.assertEqual(bus.snapshot()['m'], 0.2)
                self.assertTrue(bus.snapshot()['prev_active'])
                source.mode = mode
                bed_l = np.full(48, 0.125, dtype=np.float32)
                bed_r = np.full(48, -0.125, dtype=np.float32)
                out_l, out_r = bus.render(bed_l, bed_r, 48)
                self.assertIs(out_l, bed_l)
                self.assertIs(out_r, bed_r)
                self.assertTrue(np.isfinite(out_l).all())
                self.assertTrue(np.isfinite(out_r).all())
                snap = bus.snapshot()
                self.assertEqual(snap['m'], 0.0)
                self.assertEqual(snap['residual_left'], 0)
                self.assertEqual(snap['residual_start'], (0.0, 0.0))
                self.assertFalse(snap['prev_active'])
                self.assertEqual(snap['last_active_raw'], (0.0, 0.0))
                self.assertEqual(snap['last_wave_out'], (0.0, 0.0))
                self.assertEqual(snap['errors'], 1)
                self.assertEqual(snap['error'], 1)
                # Next valid block starts from a fresh fade-in.
                source.mode = 'valid'
                out2, _ = bus.render(np.zeros(1, np.float32),
                                     np.zeros(1, np.float32), 96)
                self.assertAlmostEqual(float(out2[0]), 0.6 / 240.0, places=6)
                self.assertEqual(bus.snapshot()['m'], 1.0 / 240.0)
                self.assertEqual(bus.snapshot()['errors'], 1)

    def test_non_finite_bed_falls_back_sanitized(self):
        bus = HapticBus(sources=[ConstantSource(0.4)])
        bed_l = np.array([0.1, np.nan, 0.2, np.inf], dtype=np.float32)
        bed_r = np.array([0.0, 0.2, -np.inf, 0.3], dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 0)
        self.assertEqual(out_l.dtype, np.float32)
        self.assertTrue(np.isfinite(out_l).all())
        self.assertTrue(np.isfinite(out_r).all())
        np.testing.assert_array_equal(
            out_l, np.array([0.1, 0.0, 0.2, 0.0], dtype=np.float32))
        np.testing.assert_array_equal(
            out_r, np.array([0.0, 0.2, 0.0, 0.3], dtype=np.float32))
        snap = bus.snapshot()
        self.assertEqual(snap['errors'], 1)
        self.assertEqual(snap['m'], 0.0)
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['last_active_raw'], (0.0, 0.0))

    def test_malformed_bed_reports_error_without_raising(self):
        bus = HapticBus(sources=[ConstantSource(0.4)])
        bed_l = np.zeros(8, dtype=np.float32)
        bed_r = np.zeros(9, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 0)
        self.assertIs(out_l, bed_l)
        self.assertIs(out_r, bed_r)
        self.assertEqual(bus.snapshot()['errors'], 1)
        self.assertEqual(bus.snapshot()['m'], 0.0)

        bus2 = HapticBus(sources=[ConstantSource(0.4)])
        two_d = np.zeros((8, 2), dtype=np.float32)
        out_l, out_r = bus2.render(two_d, two_d, 0)
        self.assertIs(out_l, two_d)
        self.assertEqual(bus2.snapshot()['errors'], 1)

        bus3 = HapticBus(sources=[ConstantSource(0.4)])
        text = np.array(['a', 'b'])
        out_l, out_r = bus3.render(text, text, 0)
        self.assertIs(out_l, text)
        self.assertEqual(bus3.snapshot()['errors'], 1)

        bus4 = HapticBus(sources=[ConstantSource(0.4)])
        list_bed = [0.0, 0.0]
        out_l, out_r = bus4.render(list_bed, list_bed, 0)
        self.assertIs(out_l, list_bed)
        self.assertEqual(bus4.snapshot()['errors'], 1)

    def test_error_mid_block_does_not_leak_nan_into_later_blocks(self):
        source = MutableSource(1.2)
        bus = HapticBus(sources=[source])
        bed = np.zeros(240, dtype=np.float32)
        bus.render(bed, bed, 0)
        source.mode = 'nan'
        out_l, out_r = bus.render(np.full(48, 0.3, np.float32),
                                  np.full(48, 0.3, np.float32), 240)
        np.testing.assert_array_equal(out_l, np.full(48, 0.3, np.float32))
        source.mode = 'valid'
        out_l, out_r = bus.render(bed, bed, 288)
        self.assertTrue(np.isfinite(out_l).all())
        self.assertTrue(np.isfinite(out_r).all())
        # Error reset m to 0, so the recovered block fades in from scratch.
        self.assertAlmostEqual(float(out_l[0]),
                               float(limiter(1.2)) / 240.0, places=6)
        self.assertAlmostEqual(float(out_l[-1]), float(limiter(1.2)),
                               places=6)
        self.assertEqual(bus.snapshot()['m'], 1.0)


class PcmStreamSourceTests(unittest.TestCase):
    def test_constructor_validation_and_initial_status(self):
        with self.assertRaises(ValueError):
            PcmStreamSource(rate=0)
        with self.assertRaises(ValueError):
            PcmStreamSource(rate=True)
        with self.assertRaises(ValueError):
            PcmStreamSource(max_frames=0)
        with self.assertRaises(ValueError):
            PcmStreamSource(max_frames=True)
        src = PcmStreamSource()
        status = src.status()
        self.assertEqual(status['max_frames'], 1920)
        self.assertEqual(status['rate'], 48000)
        self.assertEqual(status['queued_frames'], 0)
        self.assertEqual(status['underrun_events'], 0)
        self.assertEqual(status['underrun_samples'], 0)
        self.assertEqual(status['dropped_frames'], 0)
        self.assertEqual(status['finished'], False)
        self.assertEqual(status['started'], False)
        self.assertEqual(src.snapshot(), status)

    def test_start_before_data_returns_none_and_counts_underrun(self):
        src = PcmStreamSource(max_frames=16)
        self.assertIsNone(src.render_at(0, 8))
        snap = src.status()
        self.assertEqual(snap['underrun_events'], 1)
        self.assertEqual(snap['underrun_samples'], 0)
        self.assertFalse(snap['started'])
        self.assertIsNone(src.render_at(8, 8))
        self.assertEqual(src.status()['underrun_events'], 2)
        self.assertFalse(src.status()['started'])

    def test_push_dtypes_conversion_and_render(self):
        for dtype in (np.int16, np.int32, np.float32, np.float64):
            with self.subTest(dtype=dtype):
                src = PcmStreamSource(max_frames=16)
                left = np.array([1, -2, 3], dtype=dtype)
                right = np.array([-1, 2, -3], dtype=dtype)
                self.assertEqual(src.push(left, right), 3)
                snap = src.status()
                self.assertEqual(snap['queued_frames'], 3)
                self.assertEqual(snap['pushed_frames'], 3)
                out_l, out_r = src.render_at(12345, 3)
                self.assertEqual(out_l.dtype, np.float32)
                self.assertEqual(out_l.shape, (3,))
                np.testing.assert_array_equal(
                    out_l, left.astype(np.float32))
                np.testing.assert_array_equal(
                    out_r, right.astype(np.float32))
                self.assertIsNot(out_l, left)
                self.assertEqual(src.status()['queued_frames'], 0)
                self.assertTrue(src.status()['started'])

    def test_push_validation_does_not_pollute_buffer(self):
        src = PcmStreamSource(max_frames=8)
        src.push(np.array([1.0, 2.0], np.float32),
                 np.array([-1.0, -2.0], np.float32))
        bad_inputs = [
            (np.array([3.0, np.nan], np.float32),
             np.array([3.0, 4.0], np.float32)),
            (np.array([3.0, np.inf], np.float32),
             np.array([3.0, 4.0], np.float32)),
            (np.array([1e300, 2.0], np.float64),
             np.array([1.0, 2.0], np.float64)),
            (np.array([1.0, 2.0], np.float32),
             np.array([1.0], np.float32)),
            (np.array([[1.0, 2.0]], np.float32),
             np.array([[1.0, 2.0]], np.float32)),
            (np.array(1.0, np.float32), np.array(1.0, np.float32)),
            (np.array([True, False]),
             np.array([False, True])),
            (np.array([1, 2], np.int64), np.array([1, 2], np.int64)),
            (np.array([1.0, 2.0], np.float16),
             np.array([1.0, 2.0], np.float16)),
            (np.array(['1', '2']), np.array(['1', '2'])),
        ]
        for left, right in bad_inputs:
            with self.subTest(dtype=(left.dtype, right.dtype),
                              shape=(left.shape, right.shape)):
                with self.assertRaises(ValueError):
                    src.push(left, right)
        snap = src.status()
        self.assertEqual(snap['queued_frames'], 2)
        self.assertEqual(snap['pushed_frames'], 2)
        self.assertEqual(snap['dropped_frames'], 0)
        out_l, out_r = src.render_at(0, 2)
        np.testing.assert_array_equal(out_l, np.array([1.0, 2.0], np.float32))
        np.testing.assert_array_equal(out_r, np.array([-1.0, -2.0], np.float32))

    def test_capacity_drop_oldest_and_wrap(self):
        src = PcmStreamSource(max_frames=8)
        src.push(np.arange(5, dtype=np.float32),
                 np.arange(5, dtype=np.float32) * -1)
        out_l, _ = src.render_at(0, 2)
        np.testing.assert_array_equal(out_l, np.array([0.0, 1.0], np.float32))
        self.assertEqual(src.status()['queued_frames'], 3)
        # Push 7 frames into a queue holding 3 -> 2 oldest are dropped.
        src.push(np.arange(10, 17, dtype=np.float32),
                 np.arange(10, 17, dtype=np.float32) * -1)
        snap = src.status()
        self.assertEqual(snap['dropped_frames'], 2)
        self.assertEqual(snap['queued_frames'], 8)
        out_l, out_r = src.render_at(0, 8)
        np.testing.assert_array_equal(
            out_l, np.array([4, 10, 11, 12, 13, 14, 15, 16], np.float32))
        np.testing.assert_array_equal(out_r, -out_l)
        self.assertEqual(src.status()['queued_frames'], 0)

        # A single push larger than the ring keeps only its newest frames.
        src.push(np.arange(10, dtype=np.float32),
                 np.arange(10, dtype=np.float32))
        snap = src.status()
        self.assertEqual(snap['queued_frames'], 8)
        self.assertEqual(snap['dropped_frames'], 2 + 2)
        out_l, _ = src.render_at(0, 8)
        np.testing.assert_array_equal(
            out_l, np.arange(2, 10, dtype=np.float32))

    def test_partial_block_declick_ramp_and_followup_underrun(self):
        src = PcmStreamSource(max_frames=16)
        src.push(np.array([1.0, 2.0, 3.0], np.float32),
                 np.array([-1.0, -2.0, 0.0], np.float32))
        out_l, out_r = src.render_at(0, 5)
        np.testing.assert_array_equal(
            out_l, np.array([1.0, 2.0, 3.0, 1.5, 0.0], np.float32))
        np.testing.assert_array_equal(
            out_r, np.array([-1.0, -2.0, 0.0, 0.0, 0.0], np.float32))
        snap = src.status()
        self.assertEqual(snap['queued_frames'], 0)
        self.assertEqual(snap['underrun_samples'], 2)
        self.assertEqual(snap['underrun_events'], 0)
        self.assertTrue(snap['started'])
        # Next empty unfinished block returns None and counts an event.
        self.assertIsNone(src.render_at(5, 5))
        snap = src.status()
        self.assertEqual(snap['underrun_events'], 1)
        self.assertEqual(snap['underrun_samples'], 2)

    def test_partial_ramp_negative_last_sample(self):
        src = PcmStreamSource(max_frames=8)
        src.push(np.array([-2.0], np.float32),
                 np.array([4.0], np.float32))
        out_l, out_r = src.render_at(0, 3)
        np.testing.assert_allclose(
            out_l, np.array([-2.0, -1.0, 0.0], np.float32),
            atol=1e-6, rtol=0)
        np.testing.assert_allclose(
            out_r, np.array([4.0, 2.0, 0.0], np.float32),
            atol=1e-6, rtol=0)
        self.assertEqual(src.status()['underrun_samples'], 2)

    def test_finish_drains_then_returns_none_without_underrun(self):
        src = PcmStreamSource(max_frames=16)
        src.push(np.array([5.0, 6.0], np.float32),
                 np.array([-5.0, -6.0], np.float32))
        src.finish()
        out_l, _ = src.render_at(0, 1)
        np.testing.assert_array_equal(out_l, np.array([5.0], np.float32))
        self.assertTrue(src.status()['finished'])
        # Partial drain after finish still gets the de-click ramp.
        out_l, _ = src.render_at(1, 2)
        np.testing.assert_array_equal(out_l, np.array([6.0, 0.0], np.float32))
        snap = src.status()
        self.assertEqual(snap['underrun_samples'], 1)
        self.assertEqual(snap['underrun_events'], 0)
        # Exhausted + finished returns None without counting underrun.
        self.assertIsNone(src.render_at(3, 4))
        snap = src.status()
        self.assertEqual(snap['underrun_events'], 0)
        self.assertEqual(snap['underrun_samples'], 1)
        # Push after finish is rejected and does not revive the stream.
        self.assertEqual(src.push(np.array([7.0], np.float32),
                                  np.array([7.0], np.float32)), 0)
        self.assertEqual(src.status()['queued_frames'], 0)
        self.assertIsNone(src.render_at(7, 1))
        self.assertEqual(src.status()['pushed_frames'], 2)

    def test_finish_on_empty_and_reset(self):
        src = PcmStreamSource(max_frames=8)
        src.finish()
        self.assertIsNone(src.render_at(0, 4))
        snap = src.status()
        self.assertEqual(snap['underrun_events'], 0)
        self.assertEqual(snap['started'], False)
        self.assertTrue(snap['finished'])
        # Invalid pushes still raise even when finished.
        with self.assertRaises(ValueError):
            src.push(np.array([np.nan], np.float32),
                     np.array([0.0], np.float32))
        src.reset()
        snap = src.status()
        self.assertEqual(snap['queued_frames'], 0)
        self.assertEqual(snap['finished'], False)
        self.assertEqual(snap['started'], False)
        self.assertEqual(snap['underrun_events'], 0)
        self.assertEqual(snap['underrun_samples'], 0)
        self.assertEqual(snap['pushed_frames'], 0)
        self.assertEqual(snap['rendered_frames'], 0)
        src.push(np.array([3.0], np.float32), np.array([4.0], np.float32))
        out_l, out_r = src.render_at(0, 1)
        np.testing.assert_array_equal(out_l, np.array([3.0], np.float32))
        np.testing.assert_array_equal(out_r, np.array([4.0], np.float32))

    def test_reset_clears_all_counters(self):
        src = PcmStreamSource(max_frames=4)
        src.push(np.arange(8, dtype=np.float32),
                 np.arange(8, dtype=np.float32))
        out_l, _ = src.render_at(0, 3)
        np.testing.assert_array_equal(out_l, np.array([4, 5, 6], np.float32))
        src.render_at(3, 4)
        src.finish()
        self.assertIsNone(src.render_at(7, 1))
        snap_before = src.status()
        self.assertGreater(snap_before['dropped_frames'], 0)
        self.assertGreater(snap_before['underrun_samples'], 0)
        src.reset()
        snap = src.status()
        self.assertEqual(snap['queued_frames'], 0)
        self.assertEqual(snap['underrun_events'], 0)
        self.assertEqual(snap['underrun_samples'], 0)
        self.assertEqual(snap['dropped_frames'], 0)
        self.assertEqual(snap['pushed_frames'], 0)
        self.assertEqual(snap['rendered_frames'], 0)
        self.assertFalse(snap['finished'])
        self.assertFalse(snap['started'])

    def test_render_rejects_bad_n(self):
        src = PcmStreamSource()
        with self.assertRaises(ValueError):
            src.render_at(0, 0)
        with self.assertRaises(ValueError):
            src.render_at(0, -1)
        with self.assertRaises(ValueError):
            src.render_at(0, True)

    def test_multithreaded_push_render_no_deadlock(self):
        src = PcmStreamSource(rate=48000, max_frames=256)
        errors = []
        stop = threading.Event()
        rendered = {'blocks': 0, 'frames': 0}

        def producer():
            try:
                for i in range(300):
                    n = 32
                    base = i * n
                    val = (np.arange(base, base + n) % 17) / 17.0
                    src.push(val.astype(np.float32),
                             (-val).astype(np.float32))
            except Exception as exc:  # pragma: no cover - failure probe
                errors.append(exc)

        def consumer():
            try:
                while not stop.is_set():
                    block = src.render_at(0, 48)
                    if block is not None:
                        left, right = block
                        self.assertEqual(left.shape, (48,))
                        self.assertEqual(left.dtype, np.float32)
                        if not (np.isfinite(left).all()
                                and np.isfinite(right).all()):
                            raise AssertionError('non-finite render')
                        rendered['blocks'] += 1
                        rendered['frames'] += 48
                    else:
                        src.status()
            except Exception as exc:  # pragma: no cover - failure probe
                errors.append(exc)

        writer = threading.Thread(target=producer)
        reader = threading.Thread(target=consumer)
        reader.start()
        writer.start()
        writer.join(timeout=10)
        self.assertFalse(writer.is_alive())
        # Keep the consumer active briefly after the producer finishes.
        deadline = threading.Event()
        deadline.wait(0.02)
        stop.set()
        reader.join(timeout=10)
        self.assertFalse(reader.is_alive())
        self.assertEqual(errors, [])
        self.assertGreater(rendered['blocks'], 0)
        snap = src.status()
        self.assertEqual(
            snap['pushed_frames'],
            snap['rendered_frames'] + snap['queued_frames']
            + snap['dropped_frames'])
        # Source remains responsive after the concurrent run.
        src.reset()
        src.push(np.array([0.25], np.float32),
                 np.array([-0.25], np.float32))
        out_l, out_r = src.render_at(0, 1)
        np.testing.assert_array_equal(out_l, np.array([0.25], np.float32))
        np.testing.assert_array_equal(out_r, np.array([-0.25], np.float32))


if __name__ == '__main__':
    unittest.main()
