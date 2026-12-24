"""Single-limiter / high-amplitude / residual-continuity tests for HapticBus."""
import os
import sys
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.haptic_bus import HapticBus, limiter  # noqa: E402


def expected_limiter(x):
    arr = np.asarray(x, dtype=np.float64)
    magnitude = np.abs(arr)
    over = magnitude > 0.9
    limited = 0.9 + 0.1 * np.tanh((magnitude - 0.9) / 0.1)
    out = np.where(over, np.sign(arr) * limited, arr)
    return out.astype(np.float32)


def fmt(value):
    return float(np.float32(value))


class ConstantSource:
    def __init__(self, value):
        self.value = value
        self.return_none = False

    def render_at(self, start_sample, n):
        if self.return_none:
            return None
        left = np.full(n, self.value, dtype=np.float32)
        return left, left.copy()


class ScriptedSource:
    """Returns queued blocks then None; a block may be callable."""

    def __init__(self, blocks):
        self.blocks = list(blocks)
        self.index = 0
        self.return_none = False

    def render_at(self, start_sample, n):
        if self.return_none or self.index >= len(self.blocks):
            return None
        block = self.blocks[self.index]
        self.index += 1
        if block is None:
            return None
        if callable(block):
            return block(start_sample, n)
        return block

    @staticmethod
    def const_array(value, n):
        arr = np.full(n, value, dtype=np.float32)
        return arr, arr.copy()


class FixedArraySource:
    def __init__(self):
        self.left = None
        self.right = None
        self.mode = 'return'
        self.calls = 0

    def render_at(self, start_sample, n):
        self.calls += 1
        if self.mode == 'none':
            return None
        if self.mode == 'raise':
            raise RuntimeError('injected')
        if self.mode == 'nan':
            return (np.full(n, np.nan, np.float32),
                    np.full(n, np.nan, np.float32))
        if self.mode == 'const':
            return (np.full(n, self.left, np.float32),
                    np.full(n, self.right, np.float32))
        return self.left, self.right


def mix_expected(raw_l, raw_r, m, bed_l, bed_r):
    out_wave_l = expected_limiter(raw_l).astype(np.float64)
    out_wave_r = expected_limiter(raw_r).astype(np.float64)
    one_minus = 1.0 - m
    exp_l = (out_wave_l * m + np.asarray(bed_l, np.float64) * one_minus)
    exp_r = (out_wave_r * m + np.asarray(bed_r, np.float64) * one_minus)
    return exp_l.astype(np.float32), exp_r.astype(np.float32)


