"""Unit tests for the public BtStreamPipeline interface (ADR-0005)."""
from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import hidproto  # noqa: E402
from ds5.bridge import BridgeBackend  # noqa: E402
from ds5.btstream import (  # noqa: E402
    STREAM_MODE_FULL,
    STREAM_MODE_HAPTICS,
    STREAM_MODE_IDLE,
    STREAM_PERIOD,
    BtStreamPipeline,
    StreamWriteResult,
)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = float(now)
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, delay):
        delay = float(delay)
        self.sleeps.append(delay)
        self.now += delay


class FakeWriter:
    def __init__(self):
        self.writes = []

    def write_report(self, data):
        raw = bytes(data)
        self.writes.append(raw)
        return len(raw)

    def read_report(self, size=78, timeout_ms=50):
        return None


class FakeReservoir:
    def __init__(self, factory=None):
        self.factory = factory or (
            lambda idx: [b'\x40' + bytes((idx & 0xFF,)) + bytes(198)])
        self.feed_calls = 0
        self.reset_calls = 0
        self.close_calls = 0

    def feed(self, left, right):
        idx = self.feed_calls
        self.feed_calls += 1
        return list(self.factory(idx))

    def reset(self):
        self.reset_calls += 1

    def close(self):
        self.close_calls += 1


class FakeDownsampler:
    def __init__(self, factory=None):
        self.factory = factory or (
            lambda idx: [b'\x80' + bytes((idx & 0xFF,)) + bytes(62)])
        self.feed_calls = 0
        self.reset_calls = 0
        self.close_calls = 0

    def feed(self, left, right):
        idx = self.feed_calls
        self.feed_calls += 1
        return list(self.factory(idx))

    def reset(self):
        self.reset_calls += 1

    def close(self):
        self.close_calls += 1


def frames(speaker=0, haptic=0, count=4):
    arr = np.zeros((count, 4), dtype=np.int16)
    if speaker:
        arr[:, 0] = speaker
        arr[:, 1] = speaker
    if haptic:
        arr[:, 2] = haptic
        arr[:, 3] = haptic
    return arr.tobytes()


