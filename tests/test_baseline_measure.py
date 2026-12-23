"""Tests for the offline foundation baseline measurement tool."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_SPEC = importlib.util.spec_from_file_location(
    'baseline_measure', str(_ROOT / 'tools' / 'baseline_measure.py'))
baseline = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(baseline)


class BaselineMeasureTests(unittest.TestCase):
    def test_dsp_section_has_core_metrics(self):
        data = baseline.measure_dsp(blocks=8)
        self.assertEqual(data['blocks'], 8)
        self.assertEqual(data['hop_ms'], 10.0)
        self.assertIsNotNone(data['per_block_ms']['p50'])
        self.assertIsNotNone(data['per_block_ms']['p95'])
        self.assertGreater(data['output_rms'], 0.0)
        self.assertEqual(data['profile_carriers_hz'], [65, 115, 165])
        total = sum(data['output_band_energy'].values())
        self.assertAlmostEqual(total, 1.0, places=3)

    def test_mixer_section_reports_response(self):
        data = baseline.measure_mixer(trials=3)
        self.assertEqual(data['trials'], 3)
        self.assertGreater(data['first_response_ms_p50'], 0.0)
        self.assertGreaterEqual(data['events_applied'], 3)

    def test_downsample_section_reports_frequency_response(self):
        data = baseline.measure_downsample(duration_s=0.12)
        self.assertEqual(data['input_rate_hz'], 48000)
        self.assertEqual(data['output_rate_hz'], 3000)
        self.assertEqual(data['payload_bytes'], 64)
        responses = data['responses']
        self.assertIn('100', responses)
        self.assertIn('1000', responses)
        self.assertIsNotNone(responses['100']['gain_db'])
        self.assertEqual(responses['100']['relative_to_100hz_db'], 0.0)
        # High frequencies should be attenuated relative to 100 Hz.
        self.assertLess(responses['1000']['relative_to_100hz_db'],
                        responses['100']['relative_to_100hz_db'])
        low = data['low_level_100hz']
        self.assertIn('64', low)
        self.assertIn('1024', low)

    def test_latency_model_and_cli_json(self):
        model = baseline.measure_latency_model()
        self.assertIn('components', model)
        self.assertEqual(model['components']['engine_hop_ms'], 10.0)
        self.assertEqual(model['bridge_queue_limits']['iso_out_queue_max'], 4)
        self.assertGreater(model['static_sum_ms_approx'], 0.0)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, 'nested', 'baseline.json')
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = baseline.main(['--section', 'latency', '--json', out])
            self.assertEqual(rc, 0)
            with open(out, encoding='utf-8') as fh:
                data = json.load(fh)
            self.assertIn('latency', data)
            self.assertIn('meta', data)
            self.assertIn('baseline measurement', buf.getvalue())


if __name__ == '__main__':
    unittest.main()
