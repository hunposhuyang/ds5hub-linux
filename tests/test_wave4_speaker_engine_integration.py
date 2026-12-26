"""Wave 4 P1-08 Engine speaker cue / sync integration tests."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import engine as engine_mod  # noqa: E402
from ds5.btstream import (  # noqa: E402
    BtStreamPipeline,
    STREAM_MODE_FULL,
    STREAM_MODE_HAPTICS,
    STREAM_MODE_IDLE,
)
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402
from ds5.speaker_sync import (  # noqa: E402
    SPEAKER_CUE_STATUS_FIELDS,
    SpeakerSyncError,
    resolve_sync_plan,
)

EXPECTED_FIELDS = (
    'cue_enabled', 'sync_enabled', 'sync_target', 'sync_side',
    'sync_noop_no_cue', 'queued', 'playing', 'total_frames',
    'cancelled_queued', 'cancelled_playing', 'late_cues',
    'delay_clamped',
)


class _FakeDsp:
    def __init__(self, gain=0.5):
        self.gain = gain

    def process(self, left, right):
        return ((left * self.gain).astype(np.float32),
                (right * self.gain).astype(np.float32))


class _FakeOut:
    def __init__(self):
        self.buf = None
        self.sink = 'ds-sink'
        self.closed = 0
        self.writes = 0

    def write_floats(self, frames):
        self.writes += 1
        self.buf = np.array(frames, copy=True)

    def close(self):
        self.closed += 1


class _FakeBackend:
    name = 'pulse'

    def __init__(self, out):
        self.out = out
        self.calls = []

    def find_sink(self, card):
        return 'ds-sink'

    def open_output(self, card, sink=None):
        self.calls.append(('open_output', card, sink))
        return self.out

    def sink_volume(self, sink):
        return 1.0, False

    def default_sink(self):
        return 'ds-sink'

    def list_sinks(self):
        return ['ds-sink']

    def set_default_sink(self, name):
        return False

    def capability(self, name):
        return types.SimpleNamespace(ok=False, reason='')

    def monitor_policy_capability(self, policy):
        return types.SimpleNamespace(ok=False, reason='')

    def open_monitor_policy(self, sink=None, **kwargs):
        raise AssertionError('monitor must not open')


class _NoThread:
    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.started = False

    def start(self):
        self.started = True

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


class _FakeBridge:
    def __init__(self, mode='FULL', error=None, missing=False):
        self.mode = mode
        self.error = error
        self.missing = missing
        self.observe_calls = []

    def observe(self, include_metrics=True):
        self.observe_calls.append(bool(include_metrics))
        if self.error is not None:
            raise self.error
        metrics = {} if self.missing else {'stream_mode': self.mode}
        return {
            'running': True,
            'backend_present': True,
            'mic_status_available': False,
            'error': None,
            'driver_state': None,
            'driver_error': None,
            'cleanup_errors': [],
            'metrics': metrics,
            'mic': None,
        }


class _PipelineBridge:
    """Bridge double exposing a real BtStreamPipeline's stream_mode."""

    def __init__(self, pipeline):
        self.pipeline = pipeline
        self.observe_calls = 0

    def observe(self, include_metrics=True):
        self.observe_calls += 1
        metrics = self.pipeline.metrics()
        return {
            'running': True,
            'backend_present': True,
            'mic_status_available': False,
            'error': None,
            'driver_state': None,
            'driver_error': None,
            'cleanup_errors': [],
            'metrics': {'stream_mode': metrics['mode']},
            'mic': None,
        }


class _NoopReservoir:
    def feed(self, left, right):
        return []

    def reset(self):
        return None


class _NoopDownsampler:
    def feed(self, left, right):
        return []

    def reset(self):
        return None


def _iso_s16_block(buf):
    return np.rint(np.clip(buf, -1.0, 1.0) * 32767.0).astype(np.int16)


class _Wave4SpeakerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._config_index = 0

    def _config(self, values=None):
        self._config_index += 1
        path = Path(self._tmp.name) / f'config-{self._config_index}.json'
        path.write_text(json.dumps(values or {}), encoding='utf-8')
        return Config(str(path))

    def _engine(self, values=None, *, manage_bridge=False):
        eng = Engine(self._config(values), manage_bridge=manage_bridge)
        eng._engine = _FakeDsp()
        return eng

    def _dev(self, *, virtual=False):
        return types.SimpleNamespace(
            path='/dev/hidraw0', bus='usb', virtual=virtual,
            product=0x0CE6, vendor=0x054C)

    def _card(self, virtual=False):
        path = ('/sys/devices/vhci/card4' if virtual
                else '/sys/devices/usb/card4')
        return {'id': 'Controller', 'index': 4, 'device_path': path}

    def _open_audio(self, eng, dev, out=None):
        out = out or _FakeOut()
        backend = _FakeBackend(out)
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(
                            bool(getattr(dev, 'virtual', False)))]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend), \
                mock.patch.object(engine_mod.threading, 'Thread', _NoThread):
            self.assertTrue(eng._open_audio(dev))
        return out, backend

    def _block(self, value=0.4):
        return np.full((HOP, 2), value, dtype=np.float32)

    @staticmethod
    def _coord(eng):
        return eng._speaker_stream

    def _mode(self, eng):
        return self._coord(eng).mode_view().mode

    def _uses_bt(self, eng):
        return self._coord(eng).mode_view().uses_bt_bridge

    def _wake(self, eng):
        return self._coord(eng).cue_wake

    def _tick(self, eng, *, patch_apply=True):
        if patch_apply:
            with mock.patch.object(eng, '_apply_speaker'), \
                    mock.patch.object(eng, '_refresh_tap_if_needed'), \
                    mock.patch.object(eng, '_ensure_audio_target'), \
                    mock.patch.object(eng, '_refresh_sink_volume'), \
                    mock.patch.object(eng, '_sync_mic'), \
                    mock.patch.object(eng, '_refresh_virtual_capabilities'):
                eng._tick()
        else:
            eng._tick()


class DefaultDisabledSpeakerTests(_Wave4SpeakerTestCase):
    def test_default_disabled_no_objects_no_output_and_disabled_api(self):
        with mock.patch('ds5.speaker_sync.SpeakerCueLane',
                        side_effect=AssertionError('lane')), \
                mock.patch('ds5.speaker_sync.HapticDelayRing',
                           side_effect=AssertionError('ring')), \
                mock.patch('ds5.haptic_output_stage.HapticOutputStage',
                           side_effect=AssertionError('stage')), \
                mock.patch('ds5.actuator_compensation.ActuatorCompensator',
                           side_effect=AssertionError('comp')), \
                mock.patch('ds5.speaker_sync.resolve_sync_plan',
                           side_effect=AssertionError('resolve')):
            eng = self._engine()
            out = _FakeOut()
            eng._out = out
            eng._process_block(self._block(0.4))
            self.assertIsNone(eng._render_session.current().cue_lane)
            self.assertIsNone(eng._render_session.current().output_stage)
            np.testing.assert_array_equal(
                out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))
            status = eng.speaker_cue_status()
            self.assertEqual(tuple(status.keys()), EXPECTED_FIELDS)
            self.assertEqual(set(status), set(SPEAKER_CUE_STATUS_FIELDS))
            self.assertFalse(status['cue_enabled'])
            self.assertFalse(status['sync_enabled'])
            self.assertEqual(status['sync_target'], 'none')
            self.assertEqual(status['sync_side'], 'none')
            self.assertFalse(status['sync_noop_no_cue'])
            self.assertFalse(status['delay_clamped'])
            for key in ('queued', 'playing', 'total_frames',
                        'cancelled_queued', 'cancelled_playing',
                        'late_cues'):
                self.assertEqual(status[key], 0)
            with self.assertRaises(SpeakerSyncError) as caught:
                eng.schedule_speaker_cue(
                    np.ones(4, np.float32), np.ones(4, np.float32))
            self.assertEqual(caught.exception.code, 'speaker_cue_disabled')
            self.assertFalse(eng.cancel_speaker_cue(1))
            eng.clear_speaker_cues()
            # Direct active mode with no lane leaves ch0/1 silent.
            eng._write_audio(
                np.ones(HOP, np.float32), np.ones(HOP, np.float32),
                start_sample=0, cue_mode='active')
            np.testing.assert_array_equal(
                out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))


