"""Short-block ramp, boundary continuity and block-size invariance tests."""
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


class ConstantSource:
    def __init__(self, value):
        self.value = value
        self.return_none = False
        self.calls = 0

    def render_at(self, start_sample, n):
        self.calls += 1
        if self.return_none:
            return None
        left = np.full(n, self.value, dtype=np.float32)
        return left, left.copy()


class CountingNoneSource:
    def __init__(self):
        self.calls = 0

    def render_at(self, start_sample, n):
        self.calls += 1
        return None


def split_lengths(total, max_chunk):
    chunks = []
    left = total
    while left > 0:
        n = min(max_chunk, left)
        chunks.append(n)
        left -= n
    return chunks


def mix(raw, m, bed):
    return (expected_limiter(raw).astype(np.float64) * m
            + np.asarray(bed, dtype=np.float64) * (1.0 - m)).astype(np.float32)


class RampShortBlockTests(unittest.TestCase):
    def test_fade_in_reaches_exact_one_at_frame_240_for_short_blocks(self):
        value = 0.5  # below the knee so output is exactly value * m
        cases = {
            48: [48, 48, 48, 48, 47, 1, 48],
            100: [100, 100, 39, 1, 100],
        }
        for block_size, chunks in cases.items():
            with self.subTest(block_size=block_size):
                bus = HapticBus(sources=[ConstantSource(value)])
                total = 0
                for n in chunks:
                    out_l, _ = bus.render(
                        np.zeros(n, dtype=np.float32),
                        np.zeros(n, dtype=np.float32), total)
                    frames = np.arange(total + 1, total + n + 1,
                                       dtype=np.float64) / 240.0
                    m = np.minimum(1.0, frames)
                    exp = (value * m).astype(np.float32)
                    np.testing.assert_allclose(out_l, exp, atol=1e-6, rtol=0)
                    total += n
                    snap = bus.snapshot()
                    expected_m = min(1.0, total / 240.0)
                    self.assertAlmostEqual(snap['m'], expected_m, places=6)
                    if total == 239:
                        self.assertNotEqual(snap['m'], 1.0)
                        self.assertAlmostEqual(snap['m'], 239.0 / 240.0,
                                               places=6)
                    if total == 240:
                        self.assertEqual(snap['m'], 1.0)
                    if total > 240:
                        self.assertEqual(snap['m'], 1.0)

        # Full-size blocks cross the 240-frame boundary inside one block.
        for block_size in (480, 512):
            with self.subTest(block_size=block_size):
                bus = HapticBus(sources=[ConstantSource(value)])
                out_l, _ = bus.render(
                    np.zeros(block_size, dtype=np.float32),
                    np.zeros(block_size, dtype=np.float32), 0)
                frames = np.arange(1, block_size + 1,
                                   dtype=np.float64) / 240.0
                exp = (value * np.minimum(1.0, frames)).astype(np.float32)
                np.testing.assert_allclose(out_l, exp, atol=1e-6, rtol=0)
                self.assertAlmostEqual(float(out_l[238]),
                                       value * 239.0 / 240.0, places=6)
                self.assertAlmostEqual(float(out_l[239]), value, places=6)
                self.assertEqual(bus.snapshot()['m'], 1.0)

    def test_frame_239_vs_240_active_and_inactive(self):
        # Active: frame 239 (1-based) is not yet 1; frame 240 is exactly 1.
        source = ConstantSource(0.5)
        bus = HapticBus(sources=[source])
        out_l, _ = bus.render(np.zeros(480, dtype=np.float32),
                              np.zeros(480, dtype=np.float32), 0)
        self.assertAlmostEqual(float(out_l[238]), 0.5 * 239.0 / 240.0,
                               places=6)
        self.assertNotAlmostEqual(float(out_l[238]), 0.5, places=4)
        self.assertAlmostEqual(float(out_l[239]), 0.5, places=6)
        self.assertEqual(bus.snapshot()['m'], 1.0)

        # Inactive from m=1: 239 frames leave m=1/240; frame 240 hits 0.
        source.return_none = True
        bus.render(np.zeros(239, dtype=np.float32),
                   np.zeros(239, dtype=np.float32), 480)
        snap = bus.snapshot()
        self.assertAlmostEqual(snap['m'], 1.0 / 240.0, places=9)
        self.assertNotEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 1)
        bus.render(np.zeros(1, dtype=np.float32),
                   np.zeros(1, dtype=np.float32), 719)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 0)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))
        self.assertFalse(snap['prev_active'])

    def test_fade_out_short_blocks_and_bed_returns_after_tail(self):
        bed_value = 0.1
        chunk_cases = {48: [48, 48, 48, 48, 47], 100: [100, 100, 39]}
        for block_size, chunks in chunk_cases.items():
            with self.subTest(block_size=block_size):
                source = ConstantSource(0.7)
                bus = HapticBus(sources=[source])
                bed = np.full(240, bed_value, dtype=np.float32)
                bus.render(bed, bed, 0)
                self.assertEqual(bus.snapshot()['m'], 1.0)
                source.return_none = True
                total = 0
                # Consume exactly 239 inactive frames, then one more.
                for n in chunks:
                    bus.render(
                        np.full(n, bed_value, np.float32),
                        np.full(n, bed_value, np.float32), total)
                    total += n
                self.assertEqual(total, 239)
                snap = bus.snapshot()
                self.assertAlmostEqual(snap['m'], 1.0 / 240.0, places=9)
                self.assertEqual(snap['residual_left'], 1)
                # Frame 240: m reaches 0 and residual_left reaches 0.
                bus.render(
                    np.full(1, bed_value, np.float32),
                    np.full(1, bed_value, np.float32), total)
                snap = bus.snapshot()
                self.assertEqual(snap['m'], 0.0)
                self.assertEqual(snap['residual_left'], 0)
                self.assertEqual(snap['residual_start'], (0.0, 0.0))
                self.assertFalse(snap['prev_active'])
                # Tail is finished; the next block is a zero-copy bed return.
                bed_l = np.full(48, 0.25, dtype=np.float32)
                bed_r = np.full(48, -0.25, dtype=np.float32)
                out_l, out_r = bus.render(bed_l, bed_r, 1024)
                self.assertIs(out_l, bed_l)
                self.assertIs(out_r, bed_r)
                np.testing.assert_array_equal(out_l, bed_l)

        # Single 480/512 block: frame 239 still has m=1/240 and frames after
        # 240 are exactly the bed samples.
        for n in (480, 512):
            with self.subTest(single_block=n):
                source = ConstantSource(0.7)
                bus = HapticBus(sources=[source])
                bed0 = np.zeros(240, dtype=np.float32)
                bus.render(bed0, bed0, 0)
                source.return_none = True
                bed_l = np.full(n, 0.125, dtype=np.float32)
                bed_r = np.full(n, -0.125, dtype=np.float32)
                out_l, out_r = bus.render(bed_l, bed_r, 240)
                np.testing.assert_array_equal(out_l[240:], bed_l[240:])
                np.testing.assert_array_equal(out_r[240:], bed_r[240:])
                # Frame index 238 (1-based 239): m=1/240, residual=2/240.
                raw = 0.7 * 2.0 / 240.0
                exp238 = (float(limiter(raw)) * (1.0 / 240.0)
                          + 0.125 * (239.0 / 240.0))
                self.assertAlmostEqual(float(out_l[238]), exp238, places=6)
                snap = bus.snapshot()
                self.assertEqual(snap['m'], 0.0)
                self.assertEqual(snap['residual_left'], 0)
                self.assertEqual(snap['residual_start'], (0.0, 0.0))

    def test_mid_fade_reversal_remaining_duration(self):
        # 100 active frames -> m=100/240. 50 inactive -> 50/240.
        source = ConstantSource(0.5)
        bus = HapticBus(sources=[source])
        bus.render(np.zeros(100, dtype=np.float32),
                   np.zeros(100, dtype=np.float32), 0)
        self.assertAlmostEqual(bus.snapshot()['m'], 100.0 / 240.0,
                               places=6)
        source.return_none = True
        bus.render(np.zeros(48, dtype=np.float32),
                   np.zeros(48, dtype=np.float32), 100)
        bus.render(np.zeros(2, dtype=np.float32),
                   np.zeros(2, dtype=np.float32), 148)
        self.assertAlmostEqual(bus.snapshot()['m'], 50.0 / 240.0,
                               places=6)
        source.return_none = False
        bus.render(np.zeros(189, dtype=np.float32),
                   np.zeros(189, dtype=np.float32), 150)
        snap = bus.snapshot()
        self.assertAlmostEqual(snap['m'], 239.0 / 240.0, places=6)
        self.assertNotEqual(snap['m'], 1.0)
        bus.render(np.zeros(1, dtype=np.float32),
                   np.zeros(1, dtype=np.float32), 339)
        self.assertEqual(bus.snapshot()['m'], 1.0)
        # Remaining fade-out from m=1 takes exactly 240 frames again.
        source.return_none = True
        bus.render(np.zeros(239, dtype=np.float32),
                   np.zeros(239, dtype=np.float32), 340)
        self.assertAlmostEqual(bus.snapshot()['m'], 1.0 / 240.0, places=9)
        bus.render(np.zeros(1, dtype=np.float32),
                   np.zeros(1, dtype=np.float32), 579)
        self.assertEqual(bus.snapshot()['m'], 0.0)

    def test_active_to_inactive_continuity_contract(self):
        b = 0.23
        for n in (48, 100, 480, 512):
            with self.subTest(n=n):
                source = ConstantSource(0.7)
                bus = HapticBus(sources=[source])
                bed0 = np.zeros(240, dtype=np.float32)
                bus.render(bed0, bed0, 0)
                prev_snap = bus.snapshot()
                self.assertEqual(prev_snap['m'], 1.0)
                out_wave_last = prev_snap['last_wave_out_left']
                self.assertAlmostEqual(out_wave_last, float(limiter(0.7)),
                                       places=6)
                source.return_none = True
                bed_l = np.full(n, b, dtype=np.float32)
                bed_r = np.full(n, -b, dtype=np.float32)
                out_l, out_r = bus.render(bed_l, bed_r, 240)
                m0 = 239.0 / 240.0
                exp_l = out_wave_last * m0 + b * (1.0 - m0)
                exp_r = out_wave_last * m0 + (-b) * (1.0 - m0)
                self.assertAlmostEqual(
                    float(out_l[0]), exp_l, places=6)
                self.assertAlmostEqual(
                    float(out_r[0]), exp_r, places=6)
                # limiter component is continuous within 1e-6.
                comp_l = (float(out_l[0]) - b * (1.0 - m0)) / m0
                comp_r = (float(out_r[0]) + b * (1.0 - m0)) / m0
                self.assertLessEqual(abs(comp_l - out_wave_last), 1e-6)
                self.assertLessEqual(abs(comp_r - out_wave_last), 1e-6)
                # Mixed output first-frame difference obeys the bound.
                diff = abs(float(out_l[0]) - out_wave_last)
                bound = (abs(out_wave_last) + abs(b)) / 240.0 + 1e-6
                self.assertLessEqual(diff, bound)
                snap = bus.snapshot()
                self.assertEqual(snap['residual_left'],
                                 max(0, 240 - n))
                self.assertFalse(snap['prev_active'])

    def test_mid_fade_active_to_inactive_and_tail_formula(self):
        b = 0.23
        source = ConstantSource(0.7)
        bus = HapticBus(sources=[source])
        bed0 = np.full(100, b, dtype=np.float32)
        bus.render(bed0, bed0, 0)
        snap = bus.snapshot()
        self.assertAlmostEqual(snap['m'], 100.0 / 240.0, places=6)
        self.assertAlmostEqual(snap['last_active_raw_left'], 0.7, places=6)
        source.return_none = True
        n = 48
        bed_l = np.full(n, b, dtype=np.float32)
        bed_r = np.full(n, -b, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 100)
        k = np.arange(n, dtype=np.float64)
        m = (100.0 - (k + 1.0)) / 240.0
        raw = 0.7 * (240.0 - k) / 240.0
        exp_l = mix(raw, m, bed_l)
        exp_r = mix(raw, m, bed_r)
        np.testing.assert_allclose(out_l, exp_l, atol=1e-6, rtol=0)
        np.testing.assert_allclose(out_r, exp_r, atol=1e-6, rtol=0)
        # Previous last frame used m=100/240 and bed b; difference bound.
        prev_last = (float(limiter(0.7)) * (100.0 / 240.0)
                     + b * (1.0 - 100.0 / 240.0))
        bound = (abs(float(limiter(0.7))) + abs(b)) / 240.0 + 1e-6
        self.assertLessEqual(abs(float(out_l[0]) - prev_last), bound)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 192)
        self.assertAlmostEqual(snap['residual_start_left'], 0.7, places=6)
        self.assertAlmostEqual(snap['m'], 52.0 / 240.0, places=6)

    def test_inactive_to_active_continuity_and_residual_continuation(self):
        b = 0.1
        source = ConstantSource(0.7)
        bus = HapticBus(sources=[source])
        bus.render(np.full(100, b, np.float32),
                   np.full(100, b, np.float32), 0)
        source.return_none = True
        bus.render(np.full(48, b, np.float32),
                   np.full(48, b, np.float32), 100)
        snap_mid = bus.snapshot()
        self.assertEqual(snap_mid['residual_left'], 192)
        self.assertAlmostEqual(snap_mid['m'], 52.0 / 240.0, places=6)
        self.assertFalse(snap_mid['prev_active'])

        # Reactivate with a first sample of zero; the residual continues to
        # decay (one 1/240 step, never reset to a fresh tail).
        source.return_none = False
        source.value = 0.7
        first_zero = np.full(48, 0.7, dtype=np.float32)
        first_zero[0] = 0.0
        source.render_at = lambda start, n: (first_zero[:n],
                                             first_zero[:n].copy())
        bed_l = np.full(48, b, dtype=np.float32)
        bed_r = np.full(48, -b, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 148)
        k = np.arange(48, dtype=np.float64)
        source_k = first_zero.astype(np.float64)
        raw = source_k + 0.7 * (192.0 - k) / 240.0
        m = (52.0 + (k + 1.0)) / 240.0
        exp_l = mix(raw, m, bed_l)
        exp_r = mix(raw, m, bed_r)
        np.testing.assert_allclose(out_l, exp_l, atol=1e-6, rtol=0)
        np.testing.assert_allclose(out_r, exp_r, atol=1e-6, rtol=0)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 144)
        self.assertAlmostEqual(snap['residual_start_left'], 0.7, places=6)
        self.assertAlmostEqual(snap['m'], 100.0 / 240.0, places=6)
        self.assertTrue(snap['prev_active'])
        self.assertAlmostEqual(
            snap['last_active_raw_left'], float(raw[-1]), places=6)
        # Raw continuity across the boundary: the residual decayed by one
        # 1/240 step (previous inactive last raw was 0.7*193/240).
        prev_raw = 0.7 * 193.0 / 240.0
        self.assertAlmostEqual(float(raw[0]), 0.7 * 192.0 / 240.0,
                               places=6)
        self.assertLessEqual(abs(float(raw[0]) - prev_raw),
                             0.7 / 240.0 + 1e-6)

    def test_mid_fade_end_tail_finishes_and_returns_bed(self):
        source = ConstantSource(0.8)
        bus = HapticBus(sources=[source])
        bus.render(np.zeros(100, dtype=np.float32),
                   np.zeros(100, dtype=np.float32), 0)
        source.return_none = True
        bed_value = 0.05
        bed = np.full(48, bed_value, dtype=np.float32)
        out_l, _ = bus.render(bed, bed, 100)
        k = np.arange(48, dtype=np.float64)
        m = (100.0 - (k + 1.0)) / 240.0
        raw = 0.8 * (240.0 - k) / 240.0
        np.testing.assert_allclose(out_l, mix(raw, m, bed), atol=1e-6,
                                   rtol=0)
        snap = bus.snapshot()
        self.assertEqual(snap['residual_left'], 192)
        self.assertAlmostEqual(snap['m'], 52.0 / 240.0, places=6)

        # 52 more 48-frame frames: m reaches 0 on the final frame, while the
        # residual tail continues silently to its end.
        bed52 = np.full(52, bed_value, dtype=np.float32)
        out2, _ = bus.render(bed52, bed52, 148)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 140)
        self.assertFalse(snap['prev_active'])
        np.testing.assert_array_equal(out2[-1:], bed52[-1:])

        out3, _ = bus.render(bed, bed, 200)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 92)
        # m == 0 -> output equals bed exactly even while residual computes.
        np.testing.assert_array_equal(out3, bed)

        out4, _ = bus.render(bed, bed, 248)
        bed44 = np.full(44, bed_value, dtype=np.float32)
        out5, _ = bus.render(bed44, bed44, 296)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 0.0)
        self.assertEqual(snap['residual_left'], 0)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))
        self.assertFalse(snap['prev_active'])
        np.testing.assert_array_equal(out4, bed)
        np.testing.assert_array_equal(out5, bed44)

        # Fully idle: original bed objects, zero copy.
        bed_l = np.full(48, 0.33, dtype=np.float32)
        bed_r = np.full(48, -0.33, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 340)
        self.assertIs(out_l, bed_l)
        self.assertIs(out_r, bed_r)

    def test_partial_pcm_block_end_has_no_dip_and_continuous_tail(self):
        source = PcmStreamSource()
        source.push(np.full(100, 0.5, dtype=np.float32),
                    np.full(100, -0.5, dtype=np.float32))
        bus = HapticBus(sources=[source])
        n = 480
        bed_value = 0.1
        bed_l = np.full(n, bed_value, dtype=np.float32)
        bed_r = np.full(n, -bed_value, dtype=np.float32)
        out_l, out_r = bus.render(bed_l, bed_r, 0)
        source_l = np.empty(n, dtype=np.float64)
        source_l[:100] = 0.5
        ramp = 1.0 - np.arange(1, 381, dtype=np.float64) / 380.0
        source_l[100:] = 0.5 * ramp
        m = np.minimum(1.0, np.arange(1, n + 1, dtype=np.float64) / 240.0)
        np.testing.assert_allclose(out_l, mix(source_l, m, bed_l),
                                   atol=1e-6, rtol=0)
        np.testing.assert_allclose(out_r, mix(-source_l, m, bed_r),
                                   atol=1e-6, rtol=0)
        self.assertEqual(float(out_l[-1]), 0.0)
        snap = bus.snapshot()
        self.assertAlmostEqual(snap['last_active_raw_left'], 0.0,
                               places=6)
        self.assertEqual(snap['m'], 1.0)
        # Next block: source is empty (None); safety tail starts from raw 0
        # and fades the bed back in without a discontinuity.
        out_l2, _ = bus.render(np.full(48, bed_value, np.float32),
                               np.full(48, bed_value, np.float32), n)
        self.assertAlmostEqual(float(out_l2[0]), bed_value / 240.0,
                               places=6)
        self.assertLessEqual(
            abs(float(out_l2[0]) - float(out_l[-1])),
            (abs(float(out_l[-1])) + abs(bed_value)) / 240.0 + 1e-6)
        self.assertEqual(source.status()['underrun_events'], 1)
        snap = bus.snapshot()
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 192)
        self.assertEqual(snap['residual_start'], (0.0, 0.0))
        self.assertAlmostEqual(snap['m'], 192.0 / 240.0, places=6)

    def test_multi_source_aggregation_and_individual_end(self):
        a = ConstantSource(0.25)
        b = ConstantSource(0.25)
        bus = HapticBus()
        h1 = bus.add_source(a)
        h2 = bus.add_source(b)
        bed = np.zeros(240, dtype=np.float32)
        bus.render(bed, bed, 0)
        out, _ = bus.render(np.zeros(48, dtype=np.float32),
                            np.zeros(48, dtype=np.float32), 240)
        np.testing.assert_allclose(out, 0.5, atol=1e-6, rtol=0)
        self.assertEqual(bus.snapshot()['m'], 1.0)
        # Remove B only: A stays active at m=1, no tail starts.
        self.assertTrue(bus.remove_source(h2))
        out, _ = bus.render(np.zeros(48, dtype=np.float32),
                            np.zeros(48, dtype=np.float32), 288)
        np.testing.assert_allclose(out, 0.25, atol=1e-6, rtol=0)
        snap = bus.snapshot()
        self.assertEqual(snap['m'], 1.0)
        self.assertTrue(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 0)
        self.assertAlmostEqual(snap['last_active_raw_left'], 0.25,
                               places=6)
        # A ends too (None): now the safety tail starts from A's last raw.
        a.return_none = True
        out, _ = bus.render(np.zeros(1, dtype=np.float32),
                            np.zeros(1, dtype=np.float32), 336)
        snap = bus.snapshot()
        self.assertAlmostEqual(snap['m'], 239.0 / 240.0, places=6)
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 239)
        self.assertAlmostEqual(snap['residual_start_left'], 0.25,
                               places=6)
        self.assertAlmostEqual(float(out[0]), 0.25 * 239.0 / 240.0,
                               places=6)
        self.assertTrue(bus.remove_source(h1))
        self.assertEqual(bus.snapshot()['sources'], 0)

    def test_no_source_and_disabled_render_are_byte_identical(self):
        bus = HapticBus()
        bed32 = np.linspace(-0.8, 0.8, 48, dtype=np.float32)
        bed64 = np.linspace(-0.7, 0.7, 48, dtype=np.float64)
        bed16 = np.arange(-8, 8, dtype=np.int16)
        neg32 = -bed32
        neg64 = -bed64
        neg16 = -bed16
        for bl, br in ((bed32, neg32), (bed64, neg64), (bed16, neg16)):
            out_l, out_r = bus.render(bl, br, 0)
            self.assertIs(out_l, bl)
            self.assertIs(out_r, br)
            np.testing.assert_array_equal(out_l, bl)
            np.testing.assert_array_equal(out_r, br)

        source = CountingNoneSource()
        bus2 = HapticBus(sources=[source])
        for i in range(3):
            out_l, out_r = bus2.render(bed32, neg32, i * 48)
            self.assertIs(out_l, bed32)
            self.assertIs(out_r, neg32)
            np.testing.assert_array_equal(out_l, bed32)
        self.assertEqual(source.calls, 3)
        snap = bus2.snapshot()
        self.assertEqual(snap['m'], 0.0)
        self.assertFalse(snap['prev_active'])
        self.assertEqual(snap['residual_left'], 0)

        # render_waveform=False skips the source entirely and passes through.
        active = ConstantSource(0.5)
        bus3 = HapticBus(sources=[active])
        neg32_b = -bed32
        out_l, out_r = bus3.render(bed32, neg32_b, 0, render_waveform=False)
        self.assertIs(out_l, bed32)
        self.assertIs(out_r, neg32_b)
        self.assertEqual(active.calls, 0)
        self.assertEqual(bus3.snapshot()['m'], 0.0)
        self.assertFalse(bus3.snapshot()['prev_active'])

    def test_block_size_invariance_for_constant_source_fade_and_tail(self):
        expected_m = np.minimum(
            1.0, np.arange(1, 481, dtype=np.float64) / 240.0)
        for size in (48, 100, 480, 512):
            with self.subTest(direction='fade_in', block_size=size):
                source = ConstantSource(0.7)
                bus = HapticBus(sources=[source])
                bed_value = 0.1
                pieces = []
                total = 0
                for n in split_lengths(512, size):
                    bed = np.full(n, bed_value, dtype=np.float32)
                    out, _ = bus.render(bed, bed, total)
                    pieces.append(out)
                    total += n
                joined = np.concatenate(pieces)[:480]
                exp = np.empty(480, dtype=np.float32)
                exp[:] = (float(limiter(0.7)) * expected_m
                          + bed_value * (1.0 - expected_m)).astype(
                              np.float32)
                np.testing.assert_allclose(joined, exp, atol=1e-6, rtol=0)

        # Fade-out/residual direction.
        exp_m_out = np.maximum(
            0.0, 1.0 - np.arange(1, 481, dtype=np.float64) / 240.0)
        k = np.arange(480, dtype=np.float64)
        raw_out = 0.7 * np.maximum(0.0, 240.0 - k) / 240.0
        bed_value = 0.1
        exp_out_wave = expected_limiter(raw_out).astype(np.float64)
        exp_tail = (exp_out_wave * exp_m_out
                    + bed_value * (1.0 - exp_m_out)).astype(np.float32)
        for size in (48, 100, 480, 512):
            with self.subTest(direction='fade_out', block_size=size):
                source = ConstantSource(0.7)
                bus = HapticBus(sources=[source])
                pre = np.full(240, bed_value, dtype=np.float32)
                bus.render(pre, pre, 0)
                self.assertEqual(bus.snapshot()['m'], 1.0)
                source.return_none = True
                pieces = []
                total = 0
                for n in split_lengths(512, size):
                    bed = np.full(n, bed_value, dtype=np.float32)
                    out, _ = bus.render(bed, bed, 240 + total)
                    pieces.append(out)
                    total += n
                joined = np.concatenate(pieces)[:480]
                np.testing.assert_allclose(joined, exp_tail,
                                           atol=1e-6, rtol=0)


if __name__ == '__main__':
    unittest.main()
