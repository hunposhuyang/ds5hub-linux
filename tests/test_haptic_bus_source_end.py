"""Source end / partial / underrun / pause / teardown tests for HapticBus."""
import os
import sys
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.haptic_bus import HapticBus, PcmStreamSource, limiter  # noqa: E402


def expected_limiter(x):
    arr = np.asarray(x, dtype=np.float64)
    magnitude = np.abs(arr)
    over = magnitude > 0.9
    limited = 0.9 + 0.1 * np.tanh((magnitude - 0.9) / 0.1)
    out = np.where(over, np.sign(arr) * limited, arr)
    return out.astype(np.float32)


def mix(raw_l, raw_r, m, bed_l, bed_r):
    one_minus = 1.0 - m
    out_l = (expected_limiter(raw_l).astype(np.float64) * m
             + np.asarray(bed_l, dtype=np.float64) * one_minus)
    out_r = (expected_limiter(raw_r).astype(np.float64) * m
             + np.asarray(bed_r, dtype=np.float64) * one_minus)
    return out_l.astype(np.float32), out_r.astype(np.float32)


class StereoSource:
    def __init__(self, left=0.0, right=0.0):
        self.left = left
        self.right = right
        self.return_none = False
        self.calls = 0
        self.override = None

    def render_at(self, start_sample, n):
        self.calls += 1
        if self.override is not None:
            return self.override(start_sample, n)
        if self.return_none:
            return None
        left = np.full(n, self.left, dtype=np.float32)
        right = np.full(n, self.right, dtype=np.float32)
        return left, right


class MixedBusSource:
    """Valid constant block first, then an injected failure mode."""

    def __init__(self):
        self.mode = 'valid'
        self.calls = 0

    def render_at(self, start_sample, n):
        self.calls += 1
        if self.mode == 'valid':
            left = np.full(n, 0.5, dtype=np.float32)
            return left, left.copy()
        if self.mode == 'raise':
            raise RuntimeError('source failed')
        if self.mode == 'nan':
            return (np.full(n, np.nan, np.float32),
                    np.full(n, np.nan, np.float32))
        if self.mode == 'short':
            return (np.zeros(n - 1, np.float32),
                    np.zeros(n - 1, np.float32))
        raise AssertionError(self.mode)


