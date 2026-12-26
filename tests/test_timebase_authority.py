"""Tests for the single-source timebase authority (ADR-0014/0015)."""
from __future__ import annotations

import dataclasses
import json
import os
import sys
import tempfile
import types
import unittest
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import (  # noqa: E402
    btcodec,
    btstream,
    capabilities,
    latency_budget,
    speaker_sync,
    timebase,
)
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine  # noqa: E402
from ds5.timebase import (  # noqa: E402
    BT_PACKET_PERIOD_MS,
    BT_RESERVOIR_RATE,
    HOST_RATE,
    MAX_DELAY_FRAMES,
    MAX_DELAY_MS,
    OPUS_FRAME_SAMPLES,
    SPEAKER_CUE_STATUS_FIELDS,
    SpeakerSyncError,
    SyncPlan,
    TimebaseAuthority,
    TimebaseSnapshot,
    resolve_sync_plan,
    speaker_timebase,
)

EXPECTED_STATUS_FIELDS = (
    'cue_enabled', 'sync_enabled', 'sync_target', 'sync_side',
    'sync_noop_no_cue', 'queued', 'playing', 'total_frames',
    'cancelled_queued', 'cancelled_playing', 'late_cues',
    'delay_clamped',
)


class TimebaseConstantTests(unittest.TestCase):
    def test_required_constants_have_exact_values(self):
        self.assertEqual(HOST_RATE, 48000)
        self.assertEqual(BT_RESERVOIR_RATE, 45000)
        self.assertEqual(OPUS_FRAME_SAMPLES, 480)
        self.assertEqual(BT_PACKET_PERIOD_MS, 480 / 45000 * 1000)
        self.assertEqual(BT_PACKET_PERIOD_MS, 480.0 / 45000.0 * 1000.0)
        self.assertEqual(MAX_DELAY_MS, 200.0)
        self.assertEqual(MAX_DELAY_FRAMES, 9600)

    def test_modules_derive_the_same_public_and_private_values(self):
        self.assertEqual(speaker_sync.DELAY_RATE_HZ, HOST_RATE)
        self.assertEqual(speaker_sync.MAX_DELAY_FRAMES, MAX_DELAY_FRAMES)
        self.assertEqual(speaker_sync.MAX_DELAY_MS, MAX_DELAY_MS)
        self.assertEqual(speaker_sync.MAX_OPUS_LOOKAHEAD_MS,
                         timebase.MAX_OPUS_LOOKAHEAD_MS)
        self.assertEqual(speaker_sync.DEFAULT_DELAY_FADE_FRAMES, 240)
        self.assertEqual(speaker_sync.MAX_CUE_FRAMES, 96000)
        self.assertEqual(speaker_sync.TOTAL_CUE_FRAMES, 480000)

        self.assertEqual(btstream.STREAM_PERIOD, 480 / 45000.0)
        self.assertEqual(btstream.STREAM_PERIOD,
                         BT_PACKET_PERIOD_MS / 1000.0)

        self.assertEqual(latency_budget._DEFAULT_RATE, HOST_RATE)
        self.assertEqual(latency_budget._BT_STREAM_PERIOD_MS,
                         BT_PACKET_PERIOD_MS)
        self.assertEqual(latency_budget._ENGINE_HOP_MS, 10.0)
        self.assertEqual(latency_budget._HOST_SAMPLE_PERIOD_MS,
                         1000.0 / HOST_RATE)
        self.assertEqual(latency_budget._SPEAKER_DELAY_MAX_MS, MAX_DELAY_MS)
        self.assertEqual(latency_budget._QUALITY_GROUP_DELAY_SAMPLES, 255.5)
        self.assertEqual(round(latency_budget._QUALITY_GROUP_DELAY_MS, 3),
                         5.323)

        self.assertEqual(btcodec.INPUT_RATE, HOST_RATE)
        self.assertEqual(btcodec.RESERVOIR_RATE, BT_RESERVOIR_RATE)
        self.assertEqual(btcodec.OPUS_RATE, HOST_RATE)
        self.assertEqual(btcodec.OPUS_FRAME_SAMPLES, OPUS_FRAME_SAMPLES)
        self.assertEqual(btcodec.HAPTIC_BLOCK_SAMPLES_45K, 480)
        self.assertEqual(btcodec.QUALITY_HAPTIC_GROUP_DELAY_SAMPLES, 255.5)
        self.assertEqual(btcodec.QUALITY_HAPTIC_GROUP_DELAY_MS, 5.323)

    def test_capabilities_and_latency_budget_outputs_unchanged(self):
        bt_caps = capabilities.capability_table(
            capabilities.MODEL_DUALSENSE, capabilities.LINK_BT_HID)
        self.assertEqual(bt_caps.haptic.host_sample_rate, HOST_RATE)
        self.assertEqual(bt_caps.haptic.period_ms, 10.667)
        self.assertEqual(bt_caps.haptic.period_ms,
                         round(BT_PACKET_PERIOD_MS, 3))
        bridge_caps = capabilities.capability_table(
            capabilities.MODEL_DUALSENSE,
            capabilities.LINK_BT_BRIDGE_VIRTUAL_USB)
        self.assertEqual(bridge_caps.haptic.host_sample_rate, HOST_RATE)
        self.assertEqual(bridge_caps.haptic.period_ms, 10.667)
        usb_caps = capabilities.capability_table(
            capabilities.MODEL_DUALSENSE, capabilities.LINK_USB_WIRED)
        self.assertEqual(usb_caps.haptic.host_sample_rate, HOST_RATE)
        self.assertEqual(usb_caps.haptic.actuator_sample_rate, HOST_RATE)

        budget = latency_budget.build_latency_budget()
        comps = {item['name']: item for item in budget['components']}
        self.assertEqual(comps['engine_hop_ms']['value'], 10.0)
        self.assertAlmostEqual(comps['bt_stream_period_ms']['value'], 10.667,
                               places=3)
        self.assertEqual(comps['speaker_delay_ring_ms']['max'], 200.0)
        self.assertEqual(comps['quality_downsampler_group_delay_ms']['value'],
                         5.323)

    def test_timebase_module_imports_stdlib_only(self):
        source = Path(timebase.__file__).read_text(encoding='utf-8')
        self.assertNotIn('import numpy', source)
        self.assertNotIn('from . import btcodec\n', source.split(
            'def _query_libopus_lookahead', 1)[0])


