"""Deterministic golden tests for the Bluetooth stream state machine.

These tests use an injected fake clock/sleep hook, fake BT writer, fake debug
recorder and scripted codecs (constructor-injected through
``BtStreamPipeline``), and drive ``BridgeBackend.stream_step`` / the public
pipeline interface without worker threads or real time.  They freeze the
wire/counter behavior across the BtStreamPipeline extraction (ADR-0005
steps 2-3), including the fixed #11/#12/#13 regression scenarios.
"""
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
from ds5.btmic import mic_control_report  # noqa: E402
from ds5.btstream import (  # noqa: E402
    STREAM_MODE_FULL,
    STREAM_MODE_HAPTICS,
    STREAM_MODE_IDLE,
    STREAM_PERIOD,
    BtStreamPipeline,
)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = float(now)
        self.sleeps = []
        self.on_sleep = None

    def __call__(self):
        return self.now

    def sleep(self, delay):
        delay = float(delay)
        self.sleeps.append(delay)
        if self.on_sleep is not None:
            self.on_sleep(delay)
        self.now += delay


class FakeBt:
    """Recording BT transport with optional scripted failure/short writes."""

    def __init__(self, events=None):
        self.writes = []
        self.attempts = []
        self.events = events if events is not None else []
        self.on_write = None
        self.fail_rule = None

    def write_report(self, data):
        raw = bytes(data)
        self.attempts.append(raw)
        self.events.append(('bt.write', raw))
        if self.on_write is not None:
            self.on_write(raw)
        if self.fail_rule is not None:
            outcome = self.fail_rule(raw)
            if outcome is not None:
                kind, value = outcome
                if kind == 'raise':
                    raise value
                if kind == 'short':
                    return value
        self.writes.append(raw)
        return len(raw)

    def read_report(self, size=78, timeout_ms=50):
        return None


class FakeDebug:
    def __init__(self, events=None):
        self.records = []
        self.errors = 0
        self.events = events if events is not None else []

    def record_output(self, data, source=None):
        raw = bytes(data)
        self.records.append((raw, source))
        self.events.append(('debug.output', raw, source))

    def record_output_error(self):
        self.errors += 1
        self.events.append(('debug.error',))


def _opus_payload(index):
    return b'\x40' + bytes((index & 0xFF,)) + bytes(198)


def _haptic_payload(index):
    return b'\x80' + bytes((index & 0xFF,)) + bytes(62)


class FakeReservoir:
    def __init__(self, factory=None):
        self.factory = factory or (lambda idx: [_opus_payload(idx)])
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
        self.factory = factory or (lambda idx: [_haptic_payload(idx)])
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


class StreamGoldenBase(unittest.TestCase):
    def make_backend(self, clock=None, events=None, reservoir=None,
                     downsampler=None, stream_builder=None,
                     haptics_only_builder=None):
        clock = clock or FakeClock()
        events = events if events is not None else []
        bt = FakeBt(events)
        debug = FakeDebug(events)
        reservoir = reservoir or FakeReservoir()
        downsampler = downsampler or FakeDownsampler()
        pipeline = BtStreamPipeline(
            reservoir=reservoir, downsampler=downsampler,
            stream_builder=stream_builder,
            haptics_only_builder=haptics_only_builder)
        backend = BridgeBackend(
            bt, clock=clock, sleep=clock.sleep, pipeline=pipeline)
        if not hasattr(self, '_stream_codecs'):
            self._stream_codecs = {}
        self._stream_codecs[id(backend)] = (reservoir, downsampler)
        backend.debug = debug
        self.addCleanup(backend.close)
        return backend, clock, bt, debug

    def codecs(self, backend):
        return self._stream_codecs[id(backend)]

    def state(self, backend):
        return backend.pipeline.snapshot()

    def metrics(self, backend):
        return backend.pipeline.metrics()


