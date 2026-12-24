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

    def test_dsp_deterministic_fields_match_pre_change_baseline(self):
        # Frozen from tools/baseline_measure.py --section dsp before the
        # in-place profile reconfigure change (HEAD b736642, numpy 2.5.5).
        data = baseline.measure_dsp(blocks=120)
        self.assertEqual(data['blocks'], 120)
        self.assertEqual(data['profile_bands'], [
            [120, 2000, -35, 9, 60, 65],
            [2000, 4200, -36, 7, 20, 115],
            [4200, 11000, -39, 8, 11, 165],
        ])
        self.assertEqual(data['profile_carriers_hz'], [65, 115, 165])
        self.assertAlmostEqual(data['output_rms'], 0.009143, places=6)
        self.assertAlmostEqual(data['output_peak_max'], 0.023211, places=6)
        expected_energy = {
            'lt_120hz': 0.8197,
            '120_340hz': 0.139322,
            '340_800hz': 0.023177,
            '800_1500hz': 0.00841,
            'gt_1500hz': 0.009391,
        }
        self.assertEqual(set(data['output_band_energy']),
                         set(expected_energy))
        for key, value in expected_energy.items():
            self.assertAlmostEqual(
                data['output_band_energy'][key], value, places=6,
                msg=key)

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

    def test_quality_downsample_section_cli_and_legacy_unchanged(self):
        data = baseline.measure_downsample_quality(duration_s=0.12)
        self.assertEqual(data['input_rate_hz'], 48000)
        self.assertEqual(data['output_rate_hz'], 3000)
        self.assertEqual(data['decimation_ratio'], 16)
        self.assertEqual(data['payload_bytes'], 64)
        self.assertEqual(data['output_frames_per_packet'], 32)
        self.assertEqual(data['input_frames_per_packet'], 512)

        fir = data['fir']
        self.assertEqual(fir['taps'], 512)
        self.assertEqual(fir['phases'], 16)
        self.assertEqual(fir['taps_per_phase'], 32)
        self.assertEqual(fir['phase_count'], 16)
        self.assertEqual(fir['kaiser_beta'], 5.65)
        self.assertEqual(fir['cutoff_hz'], 1200)
        self.assertEqual(fir['group_delay_samples'], 255.5)
        self.assertEqual(fir['group_delay_ms'], 5.323)
        self.assertEqual(fir['group_delay_exact_ms'], 5.322917)
        self.assertEqual(fir['coefficient_format'], 'Q1.23 int32')
        self.assertEqual(fir['accumulator'], 'int64')
        self.assertEqual(fir['quantization_shift_bits'], 31)
        self.assertEqual(fir['quantization_divisor'], 1 << 31)
        self.assertEqual(fir['rounding'], 'round_half_away_from_zero')
        self.assertEqual(fir['clamp'], [-128, 127])
        self.assertTrue(fir['linear_phase'])
        self.assertEqual(
            fir['coefficient_checksum_sha256'],
            '22f301df1864d09eebfdab2cb1fc2b669a5fb1b98572703dd341fb3f99b1af60',
        )
        self.assertLessEqual(fir['passband_ripple_db'], 0.1)
        self.assertLessEqual(fir['passband_max_relative_100hz_db'], 1.5)
        self.assertGreaterEqual(fir['stopband_attenuation_db'], 60.0)

        self.assertEqual(data['config']['dither'], 'none')
        self.assertEqual(data['config']['noise_shaping'], 'none')
        self.assertEqual(data['config']['dither_seed'], '0x5d5eed')
        responses = data['responses']
        for freq in ('50', '100', '200', '340', '500', '800', '1000',
                     '1400', '2000'):
            self.assertIn(freq, responses)
        self.assertEqual(responses['100']['relative_to_100hz_db'], 0.0)
        self.assertLessEqual(abs(responses['1000']['relative_to_100hz_db']),
                             0.1)
        self.assertLessEqual(responses['1400']['relative_to_100hz_db'],
                             -60.0)
        self.assertLessEqual(responses['1400']['fir_response_db'], -60.0)
        self.assertIn('legacy_gain_db', responses['1000'])
        self.assertIn('legacy_relative_to_100hz_db', responses['1000'])
        self.assertIn('legacy_thd_db', responses['100'])
        self.assertEqual(responses['100']['legacy_relative_to_100hz_db'], 0.0)
        self.assertIsNotNone(responses['1000']['gain_db'])

        thd = data['thd_noise_dc_100hz']
        self.assertIsNotNone(thd['quality_thd_db'])
        self.assertIsNotNone(thd['legacy_thd_db'])
        self.assertLess(thd['quality_thd_db'], thd['legacy_thd_db'])
        self.assertGreater(thd['thd_improvement_db'], 0.0)
        self.assertIsNotNone(thd['quality_residual_rms_lsb'])
        self.assertIsNotNone(thd['quality_dc_offset_lsb'])
        # Current fixed-spec truth: residual/noise floor is worse than legacy.
        self.assertTrue(thd['residual_worse_than_legacy'])
        self.assertGreater(thd['residual_delta_vs_legacy_lsb'], 0.0)
        self.assertGreater(thd['quality_residual_rms_lsb'],
                           thd['legacy_residual_rms_lsb'])
        self.assertIn('noise_note', thd)
        self.assertIn('do not claim noise-floor improvement',
                      thd['noise_note'])

        low = data['low_level_100hz']
        for amp in ('64', '128', '256', '512', '1024'):
            self.assertIn(amp, low)
        self.assertIsNotNone(low['512']['gain_db'])
        self.assertIsNotNone(low['512']['legacy_gain_db'])
        self.assertLess(abs(low['512']['gain_db']),
                        abs(low['512']['legacy_gain_db']))
        self.assertGreater(low['256']['output_rms_s8'], 0.0)

        zero = data['zero_input']
        self.assertTrue(zero['all_zero'])
        self.assertEqual(zero['payloads'], 9)
        self.assertEqual(zero['payload_bytes'], 9 * 64)
        self.assertFalse(zero['dither_tpdf_zero_input_all_zero'])
        self.assertGreater(zero['dither_tpdf_zero_input_nonzero_bytes'], 0)

        cadence = data['cadence']
        self.assertEqual(cadence['total_frames'], 24000)
        self.assertEqual(cadence['expected_packets'], 46)
        self.assertEqual(cadence['old_formula_floor_n_15_16_480'], 46)
        self.assertTrue(cadence['phase_continuity_identical'])
        self.assertEqual(
            {chunk: item['first_packet_call']
             for chunk, item in cadence['chunks'].items()},
            {'48': 11, '100': 6, '480': 2, '512': 1})
        for item in cadence['chunks'].values():
            self.assertTrue(item['all_64_bytes'])
            self.assertEqual(item['payload_bytes'], 46 * 64)

        cpu = data['cpu']
        self.assertGreater(cpu['chunk_480']['p95_ms'], 0.0)
        self.assertGreater(cpu['chunk_480']['p99_ms'], 0.0)
        self.assertGreaterEqual(cpu['chunk_480']['max_ms'],
                                cpu['chunk_480']['p95_ms'])
        self.assertGreater(cpu['chunk_48']['p95_ms'], 0.0)
        self.assertEqual(cpu['chunk_480']['budget_hard_max_ms'], 2.0)

        # Deterministic fields repeat identically; only cpu timing may vary.
        again = baseline.measure_downsample_quality(duration_s=0.12)
        for key in ('input_rate_hz', 'output_rate_hz', 'decimation_ratio',
                    'payload_bytes', 'output_frames_per_packet',
                    'input_frames_per_packet', 'fir', 'config', 'responses',
                    'legacy_responses', 'thd_noise_dc_100hz',
                    'low_level_100hz', 'zero_input', 'cadence', 'info'):
            self.assertEqual(data[key], again[key], msg=key)

        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, 'downsample_quality.json')
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = baseline.main(
                    ['--section', 'downsample-quality', '--json', out])
            self.assertEqual(rc, 0)
            with open(out, encoding='utf-8') as fh:
                cli_data = json.load(fh)
            self.assertIn('downsample_quality', cli_data)
            self.assertIn('meta', cli_data)
            self.assertNotIn('downsample', cli_data)
            text = buf.getvalue()
            self.assertIn('[downsample_quality]', text)
            self.assertIn('checksum=', text)
            self.assertIn('phase_identical=True', text)

        # The legacy downsample measurement remains a separate section with
        # its original field shape/values.
        legacy = baseline.measure_downsample(duration_s=0.12)
        self.assertEqual(
            set(legacy),
            {'input_rate_hz', 'reservoir_rate_hz', 'output_rate_hz',
             'payload_bytes', 'output_frames_per_packet',
             'reservoir_block_samples', 'tone_amplitude_s16', 'responses',
             'low_level_100hz'})
        self.assertEqual(legacy['reservoir_rate_hz'], 45000)
        self.assertEqual(legacy['responses']['100']['relative_to_100hz_db'],
                         0.0)
        self.assertNotIn('relative_to_100hz_db', legacy)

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
        self.assertEqual(model['components']['audio_server_latency_ms'], 20.0)
        self.assertEqual(model['components']['audio_server_process_ms'], 10.0)
        self.assertEqual(model['components']['bt_stream_period_ms'], 10.667)
        self.assertEqual(model['bridge_queue_limits']['iso_out_queue_max'], 4)
        self.assertEqual(model['bridge_queue_limits']['max_pending_packets'], 3)
        self.assertEqual(model['system_capture_latency_ms_default'], 20.0)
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

    def test_timeline_section_is_deterministic_and_covers_scheduling(self):
        data = baseline.measure_timeline()
        self.assertEqual(data['rate_hz'], 48000)
        self.assertEqual(data['block_samples'], 480)
        self.assertEqual(data['clock_positions'], [0, 480, 960, 1440])
        self.assertEqual([b['offsets'] for b in data['blocks']],
                         [[0, 100, 250], [0], [0, 0, 240]])
        self.assertEqual(data['blocks'][0]['submits_accepted'],
                         [True, True, True, True, True])
        self.assertEqual(data['blocks'][0]['pending_after'], 2)
        self.assertEqual(data['blocks'][1]['pending_after'], 1)
        self.assertEqual(data['blocks'][2]['pending_after'], 0)
        late_ops = [op for op in data['blocks'][2]['ops']
                    if op['command'] == 'late_100']
        self.assertEqual(len(late_ops), 1)
        self.assertEqual(late_ops[0]['offset'], 0)
        self.assertEqual(late_ops[0]['effective_due'], 960)
        self.assertEqual(late_ops[0]['late_samples'], 860)
        counters = data['counters']
        self.assertEqual(
            (counters['submitted'], counters['taken'], counters['late'],
             counters['late_samples'], counters['pending']),
            (7, 7, 1, 860, 0))
        self.assertEqual(counters['rejected_capacity'], 0)
        self.assertEqual(counters['cancelled_pending'], 0)

        zero = data['zero_length']
        self.assertEqual(zero['offsets'], [0, 0])
        self.assertEqual(zero['pending_after_empty'], 1)
        self.assertEqual(zero['next_offsets'], [1])
        self.assertEqual(zero['counters']['taken'], 3)

        cap = data['capacity']
        self.assertEqual(cap['submits_accepted'], [True, True, False])
        self.assertEqual(cap['pending_after_reject'], 2)
        self.assertEqual(cap['offsets'], [0, 0])
        self.assertEqual(cap['counters']['submitted'], 2)
        self.assertEqual(cap['counters']['taken'], 2)
        self.assertEqual(cap['counters']['rejected_capacity'], 1)
        self.assertEqual(cap['counters']['pending'], 0)

        cut = data['clear_cutoff']
        self.assertEqual(cut['cutoff_admission_seq'], 4)
        self.assertEqual(cut['due_offsets'], [0, 200])
        self.assertEqual(cut['skipped_offsets'], [200])
        self.assertEqual(cut['cancelled_pending'], 1)
        self.assertEqual(cut['timeline_cancelled'], 2)
        self.assertEqual(cut['remaining_pending'], 1)
        self.assertEqual(cut['counters']['taken'], 2)
        self.assertEqual(cut['counters']['cancelled_pending'], 1)
        self.assertIn('no wall-clock', data['info']['note'])

        again = baseline.measure_timeline()
        self.assertEqual(data, again)

    def test_timeline_cli_json_and_text_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, 'timeline.json')
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = baseline.main(['--section', 'timeline', '--json', out])
            self.assertEqual(rc, 0)
            with open(out, encoding='utf-8') as fh:
                data = json.load(fh)
            self.assertIn('timeline', data)
            self.assertIn('meta', data)
            self.assertIn('blocks', data['timeline'])
            text = buf.getvalue()
            self.assertIn('[timeline]', text)
            self.assertIn('late_samples=860', text)
            self.assertIn('clear_cancelled=2', text)



if __name__ == '__main__':
    unittest.main()
