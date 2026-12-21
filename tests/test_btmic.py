"""Unit tests for the adaptive Bluetooth microphone jitter buffer."""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5.btmic import MicStream  # noqa: E402


class _DeterministicMicStream(MicStream):
    """MicStream with synthetic decoded 10 ms blocks (no Opus dependency)."""

    def __init__(self):
        super().__init__()
        self.decode_value = 1000

    def _decode(self, packet):
        return np.full(480, self.decode_value, dtype=np.int16)


class MicStreamBufferTests(unittest.TestCase):
    def test_initial_prebuffer_is_short_adaptive_target(self):
        stream = _DeterministicMicStream()
        self.assertEqual(stream.PREBUFFER, 720)
        self.assertEqual(stream.target_frames, 720)
        self.assertLessEqual(stream.MAX_BUFFER, 4800)
        stream.packet(0, b'x')
        self.assertEqual(int(np.abs(stream.read(480)).max()), 0)
        stream.packet(1, b'x')
        out = stream.read(480)
        self.assertEqual(out.size, 480)
        self.assertGreater(int(np.abs(out).max()), 0)
        stream.reset()
        self.assertEqual(stream.target_frames, 720)
        self.assertEqual(stream.buffered_frames, 0)
        self.assertEqual(stream.underruns, 0)

    def test_underrun_keeps_partial_audio_raises_target_and_rebuffers(self):
        stream = _DeterministicMicStream()
        stream.packet(0, b'x')
        stream.packet(1, b'x')
        first = stream.read(480)
        self.assertEqual(first.size, 480)
        self.assertGreater(int(np.abs(first).max()), 0)

        out = stream.read(1000)
        self.assertEqual(out.size, 1000)
        self.assertEqual(stream.underruns, 1)
        self.assertGreater(stream.target_frames, stream.PREBUFFER)
        self.assertGreater(int(np.abs(out[:400]).max()), 0)
        self.assertEqual(int(np.abs(out[-400:]).max()), 0)
        # Buffered audio was consumed and faded rather than cleared abruptly.
        self.assertEqual(stream.buffered_frames, 0)

        # Rebuffer to the raised target before playback resumes.
        stream.packet(2, b'x')
        self.assertEqual(int(np.abs(stream.read(480)).max()), 0)
        stream.packet(3, b'x')
        resumed = stream.read(480)
        self.assertEqual(resumed.size, 480)
        self.assertGreater(int(np.abs(resumed).max()), 0)

    def test_buffer_cap_drops_oldest_and_keeps_latest(self):
        stream = _DeterministicMicStream()
        for i in range(20):
            stream.decode_value = i + 1
            stream.packet(i & 0xFF, b'x')
        self.assertLessEqual(stream.buffered_frames, stream.MAX_BUFFER)
        self.assertGreater(stream.dropped, 0)
        out = stream.read(480)
        self.assertEqual(int(out[0]), 11)
        self.assertEqual(int(out[-1]), 11)

    def test_clock_drift_stays_bounded_and_target_adapts(self):
        faster_consumer = _DeterministicMicStream()
        for i in range(40):
            faster_consumer.packet(i & 0xFF, b'x')
            faster_consumer.read(600)
            self.assertLessEqual(faster_consumer.buffered_frames,
                                 faster_consumer.MAX_BUFFER)
            self.assertLessEqual(faster_consumer.target_frames,
                                 faster_consumer.MAX_PREBUFFER)
        self.assertGreater(faster_consumer.underruns, 0)
        self.assertGreater(faster_consumer.target_frames,
                           faster_consumer.PREBUFFER)

        faster_producer = _DeterministicMicStream()
        for i in range(40):
            faster_producer.packet((2 * i) & 0xFF, b'x')
            faster_producer.packet((2 * i + 1) & 0xFF, b'x')
            faster_producer.read(480)
            self.assertLessEqual(faster_producer.buffered_frames,
                                 faster_producer.MAX_BUFFER)
        self.assertGreater(faster_producer.dropped, 0)

    def test_target_converges_down_after_stable_stream(self):
        stream = _DeterministicMicStream()
        stream.packet(0, b'x')
        stream.packet(1, b'x')
        stream.read(1000)
        self.assertEqual(stream.underruns, 1)
        raised = stream.target_frames
        self.assertGreater(raised, stream.MIN_PREBUFFER)

        for i in range(220):
            stream.packet(i & 0xFF, b'x')
            stream.read(480)
        self.assertEqual(stream.underruns, 1)
        self.assertEqual(stream.target_frames, stream.MIN_PREBUFFER)
        self.assertLess(stream.target_frames, raised)