class TimebasePublicApiTests(unittest.TestCase):
    def test_reexports_and_timebase_authority_model_match(self):
        self.assertIs(speaker_sync.resolve_sync_plan, resolve_sync_plan)
        self.assertIs(speaker_sync.speaker_timebase, speaker_timebase)
        self.assertIs(speaker_sync.SyncPlan, SyncPlan)
        self.assertIs(speaker_sync.SpeakerSyncError, SpeakerSyncError)
        self.assertIs(speaker_sync.SPEAKER_CUE_STATUS_FIELDS,
                      SPEAKER_CUE_STATUS_FIELDS)

        authority = TimebaseAuthority()
        tb = authority.timebase()
        self.assertEqual(tb, speaker_timebase())
        self.assertIs(tb['measured'], False)
        self.assertIs(tb['pending_hardware'], True)
        self.assertIsNot(tb['warnings'], speaker_timebase()['warnings'])

        tb2 = authority.timebase(
            downsampler='legacy', opus_lookahead_ms=6.5,
            libopus_available=True)
        self.assertEqual(
            tb2, speaker_timebase(downsampler='legacy',
                                  opus_lookahead_ms=6.5,
                                  libopus_available=True))
        self.assertEqual(tb2['get_lookahead'], 312)
        self.assertTrue(any('legacy' in w.lower() for w in tb2['warnings']))

    def test_resolve_plan_matches_frozen_truth_table_matrix(self):
        authority = TimebaseAuthority()
        count = 0
        for cue in (False, True):
            for sync in (False, True):
                for target in ('auto', 'speaker', 'haptic'):
                    for transport in ('usb', 'bt'):
                        for downsampler in ('quality', 'legacy'):
                            for delay in (0, 5, 250):
                                for lookahead, libopus in (
                                        (6.5, True), (0.0, False)):
                                    plan = authority.resolve_plan(
                                        cue, sync, target, delay,
                                        transport=transport,
                                        downsampler=downsampler,
                                        opus_lookahead_ms=lookahead,
                                        libopus_available=libopus)
                                    expected = resolve_sync_plan(
                                        cue, sync, target, delay,
                                        transport=transport,
                                        downsampler=downsampler,
                                        opus_lookahead_ms=lookahead,
                                        libopus_available=libopus)
                                    self.assertEqual(plan, expected)
                                    count += 1
        self.assertEqual(count, 2 * 2 * 3 * 2 * 2 * 3 * 2)

    def test_default_authority_is_modeled_pending_like_old_engine(self):
        authority = TimebaseAuthority()
        plan = authority.resolve_plan(
            True, True, 'auto', 0, transport='bt', downsampler='quality')
        old_default = resolve_sync_plan(
            True, True, 'auto', 0, transport='bt', downsampler='quality',
            opus_lookahead_ms=0.0, libopus_available=False)
        self.assertEqual(plan, old_default)
        self.assertEqual(plan.sync_target, 'haptic')
        self.assertEqual(plan.haptic_delay_frames, 256)

    def test_invalid_inputs_still_raise_stable_errors(self):
        authority = TimebaseAuthority()
        with self.assertRaises(SpeakerSyncError) as ctx:
            authority.resolve_plan(True, True, 'none', 0)
        self.assertEqual(ctx.exception.code, 'speaker_cue_invalid_target')
        with self.assertRaises(SpeakerSyncError) as ctx:
            authority.resolve_plan(True, True, 'auto', -1)
        self.assertEqual(ctx.exception.code, 'speaker_cue_invalid_delay')
        with self.assertRaises(SpeakerSyncError) as ctx:
            authority.resolve_plan(
                True, True, 'auto', 0, transport='bt',
                opus_lookahead_ms=-1.0)
        self.assertEqual(ctx.exception.code,
                         'speaker_sync_invalid_lookahead')


