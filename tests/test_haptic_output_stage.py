"""Tests for the HapticOutputStage compensation/limiter/delay wrapper."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.haptic_output_stage import HapticOutputStage  # noqa: E402

LIMITER_SCALE = 0.95


def expected_limiter(value):
    return float(np.tanh(value / LIMITER_SCALE) * LIMITER_SCALE)


class FakeCompensator:
    def __init__(self, left=None, right=None, applied=True, *,
                 profile_id='p1', status=None, status_error=False,
                 error=None):
        self.left = left
        self.right = right
        self.applied = applied
        self.profile_id = profile_id
        self._status = status
        self._status_error = status_error
        self._error = error
        self.calls = []
        self.reset_count = 0
        self.error_records = 0
        self.active = True

    def process(self, left, right):
        self.calls.append((left, right))
        if self._error is not None:
            raise self._error
        out_l = left if self.left is None else self.left
        out_r = right if self.right is None else self.right
        return out_l, out_r, self.applied

    def reset(self):
        self.reset_count += 1

    def record_error(self):
        self.error_records += 1
        return self.error_records

    def status(self):
        if self._status_error:
            raise RuntimeError('status failed')
        if self._status is not None:
            result = dict(self._status)
            result['errors'] = (int(result.get('errors', 0))
                                + self.error_records)
            return result
        return {
            'active': self.active,
            'profile_id': self.profile_id,
            'errors': self.error_records,
            'delay_samples': 0,
        }


class FakeDelayRing:
    def __init__(self, *, status_value=None, status_error=False,
                 process_error=False):
        self.calls = []
        self.pause_count = 0
        self.reset_count = 0
        self.clear_now_count = 0
        self._status_value = status_value
        self._status_error = status_error
        self._process_error = process_error
        self.state = 0

    def process(self, left, right, delay_frames):
        self.calls.append((left, right, delay_frames))
        if self._process_error:
            raise RuntimeError('ring failed')
        self.state += 1
        return left, right

    def pause(self):
        self.pause_count += 1

    def clear_now(self):
        self.clear_now_count += 1
        self.state = 0

    def reset(self):
        self.reset_count += 1
        self.state = 0

    def status(self):
        if self._status_error:
            raise RuntimeError('ring status failed')
        if self._status_value is not None:
            return dict(self._status_value)
        return {'state': self.state}


class StageIdentityAndLimiterTests(unittest.TestCase):
    def test_default_stage_is_identity_and_disabled(self):
        stage = HapticOutputStage()
        self.assertFalse(stage.enabled)
        left = np.array([0.1, 0.95, -2.0], dtype=np.float64)
        right = np.array([0.2, 0.3, 0.4], dtype=np.float64)
        out_l, out_r = stage.process(left, right, 123)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)
        status = stage.status()
        self.assertEqual(set(status), {
            'enabled', 'compensation_active', 'profile_id',
            'compensation_errors', 'delay_ring'})
        self.assertFalse(status['enabled'])
        self.assertFalse(status['compensation_active'])
        self.assertIsNone(status['profile_id'])
        self.assertEqual(status['compensation_errors'], 0)
        self.assertIsNone(status['delay_ring'])

    def test_applied_compensation_triggers_final_limiter(self):
        comp = FakeCompensator(
            left=np.array([0.0, 0.95, -0.95], dtype=np.float64),
            right=np.array([0.5, -0.5, 2.0], dtype=np.float64),
            applied=True, profile_id='p-lim')
        stage = HapticOutputStage(compensator=comp)
        self.assertTrue(stage.enabled)
        left = np.zeros(3, dtype=np.float64)
        right = np.zeros(3, dtype=np.float64)
        out_l, out_r = stage.process(left, right, 0)
        np.testing.assert_allclose(
            out_l, [0.0, expected_limiter(0.95),
                    expected_limiter(-0.95)], atol=1e-12)
        np.testing.assert_allclose(
            out_r, [expected_limiter(0.5), expected_limiter(-0.5),
                    expected_limiter(2.0)], atol=1e-12)
        # Limiter is non-transparent at high input as documented.
        self.assertAlmostEqual(expected_limiter(0.95), 0.724, places=2)
        np.testing.assert_array_equal(comp.calls[0][0], left)

    def test_applied_false_bypass_does_not_run_limiter(self):
        comp = FakeCompensator(
            left=np.array([0.95, 2.0, -3.0], dtype=np.float64),
            right=np.array([0.95, 0.0, 1.5], dtype=np.float64),
            applied=False)
        stage = HapticOutputStage(compensator=comp)
        out_l, out_r = stage.process(
            np.zeros(3), np.zeros(3), 0)
        np.testing.assert_array_equal(out_l, [0.95, 2.0, -3.0])
        np.testing.assert_array_equal(out_r, [0.95, 0.0, 1.5])

    def test_no_compensator_never_applies_limiter(self):
        stage = HapticOutputStage(delay_ring=FakeDelayRing())
        left = np.array([5.0, -5.0], dtype=np.float64)
        right = np.array([2.0, -2.0], dtype=np.float64)
        out_l, out_r = stage.process(left, right, 0, delay_enabled=False)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)

    def test_compensator_exceptions_or_malformed_results_bypass(self):
        for comp in (
            FakeCompensator(error=RuntimeError('boom')),
            FakeCompensator(left=np.array([float('nan')]),
                            right=np.array([0.0]), applied=True),
        ):
            stage = HapticOutputStage(compensator=comp)
            left = np.array([0.25], dtype=np.float64)
            right = np.array([-0.25], dtype=np.float64)
            out_l, out_r = stage.process(left, right, 0)
            self.assertIs(out_l, left)
            self.assertIs(out_r, right)

        class Malformed:
            def process(self, left, right):
                return left

        stage = HapticOutputStage(compensator=Malformed())
        left = np.array([1.0, 2.0], dtype=np.float64)
        right = np.array([3.0, 4.0], dtype=np.float64)
        out_l, out_r = stage.process(left, right, 0)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)

    def test_limiter_nonfinite_fallback_resets_and_counts_errors(self):
        comp = FakeCompensator(
            left=np.array([float('inf')], dtype=np.float64),
            right=np.array([0.5], dtype=np.float64),
            applied=True)
        stage = HapticOutputStage(compensator=comp)
        left = np.array([0.25], dtype=np.float64)
        right = np.array([-0.25], dtype=np.float64)
        out_l, out_r = stage.process(left, right, 0)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)
        self.assertEqual(comp.reset_count, 1)
        self.assertEqual(comp.error_records, 1)
        self.assertEqual(stage.status()['compensation_errors'], 1)

        class MinimalComp:
            def process(self, left, right):
                return (np.array([np.nan]), np.array([0.0]), True)

            def reset(self):
                self.resets = getattr(self, 'resets', 0) + 1

        minimal = MinimalComp()
        stage2 = HapticOutputStage(compensator=minimal)
        out_l, out_r = stage2.process(left, right, 0)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)
        self.assertEqual(minimal.resets, 1)
        self.assertEqual(stage2.status()['compensation_errors'], 1)


class StageDelayAndReplacementTests(unittest.TestCase):
    def test_delay_only_stage_does_not_apply_limiter(self):
        ring = FakeDelayRing()
        stage = HapticOutputStage(delay_ring=ring)
        self.assertTrue(stage.enabled)
        left = np.array([5.0, 6.0], dtype=np.float64)
        right = np.array([7.0, 8.0], dtype=np.float64)
        out_l, out_r = stage.process(left, right, 42, delay_frames=3,
                                     delay_enabled=True)
        # Would be compressed below 1.0 if the limiter ran.
        np.testing.assert_array_equal(out_l, left)
        np.testing.assert_array_equal(out_r, right)
        self.assertEqual(len(ring.calls), 1)
        self.assertEqual(ring.calls[0][2], 3)
        status = stage.status()
        self.assertFalse(status['compensation_active'])
        self.assertEqual(status['delay_ring'], {'state': 1})

    def test_delay_disabled_or_missing(self):
        ring = FakeDelayRing()
        stage = HapticOutputStage(delay_ring=ring)
        left = np.array([1.0], dtype=np.float64)
        right = np.array([2.0], dtype=np.float64)
        out_l, out_r = stage.process(left, right, 0, delay_frames=5,
                                     delay_enabled=False)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)
        self.assertEqual(ring.calls, [])
        stage2 = HapticOutputStage()
        out_l, out_r = stage2.process(left, right, 0, delay_frames=5,
                                      delay_enabled=True)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)

    def test_delay_ring_runs_after_compensation_limiter_in_order(self):
        comp = FakeCompensator(
            left=np.array([0.95], dtype=np.float64),
            right=np.array([-0.95], dtype=np.float64),
            applied=True)
        ring = FakeDelayRing()
        stage = HapticOutputStage(compensator=comp, delay_ring=ring)
        out_l, out_r = stage.process(
            np.zeros(1), np.zeros(1), 0, delay_frames=2, delay_enabled=True)
        self.assertEqual(len(ring.calls), 1)
        ring_left, ring_right, frames = ring.calls[0]
        self.assertEqual(frames, 2)
        np.testing.assert_allclose(ring_left, [expected_limiter(0.95)],
                                   atol=1e-12)
        np.testing.assert_allclose(ring_right, [expected_limiter(-0.95)],
                                   atol=1e-12)
        np.testing.assert_allclose(out_l, ring_left, atol=1e-12)
        np.testing.assert_allclose(out_r, ring_right, atol=1e-12)

    def test_delay_ring_error_falls_back_without_losing_compensation(self):
        comp = FakeCompensator(left=np.array([0.5], dtype=np.float64),
                               right=np.array([0.25], dtype=np.float64),
                               applied=False)
        ring = FakeDelayRing(process_error=True)
        stage = HapticOutputStage(compensator=comp, delay_ring=ring)
        out_l, out_r = stage.process(np.zeros(1), np.zeros(1), 0,
                                     delay_enabled=True)
        np.testing.assert_allclose(out_l, [0.5])
        np.testing.assert_allclose(out_r, [0.25])

    def test_replace_compensator_preserves_delay_ring_state(self):
        ring = FakeDelayRing()
        old = FakeCompensator(left=np.array([1.0]), right=np.array([1.0]),
                              applied=False)
        new = FakeCompensator(left=np.array([2.0]), right=np.array([2.0]),
                              applied=False)
        stage = HapticOutputStage(compensator=old, delay_ring=ring)
        stage.process(np.zeros(1), np.zeros(1), 0, delay_enabled=True)
        self.assertEqual(ring.state, 1)
        stage.replace_compensator(new)
        self.assertEqual(ring.pause_count, 0)
        self.assertEqual(ring.reset_count, 0)
        self.assertEqual(ring.clear_now_count, 0)
        self.assertEqual(ring.state, 1)
        out_l, out_r = stage.process(np.zeros(1), np.zeros(1), 0,
                                     delay_enabled=True)
        np.testing.assert_allclose(out_l, [2.0])
        np.testing.assert_allclose(out_r, [2.0])
        self.assertEqual(len(old.calls), 1)
        self.assertEqual(len(new.calls), 1)
        self.assertEqual(ring.state, 2)
        stage.replace_compensator(None)
        out_l, out_r = stage.process(np.array([3.0]), np.array([4.0]), 0)
        self.assertEqual(out_l[0], 3.0)
        self.assertEqual(out_r[0], 4.0)
        self.assertEqual(len(new.calls), 1)
        self.assertTrue(stage.enabled)  # delay ring still present

    def test_block_reads_compensator_reference_once(self):
        holder = {}

        class ReplacingComp:
            def __init__(self, replacement):
                self.replacement = replacement
                self.calls = 0

            def process(self, left, right):
                self.calls += 1
                holder['stage'].replace_compensator(self.replacement)
                return left, right, False

        class CountingComp:
            def __init__(self):
                self.calls = 0

            def process(self, left, right):
                self.calls += 1
                return right, left, False

        stage = HapticOutputStage()
        holder['stage'] = stage
        replacement = CountingComp()
        old = ReplacingComp(replacement)
        stage.replace_compensator(old)
        left = np.array([1.0])
        right = np.array([2.0])
        out_l, out_r = stage.process(left, right, 0)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)
        self.assertEqual(old.calls, 1)
        self.assertEqual(replacement.calls, 0)
        out_l, out_r = stage.process(left, right, 0)
        self.assertEqual(old.calls, 1)
        self.assertEqual(replacement.calls, 1)
        self.assertIs(out_l, right)
        self.assertIs(out_r, left)


class StageModeAndStatusTests(unittest.TestCase):
    def test_pause_modes_and_clear_now(self):
        comp = FakeCompensator()
        ring = FakeDelayRing()
        stage = HapticOutputStage(compensator=comp, delay_ring=ring)
        stage.pause_modes()
        self.assertEqual(ring.pause_count, 1)
        self.assertEqual(ring.clear_now_count, 0)
        self.assertEqual(ring.reset_count, 0)
        self.assertEqual(comp.reset_count, 1)
        stage.clear_now()
        self.assertEqual(ring.clear_now_count, 1)
        self.assertEqual(ring.reset_count, 0)
        self.assertEqual(comp.reset_count, 2)

        class ResetOnlyRing:
            def __init__(self):
                self.resets = 0

            def reset(self):
                self.resets += 1

        reset_ring = ResetOnlyRing()
        stage2 = HapticOutputStage(delay_ring=reset_ring)
        stage2.clear_now()
        self.assertEqual(reset_ring.resets, 1)
        # Pause/clear swallow duck-typed failures.
        class Broken:
            def pause(self):
                raise RuntimeError('pause')

            def clear_now(self):
                raise RuntimeError('clear')

            def reset(self):
                raise RuntimeError('reset')

        stage3 = HapticOutputStage(compensator=Broken(), delay_ring=Broken())
        stage3.pause_modes()
        stage3.clear_now()

    def test_status_duck_types_and_exception_protection(self):
        comp = FakeCompensator(
            status={'active': False, 'profile_id': 'p9', 'errors': 4})
        ring = FakeDelayRing(status_value={'queued': 7})
        stage = HapticOutputStage(compensator=comp, delay_ring=ring)
        status = stage.status()
        self.assertEqual(status['enabled'], True)
        self.assertEqual(status['compensation_active'], False)
        self.assertEqual(status['profile_id'], 'p9')
        self.assertEqual(status['compensation_errors'], 4)
        self.assertEqual(status['delay_ring'], {'queued': 7})

        broken_comp = FakeCompensator(status_error=True)
        broken_comp.active = True
        broken_comp.profile_id = 'fallback'
        broken_comp.errors = 2
        broken_ring = FakeDelayRing(status_error=True)
        stage2 = HapticOutputStage(compensator=broken_comp,
                                   delay_ring=broken_ring)
        status2 = stage2.status()
        self.assertEqual(status2['compensation_active'], True)
        self.assertEqual(status2['profile_id'], 'fallback')
        self.assertEqual(status2['compensation_errors'], 2)
        self.assertEqual(status2['delay_ring'], {'error': 'RuntimeError'})
        self.assertEqual(set(status2), {
            'enabled', 'compensation_active', 'profile_id',
            'compensation_errors', 'delay_ring'})

        stage3 = HapticOutputStage(compensator=object(), delay_ring=object())
        status3 = stage3.status()
        self.assertTrue(status3['compensation_active'])
        self.assertIsNone(status3['profile_id'])
        self.assertEqual(status3['compensation_errors'], 0)
        self.assertIsNone(status3['delay_ring'])

    def test_start_sample_is_accepted(self):
        stage = HapticOutputStage()
        left = np.array([1.0])
        right = np.array([0.0])
        out_l, out_r = stage.process(left, right, 999999, delay_frames=0,
                                     delay_enabled=False)
        self.assertIs(out_l, left)
        self.assertIs(out_r, right)


if __name__ == '__main__':
    unittest.main()
