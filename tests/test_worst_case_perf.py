"""Worst-case Engine._process_block performance tests (ADR-0014).

Covers the final ADR-0014 worst-case budget:

* default-off path: loose p95 <= 9.5 ms / p99 <= 20.0 ms;
  ``DS5_PERF_STRICT=1`` strict p95 <= 4.0 ms / p99 <= 10.0 ms.
* full opt-in combination (24 event voices, 8 waveform voices, 4 preempt
  tails, 8 layers, max compensation biquad/FIR, haptic delay ring, speaker
  cue enabled): loose p95 <= 9.5 ms / p99 <= 20.0 ms;
  ``DS5_PERF_STRICT=1`` strict p95 <= 6.0 ms / p99 <= 10.0 ms.

The measurement is 2000 x 480-frame blocks single-threaded through the full
``Engine._process_block`` entry/return (including ``_audio_io_lock``, cue
drain/render and the fake sink write), with fixed synthetic inputs, fake
output and no real audio device/background threads.  Thresholds are asserted
only against the same environment/profile; timing/RSS/load metadata is printed
in the test output.  If the default 8-voice opt-in combination exceeds the
budget the documented degradation ladder is applied explicitly: only the
test-combination waveform voice count may drop 8 -> 4 (the product default
remains 8), the degradation is recorded in the output, and thresholds are
never relaxed; if 4 voices still exceed the budget the test fails.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_SPEC = importlib.util.spec_from_file_location(
    'baseline_measure_worst_case',
    str(_ROOT / 'tools' / 'baseline_measure.py'))
baseline = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(baseline)

BLOCKS = 2000
BLOCK_FRAMES = 480
PRODUCT_DEFAULT_VOICES = 8
TEST_DEGRADED_VOICES = 4


def _perf_strict() -> bool:
    return os.environ.get('DS5_PERF_STRICT', '').strip().lower() in (
        '1', 'true', 'yes', 'on')


def _limits():
    """Return the ADR-0014 thresholds for the active environment profile."""
    if _perf_strict():
        return {
            'default_off': (4.0, 10.0),
            'opt_in': (6.0, 10.0),
        }
    return {
        'default_off': (9.5, 20.0),
        'opt_in': (9.5, 20.0),
    }


def _emit_metric(label: str, **values) -> None:
    rendered = ' '.join(f'{key}={value}' for key, value in values.items())
    print(f'\n[PERF] {label}: {rendered}')


def _json_env(environment) -> str:
    return json.dumps(environment, sort_keys=True, separators=(',', ':'))


class WorstCaseThresholdTests(unittest.TestCase):
    def test_thresholds_match_adr_0014_final_values(self):
        self.assertEqual(
            baseline.WORST_CASE_THRESHOLDS['default_off']['loose'],
            {'p95_ms': 9.5, 'p99_ms': 20.0})
        self.assertEqual(
            baseline.WORST_CASE_THRESHOLDS['default_off']['strict'],
            {'p95_ms': 4.0, 'p99_ms': 10.0})
        self.assertEqual(
            baseline.WORST_CASE_THRESHOLDS['opt_in']['loose'],
            {'p95_ms': 9.5, 'p99_ms': 20.0})
        self.assertEqual(
            baseline.WORST_CASE_THRESHOLDS['opt_in']['strict'],
            {'p95_ms': 6.0, 'p99_ms': 10.0})
        self.assertEqual(
            baseline.WORST_CASE_BLOCKS, 2000)
        self.assertEqual(
            baseline.WORST_CASE_FRAMES, 480)
        self.assertEqual(
            baseline.PRODUCT_DEFAULT_WAVEFORM_VOICES, 8)
        self.assertEqual(
            baseline.TEST_DEGRADED_WAVEFORM_VOICES, 4)


class WorstCasePerformanceTests(unittest.TestCase):
    maxDiff = None

    def _assert_default_off_active(self, result):
        active = result['active']
        self.assertTrue(active['ok'], active.get('failures'))
        self.assertEqual(active['event_voices'], 0)
        self.assertEqual(active['event_voices_observed_min'], 0)
        self.assertEqual(active['event_voices_observed_max'], 0)
        self.assertEqual(active['event_layers'], 0)
        self.assertEqual(active['event_layers_observed_min'], 0)
        self.assertEqual(active['event_layers_observed_max'], 0)
        self.assertEqual(active['waveform_voices'], 0)
        self.assertEqual(active['waveform_tails'], 0)
        self.assertIsNone(active['haptic_bus'])
        self.assertIsNone(active['waveform_player'])
        self.assertIsNone(active['output_stage'])
        self.assertIsNone(active['cue_lane'])
        self.assertFalse(active['compensation']['enabled'])
        self.assertFalse(active['compensation']['active'])
        self.assertEqual(active['compensation']['reason'], 'disabled')
        self.assertFalse(active['speaker_cue']['cue_enabled'])
        self.assertFalse(active['speaker_cue']['sync_enabled'])
        self.assertEqual(active['speaker_output_peak'], 0.0)
        self.assertGreater(active['haptic_output_peak'], 0.0)
        self.assertEqual(result['drops'], 0)
        self.assertEqual(result['output']['writes'], result['blocks'])
        self.assertTrue(result['output']['finite'])
        self.assertEqual(result['output']['shape'], [BLOCK_FRAMES, 4])

    def _assert_opt_in_active(self, result, expected_voices):
        active = result['active']
        self.assertTrue(active['ok'], active.get('failures'))
        expected_voices = int(expected_voices)
        self.assertEqual(active['event_voices'], 24)
        self.assertEqual(active['event_voices_observed_min'], 24)
        self.assertEqual(active['event_voices_observed_max'], 24)
        self.assertEqual(active['event_layers'], 8)
        self.assertEqual(active['event_layers_observed_min'], 8)
        self.assertEqual(active['event_layers_observed_max'], 8)
        self.assertEqual(active['waveform_voices'], expected_voices)
        self.assertEqual(
            active['waveform_voices_observed_min'], expected_voices)
        self.assertEqual(
            active['waveform_voices_observed_max'], expected_voices)
        self.assertEqual(active['waveform_tails'], 4)
        self.assertEqual(active['waveform_tails_observed_min'], 4)
        self.assertEqual(active['waveform_tails_observed_max'], 4)
        self.assertEqual(
            active['waveform_voice_active_blocks'], result['blocks'])
        self.assertEqual(
            active['waveform_tail_active_blocks'], result['blocks'])
        self.assertGreaterEqual(active['waveform_tails_after_max'], 4)
        comp = active['compensation']
        self.assertTrue(comp['active'])
        self.assertEqual(comp['profile_id'], 'worst-case-max')
        self.assertEqual(comp['reason'], 'selected')
        self.assertEqual(comp['biquads_per_channel'], 4)
        self.assertEqual(comp['fir_taps_per_channel'], 128)
        self.assertEqual(comp['applied_blocks_during'], result['blocks'])
        self.assertEqual(comp['bypass_blocks'], 0)
        self.assertEqual(comp['errors'], 0)
        ring = active['delay_ring']
        self.assertTrue(ring['active'])
        self.assertEqual(ring['delay_frames'], 240)
        self.assertGreater(ring['depth'], 0)
        self.assertEqual(ring['delay_clamped'], 0)
        cue = active['speaker_cue']
        self.assertTrue(cue['cue_enabled'])
        self.assertTrue(cue['sync_enabled'])
        self.assertEqual(cue['sync_target'], 'haptic')
        self.assertEqual(cue['sync_side'], 'haptic')
        self.assertFalse(cue['sync_noop_no_cue'])
        self.assertGreaterEqual(cue['playing'], 1)
        self.assertGreater(cue['total_frames'], 0)
        self.assertEqual(cue['late_cues'], 0)
        self.assertFalse(cue['delay_clamped'])
        self.assertEqual(cue['drain_nonzero_blocks'], result['blocks'])
        bus = active['haptic_bus']
        self.assertEqual(bus['sources'], 1)
        self.assertEqual(bus['active_blocks_during'], result['blocks'])
        self.assertEqual(bus['errors_during'], 0)
        self.assertFalse(bus['paused'])
        mixer = active['mixer']
        self.assertEqual(mixer['events_during'], 2 * result['blocks'])
        self.assertEqual(mixer['dropped_events_during'], 0)
        self.assertEqual(mixer['inbox_dropped'], 0)
        self.assertEqual(active['player']['voices'], expected_voices)
        self.assertEqual(active['player']['dropped_waveform_starts'], 0)
        self.assertEqual(active['player']['dropped_waveforms'], 0)
        self.assertEqual(active['player']['dropped_tails'], 0)
        self.assertEqual(active['player']['queue_overflows'], 0)
        self.assertEqual(active['player']['errors'], 0)
        self.assertEqual(active['synth_final']['layers'], 8)
        self.assertEqual(active['synth_final']['dropped'], 0)
        self.assertGreater(active['speaker_output_peak'], 0.0)
        self.assertGreater(active['haptic_output_peak'], 0.0)
        self.assertEqual(result['drops'], 0)
        self.assertEqual(result['output']['writes'], result['blocks'])
        self.assertTrue(result['output']['finite'])
        self.assertEqual(result['output']['shape'], [BLOCK_FRAMES, 4])
        self.assertGreater(result['write_ms']['p50'], 0.0)
        self.assertGreater(result['cue_drain_ms']['p50'], 0.0)

    def test_observer_miss_raises_instead_of_timing_bypass(self):
        def uninstalled(mixer, waveform_player_module, observer):
            return (waveform_player_module._render_playback_block,
                    mixer.synth.render_at)

        with mock.patch.object(
                baseline, '_install_worst_case_observers', uninstalled):
            with self.assertRaises(AssertionError) as ctx:
                baseline.measure_worst_case_opt_in(
                    blocks=8, waveform_voices=TEST_DEGRADED_VOICES)
        message = str(ctx.exception)
        self.assertIn('observer', message)
        self.assertIn('synth calls 0', message)
        self.assertIn('waveform render hook was never called', message)

    def test_shared_helper_small_run_active_counts_and_degradation_marker(self):
        result = baseline.measure_worst_case(
            blocks=30, waveform_voices=PRODUCT_DEFAULT_VOICES)
        self.assertEqual(result['blocks'], 30)
        self.assertEqual(result['block_frames'], BLOCK_FRAMES)
        self.assertEqual(result['waveform_voices'], 8)
        self.assertFalse(result['degraded'])
        self.assertEqual(
            result['active_assertions']['ok'], True)
        self.assertIn('perf_profile', result['environment'])
        self.assertIn('DS5_PERF_STRICT', result['environment'])
        self.assertIn('cpu_model', result['environment'])
        self.assertIn('load_average', result['environment'])
        self.assertIn('python', result['environment'])
        self.assertIn('numpy', result['environment'])
        self.assertIn('thresholds', result)
        self.assertIn('status', result)
        self.assertEqual(result['status']['profile'],
                         result['environment']['perf_profile'])
        self._assert_default_off_active(result['default_off'])
        self._assert_opt_in_active(result['opt_in'], 8)
        # JSON output must be strictly finite/parseable.
        parsed = json.loads(json.dumps(result, allow_nan=False))
        self.assertIn('opt_in', parsed)
        self.assertIn('default_off', parsed)

        # Test-only degradation combo 8 -> 4 still exercises 4 waveform
        # voices + 4 tails; product default stays 8 and is flagged degraded.
        degraded = baseline.measure_worst_case(
            blocks=30, waveform_voices=TEST_DEGRADED_VOICES)
        self.assertTrue(degraded['degraded'])
        self.assertTrue(degraded['status']['degraded'])
        self.assertEqual(degraded['waveform_voices'], 4)
        self.assertEqual(degraded['product_default_waveform_voices'], 8)
        self.assertTrue(degraded['opt_in']['degraded_test_combo'])
        self._assert_opt_in_active(degraded['opt_in'], 4)

    def test_full_opt_in_and_default_off_2000_blocks_within_adr_budget(self):
        strict = _perf_strict()
        limits = _limits()
        profile = 'strict' if strict else 'loose'
        result = baseline.measure_worst_case(
            blocks=BLOCKS, waveform_voices=PRODUCT_DEFAULT_VOICES)
        environment = result['environment']
        self.assertEqual(result['blocks'], BLOCKS)
        self.assertEqual(result['block_frames'], BLOCK_FRAMES)
        self.assertEqual(environment['perf_profile'], profile)
        self.assertEqual(result['status']['profile'], profile)
        self._assert_default_off_active(result['default_off'])
        self._assert_opt_in_active(result['opt_in'], PRODUCT_DEFAULT_VOICES)

        _emit_metric(
            'worst_case.environment',
            profile=profile,
            DS5_PERF_STRICT=repr(environment['DS5_PERF_STRICT']),
            cpu_model=repr(environment['cpu_model']),
            load_average=repr(environment['load_average']),
            python=environment['python'],
            numpy=environment['numpy'],
            scipy=environment['scipy'],
            env_json=_json_env(environment),
        )

        default = result['default_off']
        opt_in = result['opt_in']
        for label, item in (('default_off', default), ('opt_in', opt_in)):
            _emit_metric(
                f'worst_case.{label}',
                p50_ms=item['per_block_ms']['p50'],
                p95_ms=item['per_block_ms']['p95'],
                p99_ms=item['per_block_ms']['p99'],
                max_ms=item['per_block_ms']['max'],
                rss_kb=item['rss_kb'],
                rss_peak_kb=item['rss_peak_kb'],
                drops=item['drops'],
                write_p50_ms=item['write_ms']['p50'],
                write_p95_ms=item['write_ms']['p95'],
                write_p99_ms=item['write_ms']['p99'],
                cue_drain_p50_ms=item['cue_drain_ms']['p50'],
                cue_drain_p95_ms=item['cue_drain_ms']['p95'],
                cue_drain_p99_ms=item['cue_drain_ms']['p99'],
                waveform_voices=result['waveform_voices'],
                degraded=result['degraded'],
            )

        # The helper thresholds match ADR-0014; verify its status matches the
        # same environment/profile limits.
        self.assertEqual(
            result['thresholds']['default_off'][profile],
            {'p95_ms': limits['default_off'][0],
             'p99_ms': limits['default_off'][1]})
        self.assertEqual(
            result['thresholds']['opt_in'][profile],
            {'p95_ms': limits['opt_in'][0],
             'p99_ms': limits['opt_in'][1]})

        p95_default = default['per_block_ms']['p95']
        p99_default = default['per_block_ms']['p99']
        self.assertLessEqual(
            p95_default, limits['default_off'][0],
            msg=(f'default-off p95 {p95_default} ms over '
                 f'{limits["default_off"][0]} ms ({profile})'))
        self.assertLessEqual(
            p99_default, limits['default_off'][1],
            msg=(f'default-off p99 {p99_default} ms over '
                 f'{limits["default_off"][1]} ms ({profile})'))

        p95_opt_in = opt_in['per_block_ms']['p95']
        p99_opt_in = opt_in['per_block_ms']['p99']
        degraded = False
        default_voice8_over_budget = False
        if p95_opt_in <= limits['opt_in'][0] and \
                p99_opt_in <= limits['opt_in'][1]:
            self.assertTrue(opt_in['status']['ok'])
        else:
            default_voice8_over_budget = True
            degraded = True
            print(
                f'\n[PERF] worst_case OPT-IN 8-VOICE OVER BUDGET: '
                f'p95={p95_opt_in}ms>{limits["opt_in"][0]}ms or '
                f'p99={p99_opt_in}ms>{limits["opt_in"][1]}ms '
                f'({profile}); applying explicit test-combo degradation '
                f'waveform voices 8->4 (product default remains 8).')
            fallback = baseline.measure_worst_case_opt_in(
                blocks=BLOCKS, waveform_voices=TEST_DEGRADED_VOICES)
            self._assert_opt_in_active(fallback, TEST_DEGRADED_VOICES)
            self.assertTrue(fallback['degraded_test_combo'])
            self.assertEqual(fallback['product_default_waveform_voices'], 8)
            p95_fb = fallback['per_block_ms']['p95']
            p99_fb = fallback['per_block_ms']['p99']
            _emit_metric(
                'worst_case.opt_in_degraded_test_combo_4voices',
                p50_ms=fallback['per_block_ms']['p50'],
                p95_ms=p95_fb,
                p99_ms=p99_fb,
                max_ms=fallback['per_block_ms']['max'],
                rss_kb=fallback['rss_kb'],
                drops=fallback['drops'],
                write_p95_ms=fallback['write_ms']['p95'],
                cue_drain_p95_ms=fallback['cue_drain_ms']['p95'],
                degraded=True,
                product_default_waveform_voices=8,
                default_voice8_over_budget=default_voice8_over_budget,
            )
            self.assertLessEqual(
                p95_fb, limits['opt_in'][0],
                msg=('opt-in degraded test combo (4 voices) p95 '
                     f'{p95_fb} ms still over '
                     f'{limits["opt_in"][0]} ms ({profile}); '
                     'refusing to relax thresholds'))
            self.assertLessEqual(
                p99_fb, limits['opt_in'][1],
                msg=('opt-in degraded test combo (4 voices) p99 '
                     f'{p99_fb} ms still over '
                     f'{limits["opt_in"][1]} ms ({profile}); '
                     'refusing to relax thresholds'))

        _emit_metric(
            'worst_case.final',
            profile=profile,
            degraded=degraded,
            default_voice8_over_budget=default_voice8_over_budget,
            default_p95_ms=p95_default,
            default_p99_ms=p99_default,
            opt_in_p95_ms=p95_opt_in,
            opt_in_p99_ms=p99_opt_in,
            limits=repr(limits),
        )
        # Record degradation state explicitly in test output; thresholds were
        # never modified and the product default waveform voice count is 8.
        print(f'\n[PERF] worst_case degradation_recorded: '
              f'degraded={degraded} '
              f'default_voice8_over_budget={default_voice8_over_budget} '
              f'product_default_waveform_voices={PRODUCT_DEFAULT_VOICES}')
        self.assertFalse(result['degraded'])
        self.assertEqual(
            result['product_default_waveform_voices'],
            PRODUCT_DEFAULT_VOICES)


if __name__ == '__main__':
    unittest.main()
