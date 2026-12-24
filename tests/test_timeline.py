"""Tests for the deterministic due-sample Timeline."""
import os
import sys
import unittest
from dataclasses import FrozenInstanceError

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.timeline import DueOp, Timeline  # noqa: E402


class TimelineTests(unittest.TestCase):
    def test_max_pending_validation(self):
        for bad in (0, -1, True, False, 1.0, '4', None):
            with self.subTest(max_pending=bad):
                with self.assertRaises(ValueError):
                    Timeline(bad)
        self.assertEqual(Timeline(3).max_pending, 3)

    def test_submit_due_validation_and_asap_sentinel(self):
        tl = Timeline()
        for bad in (-1, -10, True, False, 1.0, 10.0, '10', [1]):
            with self.subTest(due=bad):
                with self.assertRaises(ValueError):
                    tl.submit(1, 'x', bad)
        self.assertEqual(tl.pending_count(), 0)
        self.assertEqual(tl.admission_seq, 0)
        self.assertEqual(tl.stats()['submitted'], 0)
        # ASAP sentinel stays unresolved at submit time.
        self.assertTrue(tl.submit(1, 'asap'))
        self.assertEqual(tl.pending_count(), 1)
        self.assertEqual(tl.stats()['submitted'], 1)

    def test_take_due_asap_future_late_and_half_open(self):
        tl = Timeline()
        tl.submit(1, 'asap')
        tl.submit(1, 'at_start', 100)
        tl.submit(1, 'inside', 150)
        tl.submit(1, 'late', 50)
        tl.submit(1, 'at_end', 200)
        tl.submit(1, 'future', 250)
        due = tl.take_due(100, 200)
        self.assertEqual([op.command for op in due],
                         ['asap', 'at_start', 'late', 'inside'])
        by_name = {op.command: op for op in due}
        self.assertEqual(by_name['asap'].offset, 0)
        self.assertEqual(by_name['asap'].effective_due, 100)
        self.assertEqual(by_name['asap'].late_samples, 0)
        self.assertEqual(by_name['at_start'].offset, 0)
        self.assertEqual(by_name['at_start'].effective_due, 100)
        self.assertEqual(by_name['at_start'].late_samples, 0)
        self.assertEqual(by_name['inside'].offset, 50)
        self.assertEqual(by_name['inside'].effective_due, 150)
        self.assertEqual(by_name['inside'].late_samples, 0)
        self.assertEqual(by_name['late'].offset, 0)
        self.assertEqual(by_name['late'].effective_due, 100)
        self.assertEqual(by_name['late'].late_samples, 50)
        # Half-open boundary: requested == block_end stays pending.
        self.assertEqual(tl.pending_count(), 2)
        st = tl.stats()
        self.assertEqual(st['submitted'], 6)
        self.assertEqual(st['taken'], 4)
        self.assertEqual(st['late'], 1)
        self.assertEqual(st['late_samples'], 50)
        self.assertEqual(st['pending'], 2)

        due2 = tl.take_due(200, 300)
        self.assertEqual([op.command for op in due2], ['at_end', 'future'])
        self.assertEqual(due2[0].offset, 0)
        self.assertEqual(due2[1].offset, 50)
        self.assertEqual(tl.pending_count(), 0)
        self.assertEqual(tl.stats()['taken'], 6)
        self.assertEqual(tl.stats()['late'], 1)

    def test_take_due_sorts_by_effective_due_then_admission_seq(self):
        tl = Timeline()
        tl.submit(1, 'late1', 10)      # admission 1, effective 50
        tl.submit(1, 'asap1')          # admission 2, effective 50
        tl.submit(1, 'mid', 60)        # admission 3, effective 60
        tl.submit(1, 'late2', 20)      # admission 4, effective 50
        tl.submit(1, 'asap2')          # admission 5, effective 50
        due = tl.take_due(50, 100)
        self.assertEqual([op.command for op in due],
                         ['late1', 'asap1', 'late2', 'asap2', 'mid'])
        self.assertEqual([op.admission_seq for op in due], [1, 2, 4, 5, 3])
        self.assertEqual(due[-1].offset, 10)

    def test_zero_length_block_returns_due_at_start_only(self):
        tl = Timeline()
        tl.submit(1, 'asap')
        tl.submit(1, 'late', 90)
        tl.submit(1, 'at', 100)
        tl.submit(1, 'after', 101)
        tl.submit(1, 'at_start_due', 100)
        due = tl.take_due(100, 100)
        self.assertEqual([op.command for op in due],
                         ['asap', 'late', 'at', 'at_start_due'])
        for op in due:
            self.assertEqual(op.offset, 0)
            self.assertEqual(op.effective_due, 100)
        self.assertEqual({op.command: op for op in due}['late'].late_samples, 10)
        self.assertEqual(tl.pending_count(), 1)
        due_next = tl.take_due(100, 200)
        self.assertEqual([op.command for op in due_next], ['after'])
        self.assertEqual(due_next[0].offset, 1)
        self.assertEqual(tl.pending_count(), 0)
        self.assertEqual(tl.stats()['taken'], 5)
        self.assertEqual(tl.stats()['late'], 1)
        self.assertEqual(tl.stats()['late_samples'], 10)

    def test_zero_length_block_at_zero_and_no_stalling(self):
        tl = Timeline()
        tl.submit(2, 'asap')
        due = tl.take_due(0, 0)
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0].effective_due, 0)
        self.assertEqual(due[0].offset, 0)
        # Must not remain pending for a later block.
        self.assertEqual(tl.take_due(0, 480), [])
        self.assertEqual(tl.pending_count(), 0)

    def test_take_due_validates_bounds(self):
        tl = Timeline()
        tl.submit(1, 'x', 10)
        for lo, hi in ((-1, 10), (0, -1), (10, 5), (True, 10), (0, False),
                       (0.0, 10), (0, 10.0), ('0', 10), (0, None)):
            with self.subTest(lo=lo, hi=hi):
                with self.assertRaises(ValueError):
                    tl.take_due(lo, hi)
        self.assertEqual(tl.pending_count(), 1)
        self.assertEqual(tl.stats()['taken'], 0)

    def test_capacity_rejection_increments_admission_seq_and_stats(self):
        tl = Timeline(max_pending=2)
        self.assertTrue(tl.submit(1, 'a'))
        self.assertTrue(tl.submit(1, 'b'))
        self.assertFalse(tl.submit(1, 'c', 100))
        self.assertEqual(tl.pending_count(), 2)
        self.assertEqual(tl.admission_seq, 3)
        st = tl.stats()
        self.assertEqual(st['submitted'], 2)
        self.assertEqual(st['rejected_capacity'], 1)
        # Capacity-rejected commands still advance the monotonic sequence.
        self.assertEqual(tl.clear(), 2)
        self.assertTrue(tl.submit(1, 'd'))
        self.assertTrue(tl.submit(1, 'e'))
        self.assertFalse(tl.submit(1, 'f'))
        self.assertEqual(tl.admission_seq, 6)
        self.assertEqual(tl.stats()['submitted'], 4)
        self.assertEqual(tl.stats()['rejected_capacity'], 2)

    def test_cancel_session_before_validates_cutoff(self):
        tl = Timeline()
        bad_cutoffs = (-1, True, False, 1.0, '4', None, [1])
        for bad in bad_cutoffs:
            with self.subTest(cutoff=bad):
                with self.assertRaises(ValueError):
                    tl.cancel_session_before(1, bad)
        self.assertTrue(tl.submit(1, 'a'))
        for bad in bad_cutoffs:
            with self.subTest(cutoff=bad, pending=True):
                with self.assertRaises(ValueError):
                    tl.cancel_session_before(1, bad)
        self.assertEqual(tl.pending_count(), 1)
        self.assertEqual(tl.stats()['cancelled_pending'], 0)

    def test_cancel_session_before_cutoff_and_counters(self):
        tl = Timeline()
        tl.submit(1, 'a')       # seq 1
        tl.submit(2, 'b')       # seq 2
        tl.submit(1, 'c', 10)   # seq 3
        tl.submit(1, 'd', 10)   # seq 4
        removed = tl.cancel_session_before(1, 4)
        self.assertEqual(removed, 2)
        self.assertEqual(tl.pending_count(), 2)
        st = tl.stats()
        self.assertEqual(st['cancelled_pending'], 2)
        self.assertEqual(st['submitted'], 4)
        # Remaining entries: session 2 b (seq 2) and session 1 d (seq 4).
        due = tl.take_due(0, 20)
        self.assertEqual([op.command for op in due], ['b', 'd'])
        self.assertEqual([op.admission_seq for op in due], [2, 4])
        # Cutoff does not reset monotonic admission sequence or counters.
        self.assertTrue(tl.submit(1, 'e'))
        self.assertEqual(tl.admission_seq, 5)
        self.assertEqual(tl.cancel_session_before(1, 0), 0)
        # seq == cutoff is kept; only strictly older entries are cancelled.
        self.assertEqual(tl.cancel_session_before(1, 5), 0)
        self.assertEqual(tl.pending_count(), 1)
        self.assertEqual(tl.cancel_session_before(1, 6), 1)
        self.assertEqual(tl.pending_count(), 0)
        st = tl.stats()
        self.assertEqual(st['cancelled_pending'], 3)
        self.assertEqual(st['taken'], 2)

    def test_clear_session_and_clear_keep_cumulative_stats(self):
        tl = Timeline()
        tl.submit(1, 'a')
        tl.submit(1, 'b')
        tl.submit(2, 'c')
        self.assertEqual(tl.clear_session(1), 2)
        self.assertEqual(tl.pending_count(), 1)
        self.assertEqual(tl.stats()['cancelled_pending'], 2)
        tl.submit(2, 'd', 500)
        self.assertEqual(tl.clear(), 2)
        self.assertEqual(tl.pending_count(), 0)
        st = tl.stats()
        self.assertEqual(st['cancelled_pending'], 4)
        self.assertEqual(st['submitted'], 4)
        self.assertEqual(st['taken'], 0)
        self.assertEqual(tl.admission_seq, 4)
        self.assertTrue(tl.submit(2, 'e'))
        self.assertEqual(tl.admission_seq, 5)

    def test_due_op_is_frozen_dataclass(self):
        tl = Timeline()
        tl.submit(4, 'cmd', 12)
        op = tl.take_due(10, 20)[0]
        self.assertIsInstance(op, DueOp)
        self.assertEqual(op.offset, 2)
        self.assertEqual(op.session_id, 4)
        self.assertEqual(op.command, 'cmd')
        self.assertEqual(op.effective_due, 12)
        self.assertEqual(op.late_samples, 0)
        self.assertEqual(op.admission_seq, 1)
        with self.assertRaises(FrozenInstanceError):
            op.offset = 3

    def test_module_has_no_numeric_or_time_imports_and_no_lock(self):
        import ds5.timeline as mod
        for name in ('numpy', 'scipy', 'time', 'threading'):
            self.assertNotIn(name, mod.__dict__, name)
        self.assertNotIn('_lock', Timeline().__dict__)


if __name__ == '__main__':
    unittest.main(verbosity=2)
