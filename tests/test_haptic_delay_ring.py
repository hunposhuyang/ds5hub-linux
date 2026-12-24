"""Tests for DelayRing / HapticDelayRing (P1-08, ADR-0014 section 5)."""
import os
import sys
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.speaker_sync import (  # noqa: E402
    DEFAULT_DELAY_FADE_FRAMES,
    MAX_DELAY_FRAMES,
    DelayRing,
    HapticDelayRing,
    SpeakerSyncError,
)


def fade_out_values(fade_frames=240):
    return (
        1.0 - np.arange(1, fade_frames + 1, dtype=np.float64) / fade_frames
    ).astype(np.float32)


def delayed_reference(left, right, delay):
    """Reference y[t] = x[t-delay] with leading zeros over one stream."""
    n = len(left)
    out_l = np.zeros(n, dtype=np.float32)
    out_r = np.zeros(n, dtype=np.float32)
    if delay < n:
        out_l[delay:] = left[:n - delay]
        out_r[delay:] = right[:n - delay]
    return out_l, out_r


class DelayRingBasicTests(unittest.TestCase):
    def test_defaults_and_status_shape(self):
        ring = DelayRing()
        self.assertEqual(ring.max_frames, MAX_DELAY_FRAMES)
        self.assertEqual(ring.max_frames, 9600)
        self.assertEqual(ring.fade_frames, DEFAULT_DELAY_FADE_FRAMES)
        status = ring.status()
        for key in ('delay_clamped', 'depth', 'active'):
            self.assertIn(key, status)
        self.assertEqual(status['delay_clamped'], 0)
        self.assertEqual(status['depth'], 0)
        self.assertFalse(status['active'])
        self.assertFalse(status['paused'])
        self.assertEqual(status['delay_frames'], 0)

    def test_zero_delay_passthrough(self):
        ring = DelayRing()
        rng = np.random.default_rng(7)
        left = rng.standard_normal(480).astype(np.float32)
        right = rng.standard_normal(480).astype(np.float32)
        out_l, out_r = ring.process(left, right, 0)
        self.assertEqual(out_l.dtype, np.float32)
        self.assertEqual(out_r.dtype, np.float32)
        np.testing.assert_array_equal(out_l, left)
        np.testing.assert_array_equal(out_r, right)
        self.assertEqual(ring.status()['depth'], 480)
        self.assertTrue(ring.status()['active'])

    def test_200ms_delay_impulse(self):
        ring = DelayRing()
        blocks = []
        for _ in range(21):
            left = np.zeros(480, dtype=np.float32)
            right = np.zeros(480, dtype=np.float32)
            blocks.append((left, right))
        blocks[0][0][0] = 0.75
        blocks[0][1][0] = -0.5
        outputs_l = []
        outputs_r = []
        for left, right in blocks:
            out_l, out_r = ring.process(left, right, MAX_DELAY_FRAMES)
            outputs_l.append(out_l.copy())
            outputs_r.append(out_r.copy())
        full_l = np.concatenate(outputs_l)
        full_r = np.concatenate(outputs_r)
        self.assertEqual(full_l.shape[0], 21 * 480)
        # 200 ms = 9600 frames, exactly block 20 frame 0.
        self.assertAlmostEqual(float(full_l[9600]), 0.75, places=6)
        self.assertAlmostEqual(float(full_r[9600]), -0.5, places=6)
        self.assertEqual(float(np.max(np.abs(full_l[:9600]))), 0.0)
        self.assertEqual(float(np.max(np.abs(full_l[9601:]))), 0.0)

    def test_cross_block_arbitrary_block_sizes(self):
        rng = np.random.default_rng(11)
        n_total = 900
        left = rng.standard_normal(n_total).astype(np.float32)
        right = rng.standard_normal(n_total).astype(np.float32)
        delay = 123
        expected_l, expected_r = delayed_reference(left, right, delay)
        ring = DelayRing()
        out_l_all = []
        out_r_all = []
        pos = 0
        sizes = [1, 48, 100, 7, 240, 3, 480, 21]
        index = 0
        while pos < n_total:
            size = min(sizes[index % len(sizes)], n_total - pos)
            index += 1
            out_l, out_r = ring.process(
                left[pos:pos + size], right[pos:pos + size], delay)
            out_l_all.append(out_l.copy())
            out_r_all.append(out_r.copy())
            pos += size
        np.testing.assert_allclose(
            np.concatenate(out_l_all), expected_l, atol=1e-7)
        np.testing.assert_allclose(
            np.concatenate(out_r_all), expected_r, atol=1e-7)

    def test_block_longer_than_max_frames(self):
        ring = DelayRing(max_frames=10)
        left = np.arange(25, dtype=np.float32)
        right = left * -1.0
        out_l, out_r = ring.process(left, right, 3)
        expected_l, expected_r = delayed_reference(left, right, 3)
        np.testing.assert_allclose(out_l, expected_l, atol=1e-7)
        np.testing.assert_allclose(out_r, expected_r, atol=1e-7)
        self.assertEqual(ring.status()['depth'], 10)

    def test_variable_delay_uses_history(self):
        ring = DelayRing(max_frames=16)
        left = np.arange(1, 17, dtype=np.float32)
        right = -left
        out_l, _ = ring.process(left, right, 4)
        # First block: delayed by 4 -> zeros then 1..12.
        np.testing.assert_allclose(
            out_l, np.array([0, 0, 0, 0] + list(range(1, 13)),
                            dtype=np.float32), atol=1e-7)
        second = np.arange(17, 21, dtype=np.float32)
        out_l2, _ = ring.process(second, -second, 8)
        # History holds 1..16; delay 8 outputs x[-8..-1] then second[:].
        expected = np.array([9, 10, 11, 12], dtype=np.float32)
        np.testing.assert_allclose(out_l2, expected, atol=1e-7)

    def test_clamp_over_max_frames_and_counter(self):
        ring = DelayRing(max_frames=10)
        left = np.arange(20, dtype=np.float32)
        out_l, _ = ring.process(left, left, 15)
        expected_l, _ = delayed_reference(left, left, 10)
        np.testing.assert_allclose(out_l, expected_l, atol=1e-7)
        status = ring.status()
        self.assertEqual(status['delay_clamped'], 1)
        self.assertEqual(status['delay_frames'], 10)
        ring.process(left, left, 10)
        self.assertEqual(ring.status()['delay_clamped'], 1)
        ring.process(left, left, 100)
        self.assertEqual(ring.status()['delay_clamped'], 2)

    def test_negative_delay_raises_stable_code(self):
        ring = DelayRing()
        left = np.zeros(10, dtype=np.float32)
        with self.assertRaises(SpeakerSyncError) as ctx:
            ring.process(left, left, -1)
        self.assertEqual(str(ctx.exception), 'speaker_cue_invalid_delay')
        self.assertEqual(ctx.exception.code, 'speaker_cue_invalid_delay')
        with self.assertRaises(SpeakerSyncError):
            ring.process(left, left, 1.5)
        with self.assertRaises(SpeakerSyncError):
            ring.process(left, left, True)

    def test_enabled_false_is_bypass_without_state_change(self):
        ring = DelayRing()
        left = np.ones(12, dtype=np.float32)
        right = np.full(12, 0.25, dtype=np.float32)
        out_l, out_r = ring.process(left, right, 100, enabled=False)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)
        self.assertEqual(ring.status()['depth'], 0)
        self.assertEqual(ring.status()['delay_clamped'], 0)

    def test_empty_block_and_invalid_samples(self):
        ring = DelayRing()
        empty = np.empty(0, dtype=np.float32)
        out_l, out_r = ring.process(empty, empty, 10)
        self.assertEqual(out_l.shape, (0,))
        self.assertEqual(out_r.shape, (0,))
        with self.assertRaises(SpeakerSyncError):
            ring.process(np.zeros(4, np.float32), np.zeros(5, np.float32), 1)
        with self.assertRaises(SpeakerSyncError):
            ring.process(np.zeros((2, 2), np.float32),
                         np.zeros((2, 2), np.float32), 1)
        with self.assertRaises(SpeakerSyncError):
            ring.process(np.array([np.nan], np.float32),
                         np.zeros(1, np.float32), 1)