class SourceEndTests(unittest.TestCase):
    def test_nonzero_source_end_tail_continuity_and_bed_restore(self):
        source = StereoSource(left=0.8, right=-0.6)
        bus = HapticBus(sources=[source])
        bed0 = np.zeros(240, dtype=np.float32)
        bus.render(bed0, bed0, 0)
        out_l, out_r = bus.render(np.zeros(48, dtype=np.float32),
                                  np.zeros(48, dtype=np.float32), 240)
        np.testing.assert_allclose(out_l, 0.8, atol=1e-6, rtol=0)
        np.testing.assert_allclose(out_r, -0.6, atol=1e-6, rtol=0)
        prev_l, prev_r = float(out_l[-1]), float(out_r[-1])
        self.assertEqual(bus.snapshot()['m'], 1.0)

        source.return_none = True
        n = 48
        bed_value = 0.05
        bed_l = np.full(n, bed_value, dtype=np.float32)
        bed_r = np.full(n, -bed_value, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 288)
        k = np.arange(n, dtype=np.float64)
        m = 239.0 / 240.0 - k / 240.0
        raw_l = 0.8 * (240.0 - k) / 240.0
        raw_r = -0.6 * (240.0 - k) / 240.0
        exp_l, exp_r = mix(raw_l, raw_r, m, bed_l, bed_r)
        np.testing.assert_allclose(out_l, exp_l, atol=1e-6, rtol=0)
        np.testing.assert_allclose(out_r, exp_r, atol=1e-6, rtol=0)
        # No silence dip at the boundary and step bounded by the fade rate.
        self.assertGreater(float(out_l[0]), 0.5 * prev_l)
        self.assertLess(float(out_r[0]), 0.5 * prev_r)
        self.assertLessEqual(
            abs(float(out_l[0]) - prev_l),
            (abs(prev_l) + abs(bed_value)) / 240.0 + 1e-6)
        self.assertLessEqual(
            abs(float(out_r[0]) - prev_r),
            (abs(prev_r) + abs(bed_value)) / 240.0 + 1e-6)
        snap = bus.snapshot()
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 192)
        self.assertAlmostEqual(snap['residual_start_left'], 0.8, places=6)
        self.assertAlmostEqual(snap['residual_start_right'], -0.6,
                               places=6)

        # Finish the remaining 192 tail frames and verify state is cleared.
        for _ in range(4):
            out_l, out_r = bus.render(
                np.full(48, bed_value, np.float32),
                np.full(48, -bed_value, np.float32), 336)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 0)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))
        self.assertFalse(snap['prev_active'])
        # Bed is restored (not faded to silence), then passed by identity.
        np.testing.assert_array_equal(
            out_l[47:], bed_l[47:])
        idle_l = np.full(32, 0.2, dtype=np.float32)
        idle_r = np.full(32, -0.2, dtype=np.float32)
        out_l_idle, out_r_idle = bus.render(idle_l, idle_r, 528)
        self.assertIs(out_l_idle, idle_l)
        self.assertIs(out_r_idle, idle_r)

    def test_sudden_none_resets_previous_tail_to_fresh_240_frames(self):
        source = StereoSource(left=0.7, right=0.7)
        bus = HapticBus(sources=[source])
        bed0 = np.zeros(240, dtype=np.float32)
        bus.render(bed0, bed0, 0)
        source.return_none = True
        bus.render(np.zeros(48, np.float32),
                   np.zeros(48, np.float32), 240)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 192)
        self.assertAlmostEqual(snap['residual_start_left'], 0.7, places=6)

        # Active block while residual is still alive; residual continues.
        source.return_none = False
        bus.render(np.zeros(48, np.float32),
                   np.zeros(48, np.float32), 288)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 144)
        self.assertEqual(snap['m'], 1.0)
        last_raw = snap['last_active_raw_left']
        self.assertAlmostEqual(
            last_raw, 0.7 + 0.7 * 145.0 / 240.0, places=6)

        # Sudden None: active->inactive intentionally resets the safety tail
        # to a full 240 frames from the new last_active_raw.
        source.return_none = True
        out_l, _ = bus.render(np.zeros(1, np.float32),
                              np.zeros(1, np.float32), 336)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 239)
        self.assertAlmostEqual(snap['residual_start_left'], last_raw,
                               places=6)
        self.assertFalse(snap['prev_active'])
        self.assertAlmostEqual(snap['m'], 239.0 / 240.0, places=6)
        self.assertAlmostEqual(
            float(out_l[0]), float(limiter(last_raw)) * 239.0 / 240.0,
            places=6)

        # Also check a mid-fade sudden None (m < 1, residual was 0).
        source2 = StereoSource(left=0.6, right=0.6)
        bus2 = HapticBus(sources=[source2])
        bus2.render(np.zeros(100, np.float32),
                    np.zeros(100, np.float32), 0)
        source2.return_none = True
        out_l, _ = bus2.render(np.zeros(1, np.float32),
                               np.zeros(1, np.float32), 100)
        snap = bus2.snapshot()
        self.assertEqual(snap['residual_left'], 239)
        self.assertAlmostEqual(snap['residual_start_left'], 0.6, places=6)
        self.assertAlmostEqual(snap['m'], 99.0 / 240.0, places=6)
        self.assertAlmostEqual(
            float(out_l[0]), 0.6 * 99.0 / 240.0, places=6)

    def test_finish_mid_block_drains_with_ramp_then_clean_tail(self):
        pcm = PcmStreamSource()
        pcm.push(np.full(100, 0.4, dtype=np.float32),
                 np.full(100, -0.4, dtype=np.float32))
        pcm.finish()
        bus = HapticBus(sources=[pcm])
        n = 480
        bed_value = 0.05
        bed_l = np.full(n, bed_value, dtype=np.float32)
        bed_r = np.full(n, -bed_value, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 0)

        source_l = np.empty(n, dtype=np.float64)
        source_l[:100] = 0.4
        ramp = 1.0 - np.arange(1, 381, dtype=np.float64) / 380.0
        source_l[100:] = (0.4 * ramp).astype(np.float32)
        m = np.minimum(1.0, np.arange(1, n + 1, dtype=np.float64) / 240.0)
        exp_l, exp_r = mix(source_l, -source_l, m, bed_l, bed_r)
        np.testing.assert_allclose(out_l, exp_l, atol=1e-6, rtol=0)
        np.testing.assert_allclose(out_r, exp_r, atol=1e-6, rtol=0)
        self.assertEqual(float(out_l[-1]), 0.0)
        self.assertEqual(float(out_r[-1]), 0.0)
        status = pcm.status()
        self.assertTrue(status['finished'])
        self.assertEqual(status['queued_frames'], 0)
        self.assertEqual(status['underrun_samples'], 380)
        self.assertEqual(status['underrun_events'], 0)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 1.0)
        self.assertAlmostEqual(snap['last_active_raw_left'], 0.0,
                               places=6)

        # Finished+empty source returns None without an underrun event and
        # the bus starts its tail from raw 0 (bed fades back in).
        out_l2, out_r2 = bus.render(np.full(48, bed_value, np.float32),
                                    np.full(48, -bed_value, np.float32),
                                    480)
        self.assertAlmostEqual(float(out_l2[0]), bed_value / 240.0,
                               places=6)
        self.assertAlmostEqual(float(out_r2[0]), -bed_value / 240.0,
                               places=6)
        self.assertLessEqual(
            abs(float(out_l2[0]) - float(out_l[-1])),
            (abs(float(out_l[-1])) + bed_value) / 240.0 + 1e-6)
        self.assertEqual(pcm.status()['underrun_events'], 0)
        snap = bus.snapshot()
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 192)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))
        self.assertAlmostEqual(snap['m'], 192.0 / 240.0, places=6)

    def test_finish_with_large_queue_drains_across_blocks(self):
        pcm = PcmStreamSource()
        data = np.linspace(0.1, 0.5, 600, dtype=np.float32)
        pcm.push(data, -data)
        pcm.finish()
        bus = HapticBus(sources=[pcm])
        out_l, _ = bus.render(np.zeros(480, np.float32),
                              np.zeros(480, np.float32), 0)
        self.assertEqual(pcm.status()['queued_frames'], 120)
        self.assertAlmostEqual(float(out_l[-1]), float(data[479]),
                               places=6)
        out2_l, _ = bus.render(np.zeros(480, np.float32),
                               np.zeros(480, np.float32), 480)
        # 120 remaining frames then a 360-frame ramp from data[599] to 0.
        ramp = 1.0 - np.arange(1, 361, dtype=np.float64) / 360.0
        expected_tail = (float(data[-1]) * ramp).astype(np.float32)
        np.testing.assert_allclose(
            out2_l[120:], expected_tail, atol=1e-6, rtol=0)
        self.assertEqual(float(out2_l[-1]), 0.0)
        status = pcm.status()
        self.assertEqual(status['queued_frames'], 0)
        self.assertEqual(status['underrun_samples'], 360)
        self.assertIsNone(pcm.render_at(960, 8))
        self.assertEqual(pcm.status()['underrun_events'], 0)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 1.0)
        self.assertAlmostEqual(snap['last_active_raw_left'], 0.0,
                               places=6)

    def test_partial_block_ramp_underrun_and_continuity(self):
        pcm = PcmStreamSource()
        pcm.push(np.array([0.2, 0.4, 0.3], dtype=np.float32),
                 np.array([-0.2, -0.4, -0.3], dtype=np.float32))
        bus = HapticBus(sources=[pcm])
        n = 48
        bed_value = 0.1
        bed_l = np.full(n, bed_value, dtype=np.float32)
        bed_r = np.full(n, -bed_value, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 0)
        source_l = np.zeros(n, dtype=np.float64)
        source_l[:3] = [0.2, 0.4, 0.3]
        ramp = 1.0 - np.arange(1, 46, dtype=np.float64) / 45.0
        source_l[3:] = (0.3 * ramp).astype(np.float32)
        m = np.arange(1, n + 1, dtype=np.float64) / 240.0
        exp_l, exp_r = mix(source_l, -source_l, m, bed_l, bed_r)
        np.testing.assert_allclose(out_l, exp_l, atol=1e-6, rtol=0)
        np.testing.assert_allclose(out_r, exp_r, atol=1e-6, rtol=0)
        self.assertAlmostEqual(float(out_l[-1]), bed_value * (192.0 / 240.0),
                               places=6)
        status = pcm.status()
        self.assertEqual(status['queued_frames'], 0)
        self.assertEqual(status['underrun_samples'], 45)
        self.assertEqual(status['underrun_events'], 0)
        self.assertTrue(status['started'])
        snap = bus.snapshot()
        self.assertAlmostEqual(snap['last_active_raw_left'], 0.0,
                               places=6)

        # Next empty block returns None -> underrun event and safety tail.
        out_l2, _ = bus.render(np.full(n, bed_value, np.float32),
                               np.full(n, -bed_value, np.float32), n)
        self.assertEqual(pcm.status()['underrun_events'], 1)
        snap = bus.snapshot()
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 192)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))
        self.assertLessEqual(
            abs(float(out_l2[0]) - float(out_l[-1])),
            (abs(float(out_l[-1])) + bed_value) / 240.0 + 1e-6)

        # Consume the rest of the silent residual tail, then idle.
        for i in range(4):
            bus.render(np.full(n, bed_value, np.float32),
                       np.full(n, -bed_value, np.float32), 2 * n + i * n)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 0)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))
        idle_l = np.full(16, 0.2, dtype=np.float32)
        idle_r = np.full(16, -0.2, dtype=np.float32)
        out_l_idle, out_r_idle = bus.render(idle_l, idle_r, 4096)
        self.assertIs(out_l_idle, idle_l)
        self.assertIs(out_r_idle, idle_r)

    def test_start_before_data_underrun_returns_bed_not_zero_block(self):
        pcm = PcmStreamSource()
        bus = HapticBus(sources=[pcm])
        bed_l = np.full(48, 0.2, dtype=np.float32)
        bed_r = np.full(48, -0.2, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 0)
        self.assertIs(out_l, bed_l)
        self.assertIs(out_r, bed_r)
        np.testing.assert_array_equal(out_l, bed_l)
        np.testing.assert_array_equal(out_r, bed_r)
        self.assertEqual(pcm.status()['underrun_events'], 1)
        self.assertFalse(pcm.status()['started'])
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 0.0)
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 0)

        bus.render(bed_l, bed_r, 48)
        self.assertEqual(pcm.status()['underrun_events'], 2)

        pcm.push(np.full(48, 0.5, dtype=np.float32),
                 np.full(48, -0.5, dtype=np.float32))
        out_l, _ = bus.render(bed_l, bed_r, 96)
        self.assertEqual(pcm.status()['underrun_events'], 2)
        frames = np.arange(1, 49, dtype=np.float64) / 240.0
        exp_l = 0.5 * frames + 0.2 * (1.0 - frames)
        np.testing.assert_allclose(out_l, exp_l.astype(np.float32),
                                   atol=1e-6, rtol=0)
        self.assertEqual(pcm.status()['queued_frames'], 0)
        # Empty again without finish -> None + underrun event + safety tail.
        out_l2, _ = bus.render(bed_l, bed_r, 144)
        self.assertEqual(pcm.status()['underrun_events'], 3)
        snap = bus.snapshot()
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 192)
        self.assertAlmostEqual(snap['residual_start_left'], 0.5, places=6)

    def test_pause_resume_preserves_queued_data_without_underrun(self):
        pcm = PcmStreamSource()
        data = np.linspace(0.1, 0.7, 100, dtype=np.float32)
        pcm.push(data, -data)
        bus = HapticBus(sources=[pcm])
        bed = np.zeros(48, dtype=np.float32)
        bus.render(bed, bed, 0)
        self.assertEqual(pcm.status()['rendered_frames'], 48)
        self.assertEqual(pcm.status()['queued_frames'], 52)
        self.assertEqual(pcm.status()['underrun_events'], 0)
        self.assertEqual(pcm.status()['underrun_samples'], 0)

        bus.pause()
        paused_bed_l = np.full(48, 0.15, dtype=np.float32)
        paused_bed_r = np.full(48, -0.15, dtype=np.float32)
        out_l, out_r = bus.render(paused_bed_l, paused_bed_r, 48)
        self.assertIs(out_l, paused_bed_l)
        self.assertIs(out_r, paused_bed_r)
        self.assertEqual(pcm.status()['rendered_frames'], 48)
        self.assertEqual(pcm.status()['queued_frames'], 52)
        self.assertEqual(pcm.status()['underrun_events'], 0)
        self.assertTrue(bus.snapshot()['paused'])
        self.assertEqual(bus.snapshot()['m'], 0.0)

        bus.resume()
        # Render exactly the remaining 52 frames: no ramp, no underrun.
        out_l, _ = bus.render(np.zeros(52, dtype=np.float32),
                              np.zeros(52, dtype=np.float32), 96)
        frames = np.arange(1, 53, dtype=np.float64) / 240.0
        exp_l = data[48:] * frames
        np.testing.assert_allclose(out_l, exp_l.astype(np.float32),
                                   atol=1e-6, rtol=0)
        status = pcm.status()
        self.assertEqual(status['queued_frames'], 0)
        self.assertEqual(status['rendered_frames'], 100)
        self.assertEqual(status['underrun_events'], 0)
        self.assertEqual(status['underrun_samples'], 0)
        self.assertEqual(bus.snapshot()['m'], 52.0 / 240.0)

        # Pause/resume once more with an empty unfinished queue: pause/resume
        # cleared prev_active/m, so the first resumed block is idle and the
        # empty source only counts an underrun (no safety tail is started).
        bus.pause()
        self.assertIs(bus.render(paused_bed_l, paused_bed_r, 148)[0],
                      paused_bed_l)
        bus.resume()
        out_l2, _ = bus.render(np.zeros(48, dtype=np.float32),
                               np.zeros(48, dtype=np.float32), 148)
        self.assertEqual(pcm.status()['underrun_events'], 1)
        self.assertEqual(pcm.status()['underrun_samples'], 0)
        snap = bus.snapshot()
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 0)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))

    def test_teardown_reset_clears_queue_tail_and_counters(self):
        pcm = PcmStreamSource()
        pcm.push(np.full(200, 0.5, dtype=np.float32),
                 np.full(200, -0.5, dtype=np.float32))
        bus = HapticBus(sources=[pcm])
        bed = np.zeros(48, dtype=np.float32)
        bus.render(bed, bed, 0)
        self.assertGreater(bus.snapshot()['m'], 0.0)
        self.assertEqual(pcm.status()['queued_frames'], 152)
        pcm.finish()
        bus.reset(clear_sources=True)
        status = pcm.status()
        self.assertEqual(status['queued_frames'], 0)
        self.assertFalse(status['finished'])
        self.assertFalse(status['started'])
        self.assertEqual(status['pushed_frames'], 0)
        self.assertEqual(status['rendered_frames'], 0)
        self.assertEqual(status['underrun_events'], 0)
        self.assertEqual(status['underrun_samples'], 0)
        snap = bus.snapshot()
        self.assertEqual(snap['sources'], 1)
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 0)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['last_active_raw'], (0.0, 0.0))
        self.assertEqual(snap['last_wave_out'], (0.0, 0.0))
        self.assertEqual(snap['errors'], 0)
        self.assertEqual(snap['blocks'], 0)

        # No stale queued data survives; reset source is empty/not finished.
        bed_l = np.full(32, 0.25, dtype=np.float32)
        bed_r = np.full(32, -0.25, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 0)
        self.assertIs(out_l, bed_l)
        self.assertIs(out_r, bed_r)
        self.assertEqual(pcm.status()['underrun_events'], 1)
        self.assertEqual(pcm.status()['underrun_samples'], 0)

    def test_exception_fallback_preserves_other_source_queue(self):
        failing = MixedBusSource()
        pcm = PcmStreamSource()
        data = np.full(48, 0.25, dtype=np.float32)
        pcm.push(data, -data)
        bus = HapticBus()
        bus.add_source(failing)
        bus.add_source(pcm)
        bed_l = np.full(48, 0.2, dtype=np.float32)
        bed_r = np.full(48, -0.2, dtype=np.float32)

        for idx, mode in enumerate(('raise', 'nan', 'short'), start=1):
            failing.mode = mode
            out_l, out_r = bus.render(bed_l, bed_r, idx * 48)
            self.assertIs(out_l, bed_l)
            self.assertIs(out_r, bed_r)
            self.assertTrue(np.isfinite(out_l).all())
            snap = bus.snapshot()
            self.assertEqual(snap['m'], 0.0)
            self.assertEqual(snap['residual_left'], 0)
            self.assertEqual(snap['residual_start'], (0.0, 0.0))
            self.assertFalse(snap['prev_active'])
            self.assertEqual(snap['last_active_raw'], (0.0, 0.0))
            self.assertEqual(snap['errors'], idx)
            # Failing source is first, so PcmStreamSource was not consumed.
            self.assertEqual(pcm.status()['queued_frames'], 48)
            self.assertEqual(pcm.status()['rendered_frames'], 0)

        # Remove the failing source: queued PCM data is still intact and
        # starts a fresh fade-in from m=0.
        failing.mode = 'valid'
        self.assertTrue(bus.remove_source(1))
        np.testing.assert_array_equal(bed_l, np.full(48, 0.2, np.float32))
        out_l, _ = bus.render(np.zeros(48, dtype=np.float32),
                              np.zeros(48, dtype=np.float32), 192)
        frames = np.arange(1, 49, dtype=np.float64) / 240.0
        np.testing.assert_allclose(
            out_l, (0.25 * frames).astype(np.float32), atol=1e-6, rtol=0)
        self.assertEqual(pcm.status()['queued_frames'], 0)
        self.assertEqual(pcm.status()['rendered_frames'], 48)

    def test_no_silence_dip_across_active_end_restart(self):
        bed_value = 0.07
        n = 480
        source = StereoSource(left=0.6, right=0.6)
        bus = HapticBus(sources=[source])
        bed_l = np.full(n, bed_value, dtype=np.float32)
        bed_r = np.full(n, -bed_value, dtype=np.float32)
        # Settle active at m=1.
        bus.render(bed_l[:240], bed_r[:240], 0)
        active_out, _ = bus.render(bed_l, bed_r, 240)
        prev = float(active_out[-1])
        self.assertAlmostEqual(prev, 0.6 * 1.0 + bed_value * 0.0, places=6)

        # Source ends; tail fades waveform out and bed back in.
        source.return_none = True
        tail_out, _ = bus.render(bed_l, bed_r, 720)
        self.assertTrue(np.isfinite(tail_out).all())
        self.assertLessEqual(float(np.abs(tail_out).max()), 1.0)
        self.assertLessEqual(
            abs(float(tail_out[0]) - prev),
            (abs(0.6) + abs(bed_value)) / 240.0 + 1e-6)
        # No silent hole: first frame stays near the active level; after
        # 240 frames the bed is restored exactly.
        self.assertGreater(float(tail_out[0]), 0.5)
        np.testing.assert_array_equal(tail_out[240:], bed_l[240:])
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 0)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))

        # Restart with a source whose first sample is zero (smooth start).
        ramp_up = np.zeros(n, dtype=np.float32)
        ramp_up[1:] = np.linspace(0.0, 0.6, n - 1, dtype=np.float32)
        source.return_none = False
        source.override = lambda start, n_: (ramp_up[:n_],
                                             ramp_up[:n_].copy())
        restart_out, _ = bus.render(bed_l, bed_r, 1200)
        self.assertTrue(np.isfinite(restart_out).all())
        frames = np.minimum(
            1.0, np.arange(1, n + 1, dtype=np.float64) / 240.0)
        exp_l, _ = mix(ramp_up.astype(np.float64), ramp_up.astype(np.float64),
                       frames, bed_l, bed_r)
        np.testing.assert_allclose(restart_out, exp_l, atol=1e-6, rtol=0)
        # First restart frame: raw=0, m=1/240, so output is bed*239/240.
        self.assertAlmostEqual(float(restart_out[0]),
                               bed_value * 239.0 / 240.0, places=6)
        self.assertLessEqual(
            abs(float(restart_out[0]) - bed_value),
            (0.0 + abs(bed_value)) / 240.0 + 1e-6)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 1.0)
        self.assertTrue(snap['prev_active'])


if __name__ == '__main__':
    unittest.main()