class SpeakerPlanTruthTableTests(_Wave4SpeakerTestCase):
    def test_truth_table_four_combinations_and_targets(self):
        # cue False / sync False
        eng = self._engine()
        status = eng.speaker_cue_status()
        self.assertFalse(status['cue_enabled'])
        self.assertFalse(status['sync_enabled'])
        self.assertEqual(status['sync_target'], 'none')
        self.assertEqual(status['sync_side'], 'none')
        self.assertFalse(status['sync_noop_no_cue'])

        # cue True / sync False: lane, no delay, delay_ms ignored.
        eng = self._engine({
            'speaker_cue_enabled': True,
            'speaker_cue_delay_ms': 50,
        })
        self.assertIsNotNone(eng._render_session.current().cue_lane)
        self.assertIsNone(eng._render_session.current().output_stage)
        status = eng.speaker_cue_status()
        self.assertTrue(status['cue_enabled'])
        self.assertFalse(status['sync_enabled'])
        self.assertEqual(status['sync_target'], 'none')
        self.assertEqual(status['sync_side'], 'none')
        out = _FakeOut()
        eng._out = out
        tok = eng.schedule_speaker_cue(
            np.full(100, 0.25, np.float32),
            np.full(100, -0.25, np.float32))
        self.assertEqual(tok, 1)
        eng._process_block(self._block(0.4))
        np.testing.assert_allclose(
            out.buf[:100, 0], 0.25, rtol=0, atol=1e-6)

        # cue False / sync True target speaker: no cue -> noop/no ring/lane.
        eng = self._engine({
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'speaker',
            'speaker_cue_delay_ms': 5,
        })
        self.assertIsNone(eng._render_session.current().cue_lane)
        self.assertIsNone(eng._render_session.current().output_stage)
        status = eng.speaker_cue_status()
        self.assertFalse(status['cue_enabled'])
        self.assertTrue(status['sync_enabled'])
        self.assertEqual(status['sync_target'], 'speaker')
        self.assertEqual(status['sync_side'], 'none')
        self.assertTrue(status['sync_noop_no_cue'])
        self.assertFalse(status['delay_clamped'])
        with self.assertRaises(SpeakerSyncError) as caught:
            eng.schedule_speaker_cue(
                np.ones(4, np.float32), np.ones(4, np.float32))
        self.assertEqual(caught.exception.code, 'speaker_cue_disabled')

        # cue False / sync True target haptic: ring/stage, no lane.
        eng = self._engine({
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        })
        gen = eng._render_session.current()
        self.assertIsNone(gen.cue_lane)
        self.assertIsNotNone(gen.output_stage)
        self.assertIsNotNone(gen.output_stage.delay_ring)
        status = eng.speaker_cue_status()
        self.assertTrue(status['sync_enabled'])
        self.assertEqual(status['sync_target'], 'haptic')
        self.assertEqual(status['sync_side'], 'haptic')
        self.assertFalse(status['sync_noop_no_cue'])
        out = _FakeOut()
        eng._out = out
        eng._process_block(self._block(0.4))
        np.testing.assert_allclose(out.buf[:240, 2], 0.0, atol=1e-7)
        np.testing.assert_allclose(out.buf[240:, 2], 0.2, atol=1e-6)

        # cue True / sync True target speaker delay 5 -> speaker delay 240.
        eng = self._engine({
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'speaker',
            'speaker_cue_delay_ms': 5,
        })
        status = eng.speaker_cue_status()
        self.assertTrue(status['cue_enabled'])
        self.assertTrue(status['sync_enabled'])
        self.assertEqual(status['sync_target'], 'speaker')
        self.assertEqual(status['sync_side'], 'speaker')
        self.assertFalse(status['sync_noop_no_cue'])
        out = _FakeOut()
        eng._out = out
        eng.schedule_speaker_cue(
            np.full(100, 0.5, np.float32),
            np.full(100, 0.25, np.float32))
        eng._process_block(self._block(0.4))
        np.testing.assert_allclose(out.buf[:240, 0], 0.0, atol=1e-7)
        np.testing.assert_allclose(out.buf[240:340, 0], 0.5, atol=1e-6)
        np.testing.assert_allclose(out.buf[340:, 0], 0.0, atol=1e-7)

        # cue True / sync True target haptic delay 5 -> cue immediate, haptic 240.
        eng = self._engine({
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        })
        out = _FakeOut()
        eng._out = out
        eng.schedule_speaker_cue(
            np.full(100, 0.5, np.float32),
            np.full(100, 0.25, np.float32))
        eng._process_block(self._block(0.4))
        np.testing.assert_allclose(out.buf[:100, 0], 0.5, atol=1e-6)
        np.testing.assert_allclose(out.buf[:240, 2], 0.0, atol=1e-7)
        np.testing.assert_allclose(out.buf[240:, 2], 0.2, atol=1e-6)

        # USB auto with cue enabled selects speaker.
        eng = self._engine({
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'auto',
        })
        status = eng.speaker_cue_status()
        self.assertEqual(status['sync_target'], 'speaker')
        self.assertEqual(status['sync_side'], 'speaker')

    def test_bt_quality_auto_plan_matches_resolve_sync_plan_wiring(self):
        eng = self._engine({
            'connection': 'bt',
            'bt_haptics_downsampler': 'quality',
            'speaker_cue_enabled': False,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'auto',
        })
        expected = resolve_sync_plan(
            False, True, 'auto', 0, transport='bt',
            downsampler='quality', opus_lookahead_ms=0.0,
            libopus_available=False)
        status = eng.speaker_cue_status()
        self.assertEqual(status['sync_target'], expected.sync_target)
        self.assertEqual(status['sync_side'], expected.sync_side)
        self.assertEqual(status['sync_noop_no_cue'],
                         expected.sync_noop_no_cue)
        self.assertEqual(status['delay_clamped'], expected.delay_clamped)
        self.assertEqual(expected.sync_side, 'haptic')
        self.assertIsNotNone(eng._render_session.current().output_stage)
        self.assertIsNotNone(
            eng._render_session.current().output_stage.delay_ring)