class DelayRingPauseClearTests(unittest.TestCase):
    def test_pause_fades_5ms_then_clears_ring(self):
        ring = DelayRing(max_frames=1000, fade_frames=240)
        ones = np.ones(480, dtype=np.float32)
        ring.process(ones, ones, 480)
        self.assertEqual(ring.status()['depth'], 480)
        ring.pause()
        fade_l = []
        fade_r = []
        # Split the 240-frame fade over short blocks to verify continuity.
        for size in (48, 100, 92):
            out_l, out_r = ring.process(
                ones[:size], ones[:size], 480)
            self.assertEqual(out_l.shape, (size,))
            fade_l.append(out_l.copy())
            fade_r.append(out_r.copy())
        fade_l = np.concatenate(fade_l)
        fade_r = np.concatenate(fade_r)
        expected = (
            1.0 - np.arange(1, 241, dtype=np.float64) / 240.0
        ).astype(np.float32)
        np.testing.assert_allclose(fade_l, expected, atol=1e-6)
        np.testing.assert_allclose(fade_r, expected, atol=1e-6)
        status = ring.status()
        self.assertEqual(status['depth'], 0)
        self.assertFalse(status['active'])
        self.assertFalse(status['paused'])
        # After pause completes, processing starts from an empty ring again.
        out_l, _ = ring.process(ones[:48], ones[:48], 480)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        self.assertEqual(ring.status()['depth'], 48)

    def test_pause_across_single_large_block(self):
        ring = DelayRing(max_frames=1000, fade_frames=240)
        ring.process(np.ones(480, np.float32), np.ones(480, np.float32), 480)
        ring.pause()
        out_l, out_r = ring.process(
            np.ones(480, np.float32), np.ones(480, np.float32), 480)
        expected = np.zeros(480, dtype=np.float32)
        expected[:240] = (
            1.0 - np.arange(1, 241, dtype=np.float64) / 240.0
        ).astype(np.float32)
        np.testing.assert_allclose(out_l, expected, atol=1e-6)
        np.testing.assert_allclose(out_r, expected, atol=1e-6)
        self.assertEqual(ring.status()['depth'], 0)
        self.assertFalse(ring.status()['paused'])

    def test_pause_fade_advances_delayed_history_across_blocks(self):
        ring = DelayRing(max_frames=600, fade_frames=240)
        signal = np.arange(1, 481, dtype=np.float32)
        ring.process(signal, signal, 480)
        ring.pause()
        chunks = []
        for size in (24, 100, 116):
            out_l, out_r = ring.process(
                np.ones(size, np.float32), np.ones(size, np.float32), 480)
            chunks.append(out_l.copy())
            np.testing.assert_allclose(out_r, out_l, atol=1e-6)
        full = np.concatenate(chunks)
        expected = (
            signal[:240] * fade_out_values(240)
        ).astype(np.float32)
        np.testing.assert_allclose(full, expected, atol=1e-4)
        self.assertEqual(ring.status()['depth'], 0)

    def test_pause_with_zero_fade_frames_clears_immediately(self):
        ring = DelayRing(max_frames=32, fade_frames=0)
        ring.process(np.ones(16, np.float32), np.ones(16, np.float32), 4)
        ring.pause()
        out_l, out_r = ring.process(
            np.ones(16, np.float32), np.ones(16, np.float32), 4)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        self.assertEqual(float(np.max(np.abs(out_r))), 0.0)
        self.assertEqual(ring.status()['depth'], 0)

    def test_clear_now_immediate_and_no_stale_tail(self):
        ring = DelayRing(max_frames=100, fade_frames=240)
        signal = np.arange(1, 51, dtype=np.float32)
        ring.process(signal, signal, 20)
        self.assertEqual(ring.status()['depth'], 50)
        ring.clear_now()
        status = ring.status()
        self.assertEqual(status['depth'], 0)
        self.assertFalse(status['active'])
        self.assertFalse(status['paused'])
        out_l, _ = ring.process(signal[:10], signal[:10], 5)
        np.testing.assert_array_equal(out_l[:5], np.zeros(5, np.float32))
        np.testing.assert_array_equal(out_l[5:], signal[:5])
        self.assertEqual(ring.status()['depth'], 10)

    def test_reset_clears_state_and_clamp_counter(self):
        ring = DelayRing(max_frames=10)
        ring.process(np.ones(10, np.float32), np.ones(10, np.float32), 50)
        self.assertEqual(ring.status()['delay_clamped'], 1)
        ring.pause()
        ring.reset()
        status = ring.status()
        self.assertEqual(status['delay_clamped'], 0)
        self.assertEqual(status['depth'], 0)
        self.assertFalse(status['active'])
        self.assertFalse(status['paused'])
        self.assertEqual(status['delay_frames'], 0)

    def test_clear_now_during_pause_clears_without_fade(self):
        ring = DelayRing(max_frames=1000, fade_frames=240)
        ring.process(np.ones(480, np.float32), np.ones(480, np.float32), 480)
        ring.pause()
        out_l, _ = ring.process(
            np.ones(48, np.float32), np.ones(48, np.float32), 480)
        self.assertGreater(float(np.max(np.abs(out_l))), 0.0)
        ring.clear_now()
        self.assertFalse(ring.status()['paused'])
        out_l, _ = ring.process(
            np.ones(48, np.float32), np.ones(48, np.float32), 480)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)

    def test_haptic_delay_ring_is_delay_ring_subclass(self):
        self.assertTrue(issubclass(HapticDelayRing, DelayRing))
        ring = HapticDelayRing(max_frames=64, fade_frames=4)
        out_l, out_r = ring.process(
            np.ones(8, np.float32), np.ones(8, np.float32), 4)
        self.assertEqual(out_l.shape, (8,))
        self.assertEqual(out_r.shape, (8,))
        self.assertTrue(isinstance(ring, DelayRing))


if __name__ == '__main__':
    unittest.main()
