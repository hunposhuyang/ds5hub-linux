"""Unit tests for the adaptive Bluetooth microphone jitter buffer."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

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


if __name__ == '__main__':
    unittest.main()
