"""Tests for haptic profiles, config keys and mixer latency stats."""
from __future__ import annotations

import copy
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import haptic_profiles as hp  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.dsp import GRIP_PROFILE, HapticEngine  # noqa: E402
from ds5.haptic_mixer import HapticMixer  # noqa: E402
from ds5.event_proto import Event  # noqa: E402
from ds5.event_server import EventInbox  # noqa: E402


class HapticProfileTests(unittest.TestCase):
    def test_default_profile_matches_legacy_profile(self):
        resolved = hp.resolve_profile()
        self.assertEqual(resolved['floor_pct'], GRIP_PROFILE['floor_pct'])
        self.assertEqual(resolved['floor_ms'], GRIP_PROFILE['floor_ms'])
        self.assertEqual(resolved['span_hz'], GRIP_PROFILE['span_hz'])
        self.assertEqual(resolved['mask_floor'], GRIP_PROFILE['mask_floor'])
        self.assertEqual(resolved['onset'], GRIP_PROFILE['onset'])
        self.assertEqual(resolved['accent_db'], GRIP_PROFILE['accent_db'])
        self.assertEqual(resolved['bands'], GRIP_PROFILE['bands'])
        self.assertEqual(resolved['output_gain'], 1.0)

    def test_default_engine_output_is_identical(self):
        rng = np.random.default_rng(7)
        sig = rng.standard_normal((60, 480, 2)).astype(np.float32) * 0.08
        legacy = HapticEngine()
        profiled = HapticEngine(hp.resolve_profile())
        for i in range(len(sig)):
            a_l, a_r = legacy.process(sig[i, :, 0], sig[i, :, 1])
            b_l, b_r = profiled.process(sig[i, :, 0], sig[i, :, 1])
            np.testing.assert_array_equal(a_l, b_l)
            np.testing.assert_array_equal(a_r, b_r)

    def test_macro_parameters_change_band_gains_and_output(self):
        base = hp.resolve_profile()
        boosted = hp.resolve_profile(
            intensity=1.2, low_boost=2.0, detail_boost=0.5)
        self.assertGreater(boosted['bands'][0][3], base['bands'][0][3])
        self.assertLess(boosted['bands'][1][3], base['bands'][1][3])
        self.assertLess(boosted['bands'][2][3], base['bands'][2][3])
        self.assertAlmostEqual(boosted['output_gain'], 1.2)
        self.assertAlmostEqual(
            boosted['bands'][0][3] - base['bands'][0][3],
            20 * math.log10(2.0), places=6)

    def test_invalid_inputs_are_clamped_or_defaulted(self):
        clamped = hp.resolve_profile('nope', intensity=99, low_boost=1.0,
                                     detail_boost=float('nan'))
        self.assertEqual(clamped['bands'], GRIP_PROFILE['bands'])
        self.assertAlmostEqual(clamped['output_gain'], 1.5)
        low = hp.resolve_profile('default', intensity=-2, low_boost=0.0,
                                 detail_boost=99)
        self.assertEqual(low['output_gain'], 0.0)
        self.assertEqual(low['bands'][0][3], -120.0)
        self.assertLess(low['bands'][1][3], 100.0)
        high = hp.resolve_profile('default', intensity=99, low_boost=99)
        self.assertEqual(high['output_gain'], 1.5)

    def test_output_gain_is_monotonic_and_bounded(self):
        rng = np.random.default_rng(11)
        blocks = []
        for _ in range(60):
            blocks.append((
                (rng.standard_normal(480) * 0.06).astype(np.float32),
                (rng.standard_normal(480) * 0.06).astype(np.float32)))
        peaks = []
        for gain in (0.0, 0.5, 1.0, 1.5):
            eng = HapticEngine(hp.resolve_profile(intensity=gain))
            peak = 0.0
            for left, right in blocks:
                wl, wr = eng.process(left, right)
                peak = max(peak, float(np.max(np.abs(wl))),
                           float(np.max(np.abs(wr))))
                self.assertTrue(np.isfinite(wl).all())
                self.assertTrue(np.isfinite(wr).all())
                self.assertLessEqual(float(np.max(np.abs(wl))), 1.0)
                self.assertLessEqual(float(np.max(np.abs(wr))), 1.0)
            peaks.append(peak)
        self.assertEqual(peaks[0], 0.0)
        self.assertLess(peaks[1], peaks[2])
        self.assertLess(peaks[2], peaks[3])