class TimebaseSnapshotTests(unittest.TestCase):
    def test_snapshot_is_readonly_with_frozen_flags_and_order(self):
        authority = TimebaseAuthority()
        snapshot = authority.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='speaker',
            delay_ms=5, transport='usb', downsampler='quality')
        self.assertIsInstance(snapshot, TimebaseSnapshot)
        self.assertEqual(snapshot.schema, 1)
        self.assertIs(snapshot.measured, False)
        self.assertIs(snapshot.pending_hardware, True)
        self.assertIsNotNone(snapshot.sync_plan)
        self.assertIs(snapshot.plan, snapshot.sync_plan)
        self.assertIs(snapshot.inputs, snapshot.provenance)
        self.assertIsInstance(snapshot.timebase, Mapping)
        self.assertIsInstance(snapshot.provenance, Mapping)
        self.assertIsInstance(snapshot.status, Mapping)
        self.assertEqual(tuple(snapshot.status.keys()),
                         EXPECTED_STATUS_FIELDS)
        self.assertEqual(tuple(snapshot.status.keys()),
                         SPEAKER_CUE_STATUS_FIELDS)
        self.assertEqual(snapshot.sync_plan.speaker_delay_frames, 240)

        with self.assertRaises(dataclasses.FrozenInstanceError):
            snapshot.measured = True
        with self.assertRaises(TypeError):
            snapshot.timebase['input_rate_hz'] = 1
        with self.assertRaises(TypeError):
            snapshot.provenance['transport'] = 'bt'
        with self.assertRaises(TypeError):
            snapshot.status['queued'] = 1
        with self.assertRaises(AttributeError):
            snapshot.timebase['warnings'].append('mutated')

        data = snapshot.as_dict()
        self.assertEqual(data['timebase'], speaker_timebase())
        self.assertEqual(data['sync_plan'], snapshot.sync_plan.as_dict())
        self.assertEqual(list(data['status'].keys()),
                         list(EXPECTED_STATUS_FIELDS))
        data['timebase']['warnings'].append('mutated')
        self.assertNotIn('mutated', snapshot.as_dict()['timebase']['warnings'])
        json.dumps(snapshot.as_dict())

    def test_provenance_reports_default_modeled_pending_inputs(self):
        snapshot = TimebaseAuthority().status_snapshot(
            cue_enabled=True, sync_enabled=True, target='auto', delay_ms=0,
            transport='usb', downsampler='quality')
        prov = snapshot.provenance
        self.assertEqual(prov['transport'], 'usb')
        self.assertEqual(prov['downsampler'], 'quality')
        self.assertEqual(prov['lookahead_source'], 'modeled_pending')
        self.assertIsNone(prov['opus_lookahead_ms'])
        self.assertIs(prov['libopus_available'], False)
        self.assertIs(prov['lookahead_provider'], False)
        self.assertIsNone(prov['lookahead_error'])
        self.assertIs(prov['plan_resolved'], True)
        self.assertIs(prov['plan_fallback'], False)
        self.assertIsNone(prov['resolver_error'])
        self.assertIsNone(prov['timebase_error'])
        self.assertEqual(prov['status_source'], 'plan')