class StreamModeGoldenTests(StreamGoldenBase):
    def test_silent_first_block_enters_full_and_feeds_codecs(self):
        backend, _clock, _bt, _debug = self.make_backend()
        reservoir, downsampler = self.codecs(backend)
        backend.on_iso_out(frames())
        state = self.state(backend)
        self.assertTrue(state['activity_started'])
        self.assertEqual(state['mode'], STREAM_MODE_FULL)
        self.assertEqual(state['generation'], 1)
        self.assertEqual(reservoir.feed_calls, 1)
        self.assertEqual(downsampler.feed_calls, 1)
        # Silent first block forces FULL without opening either signal window.
        self.assertEqual(state['audio_active_until'], 0.0)
        self.assertEqual(state['speaker_active_until'], 0.0)
        self.assertEqual(state['opus_pending'], [_opus_payload(0)])
        self.assertEqual(state['haptic_pending'], [_haptic_payload(0)])

        # The next silent block expires immediately and transitions to IDLE.
        backend.on_iso_out(frames())
        state = self.state(backend)
        self.assertEqual(state['mode'], STREAM_MODE_IDLE)
        self.assertEqual(state['stream_idle_transitions'], 1)
        self.assertEqual(state['generation'], 2)
        self.assertEqual(state['opus_discarded'], 1)
        self.assertEqual(reservoir.reset_calls, 1)
        self.assertEqual(downsampler.reset_calls, 1)
        self.assertEqual(reservoir.feed_calls, 1)
        self.assertEqual(downsampler.feed_calls, 1)
        self.assertEqual(state['opus_pending'], [])
        self.assertEqual(state['haptic_pending'], [])

    def test_empty_first_frame_does_not_start_or_consume_sequence(self):
        backend, _clock, bt, debug = self.make_backend()
        reservoir, downsampler = self.codecs(backend)
        backend.on_iso_out(b'')
        backend.on_iso_out(b'\x00\x00')
        backend.on_iso_out(np.zeros((0, 4), dtype=np.int16).tobytes())
        state = self.state(backend)
        self.assertFalse(state['activity_started'])
        self.assertEqual(state['mode'], STREAM_MODE_IDLE)
        self.assertEqual(state['generation'], 0)
        self.assertEqual(reservoir.feed_calls, 0)
        self.assertEqual(downsampler.feed_calls, 0)
        self.assertEqual(backend.seq, 0)
        self.assertEqual(state['audio_seq'], 0)
        self.assertEqual(bt.attempts, [])
        self.assertEqual(debug.records, [])

    def test_window_expiry_full_to_idle_clears_queues_and_resets_codecs(self):
        backend, clock, _bt, _debug = self.make_backend()
        reservoir, downsampler = self.codecs(backend)
        clock.now = 1000.0
        backend.on_iso_out(frames(speaker=8000, haptic=4000))
        state = self.state(backend)
        self.assertEqual(state['mode'], STREAM_MODE_FULL)
        self.assertAlmostEqual(state['audio_active_until'], 1000.3)
        self.assertAlmostEqual(state['speaker_active_until'], 1002.0)
        self.assertEqual(len(state['opus_pending']), 1)
        self.assertEqual(len(state['haptic_pending']), 1)

        # Just past the 300 ms audio window while both peaks are silent.
        clock.now = 1000.301
        backend.on_iso_out(frames())
        state = self.state(backend)
        self.assertEqual(state['mode'], STREAM_MODE_IDLE)
        self.assertEqual(state['stream_idle_transitions'], 1)
        self.assertEqual(state['generation'], 2)
        self.assertEqual(state['opus_discarded'], 1)
        self.assertEqual(reservoir.reset_calls, 1)
        self.assertEqual(downsampler.reset_calls, 1)
        self.assertEqual(reservoir.feed_calls, 1)
        self.assertEqual(downsampler.feed_calls, 1)
        self.assertEqual(state['opus_pending'], [])
        self.assertEqual(state['haptic_pending'], [])

        # Additional silent blocks stay IDLE without resetting repeatedly.
        clock.now = 1001.0
        backend.on_iso_out(frames())
        state = self.state(backend)
        self.assertEqual(state['mode'], STREAM_MODE_IDLE)
        self.assertEqual(state['stream_idle_transitions'], 1)
        self.assertEqual(reservoir.reset_calls, 1)
        self.assertEqual(downsampler.reset_calls, 1)

    def test_full_haptics_full_pending_policy_and_codec_feed(self):
        backend, clock, _bt, _debug = self.make_backend()
        reservoir, downsampler = self.codecs(backend)
        clock.now = 1000.0
        backend.on_iso_out(frames(speaker=8000, haptic=4000))
        state = self.state(backend)
        self.assertEqual(state['mode'], STREAM_MODE_FULL)
        self.assertEqual(state['generation'], 1)
        self.assertEqual(state['opus_pending'], [_opus_payload(0)])
        self.assertEqual(state['haptic_pending'], [_haptic_payload(0)])

        # Speaker window expires (2 s) while haptic keeps the audio window
        # alive -> HAPTICS.  opus_pending is discarded; haptic_pending remains.
        clock.now = 1002.1
        backend.on_iso_out(frames(haptic=4000))
        state = self.state(backend)
        self.assertEqual(state['mode'], STREAM_MODE_HAPTICS)
        self.assertEqual(state['generation'], 2)
        self.assertEqual(state['opus_discarded'], 1)
        self.assertEqual(reservoir.feed_calls, 1)
        self.assertEqual(reservoir.reset_calls, 1)
        self.assertEqual(downsampler.feed_calls, 2)
        self.assertEqual(state['opus_pending'], [])
        self.assertEqual(
            state['haptic_pending'],
            [_haptic_payload(0), _haptic_payload(1)])

        # Seed a stray Opus packet while in HAPTICS to characterize the
        # HAPTICS -> FULL discard branch.
        stale_opus = b'\x40\xff' + bytes(198)
        backend.pipeline.enqueue_opus(stale_opus)

        # Speaker signal returns -> FULL; stale Opus is discarded, pending
        # haptics survive, and both codecs are fed again.
        clock.now = 1002.2
        backend.on_iso_out(frames(speaker=8000, haptic=4000))
        state = self.state(backend)
        self.assertEqual(state['mode'], STREAM_MODE_FULL)
        self.assertEqual(state['generation'], 3)
        self.assertEqual(state['opus_discarded'], 2)
        self.assertEqual(reservoir.feed_calls, 2)
        self.assertEqual(reservoir.reset_calls, 2)
        self.assertEqual(downsampler.feed_calls, 3)
        self.assertEqual(state['opus_pending'], [_opus_payload(1)])
        self.assertEqual(
            state['haptic_pending'],
            [_haptic_payload(0), _haptic_payload(1), _haptic_payload(2)])

    def test_pending_queues_drop_oldest_and_count_drops(self):
        backend, clock, _bt, _debug = self.make_backend(
            reservoir=FakeReservoir(
                lambda idx: [_opus_payload(idx * 10 + j)
                             for j in range(5)]),
            downsampler=FakeDownsampler(
                lambda idx: [_haptic_payload(idx * 10 + j)
                             for j in range(5)]))
        backend.on_iso_out(frames(speaker=8000, haptic=4000))
        limit = BtStreamPipeline.MAX_PENDING_PACKETS
        state = self.state(backend)
        self.assertEqual(limit, 3)
        self.assertEqual(state['opus_drops'], 2)
        self.assertEqual(state['haptic_drops'], 2)
        self.assertEqual(
            state['opus_pending'],
            [_opus_payload(j) for j in range(5 - limit, 5)])
        self.assertEqual(
            state['haptic_pending'],
            [_haptic_payload(j) for j in range(5 - limit, 5)])