class SpeakerCueModeTests(_Wave4SpeakerTestCase):
    def test_additive_clip_and_cue_mode_none_active_paused_matrix(self):
        eng = self._engine({'speaker_cue_enabled': True})
        out = _FakeOut()
        eng._out = out
        wl = np.full(HOP, 0.2, np.float32)
        wr = np.full(HOP, -0.1, np.float32)
        lane = eng._render_session.current().cue_lane

        # cue_mode=None never touches the lane and keeps ch0/1 zero.
        eng.schedule_speaker_cue(
            np.full(100, 0.5, np.float32),
            np.full(100, 0.5, np.float32))
        eng._write_audio(wl, wr, start_sample=0, cue_mode=None)
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))
        self.assertEqual(lane.status()['queued'], 1)

        # Active mode renders additive, clips [-1,1], never replaces haptic.
        eng.clear_speaker_cues()
        eng.schedule_speaker_cue(
            np.full(100, 1.5, np.float32),
            np.full(100, -0.75, np.float32))
        eng._write_audio(wl, wr, start_sample=0, cue_mode='active')
        np.testing.assert_allclose(out.buf[:100, 0], 1.0, atol=1e-6)
        np.testing.assert_allclose(out.buf[:100, 1], -0.75, atol=1e-6)
        np.testing.assert_allclose(out.buf[100:, 0], 0.0, atol=1e-7)
        np.testing.assert_allclose(out.buf[:, 2], 0.2, atol=1e-6)
        np.testing.assert_allclose(out.buf[:, 3], -0.1, atol=1e-6)

        # Active requires an integer start_sample.
        for bad in (None, 1.5, True, '0'):
            with self.assertRaises(SpeakerSyncError) as caught:
                eng._write_audio(
                    wl, wr, start_sample=bad, cue_mode='active')
            self.assertEqual(caught.exception.code,
                             'speaker_cue_invalid_render')

        # Paused does not mix cue; fades/clears lane state.
        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        eng._write_audio(wl, wr, start_sample=1000, cue_mode='active')
        self.assertEqual(lane.status()['playing'], 1)
        eng._write_audio(
            wl, wr, start_sample=1000 + HOP, cue_mode='paused')
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)

        # Resuming active applies the lane's internal 5 ms fade-in.
        eng.schedule_speaker_cue(
            np.full(4800, 0.75, np.float32),
            np.full(4800, 0.75, np.float32))
        eng._write_audio(
            wl, wr, start_sample=3000, cue_mode='active')
        ramp = (np.arange(1, 241, dtype=np.float64) / 240.0)
        np.testing.assert_allclose(
            out.buf[:240, 0], ramp * 0.75, rtol=0, atol=1e-5)
        np.testing.assert_allclose(
            out.buf[240:, 0], 0.75, rtol=0, atol=1e-6)

    def test_late_cues_and_api_cancel_clear_tokens(self):
        eng = self._engine({'speaker_cue_enabled': True})
        out = _FakeOut()
        eng._out = out
        eng._sample_clock.advance(HOP)
        eng.schedule_speaker_cue(
            np.ones(10, np.float32), np.ones(10, np.float32),
            start_sample=0)
        eng._process_block(self._block(0.4))
        status = eng.speaker_cue_status()
        self.assertEqual(status['late_cues'], 1)
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(
            float(np.max(np.abs(out.buf[:, 0:2]))), 0.0)

        tok1 = eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        tok2 = eng.schedule_speaker_cue(
            np.full(4800, 0.25, np.float32),
            np.full(4800, 0.25, np.float32))
        self.assertEqual((tok1, tok2), (2, 3))
        self.assertTrue(eng.cancel_speaker_cue(tok1))
        self.assertFalse(eng.cancel_speaker_cue(tok1))
        self.assertFalse(eng.cancel_speaker_cue(999))
        eng._process_block(self._block(0.4))
        status = eng.speaker_cue_status()
        self.assertEqual(status['cancelled_queued'], 1)
        self.assertEqual(status['playing'], 1)
        self.assertTrue(eng.cancel_speaker_cue(tok2))
        eng._process_block(self._block(0.4))
        status = eng.speaker_cue_status()
        self.assertEqual(status['cancelled_playing'], 1)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(set(status), set(SPEAKER_CUE_STATUS_FIELDS))

        tok3 = eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        self.assertGreater(tok3, tok2)
        eng.clear_speaker_cues()
        status = eng.speaker_cue_status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)

    def test_hold_disabled_sink_mute_pause_and_clear(self):
        for trigger in ('hold', 'disabled', 'sink_mute'):
            with self.subTest(trigger=trigger):
                eng = self._engine({'speaker_cue_enabled': True})
                out = _FakeOut()
                eng._out = out
                lane = eng._render_session.current().cue_lane
                eng.schedule_speaker_cue(
                    np.full(4800, 0.5, np.float32),
                    np.full(4800, 0.5, np.float32))
                eng._process_block(self._block(0.4))
                self.assertEqual(lane.status()['playing'], 1)
                if trigger == 'hold':
                    eng._calibration_hold = True
                elif trigger == 'disabled':
                    eng.config.data['haptics_enabled'] = False
                else:
                    eng._sink_mute = True
                eng._process_block(self._block(0.4))
                np.testing.assert_array_equal(
                    out.buf, np.zeros((HOP, 4), dtype=np.float32))
                self.assertEqual(lane.status()['playing'], 0)
                self.assertEqual(lane.status()['queued'], 0)
                self.assertEqual(lane.status()['total_frames'], 0)
                if trigger == 'hold':
                    eng._calibration_hold = False
                elif trigger == 'disabled':
                    eng.config.data['haptics_enabled'] = True
                else:
                    eng._sink_mute = False
                eng.schedule_speaker_cue(
                    np.full(4800, 0.25, np.float32),
                    np.full(4800, 0.25, np.float32))
                eng._process_block(self._block(0.4))
                self.assertGreater(
                    float(np.max(np.abs(out.buf[:, 0]))), 0.0)

    def test_bt_mode_boundaries_cue_and_haptic_delay_continuity(self):
        eng = self._engine({
            'connection': 'bt',
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        })
        # Real BT bridge path: virtual USB device owned by an active Bridge.
        eng.link = types.SimpleNamespace(
            battery=None, dev=self._dev(virtual=True),
            stop=threading.Event())
        eng._bridge = _FakeBridge('FULL')
        self._coord(eng).refresh_mode()
        self.assertTrue(self._uses_bt(eng))
        gen = eng._render_session.current()
        lane = gen.cue_lane
        ring = gen.output_stage.delay_ring
        self.assertIsNotNone(lane)
        self.assertIsNotNone(ring)
        out = _FakeOut()
        eng._out = out
        self._coord(eng).set_mode('FULL')
        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        depth_full = ring.status()['depth']
        self.assertGreater(depth_full, 0)

        # HAPTICS: cue paused/cleared, haptic stage/delay continuous.
        self._coord(eng).set_mode('HAPTICS')
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertFalse(ring.status()['paused'])
        self.assertGreater(ring.status()['depth'], depth_full)
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))

        # Back to FULL: cue works again; ring is continuous.
        self._coord(eng).set_mode('FULL')
        eng.schedule_speaker_cue(
            np.full(4800, 0.25, np.float32),
            np.full(4800, 0.25, np.float32))
        depth_before = ring.status()['depth']
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        self.assertGreaterEqual(ring.status()['depth'], depth_before)

        # IDLE: stage paused/cleared (skipped process), cue paused.
        self._coord(eng).set_mode('IDLE')
        process_calls = []
        original_process = gen.output_stage.process

        def spy_process(*args, **kwargs):
            process_calls.append((args, kwargs))
            return original_process(*args, **kwargs)

        gen.output_stage.process = spy_process
        try:
            eng._process_block(self._block(0.4))
        finally:
            gen.output_stage.process = original_process
        self.assertEqual(process_calls, [])
        self.assertEqual(ring.status()['depth'], 0)
        self.assertFalse(ring.status()['paused'])
        self.assertEqual(lane.status()['playing'], 0)
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))

        # Resume FULL: ring starts empty; haptic delay applies to new input.
        self._coord(eng).set_mode('FULL')
        eng._process_block(self._block(0.4))
        np.testing.assert_allclose(out.buf[:240, 2], 0.0, atol=1e-7)
        np.testing.assert_allclose(out.buf[240:, 2], 0.2, atol=1e-6)


