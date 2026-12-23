import ctypes
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ds5 import btcodec as bc


def _tone(freq, seconds, rate=48000, amp=0.5, phase=0.0):
    n = int(round(seconds * rate))
    t = np.arange(n, dtype=np.float64) / float(rate)
    return (amp * np.sin(2.0 * np.pi * freq * t + phase)).astype(np.float32)


def _reference_resample(left, right, in_rate=48000, out_rate=45000):
    n = len(left)
    n_out = (n * out_rate) // in_rate
    pos = np.arange(n_out, dtype=np.float64) * (float(in_rate) / float(out_rate))
    i0 = np.floor(pos).astype(np.int64)
    frac = pos - i0
    i1 = np.minimum(i0 + 1, n - 1)
    out_l = left[i0] + frac * (left[i1] - left[i0])
    out_r = right[i0] + frac * (right[i1] - right[i0])
    return np.stack((out_l, out_r), axis=0)


def _snr_db(reference, decoded, lag=0, skip=1000):
    n = min(decoded.shape[1] - lag, reference.shape[1]) - skip
    if n <= 0:
        raise ValueError("not enough samples for SNR")
    ref = reference[:, skip:skip + n].astype(np.float64)
    dec = decoded[:, lag + skip:lag + skip + n].astype(np.float64)
    signal = float(np.sum(ref * ref))
    noise = float(np.sum((ref - dec) ** 2))
    if noise == 0.0:
        return float("inf")
    return 10.0 * np.log10(signal / noise)