class StreamSendGoldenTests(StreamGoldenBase):
    def test_haptics_only_0x32_layout_latency_mic_and_sequence(self):
        backend, clock, bt, debug = self.make_backend()
        clock.now = 1000.0
        haptic = bytes((i * 7 + 3) & 0xFF for i in range(64))
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_HAPTICS,
            generation=1, haptic_pending=[haptic])
        backend.seq = 0
        backend.pipeline.restore(audio_seq=0)

        next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        self.assertAlmostEqual(next_at, 1000.0 + STREAM_PERIOD)
        self.assertEqual(len(bt.writes), 1)
        rep = bt.writes[0]
        self.assertEqual(bytes(rep), bytes(hidproto.haptics_only_report(
            haptic, latency=hidproto.STREAM_DEFAULT_LATENCY,
            audio_seq=0, seq=0, mic=False)))
        self.assertEqual(len(rep), 142)
        self.assertEqual(rep[0], 0x32)
        self.assertEqual(rep[1], 0x00)
        self.assertEqual(rep[2:4], b'\x91\x04')
        self.assertEqual(rep[4], 0x66)
        self.assertEqual(rep[5:7], b'\x20\x20')
        self.assertEqual(rep[7], 0)
        self.assertEqual(rep[8:10], b'\x92\x40')
        self.assertEqual(rep[10:74], haptic)
        self.assertEqual(rep[74:138], bytes(64))
        self.assertEqual(rep[138:142],
                         hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, rep))
        metrics = self.metrics(backend)
        self.assertEqual(backend.seq, 1)
        self.assertEqual(metrics['audio_seq'], 1)
        self.assertEqual(metrics['haptic_count'], 1)
        self.assertEqual(metrics['opus_count'], 0)
        self.assertEqual(metrics['stream_packets_haptics_only'], 1)
        self.assertEqual(metrics['stream_packets_full'], 0)
        self.assertEqual(debug.records,
                         [(bytes(rep), 'bridge-bt')])
        self.assertEqual(debug.errors, 0)

        # Next packet carries mic flag and advances both sequences.
        with backend.lock:
            backend.mic_enabled = True
        backend.pipeline.enqueue_haptic(_haptic_payload(4))
        next_at2, keep2 = backend.stream_step(next_at)
        self.assertTrue(keep2)
        self.assertAlmostEqual(clock.sleeps[0], STREAM_PERIOD)
        rep2 = bt.writes[1]
        self.assertEqual((rep2[1], rep2[4], rep2[7]), (0x10, 0x67, 1))
        self.assertEqual(rep2[10:74], _haptic_payload(4))
        self.assertAlmostEqual(
            next_at2, next_at + STREAM_PERIOD)
        self.assertEqual(backend.seq, 2)
        self.assertEqual(self.metrics(backend)['audio_seq'], 2)

    def test_full_0x36_layout_wrap_mic_latency_and_common(self):
        backend, clock, bt, debug = self.make_backend()
        clock.now = 50.0
        common = bytes((i + 11) & 0xFF for i in range(47))
        backend.common47[:] = common
        backend.mic_enabled = True
        haptic = bytes((i * 5 + 7) & 0xFF for i in range(64))
        opus = bytes((i * 3) & 0xFF for i in range(200))
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL,
            generation=1, audio_seq=255,
            opus_pending=[opus], haptic_pending=[haptic])
        backend.seq = 15

        next_at, keep = backend.stream_step(50.005)
        self.assertTrue(keep)
        self.assertEqual(len(clock.sleeps), 1)
        self.assertAlmostEqual(clock.sleeps[0], 0.005)
        self.assertAlmostEqual(next_at, 50.005 + STREAM_PERIOD)
        self.assertEqual(len(bt.writes), 1)
        rep = bt.writes[0]
        self.assertEqual(bytes(rep), bytes(hidproto.stream_report(
            common47=common, latency=hidproto.STREAM_DEFAULT_LATENCY,
            audio_seq=255, haptics64=haptic, opus200=opus,
            seq=15, mic=True)))
        self.assertEqual(len(rep), 398)
        self.assertEqual(rep[0], 0x36)
        self.assertEqual(rep[1], 0xF0)
        self.assertEqual(rep[2:5], b'\x91\x07\xff')
        self.assertEqual(rep[5:9], b'\x40\x40\x40\x40')
        self.assertEqual(rep[9], 0x20)
        self.assertEqual(rep[10], 255)
        self.assertEqual(rep[11:14], b'\x90\x3f' + common[:1])
        self.assertEqual(rep[13:60], common)
        self.assertEqual(rep[60:76], bytes(16))
        self.assertEqual(rep[76:78], b'\x92\x40')
        self.assertEqual(rep[78:142], haptic)
        self.assertEqual(rep[142:144], b'\x93\xc8')
        self.assertEqual(rep[144:344], opus)
        self.assertEqual(rep[344:394], bytes(50))
        self.assertEqual(rep[394:398],
                         hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, rep))
        metrics = self.metrics(backend)
        self.assertEqual(backend.seq, 0)
        self.assertEqual(metrics['audio_seq'], 0)
        self.assertEqual(metrics['opus_count'], 1)
        self.assertEqual(metrics['haptic_count'], 1)
        self.assertEqual(metrics['stream_packets_full'], 1)
        self.assertEqual(metrics['stream_packets_haptics_only'], 0)
        self.assertEqual(debug.records, [(bytes(rep), 'bridge-bt')])

        # Next full packet wraps both seq and audio_seq back to 0.
        backend.pipeline.enqueue_opus(_opus_payload(1))
        backend.pipeline.enqueue_haptic(_haptic_payload(1))
        next_at2, keep2 = backend.stream_step(next_at)
        self.assertTrue(keep2)
        rep2 = bt.writes[1]
        self.assertEqual((rep2[1], rep2[10]), (0x00, 0))
        self.assertEqual(rep2[78:142], _haptic_payload(1))
        self.assertEqual(rep2[144:344], _opus_payload(1))
        self.assertEqual((backend.seq, self.metrics(backend)['audio_seq']),
                         (1, 1))
        self.assertAlmostEqual(
            next_at2, 50.005 + 2 * STREAM_PERIOD)
        self.assertEqual(len(clock.sleeps), 2)
        self.assertAlmostEqual(clock.sleeps[1], STREAM_PERIOD)
        metrics = self.metrics(backend)
        self.assertEqual(metrics['opus_count'], 2)
        self.assertEqual(metrics['haptic_count'], 2)
        self.assertEqual(metrics['stream_packets_full'], 2)

    def test_mic_control_interleaves_before_stream_at_write_point(self):
        backend, clock, bt, debug = self.make_backend()
        clock.now = 100.0
        backend.seq = 0
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL,
            generation=1, audio_seq=0,
            opus_pending=[_opus_payload(1)],
            haptic_pending=[_haptic_payload(1)])
        fired = []

        def on_sleep(delay):
            if not fired:
                fired.append(delay)
                # Simulates a control write arriving while the stream loop
                # is sleeping before its serialized write point.
                backend.set_mic(True)

        clock.on_sleep = on_sleep
        next_at, keep = backend.stream_step(100.010)
        self.assertTrue(keep)
        self.assertEqual(len(bt.attempts), 3)
        self.assertEqual([raw[1] >> 4 for raw in bt.attempts], [0, 1, 2])
        control, unmute, stream = bt.attempts
        self.assertEqual(control, bytes(mic_control_report(0, True)))
        self.assertEqual((len(control), control[0], control[3], control[4]),
                         (142, 0x32, 0x01, 0x03))
        self.assertEqual(len(unmute), 78)
        self.assertEqual((unmute[0], unmute[1], unmute[4]),
                         (0x31, 0x10, 0x03))
        self.assertEqual(bytes(unmute), bytes(hidproto.bt_output(
            1, valid_flag1=(hidproto.VALID_FLAG1_MIC_MUTE_LED
                            | hidproto.VALID_FLAG1_POWER_SAVE_CONTROL),
            mute_button_led=0, power_save_control=0)))
        self.assertEqual(len(stream), 398)
        self.assertEqual((stream[0], stream[1], stream[4], stream[10]),
                         (0x36, 0x20, 0xFF, 0))
        self.assertEqual(stream[13:60], bytes(47))
        self.assertEqual(stream[78:142], _haptic_payload(1))
        self.assertEqual(stream[144:344], _opus_payload(1))
        self.assertTrue(backend.mic_enabled)
        metrics = self.metrics(backend)
        self.assertEqual(backend.seq, 3)
        self.assertEqual(metrics['audio_seq'], 1)
        self.assertEqual(metrics['stream_packets_full'], 1)
        self.assertEqual([source for _raw, source in debug.records],
                         ['bridge-bt', 'bridge-bt', 'bridge-bt'])
        self.assertEqual([raw for raw, _source in debug.records],
                         bt.writes)
        self.assertEqual(debug.errors, 0)
        self.assertAlmostEqual(next_at, 100.010 + STREAM_PERIOD)

    def test_common47_update_interleaves_before_stream_at_write_point(self):
        backend, clock, bt, debug = self.make_backend()
        clock.now = 200.0
        common = bytes(range(47))
        usb_out = bytearray(63)
        usb_out[0] = hidproto.USB_OUTPUT_ID
        usb_out[1:48] = common
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL,
            generation=1, opus_pending=[_opus_payload(2)],
            haptic_pending=[_haptic_payload(2)])
        fired = []

        def on_sleep(delay):
            if not fired:
                fired.append(delay)
                backend.on_hid_out(bytes(usb_out))

        clock.on_sleep = on_sleep
        next_at, keep = backend.stream_step(200.005)
        self.assertTrue(keep)
        self.assertEqual(len(bt.attempts), 2)
        out31, stream = bt.attempts
        self.assertEqual(len(out31), 78)
        self.assertEqual(out31[0], 0x31)
        self.assertEqual(out31[1] >> 4, 0)
        self.assertEqual(out31[3:50], common)
        self.assertEqual(bytes(out31[74:78]),
                         hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, out31))
        self.assertEqual(len(stream), 398)
        self.assertEqual(stream[1] >> 4, 1)
        self.assertEqual(stream[13:60], common)
        self.assertEqual(backend.rx_usb_out, 1)
        metrics = self.metrics(backend)
        self.assertEqual(backend.seq, 2)
        self.assertEqual(metrics['audio_seq'], 1)
        self.assertEqual(metrics['stream_packets_full'], 1)
        self.assertEqual([raw for raw, _source in debug.records],
                         bt.writes)
        self.assertEqual([source for _raw, source in debug.records],
                         ['bridge-bt', 'bridge-bt'])
        self.assertAlmostEqual(next_at, 200.005 + STREAM_PERIOD)

    def test_empty_queue_and_idle_step_do_not_consume_sequence(self):
        backend, clock, bt, debug = self.make_backend()
        clock.now = 100.0
        backend.seq = 5
        backend.pipeline.restore(
            audio_seq=7, mode=STREAM_MODE_FULL, generation=1)

        next_at, keep = backend.stream_step(100.0)
        self.assertTrue(keep)
        self.assertAlmostEqual(next_at, 100.001)
        self.assertEqual(clock.sleeps, [0.001])
        self.assertEqual(bt.attempts, [])
        self.assertEqual(debug.records, [])
        metrics = self.metrics(backend)
        self.assertEqual((backend.seq, metrics['audio_seq']), (5, 7))
        self.assertEqual(metrics['opus_count'], 0)
        self.assertEqual(metrics['haptic_count'], 0)
        self.assertEqual(metrics['stream_packets_full'], 0)

        # Packet was popped while waiting, then the mode transitioned to IDLE
        # before the write point: packet is dropped without seq allocation.
        backend2, clock2, bt2, debug2 = self.make_backend()
        clock2.now = 300.0
        backend2.seq = 4
        backend2.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL,
            generation=1, audio_seq=2,
            audio_active_until=0.0, speaker_active_until=0.0,
            opus_pending=[_opus_payload(0)],
            haptic_pending=[_haptic_payload(0)])
        fired = []

        def on_sleep(delay):
            if not fired:
                fired.append(delay)
                backend2.on_iso_out(frames())

        clock2.on_sleep = on_sleep
        next_at2, keep2 = backend2.stream_step(300.010)
        self.assertTrue(keep2)
        self.assertAlmostEqual(next_at2, 300.010)
        self.assertEqual(bt2.attempts, [])
        self.assertEqual(debug2.records, [])
        metrics2 = self.metrics(backend2)
        self.assertEqual((backend2.seq, metrics2['audio_seq']), (4, 2))
        self.assertEqual(metrics2['mode'], STREAM_MODE_IDLE)
        self.assertEqual(metrics2['stream_idle_transitions'], 1)
        # Popped stale packets are dropped without opus_discarded accounting.
        self.assertEqual(metrics2['opus_discarded'], 0)
        self.assertEqual(metrics2['opus_count'], 0)
        self.assertEqual(metrics2['haptic_count'], 0)
        state2 = self.state(backend2)
        self.assertEqual(state2['opus_pending'], [])
        self.assertEqual(state2['haptic_pending'], [])

    def test_canonical_wire_bytes_digest_golden(self):
        backend, clock, bt, _debug = self.make_backend()
        clock.now = 1000.0
        common = bytes(range(47))
        opus = bytes((i * 3) & 0xFF for i in range(200))
        haptic = bytes((i * 5 + 7) & 0xFF for i in range(64))
        haptic2 = bytes((i * 7) & 0xFF for i in range(64))
        backend.common47[:] = common
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL,
            generation=1, opus_pending=[opus], haptic_pending=[haptic])
        _next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        backend.pipeline.restore(
            mode=STREAM_MODE_HAPTICS,
            generation=self.metrics(backend)['generation'] + 1)
        backend.pipeline.enqueue_haptic(haptic2)
        clock.now = 1000.0 + STREAM_PERIOD
        _next_at, keep = backend.stream_step(
            1000.0 + STREAM_PERIOD)
        self.assertTrue(keep)
        self.assertEqual(len(bt.attempts), 2)
        full, haptics_only = bt.attempts
        self.assertEqual((len(full), full[394:398].hex()),
                         (398, 'd265d56f'))
        self.assertEqual((len(haptics_only), haptics_only[138:142].hex()),
                         (142, 'f6fb08f5'))
        self.assertEqual(
            hashlib.sha256(full + haptics_only).hexdigest(),
            '12c4ecb5c41be38f070d3ea23049011fc6eb8437a5d5d7449c92761876181a08')

    def test_next_at_realigns_after_clock_jump(self):
        backend, clock, bt, _debug = self.make_backend()
        clock.now = 100.0
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL,
            generation=1, opus_pending=[_opus_payload(0)])
        next_at, keep = backend.stream_step(100.0)
        self.assertTrue(keep)
        self.assertAlmostEqual(next_at, 100.0 + STREAM_PERIOD)
        self.assertEqual(clock.sleeps, [])

        clock.now = 200.0
        backend.pipeline.enqueue_opus(_opus_payload(1))
        next_at2, keep2 = backend.stream_step(next_at)
        self.assertTrue(keep2)
        self.assertEqual(clock.sleeps, [])
        self.assertAlmostEqual(next_at2, 200.0 + STREAM_PERIOD)
        self.assertEqual(len(bt.writes), 2)
        self.assertEqual([raw[1] >> 4 for raw in bt.writes], [0, 1])
        self.assertEqual([raw[10] for raw in bt.writes], [0, 1])
        metrics = self.metrics(backend)
        self.assertEqual(metrics['opus_count'], 2)
        self.assertEqual(metrics['stream_packets_full'], 2)

    def test_opus_pending_discarded_in_haptics_only_step(self):
        backend, clock, bt, _debug = self.make_backend()
        clock.now = 1000.0
        haptic = _haptic_payload(9)
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_HAPTICS,
            generation=1,
            opus_pending=[_opus_payload(1), _opus_payload(2)],
            haptic_pending=[haptic])
        backend.seq = 2
        backend.pipeline.restore(audio_seq=5)

        next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        metrics = self.metrics(backend)
        self.assertEqual(metrics['opus_discarded'], 2)
        state = self.state(backend)
        self.assertEqual(state['opus_pending'], [])
        self.assertEqual(state['haptic_pending'], [])
        self.assertEqual(metrics['opus_count'], 0)
        self.assertEqual(metrics['haptic_count'], 1)
        self.assertEqual(metrics['stream_packets_haptics_only'], 1)
        self.assertEqual((backend.seq, metrics['audio_seq']), (3, 6))
        self.assertEqual(len(bt.writes), 1)
        self.assertEqual((bt.writes[0][1] >> 4, bt.writes[0][7]), (2, 5))
        self.assertEqual(bt.writes[0][10:74], haptic)

    def test_stale_full_packet_converted_to_0x32_during_wait(self):
        backend, clock, bt, debug = self.make_backend()
        reservoir, downsampler = self.codecs(backend)
        clock.now = 1000.0
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL,
            generation=1, audio_active_until=1000.3,
            speaker_active_until=1002.0,
            opus_pending=[_opus_payload(3)],
            haptic_pending=[_haptic_payload(3)])
        fired = []

        def on_sleep(delay):
            if not fired:
                fired.append(delay)
                clock.now = 1002.1
                backend.on_iso_out(frames(haptic=4000))

        clock.on_sleep = on_sleep
        next_at, keep = backend.stream_step(1000.010)
        self.assertTrue(keep)
        metrics = self.metrics(backend)
        self.assertEqual(metrics['mode'], STREAM_MODE_HAPTICS)
        self.assertEqual(metrics['generation'], 2)
        self.assertEqual(metrics['opus_discarded'], 1)
        self.assertEqual(reservoir.feed_calls, 0)
        self.assertEqual(downsampler.feed_calls, 1)
        self.assertEqual(reservoir.reset_calls, 1)
        self.assertEqual(len(bt.writes), 1)
        rep = bt.writes[0]
        self.assertEqual((len(rep), rep[0], rep[1] >> 4), (142, 0x32, 0))
        # The locally popped old haptic is sent, while the newly fed one
        # remains queued.
        self.assertEqual(rep[10:74], _haptic_payload(3))
        self.assertEqual(
            self.state(backend)['haptic_pending'], [_haptic_payload(0)])
        self.assertEqual(metrics['opus_count'], 0)
        self.assertEqual(metrics['haptic_count'], 1)
        self.assertEqual(metrics['stream_packets_haptics_only'], 1)
        self.assertEqual(debug.records, [(bytes(rep), 'bridge-bt')])
        self.assertAlmostEqual(next_at, 1002.110 + STREAM_PERIOD)