class TimebaseAuthorityInjectionTests(unittest.TestCase):
    def test_lookahead_provider_injection_reaches_plan_and_timebase(self):
        calls = []

        def provider():
            calls.append(1)
            return {'opus_lookahead_ms': 6.5, 'libopus_available': True}

        authority = TimebaseAuthority(
            lookahead_provider=provider, transport='bt',
            downsampler='quality')
        snapshot = authority.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='auto', delay_ms=0)
        self.assertEqual(calls, [1])
        self.assertEqual(snapshot.sync_plan.sync_target, 'haptic')
        self.assertEqual(snapshot.sync_plan.haptic_delay_frames, 568)
        self.assertEqual(snapshot.sync_plan.warnings, [])
        self.assertEqual(snapshot.warnings, ())
        self.assertEqual(snapshot.provenance['lookahead_source'], 'provider')
        self.assertEqual(snapshot.provenance['opus_lookahead_ms'], 6.5)
        self.assertIs(snapshot.provenance['libopus_available'], True)
        self.assertIs(snapshot.provenance['lookahead_provider'], True)
        tb = snapshot.as_dict()['timebase']
        self.assertEqual(tb['opus_lookahead_ms'], 6.5)
        self.assertEqual(tb['get_lookahead'], 312)
        self.assertEqual(tb['first_packet_delay_ms'], 17.167)
        self.assertEqual(tb['warnings'], [])

        # Direct resolve_plan also uses the provider.
        plan = authority.resolve_plan(
            True, True, 'auto', 0)
        self.assertEqual(plan.haptic_delay_frames, 568)
        self.assertEqual(calls, [1, 1])

    def test_explicit_parameters_and_method_overrides(self):
        explicit = TimebaseAuthority(
            opus_lookahead_ms=6.5, libopus_available=True,
            transport='bt', downsampler='quality')
        snapshot = explicit.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='auto', delay_ms=0)
        self.assertEqual(snapshot.provenance['lookahead_source'], 'explicit')
        self.assertEqual(snapshot.sync_plan.haptic_delay_frames, 568)
        self.assertEqual(snapshot.warnings, ())

        default = TimebaseAuthority(transport='bt', downsampler='quality')
        snapshot2 = default.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='auto', delay_ms=0,
            opus_lookahead_ms=6.5, libopus_available=True)
        self.assertEqual(snapshot2.provenance['lookahead_source'], 'explicit')
        self.assertEqual(snapshot2.sync_plan.haptic_delay_frames, 568)

        # Provider takes precedence when no per-call override is supplied.
        provider_authority = TimebaseAuthority(
            lookahead_provider=lambda: (4.0, True), transport='bt')
        snapshot3 = provider_authority.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='auto', delay_ms=0)
        self.assertEqual(snapshot3.provenance['lookahead_source'], 'provider')
        self.assertAlmostEqual(
            snapshot3.provenance['opus_lookahead_ms'], 4.0)

    def test_warnings_are_explicitly_preserved(self):
        authority = TimebaseAuthority(transport='bt', downsampler='legacy')
        snapshot = authority.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='auto', delay_ms=0)
        plan = snapshot.sync_plan
        self.assertEqual(plan.haptic_delay_frames, 512)
        self.assertTrue(any('legacy' in w.lower() for w in plan.warnings))
        self.assertTrue(any('libopus' in w.lower() for w in plan.warnings))
        for warning in plan.warnings:
            self.assertIn(warning, snapshot.warnings)
        for warning in snapshot.timebase['warnings']:
            self.assertIn(warning, snapshot.warnings)
        self.assertEqual(plan.warnings[0],
                         'BT legacy haptics downsampler delay unknown; '
                         'modeled as 0.0 ms')

    def test_provider_warnings_and_failures_are_explained(self):
        provider_authority = TimebaseAuthority(
            lookahead_provider=lambda: {
                'opus_lookahead_ms': 4.0,
                'libopus_available': False,
                'warnings': ['provider note'],
            },
            transport='bt', downsampler='quality')
        snapshot = provider_authority.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='auto', delay_ms=0)
        self.assertIn('provider note', snapshot.warnings)
        self.assertTrue(any('libopus' in w.lower() for w in snapshot.warnings))
        self.assertEqual(snapshot.sync_plan.haptic_delay_frames, 448)

        def boom():
            raise RuntimeError('no opus')

        failed = TimebaseAuthority(
            lookahead_provider=boom, transport='bt', downsampler='quality')
        snapshot2 = failed.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='auto', delay_ms=0)
        self.assertEqual(snapshot2.provenance['lookahead_source'],
                         'provider_error')
        self.assertIn('RuntimeError', snapshot2.provenance['lookahead_error'])
        self.assertTrue(any('lookahead provider failed' in w
                            for w in snapshot2.warnings))
        self.assertIs(snapshot2.provenance['plan_fallback'], False)
        self.assertEqual(snapshot2.sync_plan.haptic_delay_frames, 256)

        unavailable = TimebaseAuthority(
            lookahead_provider=lambda: None, transport='bt')
        snapshot3 = unavailable.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='auto', delay_ms=0)
        self.assertEqual(snapshot3.provenance['lookahead_source'],
                         'provider_unavailable')
        self.assertTrue(any('returned no value' in w
                            for w in snapshot3.warnings))

        invalid = TimebaseAuthority(
            lookahead_provider=lambda: (-1.0, True), transport='bt')
        snapshot4 = invalid.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='auto', delay_ms=0)
        self.assertEqual(snapshot4.provenance['lookahead_source'],
                         'provider_error')
        self.assertTrue(any('invalid input' in w for w in snapshot4.warnings))


