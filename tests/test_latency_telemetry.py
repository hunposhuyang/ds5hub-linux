"""Unit tests for opt-in host latency telemetry (P0-03)."""
from __future__ import annotations

import json
import math
import sys
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.latency_telemetry import (  # noqa: E402
    SNAPSHOT_FIELDS,
    TELEMETRY_SCHEMA_VERSION,
    LatencyTelemetry,
    default_snapshot,
    p50_p95,
    percentile,
)


class _FakeClock:
    def __init__(self, values=None):
        self.values = list(values or [])
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.values:
            return self.values.pop(0)
        return (100 + self.calls) * 1_000_000_000


class LatencyTelemetryDisabledTests(unittest.TestCase):
    def test_default_is_disabled_and_snapshot_has_all_keys(self):
        telemetry = LatencyTelemetry()
        self.assertIs(telemetry.enabled, False)
        self.assertEqual(telemetry.rate, 48000)
        self.assertEqual(telemetry.ring_size, 600)
        self.assertEqual(telemetry.window_seconds, 60.0)
        self.assertIsNone(telemetry._block_process_ring)
        snap = telemetry.snapshot()
        self.assertEqual(TELEMETRY_SCHEMA_VERSION, 1)
        self.assertEqual(snap, default_snapshot(False))
        expected = {'schema', 'enabled', *SNAPSHOT_FIELDS}
        self.assertEqual(set(snap), expected)
        self.assertEqual(set(snap['block_deadline_late']),
                         {'count', 'max_ms'})
        self.assertEqual(set(snap['block_process_ms']),
                         {'last', 'p50', 'p95'})
        self.assertEqual(set(snap['mixer_process_ms']),
                         {'last', 'p50', 'p95'})
        self.assertEqual(set(snap['due_latency_samples']),
                         {'last', 'p50', 'p95'})
        self.assertEqual(set(snap['iso_queue_age_ms']),
                         {'p50', 'p95', 'max'})
        json.dumps(snap)

    def test_disabled_record_methods_do_not_read_clock_or_allocate(self):
        telemetry = LatencyTelemetry(enabled=False)
        clock_ns = mock.Mock(
            side_effect=AssertionError('monotonic_ns must not be read'))
        clock_s = mock.Mock(
            side_effect=AssertionError('monotonic must not be read'))
        def exercise(start):
            for index in range(start, start + 1000):
                telemetry.record_block(
                    480 * index, 0.25, deadline_late_ms=1.0,
                    mixer_ms=0.1, write_ms=0.05, cue_drain_ms=0.02,
                    stale=1, dropped_events=1, inbox_due_rejected=1)
                telemetry.record_due(3)
                telemetry.record_monitor(True, 2)
                telemetry.record_iso_queue(2, age_ms=1.0)
                telemetry.record_bt(2, 'full')
                telemetry.record_drift(480 * index)

        def telemetry_allocated():
            snapshot = tracemalloc.take_snapshot()
            filtered = snapshot.filter_traces([
                tracemalloc.Filter(True, '*/ds5/latency_telemetry.py'),
            ])
            return sum(stat.size for stat in filtered.statistics('filename'))

        with mock.patch('ds5.latency_telemetry.time.monotonic_ns', clock_ns), \
                mock.patch('ds5.latency_telemetry.time.monotonic', clock_s):
            tracemalloc.start()
            try:
                # Warm up CPython 3.10 call-frame/trace caches first, then
                # verify that steady-state disabled calls add no allocations
                # inside the telemetry module (per-call allocations would
                # scale with the 2000 measured iterations).
                exercise(0)
                exercise(1000)
                before = telemetry_allocated()
                exercise(2000)
                exercise(3000)
                after = telemetry_allocated()
            finally:
                tracemalloc.stop()
        self.assertEqual(clock_ns.call_count, 0)
        self.assertEqual(clock_s.call_count, 0)
        self.assertEqual(after, before)
        self.assertIsNone(telemetry._block_process_ring)
        self.assertEqual(telemetry.snapshot(), default_snapshot(False))

    def test_enabled_toggle_from_disabled_allocates_lazily(self):
        telemetry = LatencyTelemetry()
        self.assertIsNone(telemetry._block_process_ring)
        telemetry.enabled = True
        telemetry.record_block(480, 1.5, now=0.0)
        self.assertIsNotNone(telemetry._block_process_ring)
        snap = telemetry.snapshot()
        self.assertTrue(snap['enabled'])
        self.assertEqual(snap['blocks'], 1)
        telemetry.enabled = False
        telemetry.record_block(960, 2.0, now=1.0)
        self.assertEqual(telemetry.snapshot()['blocks'], 1)


