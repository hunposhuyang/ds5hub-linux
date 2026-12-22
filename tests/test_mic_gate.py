"""Tests for the loudness-threshold noise gate in ds5.mic.

Run from the repository root with:
    .venv/bin/python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.config import DEFAULTS  # noqa: E402
from ds5.mic import MicBridge, MicDenoise  # noqa: E402

SR = 48000


def _rms(x):
    arr = np.asarray(x, dtype=np.float64)
    if arr.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(arr * arr)))


def _run(dn, x, block_size=480):
    return np.concatenate([
        dn.process(x[i:i + block_size])
        for i in range(0, len(x), block_size)
    ])


def _tone(duration, freq=1000.0, dbfs_rms=-20.0, sr=SR):
    n = int(round(duration * sr))
    t = np.arange(n, dtype=np.float64) / sr
    amp = np.sqrt(2.0) * 10.0 ** (dbfs_rms / 20.0)
    return (amp * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


def _faded_tone(duration, freq=1000.0, dbfs_rms=-20.0, fade_ms=5.0, sr=SR):
    n = int(round(duration * sr))
    t = np.arange(n, dtype=np.float64) / sr
    amp = np.sqrt(2.0) * 10.0 ** (dbfs_rms / 20.0)
    env = np.ones(n, dtype=np.float64)
    fade = max(1, int(round(fade_ms * 0.001 * sr)))
    ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(fade) / fade)
    env[:fade] = ramp
    env[-fade:] = ramp[::-1]
    return (amp * env * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


class MicGateTests(unittest.TestCase):
    def test_low_level_noise_gate_closed_attenuates_over_40db(self):
        rng = np.random.default_rng(11)
        noise_level = 10.0 ** (-60.0 / 20.0)
        x = rng.normal(0.0, noise_level, SR).astype(np.float32)
        dn = MicDenoise(strength=0.5, threshold_db=-45.0)
        y = _run(dn, x)
        self.assertTrue(np.all(np.isfinite(y)))
        rms_in = _rms(x)
        rms_out = _rms(y[SR // 2:])
        reduction_db = 20.0 * np.log10(
            (rms_in + 1e-15) / (rms_out + 1e-15))
        self.assertGreater(reduction_db, 40.0)
        self.assertFalse(dn._gate_open)

    def test_loud_tone_opens_gate_within_30ms(self):
        tone = _tone(0.5, freq=1000.0, dbfs_rms=-20.0)
        dn = MicDenoise(strength=0.5, threshold_db=-45.0)
        y = _run(dn, tone)
        window = y[int(0.030 * SR):int(0.060 * SR)]
        rms_in = _rms(tone)
        rms_out = _rms(window)
        self.assertTrue(dn._gate_open)
        self.assertGreater(rms_out, 0.5 * rms_in)
        self.assertGreater(rms_out, 0.02)

    def test_bursts_open_close_and_do_not_click(self):
        rng = np.random.default_rng(21)
        noise_level = 10.0 ** (-60.0 / 20.0)
        gap_len = int(1.0 * SR)
        gap = rng.normal(0.0, noise_level, gap_len).astype(np.float32)
        dn = MicDenoise(strength=0.5, threshold_db=-45.0)

        out_parts = []
        gap_checks = []
        for i in range(3):
            burst = _faded_tone(0.25, freq=1000.0, dbfs_rms=-20.0)
            y_burst = _run(dn, burst)
            out_parts.append(y_burst)
            self.assertTrue(dn._gate_open, f'burst {i} did not open gate')
            self.assertGreater(_rms(y_burst[len(y_burst) // 4:
                                           3 * len(y_burst) // 4]), 0.05)
            if i < 2:
                y_gap = _run(dn, gap)
                out_parts.append(y_gap)
                self.assertFalse(
                    dn._gate_open, f'gate stayed open after gap {i}')
                gap_checks.append(_rms(y_gap[gap_len // 2:]))

        y = np.concatenate(out_parts)
        self.assertTrue(np.all(np.isfinite(y)))
        for gap_tail in gap_checks:
            reduction_db = 20.0 * np.log10(
                (noise_level + 1e-15) / (gap_tail + 1e-15))
            self.assertGreater(reduction_db, 40.0)
        max_delta = float(np.max(np.abs(np.diff(y))))
        self.assertLess(max_delta, 0.05)

    def test_threshold_configurable_and_live_setter(self):
        tone35 = _tone(1.0, freq=1000.0, dbfs_rms=-35.0)
        rms_in = _rms(tone35)

        dn = MicDenoise(strength=0.5, threshold_db=-45.0)
        y_pass = _run(dn, tone35)
        self.assertGreater(_rms(y_pass[len(y_pass) // 2:]), 0.5 * rms_in)

        self.assertIs(dn.set_threshold_db(-25.0), dn)
        self.assertEqual(dn.threshold_db, -25.0)
        y_muted = _run(dn, tone35)
        self.assertLess(_rms(y_muted[3 * len(y_muted) // 4:]),
                        0.01 * rms_in)

    def test_gate_disabled_only_at_minus_80_boundary(self):
        self.assertFalse(MicDenoise(threshold_db=-80.0).gate_enabled)
        self.assertTrue(MicDenoise(threshold_db=-79.0).gate_enabled)
        self.assertTrue(MicDenoise(threshold_db=-38.0).gate_enabled)
        self.assertTrue(MicDenoise(
            threshold_db=np.nextafter(-80.0, 0.0)).gate_enabled)
        dn = MicDenoise(threshold_db=-80.0)
        dn.set_threshold_db(-79.0)
        self.assertTrue(dn.gate_enabled)
        dn.set_threshold_db(-80.0)
        self.assertFalse(dn.gate_enabled)
        dn.set_threshold_db(-80.0001)
        self.assertEqual(dn.threshold_db, -80.0)
        self.assertFalse(dn.gate_enabled)

    def test_threshold_api_clamps_and_disables(self):
        dn = MicDenoise()
        self.assertEqual(dn.threshold_db, -38.0)
        self.assertTrue(dn.gate_enabled)
        self.assertIs(dn.set_threshold_db(-80.0), dn)
        self.assertEqual(dn.threshold_db, -80.0)
        self.assertFalse(dn.gate_enabled)
        dn.set_threshold_db(-200.0)
        self.assertEqual(dn.threshold_db, -80.0)
        dn.set_threshold_db(50.0)
        self.assertEqual(dn.threshold_db, -10.0)
        self.assertTrue(dn.gate_enabled)

    def test_gate_applies_to_raw_input_when_denoise_disabled(self):
        rng = np.random.default_rng(17)
        noise_level = 10.0 ** (-60.0 / 20.0)
        noise = rng.normal(0.0, noise_level, SR).astype(np.float32)
        dn = MicDenoise(strength=0.5, enabled=False, threshold_db=-45.0)
        y_noise = _run(dn, noise)
        self.assertTrue(np.all(np.isfinite(y_noise)))
        reduction_db = 20.0 * np.log10(
            (_rms(noise) + 1e-15) / (_rms(y_noise[SR // 2:]) + 1e-15))
        self.assertGreater(reduction_db, 40.0)
        self.assertFalse(dn._gate_open)

        tone = _tone(0.5, freq=1000.0, dbfs_rms=-20.0)
        y_tone = _run(dn, tone)
        self.assertTrue(dn._gate_open)
        window = y_tone[int(0.030 * SR):int(0.060 * SR)]
        self.assertGreater(_rms(window), 0.5 * _rms(tone))
        self.assertGreater(_rms(window), 0.02)

    def test_denoise_disabled_gate_disabled_is_passthrough(self):
        rng = np.random.default_rng(19)
        x = rng.normal(0.0, 0.1, 1000).astype(np.float32)
        dn = MicDenoise(enabled=False, threshold_db=-80.0)
        y = dn.process(x)
        np.testing.assert_array_equal(y, x)

    def test_toggle_denoise_preserves_open_gate_state(self):
        tone = _tone(0.4, freq=1000.0, dbfs_rms=-20.0)
        dn = MicDenoise(strength=0.5, enabled=True, threshold_db=-45.0)
        _run(dn, tone[:int(0.2 * SR)])
        self.assertTrue(dn._gate_open)
        dn.set_enabled(False)
        self.assertTrue(dn._gate_open)
        y = _run(dn, tone)
        self.assertTrue(dn._gate_open)
        self.assertGreater(_rms(y[1000:]), 0.5 * _rms(tone))
        self.assertGreater(dn._gate_gain, 0.99)
        dn.set_enabled(True)
        self.assertTrue(dn._gate_open)
        y2 = _run(dn, tone)
        self.assertTrue(np.all(np.isfinite(y2)))
        self.assertTrue(dn._gate_open)

    def test_gate_disabled_at_minus_80_behaves_like_original(self):
        rng = np.random.default_rng(5)
        n = SR // 2
        t = np.arange(n, dtype=np.float64) / SR
        x = (0.05 * rng.normal(size=n)
             + 0.1 * np.sin(2.0 * np.pi * 1000.0 * t)).astype(np.float32)

        with mock.patch.object(
                MicDenoise, '_apply_gate', new=lambda self, block: block):
            ref_dn = MicDenoise(strength=0.5, threshold_db=-45.0)
            ref = _run(ref_dn, x)

        dn = MicDenoise(strength=0.5, threshold_db=-80.0)
        self.assertFalse(dn.gate_enabled)
        y = _run(dn, x)
        np.testing.assert_allclose(y, ref, rtol=0.0, atol=1e-6)

    def test_output_finite_and_bounded_with_irregular_blocks(self):
        rng = np.random.default_rng(99)
        n = SR
        t = np.arange(n, dtype=np.float64) / SR
        x = (0.9 * np.sin(2.0 * np.pi * 1000.0 * t)
             + 0.2 * rng.normal(size=n)).astype(np.float32)
        x[100] = np.nan
        x[101] = np.inf
        x[102] = -np.inf
        x[5000] = 2.0
        x[5001] = -2.0

        dn = MicDenoise(strength=0.5, threshold_db=-45.0)
        sizes = [100, 333, 480, 128, 777, 240, 512]
        out = []
        i = 0
        k = 0
        while i < n:
            size = sizes[k % len(sizes)]
            out.append(dn.process(x[i:i + size]))
            i += size
            k += 1
        y = np.concatenate(out)
        self.assertEqual(y.shape, x.shape)
        self.assertEqual(y.dtype, np.float32)
        self.assertTrue(np.all(np.isfinite(y)))
        self.assertGreaterEqual(float(np.min(y)), -1.0)
        self.assertLessEqual(float(np.max(y)), 1.0)


class MicBridgeGateApiTests(unittest.TestCase):
    def test_bridge_accepts_and_updates_threshold(self):
        bridge = MicBridge(source=None)
        self.assertEqual(bridge.denoise.threshold_db, -38.0)
        self.assertEqual(bridge.threshold_db, -38.0)
        self.assertIs(bridge.set_threshold_db(-35.0), bridge)
        self.assertEqual(bridge.denoise.threshold_db, -35.0)
        self.assertEqual(bridge.threshold_db, -35.0)
        bridge.set_threshold_db(-80.0)
        self.assertFalse(bridge.denoise.gate_enabled)
        bridge.stop()

    def test_config_default_present(self):
        self.assertEqual(DEFAULTS.get('mic_gate_threshold_db'), -55.0)


if __name__ == '__main__':
    unittest.main()