class TimebaseAuthorityFallbackTests(unittest.TestCase):
    def test_resolver_exception_returns_historical_fallback_plus_warning(self):
        authority = TimebaseAuthority()
        with mock.patch.object(
                timebase, 'resolve_sync_plan',
                side_effect=RuntimeError('resolver down')):
            snapshot = authority.status_snapshot(
                cue_enabled=True, sync_enabled=True, target='auto',
                delay_ms=50, transport='usb')
        fallback = snapshot.sync_plan
        self.assertEqual(
            fallback,
            SyncPlan(sync_target='none', sync_side='none',
                     sync_noop_no_cue=False, haptic_delay_frames=0,
                     speaker_delay_frames=0, delay_clamped=False,
                     warnings=[]))
        self.assertEqual(fallback.warnings, [])
        self.assertIs(snapshot.measured, False)
        self.assertIs(snapshot.pending_hardware, True)
        self.assertIs(snapshot.provenance['plan_resolved'], False)
        self.assertIs(snapshot.provenance['plan_fallback'], True)
        self.assertEqual(snapshot.provenance['resolver_error'],
                         {'type': 'RuntimeError', 'message': 'resolver down',
                          'code': None})
        self.assertTrue(any('resolver down' in w for w in snapshot.warnings))
        self.assertEqual(snapshot.status['cue_enabled'], True)
        self.assertEqual(snapshot.status['sync_enabled'], True)
        self.assertEqual(snapshot.status['sync_target'], 'none')
        self.assertEqual(snapshot.status['sync_side'], 'none')
        self.assertFalse(snapshot.status['sync_noop_no_cue'])
        self.assertFalse(snapshot.status['delay_clamped'])

    def test_invalid_target_is_also_explained_in_snapshot(self):
        authority = TimebaseAuthority()
        snapshot = authority.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='none', delay_ms=0,
            transport='usb')
        self.assertIs(snapshot.provenance['plan_fallback'], True)
        self.assertEqual(snapshot.provenance['resolver_error']['code'],
                         'speaker_cue_invalid_target')
        self.assertEqual(snapshot.sync_plan.sync_target, 'none')
        self.assertTrue(any('speaker_cue_invalid_target' in w
                            for w in snapshot.warnings))

    def test_disabled_snapshot_keeps_no_plan_like_engine_default(self):
        snapshot = TimebaseAuthority().status_snapshot(
            cue_enabled=False, sync_enabled=False, target='auto', delay_ms=0,
            transport='usb', plan=None)
        self.assertIsNone(snapshot.sync_plan)
        self.assertIs(snapshot.measured, False)
        self.assertIs(snapshot.pending_hardware, True)
        self.assertIs(snapshot.provenance['lane_present'], False)
        status = snapshot.status
        self.assertFalse(status['cue_enabled'])
        self.assertFalse(status['sync_enabled'])
        self.assertEqual(status['sync_target'], 'none')
        self.assertEqual(status['sync_side'], 'none')
        self.assertFalse(status['sync_noop_no_cue'])
        self.assertFalse(status['delay_clamped'])
        self.assertEqual(
            tuple(snapshot.status.keys()), EXPECTED_STATUS_FIELDS)


