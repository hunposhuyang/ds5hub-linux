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

    def test_stream_section_deterministic_metrics_and_opus_version(self):
        data = baseline.measure_stream()
        self.assertEqual(data['mode_transitions'],
                         ['idle', 'full', 'haptics', 'idle'])
        self.assertEqual(data['stream_period_ms'], 10.666667)
        self.assertEqual(data['default_latency_byte'], 0x20)
        self.assertIsInstance(data['opus_version'], str)
        self.assertTrue(data['opus_version'])
        self.assertEqual(len(data['reports']), 2)
        full, haptics_only = data['reports']
        self.assertEqual(
            (full['kind'], full['report_id'], full['size'],
             full['seq_nibble'], full['audio_seq'], full['mic'],
             full['latency_byte']),
            ('stream_0x36', 0x36, 398, 0, 0, False, 0x20))
        self.assertTrue(full['crc_ok'])
        self.assertEqual(
            (haptics_only['kind'], haptics_only['report_id'],
             haptics_only['size'], haptics_only['seq_nibble'],
             haptics_only['audio_seq'], haptics_only['mic'],
             haptics_only['latency_bytes']),
            ('haptics_only_0x32', 0x32, 142, 1, 1, False, [0x20, 0x20]))
        self.assertTrue(haptics_only['crc_ok'])
        self.assertEqual(
            data['counters'],
            {
                'opus_count': 1,
                'haptic_count': 2,
                'opus_discarded': 0,
                'opus_drops': 0,
                'haptic_drops': 0,
                'stream_packets_full': 1,
                'stream_packets_haptics_only': 1,
                'stream_idle_transitions': 1,
                'stream_errors': 0,
                'bt_write_errors': 0,
                'haptics_only_write_errors': 0,
                'haptics_only_available': True,
                'seq': 2,
                'audio_seq': 2,
            })
        self.assertEqual(data['queue_counts'][0]['opus_pending'], 1)
        self.assertEqual(data['queue_counts'][0]['haptic_pending'], 1)
        self.assertEqual(data['queue_counts'][1]['opus_pending'], 0)
        # All deterministic fields stay identical between runs; only the
        # informational wall time may differ.
        again = baseline.measure_stream()
        for key in ('opus_version', 'stream_period_ms',
                    'default_latency_byte', 'reports', 'mode_transitions',
                    'queue_counts', 'codecs', 'counters'):
            self.assertEqual(data[key], again[key])
        self.assertIn('wall_time_ms', data['info'])
        self.assertIn('informational only', data['info']['note'])

    def test_stream_cli_json_and_text_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, 'stream.json')
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = baseline.main(['--section', 'stream', '--json', out])
            self.assertEqual(rc, 0)
            with open(out, encoding='utf-8') as fh:
                data = json.load(fh)
            self.assertIn('stream', data)
            self.assertIn('meta', data)
            self.assertIn('opus_version', data['stream'])
            text = buf.getvalue()
            self.assertIn('[stream]', text)
            self.assertIn('opus_version=', text)
            self.assertIn('modes=idle->full->haptics->idle', text)
            self.assertIn('INFO wall_time_ms=', text)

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
