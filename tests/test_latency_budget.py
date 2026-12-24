"""Unit tests for the static latency budget model (P0-03)."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.latency_budget import SCHEMA_VERSION, build_latency_budget  # noqa: E402


def _by_name(budget):
    return {item['name']: item for item in budget['components']}


class LatencyBudgetTests(unittest.TestCase):
    def test_default_schema_and_component_shape(self):
        budget = build_latency_budget()
        self.assertEqual(SCHEMA_VERSION, 1)
        self.assertEqual(set(budget),
                         {'schema', 'measured', 'pending_hardware',
                          'components'})
        self.assertEqual(budget['schema'], 1)
        self.assertIs(budget['measured'], False)
        self.assertIs(budget['pending_hardware'], True)
        self.assertIsInstance(budget['components'], list)
        self.assertGreaterEqual(len(budget['components']), 15)
        for item in budget['components']:
            self.assertEqual(
                set(item),
                {'name', 'path', 'unit', 'value', 'min', 'max',
                 'measured', 'pending_hardware', 'note'})
            self.assertIsInstance(item['name'], str)
            self.assertTrue(item['name'])
            self.assertIsInstance(item['path'], str)
            self.assertTrue(item['path'])
            self.assertIsInstance(item['unit'], str)
            self.assertIs(item['measured'], False)
            self.assertIs(item['pending_hardware'], True)
            self.assertIsInstance(item['note'], str)
            self.assertTrue(item['note'])
            if item['name'] != 'opus_lookahead_ms':
                self.assertTrue(item['value'] is not None
                                or item['min'] is not None
                                or item['max'] is not None)
        json.dumps(budget)

    def test_required_components_and_default_values(self):
        budget = build_latency_budget()
        comps = _by_name(budget)
        self.assertAlmostEqual(comps['host_sample_period_ms']['value'],
                               1.0 / 48.0, places=6)
        self.assertEqual(comps['host_sample_period_ms']['unit'], 'ms')
        self.assertEqual(comps['engine_hop_ms']['value'], 10.0)
        self.assertEqual(comps['usb_uac_packet_ms']['value'], 1.0)
        self.assertEqual(comps['usb_host_buffer_ms']['value'], 20.0)
        self.assertEqual(comps['audio_output_latency_ms']['value'], 20.0)
        self.assertEqual(comps['audio_output_process_time_ms']['value'], 10.0)
        self.assertEqual(comps['audio_capture_latency_ms']['value'], 20.0)
        self.assertEqual(comps['audio_capture_process_time_ms']['value'], 10.0)
        self.assertAlmostEqual(comps['bt_stream_period_ms']['value'],
                               10.667, places=3)
        self.assertEqual(comps['bt_controller_buffer_0x10_ms']['value'], 28.0)
        self.assertEqual(comps['bt_controller_buffer_0x20_ms']['value'], 40.0)
        self.assertEqual(comps['bt_controller_buffer_0x40_ms']['value'], 62.5)
        self.assertIsNone(comps['opus_lookahead_ms']['value'])
        self.assertEqual(
            comps['quality_downsampler_group_delay_ms']['value'], 5.323)
        self.assertIn('legacy', comps['legacy_resampler_delay_ms']['name'])
        self.assertIsNone(comps['legacy_resampler_delay_ms']['value'])
        self.assertEqual(comps['legacy_resampler_delay_ms']['min'], 0.0)
        self.assertEqual(comps['legacy_resampler_delay_ms']['max'], 10.667)
        self.assertEqual(comps['profile_delay_samples']['value'], 0)
        self.assertEqual(comps['profile_delay_samples']['min'], 0)
        self.assertEqual(comps['profile_delay_samples']['max'], 1024)
        self.assertEqual(comps['profile_delay_samples']['unit'], 'samples')
        self.assertEqual(comps['profile_delay_ms']['min'], 0.0)
        self.assertEqual(comps['profile_delay_ms']['max'], 21.333)
        self.assertEqual(comps['speaker_delay_ring_ms']['value'], 0.0)
        self.assertEqual(comps['speaker_delay_ring_ms']['min'], 0.0)
        self.assertEqual(comps['speaker_delay_ring_ms']['max'], 200.0)

    def test_parameter_changes_are_reflected(self):
        budget = build_latency_budget(
            downsampler='quality',
            output_latency_ms=35,
            capture_latency_ms=25,
            capture_process_time_ms=7,
            compensation_delay_samples=512,
            speaker_delay_ms=75,
            opus_lookahead_ms=12.5,
        )
        comps = _by_name(budget)
        self.assertIn('selected', comps['quality_downsampler_group_delay_ms'][
            'note'])
        self.assertEqual(comps['audio_output_latency_ms']['value'], 35.0)
        self.assertEqual(comps['usb_host_buffer_ms']['value'], 35.0)
        self.assertEqual(comps['audio_output_process_time_ms']['value'], 17.0)
        self.assertEqual(comps['audio_capture_latency_ms']['value'], 25.0)
        self.assertEqual(comps['audio_capture_process_time_ms']['value'], 7.0)
        self.assertEqual(comps['profile_delay_samples']['value'], 512)
        self.assertAlmostEqual(comps['profile_delay_ms']['value'],
                               512 / 48.0, places=3)
        self.assertEqual(comps['speaker_delay_ring_ms']['value'], 75.0)
        self.assertEqual(comps['opus_lookahead_ms']['value'], 12.5)

    def test_output_process_time_integer_floor_rule(self):
        cases = {
            1: 1,
            2: 1,
            3: 1,
            15: 7,
            20: 10,
            21: 10,
            35: 17,
            40: 20,
            41: 20,
            999: 499,
        }
        for latency, expected in cases.items():
            with self.subTest(latency=latency):
                comps = _by_name(build_latency_budget(
                    output_latency_ms=latency))
                self.assertEqual(
                    comps['audio_output_process_time_ms']['value'],
                    expected)
                self.assertEqual(
                    comps['audio_output_latency_ms']['value'], float(latency))
        # Float fractional latency is truncated before integer floor division.
        comps = _by_name(build_latency_budget(output_latency_ms=35.9))
        self.assertEqual(
            comps['audio_output_process_time_ms']['value'], 17.0)

    def test_callable_and_invalid_inputs(self):
        budget = build_latency_budget(
            downsampler='not-a-sampler',
            opus_lookahead_ms=lambda: 6.25,
            output_latency_ms=float('nan'),
        )
        comps = _by_name(budget)
        self.assertEqual(comps['opus_lookahead_ms']['value'], 6.25)
        # Invalid downsampler falls back to legacy; invalid number to default.
        self.assertIn('selected', comps['legacy_resampler_delay_ms']['note'])
        self.assertEqual(comps['audio_output_latency_ms']['value'], 20.0)

        def boom():
            raise RuntimeError('no encoder')

        budget = build_latency_budget(opus_lookahead_ms=boom)
        self.assertIsNone(_by_name(budget)['opus_lookahead_ms']['value'])
        budget = build_latency_budget(opus_lookahead_ms=float('inf'))
        self.assertIsNone(_by_name(budget)['opus_lookahead_ms']['value'])

    def test_no_target_claim_and_stable_output(self):
        first = build_latency_budget()
        second = build_latency_budget()
        self.assertEqual(first, second)
        self.assertFalse(first['measured'])
        self.assertFalse(first['pending_hardware'] is False)
        self.assertNotIn('target_ms', first)
        self.assertNotIn('targets', first)
        for item in first['components']:
            self.assertFalse(item['measured'])
            self.assertTrue(item['pending_hardware'])
        quality = _by_name(first)['quality_downsampler_group_delay_ms']
        self.assertIn('not measured', quality['note'])
        profile = _by_name(first)['profile_delay_ms']
        self.assertIn('1024', _by_name(first)['profile_delay_samples']['note'])
        self.assertIn('21.333', profile['note'])


if __name__ == '__main__':
    unittest.main()
