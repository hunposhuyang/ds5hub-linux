"""Tests for the opt-in quality Bluetooth haptics downsampler (ADR-0015)."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
import time
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import bt_haptic_fir as fir  # noqa: E402
from ds5 import btcodec as bc  # noqa: E402

RATE = 48000
HOP = 480
OUT_RATE = 3000


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _tone(freq: float, frames: int, amp: float = 12000.0,
          phase: float = 0.0) -> np.ndarray:
    t = np.arange(frames, dtype=np.float64) / float(RATE)
    return np.rint(amp * np.sin(2.0 * np.pi * freq * t + phase)).astype(
        np.int16
    )


def _feed_chunks(down, left, right, chunk: int):
    payloads = []
    first_call = None
    calls = 0
    total = len(left)
    for start in range(0, total, chunk):
        end = min(start + chunk, total)
        out = down.feed(left[start:end], right[start:end])
        calls += 1
        if out and first_call is None:
            first_call = calls
        payloads.extend(out)
    return payloads, calls, first_call


def _frames_of(payloads) -> np.ndarray:
    raw = b"".join(payloads)
    return np.frombuffer(raw, dtype=np.int8).reshape(-1, 2)


def _rms(x) -> float:
    arr = np.asarray(x, dtype=np.float64)
    if arr.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(arr * arr)))


def _fit_tone(signal, rate, freq):
    """Minimal copy of the baseline fitter (fundamental + harmonics)."""
    x = np.asarray(signal, dtype=np.float64)
    if x.size < 16:
        return None
    original_mean = float(np.mean(x))
    x = x - original_mean
    t = np.arange(x.size, dtype=np.float64) / float(rate)
    max_harmonic = min(10, max(1, int((rate / 2.0) // max(freq, 1.0))))
    cols = [np.ones(x.size)]
    for k in range(1, max_harmonic + 1):
        cols.append(np.sin(2.0 * np.pi * k * freq * t))
        cols.append(np.cos(2.0 * np.pi * k * freq * t))
    design = np.column_stack(cols)
    coef, *_ = np.linalg.lstsq(design, x, rcond=None)
    amps = []
    for k in range(1, max_harmonic + 1):
        s = coef[1 + (k - 1) * 2]
        c = coef[2 + (k - 1) * 2]
        amps.append(float(math.hypot(s, c)))
    fundamental = amps[0] if amps else 0.0
    harmonics = math.sqrt(sum(a * a for a in amps[1:])) if len(amps) > 1 else 0.0
    residual = x - design @ coef
    thd = (harmonics / fundamental) if fundamental > 1e-12 else None
    return {
        "fundamental": fundamental,
        "thd": thd,
        "thd_db": (20.0 * math.log10(thd)) if thd and thd > 0 else None,
        "residual_rms": _rms(residual),
        "mean": original_mean,
    }


def _analyze_tone(down, freq, amp=12000.0, duration_s=0.35, skip=64):
    total = int(round(duration_s * RATE))
    # Same phase as tools/baseline_measure.py tone measurements.
    left = _tone(freq, total, amp=amp, phase=0.0)
    right = _tone(freq, total, amp=amp, phase=0.0)
    payloads, _, _ = _feed_chunks(down, left, right, HOP)
    frames = _frames_of(payloads).astype(np.float64)
    skip_frames = min(int(skip), max(0, len(frames) // 4))
    segment = frames[skip_frames:, 0]
    rms = _rms(segment)
    ideal = (amp / math.sqrt(2.0)) / 256.0
    gain_db = (20.0 * math.log10(rms / ideal)
               if rms > 0.0 and ideal > 0.0 else None)
    fit = _fit_tone(segment, OUT_RATE, freq)
    return {
        "frames": frames,
        "skip": skip_frames,
        "rms": rms,
        "ideal_rms": ideal,
        "gain_db": gain_db,
        "fit": fit,
        "thd_db": fit["thd_db"] if fit else None,
        "residual_rms": fit["residual_rms"] if fit else None,
        "dc_offset": fit["mean"] if fit else None,
        "payloads": payloads,
    }


def _fixed_sine():
    n = np.arange(512)
    left = np.rint(
        12000.0 * np.sin(2.0 * np.pi * 440.0 * n / 48000.0 + 0.1)
    ).astype(np.int16)
    right = np.rint(
        9000.0 * np.sin(2.0 * np.pi * 660.0 * n / 48000.0 + 0.7)
    ).astype(np.int16)
    return left, right


def _fixed_chirp():
    n = np.arange(512)
    t = n / 48000.0
    duration = 512.0 / 48000.0
    phase = 2.0 * np.pi * (
        50.0 * t + 0.5 * (2000.0 - 50.0) / duration * t * t
    )
    left = np.rint(15000.0 * np.sin(phase)).astype(np.int16)
    right = np.rint(12000.0 * np.sin(phase + 0.5)).astype(np.int16)
    return left, right


def _fixed_low_level():
    n = np.arange(512)
    left = np.rint(
        400.0 * np.sin(2.0 * np.pi * 100.0 * n / 48000.0)
    ).astype(np.int16)
    right = np.rint(
        300.0 * np.sin(2.0 * np.pi * 100.0 * n / 48000.0 + 0.4)
    ).astype(np.int16)
    return left, right


def _fixed_partial():
    n = np.arange(200)
    left = np.rint(
        8000.0 * np.sin(2.0 * np.pi * 100.0 * n / 48000.0 + 0.2)
    ).astype(np.int16)
    right = np.rint(
        6000.0 * np.sin(2.0 * np.pi * 150.0 * n / 48000.0 + 0.9)
    ).astype(np.int16)
    return left, right


def _round_half_away_ref(value: int) -> int:
    if value >= 0:
        return (value + (1 << 30)) >> 31
    return -((-value + (1 << 30)) >> 31)


def _reference_decimated_acc(stereo: np.ndarray) -> np.ndarray:
    """Independent Q1.23 causal FIR/16 decimator accumulator reference."""
    h = np.asarray(fir.HAPTIC_FIR_COEFFS_Q23, dtype=np.int64)
    frames = stereo.shape[0]
    n_out = frames // 16
    acc = np.empty((n_out, 2), dtype=np.int64)
    for channel in range(2):
        conv = np.convolve(stereo[:, channel].astype(np.int64), h)
        acc[:, channel] = conv[15:frames:16]
    return acc


class QualityHapticDownsamplerTests(unittest.TestCase):
    def test_constructor_validation_modes_seed_and_gating_decoupling(self):
        down = bc.QualityHapticDownsampler()
        try:
            self.assertEqual(down.input_rate, 48000)
            self.assertEqual(down.output_rate, 3000)
            self.assertEqual(down.dither, "none")
            self.assertEqual(down.noise_shaping, "none")
            self.assertEqual(down.dither_seed, 0x5D5EED)
            self.assertEqual(down.GROUP_DELAY_SAMPLES, 255.5)
            self.assertEqual(down.GROUP_DELAY_MS, 5.323)
            self.assertEqual(down.FIR_TAPS, 512)
            self.assertEqual(down.FIR_PHASES, 16)
            self.assertEqual(down.FIR_TAPS_PER_PHASE, 32)
            self.assertEqual(down.INPUT_FRAMES, 512)
            self.assertEqual(down.OUTPUT_FRAMES, 32)
            self.assertEqual(down.PAYLOAD_BYTES, 64)
            self.assertFalse(down.closed)
            # ADR-0005: gating stays in BtStreamPipeline, not the codec.
            self.assertFalse(hasattr(down, "input_active"))
            self.assertFalse(hasattr(down, "output_all_zero"))
            left, right = down._initial_rng
            self.assertTrue(0 < left <= 0xFFFFFFFF)
            self.assertTrue(0 < right <= 0xFFFFFFFF)
        finally:
            down.close()

        bad_rates = (
            (48000, 45000),
            (44100, 3000),
            (96000, 3000),
            (48000, 6000),
            (0, 3000),
            (-48000, 3000),
            (48000.5, 3000),
            (True, 3000),
            ("48000", 3000),
            (48000, None),
        )
        for in_rate, out_rate in bad_rates:
            with self.subTest(in_rate=in_rate, out_rate=out_rate):
                with self.assertRaises(ValueError):
                    bc.QualityHapticDownsampler(in_rate, out_rate)

        for bad_dither in ("TPDF", "first_order", None, "", 0):
            with self.subTest(dither=bad_dither):
                with self.assertRaises(ValueError):
                    bc.QualityHapticDownsampler(dither=bad_dither)
        for bad_ns in ("second_order", "tpdf", None, "", 1):
            with self.subTest(noise_shaping=bad_ns):
                with self.assertRaises(ValueError):
                    bc.QualityHapticDownsampler(noise_shaping=bad_ns)

        for bad_seed in (True, False, -1, 1.0, "1", None, 0x100000000,
                         [1]):
            with self.subTest(seed=bad_seed):
                with self.assertRaises(ValueError):
                    bc.QualityHapticDownsampler(
                        dither="tpdf", dither_seed=bad_seed
                    )

        seed_zero = bc.QualityHapticDownsampler(
            dither="tpdf", dither_seed=0)
        seed_default = bc.QualityHapticDownsampler(
            dither="tpdf", dither_seed=0x5D5EED)
        seed_one = bc.QualityHapticDownsampler(
            dither="tpdf", dither_seed=1)
        seed_max = bc.QualityHapticDownsampler(
            dither="tpdf", dither_seed=0xFFFFFFFF)
        try:
            self.assertEqual(seed_zero.dither_seed, 0x5D5EED)
            self.assertEqual(seed_one.dither_seed, 1)
            self.assertEqual(seed_max.dither_seed, 0xFFFFFFFF)
            left, right = _fixed_sine()
            p_zero = seed_zero.feed(left, right)
            p_default = seed_default.feed(left, right)
            p_one = seed_one.feed(left, right)
            p_max = seed_max.feed(left, right)
            self.assertEqual(p_zero, p_default)
            self.assertNotEqual(p_one, p_max)
            self.assertNotEqual(p_zero, p_one)
            for instance in (seed_zero, seed_one, seed_max):
                rng_l, rng_r = instance._rng_state
                self.assertTrue(0 < rng_l <= 0xFFFFFFFF)
                self.assertTrue(0 < rng_r <= 0xFFFFFFFF)
        finally:
            for instance in (seed_zero, seed_default, seed_one, seed_max):
                instance.close()

        for dither, ns in (
            ("none", "none"),
            ("tpdf", "none"),
            ("none", "first_order"),
            ("tpdf", "first_order"),
        ):
            with self.subTest(dither=dither, noise_shaping=ns):
                q = bc.QualityHapticDownsampler(
                    dither=dither, noise_shaping=ns
                )
                q.close()

    def test_fir_constants_checksum_design_metrics_and_generator(self):
        h = np.asarray(fir.HAPTIC_FIR_COEFFS_Q23, dtype=np.int32)
        self.assertEqual(h.shape, (512,))
        self.assertEqual(fir.FIR_TAPS, 512)
        self.assertEqual(fir.PHASE_COUNT, 16)
        self.assertEqual(fir.TAPS_PER_PHASE, 32)
        self.assertEqual(fir.KAISER_BETA, 5.65)
        self.assertEqual(fir.CUTOFF_HZ, 1200)
        self.assertEqual(fir.GROUP_DELAY_SAMPLES, 255.5)
        self.assertEqual(fir.GROUP_DELAY_MS, 5.323)
        self.assertEqual((fir.FIR_TAPS - 1) / 2.0, 255.5)
        self.assertAlmostEqual(
            fir.GROUP_DELAY_SAMPLES / RATE * 1000.0, 5.323, places=3)
        self.assertEqual(fir.COEFF_BITS, 23)
        self.assertEqual(fir.COEFF_SCALE, 1 << 23)
        self.assertTrue(np.array_equal(h, h[::-1]))
        self.assertLessEqual(abs(int(h.sum()) - (1 << 23)), 64)
        # Independent group-delay checks: symmetric linear-phase impulse
        # response center/centroid at 255.5 and low-frequency phase slope.
        center = float(
            np.sum(np.arange(512, dtype=np.float64) * np.abs(h))
            / np.sum(np.abs(h))
        )
        self.assertAlmostEqual(center, 255.5, places=9)
        self.assertEqual(int(np.argmax(h)), 255)
        self.assertEqual(int(h[255]), int(h[256]))
        n = np.arange(512, dtype=np.float64)
        response_50 = np.sum(
            (h.astype(np.float64) / float(fir.COEFF_SCALE))
            * np.exp(-2j * np.pi * 50.0 * n / RATE)
        )
        phase_delay = -np.angle(response_50) / (2.0 * np.pi * 50.0 / RATE)
        self.assertAlmostEqual(phase_delay, 255.5, places=6)

        expected_checksum = (
            "22f301df1864d09eebfdab2cb1fc2b669a5fb1b98572703dd341fb3f99b1af60"
        )
        self.assertEqual(fir.COEFF_CHECKSUM_SHA256, expected_checksum)
        self.assertEqual(fir.COEFF_CHECKSUM, expected_checksum)
        self.assertEqual(fir.coefficients_checksum(h), expected_checksum)
        self.assertEqual(
            _sha256(h.astype("<i4").tobytes()), expected_checksum)

        phases = fir.phases_q23()
        self.assertEqual(phases.shape, (16, 32))
        for p in range(16):
            for j in range(32):
                self.assertEqual(int(phases[p, j]), int(h[16 * j + p]))

        # Passband 0..1000 Hz ripple <= 0.1 dB, relative to 100 Hz <= 1.5 dB.
        pass_freqs = np.linspace(0.0, 1000.0, 1001)
        pass_db = fir.frequency_response_db(pass_freqs, h)
        self.assertLessEqual(float(np.max(pass_db) - np.min(pass_db)), 0.1)
        at_100 = float(fir.frequency_response_db([100.0], h)[0])
        self.assertLessEqual(float(np.max(np.abs(pass_db - at_100))), 1.5)
        # Stopband >= 1400 Hz is attenuated by at least 60 dB.
        stop_freqs = np.linspace(1400.0, RATE / 2.0, 2001)
        stop_db = fir.frequency_response_db(stop_freqs, h)
        self.assertLessEqual(float(np.max(stop_db)), -60.0)
        at_1400 = float(fir.frequency_response_db([1400.0], h)[0])
        self.assertLessEqual(at_1400, -60.0)

        # Offline generator --check validates the checked-in constant table.
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "gen_haptic_fir.py"),
                "--check",
                "--json",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["problems"], [])
        self.assertEqual(
            report["metrics"]["checksum_sha256"], expected_checksum)
        self.assertLessEqual(report["metrics"]["passband_ripple_db"], 0.1)
        self.assertGreaterEqual(
            report["metrics"]["stopband_attenuation_db"], 60.0)

    def test_quality_spectrum_tone_response_and_group_delay(self):
        # Steady-state time-domain passband/stopband behavior.
        q100 = _analyze_tone(bc.QualityHapticDownsampler(), 100.0)
        q1000 = _analyze_tone(bc.QualityHapticDownsampler(), 1000.0)
        self.assertIsNotNone(q100["gain_db"])
        self.assertIsNotNone(q1000["gain_db"])
        quality_rel_1000 = q1000["gain_db"] - q100["gain_db"]
        self.assertLessEqual(abs(quality_rel_1000), 0.2)

        l100 = _analyze_tone(bc.HapticDownsampler(), 100.0)
        l1000 = _analyze_tone(bc.HapticDownsampler(), 1000.0)
        self.assertIsNotNone(l100["gain_db"])
        self.assertIsNotNone(l1000["gain_db"])
        legacy_rel_1000 = l1000["gain_db"] - l100["gain_db"]
        self.assertGreater(quality_rel_1000, legacy_rel_1000 + 1.0)

        # Above 1400 Hz the quantized output is below 60 dB of a full tone.
        for freq in (1400.0, 1500.0, 2000.0):
            stats = _analyze_tone(
                bc.QualityHapticDownsampler(), freq, duration_s=0.35)
            ideal = stats["ideal_rms"]
            self.assertLessEqual(
                stats["rms"], ideal * 10.0 ** (-60.0 / 20.0),
                msg=f"freq={freq} rms={stats['rms']}",
            )
            self.assertLessEqual(
                float(fir.frequency_response_db([freq])[0]), -60.0)

    def test_quality_thd_dc_and_low_level_gain_beat_legacy_current_spec(self):
        # Honest scope: THD improves and low-level gain is closer to ideal;
        # residual/noise-floor RMS is currently worse (see the dedicated test
        # below), so this test makes no noise-floor-improvement claim.
        q100 = _analyze_tone(
            bc.QualityHapticDownsampler(), 100.0, duration_s=0.5)
        l100 = _analyze_tone(
            bc.HapticDownsampler(), 100.0, duration_s=0.5)
        self.assertIsNotNone(q100["thd_db"])
        self.assertIsNotNone(l100["thd_db"])
        self.assertLess(q100["thd_db"], l100["thd_db"] - 0.2)
        self.assertGreater(q100["residual_rms"], 0.0)
        self.assertGreater(l100["residual_rms"], 0.0)
        self.assertLessEqual(abs(q100["dc_offset"]), 1.0)

        for amp in (256.0, 512.0, 1024.0):
            with self.subTest(amplitude=amp):
                q = _analyze_tone(
                    bc.QualityHapticDownsampler(),
                    100.0, amp=amp, duration_s=0.35)
                legacy = _analyze_tone(
                    bc.HapticDownsampler(),
                    100.0, amp=amp, duration_s=0.35)
                ideal = q["ideal_rms"]
                self.assertGreaterEqual(q["rms"], 0.0)
                self.assertGreaterEqual(legacy["rms"], 0.0)
                # Quality output RMS is closer to the ideal S8 amplitude.
                self.assertLess(
                    abs(q["rms"] - ideal),
                    abs(legacy["rms"] - ideal),
                    msg=f"amp={amp} q={q['rms']} leg={legacy['rms']}",
                )
                if amp >= 512.0:
                    self.assertIsNotNone(q["thd_db"])
                    self.assertIsNotNone(legacy["thd_db"])
                    self.assertLess(q["thd_db"], legacy["thd_db"] - 0.5)
                else:
                    # Legacy truncation wipes out this low-level tone.
                    self.assertEqual(legacy["rms"], 0.0)
                    self.assertGreater(q["rms"], 0.0)
                self.assertLessEqual(abs(q["dc_offset"]), 1.5)

    def test_quality_residual_noise_is_worse_than_legacy_current_spec(self):
        # This is a known property of the frozen ADR-0015 fixed-point spec
        # (round-half-away, dither/NS off): rounding lowers THD but raises
        # broadband residual/noise-floor RMS compared with legacy truncation.
        # Keep this assertion explicit so no test or report claims noise
        # floor improvement.
        q100 = _analyze_tone(
            bc.QualityHapticDownsampler(), 100.0, duration_s=0.5)
        l100 = _analyze_tone(
            bc.HapticDownsampler(), 100.0, duration_s=0.5)
        self.assertGreater(q100["residual_rms"], 0.0)
        self.assertGreater(l100["residual_rms"], 0.0)
        self.assertGreater(q100["residual_rms"], l100["residual_rms"])
        # Low-level 512/1024 S16 also shows the same residual relationship.
        for amp in (512.0, 1024.0):
            with self.subTest(amplitude=amp):
                q = _analyze_tone(
                    bc.QualityHapticDownsampler(), 100.0, amp=amp,
                    duration_s=0.35)
                legacy = _analyze_tone(
                    bc.HapticDownsampler(), 100.0, amp=amp,
                    duration_s=0.35)
                self.assertGreater(q["residual_rms"], 0.0)
                self.assertGreater(legacy["residual_rms"], 0.0)
                self.assertGreater(q["residual_rms"],
                                   legacy["residual_rms"])

    def test_packet_cadence_chunk_phase_and_first_packet_alignment(self):
        # N < 512 produces no packet; 512 frames -> 32 frames / 64 bytes.
        zeros = np.zeros(511, dtype=np.int16)
        down = bc.QualityHapticDownsampler()
        self.assertEqual(down.feed(zeros, zeros), [])
        one = bc.QualityHapticDownsampler()
        block_zero = np.zeros(512, dtype=np.int16)
        out = one.feed(block_zero, block_zero)
        self.assertEqual(len(out), 1)
        self.assertEqual(len(out[0]), 64)
        self.assertEqual(len(one.feed(block_zero, block_zero)), 1)

        # 48-frame blocks: first packet is produced on call 11 (528 frames).
        long_left = _tone(440.0, 48 * 500, amp=9000.0)
        long_right = _tone(660.0, 48 * 500, amp=7000.0, phase=0.4)
        payloads48, calls48, first48 = _feed_chunks(
            bc.QualityHapticDownsampler(), long_left, long_right, 48)
        self.assertEqual(calls48, 500)
        self.assertEqual(first48, 11)
        self.assertEqual(len(payloads48), 48 * 500 // 512)
        self.assertTrue(all(len(p) == 64 for p in payloads48))

        # Chunk sizes 48/100/480/512 are phase-continuous and byte-identical.
        total = 24000
        base_left = _tone(440.0, total, amp=8000.0)
        base_right = _tone(660.0, total, amp=7000.0, phase=0.4)
        expected_packets = total // 512
        old_formula = (total * 15 // 16) // 480
        self.assertEqual(expected_packets, old_formula)
        digests = {}
        first_calls = {}
        for chunk in (48, 100, 480, 512):
            with self.subTest(chunk=chunk):
                payloads, calls, first_call = _feed_chunks(
                    bc.QualityHapticDownsampler(),
                    base_left, base_right, chunk)
                self.assertTrue(all(len(p) == 64 for p in payloads))
                self.assertEqual(len(payloads), expected_packets)
                self.assertEqual(len(b"".join(payloads)),
                                 expected_packets * 64)
                digests[chunk] = _sha256(b"".join(payloads))
                first_calls[chunk] = first_call
        self.assertEqual(len(set(digests.values())), 1)
        self.assertEqual(first_calls[48], 11)
        self.assertEqual(first_calls[100], 6)
        self.assertEqual(first_calls[480], 2)
        self.assertEqual(first_calls[512], 1)

        # The old and new packet-count formulas agree for arbitrary N.
        for n in (0, 1, 47, 200, 511, 512, 513, 528, 1024, 24000, 48000):
            self.assertEqual(n // 512, (n * 15 // 16) // 480, msg=n)

        # feed returns list[bytes], rejects mismatched lengths, accepts [].
        q = bc.QualityHapticDownsampler()
        self.assertEqual(q.feed([], []), [])
        with self.assertRaises(ValueError):
            q.feed(np.zeros(4, dtype=np.int16),
                   np.zeros(5, dtype=np.int16))
        self.assertIsInstance(out, list)
        self.assertTrue(all(isinstance(item, bytes) for item in out))

    def test_streaming_matches_causal_convolve_reference(self):
        rng = np.random.default_rng(20261224)
        frames = 1024
        stereo = rng.integers(-24000, 24000, size=(frames, 2),
                              dtype=np.int16)
        h = np.asarray(fir.HAPTIC_FIR_COEFFS_Q23, dtype=np.int64)

        # Independent reference: full causal convolution with zero history,
        # decimated at n = 16*m + 15, acc / 2^31 round-half-away, clamp S8.
        acc = np.zeros((frames // 16, 2), dtype=np.int64)
        for channel in (0, 1):
            conv = np.convolve(stereo[:, channel].astype(np.int64), h)
            acc[:, channel] = conv[15:frames:16]
        expected = np.empty_like(acc, dtype=np.int8)
        for i in range(acc.shape[0]):
            for channel in range(2):
                value = int(acc[i, channel])
                q = ((value + (1 << 30)) >> 31) if value >= 0 else (
                    -((-value + (1 << 30)) >> 31))
                expected[i, channel] = max(-128, min(127, q))

        single = bc.QualityHapticDownsampler().feed(
            stereo[:, 0], stereo[:, 1])
        self.assertEqual(len(single), 2)
        got = _frames_of(single)
        np.testing.assert_array_equal(got, expected)

        # Irregular streaming chunks produce the exact same bytes.
        chunks = [1, 7, 15, 16, 31, 48, 100, 133, 200, 480]
        stream = bc.QualityHapticDownsampler()
        pos = 0
        index = 0
        irregular = []
        while pos < frames:
            size = min(chunks[index % len(chunks)], frames - pos)
            index += 1
            irregular.extend(stream.feed(
                stereo[pos:pos + size, 0], stereo[pos:pos + size, 1]))
            pos += size
        self.assertEqual(b"".join(irregular), b"".join(single))

        # float/int list input behavior follows _stereo_pair.
        left_f = np.linspace(-0.8, 0.8, 512, dtype=np.float32)
        right_f = np.linspace(0.7, -0.7, 512, dtype=np.float32)
        stereo_i = bc._stereo_pair(left_f, right_f)
        via_float = bc.QualityHapticDownsampler().feed(left_f, right_f)
        via_int = bc.QualityHapticDownsampler().feed(
            stereo_i[:, 0], stereo_i[:, 1])
        self.assertEqual(via_float, via_int)
        int_lists = bc.QualityHapticDownsampler().feed([1, 2, 3], [4, 5, 6])
        int_arrays = bc.QualityHapticDownsampler().feed(
            np.array([1, 2, 3], dtype=np.int16),
            np.array([4, 5, 6], dtype=np.int16))
        self.assertEqual(int_lists, int_arrays)

    def test_golden_payload_sha256_vectors(self):
        sine_l, sine_r = _fixed_sine()
        chirp_l, chirp_r = _fixed_chirp()
        low_l, low_r = _fixed_low_level()
        zero = np.zeros(512, dtype=np.int16)
        partial_l, partial_r = _fixed_partial()

        golden = (
            ("sine", sine_l, sine_r,
             "e7bf46dfc228b641dfdb6434e38e5800545f95a423f46158ff1091eaf3311a2e"),
            ("chirp", chirp_l, chirp_r,
             "c0965b2948eba64e4182ff7ae4925b5ddf34f1c7438adbd338ebb5d89edc1de2"),
            ("low_level", low_l, low_r,
             "26bb0937153342a5d6c440fbf9cc52e6475f69698f3aedf279f0ebe17fd93e6b"),
            ("zero", zero, zero,
             "f5a5fd42d16a20302798ef6ed309979b43003d2320d9f0e8ea9831a92759fb4b"),
        )
        for name, left, right, expected in golden:
            with self.subTest(case=name):
                down = bc.QualityHapticDownsampler()
                payloads = down.feed(left, right)
                self.assertEqual(len(payloads), 1)
                self.assertEqual(len(payloads[0]), 64)
                self.assertEqual(_sha256(payloads[0]), expected)

        down = bc.QualityHapticDownsampler()
        self.assertEqual(down.feed(partial_l, partial_r), [])
        flushed = down.flush()
        self.assertEqual(len(flushed), 1)
        self.assertEqual(len(flushed[0]), 64)
        self.assertEqual(
            _sha256(flushed[0]),
            "355b41fe175817cf3c5dede5902db7dbf20faf8ea3d9a8133eabbe7b10d05551",
        )
        self.assertEqual(down.flush(), [])

        # Deterministic dither/NS golden payloads as well.
        dither_zero = bc.QualityHapticDownsampler(dither="tpdf")
        p = dither_zero.feed(zero, zero)
        self.assertEqual(
            _sha256(p[0]),
            "d72f537eea4cf2b8728ae7b59021a0b7f12330440dff704ba55ead86c79a4085",
        )
        dither_ns = bc.QualityHapticDownsampler(
            dither="tpdf", noise_shaping="first_order")
        p = dither_ns.feed(sine_l, sine_r)
        self.assertEqual(
            _sha256(p[0]),
            "d66e1aabb6b9a5290fc62bd8b3ee4da42cc27a922bcae7deb785dfa3f913c812",
        )

    def test_round_half_away_extremes_and_clamp(self):
        half = 1 << 30
        tests = (
            (0, 0),
            (half - 1, 0),
            (half, 1),
            (3 * half, 2),
            (-(half - 1), 0),
            (-half, -1),
            (-3 * half, -2),
            (255 * half, 127),    # 127.5 -> 128 -> clamp 127
            (-257 * half, -128),  # -128.5 -> -129 -> clamp -128
            (1 << 40, 127),
            (-(1 << 40), -128),
        )
        values = np.array([v for v, _ in tests], dtype=np.int64)
        expected = np.array([e for _, e in tests], dtype=np.int8)
        np.testing.assert_array_equal(bc.quality_acc_to_s8(values), expected)
        # 1.5 -> 2 and -1.5 -> -2 verify away-from-zero, not half-even.
        self.assertEqual(int(bc.quality_acc_to_s8([3 * half])[0]), 2)
        self.assertEqual(int(bc.quality_acc_to_s8([-3 * half])[0]), -2)

        # Full-scale DC saturates at the final filtered frame.
        for value, expected_value in ((32767, 127), (-32768, -128)):
            wave = np.full(512, value, dtype=np.int16)
            payload = bc.QualityHapticDownsampler().feed(wave, wave)[0]
            frames = np.frombuffer(payload, dtype=np.int8).reshape(32, 2)
            self.assertEqual(int(frames[-1, 0]), expected_value)
            self.assertEqual(int(frames[-1, 1]), expected_value)
            self.assertGreaterEqual(int(frames.min()), -128)
            self.assertLessEqual(int(frames.max()), 127)

    def test_dither_noise_shaping_determinism_and_zero_input_rules(self):
        left, right = _fixed_sine()
        low_l, low_r = _fixed_low_level()
        zero = np.zeros(512, dtype=np.int16)

        base_a = bc.QualityHapticDownsampler().feed(left, right)
        base_b = bc.QualityHapticDownsampler().feed(left, right)
        self.assertEqual(base_a, base_b)
        self.assertNotEqual(base_a[0], bytes(64))

        tpdf_a = bc.QualityHapticDownsampler(dither="tpdf").feed(left, right)
        tpdf_b = bc.QualityHapticDownsampler(dither="tpdf").feed(left, right)
        self.assertEqual(tpdf_a, tpdf_b)
        self.assertNotEqual(tpdf_a, base_a)

        # Zero input: strictly zero only with dither/NS both none.
        zero_none = bc.QualityHapticDownsampler().feed(zero, zero)
        self.assertEqual(zero_none, [bytes(64)])
        zero_ns = bc.QualityHapticDownsampler(
            noise_shaping="first_order").feed(zero, zero)
        self.assertEqual(zero_ns, [bytes(64)])

        zero_tpdf = bc.QualityHapticDownsampler(dither="tpdf")
        # Many zero frames: TPDF range is at most +/-1 LSB before rounding,
        # so quantized output stays in {-1, 0, 1} and is not all zero.
        many_zero = np.zeros(512 * 8, dtype=np.int16)
        many_payloads = zero_tpdf.feed(many_zero, many_zero)
        many_frames = np.frombuffer(
            b"".join(many_payloads), dtype=np.int8)
        self.assertTrue(set(np.unique(many_frames)).issubset({-1, 0, 1}))
        self.assertGreater(int(np.count_nonzero(many_frames)), 0)
        # Per-channel RNG streams are decorrelated.
        stereo = many_frames.reshape(-1, 2)
        self.assertFalse(np.array_equal(stereo[:, 0], stereo[:, 1]))
        self.assertEqual(zero_tpdf.flush(), [])
        self.assertNotEqual(many_payloads[0], bytes(64))

        ns_only_a = bc.QualityHapticDownsampler(
            noise_shaping="first_order").feed(low_l, low_r)
        ns_only_b = bc.QualityHapticDownsampler(
            noise_shaping="first_order").feed(low_l, low_r)
        none_low = bc.QualityHapticDownsampler().feed(low_l, low_r)
        self.assertEqual(ns_only_a, ns_only_b)
        self.assertNotEqual(ns_only_a, none_low)

        ns_sine = bc.QualityHapticDownsampler(
            noise_shaping="first_order").feed(left, right)
        both_a = bc.QualityHapticDownsampler(
            dither="tpdf", noise_shaping="first_order").feed(left, right)
        both_b = bc.QualityHapticDownsampler(
            dither="tpdf", noise_shaping="first_order").feed(left, right)
        self.assertEqual(both_a, both_b)
        self.assertNotEqual(both_a, tpdf_a)
        self.assertNotEqual(both_a, ns_sine)

        # First-order error feedback is independent per channel and resets.
        q = bc.QualityHapticDownsampler(noise_shaping="first_order")
        q.feed(low_l, low_r)
        q.reset()
        self.assertEqual(q.feed(low_l, low_r), ns_only_a)

    def test_dither_channels_use_independent_rng_streams(self):
        for seed in (0, 1, 2, 3, 0x5D5EED, 0xFFFFFFFF):
            with self.subTest(seed=seed):
                probe = bc.QualityHapticDownsampler(
                    dither="tpdf", dither_seed=seed)
                left_state, right_state = probe._initial_rng
                self.assertTrue(0 < left_state <= 0xFFFFFFFF)
                self.assertTrue(0 < right_state <= 0xFFFFFFFF)
                self.assertNotEqual(left_state, right_state)
                # Catch the old bug where right was just xorshift(left): the
                # two states must not share contiguous draws at small offsets.
                state = left_state
                left_prefix = []
                for _ in range(1024):
                    state = bc._xorshift32_step(state)
                    left_prefix.append(state)
                self.assertNotIn(right_state, left_prefix)
                state = right_state
                right_prefix = []
                for _ in range(1024):
                    state = bc._xorshift32_step(state)
                    right_prefix.append(state)
                self.assertNotIn(left_state, right_prefix)

        down = bc.QualityHapticDownsampler(dither="tpdf")
        left_state, right_state = down._initial_rng
        # Large zero input isolates dither: each channel must consume its own
        # two-draw TPDF sequence, not a shared stream.
        zero = np.zeros(512 * 64, dtype=np.int16)
        payloads = down.feed(zero, zero)
        self.assertEqual(len(payloads), 64)
        frames = np.frombuffer(b"".join(payloads), dtype=np.int8).reshape(
            -1, 2).astype(np.float64)
        self.assertEqual(frames.shape, (64 * 32, 2))
        self.assertFalse(np.array_equal(frames[:, 0], frames[:, 1]))
        corr = float(np.corrcoef(frames[:, 0], frames[:, 1])[0, 1])
        self.assertLess(abs(corr), 0.1)

        # Independently replay each channel's own raw xorshift draws and
        # verify the full zero-input payload byte-for-byte.
        def draw(state):
            state = bc._xorshift32_step(state)
            first = (state >> 1) - 0x40000000
            state = bc._xorshift32_step(state)
            second = (state >> 1) - 0x40000000
            return first + second, state

        expected = np.empty((frames.shape[0], 2), dtype=np.int8)
        states = [left_state, right_state]
        for i in range(expected.shape[0]):
            for channel in (0, 1):
                dither_acc, states[channel] = draw(states[channel])
                quantized = _round_half_away_ref(dither_acc)
                expected[i, channel] = max(-128, min(127, quantized))
        self.assertEqual(b"".join(payloads), expected.tobytes())
        self.assertEqual(down._rng_state, states)

    def test_dither_tpdf_range_and_peak_to_peak_reference(self):
        down = bc.QualityHapticDownsampler(dither="tpdf")
        state = down._initial_rng[0]
        lsb_acc = 1 << 31
        half_lsb_acc = 1 << 30
        values = []
        components = []
        for _ in range(100000):
            s1 = bc._xorshift32_step(state)
            u1 = (s1 >> 1) - half_lsb_acc
            s2 = bc._xorshift32_step(s1)
            u2 = (s2 >> 1) - half_lsb_acc
            value, new_state = bc._xorshift32_tpdf_acc(state)
            self.assertEqual(new_state, s2)
            self.assertEqual(value, u1 + u2)
            # Two independent uniforms in [-0.5, +0.5) LSB = [-2^30, 2^30).
            self.assertGreaterEqual(u1, -half_lsb_acc)
            self.assertLess(u1, half_lsb_acc)
            self.assertGreaterEqual(u2, -half_lsb_acc)
            self.assertLess(u2, half_lsb_acc)
            values.append(value)
            components.append((u1, u2))
            state = new_state
        arr = np.asarray(values, dtype=np.int64)
        self.assertGreaterEqual(int(arr.min()), -lsb_acc)
        self.assertLess(int(arr.max()), lsb_acc)
        span = int(arr.max()) - int(arr.min())
        # TPDF sum is bounded by [-1, +1) LSB and spans ~2 LSB peak-to-peak.
        self.assertLessEqual(span, 2 * lsb_acc)
        self.assertGreaterEqual(span, int(1.95 * lsb_acc))
        self.assertLessEqual(int(arr.min()), int(-0.98 * lsb_acc))
        self.assertGreaterEqual(int(arr.max()), int(0.98 * lsb_acc))
        comps = np.asarray(components, dtype=np.int64)
        self.assertGreaterEqual(int(comps.min()), -half_lsb_acc)
        self.assertLess(int(comps.max()), half_lsb_acc)

    def test_noise_shaping_first_order_matches_independent_reference(self):
        rng = np.random.default_rng(20261225)
        # 1024 frames = two 512-frame packets, exercising cross-block state.
        frames = 1024
        stereo = rng.integers(-1200, 1201, size=(frames, 2),
                              dtype=np.int16)
        acc = _reference_decimated_acc(stereo)
        expected = np.empty(acc.shape, dtype=np.int8)
        error = [0, 0]
        for i in range(acc.shape[0]):
            for channel in (0, 1):
                pre = int(acc[i, channel]) + error[channel]
                q = _round_half_away_ref(pre)
                # First-order error feedback with coefficient exactly 1.0.
                error[channel] = pre - q * (1 << 31)
                expected[i, channel] = max(-128, min(127, q))
        down = bc.QualityHapticDownsampler(noise_shaping="first_order")
        payloads = down.feed(stereo[:, 0], stereo[:, 1])
        self.assertEqual(len(payloads), 2)
        got = np.frombuffer(b"".join(payloads), dtype=np.int8).reshape(-1, 2)
        np.testing.assert_array_equal(got, expected)
        none_payloads = bc.QualityHapticDownsampler().feed(
            stereo[:, 0], stereo[:, 1])
        self.assertNotEqual(b"".join(payloads), b"".join(none_payloads))

    def test_flush_reset_close_and_pipeline_close_semantics(self):
        left, right = _fixed_sine()
        fresh = bc.QualityHapticDownsampler()
        fresh_payload = fresh.feed(left, right)

        # flush() with no partial returns [] and resets history/state.
        q = bc.QualityHapticDownsampler()
        payload = q.feed(left, right)
        self.assertEqual(payload, fresh_payload)
        self.assertEqual(q.flush(), [])
        self.assertEqual(q.feed(left, right), fresh_payload)

        # flush() with dither resets the PRNG as well.
        qd = bc.QualityHapticDownsampler(dither="tpdf")
        zero = np.zeros(512, dtype=np.int16)
        first = qd.feed(zero, zero)
        self.assertEqual(qd.flush(), [])
        second = qd.feed(zero, zero)
        fresh_d = bc.QualityHapticDownsampler(dither="tpdf")
        self.assertEqual(first, fresh_d.feed(zero, zero))
        self.assertEqual(second, first)

        # Partial flush zero-pads exactly one final 64B payload then resets.
        partial_l, partial_r = _fixed_partial()
        qp = bc.QualityHapticDownsampler()
        self.assertEqual(qp.feed(partial_l, partial_r), [])
        flushed = qp.flush()
        self.assertEqual(len(flushed), 1)
        self.assertEqual(len(flushed[0]), 64)
        self.assertEqual(qp.flush(), [])
        self.assertEqual(qp.feed(left, right), fresh_payload)

        # Partial flush with dither also resets PRNG afterwards.
        qdp = bc.QualityHapticDownsampler(dither="tpdf")
        self.assertEqual(qdp.feed(partial_l, partial_r), [])
        self.assertEqual(len(qdp.flush()), 1)
        self.assertEqual(qdp.feed(zero, zero), first)

        # Partial flush of zero input remains all zero.
        qz = bc.QualityHapticDownsampler()
        self.assertEqual(qz.feed(np.zeros(200, dtype=np.int16),
                                 np.zeros(200, dtype=np.int16)), [])
        self.assertEqual(qz.flush(), [bytes(64)])

        # reset() clears ring/history/NS/PRNG and is idempotent.
        qr = bc.QualityHapticDownsampler()
        qr.feed(left[:200], right[:200])
        qr.reset()
        qr.reset()
        self.assertEqual(qr.feed(left, right), fresh_payload)
        qrd = bc.QualityHapticDownsampler(dither="tpdf")
        qrd.feed(left, right)
        qrd.feed(left[:100], right[:100])
        qrd.reset()
        self.assertEqual(qrd.feed(zero, zero), first)
        self.assertEqual(qrd.reset(), None)

        # close() is idempotent, releases buffers, and locks feed/flush.
        qc = bc.QualityHapticDownsampler()
        qc.feed(left[:100], right[:100])
        qc.close()
        qc.close()
        self.assertTrue(qc.closed)
        self.assertIsNone(qc._ring)
        self.assertIsNone(qc._hist)
        with self.assertRaises(RuntimeError):
            qc.feed(left, right)
        with self.assertRaises(RuntimeError):
            qc.feed([], [])
        with self.assertRaises(RuntimeError):
            qc.flush()
        self.assertIsNone(qc.reset())  # closed reset is a no-op

        with bc.QualityHapticDownsampler() as qctx:
            self.assertEqual(len(qctx.feed(left, right)), 1)
        self.assertTrue(qctx.closed)
        with self.assertRaises(RuntimeError):
            qctx.feed(left, right)

        # BtStreamPipeline.close reaches codec.close via getattr().
        from ds5.btstream import BtStreamPipeline

        class FakeReservoir:
            def __init__(self):
                self.closed = 0

            def feed(self, l, r):
                return []

            def reset(self):
                pass

            def close(self):
                self.closed += 1

        reservoir = FakeReservoir()
        codec = bc.QualityHapticDownsampler()
        pipeline = BtStreamPipeline(
            reservoir=reservoir, downsampler=codec)
        pipeline.close()
        self.assertTrue(codec.closed)
        self.assertEqual(reservoir.closed, 1)

    def test_cpu_hard_bounds_480_and_48_frame_feeds(self):
        rng = np.random.default_rng(20261224)
        total = 480 * 400
        left = rng.integers(-32768, 32768, size=total, dtype=np.int16)
        right = rng.integers(-32768, 32768, size=total, dtype=np.int16)

        # Warm up numpy/filter paths before timing.
        warm = bc.QualityHapticDownsampler()
        for start in range(0, 1024, 512):
            warm.feed(left[start:start + 512], right[start:start + 512])

        down480 = bc.QualityHapticDownsampler()
        times480 = []
        for start in range(0, total, 480):
            t0 = time.perf_counter()
            down480.feed(left[start:start + 480],
                         right[start:start + 480])
            times480.append((time.perf_counter() - t0) * 1000.0)
        arr480 = np.asarray(times480, dtype=np.float64)
        p95_480 = float(np.percentile(arr480, 95.0))
        p99_480 = float(np.percentile(arr480, 99.0))
        max_480 = float(np.max(arr480))
        print(
            "\n[QualityHapticDownsampler CPU] "
            f"480-frame calls={len(times480)} p95={p95_480:.4f}ms "
            f"p99={p99_480:.4f}ms max={max_480:.4f}ms"
        )
        self.assertLessEqual(p95_480, 0.5)
        self.assertLessEqual(p99_480, 1.0)
        self.assertLessEqual(max_480, 2.0)

        total48 = 48 * 1000
        left48 = left[:total48]
        right48 = right[:total48]
        down48 = bc.QualityHapticDownsampler()
        times48 = []
        for start in range(0, total48, 48):
            t0 = time.perf_counter()
            down48.feed(left48[start:start + 48],
                        right48[start:start + 48])
            times48.append((time.perf_counter() - t0) * 1000.0)
        arr48 = np.asarray(times48, dtype=np.float64)
        p95_48 = float(np.percentile(arr48, 95.0))
        print(
            "[QualityHapticDownsampler CPU] "
            f"48-frame calls={len(times48)} p95={p95_48:.4f}ms "
            f"max={float(np.max(arr48)):.4f}ms"
        )
        self.assertLessEqual(p95_48, 0.15)

    def test_legacy_haptic_downsampler_bytes_unchanged(self):
        sine_l, sine_r = _fixed_sine()
        chirp_l, chirp_r = _fixed_chirp()
        legacy = bc.HapticDownsampler()
        p = legacy.feed(sine_l, sine_r)
        self.assertEqual(len(p), 1)
        self.assertEqual(len(p[0]), 64)
        self.assertEqual(
            _sha256(p[0]),
            "1267d7c66f0c9ae96819015514c3f437c46513d617c391a56e646425aeabe9ff",
        )
        p = bc.HapticDownsampler().feed(chirp_l, chirp_r)
        self.assertEqual(
            _sha256(p[0]),
            "38aaeeaefe5fa8c8add22bfdd110775071765926772649bd62deacfbbf9f4121",
        )
        n = np.arange(1024)
        left = np.rint(
            12000.0 * np.sin(2.0 * np.pi * 440.0 * n / 48000.0 + 0.1)
        ).astype(np.int16)
        right = np.rint(
            9000.0 * np.sin(2.0 * np.pi * 660.0 * n / 48000.0 + 0.7)
        ).astype(np.int16)
        p = bc.HapticDownsampler().feed(left, right)
        self.assertEqual(len(p), 2)
        self.assertTrue(all(len(x) == 64 for x in p))
        self.assertEqual(
            _sha256(b"".join(p)),
            "63dabe8f53401b557cb46419c45b528f56a105b9dca985d187a410784a3afc73",
        )
        slow = bc.HapticDownsampler()
        zeros = np.zeros(480, dtype=np.int16)
        zero_payloads = []
        for _ in range(10):
            zero_payloads.extend(slow.feed(zeros, zeros))
        self.assertEqual(len(zero_payloads), 9)
        self.assertTrue(all(x == bytes(64) for x in zero_payloads))
        self.assertEqual(
            _sha256(b"".join(zero_payloads)),
            "1a0295f4bf5986c5f74eca9153a6a4cb10b073a01a76ba4a457fd862c78966a4",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
