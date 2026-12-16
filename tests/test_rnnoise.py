"""Tests for the optional RNNoise stage in ds5.rnnoise and ds5.mic.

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

from ds5 import rnnoise  # noqa: E402
from ds5.config import DEFAULTS  # noqa: E402
from ds5.mic import MicBridge, MicDenoise  # noqa: E402

SR = 48000


def _rms(x):
    arr = np.asarray(x, dtype=np.float64)
    return float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0


class RNNoiseWrapperTests(unittest.TestCase):
    def setUp(self):
        if not rnnoise.is_available():
            self.skipTest(f'librnnoise unavailable: {rnnoise.load_error()}')

    def test_white_noise_is_strongly_attenuated(self):
        rng = np.random.default_rng(123)
        noise = rng.normal(0.0, 0.05, SR).astype(np.float32)
        dn = rnnoise.RNNoiseDenoise()
        out = np.concatenate([
            dn.process(noise[i:i + 480])
            for i in range(0, len(noise), 480)
        ])
        self.assertEqual(out.shape, noise.shape)
        self.assertEqual(out.dtype, np.float32)
        self.assertTrue(np.all(np.isfinite(out)))
        self.assertGreaterEqual(float(np.min(out)), -1.0)
        self.assertLessEqual(float(np.max(out)), 1.0)
        self.assertLess(_rms(out[SR // 2:]), _rms(noise[SR // 2:]) * 0.2)

    def test_irregular_blocks_preserve_length_and_bounds(self):
        rng = np.random.default_rng(7)
        x = rng.normal(0.0, 0.1, 5000).astype(np.float32)
        x[10] = np.nan
        dn = rnnoise.RNNoiseDenoise()
        sizes = [100, 333, 480, 128, 777, 240, 512]
        out = []
        i = k = 0
        while i < len(x):
            n = sizes[k % len(sizes)]
            out.append(dn.process(x[i:i + n]))
            i += n
            k += 1
        y = np.concatenate(out)
        self.assertEqual(y.shape, x.shape)
        self.assertTrue(np.all(np.isfinite(y)))
        self.assertGreaterEqual(float(np.min(y)), -1.0)
        self.assertLessEqual(float(np.max(y)), 1.0)

    def test_prefill_prevents_zero_gaps_on_irregular_blocks(self):
        class IdentityLib:
            def rnnoise_create(self, model=None):
                return 1

            def rnnoise_destroy(self, state):
                pass

            def rnnoise_process_frame(self, state, out, inp):
                for i in range(rnnoise.FRAME_SIZE):
                    out[i] = inp[i]
                return 0.0

        with mock.patch.object(rnnoise, '_load',
                               return_value=(None, 'lib missing')):
            dn = rnnoise.RNNoiseDenoise()
        dn._lib = IdentityLib()
        dn._state = 1
        dn.available = True
        dn._pending = np.zeros(0, dtype=np.float32)
        dn._out = np.zeros(rnnoise.FRAME_SIZE, dtype=np.float32)

        rng = np.random.default_rng(11)
        x = rng.uniform(-0.4, 0.4, 3000).astype(np.float32)
        sizes = [480, 480, 64, 333, 128]
        out = []
        i = k = 0
        while i < len(x):
            n = sizes[k % len(sizes)]
            out.append(dn.process(x[i:i + n]))
            i += n
            k += 1
        y = np.concatenate(out)
        self.assertEqual(y.shape, x.shape)
        np.testing.assert_allclose(y[:rnnoise.FRAME_SIZE], 0.0, atol=1e-7)
        np.testing.assert_allclose(
            y[rnnoise.FRAME_SIZE:], x[:-rnnoise.FRAME_SIZE], atol=1e-4)
        dn._lib = None
        dn._state = None
        dn.available = False

    def test_missing_library_degrades_to_passthrough(self):
        x = np.linspace(-0.5, 0.5, 1000, dtype=np.float32)
        with mock.patch.object(rnnoise, '_load',
                               return_value=(None, 'lib missing')):
            dn = rnnoise.RNNoiseDenoise()
        self.assertFalse(dn.available)
        self.assertEqual(dn.error, 'lib missing')
        y = dn.process(x)
        np.testing.assert_array_equal(y, x)


class MicDenoiseRNNoiseTests(unittest.TestCase):
    def setUp(self):
        if not rnnoise.is_available():
            self.skipTest(f'librnnoise unavailable: {rnnoise.load_error()}')

    def test_independent_toggle_and_bypass(self):
        rng = np.random.default_rng(5)
        noise = rng.normal(0.0, 0.05, SR).astype(np.float32)
        dn = MicDenoise(enabled=False, threshold_db=-80.0, rnnoise=True)
        self.assertTrue(dn.rnnoise_available)
        self.assertTrue(dn.rnnoise_enabled)
        self.assertFalse(dn.enabled)
        out = np.concatenate([
            dn.process(noise[i:i + 480])
            for i in range(0, len(noise), 480)
        ])
        self.assertLess(_rms(out[SR // 2:]), _rms(noise[SR // 2:]) * 0.2)

        self.assertIs(dn.set_rnnoise_enabled(False), dn)
        self.assertFalse(dn.rnnoise_enabled)
        y = dn.process(noise)
        np.testing.assert_array_equal(y, noise)

    def test_spectral_toggle_does_not_change_rnnoise_flag(self):
        dn = MicDenoise(enabled=True, threshold_db=-80.0, rnnoise=True)
        dn.set_enabled(False)
        self.assertFalse(dn.enabled)
        self.assertTrue(dn.rnnoise_enabled)
        dn.set_rnnoise_enabled(False)
        self.assertFalse(dn.rnnoise_enabled)
        self.assertFalse(dn.enabled)


class RNNoiseConfigAndBridgeTests(unittest.TestCase):
    def test_config_default_present(self):
        self.assertIs(DEFAULTS.get('mic_rnnoise'), True)

    def test_bridge_accepts_and_updates_rnnoise(self):
        b = MicBridge(source=None, rnnoise=True)
        st = b.status()
        self.assertIn('rnnoise_enabled', st)
        self.assertIn('rnnoise_available', st)
        self.assertEqual(st['rnnoise_enabled'], st['rnnoise_available'])
        self.assertIs(b.set_rnnoise_enabled(False), b)
        self.assertFalse(b.rnnoise_enabled)
        self.assertFalse(b.status()['rnnoise_enabled'])
        b.stop()


if __name__ == '__main__':
    unittest.main()