class TimebaseDelayFramesTests(unittest.TestCase):
    def test_delay_frames_side_selection_and_single_source_clamp(self):
        authority = TimebaseAuthority()
        self.assertEqual(authority.delay_frames(None), 0)
        haptic = resolve_sync_plan(True, True, 'haptic', 5)
        self.assertEqual(haptic.sync_side, 'haptic')
        self.assertEqual(authority.delay_frames(haptic), 0)
        speaker = resolve_sync_plan(True, True, 'speaker', 5)
        self.assertEqual(speaker.speaker_delay_frames, 240)
        self.assertEqual(authority.delay_frames(speaker), 240)
        max_plan = resolve_sync_plan(True, True, 'speaker', 250)
        self.assertEqual(max_plan.speaker_delay_frames, MAX_DELAY_FRAMES)
        self.assertEqual(authority.delay_frames(max_plan), MAX_DELAY_FRAMES)

        oversized = types.SimpleNamespace(
            sync_side='speaker',
            speaker_delay_frames=MAX_DELAY_FRAMES + 500)
        self.assertEqual(authority.delay_frames(oversized),
                         MAX_DELAY_FRAMES)
        self.assertEqual(TimebaseAuthority.delay_frames(oversized),
                         MAX_DELAY_FRAMES)
        self.assertEqual(authority.delay_frames(types.SimpleNamespace(
            sync_side='speaker', speaker_delay_frames=-10)), 0)
        self.assertEqual(authority.delay_frames(types.SimpleNamespace(
            sync_side='speaker', speaker_delay_frames='bad')), 0)
        self.assertEqual(authority.delay_frames(types.SimpleNamespace(
            sync_side='speaker', speaker_delay_frames=0)), 0)