class SpeakerTelemetryAndModeCacheTests(_Wave4SpeakerTestCase):
    def test_cue_drain_ms_recorded_and_write_ms_includes_it(self):
        eng = self._engine({
            'speaker_cue_enabled': True,
            'latency_telemetry_enabled': True,
        })
        out = _FakeOut()
        eng._out = out
        eng.schedule_speaker_cue(
            np.full(100, 0.5, np.float32),
            np.full(100, 0.5, np.float32))
        eng._process_block(self._block(0.4))
        snap = eng._telemetry.snapshot()
        self.assertIsNotNone(snap['cue_drain_ms'])
        self.assertGreater(snap['cue_drain_ms'], 0.0)
        self.assertIsNotNone(snap['write_ms'])
        self.assertGreater(snap['write_ms'], 0.0)
        self.assertLessEqual(
            snap['cue_drain_ms'], snap['write_ms'] + 1e-9)
        self.assertEqual(float(snap['cue_drain_ms'] > 0.0), 1.0)

    def test_lowercase_bridge_stream_modes_are_normalized(self):
        eng = self._engine({'connection': 'auto'})
        bridge = _FakeBridge('haptics')
        eng._bridge = bridge
        eng.link = types.SimpleNamespace(
            battery=None, dev=self._dev(virtual=True),
            stop=threading.Event())
        eng._out = _FakeOut()
        eng.running.set()
        try:
            self._tick(eng)
            self.assertEqual(self._mode(eng), 'HAPTICS')

            bridge.mode = 'full'
            self._tick(eng)
            self.assertEqual(self._mode(eng), 'FULL')

            bridge.mode = 'idle'
            self._tick(eng)
            self.assertEqual(self._mode(eng), 'IDLE')

            # Whitespace/case normalization still maps valid modes.
            bridge.mode = '  Full  '
            self._tick(eng)
            self.assertEqual(self._mode(eng), 'FULL')
            bridge.mode = ' HAPTICS '
            self._tick(eng)
            self.assertEqual(self._mode(eng), 'HAPTICS')

            # Unknown/empty/non-string modes retain the last valid mode
            # instead of resetting to IDLE or crashing.
            for raw in ('', '   ', 'unexpected', None, 1):
                bridge.mode = raw
                self._tick(eng)
                self.assertEqual(self._mode(eng), 'HAPTICS', raw)
        finally:
            eng.running.clear()

    def test_stream_mode_cache_updates_retains_errors_and_link_none_idle(self):
        eng = self._engine({'connection': 'auto'})
        self.assertEqual(self._mode(eng), 'FULL')
        bridge = _FakeBridge('HAPTICS')
        eng._bridge = bridge
        eng.link = types.SimpleNamespace(
            battery=None, dev=self._dev(virtual=True),
            stop=threading.Event())
        eng._out = _FakeOut()
        eng.running.set()
        self._tick(eng)
        self.assertEqual(self._mode(eng), 'HAPTICS')
        self.assertEqual(bridge.observe_calls, [True])

        bridge.mode = 'IDLE'
        self._tick(eng)
        self.assertEqual(self._mode(eng), 'IDLE')

        bridge.mode = 'INVALID'
        self._tick(eng)
        self.assertEqual(self._mode(eng), 'IDLE')

        bridge.missing = True
        self._tick(eng)
        self.assertEqual(self._mode(eng), 'IDLE')

        bridge.missing = False
        bridge.error = RuntimeError('observe failed')
        self._tick(eng)
        self.assertEqual(self._mode(eng), 'IDLE')

        bridge.error = None
        bridge.mode = 'FULL'
        self._tick(eng)
        self.assertEqual(self._mode(eng), 'FULL')

        # link None + BT bridge -> IDLE early return before speaker apply.
        eng.link = None
        with mock.patch.object(eng, '_apply_speaker') as apply_speaker:
            eng._tick()
        self.assertEqual(self._mode(eng), 'IDLE')
        apply_speaker.assert_not_called()
        eng.running.clear()

    def test_usb_open_and_reopen_keep_full_and_virtual_open_uses_idle(self):
        eng = self._engine()
        eng.running.set()
        dev = self._dev(virtual=False)
        out, backend = self._open_audio(eng, dev)
        self.assertEqual(self._mode(eng), 'FULL')
        out2 = _FakeOut()
        backend.out = out2
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(False)]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend), \
                mock.patch.object(engine_mod.threading, 'Thread', _NoThread):
            self.assertTrue(eng._open_audio(dev))
        self.assertEqual(self._mode(eng), 'FULL')

        eng2 = self._engine()
        eng2._bridge = _FakeBridge('FULL')
        eng2.running.set()
        virt = self._dev(virtual=True)
        out3, _ = self._open_audio(eng2, virt)
        self.assertEqual(self._mode(eng2), 'IDLE')
        # Direct bridge path also accepts observed mode updates.
        eng2.link = types.SimpleNamespace(
            battery=None, dev=virt, stop=threading.Event())
        eng2._out = out3
        self._tick(eng2)
        self.assertEqual(self._mode(eng2), 'FULL')
        eng.running.clear()
        eng2.running.clear()