class BtStreamPipelineTests(unittest.TestCase):
    def test_observe_block_silence_gate_and_mode_transitions(self):
        reservoir = FakeReservoir()
        downsampler = FakeDownsampler()
        pipeline = BtStreamPipeline(
            reservoir=reservoir, downsampler=downsampler)

        pipeline.observe_block(frames(), 1.0, 1000.0)
        state = pipeline.snapshot()
        self.assertTrue(state['activity_started'])
        self.assertEqual(state['mode'], STREAM_MODE_FULL)
        self.assertEqual(state['generation'], 1)
        self.assertEqual(state['audio_active_until'], 0.0)
        self.assertEqual(state['speaker_active_until'], 0.0)
        self.assertEqual(len(state['opus_pending']), 1)
        self.assertEqual(len(state['haptic_pending']), 1)
        self.assertEqual((reservoir.feed_calls, downsampler.feed_calls), (1, 1))

        # Next silent block expires immediately -> IDLE and codec reset.
        pipeline.observe_block(frames(), 1.0, 1000.0)
        state = pipeline.snapshot()
        self.assertEqual(state['mode'], STREAM_MODE_IDLE)
        self.assertEqual(state['generation'], 2)
        self.assertEqual(state['stream_idle_transitions'], 1)
        self.assertEqual(state['opus_discarded'], 1)
        self.assertEqual(state['opus_pending'], [])
        self.assertEqual(state['haptic_pending'], [])
        self.assertEqual((reservoir.reset_calls, downsampler.reset_calls),
                         (1, 1))

        # 2 s speaker window expires while haptics keep audio active.
        pipeline.observe_block(frames(speaker=8000, haptic=4000), 1.0, 2000.0)
        self.assertEqual(pipeline.metrics()['mode'], STREAM_MODE_FULL)
        pipeline.observe_block(frames(haptic=4000), 1.0, 2002.1)
        state = pipeline.snapshot()
        self.assertEqual(state['mode'], STREAM_MODE_HAPTICS)
        self.assertEqual(reservoir.feed_calls, 2)
        self.assertEqual(downsampler.feed_calls, 3)

        # Speaker signal restores FULL and both codecs are fed.
        pipeline.observe_block(frames(speaker=8000, haptic=4000), 1.0, 2002.2)
        state = pipeline.snapshot()
        self.assertEqual(state['mode'], STREAM_MODE_FULL)
        self.assertEqual(reservoir.feed_calls, 3)
        self.assertEqual(downsampler.feed_calls, 4)

    def test_reserve_prepare_render_and_haptics_fallback_flow(self):
        reservoir = FakeReservoir()
        downsampler = FakeDownsampler()
        pipeline = BtStreamPipeline(
            reservoir=reservoir, downsampler=downsampler)
        haptic = bytes((i * 7 + 3) & 0xFF for i in range(64))
        common = bytes((i + 5) & 0xFF for i in range(47))
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_HAPTICS, generation=1,
            audio_seq=10, haptic_pending=[haptic])

        ticket = pipeline.reserve()
        self.assertIsNotNone(ticket)
        plan = pipeline.prepare_write(ticket, common47=common, mic=False)
        self.assertEqual(plan.kind, 'haptics_only')
        self.assertEqual(plan.common47, common)
        report, plan = pipeline.render(plan, seq=3)
        self.assertEqual(len(report), hidproto.BT_HAPTICS_ONLY_SIZE)
        self.assertEqual(plan.audio_seq, 10)
        self.assertEqual(pipeline.metrics()['audio_seq'], 11)
        self.assertEqual(report[7], 10)

        fallback = pipeline.on_write_failure(
            plan, StreamWriteResult(status='short',
                                    detail='short hidraw write 141/142'),
            now=1000.0)
        self.assertIsNotNone(fallback)
        state = pipeline.snapshot()
        self.assertEqual(state['mode'], STREAM_MODE_FULL)
        self.assertEqual(state['generation'], 2)
        self.assertFalse(state['haptics_only_available'])
        self.assertEqual(state['haptics_only_write_errors'], 1)
        self.assertEqual(state['haptics_only_last_failure_at'], 1000.0)
        self.assertEqual(state['haptics_only_retry_at'], 1005.0)
        self.assertEqual(state['haptics_only_backoff'], 10.0)
        self.assertEqual(state['haptics_only_last_error'],
                         'short: short hidraw write 141/142')
        self.assertEqual(fallback.kind, 'full')
        self.assertIsNone(fallback.opus)
        self.assertEqual(fallback.haptic, haptic)
        self.assertEqual(fallback.common47, common)
        self.assertFalse(fallback.mic)
        self.assertEqual(fallback.audio_seq, 10)

        fallback_report, fallback = pipeline.render(fallback, seq=3)
        self.assertEqual(len(fallback_report), hidproto.BT_STREAM_SIZE)
        self.assertEqual(fallback.audio_seq, 10)
        self.assertEqual(pipeline.metrics()['audio_seq'], 11)
        self.assertEqual(
            bytes(fallback_report),
            bytes(hidproto.stream_report(
                common47=common, haptics64=haptic, opus200=None,
                seq=3, mic=False, audio_seq=10)))
        pipeline.record_send(fallback, now=1000.5)
        metrics = pipeline.metrics()
        self.assertEqual(metrics['haptic_count'], 1)
        self.assertEqual(metrics['opus_count'], 0)
        self.assertEqual(metrics['stream_packets_full'], 1)
        self.assertEqual(metrics['stream_packets_haptics_only'], 0)
        self.assertEqual(metrics['haptics_only_recoveries'], 0)

    def test_prepare_write_uses_stored_mode_not_now_windows(self):
        pipeline = BtStreamPipeline(
            reservoir=FakeReservoir(), downsampler=FakeDownsampler())
        # Windows are long expired according to now, but prepare_write must
        # only compare stored mode/generation (ADR-0005).
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL, generation=1,
            audio_active_until=0.0, speaker_active_until=0.0,
            opus_pending=[b'\x40' * 200],
            haptic_pending=[b'\x80' * 64])
        ticket = pipeline.reserve()
        plan = pipeline.prepare_write(ticket, common47=bytes(47), mic=False)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.kind, 'full')
        self.assertIsNotNone(plan.opus)
        self.assertIsNotNone(plan.haptic)

        # A stale FULL ticket converted to HAPTICS during the wait keeps the
        # haptic and discards the opus packet.
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL, generation=1,
            opus_pending=[b'\x40' * 200],
            haptic_pending=[b'\x80' * 64])
        ticket = pipeline.reserve()
        pipeline.restore(mode=STREAM_MODE_HAPTICS, generation=2)
        plan = pipeline.prepare_write(ticket, common47=bytes(47), mic=False)
        self.assertEqual(plan.kind, 'haptics_only')
        self.assertIsNone(plan.opus)
        self.assertEqual(plan.haptic, b'\x80' * 64)
        self.assertEqual(pipeline.metrics()['opus_discarded'], 1)

        # A stale ticket whose stored mode became IDLE is dropped without
        # allocating a report and without opus_discarded accounting.
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL, generation=5,
            opus_pending=[b'\x40' * 200],
            haptic_pending=[b'\x80' * 64],
            opus_discarded=1)
        ticket = pipeline.reserve()
        pipeline.restore(mode=STREAM_MODE_IDLE, generation=6)
        self.assertIsNone(
            pipeline.prepare_write(ticket, common47=bytes(47), mic=False))
        self.assertEqual(pipeline.metrics()['opus_discarded'], 1)

    def test_reserve_haptics_only_discards_opus_and_queues_are_bounded(self):
        pipeline = BtStreamPipeline(
            reservoir=FakeReservoir(),
            downsampler=FakeDownsampler(
                lambda idx: [b'h' + bytes((j,)) + bytes(62)
                             for j in range(5)]))
        pipeline.observe_block(frames(speaker=8000, haptic=4000), 1.0, 1000.0)
        metrics = pipeline.metrics()
        limit = pipeline.MAX_PENDING_PACKETS
        self.assertEqual(limit, 3)
        self.assertEqual(metrics['haptic_pending_len'], limit)
        self.assertEqual(metrics['haptic_drops'], 2)

        pipeline.restore(
            mode=STREAM_MODE_HAPTICS, generation=2,
            opus_pending=[b'o', b'p'], haptic_pending=[])
        self.assertIsNone(pipeline.reserve())
        self.assertEqual(pipeline.metrics()['opus_discarded'], 2)
        self.assertEqual(pipeline.metrics()['opus_pending_len'], 0)

    def test_snapshot_restore_and_metric_recording_roundtrip(self):
        pipeline = BtStreamPipeline(
            reservoir=FakeReservoir(), downsampler=FakeDownsampler())
        pipeline.restore(
            mode=STREAM_MODE_HAPTICS, generation=4, audio_seq=255,
            activity_started=True, haptics_only_available=False,
            audio_active_until=10.5, speaker_active_until=9.5,
            opus_pending=[b'o'], haptic_pending=[b'h'])
        snapshot = pipeline.snapshot()
        self.assertEqual(snapshot['opus_pending'], [b'o'])
        snapshot['opus_pending'].append(b'mutation')
        self.assertEqual(pipeline.snapshot()['opus_pending'], [b'o'])

        pipeline.record_iso_out_drop()
        pipeline.record_iso_out_error()
        pipeline.record_bt_write_error()
        pipeline.record_stream_error()
        metrics = pipeline.metrics()
        self.assertEqual(metrics['iso_out_drops'], 1)
        self.assertEqual(metrics['iso_out_errors'], 1)
        self.assertEqual(metrics['bt_write_errors'], 1)
        self.assertEqual(metrics['stream_errors'], 1)

        pipeline.clear()
        self.assertEqual(pipeline.snapshot()['opus_pending'], [])
        self.assertEqual(pipeline.snapshot()['haptic_pending'], [])
        with self.assertRaises(TypeError):
            pipeline.restore(unknown_field=1)
        with self.assertRaises(ValueError):
            pipeline.restore(mode='bogus')

    def test_restore_haptics_only_degrade_state_and_retry_roundtrip(self):
        pipeline = BtStreamPipeline(
            reservoir=FakeReservoir(), downsampler=FakeDownsampler())
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_IDLE, generation=2,
            haptics_only_available=False, haptics_only_backoff=10.0,
            haptics_only_retry_at=1005.0,
            haptics_only_last_failure_at=1000.0,
            haptics_only_recovered_at=900.0,
            haptics_only_last_error='error: probe',
            haptics_only_recoveries=1, haptics_only_retries=2)
        clone = BtStreamPipeline(
            reservoir=FakeReservoir(), downsampler=FakeDownsampler())
        clone.restore(pipeline.snapshot())
        self.assertEqual(clone.metrics(), pipeline.metrics())

        # Restoring available=True without explicit retry fields clears the
        # stale deadline and resets the backoff.
        clone.restore(haptics_only_available=True)
        metrics = clone.metrics()
        self.assertTrue(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_retry_at'], 0.0)
        self.assertEqual(metrics['haptics_only_backoff'], 5.0)

        # Legacy degraded snapshots without retry fields still schedule a
        # retry deadline instead of staying degraded forever.
        legacy = BtStreamPipeline(
            reservoir=FakeReservoir(), downsampler=FakeDownsampler())
        legacy.restore(
            activity_started=True, mode=STREAM_MODE_IDLE, generation=1,
            haptics_only_available=False)
        metrics = legacy.metrics()
        self.assertFalse(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_retry_at'], 5.0)
        legacy.observe_block(frames(), 1.0, 4.9)
        self.assertFalse(legacy.metrics()['haptics_only_available'])
        legacy.observe_block(frames(), 1.0, 5.0)
        metrics = legacy.metrics()
        self.assertTrue(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_retries'], 1)
        self.assertEqual(metrics['haptics_only_retry_at'], 0.0)

    def test_explicit_read_only_mode_seam_tracks_transitions(self):
        pipeline = BtStreamPipeline(
            reservoir=FakeReservoir(), downsampler=FakeDownsampler())
        self.assertEqual(pipeline.mode, STREAM_MODE_IDLE)
        self.assertEqual(pipeline.mode_snapshot(), STREAM_MODE_IDLE)

        before = pipeline.snapshot()
        self.assertEqual(pipeline.mode_snapshot(), STREAM_MODE_IDLE)
        self.assertEqual(pipeline.mode, STREAM_MODE_IDLE)
        self.assertEqual(pipeline.snapshot(), before)

        # First observed block enters FULL (legacy first-block path).
        pipeline.observe_block(frames(speaker=8000, haptic=4000), 1.0, 1000.0)
        self.assertEqual(pipeline.mode, STREAM_MODE_FULL)
        self.assertEqual(pipeline.mode_snapshot(), STREAM_MODE_FULL)

        # Speaker window expires while haptics remain active -> HAPTICS.
        pipeline.observe_block(frames(haptic=4000), 1.0, 1002.1)
        self.assertEqual(pipeline.mode_snapshot(), STREAM_MODE_HAPTICS)

        # Silence expires audio activity -> IDLE.
        pipeline.observe_block(frames(), 1.0, 1002.5)
        self.assertEqual(pipeline.mode_snapshot(), STREAM_MODE_IDLE)

        # Restore updates the seam without touching queues/counters.
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL, generation=7,
            opus_pending=[b'o'], haptic_pending=[b'h'])
        snapshot = pipeline.snapshot()
        self.assertEqual(pipeline.mode, STREAM_MODE_FULL)
        self.assertEqual(pipeline.mode_snapshot(), STREAM_MODE_FULL)
        self.assertEqual(pipeline.snapshot(), snapshot)
        self.assertEqual(snapshot['generation'], 7)
        self.assertEqual(snapshot['opus_pending'], [b'o'])
        self.assertEqual(snapshot['haptic_pending'], [b'h'])

    def test_backend_debug_metrics_keeps_legacy_keys_from_pipeline(self):
        clock = FakeClock(1000.0)
        writer = FakeWriter()
        pipeline = BtStreamPipeline(
            reservoir=FakeReservoir(), downsampler=FakeDownsampler())
        backend = BridgeBackend(
            writer, clock=clock, sleep=clock.sleep, pipeline=pipeline)
        self.addCleanup(backend.close)
        backend.on_iso_out(frames(speaker=8000, haptic=4000))
        backend.stream_step(1000.0)
        metrics = backend.debug_metrics()
        self.assertEqual(set(metrics), {
            'stream_mode', 'packets_full', 'packets_haptics_only',
            'fallbacks', 'stream_idle_transitions', 'stream_errors',
            'write_errors', 'rx_bt', 'rx_usb_out', 'rx_errors',
            'hid_in_drops', 'iso_in_packets', 'mic_packets',
            'opus_discarded', 'haptics_only_available',
            'haptics_only_backoff', 'haptics_only_retry_at',
            'haptics_only_last_failure_at', 'haptics_only_recovered_at',
            'haptics_only_last_error', 'haptics_only_recoveries',
            'haptics_only_retries', 'feature_error', 'bt_write_error',
        })
        self.assertEqual(metrics['stream_mode'], STREAM_MODE_FULL)
        self.assertEqual(metrics['packets_full'], 1)
        self.assertEqual(metrics['packets_haptics_only'], 0)
        self.assertEqual(metrics['fallbacks'], 0)
        self.assertEqual(metrics['write_errors'], 0)
        self.assertTrue(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_backoff'], 5.0)
        self.assertEqual(metrics['haptics_only_retry_at'], 0.0)
        self.assertEqual(metrics['haptics_only_last_failure_at'], 0.0)
        self.assertEqual(metrics['haptics_only_recovered_at'], 0.0)
        self.assertEqual(metrics['haptics_only_last_error'], '')
        self.assertEqual(metrics['haptics_only_recoveries'], 0)
        self.assertEqual(metrics['haptics_only_retries'], 0)
        self.assertIsNone(metrics['bt_write_error'])
        pipeline_metrics = pipeline.metrics()
        self.assertEqual(pipeline_metrics['opus_count'], 1)
        self.assertEqual(pipeline_metrics['haptic_count'], 1)
        self.assertEqual(pipeline_metrics['stream_packets_full'], 1)

    def test_backend_driver_with_fake_clock_codecs_and_writer_matches_golden(self):
        clock = FakeClock(1000.0)
        writer = FakeWriter()
        pipeline = BtStreamPipeline(
            reservoir=FakeReservoir(), downsampler=FakeDownsampler())
        backend = BridgeBackend(
            writer, clock=clock, sleep=clock.sleep, pipeline=pipeline)
        self.addCleanup(backend.close)
        common = bytes(range(47))
        backend.common47[:] = common
        opus = bytes((i * 3) & 0xFF for i in range(200))
        haptic = bytes((i * 5 + 7) & 0xFF for i in range(64))
        haptic2 = bytes((i * 7) & 0xFF for i in range(64))
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL, generation=1,
            opus_pending=[opus], haptic_pending=[haptic])
        _next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        pipeline.restore(
            mode=STREAM_MODE_HAPTICS,
            generation=pipeline.metrics()['generation'] + 1)
        pipeline.enqueue_haptic(haptic2)
        clock.now = 1000.0 + STREAM_PERIOD
        _next_at, keep = backend.stream_step(1000.0 + STREAM_PERIOD)
        self.assertTrue(keep)
        full, haptics_only = writer.writes
        self.assertEqual(
            hashlib.sha256(full + haptics_only).hexdigest(),
            '12c4ecb5c41be38f070d3ea23049011fc6eb8437a5d5d7449c92761876181a08')
        self.assertEqual(len(full), 398)
        self.assertEqual(len(haptics_only), 142)


if __name__ == '__main__':
    unittest.main()