class TimebaseStatusSnapshotTests(unittest.TestCase):
    def test_status_fields_derive_from_plan_and_config(self):
        authority = TimebaseAuthority()
        disabled = authority.status_snapshot(
            cue_enabled=False, sync_enabled=False, target='auto', delay_ms=0,
            transport='usb')
        self.assertEqual(tuple(disabled.status.keys()),
                         EXPECTED_STATUS_FIELDS)
        self.assertEqual(list(disabled.status.values()), [
            False, False, 'none', 'none', False, 0, 0, 0, 0, 0, 0, False])

        enabled = authority.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='speaker',
            delay_ms=5, transport='usb')
        self.assertEqual(list(enabled.status.keys()),
                         list(EXPECTED_STATUS_FIELDS))
        self.assertEqual(enabled.status['sync_target'], 'speaker')
        self.assertEqual(enabled.status['sync_side'], 'speaker')
        self.assertFalse(enabled.status['sync_noop_no_cue'])
        self.assertFalse(enabled.status['delay_clamped'])

        cue_only = authority.status_snapshot(
            cue_enabled=True, sync_enabled=False, target='speaker',
            delay_ms=50, transport='usb')
        self.assertEqual(cue_only.status['sync_target'], 'none')
        self.assertEqual(cue_only.status['sync_side'], 'none')
        self.assertFalse(cue_only.status['sync_noop_no_cue'])
        self.assertFalse(cue_only.status['delay_clamped'])
        self.assertTrue(cue_only.status['cue_enabled'])

        no_cue = authority.status_snapshot(
            cue_enabled=False, sync_enabled=True, target='speaker',
            delay_ms=50, transport='usb')
        self.assertEqual(no_cue.status['sync_target'], 'speaker')
        self.assertEqual(no_cue.status['sync_side'], 'none')
        self.assertTrue(no_cue.status['sync_noop_no_cue'])

    def test_lane_status_injection_keeps_fixed_field_order_and_values(self):
        authority = TimebaseAuthority()
        lane_status = {
            'cue_enabled': True,
            'sync_enabled': True,
            'sync_target': 'haptic',
            'sync_side': 'haptic',
            'sync_noop_no_cue': False,
            'queued': 3,
            'playing': 2,
            'total_frames': 4800,
            'cancelled_queued': 1,
            'cancelled_playing': 0,
            'late_cues': 4,
            'delay_clamped': True,
            'ignored_extra': 'x',
        }
        plan = resolve_sync_plan(
            True, True, 'haptic', 5, transport='usb', downsampler='quality')
        snapshot = authority.status_snapshot(
            cue_enabled=True, sync_enabled=True, target='haptic', delay_ms=5,
            transport='usb', plan=plan, lane_status=lane_status)
        self.assertEqual(tuple(snapshot.status.keys()),
                         EXPECTED_STATUS_FIELDS)
        self.assertNotIn('ignored_extra', snapshot.status)
        self.assertEqual(snapshot.status['queued'], 3)
        self.assertEqual(snapshot.status['playing'], 2)
        self.assertEqual(snapshot.status['total_frames'], 4800)
        self.assertEqual(snapshot.status['cancelled_queued'], 1)
        self.assertEqual(snapshot.status['late_cues'], 4)
        self.assertTrue(snapshot.status['delay_clamped'])
        self.assertEqual(snapshot.provenance['status_source'], 'lane')
        self.assertIs(snapshot.provenance['lane_present'], True)


class EngineTimebaseIntegrationTests(unittest.TestCase):
    def _config(self, tmp, values):
        path = os.path.join(tmp, 'config.json')
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(values, handle)
        return Config(path)

    def test_default_engine_status_snapshot_and_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = Engine(self._config(tmp, {}))
            status = engine.speaker_cue_status()
            snapshot = engine._timebase_snapshot
            self.assertIsInstance(snapshot, TimebaseSnapshot)
            self.assertIs(snapshot.measured, False)
            self.assertIs(snapshot.pending_hardware, True)
            self.assertIsNone(snapshot.sync_plan)
            self.assertEqual(tuple(status.keys()), EXPECTED_STATUS_FIELDS)
            self.assertEqual(tuple(snapshot.status.keys()),
                             EXPECTED_STATUS_FIELDS)
            self.assertFalse(status['cue_enabled'])
            self.assertFalse(status['sync_enabled'])

    def test_engine_resolver_exception_records_snapshot_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                    timebase, 'resolve_sync_plan',
                    side_effect=RuntimeError('engine resolver down')):
                engine = Engine(self._config(
                    tmp, {'speaker_cue_enabled': True,
                          'speaker_sync_enabled': True,
                          'speaker_sync_target': 'speaker',
                          'speaker_cue_delay_ms': 50}))
            snapshot = engine._timebase_snapshot
            self.assertIsInstance(snapshot, TimebaseSnapshot)
            self.assertIs(snapshot.provenance['plan_fallback'], True)
            self.assertEqual(snapshot.sync_plan.sync_target, 'none')
            self.assertEqual(snapshot.sync_plan.sync_side, 'none')
            self.assertEqual(snapshot.sync_plan.haptic_delay_frames, 0)
            self.assertEqual(snapshot.sync_plan.speaker_delay_frames, 0)
            self.assertFalse(snapshot.sync_plan.delay_clamped)
            self.assertEqual(snapshot.sync_plan.warnings, [])
            self.assertTrue(any('engine resolver down' in w
                                for w in snapshot.warnings))
            status = engine.speaker_cue_status()
            self.assertEqual(tuple(status.keys()), EXPECTED_STATUS_FIELDS)
            self.assertTrue(status['cue_enabled'])
            self.assertTrue(status['sync_enabled'])
            self.assertEqual(status['sync_target'], 'none')
            self.assertEqual(status['sync_side'], 'none')
            self.assertEqual(engine._speaker_delay_frames(
                snapshot.sync_plan), 0)


if __name__ == '__main__':
    unittest.main()