class SpeakerTransportBridgeClassificationTests(_Wave4SpeakerTestCase):
    def _raw_bt_dev(self):
        return types.SimpleNamespace(
            path='/dev/hidraw0', bus='bt', virtual=False,
            product=0x0CE6, vendor=0x054C)

    def test_physical_usb_with_residual_bridge_stays_full_stage_cue_active(
            self):
        eng = self._engine({
            'connection': 'bt',
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        })
        dev = self._dev(virtual=False)
        bridge = _FakeBridge('IDLE')
        eng._bridge = bridge
        eng.link = types.SimpleNamespace(
            battery=None, dev=dev, stop=threading.Event())
        # Physical USB wins over the residual bridge object for both checks.
        self.assertEqual(eng._speaker_transport(dev), 'usb')
        self.assertFalse(eng._uses_bt_bridge_for(dev))
        self.assertFalse(eng._has_bt_bridge_for_mode())

        eng.running.set()
        out, _backend = self._open_audio(eng, dev)
        self.assertEqual(self._mode(eng), 'FULL')
        gen = eng._render_session.current()
        self.assertFalse(self._uses_bt(eng))
        self.assertIsNotNone(gen.output_stage)
        self.assertIsNotNone(gen.output_stage.delay_ring)
        ring = gen.output_stage.delay_ring

        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.25, np.float32))
        eng._process_block(self._block(0.4))
        # Stage is executed (haptic delay applied) and the cue is active.
        self.assertGreater(ring.status()['depth'], 0)
        self.assertEqual(gen.cue_lane.status()['playing'], 1)
        np.testing.assert_allclose(
            out.buf[:100, 0], 0.5, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:240, 2], 0.0, atol=1e-7)
        np.testing.assert_allclose(
            out.buf[240:, 2], 0.2, rtol=0, atol=1e-6)

        # Control-thread refresh must not flip back to a bridge mode.
        self._coord(eng).refresh_mode()
        self.assertEqual(self._mode(eng), 'FULL')
        self.assertFalse(self._uses_bt(eng))
        self.assertFalse(eng._has_bt_bridge_for_mode())
        eng.running.clear()

    def test_raw_bt_fallback_without_bridge_stays_full_stage_cue_active(self):
        eng = self._engine({
            'connection': 'bt',
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        }, manage_bridge=False)
        dev = self._raw_bt_dev()
        eng.link = types.SimpleNamespace(
            battery=None, dev=dev, stop=threading.Event())
        self.assertEqual(eng._speaker_transport(dev), 'bt')
        self.assertFalse(eng._uses_bt_bridge_for(dev))
        self.assertFalse(eng._has_bt_bridge_for_mode())
        self.assertEqual(self._mode(eng), 'FULL')
        self.assertFalse(self._uses_bt(eng))

        eng.running.set()
        out, _backend = self._open_audio(eng, dev)
        self.assertEqual(self._mode(eng), 'FULL')
        gen = eng._render_session.current()
        self.assertFalse(self._uses_bt(eng))
        ring = gen.output_stage.delay_ring
        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.25, np.float32))
        eng._process_block(self._block(0.4))
        self.assertGreater(ring.status()['depth'], 0)
        self.assertEqual(gen.cue_lane.status()['playing'], 1)
        np.testing.assert_allclose(
            out.buf[:100, 0], 0.5, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:240, 2], 0.0, atol=1e-7)
        np.testing.assert_allclose(
            out.buf[240:, 2], 0.2, rtol=0, atol=1e-6)

        # Refresh with no active bridge keeps FULL (never IDLE).
        self._coord(eng).refresh_mode()
        self.assertEqual(self._mode(eng), 'FULL')
        self.assertFalse(self._uses_bt(eng))

        # A stale, non-running bridge object must not turn raw BT into a
        # bridge stream either.
        stale = types.SimpleNamespace(running=False, observe=lambda **kw: {
            'running': False, 'metrics': {}})
        eng._bridge = stale
        self.assertFalse(eng._uses_bt_bridge_for(dev))
        self.assertFalse(eng._has_bt_bridge_for_mode())
        self._coord(eng).refresh_mode()
        self.assertEqual(self._mode(eng), 'FULL')
        eng.running.clear()


class SpeakerLifecycleTests(_Wave4SpeakerTestCase):
    def test_teardown_clears_lane_and_ring_and_reopen_no_duplicates(self):
        eng = self._engine({
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        })
        eng.running.set()
        gen1 = eng._render_session.current()
        lane1 = gen1.cue_lane
        stage1 = gen1.output_stage
        ring1 = stage1.delay_ring
        out = _FakeOut()
        eng._out = out
        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane1.status()['playing'], 1)
        self.assertGreater(ring1.status()['depth'], 0)

        eng._teardown_pipeline()
        self.assertEqual(lane1.status()['queued'], 0)
        self.assertEqual(lane1.status()['playing'], 0)
        self.assertEqual(lane1.status()['total_frames'], 0)
        self.assertEqual(ring1.status()['depth'], 0)
        status = eng.speaker_cue_status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertIsNone(eng._render_session.current().cue_lane)
        self.assertIsNone(eng._render_session.current().output_stage)

        new_out, _backend = self._open_audio(eng, self._dev(virtual=False))
        gen2 = eng._render_session.current()
        self.assertEqual(gen2.token, gen1.token + 2)
        self.assertIsNotNone(gen2.cue_lane)
        self.assertIsNotNone(gen2.output_stage)
        self.assertIsNot(gen2.cue_lane, lane1)
        self.assertIsNot(gen2.output_stage, stage1)
        self.assertIsNot(gen2.output_stage.delay_ring, ring1)
        self.assertEqual(lane1.status()['total_frames'], 0)
        # One cue lane and one stage/ring per generation.
        eng._out = new_out
        tok = eng.schedule_speaker_cue(
            np.full(4800, 0.25, np.float32),
            np.full(4800, 0.25, np.float32))
        self.assertEqual(tok, 1)
        eng._process_block(self._block(0.4))
        self.assertEqual(gen2.cue_lane.status()['playing'], 1)
        eng.running.clear()

    def test_inflight_old_generation_block_does_not_advance_new_lane(self):
        eng = self._engine({'speaker_cue_enabled': True})
        eng.running.set()
        old_gen = eng._render_session.current_token()
        old_lane = eng._render_session.current().cue_lane
        entered = threading.Event()
        release = threading.Event()

        class BlockingDsp:
            def process(self, left, right):
                entered.set()
                release.wait(2.0)
                return ((left * 0.5).astype(np.float32),
                        (right * 0.5).astype(np.float32))

        eng._engine = BlockingDsp()
        old_out = _FakeOut()
        eng._out = old_out
        old_result = {}

        def old_worker():
            try:
                eng._process_block(self._block(0.4), token=old_gen)
                old_result['ok'] = True
            except Exception as exc:  # pragma: no cover
                old_result['error'] = exc

        old_thread = threading.Thread(target=old_worker, daemon=True)
        old_thread.start()
        self.assertTrue(entered.wait(1.0))

        new_out, _ = self._open_audio(eng, self._dev(virtual=False))
        new_gen = eng._render_session.current()
        new_lane = new_gen.cue_lane
        self.assertIsNot(new_lane, old_lane)
        eng._out = new_out
        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        self.assertEqual(new_lane.status()['queued'], 1)
        release.set()
        old_thread.join(2.0)
        self.assertFalse(old_thread.is_alive())
        self.assertEqual(old_result, {'ok': True})
        self.assertEqual(new_lane.status()['queued'], 1)
        self.assertEqual(new_lane.status()['playing'], 0)
        self.assertIsNone(old_out.buf)
        self.assertIsNone(new_out.buf)
        self.assertEqual(eng._render_session.stale_blocks, 1)
        eng.running.clear()

    def test_stale_token_block_does_not_advance_new_generation(self):
        eng = self._engine({'speaker_cue_enabled': True})
        eng.running.set()
        dev = self._dev(virtual=False)
        self._open_audio(eng, dev)
        old_gen = eng._render_session.current_token()
        old_lane = eng._render_session.current().cue_lane
        new_out, backend = self._open_audio(eng, dev)
        new_gen = eng._render_session.current()
        new_lane = new_gen.cue_lane
        eng._out = new_out
        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        clock = eng._sample_clock
        pos_before = clock.position
        eng._process_block(self._block(0.4), token=old_gen)
        self.assertEqual(clock.position, pos_before)
        self.assertEqual(new_lane.status()['queued'], 1)
        self.assertEqual(old_lane.status()['queued'], 0)
        self.assertEqual(eng._render_session.stale_blocks, 1)
        self.assertIsNone(new_out.buf)
        eng._process_block(self._block(0.4), token=new_gen.token)
        self.assertEqual(new_lane.status()['queued'], 0)
        self.assertEqual(new_lane.status()['playing'], 1)
        self.assertIsNotNone(new_out.buf)
        eng.running.clear()


