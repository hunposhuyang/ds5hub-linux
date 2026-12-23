"""Tests for haptic profiles, config keys and mixer latency stats."""
from __future__ import annotations

import math
import os
import sys
import tempfile
import unittest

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
            with open(path, 'w') as fh:
                fh.write('{"haptic_intensity": 9.0, "haptic_preset": "soft"}')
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
