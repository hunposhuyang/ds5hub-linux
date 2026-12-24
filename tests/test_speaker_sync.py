"""Tests for P1-08 offline timebase and sync plan truth table."""
import os
import sys
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import btcodec  # noqa: E402
from ds5.speaker_sync import (  # noqa: E402
    MAX_OPUS_LOOKAHEAD_MS,
    SyncPlan,
    SpeakerSyncError,
    resolve_sync_plan,
    speaker_timebase,
)


class SpeakerTimebaseTests(unittest.TestCase):
    def test_default_is_deterministic_and_measured_false(self):
        tb = speaker_timebase()
        self.assertEqual(tb['input_rate_hz'], 48000)
        self.assertEqual(tb['input_rate_hz'], btcodec.INPUT_RATE)
        self.assertEqual(tb['reservoir_rate_hz'], 45000)
        self.assertEqual(tb['reservoir_rate_hz'], btcodec.RESERVOIR_RATE)
        self.assertEqual(tb['opus_rate_hz'], 48000)
        self.assertEqual(tb['opus_frame_samples'], 480)
        self.assertEqual(tb['opus_frame_samples'],
                         btcodec.OPUS_FRAME_SAMPLES)
        self.assertEqual(tb['reservoir_frame_samples'], 480)
        self.assertAlmostEqual(tb['opus_packet_rate_hz'], 93.75)
        self.assertAlmostEqual(tb['opus_nominal_packet_rate_hz'], 100.0)
        self.assertAlmostEqual(tb['opus_nominal_frame_ms'], 10.0)
        self.assertAlmostEqual(tb['bt_packet_interval_ms'], 10.667, places=3)
        self.assertAlmostEqual(
            tb['bt_packet_interval_exact_ms'], 480.0 / 45.0, places=9)
        self.assertAlmostEqual(tb['reservoir_fill_ms'], 10.667, places=3)
        self.assertAlmostEqual(tb['frame_period_delta_ms'], 0.667, places=3)
        self.assertAlmostEqual(tb['input_frames_per_packet'], 512.0)
        self.assertEqual(tb['quality_group_delay_samples'], 255.5)
        self.assertEqual(tb['quality_group_delay_ms'], 5.323)
        self.assertEqual(tb['quality_group_delay_ms'],
                         btcodec.QUALITY_HAPTIC_GROUP_DELAY_MS)
        self.assertIsNone(tb['legacy_resampler_delay_ms'])
        self.assertIsNone(tb['get_lookahead'])
        self.assertIsNone(tb['opus_lookahead_ms'])
        self.assertAlmostEqual(tb['first_packet_delay_ms'], 10.667, places=3)
        self.assertFalse(tb['measured'])
        self.assertTrue(tb['pending_hardware'])
        self.assertTrue(tb['warnings'])
        self.assertTrue(any('libopus' in w.lower() for w in tb['warnings']))
        # Calling again returns a fresh deterministic warning list.
        tb2 = speaker_timebase()
        self.assertEqual(tb, tb2)
        self.assertIsNot(tb['warnings'], tb2['warnings'])

    def test_quality_with_provided_lookahead_has_no_warnings(self):
        tb = speaker_timebase(
            downsampler='quality', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(tb['warnings'], [])
        self.assertEqual(tb['get_lookahead'], 312)
        self.assertAlmostEqual(tb['opus_lookahead_ms'], 6.5)
        self.assertAlmostEqual(tb['first_packet_delay_ms'], 17.167,
                               places=3)
        self.assertEqual(tb['downsampler'], 'quality')

    def test_legacy_warns_and_keeps_unknown_delay(self):
        tb = speaker_timebase(
            downsampler='legacy', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(tb['downsampler'], 'legacy')
        self.assertIsNone(tb['legacy_resampler_delay_ms'])
        self.assertEqual(tb['quality_group_delay_ms'], 5.323)
        self.assertTrue(any('legacy' in w.lower() for w in tb['warnings']))
        self.assertEqual(tb['get_lookahead'], 312)

    def test_no_libopus_warns_even_when_lookahead_supplied(self):
        tb = speaker_timebase(
            downsampler='quality', opus_lookahead_ms=4.0,
            libopus_available=False)
        self.assertTrue(tb['warnings'])
        self.assertTrue(any('libopus' in w.lower() for w in tb['warnings']))
        self.assertEqual(tb['get_lookahead'], 192)
        self.assertAlmostEqual(tb['first_packet_delay_ms'], 14.667,
                               places=3)

    def test_invalid_downsampler_is_normalized_with_warning(self):
        tb = speaker_timebase(
            downsampler='bogus', opus_lookahead_ms=1.0,
            libopus_available=True)
        self.assertEqual(tb['downsampler'], 'legacy')
        self.assertTrue(any('unknown downsampler' in w
                            for w in tb['warnings']))
        self.assertIsNone(tb['legacy_resampler_delay_ms'])

    def test_invalid_lookahead_rejected(self):
        bad_values = (
            -1.0, float('nan'), float('inf'), float('-inf'), 'abc', True,
            1e305, 1e308, MAX_OPUS_LOOKAHEAD_MS + 0.001,
        )
        for bad in bad_values:
            with self.subTest(bad=bad):
                with self.assertRaises(SpeakerSyncError) as ctx:
                    speaker_timebase(opus_lookahead_ms=bad)
                self.assertEqual(
                    ctx.exception.code, 'speaker_sync_invalid_lookahead')
                self.assertIsInstance(ctx.exception, ValueError)
                self.assertEqual(
                    str(ctx.exception), 'speaker_sync_invalid_lookahead')

    def test_lookahead_upper_bound_and_legal_values(self):
        tb = speaker_timebase(
            downsampler='quality',
            opus_lookahead_ms=MAX_OPUS_LOOKAHEAD_MS,
            libopus_available=True)
        self.assertEqual(tb['opus_lookahead_ms'], 1000.0)
        self.assertEqual(tb['get_lookahead'], 48000)
        self.assertAlmostEqual(
            tb['first_packet_delay_ms'], 1010.667, places=3)
        self.assertEqual(tb['warnings'], [])
        # Existing legal values behave exactly as before.
        tb = speaker_timebase(
            downsampler='quality', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(tb['get_lookahead'], 312)
        self.assertAlmostEqual(tb['opus_lookahead_ms'], 6.5,
                               places=12)
        tb_zero = speaker_timebase(
            downsampler='quality', opus_lookahead_ms=0.0,
            libopus_available=False)
        self.assertEqual(tb_zero['get_lookahead'], 0)
        self.assertEqual(tb_zero['opus_lookahead_ms'], 0.0)

    def test_btcodec_speaker_reservoir_and_opus_not_modified(self):
        reservoir_cls = btcodec.SpeakerReservoir
        encoder_cls = btcodec.OpusEncoder
        constants = (
            btcodec.INPUT_RATE, btcodec.RESERVOIR_RATE,
            btcodec.OPUS_RATE, btcodec.OPUS_FRAME_SAMPLES,
            btcodec.OPUS_PAYLOAD_BYTES, btcodec.HAPTIC_RATE,
        )
        tb = speaker_timebase(
            opus_lookahead_ms=6.5, libopus_available=True)
        self.assertEqual(tb['input_rate_hz'], 48000)
        self.assertIs(btcodec.SpeakerReservoir, reservoir_cls)
        self.assertIs(btcodec.OpusEncoder, encoder_cls)
        self.assertEqual(
            (btcodec.INPUT_RATE, btcodec.RESERVOIR_RATE,
             btcodec.OPUS_RATE, btcodec.OPUS_FRAME_SAMPLES,
             btcodec.OPUS_PAYLOAD_BYTES, btcodec.HAPTIC_RATE),
            constants)
        self.assertTrue(callable(getattr(reservoir_cls, 'feed', None)))
        self.assertTrue(callable(getattr(encoder_cls, 'get_lookahead', None)))


class ResolveSyncPlanTests(unittest.TestCase):
    def test_sync_disabled_ignores_target_delay_and_transport(self):
        for cue in (False, True):
            for target in ('auto', 'speaker', 'haptic'):
                for transport in ('usb', 'bt'):
                    for delay in (0, 5, 250, 999, -5):
                        plan = resolve_sync_plan(
                            cue, False, target, delay,
                            transport=transport, downsampler='legacy',
                            opus_lookahead_ms=None,
                            libopus_available=False)
                        self.assertEqual(plan.sync_target, 'none')
                        self.assertEqual(plan.sync_side, 'none')
                        self.assertFalse(plan.sync_noop_no_cue)
                        self.assertEqual(plan.haptic_delay_frames, 0)
                        self.assertEqual(plan.speaker_delay_frames, 0)
                        self.assertFalse(plan.delay_clamped)
                        self.assertEqual(plan.warnings, [])

    def test_haptic_target_usb_cue_and_no_cue(self):
        for cue in (False, True):
            plan = resolve_sync_plan(cue, True, 'haptic', 0)
            self.assertEqual(plan.sync_target, 'haptic')
            self.assertEqual(plan.sync_side, 'haptic')
            self.assertFalse(plan.sync_noop_no_cue)
            self.assertEqual(plan.haptic_delay_frames, 0)
            self.assertEqual(plan.speaker_delay_frames, 0)
            self.assertFalse(plan.delay_clamped)

            plan = resolve_sync_plan(cue, True, 'haptic', 5)
            self.assertEqual(plan.haptic_delay_frames, 240)
            self.assertEqual(plan.speaker_delay_frames, 0)
            self.assertFalse(plan.delay_clamped)

            plan = resolve_sync_plan(cue, True, 'haptic', 250)
            self.assertEqual(plan.haptic_delay_frames, 9600)
            self.assertTrue(plan.delay_clamped)

    def test_speaker_target_usb_with_cue(self):
        plan = resolve_sync_plan(True, True, 'speaker', 0)
        self.assertEqual(plan.sync_target, 'speaker')
        self.assertEqual(plan.sync_side, 'speaker')
        self.assertFalse(plan.sync_noop_no_cue)
        self.assertEqual(plan.haptic_delay_frames, 0)
        self.assertEqual(plan.speaker_delay_frames, 0)

        plan = resolve_sync_plan(True, True, 'speaker', 5)
        self.assertEqual(plan.speaker_delay_frames, 240)
        plan = resolve_sync_plan(True, True, 'speaker', 200)
        self.assertEqual(plan.speaker_delay_frames, 9600)
        self.assertFalse(plan.delay_clamped)
        plan = resolve_sync_plan(True, True, 'speaker', 250)
        self.assertEqual(plan.speaker_delay_frames, 9600)
        self.assertTrue(plan.delay_clamped)

    def test_speaker_target_usb_without_cue_is_noop(self):
        plan = resolve_sync_plan(False, True, 'speaker', 0)
        self.assertEqual(plan.sync_target, 'speaker')
        self.assertEqual(plan.sync_side, 'none')
        self.assertTrue(plan.sync_noop_no_cue)
        self.assertEqual(plan.haptic_delay_frames, 0)
        self.assertEqual(plan.speaker_delay_frames, 0)
        self.assertFalse(plan.delay_clamped)

        plan = resolve_sync_plan(False, True, 'speaker', 5)
        self.assertEqual(plan.haptic_delay_frames, 0)
        self.assertEqual(plan.speaker_delay_frames, 0)
        self.assertFalse(plan.delay_clamped)

        plan = resolve_sync_plan(False, True, 'speaker', 250)
        self.assertEqual(plan.haptic_delay_frames, 0)
        self.assertEqual(plan.speaker_delay_frames, 0)
        self.assertTrue(plan.delay_clamped)
        self.assertTrue(plan.sync_noop_no_cue)

    def test_auto_target_usb_selects_speaker_with_cue_haptic_without(self):
        plan = resolve_sync_plan(True, True, 'auto', 0)
        self.assertEqual(plan.sync_target, 'speaker')
        self.assertEqual(plan.sync_side, 'speaker')
        self.assertFalse(plan.sync_noop_no_cue)
        self.assertEqual(plan.speaker_delay_frames, 0)
        self.assertEqual(plan.haptic_delay_frames, 0)
        self.assertEqual(plan.warnings, [])

        plan = resolve_sync_plan(False, True, 'auto', 0)
        self.assertEqual(plan.sync_target, 'haptic')
        self.assertEqual(plan.sync_side, 'haptic')
        self.assertFalse(plan.sync_noop_no_cue)
        self.assertEqual(plan.haptic_delay_frames, 0)
        self.assertEqual(plan.speaker_delay_frames, 0)

        plan = resolve_sync_plan(True, True, 'auto', 5)
        self.assertEqual(plan.sync_target, 'speaker')
        self.assertEqual(plan.speaker_delay_frames, 240)
        self.assertEqual(plan.haptic_delay_frames, 0)

        plan = resolve_sync_plan(False, True, 'auto', 5)
        self.assertEqual(plan.sync_target, 'haptic')
        self.assertEqual(plan.haptic_delay_frames, 240)
        self.assertEqual(plan.speaker_delay_frames, 0)

        plan = resolve_sync_plan(True, True, 'auto', 250)
        self.assertEqual(plan.speaker_delay_frames, 9600)
        self.assertTrue(plan.delay_clamped)

    def test_haptic_target_bt_quality_auto_difference(self):
        plan = resolve_sync_plan(
            False, True, 'haptic', 0, transport='bt',
            downsampler='quality', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(plan.sync_target, 'haptic')
        self.assertEqual(plan.sync_side, 'haptic')
        self.assertEqual(plan.haptic_delay_frames, 568)
        self.assertEqual(plan.speaker_delay_frames, 0)
        self.assertFalse(plan.delay_clamped)
        self.assertEqual(plan.warnings, [])

        # Manual delay overrides (does not add to) the auto difference.
        plan = resolve_sync_plan(
            True, True, 'haptic', 5, transport='bt',
            downsampler='quality', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(plan.haptic_delay_frames, 240)
        self.assertTrue(plan.sync_side == 'haptic')

    def test_haptic_target_bt_legacy_and_missing_libopus_warnings(self):
        plan = resolve_sync_plan(
            True, True, 'haptic', 0, transport='bt',
            downsampler='legacy', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(plan.haptic_delay_frames, 824)
        self.assertTrue(any('legacy' in w.lower() for w in plan.warnings))

        plan = resolve_sync_plan(
            True, True, 'haptic', 0, transport='bt',
            downsampler='quality', opus_lookahead_ms=0.0,
            libopus_available=False)
        self.assertEqual(plan.haptic_delay_frames, 256)
        self.assertTrue(any('libopus' in w.lower() for w in plan.warnings))
        self.assertTrue(any('lookahead' in w.lower()
                            for w in plan.warnings))

    def test_speaker_target_bt_and_manual_override(self):
        plan = resolve_sync_plan(
            True, True, 'speaker', 0, transport='bt',
            downsampler='quality', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(plan.sync_target, 'speaker')
        self.assertEqual(plan.sync_side, 'speaker')
        self.assertEqual(plan.speaker_delay_frames, 0)
        self.assertEqual(plan.haptic_delay_frames, 0)
        self.assertEqual(plan.warnings, [])

        plan = resolve_sync_plan(
            True, True, 'speaker', 5, transport='bt')
        self.assertEqual(plan.speaker_delay_frames, 240)
        self.assertEqual(plan.warnings, [])

        plan = resolve_sync_plan(
            False, True, 'speaker', 0, transport='bt',
            downsampler='quality', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(plan.sync_side, 'none')
        self.assertTrue(plan.sync_noop_no_cue)
        self.assertEqual(plan.speaker_delay_frames, 0)
        self.assertEqual(plan.haptic_delay_frames, 0)

    def test_auto_target_bt_selects_haptic_and_clamps_high_lookahead(self):
        plan = resolve_sync_plan(
            True, True, 'auto', 0, transport='bt',
            downsampler='quality', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(plan.sync_target, 'haptic')
        self.assertEqual(plan.sync_side, 'haptic')
        self.assertEqual(plan.haptic_delay_frames, 568)
        self.assertEqual(plan.speaker_delay_frames, 0)
        self.assertEqual(plan.warnings, [])

        plan = resolve_sync_plan(
            False, True, 'auto', 0, transport='bt',
            downsampler='legacy', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(plan.sync_target, 'haptic')
        self.assertEqual(plan.haptic_delay_frames, 824)
        self.assertTrue(any('legacy' in w.lower() for w in plan.warnings))

        plan = resolve_sync_plan(
            True, True, 'auto', 0, transport='bt',
            downsampler='quality', opus_lookahead_ms=300.0,
            libopus_available=True)
        self.assertEqual(plan.sync_target, 'haptic')
        self.assertEqual(plan.haptic_delay_frames, 9600)
        self.assertTrue(plan.delay_clamped)

        # Manual delay overrides the auto difference on the selected side.
        plan = resolve_sync_plan(
            True, True, 'auto', 3, transport='bt',
            downsampler='quality', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(plan.sync_target, 'haptic')
        self.assertEqual(plan.haptic_delay_frames, 144)

    def test_delay_frames_rounding_is_frozen(self):
        plan = resolve_sync_plan(True, True, 'speaker', 5.323)
        self.assertEqual(plan.speaker_delay_frames, 256)
        plan = resolve_sync_plan(True, True, 'speaker', 5.0)
        self.assertEqual(plan.speaker_delay_frames, 240)
        plan = resolve_sync_plan(True, True, 'speaker', 10.667)
        self.assertEqual(plan.speaker_delay_frames, 512)
        plan = resolve_sync_plan(True, True, 'speaker', 0.01)
        self.assertEqual(plan.speaker_delay_frames, 0)
        plan = resolve_sync_plan(True, True, 'speaker', 200)
        self.assertEqual(plan.speaker_delay_frames, 9600)
        self.assertFalse(plan.delay_clamped)

    def test_manual_negative_and_nonfinite_delay_rejected(self):
        for bad in (-1, -0.1, float('nan'), float('inf'), True):
            with self.assertRaises(SpeakerSyncError):
                resolve_sync_plan(True, True, 'speaker', bad)

    def test_invalid_target_transport_and_lookahead(self):
        with self.assertRaises(SpeakerSyncError):
            resolve_sync_plan(True, True, 'none', 0)
        with self.assertRaises(SpeakerSyncError):
            resolve_sync_plan(True, True, 'speaker', 0, transport='spdif')
        with self.assertRaises(SpeakerSyncError):
            resolve_sync_plan(True, True, 'auto', 0, transport='bt',
                              opus_lookahead_ms=-1.0)
        with self.assertRaises(SpeakerSyncError):
            resolve_sync_plan(True, True, 'auto', 0, transport='bt',
                              opus_lookahead_ms=float('nan'))
        for bad in (
                -1.0, float('nan'), float('inf'), float('-inf'), True,
                1e305, 1e308, MAX_OPUS_LOOKAHEAD_MS + 0.001):
            with self.subTest(bad=bad):
                with self.assertRaises(SpeakerSyncError) as ctx:
                    resolve_sync_plan(
                        True, True, 'auto', 0, transport='bt',
                        opus_lookahead_ms=bad)
                self.assertEqual(
                    ctx.exception.code, 'speaker_sync_invalid_lookahead')
                # Rejected consistently even when sync is disabled.
                with self.assertRaises(SpeakerSyncError) as ctx_off:
                    resolve_sync_plan(
                        True, False, 'auto', 0, transport='bt',
                        opus_lookahead_ms=bad)
                self.assertEqual(
                    ctx_off.exception.code,
                    'speaker_sync_invalid_lookahead')

    def test_resolve_sync_plan_lookahead_upper_bound(self):
        plan = resolve_sync_plan(
            True, True, 'auto', 0, transport='bt',
            downsampler='quality',
            opus_lookahead_ms=MAX_OPUS_LOOKAHEAD_MS,
            libopus_available=True)
        self.assertEqual(plan.sync_target, 'haptic')
        self.assertEqual(plan.haptic_delay_frames, 9600)
        self.assertTrue(plan.delay_clamped)
        # 300 ms remains legal and keeps the frozen historical behavior.
        plan = resolve_sync_plan(
            True, True, 'auto', 0, transport='bt',
            downsampler='quality', opus_lookahead_ms=300.0,
            libopus_available=True)
        self.assertEqual(plan.haptic_delay_frames, 9600)
        self.assertTrue(plan.delay_clamped)

    def test_plan_dataclass_and_as_dict(self):
        plan = resolve_sync_plan(True, True, 'auto', 5, transport='usb')
        self.assertIsInstance(plan, SyncPlan)
        data = plan.as_dict()
        self.assertEqual(
            list(data.keys()),
            ['sync_target', 'sync_side', 'sync_noop_no_cue',
             'haptic_delay_frames', 'speaker_delay_frames',
             'delay_clamped', 'warnings'])
        self.assertEqual(data['sync_target'], plan.sync_target)
        data['warnings'].append('mutated')
        self.assertEqual(plan.warnings, [])

    def test_full_truth_table_matrix_invariants(self):
        count = 0
        for cue in (False, True):
            for sync in (False, True):
                for target in ('auto', 'speaker', 'haptic'):
                    for transport in ('usb', 'bt'):
                        for downsampler in ('quality', 'legacy'):
                            for delay in (0, 5, 250):
                                for lookahead, libopus in (
                                        (6.5, True), (0.0, False)):
                                    plan = resolve_sync_plan(
                                        cue, sync, target, delay,
                                        transport=transport,
                                        downsampler=downsampler,
                                        opus_lookahead_ms=lookahead,
                                        libopus_available=libopus)
                                    count += 1
                                    if not sync:
                                        self.assertEqual(
                                            plan.sync_target, 'none')
                                        self.assertEqual(
                                            plan.sync_side, 'none')
                                        self.assertEqual(
                                            plan.haptic_delay_frames, 0)
                                        self.assertEqual(
                                            plan.speaker_delay_frames, 0)
                                        self.assertFalse(
                                            plan.delay_clamped)
                                        continue
                                    self.assertIn(
                                        plan.sync_target,
                                        ('haptic', 'speaker'))
                                    self.assertIn(
                                        plan.sync_side,
                                        ('haptic', 'speaker', 'none'))
                                    self.assertIn(
                                        plan.haptic_delay_frames,
                                        range(0, 9601))
                                    self.assertIn(
                                        plan.speaker_delay_frames,
                                        range(0, 9601))
                                    if plan.sync_side == 'haptic':
                                        self.assertEqual(
                                            plan.speaker_delay_frames, 0)
                                    elif plan.sync_side == 'speaker':
                                        self.assertEqual(
                                            plan.haptic_delay_frames, 0)
                                    else:
                                        self.assertTrue(
                                            plan.sync_noop_no_cue)
                                        self.assertEqual(
                                            plan.haptic_delay_frames, 0)
                                        self.assertEqual(
                                            plan.speaker_delay_frames, 0)
                                    if target == 'speaker' and not cue:
                                        self.assertEqual(
                                            plan.sync_side, 'none')
                                        self.assertTrue(
                                            plan.sync_noop_no_cue)
                                    if target == 'haptic':
                                        self.assertEqual(
                                            plan.sync_side, 'haptic')
                                        self.assertFalse(
                                            plan.sync_noop_no_cue)
                                    if delay == 250:
                                        self.assertTrue(
                                            plan.delay_clamped)
                                    if delay == 0 and transport == 'usb':
                                        self.assertFalse(
                                            plan.delay_clamped)
        self.assertEqual(count, 2 * 2 * 3 * 2 * 2 * 3 * 2)


if __name__ == '__main__':
    unittest.main()