class HapticConfigTests(unittest.TestCase):
    def test_new_defaults_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            cfg = Config(path)
            self.assertEqual(cfg.get('haptic_preset'), 'default')
            self.assertEqual(cfg.get('haptic_intensity'), 1.0)
            self.assertEqual(cfg.get('haptic_low_boost'), 1.0)
            self.assertEqual(cfg.get('haptic_detail_boost'), 1.0)
            from ds5.config import _sanitize_value
            self.assertEqual(_sanitize_value('haptic_intensity', 5.0), 1.5)
            self.assertEqual(_sanitize_value('haptic_low_boost', -2), 0.0)
            self.assertEqual(_sanitize_value('haptic_preset', 'soft'), 'default')
            self.assertEqual(_sanitize_value('haptic_detail_boost', float('nan')), 1.0)
            Path(path).write_text(
                '{"haptic_intensity": 9.0, "haptic_preset": "soft"}')
            loaded = Config(path)
            self.assertEqual(loaded.get('haptic_intensity'), 1.5)
            self.assertEqual(loaded.get('haptic_preset'), 'default')

    def test_config_signature_changes(self):
        class Cfg:
            def __init__(self, **kw):
                self.d = kw

            def get(self, key, default=None):
                return self.d.get(key, default)

        base = Cfg(haptic_preset='default', haptic_intensity=1.0,
                   haptic_low_boost=1.0, haptic_detail_boost=1.0)
        self.assertEqual(hp.config_signature(base), hp.config_signature(base))
        changed = Cfg(haptic_preset='default', haptic_intensity=1.1,
                      haptic_low_boost=1.0, haptic_detail_boost=1.0)
        self.assertNotEqual(hp.config_signature(base), hp.config_signature(changed))
        self.assertEqual(hp.resolve_from_config(changed)['output_gain'], 1.1)