class LimiterOnceTests(unittest.TestCase):
    def test_high_amplitude_active_limited_exactly_once(self):
        for amp in (1.2, -1.5):
            with self.subTest(amp=amp):
                source = ConstantSource(amp)
                bus = HapticBus(sources=[source])
                bed = np.zeros(240, dtype=np.float32)
                bus.render(bed, bed, 0)  # complete fade-in, m = 1
                out_l, out_r = bus.render(bed, bed, 240)
                want = fmt(amp)
                once = float(limiter(want))
                twice = float(limiter(limiter(want)))
                self.assertGreater(abs(once - twice), 1e-3,
                                   'test needs a clearly non-idempotent knee')
                np.testing.assert_allclose(out_l, once, rtol=0, atol=1e-6)
                np.testing.assert_allclose(out_r, once, rtol=0, atol=1e-6)
                self.assertFalse(np.isnan(out_l).any())
                self.assertLessEqual(float(np.abs(out_l).max()), 1.0)
                snap = bus.snapshot()
                self.assertAlmostEqual(snap['last_active_raw_left'], want,
                                       places=6)
                self.assertAlmostEqual(snap['last_wave_out_left'], once,
                                       places=6)
                self.assertAlmostEqual(
                    snap['last_wave_out_left'],
                    np.sign(want) * (
                        0.9 + 0.1 * np.tanh((abs(want) - 0.9) / 0.1)),
                    places=6)

    def test_active_to_source_end_first_frame_raw_and_limiter_continuity(self):
        for amp in (1.2, -1.5):
            with self.subTest(amp=amp):
                source = ConstantSource(amp)
                bus = HapticBus(sources=[source])
                bed = np.zeros(240, dtype=np.float32)
                bus.render(bed, bed, 0)
                bus.render(bed, bed, 240)
                before = bus.snapshot()
                self.assertAlmostEqual(before['last_active_raw_left'],
                                       amp, places=6)
                last_limiter = before['last_wave_out_left']
                source.return_none = True

                # One-frame inactive block exposes raw_0 directly in state.
                out_l, out_r = bus.render(np.zeros(1, np.float32),
                                          np.zeros(1, np.float32), 480)
                want0 = last_limiter * 239.0 / 240.0
                self.assertAlmostEqual(float(out_l[0]), want0, places=6)
                self.assertAlmostEqual(float(out_r[0]), want0, places=6)
                after = bus.snapshot()
                self.assertAlmostEqual(after['residual_start_left'], amp,
                                       places=6)
                self.assertEqual(after['residual_left'], 239)
                self.assertEqual(after['m'], 239.0 / 240.0)
                # limiter(raw_0) == previous limiter(raw_last) within 1e-6.
                self.assertLessEqual(
                    abs(after['last_wave_out_left'] - last_limiter), 1e-6)
                self.assertLessEqual(
                    abs(after['last_wave_out_right']
                        - before['last_wave_out_right']), 1e-6)

    def test_active_to_inactive_full_block_first_frame_and_tail_formula(self):
        for amp in (1.2, -1.5):
            with self.subTest(amp=amp):
                source = ConstantSource(amp)
                bus = HapticBus(sources=[source])
                bed = np.zeros(240, dtype=np.float32)
                bus.render(bed, bed, 0)
                out_last, _ = bus.render(bed, bed, 240)
                out_wave_last = float(expected_limiter(amp))
                np.testing.assert_allclose(out_last, out_wave_last,
                                           atol=1e-6, rtol=0)
                source.return_none = True
                n = 48
                bed_l = np.full(n, 0.3, dtype=np.float32)
                bed_r = np.full(n, -0.2, dtype=np.float32)
                out_l, out_r = bus.render(bed_l, bed_r, 480)
                k = np.arange(n, dtype=np.float64)
                m = 239.0 / 240.0 - k / 240.0
                raw = amp * (240.0 - k) / 240.0
                exp_l, exp_r = mix_expected(raw, raw, m, bed_l, bed_r)
                np.testing.assert_allclose(out_l, exp_l, atol=1e-6, rtol=0)
                np.testing.assert_allclose(out_r, exp_r, atol=1e-6, rtol=0)
                # First mixed frame difference follows the 1/240 step bound.
                diff = abs(float(out_l[0]) - float(out_last[-1]))
                bound = (abs(out_wave_last) + abs(float(bed_l[0]))) / 240.0
                self.assertLessEqual(diff, bound + 1e-6)
                self.assertLessEqual(
                    abs(float(out_l[0])
                        - (out_wave_last * 239.0 / 240.0
                           + 0.3 / 240.0)),
                    1e-6)

    def test_inactive_to_active_resumes_residual_without_reset(self):
        # Active -> inactive for one frame leaves residual_left = 239 and
        # m = 239/240; active again with a zero first sample continues the
        # residual decay and applies limiter(raw) exactly once.
        source = ScriptedSource([])
        bus = HapticBus(sources=[source])
        bed = np.zeros(240, dtype=np.float32)
        source.blocks = [
            ScriptedSource.const_array(1.2, 240),
            None,
        ]
        bus.render(bed, bed, 0)
        source.return_none = True
        bus.render(np.zeros(1, np.float32), np.zeros(1, np.float32), 240)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 239)
        self.assertAlmostEqual(snap['residual_start_left'], 1.2, places=6)

        source.return_none = False
        source.index = 0
        source.blocks = [
            lambda start, n: (np.zeros(n, np.float32),
                              np.zeros(n, np.float32)),
        ]
        out_l, out_r = bus.render(np.zeros(1, np.float32),
                                  np.zeros(1, np.float32), 241)
        raw0 = 1.2 * 239.0 / 240.0
        self.assertAlmostEqual(float(out_l[0]), float(limiter(raw0)),
                               places=6)
        self.assertAlmostEqual(float(out_r[0]), float(limiter(raw0)),
                               places=6)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 238)
        self.assertAlmostEqual(snap['residual_start_left'], 1.2, places=6)
        self.assertEqual(snap['m'], 1.0)
        self.assertAlmostEqual(snap['last_active_raw_left'], raw0,
                               places=6)
        self.assertLessEqual(
            abs(snap['last_wave_out_left'] - float(limiter(raw0))), 1e-6)
        # Not a second limiter applied to the already limited residual.
        self.assertNotAlmostEqual(
            float(limiter(raw0)), float(limiter(limiter(raw0))), places=3)

    def test_inactive_to_active_nonzero_first_sample_sums_before_limiter(self):
        source = ScriptedSource([])
        bus = HapticBus(sources=[source])
        bed = np.zeros(240, dtype=np.float32)
        source.blocks = [ScriptedSource.const_array(1.2, 240), None]
        bus.render(bed, bed, 0)
        source.return_none = True
        bus.render(np.zeros(1, np.float32), np.zeros(1, np.float32), 240)
        # Reactivate with 1.2 on the first frame: raw = 1.2 + residual.
        source.return_none = False
        source.index = 0
        source.blocks = [ScriptedSource.const_array(1.2, 1)]
        out_l, _ = bus.render(np.zeros(1, np.float32),
                              np.zeros(1, np.float32), 241)
        raw0 = 1.2 + 1.2 * 239.0 / 240.0
        self.assertAlmostEqual(float(out_l[0]), float(limiter(raw0)),
                               places=6)
        snap = bus.snapshot()
        self.assertAlmostEqual(snap['last_active_raw_left'], raw0, places=6)
        # Double limiter would compress each addend separately.
        separate = float(limiter(1.2)) + float(limiter(1.2 * 239.0 / 240.0))
        self.assertGreater(abs(float(limiter(raw0)) - separate), 1e-3)

    def test_pause_resume_high_amplitude_single_limiter_from_zero(self):
        for amp in (1.2, -1.5):
            with self.subTest(amp=amp):
                source = ConstantSource(amp)
                bus = HapticBus(sources=[source])
                bed = np.zeros(240, dtype=np.float32)
                bus.render(bed, bed, 0)
                bus.render(bed, bed, 240)
                bus.pause()
                out_l, out_r = bus.render(
                    np.full(48, 0.1, np.float32),
                    np.full(48, -0.1, np.float32), 480)
                self.assertEqual(bus.snapshot()['m'], 0.0)
                bus.resume()
                out_l, out_r = bus.render(bed, bed, 480)
                frames = np.arange(1, 241, dtype=np.float64) / 240.0
                # First frame is limiter(amp) * (1/240), not a double limit.
                self.assertAlmostEqual(
                    float(out_l[0]), float(limiter(amp)) / 240.0, places=6)
                self.assertAlmostEqual(float(out_l[-1]), float(limiter(amp)),
                                       places=6)
                exp = (float(expected_limiter(amp)) * frames).astype(
                    np.float32)
                np.testing.assert_allclose(out_l, exp, atol=1e-6, rtol=0)
                self.assertFalse(np.isnan(out_l).any())
                self.assertLessEqual(float(np.abs(out_l).max()), 1.0)
                self.assertEqual(bus.snapshot()['m'], 1.0)

    def test_tail_residual_recovery_continues_then_source_end_resets_tail(self):
        source = ScriptedSource([])
        bus = HapticBus(sources=[source])
        source.blocks = [ScriptedSource.const_array(1.2, 40)]
        out_l, _ = bus.render(np.zeros(40, np.float32),
                              np.zeros(40, np.float32), 0)
        snap = bus.snapshot()
        self.assertAlmostEqual(snap['m'], 40.0 / 240.0, places=6)
        self.assertAlmostEqual(snap['last_active_raw_left'], 1.2, places=6)
        self.assertEqual(snap['residual_left'], 0)

        # Tail begins: residual reset to a full 240 frames from last raw.
        source.blocks = []
        source.return_none = True
        out_l, _ = bus.render(np.zeros(10, np.float32),
                              np.zeros(10, np.float32), 40)
        k = np.arange(10, dtype=np.float64)
        m = (40.0 - (k + 1.0)) / 240.0
        raw = 1.2 * (240.0 - k) / 240.0
        exp_l, _ = mix_expected(raw, raw, m,
                                np.zeros(10, np.float32),
                                np.zeros(10, np.float32))
        np.testing.assert_allclose(out_l, exp_l, atol=1e-6, rtol=0)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 230)
        self.assertAlmostEqual(snap['residual_start_left'], 1.2, places=6)
        self.assertAlmostEqual(snap['m'], 30.0 / 240.0, places=6)

        # Reactivate while the residual is still alive: it keeps decaying and
        # is summed into raw before the single limiter.
        source.return_none = False
        source.index = 0
        source.blocks = [ScriptedSource.const_array(1.2, 10)]
        out_l, _ = bus.render(np.zeros(10, np.float32),
                              np.zeros(10, np.float32), 50)
        k = np.arange(10, dtype=np.float64)
        m = (30.0 + (k + 1.0)) / 240.0
        raw = 1.2 + 1.2 * (230.0 - k) / 240.0
        exp_l, _ = mix_expected(raw, raw, m,
                                np.zeros(10, np.float32),
                                np.zeros(10, np.float32))
        np.testing.assert_allclose(out_l, exp_l, atol=1e-6, rtol=0)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 220)
        self.assertAlmostEqual(snap['residual_start_left'], 1.2, places=6)
        self.assertAlmostEqual(snap['m'], 40.0 / 240.0, places=6)
        last_raw = 1.2 + 1.2 * 221.0 / 240.0
        self.assertAlmostEqual(snap['last_active_raw_left'], last_raw,
                               places=6)

        # Ending again while residual_left > 0 intentionally resets the tail
        # to a fresh 240 frames starting from the latest active raw value.
        source.blocks = []
        source.return_none = True
        out_l, _ = bus.render(np.zeros(1, np.float32),
                              np.zeros(1, np.float32), 60)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 239)
        self.assertAlmostEqual(snap['residual_start_left'], last_raw,
                               places=6)
        self.assertAlmostEqual(snap['m'], 39.0 / 240.0, places=6)
        self.assertAlmostEqual(
            float(out_l[0]), float(limiter(last_raw)) * 39.0 / 240.0,
            places=6)

    def test_exception_at_high_amplitude_resets_and_recovers_single_limiter(self):
        source = FixedArraySource()
        source.mode = 'const'
        source.left = 1.2
        source.right = -1.5
        bus = HapticBus(sources=[source])
        bed = np.zeros(240, dtype=np.float32)
        bus.render(bed, bed, 0)
        out_l, out_r = bus.render(bed, bed, 240)
        np.testing.assert_allclose(out_l, float(limiter(1.2)), atol=1e-6,
                                   rtol=0)
        np.testing.assert_allclose(out_r, float(limiter(-1.5)), atol=1e-6,
                                   rtol=0)

        for error_index, mode in enumerate(('raise', 'nan'), start=1):
            with self.subTest(mode=mode):
                source.mode = mode
                bed_l = np.full(48, 0.25, dtype=np.float32)
                bed_r = np.full(48, -0.25, dtype=np.float32)
                out_l, out_r = bus.render(bed_l, bed_r, 480)
                self.assertIs(out_l, bed_l)
                self.assertIs(out_r, bed_r)
                self.assertTrue(np.isfinite(out_l).all())
                snap = bus.snapshot()
                self.assertEqual(snap['m'], 0.0)
                self.assertEqual(snap['residual_left'], 0)
                self.assertEqual(snap['residual_start'], (0.0, 0.0))
                self.assertFalse(snap['prev_active'])
                self.assertEqual(snap['last_active_raw'], (0.0, 0.0))
                self.assertEqual(snap['last_wave_out'], (0.0, 0.0))
                self.assertEqual(snap['errors'], error_index)
                # Recover with the opposite high-amplitude constant source.
                source.mode = 'const'
                source.left = -1.5
                source.right = -1.5
                bed_zero = np.zeros(480, dtype=np.float32)
                out_l, out_r = bus.render(bed_zero, bed_zero, 528)
                want = float(limiter(-1.5))
                self.assertAlmostEqual(float(out_l[0]), want / 240.0,
                                       places=6)
                self.assertAlmostEqual(float(out_l[-1]), want, places=6)
                np.testing.assert_allclose(
                    out_l, (want * (np.arange(1, 481) / 240.0).clip(max=1.0)
                            ).astype(np.float32), atol=1e-6, rtol=0)
                self.assertEqual(bus.snapshot()['residual_left'], 0)

    def test_snapshot_last_wave_out_equals_single_limiter_of_raw(self):
        source = FixedArraySource()
        n = 48
        source.left = np.linspace(-1.5, 1.5, n, dtype=np.float32)
        source.right = np.linspace(1.4, -1.2, n, dtype=np.float32)
        source.mode = 'return'
        bus = HapticBus(sources=[source])
        bed = np.zeros(n, dtype=np.float32)
        out_l, out_r = bus.render(bed, bed, 0)
        k = np.arange(1, n + 1, dtype=np.float64) / 240.0
        exp_l, exp_r = mix_expected(
            source.left.astype(np.float64), source.right.astype(np.float64),
            k, bed, bed)
        np.testing.assert_allclose(out_l, exp_l, atol=1e-6, rtol=0)
        np.testing.assert_allclose(out_r, exp_r, atol=1e-6, rtol=0)
        snap = bus.snapshot()
        self.assertAlmostEqual(
            snap['last_active_raw_left'], float(source.left[-1]), places=6)
        self.assertAlmostEqual(
            snap['last_active_raw_right'], float(source.right[-1]), places=6)
        self.assertAlmostEqual(
            snap['last_wave_out_left'], float(limiter(source.left[-1])),
            places=6)
        self.assertAlmostEqual(
            snap['last_wave_out_right'], float(limiter(source.right[-1])),
            places=6)

        # Inactive block: last_wave_out is limiter(residual_last).
        source.mode = 'none'
        out_l, out_r = bus.render(bed, bed, n)
        k = np.arange(n, dtype=np.float64)
        m = (48.0 - (k + 1.0)) / 240.0
        raw_l = float(source.left[-1]) * (240.0 - k) / 240.0
        raw_r = float(source.right[-1]) * (240.0 - k) / 240.0
        exp_l, exp_r = mix_expected(raw_l, raw_r, m, bed, bed)
        np.testing.assert_allclose(out_l, exp_l, atol=1e-6, rtol=0)
        np.testing.assert_allclose(out_r, exp_r, atol=1e-6, rtol=0)
        snap = bus.snapshot()
        self.assertAlmostEqual(
            snap['last_wave_out_left'], float(limiter(raw_l[-1])),
            places=6)
        self.assertAlmostEqual(
            snap['last_wave_out_right'], float(limiter(raw_r[-1])),
            places=6)
        self.assertAlmostEqual(snap['residual_start_left'],
                               float(source.left[-1]), places=6)
        self.assertAlmostEqual(snap['residual_start_right'],
                               float(source.right[-1]), places=6)


if __name__ == '__main__':
    unittest.main()