class StreamFailureGoldenTests(StreamGoldenBase):
    def test_0x32_fallback_reuses_audio_and_seq_issue11(self):
        # Issue #11: the failed 0x32 and its 0x36 fallback share one 4-bit
        # seq and one audio_seq, so the wire carries no skipped sequence.
        backend, clock, bt, debug = self.make_backend()
        clock.now = 1000.0
        haptic = bytes((i * 9 + 1) & 0xFF for i in range(64))
        common = bytes((i + 5) & 0xFF for i in range(47))
        backend.common47[:] = common
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_HAPTICS,
            generation=1, audio_seq=10, haptic_pending=[haptic])
        backend.seq = 3

        def fail_rule(raw):
            if (len(raw) == 142 and raw[0] == 0x32 and raw[3] == 0x04):
                return ('raise', OSError('0x32 haptics-only rejected'))
            return None

        bt.fail_rule = fail_rule
        next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        self.assertFalse(backend.stop.is_set())
        self.assertEqual(len(bt.attempts), 2)
        attempted_032, fallback = bt.attempts
        self.assertEqual(len(attempted_032), 142)
        self.assertEqual((attempted_032[1] >> 4, attempted_032[7]), (3, 10))
        self.assertEqual(len(fallback), 398)
        self.assertEqual(fallback[0], 0x36)
        self.assertEqual((fallback[1] >> 4, fallback[10]), (3, 10))
        self.assertEqual(bytes(fallback), bytes(hidproto.stream_report(
            common47=common, latency=hidproto.STREAM_DEFAULT_LATENCY,
            audio_seq=10, haptics64=haptic, opus200=None, seq=3, mic=False)))
        self.assertEqual(bt.writes, [fallback])
        metrics = self.metrics(backend)
        self.assertEqual(backend.seq, 4)
        self.assertEqual(metrics['audio_seq'], 11)
        self.assertEqual(metrics['mode'], STREAM_MODE_FULL)
        self.assertEqual(metrics['generation'], 2)
        self.assertFalse(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_write_errors'], 1)
        self.assertEqual(metrics['haptics_only_last_failure_at'], 1000.0)
        self.assertEqual(metrics['haptics_only_retry_at'], 1005.0)
        self.assertEqual(metrics['haptics_only_backoff'], 10.0)
        self.assertEqual(metrics['haptics_only_last_error'],
                         'error: 0x32 haptics-only rejected')
        self.assertEqual(metrics['haptics_only_recoveries'], 0)
        self.assertEqual(metrics['stream_packets_full'], 1)
        self.assertEqual(metrics['stream_packets_haptics_only'], 0)
        self.assertEqual(metrics['haptic_count'], 1)
        self.assertEqual(metrics['opus_count'], 0)
        self.assertEqual(metrics['stream_errors'], 0)
        self.assertEqual(debug.errors, 1)
        self.assertEqual(debug.records, [(bytes(fallback), 'bridge-bt')])
        self.assertEqual(
            bt.events,
            [('bt.write', attempted_032),
             ('debug.error',),
             ('bt.write', fallback),
             ('debug.output', fallback, 'bridge-bt')])
        self.assertAlmostEqual(next_at, 1000.0 + STREAM_PERIOD)

    def test_0x32_short_write_falls_back_and_records_error(self):
        backend, clock, bt, debug = self.make_backend()
        clock.now = 1000.0
        haptic = bytes(range(64))
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_HAPTICS,
            generation=1, haptic_pending=[haptic])

        def fail_rule(raw):
            if (len(raw) == 142 and raw[0] == 0x32 and raw[3] == 0x04):
                return ('short', len(raw) - 1)
            return None

        bt.fail_rule = fail_rule
        _next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        self.assertEqual(len(bt.attempts), 2)
        self.assertEqual(bt.writes, [bt.attempts[1]])
        self.assertEqual(len(bt.attempts[0]), 142)
        self.assertEqual(len(bt.attempts[1]), 398)
        self.assertEqual((bt.attempts[1][1] >> 4, bt.attempts[1][10]),
                         (0, 0))
        metrics = self.metrics(backend)
        self.assertEqual(backend.seq, 1)
        self.assertEqual(metrics['audio_seq'], 1)
        self.assertEqual(metrics['haptics_only_write_errors'], 1)
        self.assertFalse(metrics['haptics_only_available'])
        self.assertEqual(metrics['mode'], STREAM_MODE_FULL)
        self.assertEqual(metrics['stream_packets_full'], 1)
        self.assertEqual(metrics['haptic_count'], 1)
        self.assertEqual(debug.errors, 1)
        self.assertEqual(debug.records, [(bt.attempts[1], 'bridge-bt')])
        self.assertEqual(metrics['bt_write_errors'], 0)

    def test_0x32_failure_backoff_and_recovery_issue12(self):
        # Issue #12: a failed 0x32 write degrades to 0x36 immediately and
        # re-probes 0x32 after deterministic exponential backoff (5s, then
        # 10s); no 0x32 is attempted while degraded.
        backend, clock, bt, debug = self.make_backend()
        reservoir, downsampler = self.codecs(backend)
        clock.now = 1000.0
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_HAPTICS,
            generation=1, audio_active_until=1000.3,
            speaker_active_until=999.0,
            haptic_pending=[_haptic_payload(0)])
        reject = {'remaining': 2}

        def fail_rule(raw):
            if (len(raw) == 142 and raw[0] == 0x32 and raw[3] == 0x04
                    and reject['remaining'] > 0):
                reject['remaining'] -= 1
                return ('raise', OSError('0x32 rejected'))
            return None

        bt.fail_rule = fail_rule
        with self.assertLogs('ds5.btstream', level='WARNING') as logs:
            _next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        self.assertIn('falling back to 0x36, retry in 5.0s', logs.output[-1])
        self.assertIn('error: 0x32 rejected', logs.output[-1])
        metrics = self.metrics(backend)
        self.assertFalse(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_write_errors'], 1)
        self.assertEqual(metrics['mode'], STREAM_MODE_FULL)
        self.assertEqual(metrics['stream_packets_full'], 1)
        self.assertEqual(metrics['haptics_only_retry_at'], 1005.0)
        self.assertEqual(metrics['haptics_only_backoff'], 10.0)
        self.assertEqual(metrics['haptics_only_last_failure_at'], 1000.0)
        self.assertEqual(metrics['haptics_only_last_error'],
                         'error: 0x32 rejected')

        # Before the retry deadline haptic-only activity stays on 0x36 and
        # feeds the Opus reservoir; no 0x32 is attempted.
        clock.now = 1001.0
        backend.on_iso_out(frames(haptic=4000))
        metrics = self.metrics(backend)
        self.assertEqual(metrics['mode'], STREAM_MODE_FULL)
        self.assertEqual(metrics['generation'], 2)
        self.assertFalse(metrics['haptics_only_available'])
        self.assertEqual(reservoir.feed_calls, 1)
        self.assertEqual(downsampler.feed_calls, 1)
        _next_at, keep = backend.stream_step(1001.0)
        self.assertTrue(keep)
        metrics = self.metrics(backend)
        self.assertEqual(metrics['stream_packets_full'], 2)
        self.assertEqual(metrics['stream_packets_haptics_only'], 0)
        self.assertEqual(metrics['haptics_only_write_errors'], 1)
        self.assertEqual(metrics['opus_count'], 1)
        self.assertEqual(metrics['haptic_count'], 2)
        self.assertEqual(metrics['haptics_only_retries'], 0)
        haptics_only_attempts = [
            raw for raw in bt.attempts
            if len(raw) == 142 and raw[0] == 0x32 and raw[3] == 0x04]
        self.assertEqual(len(haptics_only_attempts), 1)

        # At the retry deadline the next haptic-only block re-arms HAPTICS;
        # the second 0x32 attempt fails again and doubles the backoff.
        clock.now = 1005.0
        backend.on_iso_out(frames(haptic=4000))
        metrics = self.metrics(backend)
        self.assertTrue(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_retries'], 1)
        self.assertEqual(metrics['mode'], STREAM_MODE_HAPTICS)
        _next_at, keep = backend.stream_step(1005.0)
        self.assertTrue(keep)
        metrics = self.metrics(backend)
        self.assertFalse(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_write_errors'], 2)
        self.assertEqual(metrics['haptics_only_retry_at'], 1015.0)
        self.assertEqual(metrics['haptics_only_backoff'], 20.0)
        self.assertEqual(metrics['mode'], STREAM_MODE_FULL)
        self.assertEqual(metrics['stream_packets_full'], 3)
        self.assertEqual(metrics['haptics_only_recoveries'], 0)

        # Before 1015 the stream stays degraded.
        clock.now = 1014.0
        backend.on_iso_out(frames(haptic=4000))
        self.assertFalse(self.metrics(backend)['haptics_only_available'])
        _next_at, keep = backend.stream_step(1014.0)
        self.assertTrue(keep)
        metrics = self.metrics(backend)
        self.assertEqual(metrics['haptics_only_write_errors'], 2)
        self.assertEqual(metrics['haptics_only_retries'], 1)
        self.assertEqual(metrics['stream_packets_full'], 4)

        # At 1015 the third 0x32 attempt succeeds and counts as recovered.
        clock.now = 1015.0
        with self.assertLogs('ds5.btstream', level='INFO') as logs:
            backend.on_iso_out(frames(haptic=4000))
            metrics = self.metrics(backend)
            self.assertTrue(metrics['haptics_only_available'])
            self.assertEqual(metrics['haptics_only_retries'], 2)
            self.assertEqual(metrics['mode'], STREAM_MODE_HAPTICS)
            _next_at, keep = backend.stream_step(1015.0)
            self.assertTrue(keep)
        self.assertTrue(any('re-enabling 0x32 probe' in line
                            for line in logs.output))
        self.assertTrue(any('haptics-only recovered at 1015.000' in line
                            for line in logs.output))
        metrics = self.metrics(backend)
        self.assertTrue(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_write_errors'], 2)
        self.assertEqual(metrics['haptics_only_recoveries'], 1)
        self.assertEqual(metrics['haptics_only_recovered_at'], 1015.0)
        self.assertEqual(metrics['haptics_only_retry_at'], 0.0)
        self.assertEqual(metrics['haptics_only_backoff'], 5.0)
        self.assertEqual(metrics['haptics_only_last_error'],
                         'error: 0x32 rejected')
        self.assertEqual(metrics['stream_packets_haptics_only'], 1)
        haptics_only_attempts = [
            raw for raw in bt.attempts
            if len(raw) == 142 and raw[0] == 0x32 and raw[3] == 0x04]
        self.assertEqual(len(haptics_only_attempts), 3)
        # Successful wire reports keep seq and audio_seq gap-free across the
        # 0x32 failures, 0x36 fallbacks and final recovery.
        wire = [(raw[0], raw[1] >> 4,
                 raw[10] if raw[0] == 0x36 else raw[7])
                for raw in bt.writes]
        self.assertEqual(wire, [
            (0x36, 0, 0), (0x36, 1, 1), (0x36, 2, 2),
            (0x36, 3, 3), (0x32, 4, 4)])
        self.assertEqual(backend.seq, 5)
        self.assertEqual(metrics['audio_seq'], 5)
        self.assertEqual(debug.errors, 2)

    def test_0x32_blocked_write_mode_switch_to_idle_issue13(self):
        # Issue #13: while the 0x32 write is blocked, on_iso_out transitions
        # the mode to IDLE; the stale failure must not force FULL, write a
        # fallback 0x36 or consume seq/audio_seq.
        backend, clock, bt, debug = self.make_backend()
        clock.now = 1000.0
        haptic = bytes((i * 11 + 2) & 0xFF for i in range(64))
        common = bytes((i + 9) & 0xFF for i in range(47))
        backend.common47[:] = common
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_HAPTICS,
            generation=1, audio_seq=5,
            audio_active_until=1000.3,
            speaker_active_until=999.0, haptic_pending=[haptic])
        backend.seq = 2
        clock.now = 1000.5

        race = []

        def on_write(raw):
            if (len(raw) == 142 and raw[0] == 0x32 and raw[3] == 0x04
                    and not race):
                race.append(True)
                # Deterministic re-entrant simulation of on_iso_out running
                # while write_report(0x32) is blocked.
                backend.on_iso_out(frames())

        def fail_rule(raw):
            if (len(raw) == 142 and raw[0] == 0x32 and raw[3] == 0x04):
                return ('raise', OSError('0x32 blocked then rejected'))
            return None

        bt.on_write = on_write
        bt.fail_rule = fail_rule
        next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        self.assertEqual(race, [True])
        self.assertFalse(backend.stop.is_set())
        self.assertEqual(len(bt.attempts), 1)
        attempted_032 = bt.attempts[0]
        self.assertEqual(len(attempted_032), 142)
        self.assertEqual((attempted_032[1] >> 4, attempted_032[7]), (2, 5))
        self.assertEqual(bt.writes, [])
        metrics = self.metrics(backend)
        self.assertEqual(metrics['stream_idle_transitions'], 1)
        self.assertEqual(metrics['mode'], STREAM_MODE_IDLE)
        self.assertEqual(metrics['generation'], 2)
        self.assertFalse(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_write_errors'], 1)
        self.assertEqual(metrics['haptics_only_last_failure_at'], 1000.5)
        self.assertEqual(metrics['haptics_only_retry_at'], 1005.5)
        self.assertEqual(metrics['haptics_only_last_error'],
                         'error: 0x32 blocked then rejected')
        self.assertEqual(metrics['stream_packets_full'], 0)
        self.assertEqual(metrics['stream_packets_haptics_only'], 0)
        self.assertEqual(metrics['haptic_count'], 0)
        self.assertEqual(metrics['opus_count'], 0)
        self.assertEqual(metrics['stream_errors'], 0)
        self.assertEqual(backend.seq, 2)
        self.assertEqual(metrics['audio_seq'], 5)
        self.assertEqual(debug.errors, 1)
        self.assertEqual(debug.records, [])
        self.assertAlmostEqual(next_at, 1000.5 + STREAM_PERIOD)

    def test_0x32_blocked_write_mode_switch_to_full_drops_stale_plan(self):
        # A HAPTICS -> FULL transition during the blocked 0x32 write also
        # makes the plan stale: no fallback 0x36 is written; the fresh FULL
        # packets queued by on_iso_out are sent on the next step with the
        # released seq/audio_seq.
        backend, clock, bt, debug = self.make_backend()
        clock.now = 1000.2
        old_haptic = bytes((i * 13 + 1) & 0xFF for i in range(64))
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_HAPTICS,
            generation=1, audio_seq=10, audio_active_until=1000.3,
            speaker_active_until=999.0, haptic_pending=[old_haptic])
        backend.seq = 3
        race = []

        def on_write(raw):
            if (len(raw) == 142 and raw[0] == 0x32 and raw[3] == 0x04
                    and not race):
                race.append(True)
                backend.on_iso_out(frames(speaker=8000, haptic=4000))

        def fail_rule(raw):
            if len(raw) == 142 and raw[0] == 0x32 and raw[3] == 0x04:
                return ('raise', OSError('0x32 rejected after FULL switch'))
            return None

        bt.on_write = on_write
        bt.fail_rule = fail_rule
        next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        self.assertEqual(race, [True])
        self.assertEqual(len(bt.attempts), 1)
        self.assertEqual(bt.writes, [])
        metrics = self.metrics(backend)
        self.assertEqual(metrics['mode'], STREAM_MODE_FULL)
        self.assertEqual(metrics['generation'], 2)
        self.assertFalse(metrics['haptics_only_available'])
        self.assertEqual(metrics['haptics_only_write_errors'], 1)
        self.assertEqual(metrics['haptics_only_last_failure_at'], 1000.2)
        self.assertEqual(metrics['haptics_only_retry_at'], 1005.2)
        self.assertEqual(metrics['haptics_only_last_error'],
                         'error: 0x32 rejected after FULL switch')
        self.assertEqual(metrics['stream_packets_full'], 0)
        self.assertEqual(metrics['haptic_count'], 0)
        self.assertEqual(metrics['opus_count'], 0)
        self.assertEqual(metrics['stream_errors'], 0)
        self.assertEqual(backend.seq, 3)
        self.assertEqual(metrics['audio_seq'], 10)
        self.assertEqual(debug.errors, 1)
        self.assertEqual(debug.records, [])
        self.assertAlmostEqual(next_at, 1000.2 + STREAM_PERIOD)
        state = self.state(backend)
        self.assertEqual(state['opus_pending'], [_opus_payload(0)])
        self.assertEqual(state['haptic_pending'], [_haptic_payload(0)])

        next_at2, keep2 = backend.stream_step(clock.now)
        self.assertTrue(keep2)
        self.assertEqual(bt.attempts[0][1] >> 4, 3)
        self.assertEqual(bt.attempts[0][7], 10)
        self.assertEqual(len(bt.attempts), 2)
        fresh = bt.writes[0]
        self.assertEqual(fresh[0], 0x36)
        self.assertEqual((fresh[1] >> 4, fresh[10]), (3, 10))
        self.assertEqual(fresh[78:142], _haptic_payload(0))
        self.assertEqual(fresh[144:344], _opus_payload(0))
        metrics = self.metrics(backend)
        self.assertEqual(metrics['stream_packets_full'], 1)
        self.assertEqual(metrics['opus_count'], 1)
        self.assertEqual(metrics['haptic_count'], 1)
        self.assertEqual(backend.seq, 4)
        self.assertEqual(metrics['audio_seq'], 11)
        self.assertAlmostEqual(next_at2, clock.now + STREAM_PERIOD)

    def test_stream_errors_builder_exception_and_write_failure_stop(self):
        class BadStream:
            def build(self, **kwargs):
                raise RuntimeError('stream boom')

        backend, clock, bt, debug = self.make_backend(
            stream_builder=BadStream().build)
        clock.now = 1000.0

        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL,
            generation=1, opus_pending=[_opus_payload(0)])
        next_at, keep = backend.stream_step(1000.0)
        self.assertFalse(keep)
        self.assertTrue(backend.stop.is_set())
        metrics = self.metrics(backend)
        self.assertEqual(metrics['stream_errors'], 1)
        self.assertEqual(backend.error, 'stream: RuntimeError: stream boom')
        self.assertEqual(bt.attempts, [])
        self.assertEqual(debug.errors, 0)
        self.assertEqual(debug.records, [])
        self.assertEqual(backend.seq, 1)
        self.assertEqual(metrics['opus_count'], 0)
        self.assertEqual(metrics['haptic_count'], 0)
        self.assertEqual(metrics['stream_packets_full'], 0)
        self.assertEqual(next_at, 1000.0)

        # 0x36 write failure: _write_bt_locked records the BT error/debug
        # failure, then the stream step counts stream_errors and stops.
        backend2, clock2, bt2, debug2 = self.make_backend()
        clock2.now = 1000.0
        backend2.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL,
            generation=1, audio_seq=5,
            opus_pending=[_opus_payload(0)],
            haptic_pending=[_haptic_payload(0)])

        def fail_rule(raw):
            if raw[0] == 0x36:
                return ('raise', OSError('link down'))
            return None

        bt2.fail_rule = fail_rule
        _next_at2, keep2 = backend2.stream_step(1000.0)
        self.assertFalse(keep2)
        self.assertTrue(backend2.stop.is_set())
        metrics2 = self.metrics(backend2)
        self.assertEqual(metrics2['stream_errors'], 1)
        self.assertEqual(metrics2['bt_write_errors'], 1)
        self.assertEqual(backend2.bt_write_error,
                         'BT write failed: OSError: link down')
        self.assertEqual(backend2.error,
                         'BT write failed: OSError: link down')
        self.assertEqual(debug2.errors, 1)
        self.assertEqual(debug2.records, [])
        self.assertEqual(len(bt2.attempts), 1)
        self.assertEqual(bt2.writes, [])
        self.assertEqual(bt2.events,
                         [('bt.write', bt2.attempts[0]), ('debug.error',)])
        self.assertEqual(backend2.seq, 1)
        self.assertEqual(metrics2['audio_seq'], 6)
        self.assertEqual(metrics2['opus_count'], 0)
        self.assertEqual(metrics2['haptic_count'], 0)
        self.assertEqual(metrics2['stream_packets_full'], 0)
        state2 = self.state(backend2)
        self.assertEqual(state2['opus_pending'], [])
        self.assertEqual(state2['haptic_pending'], [])

        # on_hid_out 0x31 write failure keeps the same debug/error ordering.
        backend3, _clock3, bt3, debug3 = self.make_backend()
        usb_out = bytearray(63)
        usb_out[0] = hidproto.USB_OUTPUT_ID
        usb_out[1:48] = bytes(range(47))
        bt3.fail_rule = lambda raw: (('raise', OSError('31 down'))
                                     if raw[0] == 0x31 else None)
        backend3.on_hid_out(bytes(usb_out))
        self.assertTrue(backend3.stop.is_set())
        self.assertEqual(self.metrics(backend3)['bt_write_errors'], 1)
        self.assertEqual(debug3.errors, 1)
        self.assertEqual(debug3.records, [])
        self.assertEqual(len(bt3.attempts), 1)
        self.assertEqual(bt3.events,
                         [('bt.write', bt3.attempts[0]), ('debug.error',)])
        self.assertEqual(bytes(backend3.common47), bytes(range(47)))
        self.assertEqual(backend3.rx_usb_out, 1)
        self.assertEqual(backend3.seq, 1)


class StreamCounterAndCleanupGoldenTests(StreamGoldenBase):
    def test_counters_grow_exactly_across_full_haptics_and_idle(self):
        backend, clock, bt, _debug = self.make_backend()
        clock.now = 1000.0
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL,
            generation=1, opus_pending=[_opus_payload(0)],
            haptic_pending=[_haptic_payload(0)])
        next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        metrics = self.metrics(backend)
        self.assertEqual(
            (metrics['opus_count'], metrics['haptic_count'],
             metrics['stream_packets_full'],
             metrics['stream_packets_haptics_only'],
             backend.seq, metrics['audio_seq']),
            (1, 1, 1, 0, 1, 1))

        # Haptic-only packet while still in FULL mode: no opus_count bump.
        backend.pipeline.enqueue_haptic(_haptic_payload(1))
        next_at, keep = backend.stream_step(next_at)
        self.assertTrue(keep)
        metrics = self.metrics(backend)
        self.assertEqual(
            (metrics['opus_count'], metrics['haptic_count'],
             metrics['stream_packets_full'],
             metrics['stream_packets_haptics_only'],
             backend.seq, metrics['audio_seq']),
            (1, 2, 2, 0, 2, 2))

        # Switch to HAPTICS: 0x32 path bumps only haptic counters.
        backend.pipeline.restore(
            mode=STREAM_MODE_HAPTICS,
            generation=metrics['generation'] + 1)
        backend.pipeline.enqueue_haptic(_haptic_payload(2))
        next_at, keep = backend.stream_step(next_at)
        self.assertTrue(keep)
        metrics = self.metrics(backend)
        self.assertEqual(
            (metrics['opus_count'], metrics['haptic_count'],
             metrics['stream_packets_full'],
             metrics['stream_packets_haptics_only'],
             backend.seq, metrics['audio_seq']),
            (1, 3, 2, 1, 3, 3))
        self.assertEqual(len(bt.writes), 3)
        self.assertEqual([len(w) for w in bt.writes], [398, 398, 142])

        # IDLE / empty queue sends nothing and leaves all counters alone.
        backend.pipeline.restore(
            mode=STREAM_MODE_IDLE,
            generation=metrics['generation'] + 1)
        _next_at, keep = backend.stream_step(next_at)
        self.assertTrue(keep)
        metrics = self.metrics(backend)
        self.assertEqual(
            (metrics['opus_count'], metrics['haptic_count'],
             metrics['stream_packets_full'],
             metrics['stream_packets_haptics_only'],
             backend.seq, metrics['audio_seq']),
            (1, 3, 2, 1, 3, 3))
        self.assertEqual(len(bt.writes), 3)

    def test_close_is_idempotent_and_releases_resources(self):
        reservoir = FakeReservoir()
        downsampler = FakeDownsampler()
        backend, _clock, _bt, _debug = self.make_backend(
            reservoir=reservoir, downsampler=downsampler)
        backend.mic = FakeMic()
        backend.mic_denoise = FakeReservoir()
        backend.close()
        self.assertTrue(backend._resources_closed)
        self.assertEqual(backend.mic.close_calls, 1)
        self.assertEqual(backend.mic_denoise.close_calls, 1)
        self.assertEqual(reservoir.close_calls, 1)
        self.assertEqual(downsampler.close_calls, 1)
        backend.close()
        self.assertEqual(backend.mic.close_calls, 1)
        self.assertEqual(backend.mic_denoise.close_calls, 1)
        self.assertEqual(reservoir.close_calls, 1)
        self.assertEqual(downsampler.close_calls, 1)

    def test_stop_all_clears_state_writes_off_reports_and_finishes_close(self):
        clock = FakeClock(100.0)
        events = []
        bt = FakeBt(events)
        debug = FakeDebug(events)
        reservoir = FakeReservoir()
        downsampler = FakeDownsampler()
        pipeline = BtStreamPipeline(
            reservoir=reservoir, downsampler=downsampler)
        backend = BridgeBackend(
            bt, clock=clock, sleep=clock.sleep, pipeline=pipeline)
        backend.debug = debug
        backend.mic = FakeMic()
        backend.mic_denoise = FakeReservoir()
        self.addCleanup(backend.close)

        backend.seq = 2
        backend.mic_enabled = True
        backend.iso_out_queue.append(b'iso')
        backend.pipeline.enqueue_opus(_opus_payload(0))
        backend.pipeline.enqueue_haptic(_haptic_payload(0))
        backend.hid_in = b'hid'
        backend.hid_in_queue.append(b'queued')

        backend.stop_all()
        self.assertTrue(backend.stop.is_set())
        self.assertFalse(backend.mic_enabled)
        self.assertIsNone(backend.hid_in)
        self.assertEqual(list(backend.hid_in_queue), [])
        self.assertEqual(list(backend.iso_out_queue), [])
        state = backend.pipeline.snapshot()
        self.assertEqual(state['opus_pending'], [])
        self.assertEqual(state['haptic_pending'], [])
        self.assertEqual(backend.mic.reset_calls, 1)
        self.assertEqual(backend.mic.close_calls, 1)
        self.assertEqual(reservoir.close_calls, 1)
        self.assertEqual(downsampler.close_calls, 1)
        self.assertEqual(backend.mic_denoise.close_calls, 1)
        self.assertTrue(backend._cleanup_done)
        self.assertTrue(backend._finish_close_done)
        self.assertTrue(backend._resources_closed)
        self.assertEqual(backend.threads, [])

        self.assertEqual(len(bt.attempts), 2)
        mic_off, trigger_off = bt.attempts
        self.assertEqual(mic_off, bytes(mic_control_report(2, False)))
        self.assertEqual(len(mic_off), 142)
        self.assertEqual((mic_off[1] >> 4, mic_off[3], mic_off[4]),
                         (2, 0x01, 0x02))
        effect_off = bytes([0x05] + [0] * 10)
        self.assertEqual(trigger_off, bytes(hidproto.bt_output(
            3, right_effect=effect_off, left_effect=effect_off)))
        self.assertEqual(len(trigger_off), 78)
        self.assertEqual(trigger_off[1] >> 4, 3)
        self.assertEqual(trigger_off[13:24], effect_off)
        self.assertEqual(trigger_off[24:35], effect_off)
        self.assertEqual(backend.seq, 4)
        self.assertEqual(debug.records, [
            (mic_off, 'bridge-bt'), (trigger_off, 'bridge-bt')])
        self.assertEqual(debug.errors, 0)

        # Second stop_all is a no-op for writes and resource cleanup.
        backend.stop_all()
        self.assertEqual(len(bt.attempts), 2)
        self.assertEqual(backend.mic.reset_calls, 1)
        self.assertEqual(backend.mic.close_calls, 1)
        self.assertEqual(reservoir.close_calls, 1)

    def test_finish_close_reset_mic_and_exit_callback_idempotent(self):
        reservoir = FakeReservoir()
        downsampler = FakeDownsampler()
        backend, _clock, _bt, _debug = self.make_backend(
            reservoir=reservoir, downsampler=downsampler)
        backend.mic = FakeMic()
        backend._finish_close(reset_mic=True)
        self.assertEqual(backend.mic.reset_calls, 1)
        self.assertEqual(backend.mic.close_calls, 1)
        self.assertEqual(reservoir.close_calls, 1)
        self.assertEqual(downsampler.close_calls, 1)
        backend._finish_close(reset_mic=True)
        self.assertEqual(backend.mic.reset_calls, 1)
        self.assertEqual(backend.mic.close_calls, 1)

        fired = []
        backend.set_exit_callback(lambda: fired.append('exit'))
        self.assertEqual(fired, ['exit'])
        backend._fire_exit_callback()
        self.assertEqual(fired, ['exit'])
        backend._schedule_reaper([])
        self.assertIsNone(backend._reaper)


class FakeMic:
    def __init__(self):
        self.reset_calls = 0
        self.close_calls = 0

    def reset(self):
        self.reset_calls += 1

    def close(self):
        self.close_calls += 1


if __name__ == '__main__':
    unittest.main()
