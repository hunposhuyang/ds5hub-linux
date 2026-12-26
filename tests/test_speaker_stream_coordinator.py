"""Deterministic tests for the SpeakerStreamCoordinator deep module."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.btstream import (  # noqa: E402
    BtStreamPipeline,
    STREAM_MODE_FULL,
    STREAM_MODE_HAPTICS,
    STREAM_MODE_IDLE,
)
from ds5.bridge_lifecycle import BridgeLifecycle  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402
from ds5.render_session import (  # noqa: E402
    GenerationSnapshot,
    RenderSession,
)
from ds5.speaker_stream import (  # noqa: E402
    BridgeStreamModeSource,
    CueDecision,
    SpeakerStreamCoordinator,
    StaticStreamModeSource,
    StreamModeReading,
    StreamModeSource,
    create_speaker_cue_lane,
    normalize_stream_mode,
)
from ds5.speaker_sync import (  # noqa: E402
    SPEAKER_CUE_STATUS_FIELDS,
    SpeakerSyncError,
)

EXPECTED_FIELDS = (
    'cue_enabled', 'sync_enabled', 'sync_target', 'sync_side',
    'sync_noop_no_cue', 'queued', 'playing', 'total_frames',
    'cancelled_queued', 'cancelled_playing', 'late_cues',
    'delay_clamped',
)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = float(now)
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.now

    def advance(self, seconds):
        with self.lock:
            self.now += float(seconds)


class DictConfigPort:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def get(self, key, default=None):
        return self.values.get(key, default)

    def sanitize(self, key, value):
        return value


class RecordingLane:
    """Minimal lane double exposing only public capabilities."""

    def __init__(self, *, has_work=False, paused=False, last_drain_ns=0,
                 render_result=None):
        self.work = bool(has_work)
        self._paused = bool(paused)
        self.last_drain_ns = int(last_drain_ns)
        self.render_result = render_result
        self.prepare_calls = []
        self.enqueue_calls = []
        self.clear_calls = 0
        self.cancel_calls = []
        self.pause_clear_calls = 0
        self.advance_calls = []
        self.render_calls = []
        self.set_enabled_calls = []
        self.on_prepare = None
        self.next_token = 1

    @property
    def paused(self):
        return self._paused

    def has_work(self):
        return self.work

    def prepare_enqueue(self, left, right, *, start_sample=None, gain=1.0,
                        delay_frames=0):
        self.prepare_calls.append(
            (start_sample, gain, delay_frames))
        if self.on_prepare is not None:
            self.on_prepare()
        return ('prepared', int(np.asarray(left).shape[0]))

    def enqueue_prepared(self, prepared):
        self.enqueue_calls.append(prepared)
        token = self.next_token
        self.next_token += 1
        self.work = True
        return token

    def cancel(self, token):
        self.cancel_calls.append(token)
        return bool(token) not in (999,)

    def clear_now(self):
        self.clear_calls += 1
        self.work = False

    def set_enabled(self, enabled):
        self.set_enabled_calls.append(bool(enabled))
        if enabled:
            self._paused = False

    def pause_clear(self):
        self.pause_clear_calls += 1
        self._paused = True

    def advance_pause(self, start_sample, n):
        self.advance_calls.append((int(start_sample), int(n)))

    def render_at(self, start_sample, n):
        self.render_calls.append((int(start_sample), int(n)))
        if self.render_result is not None:
            return self.render_result(start_sample, n)
        return (np.full(int(n), 0.25, dtype=np.float32),
                np.full(int(n), -0.25, dtype=np.float32))


def _lane_config(**extra):
    values = {
        'speaker_cue_enabled': True,
        'speaker_sync_enabled': False,
        'speaker_sync_target': 'auto',
        'speaker_cue_delay_ms': 0,
        'bt_haptics_downsampler': 'legacy',
    }
    values.update(extra)
    return DictConfigPort(values)


def _coordinator(*, mode='FULL', uses_bt_bridge=False, config=None,
                 clock=None, lane_source=None, **kwargs):
    clock = clock if clock is not None else FakeClock()
    source = lane_source or StaticStreamModeSource(
        mode, uses_bt_bridge=uses_bt_bridge,
        bridge_present=uses_bt_bridge)
    coord = SpeakerStreamCoordinator(
        io_lock=threading.RLock(),
        config_port=config if config is not None else _lane_config(),
        clock=clock,
        mode_source=source,
        **kwargs)
    coord.set_mode(mode, uses_bt_bridge=uses_bt_bridge, source='init')
    return coord, source, clock


class StreamModeSourceTests(unittest.TestCase):
    def test_normalize_and_static_source(self):
        self.assertEqual(normalize_stream_mode(' full '), 'FULL')
        self.assertEqual(normalize_stream_mode('haptics'), 'HAPTICS')
        self.assertEqual(normalize_stream_mode('Idle'), 'IDLE')
        for bad in (None, '', 'bogus', 1, object()):
            self.assertIsNone(normalize_stream_mode(bad))
        source = StaticStreamModeSource('haptics', uses_bt_bridge=True)
        reading = source.read()
        self.assertEqual(reading.mode, 'HAPTICS')
        self.assertTrue(reading.observed)
        self.assertTrue(reading.uses_bt_bridge)
        self.assertTrue(source.read_reading().observed)

    def test_bridge_stream_mode_source_reads_lifecycle_observation(self):
        calls = []

        class Bridge:
            def observe(self, include_metrics=True):
                calls.append(bool(include_metrics))
                return {
                    'running': True,
                    'backend_present': True,
                    'metrics': {'stream_mode': '  haptics  '},
                }

        lifecycle = BridgeLifecycle()
        lifecycle.set_current(Bridge())
        source = BridgeStreamModeSource(
            lifecycle, uses_bt_bridge_provider=lambda: True)
        reading = source.read()
        self.assertEqual(reading.mode, 'HAPTICS')
        self.assertTrue(reading.observed)
        self.assertTrue(reading.uses_bt_bridge)
        self.assertTrue(reading.bridge_present)
        self.assertEqual(calls, [True])

    def test_bridge_stream_mode_source_error_and_raw_usb(self):
        class BrokenBridge:
            def observe(self, include_metrics=True):
                raise RuntimeError('observe failed')

        lifecycle = BridgeLifecycle()
        lifecycle.set_current(BrokenBridge())
        source = BridgeStreamModeSource(
            lifecycle, uses_bt_bridge_provider=lambda: True)
        reading = source.read()
        self.assertIsNone(reading.mode)
        self.assertFalse(reading.observed)
        self.assertTrue(reading.uses_bt_bridge)

        source_raw = BridgeStreamModeSource(
            lifecycle, uses_bt_bridge_provider=lambda: False)
        raw = source_raw.read()
        self.assertFalse(raw.uses_bt_bridge)
        self.assertFalse(raw.observed)
        self.assertIsNone(raw.mode)


class StreamModeViewTests(unittest.TestCase):
    def test_deterministic_fake_clock_mode_transitions_and_notifications(self):
        clock = FakeClock(100.0)
        source = StaticStreamModeSource(
            'FULL', uses_bt_bridge=True, bridge_present=True, source='fake')
        transitions = []
        reports = []
        coord = SpeakerStreamCoordinator(
            io_lock=threading.RLock(),
            config_port=_lane_config(),
            clock=clock,
            mode_source=source,
            status_sink=reports.append,
            on_mode_change=transitions.append)
        coord.bind_generation(0, uses_bt_bridge=True)
        self.assertEqual(coord.mode_view().mode, 'FULL')
        self.assertEqual(coord.mode_view().uses_bt_bridge, True)

        clock.advance(0.02)
        coord.refresh_mode()
        self.assertEqual(transitions, [])
        self.assertEqual(coord.mode_view().revision, 0)

        source.set_mode('haptics', uses_bt_bridge=True, bridge_present=True)
        clock.advance(0.02)
        view = coord.refresh_mode()
        self.assertEqual(view.mode, 'HAPTICS')
        self.assertEqual(view.revision, 1)
        self.assertEqual(len(transitions), 1)
        event = transitions[0]
        self.assertEqual((event.previous, event.mode), ('FULL', 'HAPTICS'))
        self.assertEqual((event.old, event.new), ('FULL', 'HAPTICS'))
        self.assertEqual(event.revision, 1)
        self.assertEqual(event.source, 'fake')
        self.assertAlmostEqual(event.timestamp, 100.04)

        source.set_mode('idle', uses_bt_bridge=True, bridge_present=True)
        clock.advance(0.02)
        view = coord.refresh_mode()
        self.assertEqual(view.mode, 'IDLE')
        self.assertEqual(view.revision, 2)
        self.assertEqual(transitions[-1].previous, 'HAPTICS')

        source.set_mode('bogus', uses_bt_bridge=True, bridge_present=True)
        self.assertEqual(coord.refresh_mode().mode, 'IDLE')
        self.assertEqual(coord.mode_view().revision, 2)
        self.assertEqual(len(transitions), 2)

        source.set_mode(None, observed=False, uses_bt_bridge=True,
                        bridge_present=True)
        self.assertEqual(coord.refresh_mode().mode, 'IDLE')
        self.assertEqual(len(transitions), 2)

        source.set_mode('full', uses_bt_bridge=True, bridge_present=True)
        view = coord.refresh_mode()
        self.assertEqual(view.mode, 'FULL')
        self.assertEqual(view.revision, 3)
        self.assertEqual(transitions[-1].previous, 'IDLE')
        self.assertTrue(reports)
        self.assertEqual(reports[-1]['mode'], 'FULL')
        self.assertEqual(reports[-1]['generation_token'], 0)

    def test_raw_usb_forces_full_and_preserves_binding_transport_updates(self):
        clock = FakeClock(1.0)
        source = StaticStreamModeSource(
            'HAPTICS', uses_bt_bridge=True, bridge_present=True)
        coord, source, _clock = _coordinator(
            mode='HAPTICS', uses_bt_bridge=True, clock=clock,
            lane_source=source)
        lane = RecordingLane(has_work=True)
        coord.bind_generation(3, lane=lane, uses_bt_bridge=True)
        coord.refresh_mode()
        self.assertEqual(coord.mode_view().mode, 'HAPTICS')
        self.assertTrue(coord.mode_view().uses_bt_bridge)

        # Entering FULL clears pending wake even if mode was already FULL.
        bind = coord.binding_view()
        coord.bind_generation(3, lane=lane, uses_bt_bridge=True, wake=True)
        self.assertTrue(coord.cue_wake)
        coord.set_mode('full')
        self.assertFalse(coord.cue_wake)
        self.assertEqual(coord.mode_view().mode, 'FULL')
        self.assertEqual(bind.token, 3)

        # A raw/USB transport always forces FULL and clears wake.
        coord.bind_generation(3, lane=lane, uses_bt_bridge=True, wake=True)
        source.set_mode('HAPTICS', uses_bt_bridge=False, bridge_present=False)
        view = coord.refresh_mode()
        self.assertEqual(view.mode, 'FULL')
        self.assertFalse(view.uses_bt_bridge)
        self.assertFalse(coord.binding_view().uses_bt_bridge)
        self.assertFalse(coord.cue_wake)
        decision = coord.authorize_block(
            3, basic_playable=True)
        self.assertFalse(decision.uses_bt_bridge)
        self.assertEqual(decision.mode, 'FULL')
        self.assertTrue(decision.active)

        # set_mode can publish explicit transport/mode together.
        coord.set_mode('HAPTICS', uses_bt_bridge=True, source='test')
        self.assertEqual(coord.mode_view().mode, 'HAPTICS')
        self.assertTrue(coord.mode_view().uses_bt_bridge)
        self.assertTrue(coord.binding_view().uses_bt_bridge)

    def test_pipeline_fake_clock_full_haptics_idle_boundaries(self):
        clock = FakeClock(1000.0)
        pipeline = BtStreamPipeline(
            reservoir=types.SimpleNamespace(
                feed=lambda left, right: [], reset=lambda: None),
            downsampler=types.SimpleNamespace(
                feed=lambda left, right: [], reset=lambda: None))
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_IDLE, generation=1)

        class PipelineModeSource(StreamModeSource):
            def read(self):
                return StreamModeReading(
                    mode=pipeline.mode_snapshot(), observed=True,
                    uses_bt_bridge=True, bridge_present=True,
                    source='pipeline')

        coord = SpeakerStreamCoordinator(
            io_lock=threading.RLock(),
            config_port=_lane_config(),
            clock=clock,
            mode_source=PipelineModeSource())
        transitions = []
        coord.add_mode_listener(transitions.append)
        coord.bind_generation(0, uses_bt_bridge=True)
        self.assertEqual(coord.refresh_mode().mode, 'IDLE')

        def block(speaker=0, haptic=0):
            arr = np.zeros((4, 4), dtype=np.int16)
            if speaker:
                arr[:, 0] = speaker
                arr[:, 1] = speaker
            if haptic:
                arr[:, 2] = haptic
                arr[:, 3] = haptic
            return arr

        transitions.clear()
        pipeline.observe_parsed_block(block(8000, 4000), 1.0, clock())
        self.assertEqual(coord.refresh_mode().mode, 'FULL')
        self.assertEqual(transitions[-1].previous, 'IDLE')
        self.assertEqual(transitions[-1].mode, 'FULL')

        clock.advance(2.1)
        pipeline.observe_parsed_block(block(0, 4000), 1.0, clock())
        self.assertEqual(pipeline.mode, STREAM_MODE_HAPTICS)
        self.assertEqual(coord.refresh_mode().mode, 'HAPTICS')
        self.assertEqual(transitions[-1].previous, 'FULL')
        self.assertEqual(transitions[-1].mode, 'HAPTICS')

        clock.advance(0.31)
        pipeline.observe_parsed_block(block(), 1.0, clock())
        self.assertEqual(pipeline.mode, STREAM_MODE_IDLE)
        self.assertEqual(coord.refresh_mode().mode, 'IDLE')
        self.assertEqual(transitions[-1].previous, 'HAPTICS')
        self.assertEqual(transitions[-1].mode, 'IDLE')
        self.assertEqual(
            [event.mode for event in transitions],
            ['FULL', 'HAPTICS', 'IDLE'])


class WakeAuthorizationTests(unittest.TestCase):
    def test_wake_authorization_matrix(self):
        for uses_bt in (False, True):
            for mode in ('FULL', 'HAPTICS', 'IDLE'):
                for basic in (False, True):
                    for wake in (False, True):
                        for has_work in (False, True):
                            with self.subTest(
                                    uses_bt=uses_bt, mode=mode,
                                    basic=basic, wake=wake,
                                    has_work=has_work):
                                coord, _source, _clock = _coordinator()
                                coord.set_mode(mode)
                                lane = RecordingLane(has_work=has_work)
                                coord.bind_generation(
                                    1, lane=lane,
                                    uses_bt_bridge=uses_bt, wake=wake)
                                mode_now = mode if uses_bt else 'FULL'
                                expected_wake = False
                                if (lane is not None and uses_bt
                                        and mode_now != 'FULL'):
                                    expected_wake = wake
                                    if not (basic and has_work):
                                        expected_wake = False
                                expected_active = bool(
                                    basic and (
                                        mode_now == 'FULL'
                                        or expected_wake))
                                decision = coord.authorize_block(
                                    1, basic_playable=basic)
                                self.assertIsInstance(
                                    decision, CueDecision)
                                self.assertEqual(decision.token, 1)
                                self.assertIs(decision.lane, lane)
                                self.assertEqual(decision.mode, mode_now)
                                self.assertEqual(
                                    decision.uses_bt_bridge, uses_bt)
                                self.assertEqual(
                                    decision.active, expected_active)
                                self.assertEqual(
                                    decision.wake, expected_wake)
                                self.assertFalse(decision.stale)
                                self.assertEqual(
                                    decision.cue_mode,
                                    'active' if expected_active else 'paused')
                                self.assertEqual(
                                    coord.binding_view().wake,
                                    expected_wake)

    def test_authorize_without_lane_and_stale_token(self):
        coord, source, _clock = _coordinator()
        source.set_mode('HAPTICS', uses_bt_bridge=True, bridge_present=True)
        coord.refresh_mode()
        coord.bind_generation(2, lane=None, uses_bt_bridge=True, wake=True)
        decision = coord.authorize_block(1, basic_playable=True)
        self.assertTrue(decision.stale)
        self.assertFalse(decision.active)
        self.assertIsNone(decision.lane)
        self.assertEqual(decision.reason, 'stale_generation')
        # Stale decision never mutates the current binding's wake.
        self.assertTrue(coord.cue_wake)
        self.assertEqual(coord.binding_view().token, 2)

        current = coord.authorize_block(2, basic_playable=True)
        self.assertFalse(current.stale)
        self.assertIsNone(current.lane)
        self.assertFalse(current.active)
        self.assertFalse(current.wake)
        self.assertFalse(coord.cue_wake)
        self.assertEqual(current.mode, 'HAPTICS')

    def test_non_full_new_cue_wakes_full_and_completion_clears(self):
        coord, _source, _clock = _coordinator(mode='IDLE', uses_bt_bridge=True)
        lane = create_speaker_cue_lane(
            coord.resolve_sync_plan(None)[0], coord.speaker_config())
        coord.bind_generation(7, lane=lane, uses_bt_bridge=True)
        self.assertFalse(coord.cue_wake)
        token = coord.schedule_cue(
            np.full(1440, 0.5, np.float32),
            np.full(1440, 0.25, np.float32))
        self.assertEqual(token, 1)
        self.assertTrue(coord.cue_wake)
        self.assertTrue(lane.has_work())

        decision = coord.authorize_block(7, basic_playable=True)
        self.assertEqual(decision.mode, 'IDLE')
        self.assertTrue(decision.active)
        self.assertTrue(decision.wake)
        self.assertTrue(coord.cue_wake)
        result = coord.apply_cue(decision, 0, HOP)
        self.assertTrue(result.active)
        self.assertEqual(lane.status()['playing'], 1)
        self.assertTrue(coord.cue_wake)

        # Entering FULL clears wake; rendering continues through normal FULL.
        coord.set_mode('FULL')
        self.assertFalse(coord.cue_wake)
        decision = coord.authorize_block(7, basic_playable=True)
        self.assertEqual(decision.mode, 'FULL')
        self.assertTrue(decision.active)
        self.assertFalse(decision.wake)
        coord.apply_cue(decision, HOP, HOP)
        coord.apply_cue(decision, 2 * HOP, HOP)
        self.assertFalse(lane.has_work())
        self.assertEqual(lane.status()['playing'], 0)
        self.assertFalse(coord.cue_wake)
        # Empty IDLE blocks stay paused/silent.
        coord.set_mode('IDLE')
        decision = coord.authorize_block(7, basic_playable=True)
        self.assertFalse(decision.active)
        self.assertFalse(coord.cue_wake)

    def test_wake_without_work_and_hold_disabled_clear_wake(self):
        coord, _source, _clock = _coordinator(
            mode='IDLE', uses_bt_bridge=True)
        lane = RecordingLane(has_work=False)
        coord.bind_generation(1, lane=lane, uses_bt_bridge=True, wake=True)
        decision = coord.authorize_block(1, basic_playable=True)
        self.assertFalse(decision.active)
        self.assertFalse(decision.wake)
        self.assertFalse(coord.cue_wake)
        result = coord.apply_cue(decision, 0, 8)
        self.assertTrue(result.paused)
        self.assertEqual(lane.pause_clear_calls, 1)
        self.assertEqual(lane.advance_calls, [(0, 8)])
        self.assertEqual(lane.render_calls, [])

        lane2 = RecordingLane(has_work=True)
        coord.bind_generation(1, lane=lane2, uses_bt_bridge=True, wake=True)
        decision = coord.authorize_block(1, basic_playable=False)
        self.assertFalse(decision.active)
        self.assertFalse(decision.wake)
        self.assertFalse(coord.cue_wake)

    def test_wake_cleanup_after_render_and_clear_cancel(self):
        coord, _source, _clock = _coordinator(
            mode='HAPTICS', uses_bt_bridge=True)
        lane = RecordingLane(has_work=True)
        coord.bind_generation(1, lane=lane, uses_bt_bridge=True, wake=True)
        decision = coord.authorize_block(1, basic_playable=True)
        self.assertTrue(decision.active and decision.wake)
        lane.work = False
        coord.apply_cue(decision, 0, 8)
        self.assertFalse(coord.cue_wake)
        self.assertEqual(lane.render_calls, [(0, 8)])

        coord.bind_generation(
            1, lane=lane, uses_bt_bridge=True, wake=True)
        coord.clear_cues()
        self.assertFalse(coord.cue_wake)
        self.assertEqual(lane.clear_calls, 1)

        real_lane = create_speaker_cue_lane(
            coord.resolve_sync_plan(None)[0], coord.speaker_config())
        coord.bind_generation(
            2, lane=real_lane, uses_bt_bridge=True)
        tok = coord.schedule_cue(
            np.full(480, 0.5, np.float32),
            np.full(480, 0.5, np.float32))
        self.assertTrue(coord.cue_wake)
        self.assertTrue(coord.cancel_cue(tok))
        decision = coord.authorize_block(2, basic_playable=True)
        self.assertTrue(decision.active and decision.wake)
        coord.apply_cue(decision, 0, HOP)
        self.assertFalse(coord.cue_wake)
        self.assertEqual(real_lane.status()['cancelled_queued'], 1)
        self.assertFalse(real_lane.has_work())

    def test_full_active_cue_not_resurrected_in_switch_window(self):
        for mode in ('HAPTICS', 'IDLE'):
            with self.subTest(mode=mode):
                coord, _source, _clock = _coordinator(
                    mode='FULL', uses_bt_bridge=True)
                lane = create_speaker_cue_lane(
                    coord.resolve_sync_plan(None)[0], coord.speaker_config())
                coord.bind_generation(3, lane=lane, uses_bt_bridge=True)
                old_token = coord.schedule_cue(
                    np.full(4800, 0.75, np.float32),
                    np.full(4800, -0.75, np.float32))
                decision = coord.authorize_block(3, basic_playable=True)
                self.assertTrue(decision.active)
                self.assertFalse(coord.cue_wake)
                coord.apply_cue(decision, 0, HOP)
                self.assertEqual(lane.status()['playing'], 1)

                coord.set_mode(mode)
                self.assertFalse(coord.cue_wake)
                new_token = coord.schedule_cue(
                    np.full(4800, 0.25, np.float32),
                    np.full(4800, 0.125, np.float32))
                self.assertGreater(new_token, old_token)
                self.assertTrue(coord.cue_wake)
                self.assertFalse(coord.cancel_cue(old_token))
                status = lane.status()
                self.assertEqual(status['queued'], 1)
                self.assertEqual(status['playing'], 0)
                self.assertEqual(status['total_frames'], 4800)

                decision = coord.authorize_block(3, basic_playable=True)
                self.assertTrue(decision.active and decision.wake)
                result = coord.apply_cue(decision, 0, HOP)
                status = lane.status()
                self.assertEqual(status['queued'], 0)
                self.assertEqual(status['playing'], 1)
                self.assertEqual(status['total_frames'], 4800)
                np.testing.assert_allclose(
                    result.left, 0.25, rtol=0, atol=1e-6)
                np.testing.assert_allclose(
                    result.right, 0.125, rtol=0, atol=1e-6)

    def test_apply_cue_paused_snapshot_does_not_drop_newly_scheduled_cue(self):
        coord, _source, _clock = _coordinator(
            mode='IDLE', uses_bt_bridge=True)
        lane = create_speaker_cue_lane(
            coord.resolve_sync_plan(None)[0], coord.speaker_config())
        coord.bind_generation(7, lane=lane, uses_bt_bridge=True)
        decision = coord.authorize_block(7, basic_playable=True)
        self.assertFalse(decision.active)

        # Control thread commits + wake-arms a cue after the block decision.
        token = coord.schedule_cue(
            np.full(1440, 0.5, np.float32),
            np.full(1440, 0.25, np.float32))
        self.assertEqual(token, 1)
        self.assertTrue(coord.cue_wake)

        result = coord.apply_cue(decision, 0, HOP)
        self.assertTrue(result.active)
        self.assertFalse(result.paused)
        self.assertIsNotNone(result.left)
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 1)
        self.assertGreater(status['total_frames'], 0)
        self.assertTrue(coord.cue_wake)

    def test_idle_wake_keeps_existing_wake_work_on_reschedule(self):
        coord, _source, _clock = _coordinator(mode='IDLE', uses_bt_bridge=True)
        lane = create_speaker_cue_lane(
            coord.resolve_sync_plan(None)[0], coord.speaker_config())
        coord.bind_generation(1, lane=lane, uses_bt_bridge=True)
        coord.schedule_cue(
            np.full(4800, 0.25, np.float32),
            np.full(4800, 0.25, np.float32))
        decision = coord.authorize_block(1, basic_playable=True)
        coord.apply_cue(decision, 0, HOP)
        self.assertEqual(lane.status()['playing'], 1)
        coord.schedule_cue(
            np.full(4800, 0.25, np.float32),
            np.full(4800, 0.25, np.float32))
        self.assertTrue(coord.cue_wake)
        status = lane.status()
        self.assertEqual(status['playing'], 1)
        self.assertEqual(status['queued'], 1)
        self.assertEqual(status['total_frames'], 9600)


class PauseFadeAndApplyTests(unittest.TestCase):
    def test_apply_cue_active_uses_public_paused_and_returns_mix(self):
        coord, _source, _clock = _coordinator()
        lane = RecordingLane(
            paused=True, has_work=True, last_drain_ns=2_000_000)
        coord.bind_generation(1, lane=lane, uses_bt_bridge=False)
        decision = coord.authorize_block(1, basic_playable=True)
        self.assertTrue(decision.active)
        result = coord.apply_cue(
            decision, 100, 16, measure_drain=True)
        self.assertEqual(lane.set_enabled_calls, [True])
        self.assertEqual(lane.render_calls, [(100, 16)])
        self.assertAlmostEqual(result.drain_ms, 2.0)
        self.assertEqual(result.left.shape, (16,))
        self.assertEqual(result.right.shape, (16,))
        self.assertFalse(result.paused)

        with self.assertRaises(SpeakerSyncError) as caught:
            coord.apply_cue(decision, None, 16)
        self.assertEqual(
            caught.exception.code, 'speaker_cue_invalid_render')

    def test_apply_cue_does_not_probe_private_paused_flag(self):
        class PrivatePausedLane(RecordingLane):
            paused = None

            def __init__(self):
                super().__init__(has_work=True)
                self._paused = True

        lane = PrivatePausedLane()
        coord, _source, _clock = _coordinator()
        coord.bind_generation(1, lane=lane, uses_bt_bridge=False)
        decision = coord.authorize_block(1, basic_playable=True)
        coord.apply_cue(decision, 0, 4)
        self.assertEqual(lane.set_enabled_calls, [])

    def test_pause_fade_continuity_and_clear_after_240_frames(self):
        coord, source, _clock = _coordinator(
            mode='FULL', uses_bt_bridge=True)
        lane = create_speaker_cue_lane(
            coord.resolve_sync_plan(None)[0], coord.speaker_config())
        coord.bind_generation(9, lane=lane, uses_bt_bridge=True)
        coord.schedule_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        decision = coord.authorize_block(9, basic_playable=True)
        self.assertTrue(decision.active)
        coord.apply_cue(decision, 0, HOP)
        self.assertEqual(lane.status()['playing'], 1)

        source.set_mode('IDLE', uses_bt_bridge=True, bridge_present=True)
        coord.refresh_mode()
        self.assertEqual(coord.mode_view().mode, 'IDLE')
        # Paused blocks drive pause_clear/advance_pause internally; fade
        # accumulates across blocks and clears exactly at 240 frames.
        cursor = HOP
        decision = coord.authorize_block(9, basic_playable=True)
        self.assertFalse(decision.active)
        for n, expected_playing in ((100, 1), (100, 1), (40, 0)):
            result = coord.apply_cue(decision, cursor, n)
            cursor += n
            self.assertTrue(result.paused)
            self.assertEqual(
                lane.status()['playing'], expected_playing)
            self.assertEqual(
                lane.status()['queued'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertFalse(lane.has_work())

        # Resuming active applies the lane's 5 ms fade-in.
        coord.set_mode('FULL')
        coord.schedule_cue(
            np.full(4800, 0.75, np.float32),
            np.full(4800, 0.75, np.float32))
        decision = coord.authorize_block(9, basic_playable=True)
        result = coord.apply_cue(decision, cursor, 480)
        ramp = (np.arange(1, 241, dtype=np.float64) / 240.0)
        np.testing.assert_allclose(
            result.left[:240], ramp * 0.75, rtol=0, atol=1e-5)
        np.testing.assert_allclose(
            result.left[240:], 0.75, rtol=0, atol=1e-6)

    def test_paused_fake_lane_advance_start_sample_fallback(self):
        coord, _source, _clock = _coordinator(
            mode='IDLE', uses_bt_bridge=True)
        lane = RecordingLane(has_work=True)
        coord.bind_generation(1, lane=lane, uses_bt_bridge=True)
        decision = coord.authorize_block(1, basic_playable=True)
        self.assertFalse(decision.active)
        coord.apply_cue(decision, 'bad', 8)
        coord.apply_cue(decision, 123, 8)
        self.assertEqual(lane.advance_calls, [(0, 8), (123, 8)])
        self.assertEqual(lane.pause_clear_calls, 2)

    def test_stale_decision_apply_is_noop(self):
        coord, _source, _clock = _coordinator()
        lane = RecordingLane(has_work=True)
        coord.bind_generation(2, lane=lane, uses_bt_bridge=False)
        stale = coord.authorize_block(1, basic_playable=True)
        self.assertTrue(stale.stale)
        result = coord.apply_cue(stale, 0, 8, measure_drain=True)
        self.assertFalse(result.active)
        self.assertFalse(result.paused)
        self.assertIsNone(result.left)
        self.assertEqual(lane.render_calls, [])
        self.assertEqual(lane.pause_clear_calls, 0)
        self.assertEqual(lane.advance_calls, [])
        self.assertEqual(coord.binding_view().token, 2)


class StatusAndBindingTests(unittest.TestCase):
    def test_status_exact_twelve_field_order_and_values(self):
        coord = SpeakerStreamCoordinator(
            io_lock=threading.RLock(),
            config_port=DictConfigPort({}),
            clock=FakeClock(),
            mode_source=StaticStreamModeSource())
        status = coord.status()
        self.assertEqual(tuple(status.keys()), EXPECTED_FIELDS)
        self.assertEqual(tuple(status.keys()), SPEAKER_CUE_STATUS_FIELDS)
        self.assertEqual(len(status), 12)
        self.assertFalse(status['cue_enabled'])
        self.assertFalse(status['sync_enabled'])
        self.assertEqual(status['sync_target'], 'none')
        self.assertEqual(status['sync_side'], 'none')
        self.assertFalse(status['sync_noop_no_cue'])
        self.assertFalse(status['delay_clamped'])
        for key in ('queued', 'playing', 'total_frames',
                    'cancelled_queued', 'cancelled_playing', 'late_cues'):
            self.assertEqual(status[key], 0)

        cfg = _lane_config(
            speaker_cue_enabled=True, speaker_sync_enabled=True,
            speaker_sync_target='speaker', speaker_cue_delay_ms=0)
        coord = SpeakerStreamCoordinator(
            io_lock=threading.RLock(), config_port=cfg,
            clock=FakeClock(), mode_source=StaticStreamModeSource())
        plan, cfg_map = coord.resolve_sync_plan(None)
        lane = create_speaker_cue_lane(plan, cfg_map)
        coord.bind_generation(4, lane=lane, plan=plan,
                              uses_bt_bridge=False)
        status = coord.status()
        self.assertEqual(tuple(status.keys()), EXPECTED_FIELDS)
        self.assertTrue(status['cue_enabled'])
        self.assertTrue(status['sync_enabled'])
        self.assertEqual(status['sync_target'], 'speaker')
        self.assertEqual(status['sync_side'], 'speaker')
        self.assertFalse(status['sync_noop_no_cue'])
        self.assertFalse(status['delay_clamped'])
        coord.schedule_cue(
            np.full(480, 0.5, np.float32),
            np.full(480, 0.5, np.float32))
        status = coord.status()
        self.assertEqual(status['queued'], 1)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 480)
        decision = coord.authorize_block(4, basic_playable=True)
        coord.apply_cue(decision, 0, HOP)
        status = coord.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)

    def test_generation_binding_lane_lazy_creation_retire_reset(self):
        created = []
        sink_calls = []

        def factory(plan, cfg):
            lane = RecordingLane(has_work=True)
            created.append(lane)
            return lane

        clock = FakeClock(5.0)
        coord = SpeakerStreamCoordinator(
            io_lock=threading.RLock(),
            config_port=_lane_config(
                speaker_cue_enabled=True,
                speaker_sync_enabled=True,
                speaker_sync_target='speaker'),
            clock=clock,
            mode_source=StaticStreamModeSource('HAPTICS',
                                               uses_bt_bridge=True),
            lane_factory=factory)
        coord.set_lane_sink(
            lambda token, lane, plan: sink_calls.append(
                (token, lane, plan)))
        coord.refresh_mode()
        coord.bind_generation(5, lane=None, uses_bt_bridge=True)
        self.assertEqual(coord.current_lane(), (None, None))
        token = coord.schedule_cue(
            np.full(16, 0.5, np.float32),
            np.full(16, 0.5, np.float32))
        self.assertEqual(token, 1)
        self.assertEqual(len(created), 1)
        binding = coord.binding_view()
        self.assertEqual(binding.token, 5)
        self.assertIs(binding.lane, created[0])
        self.assertIsNotNone(binding.sync_plan)
        self.assertTrue(binding.wake)
        self.assertEqual(len(sink_calls), 1)
        self.assertEqual(sink_calls[0][0], 5)
        self.assertIs(sink_calls[0][1], created[0])
        self.assertEqual(coord.current_lane_state()[0], 5)

        coord.retire_generation(4)
        self.assertEqual(coord.binding_view().token, 5)
        coord.retire_generation(5)
        self.assertIsNone(coord.binding_view().token)
        self.assertFalse(coord.cue_wake)
        view = coord.reset()
        self.assertEqual(view.mode, 'FULL')
        self.assertEqual(view.revision, 0)
        self.assertFalse(view.uses_bt_bridge)
        self.assertIsNone(coord.binding_view().lane)
        self.assertIsNone(coord.timebase_snapshot)

    def test_ensure_lane_state_uses_live_token_or_rejects_missing_binding(self):
        coord, _source, _clock = _coordinator(
            mode='IDLE', uses_bt_bridge=True)
        # No binding and no token provider: never fabricate token 0.
        with self.assertRaises(SpeakerSyncError) as caught:
            coord.ensure_lane_state()
        self.assertEqual(
            caught.exception.code, 'speaker_cue_stale_generation')

        # An explicit live-token provider supplies the real token.
        coord.set_token_provider(lambda: 9)
        token, lane, plan = coord.ensure_lane_state()
        self.assertEqual(token, 9)
        self.assertEqual(coord.current_token, 9)
        self.assertIsNotNone(lane)
        self.assertIsNotNone(plan)
        self.assertIs(coord.binding_view().lane, lane)

        # RenderSession wires its monotonic token provider into the
        # coordinator; a missing binding must not fall back to token 0.
        cfg = DictConfigPort({
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': False,
        })
        coord2 = SpeakerStreamCoordinator(
            io_lock=threading.RLock(),
            config_port=cfg,
            clock=FakeClock(),
            mode_source=StaticStreamModeSource(
                'IDLE', uses_bt_bridge=True, bridge_present=True))
        coord2.set_mode('IDLE', uses_bt_bridge=True)
        session = RenderSession(config_port=cfg, speaker_coordinator=coord2)
        snapshot = GenerationSnapshot(7, uses_bt_bridge=True)
        session.initialize(snapshot)
        coord2.retire_generation(7)
        self.assertIsNone(coord2.current_token)
        token2 = coord2.schedule_cue(
            np.full(16, 0.5, np.float32),
            np.full(16, 0.5, np.float32))
        self.assertEqual(token2, 1)
        self.assertEqual(coord2.current_token, 7)
        self.assertIsNotNone(snapshot.cue_lane)
        self.assertIs(coord2.binding_view().lane, snapshot.cue_lane)
        self.assertTrue(snapshot.cue_lane.has_work())

    def test_schedule_prepare_runs_outside_io_lock_and_stale_rejected(self):
        coord, _source, _clock = _coordinator(
            mode='IDLE', uses_bt_bridge=True)
        lane = create_speaker_cue_lane(
            coord.resolve_sync_plan(None)[0], coord.speaker_config())
        coord.bind_generation(1, lane=lane, uses_bt_bridge=True)
        original = lane.prepare_enqueue
        entered = threading.Event()
        release = threading.Event()
        result = {}

        def blocking_prepare(*args, **kwargs):
            entered.set()
            release.wait(2.0)
            return original(*args, **kwargs)

        def run_schedule():
            try:
                result['token'] = coord.schedule_cue(
                    np.full(100, 0.5, np.float32),
                    np.full(100, 0.5, np.float32))
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        lane.prepare_enqueue = blocking_prepare
        thread = threading.Thread(target=run_schedule)
        thread.start()
        try:
            self.assertTrue(entered.wait(1.0))
            acquired = coord._io_lock.acquire(timeout=0.5)
            try:
                self.assertTrue(acquired)
            finally:
                if acquired:
                    coord._io_lock.release()
        finally:
            release.set()
            thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertNotIn('error', result)
        self.assertEqual(result.get('token'), 1)
        self.assertEqual(lane.status()['queued'], 1)

        # Generation change during prepare rejects without committing.
        coord2, _source2, _clock2 = _coordinator(
            mode='IDLE', uses_bt_bridge=True)
        lane2 = create_speaker_cue_lane(
            coord2.resolve_sync_plan(None)[0], coord2.speaker_config())
        coord2.bind_generation(1, lane=lane2, uses_bt_bridge=True)
        original2 = lane2.prepare_enqueue

        def racing_prepare(*args, **kwargs):
            prepared = original2(*args, **kwargs)
            coord2.bind_generation(2, lane=None, uses_bt_bridge=False)
            return prepared

        lane2.prepare_enqueue = racing_prepare
        with self.assertRaises(SpeakerSyncError) as caught:
            coord2.schedule_cue(
                np.full(100, 0.5, np.float32),
                np.full(100, 0.5, np.float32))
        self.assertEqual(
            caught.exception.code, 'speaker_cue_stale_generation')
        self.assertEqual(lane2.status()['queued'], 0)
        self.assertEqual(lane2.status()['playing'], 0)
        self.assertFalse(lane2.has_work())
        self.assertFalse(coord2.cue_wake)

    def test_disabled_api_errors_and_cancel_semantics(self):
        coord = SpeakerStreamCoordinator(
            io_lock=threading.RLock(),
            config_port=DictConfigPort({}),
            mode_source=StaticStreamModeSource())
        with self.assertRaises(SpeakerSyncError) as caught:
            coord.schedule_cue(
                np.ones(4, np.float32), np.ones(4, np.float32))
        self.assertEqual(caught.exception.code, 'speaker_cue_disabled')
        self.assertFalse(coord.cancel_cue(1))
        coord.clear_cues()

        coord2, _source, _clock = _coordinator()
        lane = create_speaker_cue_lane(
            coord2.resolve_sync_plan(None)[0], coord2.speaker_config())
        coord2.bind_generation(1, lane=lane, uses_bt_bridge=False)
        tok1 = coord2.schedule_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        tok2 = coord2.schedule_cue(
            np.full(4800, 0.25, np.float32),
            np.full(4800, 0.25, np.float32))
        self.assertEqual((tok1, tok2), (1, 2))
        self.assertTrue(coord2.cancel_cue(tok1))
        self.assertFalse(coord2.cancel_cue(tok1))
        self.assertFalse(coord2.cancel_cue(999))
        decision = coord2.authorize_block(1, basic_playable=True)
        coord2.apply_cue(decision, 0, HOP)
        self.assertEqual(lane.status()['cancelled_queued'], 1)
        self.assertEqual(lane.status()['playing'], 1)


class EngineRenderSessionIntegrationTests(unittest.TestCase):
    def _engine(self, values=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'config.json'
        path.write_text(json.dumps(values or {}), encoding='utf-8')
        eng = Engine(Config(str(path)), manage_bridge=False)
        eng._engine = types.SimpleNamespace(
            process=lambda left, right: (left, right))
        return eng

    def test_engine_public_cue_methods_delegate_to_coordinator(self):
        eng = self._engine({'speaker_cue_enabled': True})
        coord = eng._speaker_stream
        calls = []

        def fake_schedule(*args, **kwargs):
            calls.append(('schedule', args, kwargs))
            return 42

        def fake_cancel(token):
            calls.append(('cancel', (token,), {}))
            return True

        def fake_clear():
            calls.append(('clear', (), {}))

        def fake_status():
            calls.append(('status', (), {}))
            return {key: 0 for key in EXPECTED_FIELDS}

        coord.schedule_cue = fake_schedule
        coord.cancel_cue = fake_cancel
        coord.clear_cues = fake_clear
        coord.status = fake_status
        left = np.ones(8, np.float32)
        right = np.ones(8, np.float32)
        self.assertEqual(
            eng.schedule_speaker_cue(
                left, right, start_sample=3, gain=0.5), 42)
        self.assertTrue(eng.cancel_speaker_cue(9))
        eng.clear_speaker_cues()
        self.assertEqual(
            tuple(eng.speaker_cue_status().keys()), EXPECTED_FIELDS)
        self.assertEqual(calls[0][0], 'schedule')
        self.assertEqual(calls[0][1], (left, right))
        self.assertEqual(calls[0][2],
                         {'start_sample': 3, 'gain': 0.5})
        self.assertEqual(calls[1], ('cancel', (9,), {}))
        self.assertEqual(calls[2], ('clear', (), {}))
        self.assertEqual(calls[3][0], 'status')

    def test_engine_mode_proxies_delegate_without_shadow_state(self):
        eng = self._engine()
        coord = eng._speaker_stream
        calls = []
        coord.set_mode = lambda *a, **k: calls.append(
            ('set_mode', a, k)) or 'view'
        coord.refresh_mode = lambda *a, **k: calls.append(
            ('refresh_mode', a, k)) or 'view'
        eng._bt_stream_mode = 'HAPTICS'
        self.assertEqual(calls[-1][0], 'set_mode')
        self.assertNotIn('_bt_stream_mode', eng.__dict__)
        self.assertNotIn('_timebase_snapshot', eng.__dict__)
        self.assertNotIn('_speaker_sync_plan', eng.__dict__)
        self.assertEqual(eng._refresh_bt_stream_mode(), 'view')
        self.assertEqual(calls[-1][0], 'refresh_mode')
        self.assertIs(eng.speaker_stream_coordinator, coord)
        self.assertIs(eng._speaker_stream_coordinator, coord)
        # Read proxies use the coordinator directly.
        coord.reset(mode='IDLE')
        self.assertEqual(eng._bt_stream_mode, 'IDLE')

    def test_render_session_process_block_single_authorize_and_apply(self):
        events = []
        clock = types.SimpleNamespace(position=480, advance=lambda n: None)
        sink = types.SimpleNamespace(
            buf=None, write_floats=lambda frames: None)

        def write_floats(frames):
            sink.buf = np.array(frames, copy=True)

        sink.write_floats = write_floats
        lane = RecordingLane(
            has_work=True,
            render_result=lambda start, n: (
                np.full(n, 0.5, dtype=np.float32),
                np.full(n, -0.5, dtype=np.float32)))
        cfg = DictConfigPort({
            'haptics_enabled': True,
            'speaker_enabled': True,
            'speaker_cue_enabled': True,
        })
        coord = SpeakerStreamCoordinator(
            io_lock=threading.RLock(), config_port=cfg,
            clock=FakeClock(),
            mode_source=StaticStreamModeSource('FULL'))
        session = RenderSession(
            clock_provider=lambda: clock,
            mixer_provider=lambda: None,
            config_port=cfg,
            dsp_provider=lambda: types.SimpleNamespace(
                process=lambda left, right: (
                    np.full(HOP, 0.2, np.float32),
                    np.full(HOP, 0.2, np.float32))),
            telemetry_provider=lambda: None,
            status_provider=lambda: {},
            speaker_coordinator=coord)
        snapshot = GenerationSnapshot(
            0, cue_lane=lane, uses_bt_bridge=False)
        session.initialize(snapshot)
        session.out = sink
        authorize_calls = []
        apply_calls = []
        original_authorize = coord.authorize_block
        original_apply = coord.apply_cue

        def spy_authorize(*args, **kwargs):
            events.append('authorize')
            result = original_authorize(*args, **kwargs)
            authorize_calls.append((args, kwargs, result))
            return result

        def spy_apply(*args, **kwargs):
            events.append('apply')
            result = original_apply(*args, **kwargs)
            apply_calls.append((args, kwargs, result))
            return result

        coord.authorize_block = spy_authorize
        coord.apply_cue = spy_apply
        session.process_block(
            np.full((HOP, 2), 0.4, dtype=np.float32), token=0)
        self.assertEqual(len(authorize_calls), 1)
        self.assertEqual(len(apply_calls), 1)
        args, kwargs, decision = authorize_calls[0]
        self.assertEqual(args, (0,))
        self.assertTrue(kwargs['basic_playable'])
        self.assertEqual(apply_calls[0][0][0], decision)
        self.assertEqual(apply_calls[0][0][1], 480)
        self.assertEqual(apply_calls[0][0][2], HOP)
        self.assertEqual(lane.render_calls, [(480, HOP)])
        np.testing.assert_allclose(sink.buf[:, 0], 0.5, atol=1e-6)
        np.testing.assert_allclose(sink.buf[:, 1], -0.5, atol=1e-6)
        self.assertEqual(events, ['authorize', 'apply'])
        # Stale token blocks never authorize/apply the current generation.
        authorize_calls.clear()
        apply_calls.clear()
        session.process_block(
            np.full((HOP, 2), 0.4, dtype=np.float32), token=99)
        self.assertEqual(authorize_calls, [])
        self.assertEqual(apply_calls, [])
        self.assertEqual(session.stale_blocks, 1)


if __name__ == '__main__':
    unittest.main()