class SpeakerCueWakeTests(_Wave4SpeakerTestCase):
    def _bt_engine(self, mode='IDLE', extra=None):
        values = {
            'connection': 'bt',
            'speaker_cue_enabled': True,
        }
        if extra:
            values.update(extra)
        eng = self._engine(values)
        dev = self._dev(virtual=True)
        eng.link = types.SimpleNamespace(
            battery=None, dev=dev, stop=threading.Event())
        eng._bridge = _FakeBridge(mode)
        self._coord(eng).refresh_mode()
        self.assertTrue(self._uses_bt(eng))
        self.assertEqual(self._mode(eng), mode)
        out = _FakeOut()
        eng._out = out
        return eng, out

    @staticmethod
    def _set_bridge_mode(eng, mode):
        eng._bridge.mode = mode
        eng._speaker_stream.refresh_mode()

    def test_bt_idle_new_cue_wakes_and_full_continues(self):
        eng, out = self._bt_engine('IDLE')
        gen = eng._render_session.current()
        lane = gen.cue_lane
        self.assertFalse(self._wake(eng))
        self.assertFalse(lane.has_work())
        eng.schedule_speaker_cue(
            np.full(1440, 0.5, np.float32),
            np.full(1440, 0.25, np.float32))
        self.assertTrue(self._wake(eng))
        self.assertTrue(lane.has_work())
        self.assertEqual(lane.status()['queued'], 1)
        self.assertEqual(lane.status()['playing'], 0)

        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['playing'], 1)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.4)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 1]))), 0.2)
        # Haptic channels are unchanged by the wake path.
        np.testing.assert_allclose(out.buf[:, 2], 0.2, atol=1e-6)
        np.testing.assert_allclose(out.buf[:, 3], 0.2, atol=1e-6)
        self.assertTrue(self._wake(eng))

        # Bridge observes speaker_active and reports FULL: wake clears,
        # playback continues through the normal FULL gate.
        self._set_bridge_mode(eng, 'FULL')
        self.assertEqual(self._mode(eng), 'FULL')
        self.assertFalse(self._wake(eng))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.4)
        self.assertFalse(self._wake(eng))

        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertFalse(lane.has_work())
        self.assertFalse(self._wake(eng))
        eng._process_block(self._block(0.4))
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))

    def test_bt_idle_cue_completion_clears_wake_and_can_rearm(self):
        eng, out = self._bt_engine('IDLE')
        gen = eng._render_session.current()
        lane = gen.cue_lane
        eng.schedule_speaker_cue(
            np.full(100, 0.5, np.float32),
            np.full(100, -0.25, np.float32))
        self.assertTrue(self._wake(eng))
        self.assertTrue(lane.has_work())

        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:100, 0]))), 0.0)
        np.testing.assert_array_equal(
            out.buf[100:, 0:2],
            np.zeros((HOP - 100, 2), dtype=np.float32))
        self.assertFalse(lane.has_work())
        self.assertFalse(self._wake(eng))

        # Empty IDLE block stays paused/silent and does not wake.
        eng._process_block(self._block(0.4))
        self.assertFalse(self._wake(eng))
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))

        # A newly enqueued cue can arm wake again.
        eng.schedule_speaker_cue(
            np.full(480, 0.25, np.float32),
            np.full(480, 0.25, np.float32))
        self.assertTrue(self._wake(eng))
        eng._process_block(self._block(0.4))
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.1)
        self.assertFalse(self._wake(eng))

    def test_bt_haptics_new_cue_wakes_and_old_cue_still_pauses(self):
        eng, out = self._bt_engine('HAPTICS', extra={
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        })
        gen = eng._render_session.current()
        lane = gen.cue_lane
        ring = gen.output_stage.delay_ring
        eng.schedule_speaker_cue(
            np.full(1440, 0.5, np.float32),
            np.full(1440, 0.25, np.float32))
        self.assertTrue(self._wake(eng))

        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.4)
        self.assertGreater(ring.status()['depth'], 0)
        np.testing.assert_allclose(out.buf[:240, 2], 0.0, atol=1e-7)
        np.testing.assert_allclose(out.buf[240:, 2], 0.2, atol=1e-6)
        self.assertTrue(self._wake(eng))

        self._set_bridge_mode(eng, 'FULL')
        self.assertFalse(self._wake(eng))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.4)
        self.assertFalse(self._wake(eng))

        # FULL-active cue switching to HAPTICS still pauses and clears it.
        self._set_bridge_mode(eng, 'HAPTICS')
        self.assertFalse(self._wake(eng))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))

    def test_full_active_cue_pauses_on_haptics_and_idle(self):
        for mode in ('HAPTICS', 'IDLE'):
            with self.subTest(mode=mode):
                eng, out = self._bt_engine('FULL')
                gen = eng._render_session.current()
                lane = gen.cue_lane
                eng.schedule_speaker_cue(
                    np.full(4800, 0.5, np.float32),
                    np.full(4800, 0.5, np.float32))
                self.assertFalse(self._wake(eng))
                eng._process_block(self._block(0.4))
                self.assertEqual(lane.status()['playing'], 1)
                self.assertFalse(self._wake(eng))

                self._set_bridge_mode(eng, mode)
                self.assertEqual(self._mode(eng), mode)
                self.assertFalse(self._wake(eng))
                eng._process_block(self._block(0.4))
                self.assertEqual(lane.status()['playing'], 0)
                self.assertEqual(lane.status()['queued'], 0)
                self.assertEqual(lane.status()['total_frames'], 0)
                self.assertFalse(self._wake(eng))
                np.testing.assert_array_equal(
                    out.buf[:, 0:2],
                    np.zeros((HOP, 2), dtype=np.float32))

    def test_cue_wake_cleared_by_hold_disabled_and_sink_mute(self):
        for trigger in ('hold', 'disabled', 'sink_mute'):
            with self.subTest(trigger=trigger):
                eng, out = self._bt_engine('IDLE')
                gen = eng._render_session.current()
                lane = gen.cue_lane
                eng.schedule_speaker_cue(
                    np.full(4800, 0.5, np.float32),
                    np.full(4800, 0.5, np.float32))
                self.assertTrue(self._wake(eng))
                eng._process_block(self._block(0.4))
                self.assertEqual(lane.status()['playing'], 1)
                self.assertTrue(self._wake(eng))

                if trigger == 'hold':
                    eng._calibration_hold = True
                elif trigger == 'disabled':
                    eng.config.data['haptics_enabled'] = False
                else:
                    eng._sink_mute = True
                eng._process_block(self._block(0.4))
                self.assertFalse(self._wake(eng))
                self.assertEqual(lane.status()['queued'], 0)
                self.assertEqual(lane.status()['playing'], 0)
                self.assertEqual(lane.status()['total_frames'], 0)
                np.testing.assert_array_equal(
                    out.buf, np.zeros((HOP, 4), dtype=np.float32))

                if trigger == 'hold':
                    eng._calibration_hold = False
                elif trigger == 'disabled':
                    eng.config.data['haptics_enabled'] = True
                else:
                    eng._sink_mute = False
                eng.schedule_speaker_cue(
                    np.full(960, 0.25, np.float32),
                    np.full(960, 0.25, np.float32))
                self.assertTrue(self._wake(eng))
                eng._process_block(self._block(0.4))
                self.assertGreater(
                    float(np.max(np.abs(out.buf[:, 0]))), 0.0)
                self.assertEqual(lane.status()['playing'], 1)

    def test_cue_wake_cleared_by_clear_and_cancel(self):
        eng, out = self._bt_engine('IDLE')
        gen = eng._render_session.current()
        lane = gen.cue_lane
        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        self.assertTrue(self._wake(eng))
        eng.clear_speaker_cues()
        self.assertFalse(self._wake(eng))
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        eng._process_block(self._block(0.4))
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))
        self.assertFalse(self._wake(eng))

        eng, out = self._bt_engine('IDLE')
        gen = eng._render_session.current()
        lane = gen.cue_lane
        tok = eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        self.assertTrue(self._wake(eng))
        self.assertTrue(eng.cancel_speaker_cue(tok))
        eng._process_block(self._block(0.4))
        self.assertFalse(self._wake(eng))
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertEqual(lane.status()['cancelled_queued'], 1)
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))
        eng._process_block(self._block(0.4))
        self.assertFalse(self._wake(eng))

    def _bt_pipeline_engine(self, pipeline):
        eng = self._engine({
            'connection': 'bt',
            'speaker_cue_enabled': True,
        })
        dev = self._dev(virtual=True)
        eng.link = types.SimpleNamespace(
            battery=None, dev=dev, stop=threading.Event())
        eng._bridge = _PipelineBridge(pipeline)
        self._coord(eng).refresh_mode()
        self.assertTrue(self._uses_bt(eng))
        out = _FakeOut()
        eng._out = out
        return eng, out

    def _assert_full_cue_replaced_in_switch_window(self, mode):
        eng, out = self._bt_engine('FULL')
        gen = eng._render_session.current()
        lane = gen.cue_lane
        old_token = eng.schedule_speaker_cue(
            np.full(4800, 0.75, np.float32),
            np.full(4800, -0.75, np.float32))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        self.assertFalse(self._wake(eng))
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.7)

        # Switch mode and enqueue cue B before the next audio block: the
        # still-untouched FULL cue A must not be resurrected by the new wake.
        self._set_bridge_mode(eng, mode)
        self.assertEqual(self._mode(eng), mode)
        new_token = eng.schedule_speaker_cue(
            np.full(4800, 0.25, np.float32),
            np.full(4800, 0.125, np.float32))
        self.assertGreater(new_token, old_token)
        self.assertTrue(self._wake(eng))
        self.assertFalse(eng.cancel_speaker_cue(old_token))
        status = lane.status()
        self.assertEqual(status['queued'], 1)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 4800)

        eng._process_block(self._block(0.4))
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 1)
        self.assertEqual(status['total_frames'], 4800)
        self.assertTrue(self._wake(eng))
        # Output ch0/1 contain only cue B; old cue A is gone.
        np.testing.assert_allclose(
            out.buf[:, 0], 0.25, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:, 1], 0.125, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:, 2], 0.2, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:, 3], 0.2, rtol=0, atol=1e-6)

    def test_full_cue_not_resurrected_during_idle_switch_window(self):
        self._assert_full_cue_replaced_in_switch_window('IDLE')

    def test_full_cue_not_resurrected_during_haptics_switch_window(self):
        self._assert_full_cue_replaced_in_switch_window('HAPTICS')

    def test_block_start_mode_snapshot_governs_cue_on_mid_block_change(self):
        for mode in ('IDLE', 'HAPTICS'):
            with self.subTest(mode=mode):
                eng, out = self._bt_engine('FULL')
                gen = eng._render_session.current()
                lane = gen.cue_lane
                eng.schedule_speaker_cue(
                    np.full(4800, 0.5, np.float32),
                    np.full(4800, 0.5, np.float32))
                original_process = eng._engine.process

                def process_and_retag(left, right):
                    result = original_process(left, right)
                    self._coord(eng).set_mode(mode)
                    return result

                eng._engine.process = process_and_retag
                eng._process_block(self._block(0.4))
                # The block started FULL, so stage and cue both use FULL;
                # a mid-block mode refresh must not pause-clear the cue.
                self.assertEqual(lane.status()['playing'], 1)
                self.assertFalse(self._wake(eng))
                self.assertGreater(
                    float(np.max(np.abs(out.buf[:, 0]))), 0.4)

                # The next block snapshots the new mode and clears the
                # still-unwoken FULL cue as usual.
                eng._engine.process = original_process
                self.assertEqual(self._mode(eng), mode)
                eng._process_block(self._block(0.4))
                self.assertEqual(lane.status()['playing'], 0)
                self.assertEqual(lane.status()['queued'], 0)
                self.assertEqual(lane.status()['total_frames'], 0)
                np.testing.assert_array_equal(
                    out.buf[:, 0:2],
                    np.zeros((HOP, 2), dtype=np.float32))

    def test_bt_pipeline_observe_idle_to_full_from_cue_output(self):
        pipeline = BtStreamPipeline(
            reservoir=_NoopReservoir(), downsampler=_NoopDownsampler())
        # Avoid BtStreamPipeline's legacy first-block FULL path: with an
        # established IDLE state, only cue speaker activity opens FULL.
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_IDLE, generation=1)
        eng, out = self._bt_pipeline_engine(pipeline)
        self.assertEqual(self._mode(eng), 'IDLE')
        gen = eng._render_session.current()
        lane = gen.cue_lane
        eng.schedule_speaker_cue(
            np.full(1440, 0.5, np.float32),
            np.full(1440, 0.25, np.float32))
        self.assertTrue(self._wake(eng))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.4)

        now = 10.0
        pipeline.observe_parsed_block(
            _iso_s16_block(out.buf), 1.0, now)
        metrics = pipeline.metrics()
        self.assertEqual(metrics['mode'], STREAM_MODE_FULL)
        self.assertGreater(metrics['speaker_active_until'], now)
        self.assertGreater(metrics['generation'], 1)

        self._coord(eng).refresh_mode()
        self.assertEqual(self._mode(eng), 'FULL')
        self.assertFalse(self._wake(eng))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        self.assertEqual(lane.status()['queued'], 0)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.4)

    def test_bt_pipeline_observe_haptics_to_full_from_cue_output(self):
        pipeline = BtStreamPipeline(
            reservoir=_NoopReservoir(), downsampler=_NoopDownsampler())
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_HAPTICS, generation=1)
        eng, out = self._bt_pipeline_engine(pipeline)
        self.assertEqual(self._mode(eng), 'HAPTICS')
        gen = eng._render_session.current()
        lane = gen.cue_lane
        eng.schedule_speaker_cue(
            np.full(1440, 0.5, np.float32),
            np.full(1440, 0.25, np.float32))
        self.assertTrue(self._wake(eng))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.4)

        now = 20.0
        pipeline.observe_parsed_block(
            _iso_s16_block(out.buf), 1.0, now)
        metrics = pipeline.metrics()
        self.assertEqual(metrics['mode'], STREAM_MODE_FULL)
        self.assertGreater(metrics['speaker_active_until'], now)
        self.assertGreater(metrics['generation'], 1)

        self._coord(eng).refresh_mode()
        self.assertEqual(self._mode(eng), 'FULL')
        self.assertFalse(self._wake(eng))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        self.assertEqual(lane.status()['queued'], 0)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.4)

    def test_schedule_prepare_runs_outside_audio_io_lock(self):
        eng, _out = self._bt_engine('IDLE')
        lane = eng._render_session.current().cue_lane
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
                result['token'] = eng.schedule_speaker_cue(
                    np.full(100, 0.5, np.float32),
                    np.full(100, 0.5, np.float32))
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        with mock.patch.object(
                lane, 'prepare_enqueue', side_effect=blocking_prepare):
            thread = threading.Thread(target=run_schedule)
            thread.start()
            try:
                self.assertTrue(entered.wait(1.0))
                acquired = eng._audio_io_lock.acquire(timeout=0.5)
                try:
                    self.assertTrue(acquired)
                finally:
                    if acquired:
                        eng._audio_io_lock.release()
            finally:
                release.set()
                thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertNotIn('error', result)
        self.assertEqual(result.get('token'), 1)
        self.assertEqual(lane.status()['queued'], 1)

    def test_schedule_cue_stale_generation_rejected_without_commit(self):
        eng, _out = self._bt_engine('IDLE')
        gen = eng._render_session.current()
        lane = gen.cue_lane
        original = lane.prepare_enqueue

        def racing_prepare(*args, **kwargs):
            prepared = original(*args, **kwargs)
            eng._render_session.invalidate(clear_objects=False)
            return prepared

        with mock.patch.object(
                lane, 'prepare_enqueue', side_effect=racing_prepare):
            with self.assertRaises(SpeakerSyncError) as caught:
                eng.schedule_speaker_cue(
                    np.full(100, 0.5, np.float32),
                    np.full(100, 0.5, np.float32))
        self.assertEqual(
            caught.exception.code, 'speaker_cue_stale_generation')
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertFalse(lane.has_work())
        self.assertFalse(self._wake(eng))

    def test_bt_idle_wake_keeps_previous_wake_work_when_scheduling_again(self):
        eng, out = self._bt_engine('IDLE')
        gen = eng._render_session.current()
        lane = gen.cue_lane
        eng.schedule_speaker_cue(
            np.full(4800, 0.25, np.float32),
            np.full(4800, 0.25, np.float32))
        self.assertTrue(self._wake(eng))
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)

        eng.schedule_speaker_cue(
            np.full(4800, 0.25, np.float32),
            np.full(4800, 0.25, np.float32))
        self.assertTrue(self._wake(eng))
        status = lane.status()
        self.assertEqual(status['playing'], 1)
        self.assertEqual(status['queued'], 1)
        self.assertEqual(status['total_frames'], 9600)
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 2)
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['total_frames'], 9600)
        # Both authorized wake cues are additive (clipped at 1.0).
        np.testing.assert_allclose(
            out.buf[:, 0], 0.5, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:, 1], 0.5, rtol=0, atol=1e-6)

    def test_retire_current_generation_compat_keeps_binding_and_cue_usable(self):
        eng, out = self._bt_engine('IDLE')
        gen = eng._render_session.current()
        lane = gen.cue_lane
        coord = self._coord(eng)
        eng._enqueue_retired_generation_locked(gen)
        self.assertIs(eng._render_session.current(), gen)
        self.assertEqual(eng._render_session.pending_cleanup_snapshot()['total'], 0)
        self.assertEqual(coord.current_token, gen.token)
        self.assertIs(coord.binding_view().lane, lane)
        decision = coord.authorize_block(gen.token, basic_playable=True)
        self.assertFalse(decision.stale)
        self.assertIs(decision.lane, lane)
        token = eng.schedule_speaker_cue(
            np.full(1440, 0.5, np.float32),
            np.full(1440, 0.25, np.float32))
        self.assertEqual(token, 1)
        self.assertTrue(self._wake(eng))
        self.assertTrue(lane.has_work())
        eng._process_block(self._block(0.4))
        self.assertEqual(lane.status()['playing'], 1)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 0]))), 0.4)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 1]))), 0.2)

    def test_reopen_and_teardown_clear_cue_wake(self):
        eng = self._engine({
            'connection': 'bt',
            'speaker_cue_enabled': True,
        })
        eng.running.set()
        dev = self._dev(virtual=True)
        eng.link = types.SimpleNamespace(
            battery=None, dev=dev, stop=threading.Event())
        eng._bridge = _FakeBridge('IDLE')
        coord = self._coord(eng)
        coord.refresh_mode()
        gen1 = eng._render_session.current()
        self.assertEqual(coord.current_token, gen1.token)
        self.assertTrue(self._uses_bt(eng))
        self.assertTrue(gen1.uses_bt_bridge)
        self.assertEqual(self._mode(eng), 'IDLE')
        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        self.assertTrue(self._wake(eng))
        self.assertTrue(gen1.cue_wake)
        self.assertTrue(gen1.cue_lane.has_work())

        out1, _backend = self._open_audio(eng, dev)
        gen2 = eng._render_session.current()
        self.assertIsNot(gen1, gen2)
        self.assertFalse(self._wake(eng))
        self.assertEqual(coord.current_token, gen2.token)
        self.assertNotEqual(coord.binding_view().token, gen1.token)
        self.assertTrue(self._uses_bt(eng))
        self.assertTrue(gen2.uses_bt_bridge)
        self.assertEqual(self._mode(eng), 'IDLE')
        # Old generation binding retired: cannot authorize and its lane is
        # empty; only the new generation binding is live.
        old_decision = coord.authorize_block(
            gen1.token, basic_playable=True)
        self.assertTrue(old_decision.stale)
        self.assertIsNone(old_decision.lane)
        self.assertFalse(old_decision.active)
        self.assertFalse(gen1.cue_wake)
        self.assertEqual(gen1.cue_lane.status()['total_frames'], 0)
        self.assertFalse(gen1.cue_lane.has_work())

        eng._out = out1
        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.5, np.float32))
        self.assertTrue(self._wake(eng))
        self.assertTrue(gen2.cue_wake)
        eng._teardown_pipeline()
        self.assertFalse(self._wake(eng))
        current = eng._render_session.current()
        self.assertEqual(coord.current_token, current.token)
        self.assertNotEqual(coord.current_token, gen2.token)
        self.assertFalse(self._wake(eng))
        self.assertIsNone(current.cue_lane)
        self.assertFalse(gen2.cue_wake)
        stale_decision = coord.authorize_block(
            gen2.token, basic_playable=True)
        self.assertTrue(stale_decision.stale)
        self.assertIsNone(stale_decision.lane)
        self.assertFalse(stale_decision.active)
        self.assertEqual(gen2.cue_lane.status()['total_frames'], 0)
        self.assertFalse(gen2.cue_lane.has_work())
        eng.running.clear()


if __name__ == '__main__':
    unittest.main()