class _RecordingMicStream(MicStream):
    def __init__(self):
        super().__init__()
        self.seen = []

    def _decode(self, packet):
        self.seen.append(bytes(packet))
        value = 10 if packet else 1
        return np.full(480, value, dtype=np.int16)


class MicStreamLifecycleTests(unittest.TestCase):
    def test_reset_closes_decoder_and_clears_all_statistics(self):
        class FakeDecoder:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        stream = _DeterministicMicStream()
        decoder = FakeDecoder()
        stream._decoder = decoder
        stream.packets = 5
        stream.lost = 3
        stream.underruns = 2
        stream.dropped = 7
        stream.last_packet_at = time.monotonic()
        stream.peak = 123.0
        stream.pcm_peak = 99.0
        stream.decode_error = 'boom'
        stream.last_error = 'boom'
        self.assertTrue(stream.has_signal())

        stream.reset()
        self.assertEqual(decoder.closed, 1)
        self.assertIsNone(stream._decoder)
        self.assertEqual(stream.packets, 0)
        self.assertEqual(stream.lost, 0)
        self.assertEqual(stream.underruns, 0)
        self.assertEqual(stream.dropped, 0)
        self.assertEqual(stream.last_packet_at, 0.0)
        self.assertEqual(stream.peak, 0.0)
        self.assertEqual(stream.pcm_peak, 0.0)
        self.assertIsNone(stream.decode_error)
        self.assertIsNone(stream.last_error)
        self.assertFalse(stream.has_signal())
        self.assertEqual(stream.buffered_frames, 0)
        self.assertEqual(stream.target_frames, stream.PREBUFFER)

        stream.packet(0, b'x')
        self.assertTrue(stream.has_signal())
        stream.reset()
        self.assertFalse(stream.has_signal())

    def test_close_is_idempotent_and_reset_reuses_decoder_cleanup(self):
        class FakeDecoder:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        stream = _DeterministicMicStream()
        decoder = FakeDecoder()
        stream._decoder = decoder
        stream.close()
        stream.close()
        self.assertEqual(decoder.closed, 1)
        self.assertIsNone(stream._decoder)

        decoder2 = FakeDecoder()
        stream._decoder = decoder2
        stream.reset()
        stream.reset()
        self.assertEqual(decoder2.closed, 1)
        self.assertIsNone(stream._decoder)

    def test_repeated_close_and_reset_after_close_never_recreate_decoder(self):
        class FakeDecoder:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        stream = _DeterministicMicStream()
        decoder = FakeDecoder()
        stream._decoder = decoder
        stream.packet(0, b'x')
        stream.close()
        stream.close()
        self.assertEqual(decoder.closed, 1)
        self.assertIsNone(stream._decoder)
        # Reset after close is safe, idempotent and lazy: it must not open a
        # new decoder until a fresh packet actually arrives.
        stream.reset()
        stream.reset()
        stream.close()
        self.assertEqual(decoder.closed, 1)
        self.assertIsNone(stream._decoder)
        self.assertEqual(stream.buffered_frames, 0)
        self.assertEqual(stream.packets, 0)
        self.assertEqual(stream.lost, 0)
        self.assertEqual(stream.underruns, 0)
        self.assertEqual(stream.dropped, 0)
        self.assertEqual(stream.peak, 0.0)
        self.assertIsNone(stream.decode_error)
        self.assertIsNone(stream.last_error)

    def test_close_waits_for_inflight_packet_decode(self):
        class SlowDecodeStream(_DeterministicMicStream):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def _decode(self, packet):
                self.entered.set()
                self.release.wait(2.0)
                return np.full(480, 1000, dtype=np.int16)

        class FakeDecoder:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        stream = SlowDecodeStream()
        decoder = FakeDecoder()
        stream._decoder = decoder
        packet_thread = threading.Thread(target=stream.packet, args=(0, b"x"))
        packet_thread.start()
        self.assertTrue(stream.entered.wait(1.0))
        closer = threading.Thread(target=stream.close)
        closer.start()
        time.sleep(0.05)
        # close() must wait for the stream lock instead of racing packet().
        self.assertEqual(decoder.closed, 0)
        self.assertIs(stream._decoder, decoder)
        stream.release.set()
        packet_thread.join(2.0)
        closer.join(2.0)
        self.assertFalse(packet_thread.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertEqual(decoder.closed, 1)
        self.assertIsNone(stream._decoder)

    def test_decoder_init_failure_is_recorded_and_does_not_raise(self):
        stream = MicStream()
        with mock.patch('ds5.btmic.OpusDecoder',
                        side_effect=RuntimeError('no opus')):
            stream.packet(0, b'x')
        self.assertEqual(stream.packets, 1)
        self.assertGreater(stream.last_packet_at, 0.0)
        self.assertTrue(stream.has_signal())
        self.assertEqual(stream.buffered_frames, 0)
        self.assertIn('no opus', stream.decode_error or '')
        self.assertIn('no opus', stream.last_error or '')

    def test_lost_packet_concealment_gap_boundaries(self):
        cases = (
            (1, True, 1),
            (2, True, 2),
            (4, True, 4),
            (5, False, 0),
            (255, False, 0),
        )
        for gap, conceal, lost_count in cases:
            with self.subTest(gap=gap):
                stream = _RecordingMicStream()
                stream.packet(0, b'first')
                counter = (gap + 1) & 0xFF
                stream.packet(counter, b'second')
                expected = ([b'first'] + ([b''] * gap if conceal else [])
                            + [b'second'])
                self.assertEqual(stream.seen, expected)
                self.assertEqual(stream.lost, lost_count)
                self.assertEqual(stream.buffered_frames,
                                 len(expected) * 480)

    def test_fade_edges_boundaries(self):
        stream = MicStream()
        for size in (0, 1, 2, 48, 64):
            with self.subTest(size=size):
                arr = (np.arange(size, dtype=np.int16) + 10)
                original = arr.copy()
                faded_in = stream._fade_edges(arr, True)
                faded_out = stream._fade_edges(arr, False)
                np.testing.assert_array_equal(arr, original)
                self.assertEqual(faded_in.shape, arr.shape)
                self.assertEqual(faded_out.shape, arr.shape)
                if size <= 1:
                    np.testing.assert_array_equal(faded_in, arr)
                    np.testing.assert_array_equal(faded_out, arr)
                    continue
                self.assertEqual(int(faded_in[0]), 0)
                self.assertEqual(int(faded_out[-1]), 0)
                self.assertEqual(int(faded_in[-1]), int(arr[-1]))
                self.assertEqual(int(faded_out[0]), int(arr[0]))
                if size > stream.FADE_FRAMES:
                    self.assertEqual(int(faded_in[stream.FADE_FRAMES]),
                                     int(arr[stream.FADE_FRAMES]))
                    self.assertEqual(
                        int(faded_out[-stream.FADE_FRAMES - 1]),
                        int(arr[-stream.FADE_FRAMES - 1]))

    def test_read_zero_and_negative_do_not_change_state(self):
        stream = _DeterministicMicStream()
        stream.packet(0, b'x')
        stream.packet(1, b'x')
        before_buf = stream.buffered_frames
        before_under = stream.underruns
        before_target = stream.target_frames
        for n in (0, -1, -480):
            out = stream.read(n)
            self.assertEqual(out.shape, (0,))
            self.assertEqual(out.dtype, np.int16)
        self.assertEqual(stream.buffered_frames, before_buf)
        self.assertEqual(stream.underruns, before_under)
        self.assertEqual(stream.target_frames, before_target)


if __name__ == '__main__':
    unittest.main()