class LatencyTelemetryValidationTests(unittest.TestCase):
    def test_constructor_rejects_bool_fractional_and_nonfinite_values(self):
        cases = [
            ('rate', True),
            ('rate', False),
            ('rate', 0),
            ('rate', -48000),
            ('rate', 48000.9),
            ('rate', float('inf')),
            ('rate', float('-inf')),
            ('rate', float('nan')),
            ('rate', '48000'),
            ('ring_size', True),
            ('ring_size', False),
            ('ring_size', 0),
            ('ring_size', -1),
            ('ring_size', 3.7),
            ('ring_size', float('inf')),
            ('ring_size', float('nan')),
            ('ring_size', '600'),
            ('window_seconds', True),
            ('window_seconds', False),
            ('window_seconds', 0),
            ('window_seconds', -1),
            ('window_seconds', float('inf')),
            ('window_seconds', float('-inf')),
            ('window_seconds', float('nan')),
            ('window_seconds', 10 ** 400),
            ('window_seconds', '60'),
        ]
        for name, value in cases:
            with self.subTest(name=name, value=repr(value)):
                with self.assertRaises(ValueError):
                    LatencyTelemetry(**{name: value})
        for kwargs in (
            {'enabled': True, 'ring_size': True},
            {'enabled': False, 'rate': True},
            {'enabled': False, 'window_seconds': True},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    LatencyTelemetry(**kwargs)

    def test_constructor_accepts_integral_values(self):
        telemetry = LatencyTelemetry(
            enabled=False, rate=48000.0, ring_size=600.0,
            window_seconds=60)
        self.assertEqual(telemetry.rate, 48000)
        self.assertIsInstance(telemetry.rate, int)
        self.assertEqual(telemetry.ring_size, 600)
        self.assertIsInstance(telemetry.ring_size, int)
        self.assertEqual(telemetry.window_seconds, 60.0)
        self.assertIsInstance(telemetry.window_seconds, float)
        telemetry = LatencyTelemetry(
            enabled=False, rate=1, ring_size=1, window_seconds=0.5)
        self.assertEqual(telemetry.rate, 1)
        self.assertEqual(telemetry.ring_size, 1)
        self.assertEqual(telemetry.window_seconds, 0.5)


class LatencyTelemetryRecordingTests(unittest.TestCase):
    def test_records_all_fields_and_units(self):
        telemetry = LatencyTelemetry(enabled=True)
        telemetry.record_block(
            480, 1.5, deadline_late_ms=0.4, mixer_ms=0.5,
            write_ms=0.2, cue_drain_ms=0.1, stale=2,
            dropped_events=3, inbox_due_rejected=1, now=0.0)
        telemetry.record_block(
            960, 2.5, deadline_late_ms=1.2, mixer_ms=0.7,
            write_ms=0.3, cue_drain_ms=0.2, stale=1,
            dropped_events=1, inbox_due_rejected=2, now=0.01)
        telemetry.record_block(
            1440, 3.5, deadline_late_ms=0.0, mixer_ms=None,
            write_ms=None, cue_drain_ms=None, now=0.02)
        telemetry.record_due(0)
        telemetry.record_due(6)
        telemetry.record_due(2)
        telemetry.record_monitor(underrun_block=True, short_samples=128)
        telemetry.record_monitor(underrun_block=False, short_samples=32)
        telemetry.record_iso_queue(4, age_ms=2.0)
        telemetry.record_iso_queue(3, age_ms=4.0)
        telemetry.record_iso_queue(2, age_ms=1.0)
        telemetry.record_bt(3, 'full')
        telemetry.record_bt(1, 'haptics_only')

        snap = telemetry.snapshot()
        self.assertEqual(snap['schema'], 1)
        self.assertTrue(snap['enabled'])
        self.assertEqual(snap['blocks'], 3)
        self.assertEqual(snap['sample_pos'], 1440)
        self.assertEqual(snap['block_deadline_late'],
                         {'count': 2, 'max_ms': 1.2})
        self.assertEqual(snap['block_process_ms']['last'], 3.5)
        self.assertAlmostEqual(snap['block_process_ms']['p50'], 2.5)
        self.assertAlmostEqual(snap['block_process_ms']['p95'], 3.4)
        self.assertEqual(snap['mixer_process_ms']['last'], 0.7)
        self.assertEqual(snap['write_ms'], 0.3)
        self.assertEqual(snap['cue_drain_ms'], 0.2)
        self.assertEqual(snap['due_events_late'], 2)
        self.assertEqual(snap['due_latency_samples']['last'], 2.0)
        self.assertAlmostEqual(snap['due_latency_samples']['p50'], 2.0)
        self.assertAlmostEqual(snap['due_latency_samples']['p95'], 5.6)
        self.assertEqual(snap['monitor_underrun_blocks'], 1)
        self.assertEqual(snap['monitor_short_samples'], 160)
        self.assertEqual(snap['iso_queue_len'], 2)
        self.assertEqual(snap['iso_queue_age_ms']['p50'], 2.0)
        self.assertAlmostEqual(snap['iso_queue_age_ms']['p95'], 3.8)
        self.assertEqual(snap['iso_queue_age_ms']['max'], 4.0)
        self.assertTrue(snap['iso_queue_age_available'])
        self.assertEqual(snap['bt_pending_max'], 3)
        self.assertEqual(snap['bt_stream_mode'], 'haptics_only')
        self.assertEqual(snap['stale_blocks'], 3)
        self.assertEqual(snap['dropped_events'], 4)
        self.assertEqual(snap['inbox_due_rejected'], 3)
        self.assertIsNone(snap['host_sample_clock_ppm_60s'])

    def test_deadline_late_only_counts_positive(self):
        telemetry = LatencyTelemetry(enabled=True)
        telemetry.record_block(0, 1.0, deadline_late_ms=0.0, now=0.0)
        telemetry.record_block(480, 1.0, deadline_late_ms=-0.5, now=0.01)
        telemetry.record_block(960, 1.0, deadline_late_ms=0.25, now=0.02)
        telemetry.record_block(1440, 1.0, deadline_late_ms=0.75, now=0.03)
        snap = telemetry.snapshot()
        self.assertEqual(snap['block_deadline_late'],
                         {'count': 2, 'max_ms': 0.75})

    def test_iso_queue_available_false_does_not_raise(self):
        telemetry = LatencyTelemetry(enabled=True)
        telemetry.record_iso_queue(3, age_ms=1.5, available=True)
        telemetry.record_iso_queue(4, age_ms=None, available=False)
        snap = telemetry.snapshot()
        self.assertFalse(snap['iso_queue_age_available'])
        self.assertEqual(snap['iso_queue_len'], 4)
        self.assertEqual(snap['iso_queue_age_ms']['max'], 1.5)
        telemetry.record_iso_queue(1, age_ms=2.5, available=True)
        snap = telemetry.snapshot()
        self.assertTrue(snap['iso_queue_age_available'])
        self.assertEqual(snap['iso_queue_age_ms']['max'], 2.5)

    def test_default_record_drift_uses_monotonic_ns_and_is_injectable(self):
        telemetry = LatencyTelemetry(enabled=True)
        clock = _FakeClock([
            10_000_000_000, 70_000_000_000, 130_000_000_000])
        clock_s = mock.Mock(
            side_effect=AssertionError('time.monotonic must not be used'))
        with mock.patch('ds5.latency_telemetry.time.monotonic_ns', clock), \
                mock.patch('ds5.latency_telemetry.time.monotonic', clock_s):
            telemetry.record_block(0, 0.5)
            telemetry.record_block(48000 * 60, 0.5)
            self.assertEqual(clock.calls, 2)
            self.assertAlmostEqual(
                telemetry.snapshot()['host_sample_clock_ppm_60s'], 0.0)
            telemetry.record_drift(48000 * 120)
            self.assertEqual(clock.calls, 3)
            self.assertAlmostEqual(
                telemetry.snapshot()['host_sample_clock_ppm_60s'], 0.0)
        self.assertEqual(clock_s.call_count, 0)


class LatencyTelemetryRingAndStatsTests(unittest.TestCase):
    def test_percentile_helper_linear_interpolation(self):
        self.assertIsNone(percentile([], 0.5))
        self.assertEqual(percentile([4.0], 0.5), 4.0)
        self.assertEqual(percentile([0.0, 10.0], 0.5), 5.0)
        self.assertAlmostEqual(percentile([0.0, 10.0], 0.95), 9.5)
        self.assertEqual(percentile([3.0, 1.0, 2.0], 0.5), 2.0)
        self.assertEqual(p50_p95([]), (None, None))
        self.assertEqual(p50_p95([1.0, 2.0, 3.0]), (2.0, 2.9))

    def test_underfilled_ring_uses_existing_samples(self):
        telemetry = LatencyTelemetry(enabled=True, ring_size=600)
        for index in range(4):
            telemetry.record_block(index * 480, float(index + 1), now=0.0)
        snap = telemetry.snapshot()
        stats = snap['block_process_ms']
        self.assertEqual(stats['last'], 4.0)
        self.assertAlmostEqual(stats['p50'], 2.5)
        self.assertAlmostEqual(stats['p95'], 3.85)

    def test_full_ring_keeps_only_latest_samples(self):
        telemetry = LatencyTelemetry(enabled=True, ring_size=5)
        for index in range(8):
            telemetry.record_block(
                index * 480, float(index), mixer_ms=float(index * 2),
                now=0.0)
        snap = telemetry.snapshot()
        # Last five values: 3,4,5,6,7 -> p50=5, p95=6.8
        self.assertEqual(snap['block_process_ms']['last'], 7.0)
        self.assertAlmostEqual(snap['block_process_ms']['p50'], 5.0)
        self.assertAlmostEqual(snap['block_process_ms']['p95'], 6.8)
        # Last five mixer values: 6,8,10,12,14 -> p50=10, p95=13.6
        self.assertEqual(snap['mixer_process_ms']['last'], 14.0)
        self.assertAlmostEqual(snap['mixer_process_ms']['p50'], 10.0)
        self.assertAlmostEqual(snap['mixer_process_ms']['p95'], 13.6)
        self.assertEqual(snap['blocks'], 8)

    def test_default_ring_600_full_window(self):
        telemetry = LatencyTelemetry(enabled=True)
        for index in range(600):
            telemetry.record_block(index, float(index), now=0.0)
        snap = telemetry.snapshot()
        self.assertEqual(snap['block_process_ms']['last'], 599.0)
        self.assertAlmostEqual(snap['block_process_ms']['p50'], 299.5)
        self.assertAlmostEqual(snap['block_process_ms']['p95'],
                               (599 * 0.95))

    def test_zero_samples_returns_none_percentiles(self):
        snap = LatencyTelemetry(enabled=True).snapshot()
        self.assertEqual(snap['block_process_ms'],
                         {'last': None, 'p50': None, 'p95': None})
        self.assertEqual(snap['mixer_process_ms'],
                         {'last': None, 'p50': None, 'p95': None})
        self.assertEqual(snap['due_latency_samples'],
                         {'last': None, 'p50': None, 'p95': None})
        self.assertEqual(snap['iso_queue_age_ms'],
                         {'p50': None, 'p95': None, 'max': None})


class LatencyTelemetryDriftTests(unittest.TestCase):
    def test_ppm_zero_and_positive_error_over_60s_window(self):
        zero = LatencyTelemetry(enabled=True)
        zero.record_block(0, 1.0, now=0.0)
        self.assertIsNone(zero.snapshot()['host_sample_clock_ppm_60s'])
        zero.record_block(48000 * 30, 1.0, now=30.0)
        self.assertIsNone(zero.snapshot()['host_sample_clock_ppm_60s'])
        zero.record_block(48000 * 60, 1.0, now=60.0)
        self.assertAlmostEqual(
            zero.snapshot()['host_sample_clock_ppm_60s'], 0.0)

        drift = LatencyTelemetry(enabled=True)
        drift.record_block(0, 1.0, now=0.0)
        # 60.006 s of samples in 60 s of monotonic time => +100 ppm.
        drift.record_block(int(48000 * 60.006), 1.0, now=60.0)
        self.assertAlmostEqual(
            drift.snapshot()['host_sample_clock_ppm_60s'], 100.0, places=6)

    def test_window_resets_after_60s_and_restart_clears(self):
        telemetry = LatencyTelemetry(enabled=True)
        telemetry.record_block(0, 1.0, now=0.0)
        telemetry.record_block(int(48000 * 60.006), 1.0, now=60.0)
        self.assertAlmostEqual(
            telemetry.snapshot()['host_sample_clock_ppm_60s'], 100.0,
            places=6)
        # Second window is exact (0 ppm): the first window must not bleed in.
        first_pos = int(48000 * 60.006)
        telemetry.record_block(first_pos + 48000 * 60, 1.0, now=120.0)
        self.assertAlmostEqual(
            telemetry.snapshot()['host_sample_clock_ppm_60s'], 0.0,
            places=6)
        # Explicit restart clears the reported value and restarts baseline.
        telemetry.reset_clock_window()
        self.assertIsNone(telemetry.snapshot()['host_sample_clock_ppm_60s'])
        start = first_pos + 48000 * 60
        telemetry.record_block(start, 1.0, now=200.0)
        telemetry.record_block(start + 48000 * 60, 1.0, now=260.0)
        self.assertAlmostEqual(
            telemetry.snapshot()['host_sample_clock_ppm_60s'], 0.0,
            places=6)

    def test_backward_time_or_sample_position_resets_window(self):
        telemetry = LatencyTelemetry(enabled=True)
        telemetry.record_block(0, 1.0, now=10.0)
        telemetry.record_block(48000 * 60, 1.0, now=70.0)
        self.assertEqual(
            telemetry.snapshot()['host_sample_clock_ppm_60s'], 0.0)
        telemetry.record_block(100, 1.0, now=70.01)
        self.assertIsNone(telemetry.snapshot()['host_sample_clock_ppm_60s'])
        telemetry.record_block(200, 1.0, now=69.0)
        self.assertIsNone(telemetry.snapshot()['host_sample_clock_ppm_60s'])

    def test_record_drift_public_method(self):
        telemetry = LatencyTelemetry(enabled=True)
        telemetry.record_drift(0, now=0.0)
        telemetry.record_drift(int(48000 * 60.006), now=60.0)
        self.assertAlmostEqual(
            telemetry.snapshot()['host_sample_clock_ppm_60s'], 100.0,
            places=6)


class LatencyTelemetryLifecycleTests(unittest.TestCase):
    def test_reset_clears_everything(self):
        telemetry = LatencyTelemetry(enabled=True)
        telemetry.record_block(
            480, 1.0, deadline_late_ms=1.0, mixer_ms=0.4,
            write_ms=0.2, cue_drain_ms=0.1, stale=2,
            dropped_events=3, inbox_due_rejected=4, now=0.0)
        telemetry.record_due(5)
        telemetry.record_monitor(True, 7)
        telemetry.record_iso_queue(3, age_ms=1.0)
        telemetry.record_bt(3, 'full')
        telemetry.reset()
        self.assertEqual(telemetry.snapshot(), default_snapshot(True))
        self.assertEqual(telemetry._block_process_ring.count(0.0),
                         telemetry.ring_size)

    def test_snapshot_is_deep_copy(self):
        telemetry = LatencyTelemetry(enabled=True)
        telemetry.record_block(480, 1.0, mixer_ms=0.5, now=0.0)
        telemetry.record_iso_queue(1, age_ms=2.0)
        telemetry.record_bt(2, 'full')
        first = telemetry.snapshot()
        first['blocks'] = 999
        first['block_deadline_late']['max_ms'] = 99.0
        first['block_process_ms']['p50'] = 99.0
        first['iso_queue_age_ms']['max'] = 99.0
        second = telemetry.snapshot()
        self.assertEqual(second['blocks'], 1)
        self.assertEqual(second['block_deadline_late']['max_ms'], 0.0)
        self.assertAlmostEqual(second['block_process_ms']['p50'], 1.0)
        self.assertEqual(second['iso_queue_age_ms']['max'], 2.0)
        self.assertIsNot(first, second)
        self.assertIsNot(first['block_process_ms'],
                         second['block_process_ms'])


class LatencyTelemetryBudgetTests(unittest.TestCase):
    def test_ring_memory_under_64kib(self):
        telemetry = LatencyTelemetry(enabled=True)
        telemetry.record_block(480, 1.0, now=0.0)
        rings = (
            telemetry._block_process_ring,
            telemetry._mixer_ring,
            telemetry._due_ring,
            telemetry._iso_age_ring,
        )
        for ring in rings:
            self.assertIsNotNone(ring)
            self.assertEqual(len(ring), 600)
        total = sum(sys.getsizeof(ring) for ring in rings)
        self.assertLessEqual(total, 64 * 1024)

    def test_enabled_per_block_p95_overhead_is_low(self):
        telemetry = LatencyTelemetry(enabled=True)
        # Warm up lazy allocation and imports.
        telemetry.record_block(0, 1.0, mixer_ms=0.2, write_ms=0.1,
                               cue_drain_ms=0.05, now=0.0)
        samples = []
        for index in range(1, 2001):
            start = time.perf_counter_ns()
            telemetry.record_block(
                index * 480, 1.25, deadline_late_ms=0.0, mixer_ms=0.25,
                write_ms=0.15, cue_drain_ms=0.05, stale=0,
                dropped_events=0, inbox_due_rejected=0, now=index * 0.01)
            samples.append((time.perf_counter_ns() - start) / 1e6)
        ordered = sorted(samples)
        p95 = ordered[int(math.ceil(0.95 * len(ordered))) - 1]
        self.assertLessEqual(p95, 0.5)
        self.assertTrue(math.isfinite(p95))


if __name__ == '__main__':
    unittest.main()
