"""Tests for the 48 kHz ActuatorCompensator DSP module."""
from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.actuator_compensation import ActuatorCompensator  # noqa: E402


def channel(*, polarity=1, gain_db=0.0, delay_samples=0,
            biquads=None, fir=None):
    return {
        'polarity': polarity,
        'gain_db': gain_db,
        'delay_samples': delay_samples,
        'biquads': list(biquads or []),
        'fir': list(fir or []),
    }


def profile(left=None, right=None, profile_id='p1'):
    return {
        'profile_id': profile_id,
        'max_boost_db': 6.0,
        'left': left or channel(),
        'right': right or channel(),
    }


MINUS_SIX_DB = 20.0 * math.log10(0.5)


class CompensationOrderAndStateTests(unittest.TestCase):
    def test_polarity_gain_and_delay_order(self):
        comp = ActuatorCompensator(profile(
            left=channel(polarity=-1, gain_db=MINUS_SIX_DB,
                         delay_samples=2),
            right=channel(polarity=1, gain_db=0.0, delay_samples=0),
        ))
        left = np.array([1.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64)
        right = np.array([0.5, -0.25, 0.0, 0.0, 0.0], dtype=np.float64)
        out_l, out_r, applied = comp.process(left, right)
        self.assertTrue(applied)
        np.testing.assert_allclose(out_l, [0.0, 0.0, -0.5, 0.0, 0.0],
                                   atol=1e-12)
        np.testing.assert_allclose(out_r, right, atol=1e-12)

    def test_delay_state_continuous_across_blocks(self):
        comp = ActuatorCompensator(profile(
            left=channel(delay_samples=3), right=channel(delay_samples=0)))
        outputs = []
        for block in ([1.0, 2.0, 3.0], [4.0, 5.0, 6.0], [7.0, 8.0, 9.0]):
            out_l, _out_r, applied = comp.process(
                np.asarray(block, dtype=np.float64),
                np.zeros(len(block), dtype=np.float64))
            self.assertTrue(applied)
            outputs.extend(out_l.tolist())
        self.assertEqual(outputs, [0.0, 0.0, 0.0,
                                   1.0, 2.0, 3.0,
                                   4.0, 5.0, 6.0])

    def test_biquad_impulse_and_cross_block_state_continuity(self):
        bq = {'b0': 0.5, 'b1': 0.25, 'b2': 0.0,
              'a0': 1.0, 'a1': -0.25, 'a2': 0.0}
        signal = np.linspace(-1.0, 1.0, 19, dtype=np.float64)
        full = ActuatorCompensator(profile(left=channel(biquads=[bq])))
        full_l, _full_r, _applied = full.process(signal, np.zeros_like(signal))
        split = ActuatorCompensator(profile(left=channel(biquads=[bq])))
        pieces = []
        for start, stop in ((0, 3), (3, 4), (4, 11), (11, 19)):
            out_l, _out_r, applied = split.process(
                signal[start:stop], np.zeros(stop - start, dtype=np.float64))
            self.assertTrue(applied)
            pieces.append(out_l)
        np.testing.assert_allclose(np.concatenate(pieces), full_l, atol=1e-12)
        # Direct-form transposed expectation for the first impulse:
        impulse = ActuatorCompensator(profile(left=channel(biquads=[bq])))
        out_l, _out_r, _ = impulse.process(
            np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float64),
            np.zeros(4, dtype=np.float64))
        # y[n] = 0.5*x[n] + 0.25*x[n-1] + 0.25*y[n-1]... check by exact
        # difference equation from the impulse.
        expected = [0.5, 0.375, 0.09375, 0.0234375]
        np.testing.assert_allclose(out_l, expected, atol=1e-12)

    def test_fir_impulse_order_and_cross_block_state(self):
        taps = [0.5, 0.25, -0.125, 0.0625]
        comp = ActuatorCompensator(profile(left=channel(fir=taps)))
        out_l, _out_r, applied = comp.process(
            np.array([1.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
            np.zeros(5, dtype=np.float64))
        self.assertTrue(applied)
        np.testing.assert_allclose(out_l, [0.5, 0.25, -0.125, 0.0625, 0.0],
                                   atol=1e-12)
        signal = np.array([1.0, -0.5, 0.25, 0.75, -1.0, 0.2, 0.0],
                          dtype=np.float64)
        whole = ActuatorCompensator(profile(left=channel(fir=taps)))
        whole_l, _r, _a = whole.process(signal, np.zeros_like(signal))
        split = ActuatorCompensator(profile(left=channel(fir=taps)))
        parts = []
        for start, stop in ((0, 2), (2, 3), (3, 7)):
            part, _r, _a = split.process(
                signal[start:stop], np.zeros(stop - start, dtype=np.float64))
            parts.append(part)
        np.testing.assert_allclose(np.concatenate(parts), whole_l, atol=1e-12)

    def test_full_chain_order_polarity_gain_biquad_fir_delay(self):
        bq = {'b0': 0.5, 'b1': 0.5, 'b2': 0.0,
              'a0': 1.0, 'a1': 0.0, 'a2': 0.0}
        comp = ActuatorCompensator(profile(left=channel(
            polarity=-1, gain_db=MINUS_SIX_DB, delay_samples=1,
            biquads=[bq], fir=[1.0, 1.0])))
        out_l, _out_r, applied = comp.process(
            np.array([1.0, 0.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
            np.zeros(6, dtype=np.float64))
        self.assertTrue(applied)
        np.testing.assert_allclose(
            out_l, [0.0, -0.25, -0.5, -0.25, 0.0, 0.0], atol=1e-12)

    def test_combined_biquad_and_delay_state(self):
        # Ensure biquad and delay state both persist across a tiny middle block.
        bq = {'b0': 0.75, 'b1': 0.125, 'b2': 0.0,
              'a0': 1.0, 'a1': -0.1, 'a2': 0.0}
        signal = np.array([1.0, 0.5, -0.25, 0.125, 0.0, 0.0, 0.0],
                          dtype=np.float64)
        whole = ActuatorCompensator(profile(left=channel(
            biquads=[bq], delay_samples=2)))
        whole_l, _r, _a = whole.process(signal, np.zeros_like(signal))
        split = ActuatorCompensator(profile(left=channel(
            biquads=[bq], delay_samples=2)))
        parts = []
        for start, stop in ((0, 1), (1, 2), (2, 7)):
            part, _r, _a = split.process(
                signal[start:stop], np.zeros(stop - start, dtype=np.float64))
            parts.append(part)
        np.testing.assert_allclose(np.concatenate(parts), whole_l, atol=1e-12)


class CompensationFailureTests(unittest.TestCase):
    def test_nonfinite_input_bypass_counts_error_and_clears_state(self):
        comp = ActuatorCompensator(profile(
            left=channel(delay_samples=2, gain_db=6.0),
            right=channel(delay_samples=1)))
        # Warm the delay state.
        out_l, _r, applied = comp.process(
            np.array([1.0, 2.0], dtype=np.float64),
            np.array([0.5, 0.25], dtype=np.float64))
        self.assertTrue(applied)
        left = np.array([float('nan'), 1.0, -2.0], dtype=np.float64)
        right = np.array([float('inf'), -float('inf'), 3.0],
                         dtype=np.float64)
        out_l, out_r, applied = comp.process(left, right)
        self.assertFalse(applied)
        self.assertTrue(np.all(np.isfinite(out_l)))
        self.assertTrue(np.all(np.isfinite(out_r)))
        np.testing.assert_allclose(out_l, [0.0, 1.0, -2.0])
        np.testing.assert_allclose(out_r, [0.0, 0.0, 3.0])
        self.assertEqual(comp.status()['errors'], 1)
        # State must be cleared: no delayed warm-up samples can appear.
        zeros_l, zeros_r, applied = comp.process(
            np.zeros(3, dtype=np.float64), np.zeros(3, dtype=np.float64))
        self.assertTrue(applied)
        np.testing.assert_allclose(zeros_l, [0.0, 0.0, 0.0])
        np.testing.assert_allclose(zeros_r, [0.0, 0.0, 0.0])
        self.assertEqual(comp.status()['errors'], 1)
        self.assertEqual(comp.status()['bypass_blocks'], 1)

    def test_internal_nonfinite_returns_original_finite_input(self):
        comp = ActuatorCompensator(profile(
            left=channel(fir=[10.0]), right=channel()))
        left = np.array([1e308, 0.0], dtype=np.float64)
        right = np.array([0.25, -0.25], dtype=np.float64)
        out_l, out_r, applied = comp.process(left, right)
        self.assertFalse(applied)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)
        self.assertTrue(np.all(np.isfinite(out_l)))
        self.assertTrue(np.all(np.isfinite(out_r)))
        self.assertEqual(comp.status()['errors'], 1)

    def test_float32_cast_overflow_is_error_bypass_and_clears_state(self):
        comp = ActuatorCompensator(profile(
            left=channel(fir=[1e35, 1e35], delay_samples=2),
            right=channel()))
        # Warm history with a small float32 input whose float64 result fits.
        warm = np.array([1e-10, 0.0, 0.0, 0.0], dtype=np.float32)
        out_l, _out_r, applied = comp.process(
            warm, np.zeros(4, dtype=np.float32))
        self.assertTrue(applied)
        self.assertTrue(np.all(np.isfinite(out_l)))
        # FIR * 1e4 overflows float32 when cast back to the input dtype while
        # remaining finite in float64; must bypass, count and clear state.
        trigger = np.full(4, 1e4, dtype=np.float32)
        out_l, out_r, applied = comp.process(
            trigger, np.zeros(4, dtype=np.float32))
        self.assertFalse(applied)
        self.assertIsInstance(out_l, np.ndarray)
        self.assertTrue(np.all(np.isfinite(out_l)))
        self.assertTrue(np.all(np.isfinite(out_r)))
        np.testing.assert_array_equal(out_l, trigger)
        self.assertEqual(comp.status()['errors'], 1)
        self.assertEqual(comp.status()['bypass_blocks'], 1)
        self.assertTrue(np.all(comp._fir_hist[0] == 0.0))
        self.assertTrue(np.all(comp._delay_hist[0] == 0.0))
        # State is clear: next block is not contaminated by old history.
        zeros_l, zeros_r, applied = comp.process(
            np.zeros(4, dtype=np.float32), np.zeros(4, dtype=np.float32))
        self.assertTrue(applied)
        np.testing.assert_array_equal(zeros_l, np.zeros(4, dtype=np.float32))
        np.testing.assert_array_equal(zeros_r, np.zeros(4, dtype=np.float32))
        self.assertEqual(comp.status()['errors'], 1)

    def test_shape_mismatch_is_error_bypass(self):
        comp = ActuatorCompensator(profile())
        left = np.array([1.0, 2.0], dtype=np.float64)
        right = np.array([1.0], dtype=np.float64)
        out_l, out_r, applied = comp.process(left, right)
        self.assertFalse(applied)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)
        self.assertEqual(comp.status()['errors'], 1)

    def test_reset_clears_state_but_status_errors_remain(self):
        comp = ActuatorCompensator(profile(left=channel(delay_samples=2)))
        comp.process(np.array([1.0, 2.0]), np.zeros(2))
        comp.process(np.array([float('nan')]), np.zeros(1))
        self.assertEqual(comp.status()['errors'], 1)
        comp.reset()
        out_l, _r, applied = comp.process(np.zeros(2), np.zeros(2))
        self.assertTrue(applied)
        np.testing.assert_allclose(out_l, [0.0, 0.0])
        self.assertEqual(comp.status()['errors'], 1)

    def test_empty_block_and_input_types(self):
        comp = ActuatorCompensator(profile(left=channel(polarity=-1)))
        out_l, out_r, applied = comp.process(
            np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64))
        self.assertTrue(applied)
        self.assertEqual(out_l.shape, (0,))
        self.assertEqual(out_r.shape, (0,))
        out_l, _r, applied = comp.process([1.0, 2.0], [0.0, 0.0])
        self.assertTrue(applied)
        np.testing.assert_allclose(out_l, [-1.0, -2.0])


class CompensationStatusAndConstructionTests(unittest.TestCase):
    def test_status_fields_and_active_property(self):
        comp = ActuatorCompensator(profile(
            left=channel(delay_samples=2, gain_db=-3.0),
            right=channel(delay_samples=5, polarity=-1),
            profile_id='my-profile'))
        status = comp.status()
        self.assertTrue(status['active'])
        self.assertTrue(comp.active)
        self.assertEqual(status['delay_samples'], 5)
        self.assertEqual(status['delay_samples_left'], 2)
        self.assertEqual(status['delay_samples_right'], 5)
        self.assertEqual(status['errors'], 0)
        self.assertEqual(status['profile_id'], 'my-profile')
        self.assertEqual(status['sample_rate'], 48000)
        comp.process(np.array([float('nan')]), np.array([0.0]))
        self.assertEqual(comp.status()['errors'], 1)
        self.assertEqual(comp.errors, 1)
        comp.record_error()
        self.assertEqual(comp.status()['errors'], 2)
        self.assertEqual(comp.errors, 2)

    def test_rejects_invalid_profiles_and_rates(self):
        with self.assertRaises(ValueError):
            ActuatorCompensator(profile(), sample_rate=3000)
        with self.assertRaises(ValueError):
            ActuatorCompensator(None)
        with self.assertRaises(ValueError):
            ActuatorCompensator(profile(left=channel(polarity=0)))
        with self.assertRaises(ValueError):
            ActuatorCompensator(profile(left=channel(gain_db=99.0)))
        with self.assertRaises(ValueError):
            ActuatorCompensator(profile(left=channel(delay_samples=2000)))
        with self.assertRaises(ValueError):
            ActuatorCompensator(profile(left=channel(biquads=[
                {'b0': 1.0, 'b1': 0.0, 'b2': 0.0,
                 'a0': 1.0, 'a1': 0.0, 'a2': 1.5}])))
        with self.assertRaises(ValueError):
            ActuatorCompensator(profile(left=channel(fir=[0.0] * 129)))
        with self.assertRaises(ValueError):
            ActuatorCompensator(profile(left=channel(fir=[float('nan')])))
        with self.assertRaises(ValueError):
            ActuatorCompensator(profile(left=channel(biquads=[
                {'b0': 1.0, 'b1': 0.0, 'b2': 0.0,
                 'a0': 2.0, 'a1': 0.0, 'a2': 0.0}])))

    def test_nested_channels_layout_supported(self):
        prof = {
            'profile_id': 'nested',
            'channels': {
                'left': channel(polarity=-1),
                'right': channel(gain_db=MINUS_SIX_DB),
            },
        }
        comp = ActuatorCompensator(prof)
        out_l, out_r, applied = comp.process(
            np.array([1.0]), np.array([1.0]))
        self.assertTrue(applied)
        self.assertEqual(out_l[0], -1.0)
        self.assertAlmostEqual(out_r[0], 0.5)


if __name__ == '__main__':
    unittest.main()
