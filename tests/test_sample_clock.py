"""Tests for the deterministic in-process SampleClock."""
import os
import sys
import threading
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.sample_clock import SampleClock  # noqa: E402


class SampleClockTests(unittest.TestCase):
    def test_rate_validation(self):
        for bad in (0, -1, -48000, True, False, 1.5, '48000', None):
            with self.subTest(rate=bad):
                with self.assertRaises(ValueError):
                    SampleClock(bad)
        clock = SampleClock(48000)
        self.assertEqual(clock.rate, 48000)
        self.assertEqual(clock.position, 0)

    def test_advance_monotonic_and_returns_new_position(self):
        clock = SampleClock(48000)
        self.assertEqual(clock.position, 0)
        self.assertEqual(clock.advance(0), 0)
        self.assertEqual(clock.position, 0)
        self.assertEqual(clock.advance(480), 480)
        self.assertEqual(clock.position, 480)
        self.assertEqual(clock.advance(1), 481)
        self.assertEqual(clock.advance(0), 481)
        self.assertEqual(clock.position, 481)

    def test_advance_rejects_invalid_values(self):
        clock = SampleClock(48000)
        for bad in (-1, -480, True, False, 1.0, 480.0, '480', None):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    clock.advance(bad)
        self.assertEqual(clock.position, 0)

    def test_position_is_read_only(self):
        clock = SampleClock(48000)
        with self.assertRaises(AttributeError):
            clock.position = 10

    def test_concurrent_advances_are_thread_safe(self):
        clock = SampleClock(48000)
        barrier = threading.Barrier(8)
        results = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            values = []
            for _ in range(1000):
                values.append(clock.advance(1))
            with lock:
                results.extend(values)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(clock.position, 8000)
        self.assertEqual(sorted(results), list(range(1, 8001)))

    def test_no_wall_clock_or_numeric_imports(self):
        import ds5.sample_clock as mod
        self.assertNotIn('time', mod.__dict__)
        self.assertNotIn('numpy', mod.__dict__)
        self.assertNotIn('scipy', mod.__dict__)
        self.assertFalse(hasattr(mod.SampleClock, 'reset'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
