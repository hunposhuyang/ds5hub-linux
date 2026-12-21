"""Tests for the optional RNNoise stage in ds5.rnnoise and ds5.mic.

Run from the repository root with:
    .venv/bin/python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys
import tempfile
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


class _FakeFunction:
    def __init__(self, result=None):
        self.argtypes = None
        self.restype = None
        self._result = result

    def __call__(self, *args, **kwargs):
        return self._result


class _FakeLibrary:
    def __init__(self):
        self.rnnoise_create = _FakeFunction(1)
        self.rnnoise_destroy = _FakeFunction()
        self.rnnoise_process_frame = _FakeFunction(0.0)


class RNNoiseLibraryLoadingTests(unittest.TestCase):
    def _load_with(self, env_value, cdll_side_effect, found):
        env = dict(os.environ)
        if env_value is None:
            env.pop('DS5_LIB_DIR', None)
        else:
            env['DS5_LIB_DIR'] = env_value
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.multiple(
                    rnnoise, _loaded=False, _lib=None, _load_error=None,
                    _load_retry_at=0.0,
                    _load_retry_delay=rnnoise._LOAD_RETRY_MIN), \
                mock.patch.object(ctypes, 'CDLL',
                                  side_effect=cdll_side_effect), \
                mock.patch.object(ctypes.util, 'find_library',
                                  return_value=found):
            return rnnoise._load()

    def test_ds5_lib_dir_loads_absolute_candidates_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            so0 = os.path.join(os.path.abspath(tmp), 'librnnoise.so.0')
            so = os.path.join(os.path.abspath(tmp), 'librnnoise.so')
            fake = _FakeLibrary()
            calls = []

            def fake_cdll(path):
                calls.append(path)
                if path == so:
                    return fake
                raise OSError('not a valid library')

            lib, error = self._load_with(
                tmp, fake_cdll, '/system/librnnoise.so.0')

        self.assertIs(lib, fake)
        self.assertIsNone(error)
        self.assertEqual(calls, [so0, so])
        self.assertTrue(all(os.path.isabs(path) for path in calls))

    def test_ds5_lib_dir_multiple_dirs_order_dedupe_and_tolerance(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(os.path.abspath(tmp), 'first')
            second = os.path.join(os.path.abspath(tmp), 'second')
            missing = os.path.join(os.path.abspath(tmp), 'missing')
            env_value = os.pathsep.join([first, '', missing, second, first])
            calls = []

            def fake_cdll(path):
                calls.append(path)
                raise OSError('missing library')

            lib, error = self._load_with(env_value, fake_cdll, None)

        self.assertIsNone(lib)
        self.assertEqual(calls, [
            os.path.join(first, 'librnnoise.so.0'),
            os.path.join(first, 'librnnoise.so'),
            os.path.join(missing, 'librnnoise.so.0'),
            os.path.join(missing, 'librnnoise.so'),
            os.path.join(second, 'librnnoise.so.0'),
            os.path.join(second, 'librnnoise.so'),
            'librnnoise.so.0',
            'librnnoise.so',
        ])
        self.assertIsNotNone(error)
        self.assertIn('librnnoise.so.0', error)

    def test_transient_load_failure_is_retried_and_success_is_cached(self):
        fake = _FakeLibrary()
        available = {'value': False}
        calls = []
        clock = {'now': 100.0}

        def fake_cdll(path):
            calls.append(path)
            if not available['value']:
                raise OSError('library directory not ready')
            return fake

        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.multiple(
                    rnnoise, _loaded=False, _lib=None, _load_error=None,
                    _load_retry_at=0.0,
                    _load_retry_delay=rnnoise._LOAD_RETRY_MIN), \
                mock.patch.object(rnnoise.time, 'monotonic',
                                  side_effect=lambda: clock['now']), \
                mock.patch.object(ctypes, 'CDLL', side_effect=fake_cdll), \
                mock.patch.object(ctypes.util, 'find_library',
                                  return_value='/system/librnnoise.so.0'):
            lib1, error1 = rnnoise._load()
            self.assertIsNone(lib1)
            self.assertIsNotNone(error1)
            self.assertFalse(rnnoise._loaded)
            first_calls = len(calls)
            self.assertGreater(first_calls, 0)
            # Within the cooldown the cached failure is returned without
            # invoking find_library/CDLL again.
            lib_cached, error_cached = rnnoise._load()
            self.assertIsNone(lib_cached)
            self.assertEqual(error_cached, error1)
            self.assertEqual(len(calls), first_calls)
            available['value'] = True
            clock['now'] += rnnoise._LOAD_RETRY_MIN - 0.1
            lib_early, _ = rnnoise._load()
            self.assertIsNone(lib_early)
            self.assertEqual(len(calls), first_calls)
            clock['now'] += 0.2
            lib2, error2 = rnnoise._load()
            self.assertIs(lib2, fake)
            self.assertIsNone(error2)
            self.assertTrue(rnnoise._loaded)
            calls_after_success = len(calls)
            self.assertGreater(calls_after_success, first_calls)
            lib3, error3 = rnnoise._load()
            self.assertIs(lib3, fake)
            self.assertIsNone(error3)
            self.assertEqual(len(calls), calls_after_success)

    def test_failed_loads_back_off_and_refresh_retries_immediately(self):
        clock = {'now': 1000.0}
        calls = []

        def fake_cdll(path):
            calls.append(path)
            raise OSError('missing library')

        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.multiple(
                    rnnoise, _loaded=False, _lib=None, _load_error=None,
                    _load_retry_at=0.0,
                    _load_retry_delay=rnnoise._LOAD_RETRY_MIN), \
                mock.patch.object(rnnoise.time, 'monotonic',
                                  side_effect=lambda: clock['now']), \
                mock.patch.object(ctypes, 'CDLL', side_effect=fake_cdll), \
                mock.patch.object(ctypes.util, 'find_library',
                                  return_value=None):
            rnnoise._load()
            first = len(calls)
            self.assertGreater(first, 0)
            rnnoise._load()
            self.assertEqual(len(calls), first)
            clock['now'] += 5.0
            rnnoise._load()
            second = len(calls)
            self.assertGreater(second, first)
            # Backoff doubles to 10 s after the first retry.
            clock['now'] += 5.1
            rnnoise._load()
            self.assertEqual(len(calls), second)
            clock['now'] += 5.0
            rnnoise._load()
            third = len(calls)
            self.assertGreater(third, second)
            # Explicit refresh bypasses the cooldown without sleeping.
            rnnoise._load(refresh=True)
            self.assertGreater(len(calls), third)

    def test_disabled_mic_does_not_hammer_loader_within_cooldown(self):
        find_calls = []
        cdll_calls = []
        clock = {'now': 500.0}

        def fake_find(name):
            find_calls.append(name)
            return None

        def fake_cdll(name):
            cdll_calls.append(name)
            raise OSError('missing')

        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.multiple(
                    rnnoise, _loaded=False, _lib=None, _load_error=None,
                    _load_retry_at=0.0,
                    _load_retry_delay=rnnoise._LOAD_RETRY_MIN), \
                mock.patch.object(rnnoise.time, 'monotonic',
                                  side_effect=lambda: clock['now']), \
                mock.patch.object(ctypes, 'CDLL', side_effect=fake_cdll), \
                mock.patch.object(ctypes.util, 'find_library',
                                  side_effect=fake_find):
            dn = MicDenoise(enabled=False, threshold_db=-80.0, rnnoise=False)
            for _ in range(100):
                self.assertFalse(dn.rnnoise_available)
            self.assertEqual(len(find_calls), 1)
            self.assertEqual(len(cdll_calls), 2)

    def test_ds5_lib_dir_unset_or_empty_falls_back_to_system_lookup(self):
        for label, value in (('unset', None), ('empty', '')):
            with self.subTest(label=label):
                fake = _FakeLibrary()
                calls = []

                def fake_cdll(path):
                    calls.append(path)
                    return fake

                lib, error = self._load_with(
                    value, fake_cdll, '/usr/lib/librnnoise.so.0')
                self.assertIs(lib, fake)
                self.assertIsNone(error)
                self.assertEqual(calls, ['/usr/lib/librnnoise.so.0'])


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