class TestBtCodec(unittest.TestCase):
    def test_libopus_loads(self):
        version = bc.opus_version()
        self.assertIn("libopus", version)
        self.assertGreater(len(version), 0)
        enc = bc.OpusEncoder()
        dec = bc.OpusDecoder()
        try:
            self.assertGreaterEqual(enc.get_lookahead(), 0)
            packet = enc.encode(np.zeros((2, 480), dtype=np.float32))
            self.assertGreater(len(packet), 0)
            out = dec.decode(packet)
            self.assertEqual(out.shape, (2, 480))
            self.assertEqual(out.dtype, np.float32)
        finally:
            enc.close()
            dec.close()

    def test_default_opus_complexity(self):
        # OPUS_GET_COMPLEXITY_REQUEST from opus_defines.h.
        get_complexity = 4011
        enc = bc.OpusEncoder()
        try:
            self.assertEqual(enc.complexity, 5)
            value = ctypes.c_int32(0)
            ret = enc._lib.opus_encoder_ctl(
                enc._handle, ctypes.c_int(get_complexity),
                ctypes.byref(value))
            self.assertEqual(ret, bc.OPUS_OK)
            self.assertEqual(value.value, 5)
            packet = enc.encode(np.zeros((2, 480), dtype=np.float32))
            self.assertGreater(len(packet), 0)
        finally:
            enc.close()

    def test_s16_stereo_helpers(self):
        left = np.array([0, -1, 32767, -32768], dtype=np.int16)
        right = np.array([32767, 123, -32768, 0], dtype=np.int16)
        raw = bc.stereo_to_s16_bytes(left, right)
        self.assertEqual(len(raw), 4 * 4)
        l2, r2 = bc.s16_bytes_to_stereo(raw)
        np.testing.assert_array_equal(l2, left)
        np.testing.assert_array_equal(r2, right)
        # Explicit little-endian interleaving check.
        self.assertEqual(raw[:4], b"\x00\x00\xff\x7f")
        with self.assertRaises(ValueError):
            bc.s16_bytes_to_stereo(b"\x00\x01\x02")

    def test_non_stereo_channels_are_rejected(self):
        for cls in (bc.OpusEncoder, bc.OpusDecoder):
            for channels in (0, 1, 3, 6):
                with self.subTest(cls=cls.__name__, channels=channels):
                    with self.assertRaises(ValueError):
                        cls(channels=channels)

    def test_invalid_packet_decode_raises_cleanly(self):
        dec = bc.OpusDecoder()
        try:
            with self.assertRaises(RuntimeError):
                dec.decode(b"\xff" * 10)
        finally:
            dec.close()

    def test_encoder_decoder_roundtrip_snr(self):
        left = _tone(1000.0, 0.4, amp=0.5)
        right = _tone(1000.0, 0.4, amp=0.4, phase=0.3)
        frames = len(left) // 480
        enc = bc.OpusEncoder()
        dec = bc.OpusDecoder()
        packets = []
        decoded = []
        try:
            for i in range(frames):
                s = i * 480
                frame = np.stack((left[s:s + 480], right[s:s + 480]), axis=0)
                packet = enc.encode(frame)
                self.assertGreater(len(packet), 0)
                self.assertLessEqual(len(packet), 200)
                packets.append(packet)
                out = dec.decode(packet)
                self.assertEqual(out.shape, (2, 480))
                decoded.append(out)
            lookahead = enc.get_lookahead()
        finally:
            enc.close()
            dec.close()

        reference = np.stack((left[:frames * 480], right[:frames * 480]), axis=0)
        decoded = np.concatenate(decoded, axis=1)
        snr = _snr_db(reference, decoded, lag=lookahead, skip=1000)
        self.assertGreater(snr, 20.0)

    def test_cbr_packet_size(self):
        rng = np.random.default_rng(1234)
        frames = [
            np.zeros((2, 480), dtype=np.float32),
            np.ones((2, 480), dtype=np.float32),
            rng.normal(0.0, 0.4, (2, 480)).astype(np.float32),
            np.stack((_tone(1000.0, 0.01), _tone(440.0, 0.01)), axis=0),
        ]
        enc = bc.OpusEncoder()
        try:
            lengths = [len(enc.encode(f)) for f in frames]
        finally:
            enc.close()
        self.assertTrue(all(0 < n <= 200 for n in lengths))
        self.assertGreaterEqual(float(np.median(lengths)), 190.0)

    def test_haptic_downsample_count_amplitude_and_silence(self):
        haptics = bc.HapticDownsampler()
        seconds = 1.0
        left = _tone(1000.0, seconds, amp=0.5)
        right = _tone(1000.0, seconds, amp=0.5, phase=0.2)
        payloads = []
        # Deliberately irregular chunks.
        chunks = [100, 333, 480, 777, 1000, 16]
        idx = 0
        ci = 0
        while idx < len(left):
            size = min(chunks[ci % len(chunks)], len(left) - idx)
            ci += 1
            payloads.extend(haptics.feed(left[idx:idx + size], right[idx:idx + size]))
            idx += size

        # 48000 -> 45000 frames@45k; floor(45000 / 480) = 93 blocks.
        self.assertEqual(len(payloads), 93)
        self.assertTrue(all(len(p) == 64 for p in payloads))
        arr = np.frombuffer(b"".join(payloads), dtype=np.int8).reshape(-1, 2)
        self.assertEqual(arr.shape, (93 * 32, 2))

        # 1 kHz tone survives the 15:1 average; amplitude stays nonzero and
        # roughly matches sinc(1/3) of the input amplitude.
        self.assertLessEqual(int(np.abs(arr).max()), 127)
        self.assertGreater(int(np.abs(arr).max()), 20)
        rms = float(np.sqrt(np.mean(arr.astype(np.float64) ** 2)))
        self.assertGreater(rms, 25.0)
        self.assertLess(rms, 55.0)

        mono = arr[:, 0].astype(np.float64)
        spec = np.abs(np.fft.rfft(mono))
        freqs = np.fft.rfftfreq(len(mono), d=1.0 / 3000.0)
        peak = float(freqs[int(np.argmax(spec[1:]) + 1)])
        self.assertAlmostEqual(peak, 1000.0, delta=30.0)

        # Silence produces valid zero payloads and no crash.
        silent = bc.HapticDownsampler()
        zero_payloads = []
        zeros = np.zeros(480, dtype=np.float32)
        for _ in range(10):
            zero_payloads.extend(silent.feed(zeros, zeros))
        self.assertEqual(len(zero_payloads), 9)
        self.assertTrue(all(p == bytes(64) for p in zero_payloads))

    def test_speaker_reservoir_feed_reset_feed_reuses_real_opus_encoder(self):
        # ADR-0005 safety net: reset() drops resampler/ring history only; the
        # live Opus encoder instance must survive feed -> reset -> feed.
        encoder = bc.OpusEncoder()
        reservoir = bc.SpeakerReservoir(encoder=encoder)
        decoder = bc.OpusDecoder()
        left = _tone(1000.0, 512 / 48000.0, amp=0.4)
        right = _tone(1000.0, 512 / 48000.0, amp=0.3, phase=0.2)
        try:
            first = reservoir.feed(left, right)
            self.assertEqual(len(first), 1)
            self.assertIs(reservoir._encoder, encoder)
            self.assertFalse(encoder._closed)

            reservoir.reset()
            self.assertIs(reservoir._encoder, encoder)
            self.assertFalse(encoder._closed)

            second = reservoir.feed(left, right)
            self.assertEqual(len(second), 1)
            self.assertIs(reservoir._encoder, encoder)
            self.assertFalse(encoder._closed)
            self.assertEqual(len(second[0]), bc.OPUS_PAYLOAD_BYTES)

            out = decoder.decode(second[0])
            self.assertEqual(out.shape, (2, bc.OPUS_FRAME_SAMPLES))
            self.assertTrue(np.all(np.isfinite(out)))
            self.assertGreater(float(np.max(np.abs(out))), 0.0)
        finally:
            reservoir.close()
            decoder.close()
            encoder.close()

    def test_speaker_reservoir_cadence_and_roundtrip_snr(self):
        left = _tone(1000.0, 1.0, amp=0.5)
        right = _tone(1000.0, 1.0, amp=0.4, phase=0.3)
        reservoir = bc.SpeakerReservoir()
        packets = []
        chunks = [480, 333, 900, 1000, 16]
        idx = 0
        ci = 0
        try:
            while idx < len(left):
                size = min(chunks[ci % len(chunks)], len(left) - idx)
                ci += 1
                packets.extend(reservoir.feed(left[idx:idx + size],
                                              right[idx:idx + size]))
                idx += size
            silence_packets = reservoir.flush()
        finally:
            reservoir.close()

        # 48000 -> 45000 frames@45k; floor(45000 / 480) = 93 packets.
        self.assertEqual(len(packets), 93)
        self.assertTrue(all(len(p) == 200 for p in packets))
        self.assertGreater(len(silence_packets), 0)
        self.assertTrue(all(len(p) == 200 for p in silence_packets))

        dec = bc.OpusDecoder()
        try:
            decoded = np.concatenate([dec.decode(p) for p in packets], axis=1)
            for p in silence_packets:
                out = dec.decode(p)
                self.assertEqual(out.shape, (2, 480))
                self.assertTrue(np.all(np.isfinite(out)))
        finally:
            dec.close()

        self.assertEqual(decoded.shape, (2, 93 * 480))
        self.assertTrue(np.all(np.isfinite(decoded)))

        ref = _reference_resample(left, right)
        probe = bc.OpusEncoder()
        try:
            lookahead = probe.get_lookahead()
        finally:
            probe.close()
        snr = _snr_db(ref, decoded, lag=lookahead, skip=1000)
        self.assertGreater(snr, 20.0)


if __name__ == "__main__":
    unittest.main()