class HapticProfileValidationTests(unittest.TestCase):
    def _base(self):
        return hp.validate_profile(hp.BASE_GRIP_PROFILE)

    def test_default_profile_is_validated_normalized_and_deep_copied(self):
        raw = copy.deepcopy(hp.BASE_GRIP_PROFILE)
        raw_before = copy.deepcopy(raw)
        validated = hp.validate_profile(raw)
        self.assertEqual(raw, raw_before)
        self.assertEqual(set(validated), {
            'floor_pct', 'floor_ms', 'span_hz', 'mask_floor', 'onset',
            'accent_db', 'bands', 'output_gain'})
        self.assertIsInstance(validated['bands'], list)
        self.assertEqual(len(validated['bands']), 3)
        for band in validated['bands']:
            self.assertIsInstance(band, tuple)
            self.assertEqual(len(band), 6)
            for value in band:
                self.assertIsInstance(value, float)
        self.assertEqual(validated['bands'], hp.BASE_GRIP_PROFILE['bands'])
        self.assertEqual(validated['output_gain'], 1.0)
        # Deep copy: mutating the returned profile cannot touch the input.
        validated['floor_pct'] = 99.0
        validated['bands'][0] = (0.0, 1.0, 0.0, 0.0, 1.0, 1.0)
        self.assertEqual(raw, raw_before)
        again = hp.validate_profile(hp.BASE_GRIP_PROFILE)
        self.assertEqual(again['floor_pct'], 30.0)
        self.assertEqual(again['bands'][0], (120.0, 2000.0, -35.0, 9.0, 60.0, 65.0))
        # Missing output_gain defaults to 1.0; tuple bands are normalized.
        no_gain = copy.deepcopy(hp.BASE_GRIP_PROFILE)
        no_gain.pop('output_gain')
        no_gain['bands'] = tuple(no_gain['bands'])
        normalized = hp.validate_profile(no_gain)
        self.assertEqual(normalized['output_gain'], 1.0)
        self.assertIsInstance(normalized['bands'], list)
        self.assertEqual(normalized['bands'], hp.BASE_GRIP_PROFILE['bands'])

    def test_min_max_boundaries_are_accepted(self):
        minimum = {
            'floor_pct': 0.1,
            'floor_ms': 1.0,
            'span_hz': 1.0,
            'mask_floor': 0.0,
            'onset': 1e-3,
            'accent_db': -120.0,
            'bands': [(0.0, hp.RATE / 2.0, -200.0, -240.0, 1.0, 1.0)],
            'output_gain': 0.0,
        }
        maximum = {
            'floor_pct': 100.0,
            'floor_ms': 60000.0,
            'span_hz': 2000.0,
            'mask_floor': 1.0,
            'onset': 1000.0,
            'accent_db': 120.0,
            'bands': [tuple([hp.RATE / 2.0 - 1.0, hp.RATE / 2.0, 0.0, 120.0,
                             60000.0, hp.RATE / 2.0 - 1.0])],
            'output_gain': 4.0,
        }
        for profile in (minimum, maximum):
            with self.subTest(profile=profile):
                out = hp.validate_profile(profile)
                self.assertEqual(out['bands'], [tuple(float(v) for v in profile['bands'][0])])
                self.assertEqual(out['output_gain'], float(profile['output_gain']))

    def test_resolve_profile_boundaries_validate(self):
        cases = (
            {}, {'intensity': 0.0}, {'intensity': 1.5},
            {'intensity': 99}, {'intensity': -2}, {'intensity': float('nan')},
            {'intensity': True}, {'intensity': 'bad'},
            {'low_boost': 0.0}, {'low_boost': 2.0}, {'low_boost': 99},
            {'low_boost': -1}, {'low_boost': float('inf')},
            {'detail_boost': 0.0}, {'detail_boost': 2.0},
            {'detail_boost': 99}, {'detail_boost': float('-inf')},
            {'intensity': 0.5, 'low_boost': 0.0, 'detail_boost': 2.0},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                resolved = hp.resolve_profile('default', **kwargs)
                validated = hp.validate_profile(resolved)
                self.assertEqual(validated['bands'],
                                 [tuple(float(v) for v in b)
                                  for b in resolved['bands']])
                self.assertEqual(validated['output_gain'],
                                 float(resolved['output_gain']))
        self.assertEqual(
            hp.validate_profile(hp.resolve_profile(intensity=99))['output_gain'],
            1.5)
        invalid_preset = hp.resolve_profile('nope', intensity=1.2)
        self.assertEqual(
            hp.validate_profile(invalid_preset)['bands'],
            [tuple(float(v) for v in b) for b in hp.BASE_GRIP_PROFILE['bands']])

    def test_validate_profile_rejects_invalid_matrix(self):
        def bad_with(**updates):
            profile = self._base()
            profile.update(updates)
            return profile

        def band_with(index, value):
            profile = self._base()
            bands = [list(b) for b in profile['bands']]
            bands[0][index] = value
            profile['bands'] = [tuple(b) for b in bands]
            return profile

        invalid = []
        # Non-mappings / missing / unknown keys.
        for value in (None, [], 'profile', 42, set()):
            invalid.append(value)
        for key in ('floor_pct', 'floor_ms', 'span_hz', 'mask_floor',
                    'onset', 'accent_db', 'bands'):
            profile = self._base()
            profile.pop(key)
            invalid.append(profile)
        profile = self._base()
        profile['extra'] = 1
        invalid.append(profile)
        # Wrong types / booleans / non-finite values on every scalar field.
        for key in ('floor_pct', 'floor_ms', 'span_hz', 'mask_floor',
                    'onset', 'accent_db'):
            for value in (True, False, '30', None, [30], 1 + 2j,
                          float('nan'), float('inf'), float('-inf')):
                invalid.append(bad_with(**{key: value}))
        # Wrong types / booleans / non-finite values on every band element.
        for index in range(6):
            for value in (True, '5', None, float('nan'), float('inf'),
                          float('-inf')):
                invalid.append(band_with(index, value))
        # Out-of-range / tiny values for scalars and output_gain.
        scalar_bounds = {
            'floor_pct': (0.1, 100.0),
            'floor_ms': (1.0, 60000.0),
            'span_hz': (1.0, 2000.0),
            'mask_floor': (0.0, 1.0),
            'onset': (1e-3, 1000.0),
            'accent_db': (-120.0, 120.0),
            'output_gain': (0.0, 4.0),
        }
        for key, (lo, hi) in scalar_bounds.items():
            values = [lo - 0.001, hi + 0.001, -1e9]
            if lo > 0.0:
                values.append(1e-9)
            invalid.append(bad_with(**{key: values[0]}))
            for value in values[1:]:
                invalid.append(bad_with(**{key: value}))
        for value in (True, '1.0', None, float('nan'), float('inf'),
                      float('-inf')):
            invalid.append(bad_with(output_gain=value))
        # Invalid bands shape/count.
        for bands in ([], (), [[0, 100, -30, 0, 10, 10]] * 9,
                      {'0': [0, 100, -30, 0, 10, 10]},
                      '123456', (0, 100, -30, 0, 10, 10),
                      [[0, 100, -30, 0, 10]], [0, 100, -30, 0, 10, 10, 1],
                      [[0, 100, -30, 0, 10, 10], 5]):
            invalid.append(bad_with(bands=bands))
        # Invalid band ranges and lo/hi ordering.
        band_bad = (
            (0, -0.001), (0, hp.RATE / 2.0), (1, hp.RATE / 2.0 + 1.0),
            (1, 0.0), (1, -1.0), (2, -200.1), (2, 0.1),
            (3, -240.1), (3, 120.1), (4, 0.9), (4, 60000.1),
            (5, 0.9), (5, hp.RATE / 2.0), (4, 1e-9),
        )
        for index, value in band_bad:
            invalid.append(band_with(index, value))

        for profile in invalid:
            with self.subTest(profile=repr(profile)[:120]):
                before = repr(profile)
                with self.assertRaises(ValueError):
                    hp.validate_profile(profile)
                self.assertEqual(repr(profile), before)

    def test_tiny_positive_and_boundary_boost_gains_validate(self):
        for boost in (5e-324, 1e-300, 1e-20, 3e-13):
            for knob in ('low_boost', 'detail_boost'):
                with self.subTest(boost=boost, knob=knob):
                    resolved = hp.resolve_profile(**{knob: boost})
                    validated = hp.validate_profile(resolved)
                    self.assertEqual(
                        validated['bands'],
                        [tuple(float(v) for v in band)
                         for band in resolved['bands']])
                    for band in validated['bands']:
                        self.assertGreaterEqual(band[3], -240.0)
                        self.assertLessEqual(band[3], 120.0)
                    if knob == 'low_boost':
                        self.assertEqual(validated['bands'][0][3], -240.0)
                    else:
                        self.assertEqual(validated['bands'][1][3], -240.0)
                        self.assertEqual(validated['bands'][2][3], -240.0)
        for boost in (0.0, 5e-324, 1e-20, 3e-13, 0.5, 1.0, 2.0):
            with self.subTest(boundary_boost=boost):
                resolved = hp.resolve_profile(
                    intensity=1.2, low_boost=boost, detail_boost=boost)
                validated = hp.validate_profile(resolved)
                self.assertEqual(
                    validated['bands'],
                    [tuple(float(v) for v in band)
                     for band in resolved['bands']])
                for band in validated['bands']:
                    self.assertGreaterEqual(band[3], -240.0)
                    self.assertLessEqual(band[3], 120.0)
        for knob in ('low_boost', 'detail_boost'):
            with self.subTest(zero_boost=knob):
                resolved = hp.resolve_profile(**{knob: 0.0})
                validated = hp.validate_profile(resolved)
                if knob == 'low_boost':
                    self.assertEqual(validated['bands'][0][3], -120.0)
                else:
                    self.assertEqual(validated['bands'][1][3], -120.0)
                    self.assertEqual(validated['bands'][2][3], -120.0)
        self.assertAlmostEqual(
            hp.validate_profile(hp.resolve_profile(low_boost=2.0))
            ['bands'][0][3],
            9.0 + 20.0 * math.log10(2.0), places=9)
        self.assertEqual(hp._boost_gain_db(5e-324, 9.0), -240.0)
        self.assertEqual(hp._boost_gain_db(2.0, 119.0), 120.0)
        self.assertEqual(hp._boost_gain_db(0.0, 9.0), -120.0)

    def test_snapshot_signature_matches_config_signature(self):
        class Cfg:
            def __init__(self, **values):
                self.values = values
                self.calls = []

            def get(self, key, default=None):
                self.calls.append(key)
                return self.values.get(key, default)

        cases = (
            {},
            {'haptic_preset': 'default', 'haptic_intensity': 1.2,
             'haptic_low_boost': 0.5, 'haptic_detail_boost': 2.0},
            {'haptic_preset': 'nope', 'haptic_intensity': 99,
             'haptic_low_boost': -2, 'haptic_detail_boost': float('nan')},
            {'haptic_preset': 5, 'haptic_intensity': True,
             'haptic_low_boost': 'bad', 'haptic_detail_boost': '1.25'},
            {'haptic_preset': 'default', 'haptic_intensity': float('inf'),
             'haptic_low_boost': None, 'haptic_detail_boost': -1},
        )
        for values in cases:
            with self.subTest(values=values):
                cfg = Cfg(**values)
                profile, signature = hp.resolve_from_config_snapshot(cfg)
                self.assertEqual(
                    cfg.calls,
                    ['haptic_preset', 'haptic_intensity',
                     'haptic_low_boost', 'haptic_detail_boost'])
                self.assertEqual(len(cfg.calls), 4)
                cfg.calls.clear()
                self.assertEqual(signature, hp.config_signature(cfg))
                self.assertEqual(
                    cfg.calls,
                    ['haptic_preset', 'haptic_intensity',
                     'haptic_low_boost', 'haptic_detail_boost'])
                self.assertEqual(profile, hp.resolve_from_config(cfg))
                hp.validate_profile(profile)
        out_of_range = hp.resolve_from_config_snapshot(Cfg(
            haptic_intensity=99, haptic_low_boost=-2,
            haptic_detail_boost=float('nan')))
        self.assertEqual(out_of_range[1], ('default', 99.0, -2.0, 1.0))
        self.assertEqual(out_of_range[0]['output_gain'], 1.5)
        self.assertEqual(out_of_range[0]['bands'][0][3], -120.0)

    def test_snapshot_reads_each_key_once_without_mixing_generations(self):
        class ChangingCfg:
            def __init__(self):
                self.calls = []
                self.responses = {
                    'haptic_preset': ['default'],
                    'haptic_intensity': [0.5],
                    'haptic_low_boost': [2.0],
                    'haptic_detail_boost': [0.5],
                }

            def get(self, key, default=None):
                self.calls.append(key)
                values = self.responses.get(key, [default])
                return values.pop(0) if len(values) > 1 else values[0]

        cfg = ChangingCfg()
        profile, signature = hp.resolve_from_config_snapshot(cfg)
        self.assertEqual(cfg.calls, [
            'haptic_preset', 'haptic_intensity',
            'haptic_low_boost', 'haptic_detail_boost'])
        self.assertEqual(signature, ('default', 0.5, 2.0, 0.5))
        self.assertEqual(profile['output_gain'], 0.5)
        self.assertAlmostEqual(
            profile['bands'][0][3], 9.0 + 20.0 * math.log10(2.0), places=9)
        self.assertAlmostEqual(
            profile['bands'][1][3], 7.0 + 20.0 * math.log10(0.5), places=9)
        self.assertAlmostEqual(
            profile['bands'][2][3], 8.0 + 20.0 * math.log10(0.5), places=9)
        hp.validate_profile(profile)

    def test_profile_module_stdlib_only_and_rate_alias(self):
        script = '\n'.join((
            "import sys",
            "sys.path.insert(0, sys.argv[1])",
            "import ds5.haptic_profiles as hp",
            "assert hp.RATE == 48000",
            "print('NUMPY=' + str('numpy' in sys.modules))",
            "print('DSP=' + str('ds5.dsp' in sys.modules))",
        ))
        proc = subprocess.run(
            [sys.executable, '-c', script,
             os.path.dirname(os.path.dirname(os.path.abspath(__file__)))],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('NUMPY=False', proc.stdout)
        self.assertIn('DSP=False', proc.stdout)
        from ds5 import dsp
        self.assertEqual(dsp.RATE, hp.RATE)
        self.assertEqual(dsp.RATE, 48000)


class StudioMixerTests(unittest.TestCase):
    def test_studio_events_go_through_mixer_and_latency_stats(self):
        inbox = EventInbox()
        mixer = HapticMixer(inbox)
        inbox.put(0, Event(event='weapon.fire', variant='pistol',
                           intensity=1.0, pan=0.0))
        zl = np.zeros(480, dtype=np.float32)
        zr = np.zeros(480, dtype=np.float32)
        wl, wr = mixer.process(zl, zr, enabled=True)
        self.assertGreater(float(np.max(np.abs(wl))), 0.001)
        st = mixer.status()
        self.assertEqual(st['events'], 1)
        self.assertIsNotNone(st['latency_p50_ms'])
        self.assertIsNotNone(st['latency_p95_ms'])
        self.assertEqual(st['latency_samples'], 1)
        inbox.put(0, __import__('ds5.event_proto', fromlist=['Control']).Control('clear'))
        mixer.process(zl, zr, enabled=True)
        st2 = mixer.status()
        self.assertEqual(st2['sessions_cleared'], 1)


if __name__ == '__main__':
    unittest.main()
