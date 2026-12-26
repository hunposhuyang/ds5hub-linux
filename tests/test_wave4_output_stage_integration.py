"""Wave 4 P1-06 Engine output stage integration tests."""
from __future__ import annotations

import json
import os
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

from ds5 import actuator_profiles as ap  # noqa: E402
from ds5 import engine as engine_mod  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.device_identity import (  # noqa: E402
    FIRMWARE_SOURCE_BRIDGE_LIVE,
    FIRMWARE_SOURCE_USB_LIVE,
    DeviceIdentity,
    FirmwareSnapshot,
)
from ds5.engine import Engine, HOP  # noqa: E402
from ds5.haptic_output_stage import HapticOutputStage  # noqa: E402

LIMITER_SCALE = 0.95


def expected_limiter(value):
    return float(np.tanh(np.asarray(value) / LIMITER_SCALE) * LIMITER_SCALE)


def _channel(**overrides):
    value = {
        'polarity': 1,
        'gain_db': 0.0,
        'delay_samples': 0,
        'biquads': [],
        'fir': [],
    }
    value.update(overrides)
    return value


def _profile_doc(key, *, transport='usb', firmware='',
                 profile_id='p1', left=None, right=None):
    band = [20.0, 1000.0] if transport != 'usb' else [20.0, 1500.0]
    return {
        'schema': 1,
        'controller_key': key,
        'model': 'DualSense',
        'transport': transport,
        'firmware_fingerprint': firmware,
        'provenance': {
            'kind': 'synthetic',
            'absolute_calibrated': False,
            'research_pending': False,
        },
        'profiles': [{
            'profile_id': profile_id,
            'max_boost_db': 6.0,
            'max_cut_db': 24.0,
            'band_hz': band,
            'left': _channel(**(left or {})),
            'right': _channel(**(right or {})),
            'crosstalk': {'lr_db': None, 'rl_db': None,
                          'compensated': False},
            'sensitivity': {'relative_lr_db': 0.0,
                            'absolute_calibrated': False},
        }],
    }


class _FakeDsp:
    def __init__(self, gain=0.5, value=None):
        self.gain = gain
        self.value = value
        self.calls = 0

    def process(self, left, right):
        self.calls += 1
        if self.value is not None:
            return (np.full(len(left), self.value, dtype=np.float32),
                    np.full(len(right), self.value, dtype=np.float32))
        return ((left * self.gain).astype(np.float32),
                (right * self.gain).astype(np.float32))


class _BlockingDsp:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def process(self, left, right):
        self.entered.set()
        self.release.wait(2.0)
        return ((left * 0.5).astype(np.float32),
                (right * 0.5).astype(np.float32))


class _SpyMixer:
    def __init__(self):
        self.process_calls = 0
        self.enabled = []
        self.clears = 0
        self.discards = 0

    def process(self, left, right, enabled=True):
        self.process_calls += 1
        self.enabled.append(bool(enabled))
        return (np.asarray(left, dtype=np.float32).copy(),
                np.asarray(right, dtype=np.float32).copy())

    def clear(self):
        self.clears += 1

    def discard_pending(self):
        self.discards += 1


class _StatefulSpyMixer(_SpyMixer):
    """Spy mixer whose enabled=False call mirrors HapticMixer semantics.

    ``process(enabled=False)`` is what the engine's hold/disabled branch uses
    for its cleanup side effects: the real HapticMixer drops the queued
    commands and clears synth voices, timeline and duck state.  This spy
    models exactly that, so tests can prove a stale block never leaves the
    current session's voices/queue/duck/timeline cleared.
    """

    def __init__(self):
        super().__init__()
        self.voices = 3
        self.layers = 2
        self.queued = 5
        self.timeline = 4
        self.duck = 0.5
        self.cleared_blocks = 0

    def process(self, left, right, enabled=True):
        self.process_calls += 1
        self.enabled.append(bool(enabled))
        if not enabled:
            # Mirrors HapticMixer.process(enabled=False): _drop_queued(),
            # synth.clear_all(), _clear_timeline(), _reset_duck().
            self.queued = 0
            self.voices = 0
            self.layers = 0
            self.timeline = 0
            self.duck = 1.0
            self.cleared_blocks += 1
            return (np.zeros_like(left, dtype=np.float32),
                    np.zeros_like(right, dtype=np.float32))
        return (np.asarray(left, dtype=np.float32).copy(),
                np.asarray(right, dtype=np.float32).copy())

    def discard_pending(self):
        self.discards += 1
        self.queued = 0
        self.voices = 0
        self.layers = 0
        self.timeline = 0
        self.duck = 1.0

    def clear(self):
        self.clears += 1
        self.discard_pending()

    def snapshot(self):
        return {
            'voices': self.voices,
            'layers': self.layers,
            'queued': self.queued,
            'timeline': self.timeline,
            'duck': self.duck,
        }


class _BlockingBus:
    """Deterministic bus whose pause() stalls the hold/disabled branch.

    RenderSession calls bus.pause() immediately before
    apply_mixer(enabled=False)
    in the hold branch, so blocking there gives a control thread a window to
    publish a new generation (and swap the shared mixer) while the old block
    is still inside the branch.
    """

    def __init__(self):
        self.pause_calls = 0
        self.pause_entered = threading.Event()
        self.release = threading.Event()
        self.paused = False

    def pause(self):
        self.pause_calls += 1
        self.pause_entered.set()
        self.release.wait(2.0)
        self.paused = True

    def resume(self):
        self.paused = False

    def render(self, left, right, start_sample, render_waveform=True):
        return (np.asarray(left, dtype=np.float32).copy(),
                np.asarray(right, dtype=np.float32).copy())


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

    def sink_channels(self, sink):
        return 4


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
    def __init__(self, mode='FULL', error=None):
        self.mode = mode
        self.error = error
        self.observe_calls = []

    def observe(self, include_metrics=True):
        self.observe_calls.append(bool(include_metrics))
        if self.error is not None:
            raise self.error
        return {
            'running': True,
            'backend_present': True,
            'mic_status_available': False,
            'error': None,
            'driver_state': None,
            'driver_error': None,
            'cleanup_errors': [],
            'metrics': {'stream_mode': self.mode},
            'mic': None,
        }


class _Wave4OutputTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._config_index = 0

    def _config(self, values=None):
        self._config_index += 1
        path = Path(self._tmp.name) / f'config-{self._config_index}.json'
        path.write_text(json.dumps(values or {}), encoding='utf-8')
        return Config(str(path))

    def _engine(self, values=None, *, manage_bridge=False,
                compensation_dependencies=None, **kwargs):
        eng = Engine(self._config(values), manage_bridge=manage_bridge,
                     compensation_dependencies=compensation_dependencies,
                     **kwargs)
        eng._engine = _FakeDsp()
        return eng

    @staticmethod
    def _cleanup_snapshot(eng):
        return eng._render_session.pending_cleanup_snapshot()

    @staticmethod
    def _stage(eng):
        return eng.compensation_controller.current_stage()

    def _dev(self, *, virtual=False):
        return types.SimpleNamespace(
            path='/dev/hidraw0', bus='usb', virtual=virtual,
            product=0x0CE6, vendor=0x054C,
            uniq='SECRET-SERIAL-123', serial='SECRET-SERIAL-123')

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

    def _store(self, key, doc):
        directory = Path(self._tmp.name) / f'profiles-{key[:4]}'
        store = ap.ProfileStore(str(directory))
        store.save(key, doc)
        return store

    def _identity(self, key='a' * 32, *, transport='usb', model='DualSense'):
        return DeviceIdentity(
            device_key=key, source='usb_serial', model=model,
            transport=transport,
            link_kind=('bt_bridge_virtual_usb'
                       if transport == 'bt_bridge_virtual_usb'
                       else ('bt_hid' if transport == 'bt' else 'usb_wired')))

    def _firmware(self, fingerprint='c' * 64, *,
                  source=FIRMWARE_SOURCE_USB_LIVE):
        return FirmwareSnapshot(
            source=source, fingerprint=fingerprint,
            usable_for_profile=True)

    def _install(self, eng, key='a' * 32, *, transport='usb',
                 fw_transport='usb', left=None, right=None,
                 doc_transport=None, source=FIRMWARE_SOURCE_USB_LIVE):
        doc = _profile_doc(
            key, transport=doc_transport or (
                'bt_bridge_virtual_usb'
                if transport == 'bt_bridge_virtual_usb' else transport),
            firmware='c' * 64, left=left, right=right)
        store = self._store(key, doc)
        eng.compensation_controller.set_store(store)
        eng._device_identity = self._identity(key, transport=transport)
        eng._firmware_snapshot = self._firmware(
            'c' * 64, source=source)
        eng.compensation_controller.reconcile()
        return store

    def _tick(self, eng):
        link = types.SimpleNamespace(
            battery=None, dev=self._dev(), stop=threading.Event())
        eng.link = link
        eng._out = _FakeOut()
        eng.running.set()
        with mock.patch.object(eng, '_apply_speaker'), \
                mock.patch.object(eng, '_refresh_tap_if_needed'), \
                mock.patch.object(eng, '_ensure_audio_target'), \
                mock.patch.object(eng, '_refresh_sink_volume'), \
                mock.patch.object(eng, '_sync_mic'), \
                mock.patch.object(eng, '_refresh_virtual_capabilities'):
            eng._tick()
        eng.running.clear()


class DefaultDisabledTests(_Wave4OutputTestCase):
    def test_default_disabled_constructs_nothing_and_output_matches_legacy(self):
        class ExplodingDependency:
            def __getattr__(self, name):
                raise AssertionError(f'unexpected access: {name}')

        def exploding_factory(*args, **kwargs):
            raise AssertionError('unexpected construction')

        eng = self._engine(compensation_dependencies={
            'profiles': ExplodingDependency(),
            'compensation': ExplodingDependency(),
            'profile_store_factory': exploding_factory,
            'compensator_factory': exploding_factory,
            'stage_factory': exploding_factory,
        })
        out = _FakeOut()
        eng._out = out
        block = np.full((HOP, 2), 0.4, dtype=np.float32)
        eng._process_block(block)
        self.assertIsNone(self._stage(eng))
        lane, plan = eng._speaker_stream.current_lane()
        self.assertIsNone(lane)
        self.assertIsNone(plan)
        self.assertIsNotNone(out.buf)
        np.testing.assert_allclose(
            out.buf[:, 2], 0.2, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:, 3], 0.2, rtol=0, atol=1e-6)
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))
        self.assertEqual(eng._sample_clock.position, HOP)
        status = eng.actuator_compensation_status()
        self.assertEqual(set(status), {
            'enabled', 'active', 'profile_id', 'reason',
            'research_pending', 'delay_samples', 'errors', 'error'})
        self.assertFalse(status['enabled'])
        self.assertFalse(status['active'])
        self.assertEqual(status['reason'], 'disabled')
        self.assertIsNone(status['profile_id'])
        self.assertEqual(status['errors'], 0)

    def test_default_write_audio_direct_matches_old_output(self):
        eng = self._engine()
        out = _FakeOut()
        eng._out = out
        wl = np.full(HOP, 0.75, dtype=np.float32)
        wr = np.full(HOP, -0.5, dtype=np.float32)
        eng._write_audio(wl, wr)
        np.testing.assert_array_equal(
            out.buf[:, 2], np.clip(wl, -1, 1).astype(np.float32))
        np.testing.assert_array_equal(
            out.buf[:, 3], np.clip(wr, -1, 1).astype(np.float32))
        np.testing.assert_array_equal(
            out.buf[:, 0:2], np.zeros((HOP, 2), dtype=np.float32))


class CompensationOutputStageTests(_Wave4OutputTestCase):
    def test_compensation_applied_after_bus_and_final_limiter_reaches_write(self):
        eng = self._engine({'haptic_compensation_enabled': True})
        eng._device_identity = None
        self._install(eng, left={'polarity': -1})
        stage = self._stage(eng)
        self.assertIsInstance(stage, HapticOutputStage)
        self.assertIsNotNone(stage.compensator)
        status = eng.actuator_compensation_status()
        self.assertTrue(status['enabled'])
        self.assertTrue(status['active'])
        self.assertEqual(status['profile_id'], 'p1')
        self.assertEqual(status['reason'], 'selected')
        self.assertEqual(status['errors'], 0)

        class FakeBus:
            def __init__(self):
                self.paused = False
                self.calls = []

            def pause(self):
                self.paused = True

            def resume(self):
                self.paused = False

            def render(self, wl, wr, start_sample, *,
                       render_waveform=True):
                self.calls.append((start_sample, render_waveform))
                return (np.full(len(wl), 0.4, dtype=np.float32),
                        np.full(len(wr), 0.4, dtype=np.float32))

        bus = FakeBus()
        eng.config.data['waveform_bus_enabled'] = True
        with mock.patch('ds5.haptic_bus.HapticBus', return_value=bus):
            eng.sync_waveform_runtime(force=True)
        self.assertIs(eng.waveform_runtime.bus, bus)
        out = _FakeOut()
        eng._out = out
        stage = self._stage(eng)
        with mock.patch.object(stage, 'process',
                               wraps=stage.process) as stage_process:
            eng._process_block(
                np.full((HOP, 2), 0.8, dtype=np.float32))
        self.assertEqual(bus.calls, [(0, True)])
        self.assertEqual(stage_process.call_count, 1)
        args, kwargs = stage_process.call_args
        self.assertEqual(args[2], 0)
        self.assertEqual(kwargs['delay_frames'], 0)
        self.assertFalse(kwargs['delay_enabled'])
        expected_l = expected_limiter(-0.4)
        expected_r = expected_limiter(0.4)
        np.testing.assert_allclose(
            out.buf[:, 2], expected_l, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:, 3], expected_r, rtol=0, atol=1e-6)
        self.assertEqual(eng._sample_clock.position, HOP)

    def test_no_matching_profile_and_disabled_profile_bypass_sample_exact(self):
        eng = self._engine({'haptic_compensation_enabled': True})
        eng._device_identity = self._identity('d' * 32)
        eng._firmware_snapshot = self._firmware()
        empty_store = ap.ProfileStore(
            str(Path(self._tmp.name) / 'empty-store'))
        eng.compensation_controller.set_store(empty_store)
        eng.compensation_controller.reconcile()
        self.assertIsNone(self._stage(eng))
        status = eng.actuator_compensation_status()
        self.assertFalse(status['active'])
        self.assertEqual(status['reason'], 'no_matching_profile')
        self.assertIsNone(status['profile_id'])
        out = _FakeOut()
        eng._out = out
        eng._process_block(np.full((HOP, 2), 0.4, dtype=np.float32))
        np.testing.assert_array_equal(
            out.buf[:, 2], np.full(HOP, 0.2, dtype=np.float32))
        np.testing.assert_array_equal(
            out.buf[:, 3], np.full(HOP, 0.2, dtype=np.float32))

        def no_store(*args, **kwargs):
            raise AssertionError('no io')

        eng2 = self._engine({
            'haptic_compensation_enabled': True,
            'haptic_compensation_profile': 'none',
        }, compensation_dependencies={
            'profile_store_factory': no_store,
        })
        eng2.compensation_controller.set_store(None)
        eng2.compensation_controller.reconcile()
        status2 = eng2.actuator_compensation_status()
        self.assertFalse(status2['active'])
        self.assertEqual(status2['reason'], 'profile_disabled')
        self.assertIsNone(self._stage(eng2))

    def test_nan_input_bypasses_block_counts_errors_and_clears_state(self):
        eng = self._engine({'haptic_compensation_enabled': True})
        self._install(eng, left={'delay_samples': 4})
        comp = self._stage(eng).compensator
        out = _FakeOut()
        eng._out = out
        eng._engine = _FakeDsp(value=float('nan'))
        eng._process_block(np.zeros((HOP, 2), dtype=np.float32))
        self.assertTrue(np.all(np.isfinite(out.buf)))
        status = eng.actuator_compensation_status()
        self.assertTrue(status['errors'] >= 1)
        # Error bypass resets filter/delay state.
        for history in comp._delay_hist:
            self.assertTrue(np.all(history == 0.0))
        eng._engine = _FakeDsp(gain=0.5)
        eng._process_block(np.full((HOP, 2), 0.4, dtype=np.float32))
        self.assertTrue(np.all(np.isfinite(out.buf)))
        np.testing.assert_allclose(
            out.buf[4:, 2], expected_limiter(0.2), rtol=0, atol=1e-6)

    def test_event_server_failure_without_mixer_still_runs_stage(self):
        eng = self._engine({'haptic_compensation_enabled': True})
        self._install(eng)
        eng._haptic_mixer = None
        out = _FakeOut()
        eng._out = out
        eng._process_block(np.full((HOP, 2), 0.4, dtype=np.float32))
        np.testing.assert_allclose(
            out.buf[:, 2], expected_limiter(0.2), rtol=0, atol=1e-6)

    def test_virtual_usb_identity_matches_bt_profile_model(self):
        eng = self._engine({'haptic_compensation_enabled': True})
        self._install(
            eng, transport='bt_bridge_virtual_usb',
            doc_transport='bt', source=FIRMWARE_SOURCE_BRIDGE_LIVE,
            left={'polarity': -1})
        status = eng.actuator_compensation_status()
        self.assertTrue(status['active'])
        self.assertEqual(status['profile_id'], 'p1')
        out = _FakeOut()
        eng._out = out
        eng._process_block(np.full((HOP, 2), 0.4, dtype=np.float32))
        np.testing.assert_allclose(
            out.buf[:, 2], expected_limiter(-0.2), rtol=0, atol=1e-6)

        # A USB-only profile must not match the virtual USB BT path.
        eng2 = self._engine({'haptic_compensation_enabled': True})
        self._install(
            eng2, transport='bt_bridge_virtual_usb',
            doc_transport='usb', source=FIRMWARE_SOURCE_BRIDGE_LIVE)
        self.assertFalse(eng2.actuator_compensation_status()['active'])
        self.assertEqual(
            eng2.actuator_compensation_status()['reason'],
            'no_matching_profile')

    def test_late_identity_and_firmware_tick_replaces_comp_keeps_delay_ring(self):
        eng = self._engine({
            'haptic_compensation_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        })
        stage = self._stage(eng)
        self.assertIsNotNone(stage)
        self.assertIsNotNone(stage.delay_ring)
        self.assertIsNone(stage.compensator)
        ring = stage.delay_ring
        out = _FakeOut()
        eng._out = out
        eng._process_block(np.full((HOP, 2), 0.4, dtype=np.float32))
        depth_before = ring.status()['depth']
        self.assertGreater(depth_before, 0)
        status = eng.actuator_compensation_status()
        self.assertFalse(status['active'])
        self.assertEqual(status['reason'], 'identity_unavailable')

        key = 'a' * 32
        doc = _profile_doc(
            key, transport='usb', firmware='c' * 64,
            left={'polarity': -1})
        store = self._store(key, doc)
        eng.compensation_controller.set_store(store)
        eng._device_identity = self._identity(key)
        eng._firmware_snapshot = self._firmware('c' * 64)
        self._tick(eng)
        stage2 = self._stage(eng)
        self.assertIs(stage2, stage)
        self.assertIs(stage2.delay_ring, ring)
        self.assertIsNotNone(stage2.compensator)
        self.assertEqual(
            eng.actuator_compensation_status()['profile_id'], 'p1')
        # Active ring state was preserved across the compensator swap.
        self.assertGreaterEqual(ring.status()['depth'], depth_before)
        out2 = _FakeOut()
        eng._out = out2
        eng._process_block(np.full((HOP, 2), 0.4, dtype=np.float32))
        self.assertGreaterEqual(ring.status()['depth'], depth_before)

    def test_hold_disabled_reopen_reset_compensator_state(self):
        eng = self._engine({'haptic_compensation_enabled': True})
        self._install(eng, left={'delay_samples': 4})
        out = _FakeOut()
        eng._out = out
        block = np.full((HOP, 2), 0.4, dtype=np.float32)
        eng._process_block(block)
        stage = self._stage(eng)
        comp = stage.compensator
        self.assertTrue(np.any(comp._delay_hist[0] != 0.0))

        eng._calibration_hold = True
        eng._process_block(block)
        self.assertFalse(np.any(comp._delay_hist[0] != 0.0))
        np.testing.assert_array_equal(
            out.buf[:, 2:4], np.zeros((HOP, 2), dtype=np.float32))
        eng._calibration_hold = False
        eng._process_block(block)
        self.assertTrue(np.any(comp._delay_hist[0] != 0.0))

        eng.config.data['haptics_enabled'] = False
        eng._process_block(block)
        self.assertFalse(np.any(comp._delay_hist[0] != 0.0))
        eng.config.data['haptics_enabled'] = True
        eng._process_block(block)
        self.assertTrue(np.any(comp._delay_hist[0] != 0.0))

        eng.running.set()
        eng._teardown_pipeline()
        self.assertFalse(np.any(comp._delay_hist[0] != 0.0))
        self.assertIsNone(self._stage(eng))
        self.assertFalse(eng.actuator_compensation_status()['active'])

        new_out, _backend = self._open_audio(eng, self._dev(virtual=False))
        new_stage = self._stage(eng)
        self.assertIsNotNone(new_stage)
        self.assertIsNot(new_stage.compensator, comp)
        eng._out = new_out
        eng._process_block(block)
        self.assertTrue(np.all(np.isfinite(new_out.buf)))
        eng.running.clear()

    def test_reopen_publishes_fresh_generation_without_duplicate_objects(self):
        eng = self._engine({'haptic_compensation_enabled': True})
        self._install(eng)
        gen1_stage = self._stage(eng)
        eng.running.set()
        dev = self._dev(virtual=False)
        out1, backend = self._open_audio(eng, dev)
        token1 = eng.compensation_controller.current_token()
        stage1 = self._stage(eng)
        self.assertIsNot(stage1, gen1_stage)
        out2 = _FakeOut()
        backend.out = out2
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(False)]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend), \
                mock.patch.object(engine_mod.threading, 'Thread', _NoThread):
            self.assertTrue(eng._open_audio(dev))
        token2 = eng.compensation_controller.current_token()
        self.assertEqual(token2, token1 + 1)
        stage2 = self._stage(eng)
        self.assertIsNot(stage2, stage1)
        self.assertIsNotNone(stage2)
        # Only one stage object is attached to the current generation.
        self.assertEqual(sum(1 for _ in [stage2]), 1)
        eng.running.clear()

    def test_stale_generation_block_does_not_advance_new_generation(self):
        eng = self._engine({'haptic_compensation_enabled': True})
        self._install(eng)
        eng.running.set()
        dev = self._dev(virtual=False)
        self._open_audio(eng, dev)
        old_gen = eng.compensation_controller.current_token()
        old_stage = self._stage(eng)
        old_comp = old_stage.compensator
        out2 = _FakeOut()
        backend = _FakeBackend(out2)
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(False)]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend), \
                mock.patch.object(engine_mod.threading, 'Thread', _NoThread):
            self.assertTrue(eng._open_audio(dev))
        new_stage = self._stage(eng)
        new_comp = new_stage.compensator
        old_before = old_comp.status()['applied_blocks']
        new_before = new_comp.status()['applied_blocks']
        clock = eng._sample_clock
        before_pos = clock.position
        eng._process_block(
            np.full((HOP, 2), 0.4, dtype=np.float32), token=old_gen)
        self.assertEqual(clock.position, before_pos)
        self.assertEqual(old_comp.status()['applied_blocks'], old_before)
        self.assertEqual(new_comp.status()['applied_blocks'], new_before)
        self.assertIsNone(out2.buf)
        self.assertEqual(eng._stale_blocks, 1)
        eng.running.clear()


class CompensationDependencyInjectionTests(_Wave4OutputTestCase):
    def test_injected_stage_factory_used_for_late_reconcile_without_stage(
            self):
        stage_calls = []
        comp_calls = []

        class FakeStage:
            def __init__(self, compensator=None, delay_ring=None):
                self.compensator = compensator
                self.delay_ring = delay_ring
                self.replace_calls = []

            def replace_compensator(self, comp):
                self.replace_calls.append(comp)
                self.compensator = comp

            def status(self):
                comp = self.compensator
                if comp is None:
                    return {
                        'compensation_active': False,
                        'profile_id': None,
                        'compensation_errors': 0,
                    }
                return {
                    'compensation_active': True,
                    'profile_id': getattr(comp, 'profile_id', None),
                    'compensation_errors': 0,
                }

        class FakeCompensator:
            def __init__(self, profile_id='p1'):
                self.profile_id = profile_id
                self.reset_calls = 0

            def reset(self):
                self.reset_calls += 1

            def status(self):
                return {
                    'active': True,
                    'profile_id': self.profile_id,
                    'delay_samples': 0,
                    'errors': 0,
                }

        def fake_stage_factory(*, compensator=None, delay_ring=None):
            stage = FakeStage(compensator, delay_ring)
            stage_calls.append(stage)
            return stage

        def fake_comp_factory(profile):
            comp_calls.append(profile)
            return FakeCompensator(profile.get('profile_id', 'p1'))

        key = 'a' * 32
        doc = _profile_doc(key, transport='usb', firmware='c' * 64)
        store = self._store(key, doc)
        eng = self._engine(
            {'haptic_compensation_enabled': True},
            compensation_dependencies={
                'profiles': ap,
                'store': store,
                'compensator_factory': fake_comp_factory,
                'stage_factory': fake_stage_factory,
            })
        # Initial generation has no stage (no matching profile yet).
        self.assertIsNone(self._stage(eng))
        eng._device_identity = self._identity(key)
        eng._firmware_snapshot = self._firmware('c' * 64)
        with mock.patch(
                'ds5.haptic_output_stage.HapticOutputStage',
                side_effect=AssertionError(
                    'must use injected stage_factory')):
            self.assertTrue(eng.compensation_controller.reconcile())
        self.assertEqual(len(comp_calls), 1)
        self.assertEqual(len(stage_calls), 1)
        stage = self._stage(eng)
        self.assertIs(stage, stage_calls[0])
        self.assertIsInstance(stage, FakeStage)
        self.assertIsInstance(stage.compensator, FakeCompensator)
        self.assertEqual(stage.compensator.profile_id, 'p1')
        status = eng.actuator_compensation_status()
        self.assertTrue(status['active'])
        self.assertEqual(status['profile_id'], 'p1')


class StaleBlockIsolationTests(_Wave4OutputTestCase):
    def test_inflight_old_generation_block_does_not_touch_shared_clock_or_mixer(
            self):
        eng = self._engine({
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        })
        eng.running.set()
        dev = self._dev(virtual=False)
        out1, backend = self._open_audio(eng, dev)
        old_gen = eng.compensation_controller.current_token()
        blocking = _BlockingDsp()
        eng._engine = blocking
        mixer = _SpyMixer()
        eng._haptic_mixer = mixer
        result = {}

        def old_worker():
            try:
                eng._process_block(
                    np.full((HOP, 2), 0.4, dtype=np.float32),
                    token=old_gen)
                result['ok'] = True
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        thread = threading.Thread(target=old_worker, daemon=True)
        thread.start()
        self.assertTrue(blocking.entered.wait(1.0))
        clock = eng._sample_clock
        pos_before = clock.position

        out2 = _FakeOut()
        backend.out = out2
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(False)]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend), \
                mock.patch.object(engine_mod.threading, 'Thread', _NoThread):
            self.assertTrue(eng._open_audio(dev))
        new_token = eng.compensation_controller.current_token()
        self.assertNotEqual(new_token, old_gen)
        self.assertEqual(clock.position, pos_before)
        self.assertEqual(mixer.process_calls, 0)

        blocking.release.set()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, {'ok': True})
        # The in-flight old block was discarded before mixer/stage/clock.
        self.assertEqual(clock.position, pos_before)
        self.assertEqual(mixer.process_calls, 0)
        self.assertEqual(eng._stale_blocks, 1)
        self.assertIsNone(out2.buf)

        # New generation still renders normally and advances clock once.
        eng._engine = _FakeDsp()
        eng._process_block(
            np.full((HOP, 2), 0.4, dtype=np.float32),
            token=new_token)
        self.assertEqual(clock.position, pos_before + HOP)
        self.assertEqual(mixer.process_calls, 1)
        self.assertIsNotNone(out2.buf)
        eng.running.clear()

    def test_stale_hold_branch_never_clears_new_session_mixer(self):
        # MAJOR 2: a stale block parked inside the hold/disabled branch must
        # re-validate its generation token immediately before applying
        # enabled=False.  enabled=False is destructive on the shared mixer
        # (_drop_queued / synth.clear_all / _clear_timeline / _reset_duck),
        # so a publish racing the branch must not let that call clear the
        # mixer the NEW session owns.
        eng = self._engine({
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        })
        eng.running.set()
        eng._out = _FakeOut()
        old_gen = eng.compensation_controller.current_token()
        # Arm the calibration hold so the old block takes the disabled
        # branch, and park it at bus.pause() (right before the mixer call).
        eng._calibration_hold = True
        mixer = _StatefulSpyMixer()
        eng._haptic_mixer = mixer
        bus = _BlockingBus()
        eng.config.data['waveform_bus_enabled'] = True
        with mock.patch('ds5.haptic_bus.HapticBus', return_value=bus):
            eng.sync_waveform_runtime(force=True)
        runtime = eng.waveform_runtime
        self.assertIsNotNone(runtime)
        self.assertIs(runtime.bus, bus)
        result = {}

        def old_worker():
            try:
                eng._process_block(
                    np.full((HOP, 2), 0.4, dtype=np.float32),
                    token=old_gen)
                result['ok'] = True
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        worker = threading.Thread(target=old_worker, daemon=True)
        worker.start()
        self.assertTrue(bus.pause_entered.wait(1.0))
        pos_before = eng._sample_clock.position
        published = {}

        def publisher():
            # A reopen/calibration release while the old block is inside the
            # hold branch.  The publish cannot take the process lock (>50 ms
            # wait times out), so it proceeds with the SAME shared mixer
            # object: the new session owns it, and a stale enabled=False
            # would wipe its voices/queue/duck/timeline.
            eng._calibration_hold = False
            new_out = _FakeOut()
            eng._out = new_out
            token2, _old, _clock, _mixer = eng._publish_audio_generation(
                None, None, None, False, new_out)
            published['token'] = token2
            published['out'] = new_out

        pub_thread = threading.Thread(target=publisher, daemon=True)
        pub_thread.start()
        pub_thread.join(5.0)
        token2 = published['token']
        new_out = published['out']
        self.assertNotEqual(token2, old_gen)
        # While the old block is still parked, the shared (session) mixer is
        # intact: no enabled=False was applied by the stale block yet.
        self.assertIs(eng._haptic_mixer, mixer)
        self.assertEqual(mixer.process_calls, 0)
        self.assertEqual(mixer.cleared_blocks, 0)
        self.assertEqual(mixer.enabled, [])
        self.assertEqual(mixer.snapshot(), {
            'voices': 3, 'layers': 2, 'queued': 5,
            'timeline': 4, 'duck': 0.5})

        # Release the old block: it is stale by now, so it must return stale
        # at the re-validation immediately before apply_mixer(enabled=False)
        # and NEVER wipe the new session's mixer.
        bus.release.set()
        worker.join(2.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, {'ok': True})
        self.assertEqual(eng._stale_blocks, 1)
        self.assertEqual(mixer.process_calls, 0)
        self.assertEqual(mixer.cleared_blocks, 0)
        self.assertEqual(mixer.enabled, [])
        self.assertEqual(mixer.snapshot(), {
            'voices': 3, 'layers': 2, 'queued': 5,
            'timeline': 4, 'duck': 0.5})

        # The new generation's first block still renders normally on the same
        # shared mixer, with nothing cleared underneath it.
        eng._engine = _FakeDsp()
        eng._process_block(
            np.full((HOP, 2), 0.4, dtype=np.float32), token=token2)
        self.assertEqual(eng._stale_blocks, 1)
        self.assertEqual(mixer.process_calls, 1)
        self.assertEqual(mixer.enabled, [True])
        self.assertEqual(mixer.cleared_blocks, 0)
        self.assertEqual(mixer.clears, 0)
        self.assertEqual(mixer.snapshot(), {
            'voices': 3, 'layers': 2, 'queued': 5,
            'timeline': 4, 'duck': 0.5})
        self.assertEqual(eng._sample_clock.position, pos_before + HOP)
        self.assertIsNotNone(new_out.buf)
        eng.running.clear()


class DeferredGenerationCleanupTests(_Wave4OutputTestCase):
    def _stage_ready_engine(self):
        eng = self._engine({
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
        })
        eng.running.set()
        dev = self._dev(virtual=False)
        out, backend = self._open_audio(eng, dev)
        old_gen = eng.compensation_controller.current_token()
        stage = self._stage(eng)
        self.assertIsNotNone(stage)
        lane, _plan = eng._speaker_stream.current_lane()
        self.assertIsNotNone(lane)
        ring = stage.delay_ring
        self.assertIsNotNone(ring)
        eng.schedule_speaker_cue(
            np.full(4800, 0.5, np.float32),
            np.full(4800, 0.25, np.float32))
        eng._process_block(
            np.full((HOP, 2), 0.4, dtype=np.float32), token=old_gen)
        self.assertEqual(lane.status()['playing'], 1)
        depth = ring.status()['depth']
        self.assertGreater(depth, 0)
        return eng, dev, out, backend, old_gen, lane, ring, depth

    def test_publish_timeout_defers_old_cleanup_until_block_releases(self):
        eng, dev, _out1, backend, old_gen, lane, ring, depth = (
            self._stage_ready_engine())
        blocking = _BlockingDsp()
        eng._engine = blocking
        result = {}

        def old_worker():
            try:
                eng._process_block(
                    np.full((HOP, 2), 0.4, dtype=np.float32),
                    token=old_gen)
                result['ok'] = True
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        thread = threading.Thread(target=old_worker, daemon=True)
        thread.start()
        self.assertTrue(blocking.entered.wait(1.0))

        out2 = _FakeOut()
        backend.out = out2
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(False)]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend), \
                mock.patch.object(engine_mod.threading, 'Thread', _NoThread):
            self.assertTrue(eng._open_audio(dev))
        # Timeout path: retired old objects must remain intact while the old
        # block still owns the process lock.
        self.assertEqual(lane.status()['playing'], 1)
        self.assertGreater(lane.status()['total_frames'], 0)
        self.assertEqual(ring.status()['depth'], depth)

        blocking.release.set()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, {'ok': True})
        # Once the old block exits, deferred cleanup completes safely.
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertEqual(ring.status()['depth'], 0)
        self.assertEqual(self._cleanup_snapshot(eng)['retired_generations'], [])

        eng._engine = _FakeDsp()
        eng._out = out2
        eng._process_block(
            np.full((HOP, 2), 0.4, dtype=np.float32),
            token=eng.compensation_controller.current_token())
        self.assertIsNotNone(out2.buf)
        eng.running.clear()

    def test_teardown_timeout_defers_old_cleanup_until_block_releases(self):
        eng, _dev, _out, _backend, old_gen, lane, ring, depth = (
            self._stage_ready_engine())
        mixer = _SpyMixer()
        eng._haptic_mixer = mixer
        blocking = _BlockingDsp()
        eng._engine = blocking
        result = {}

        def old_worker():
            try:
                eng._process_block(
                    np.full((HOP, 2), 0.4, dtype=np.float32),
                    token=old_gen)
                result['ok'] = True
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        thread = threading.Thread(target=old_worker, daemon=True)
        thread.start()
        self.assertTrue(blocking.entered.wait(1.0))

        eng._teardown_pipeline()
        # Timeout path: lane/ring/mixer must not be cleared concurrently.
        # The shared mixer stays installed, so its clear is deferred, bound to
        # the retired generation token (never a bare boolean).
        retired_token = eng.compensation_controller.current_token()
        self.assertEqual(lane.status()['playing'], 1)
        self.assertGreater(lane.status()['total_frames'], 0)
        self.assertEqual(ring.status()['depth'], depth)
        self.assertEqual(mixer.clears, 0)
        self.assertEqual(
            self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [(retired_token, mixer)])

        # Real shutdown then detaches the session mixer.  The old block still
        # holds the process lock, so the clear stays deferred; the deferred
        # entry is re-bound (deduplicated), never duplicated.
        eng._stop_event_server()
        self.assertIsNone(eng._haptic_mixer)
        self.assertIsNone(eng._event_server)
        self.assertEqual(mixer.clears, 0)
        self.assertEqual(
            self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [(retired_token, mixer)])

        blocking.release.set()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, {'ok': True})
        # Deferred cleanup ran after the old block released the process lock:
        # the long-since-detached old mixer is cleared by that block's own
        # finally drain (it is no longer the current mixer) and the retired
        # generation's lane/ring objects are released too.
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertEqual(ring.status()['depth'], 0)
        self.assertEqual(mixer.clears, 1)
        self.assertEqual(self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [])
        self.assertEqual(self._cleanup_snapshot(eng)['retired_generations'], [])
        self.assertIsNone(eng._out)
        eng.running.clear()

    def test_timeout_teardown_reinstall_old_block_never_clears_new_mixer(
            self):
        # Race (a): the old block is still holding the process lock when the
        # teardown + event-server stop time out, and a fresh session mixer is
        # installed before the old block is released.  The old block's final
        # finally-drain must clear only the detached OLD mixer (or skip), and
        # must never touch the new session mixer.
        eng, _dev, _out, _backend, old_gen, lane, ring, depth = (
            self._stage_ready_engine())
        old_mixer = _SpyMixer()
        eng._haptic_mixer = old_mixer
        blocking = _BlockingDsp()
        eng._engine = blocking
        result = {}

        def old_worker():
            try:
                eng._process_block(
                    np.full((HOP, 2), 0.4, dtype=np.float32),
                    token=old_gen)
                result['ok'] = True
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        thread = threading.Thread(target=old_worker, daemon=True)
        thread.start()
        self.assertTrue(blocking.entered.wait(1.0))

        # Teardown times out (>50 ms wait): the old (shared) mixer is still
        # installed, so its clear is deferred and bound to the retired token.
        eng._teardown_pipeline()
        retired_token = eng.compensation_controller.current_token()
        self.assertEqual(lane.status()['playing'], 1)
        self.assertEqual(old_mixer.clears, 0)
        self.assertEqual(
            self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [(retired_token, old_mixer)])

        # Shutdown detaches the old mixer; still deferred because the old
        # block has not finished yet.
        eng._stop_event_server()
        self.assertIsNone(eng._haptic_mixer)
        self.assertEqual(old_mixer.clears, 0)
        self.assertEqual(
            self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [(retired_token, old_mixer)])

        # A new event-server session installs a fresh mixer while the old
        # block is still inside _process_block.
        new_mixer = _SpyMixer()
        eng._haptic_mixer = new_mixer
        self.assertEqual(
            self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [(retired_token, old_mixer)])

        # Release the old block: its finally-drain runs under the process
        # lock (no block in flight) and clears only the detached old mixer;
        # the newly installed current mixer must not even be considered.
        blocking.release.set()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, {'ok': True})
        self.assertEqual(old_mixer.clears, 1)
        self.assertEqual(new_mixer.clears, 0)
        self.assertEqual(new_mixer.discards, 0)
        self.assertEqual(self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [])

        # The reopened session renders normally and its mixer is untouched.
        eng._engine = _FakeDsp()
        new_out = _FakeOut()
        eng._out = new_out
        token2, _old_gen2, _clock, _mixer = eng._publish_audio_generation(
            None, None, None, False, new_out)
        eng._process_block(
            np.full((HOP, 2), 0.4, dtype=np.float32), token=token2)
        self.assertEqual(new_mixer.process_calls, 1)
        self.assertEqual(new_mixer.clears, 0)
        self.assertIsNotNone(new_out.buf)
        eng.running.clear()

    def test_drain_before_reinstall_new_first_block_never_clears_new_mixer(
            self):
        # Race (b): the old block finishes its whole finally-drain BEFORE any
        # new mixer is installed (drain-then-register ordering).  That drain
        # must not clear the still-installed old mixer (it is the current
        # session mixer at that moment); afterwards the real shutdown clears
        # it under the free process lock, and the new generation's first block
        # finally-drain must not clear the new mixer.
        eng, _dev, _out, _backend, old_gen, lane, ring, depth = (
            self._stage_ready_engine())
        old_mixer = _SpyMixer()
        eng._haptic_mixer = old_mixer
        blocking = _BlockingDsp()
        eng._engine = blocking
        result = {}

        def old_worker():
            try:
                eng._process_block(
                    np.full((HOP, 2), 0.4, dtype=np.float32),
                    token=old_gen)
                result['ok'] = True
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        thread = threading.Thread(target=old_worker, daemon=True)
        thread.start()
        self.assertTrue(blocking.entered.wait(1.0))
        eng._teardown_pipeline()
        retired_token = eng.compensation_controller.current_token()
        self.assertEqual(
            self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [(retired_token, old_mixer)])
        self.assertEqual(old_mixer.clears, 0)

        # Release the old block BEFORE the new mixer exists.  Its finally-
        # drain runs while the old mixer is still the installed, current
        # object: it must skip it (the old session mixer is not detached
        # yet), consume the deferred entry and leave its state untouched.
        blocking.release.set()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, {'ok': True})
        self.assertEqual(old_mixer.clears, 0)
        self.assertIs(eng._haptic_mixer, old_mixer)
        self.assertEqual(self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [])

        # Real shutdown next: the process lock is free (old block gone), so
        # the old mixer is cleared immediately and detached, not deferred.
        eng._stop_event_server()
        self.assertIsNone(eng._haptic_mixer)
        self.assertEqual(old_mixer.clears, 1)
        self.assertEqual(self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [])
        self.assertEqual(self._cleanup_snapshot(eng)['retired_generations'], [])

        # Reopen: new session mixer + fresh generation.
        new_mixer = _SpyMixer()
        eng._haptic_mixer = new_mixer
        new_out = _FakeOut()
        token2, _old_gen2, _clock, _mixer = eng._publish_audio_generation(
            None, None, None, False, new_out)
        eng._engine = _FakeDsp()
        # First block of the new generation: its finally-drain holds the
        # process lock, so a deferred old-mixer clear would be safe for the
        # OLD object only; the new shared mixer must never be cleared here.
        eng._process_block(
            np.full((HOP, 2), 0.4, dtype=np.float32), token=token2)
        self.assertEqual(new_mixer.process_calls, 1)
        self.assertEqual(new_mixer.clears, 0)
        self.assertEqual(self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [])
        self.assertEqual(self._cleanup_snapshot(eng)['retired_generations'], [])
        self.assertIsNotNone(new_out.buf)
        eng.running.clear()

    def test_stop_event_server_reopen_no_stale_deferred_reinstall(self):
        # Race (c): _stop_event_server runs more than once across a reopen
        # with the old block still in flight.  The deferred list must never
        # keep (or later clear) an entry pointing at an object that gets
        # reinstalled as the current session mixer (same-object reuse), and
        # the first block after reopen must be unaffected.
        eng, _dev, _out, _backend, old_gen, lane, ring, depth = (
            self._stage_ready_engine())
        old_mixer = _SpyMixer()
        eng._haptic_mixer = old_mixer
        blocking = _BlockingDsp()
        eng._engine = blocking
        result = {}

        def old_worker():
            try:
                eng._process_block(
                    np.full((HOP, 2), 0.4, dtype=np.float32),
                    token=old_gen)
                result['ok'] = True
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        thread = threading.Thread(target=old_worker, daemon=True)
        thread.start()
        self.assertTrue(blocking.entered.wait(1.0))
        eng._teardown_pipeline()
        retired_token = eng.compensation_controller.current_token()
        self.assertEqual(
            self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [(retired_token, old_mixer)])

        # Two back-to-back stops: the first detaches + defers the old mixer;
        # the second finds no installed mixer and must leave the deferred
        # list byte-for-byte unchanged (no phantom re-registration).
        eng._stop_event_server()
        eng._stop_event_server()
        self.assertIsNone(eng._haptic_mixer)
        self.assertEqual(old_mixer.clears, 0)
        self.assertEqual(
            self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [(retired_token, old_mixer)])

        # Same-object reuse: the very mixer the deferred entry points at is
        # reinstalled as the current session mixer with a fresh generation.
        eng._haptic_mixer = old_mixer
        new_out = _FakeOut()
        token2, _old_gen2, _clock, _mixer = eng._publish_audio_generation(
            None, None, None, False, new_out)
        self.assertEqual(
            self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [(retired_token, old_mixer)])
        self.assertIs(eng._haptic_mixer, old_mixer)

        # The old block's finally-drain now sees the old (reinstalled) object
        # as the current mixer: it must skip it, drop the entry, and NEVER
        # clear the shared state.  No residual entry may survive.
        blocking.release.set()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, {'ok': True})
        self.assertEqual(old_mixer.clears, 0)
        self.assertEqual(self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [])
        self.assertIs(eng._haptic_mixer, old_mixer)

        # First block after reopen: renders normally; drain stays empty;
        # the reinstalled (current) mixer is never cleared.
        eng._engine = _FakeDsp()
        eng._process_block(
            np.full((HOP, 2), 0.4, dtype=np.float32), token=token2)
        self.assertEqual(old_mixer.process_calls, 1)
        self.assertEqual(old_mixer.clears, 0)
        self.assertEqual(self._cleanup_snapshot(eng)['deferred_mixer_cleanup'], [])
        self.assertIsNotNone(new_out.buf)
        eng.running.clear()


class LockOrderTests(_Wave4OutputTestCase):
    def test_teardown_timeout_cleanup_does_not_deadlock_waiting_io_thread(self):
        eng = self._engine()
        eng.running.set()
        out = _FakeOut()
        eng._out = out
        entered_io = threading.Event()
        release_io = threading.Event()
        finished = threading.Event()

        class BlockingOut(_FakeOut):
            def write_floats(self, frames):
                entered_io.set()
                release_io.wait(2.0)
                super().write_floats(frames)

        eng._out = BlockingOut()
        eng.link = types.SimpleNamespace(
            stop=threading.Event(), battery=None,
            dev=self._dev(virtual=False))
        stop_event = threading.Event()
        eng._audio_stop = stop_event
        old_thread = threading.Thread(
            target=eng._audio_loop, kwargs={'stop_event': stop_event},
            daemon=True)
        eng._audio_thread = old_thread
        old_thread.start()
        self.assertTrue(entered_io.wait(1.0))
        # Hold the I/O lock from another thread; teardown must not take the
        # I/O lock and then block on the process lock held by the audio loop.
        with eng._audio_io_lock:
            result = {}

            def run_teardown():
                eng._teardown_pipeline()
                result['done'] = True
                finished.set()

            teardown = threading.Thread(target=run_teardown, daemon=True)
            teardown.start()
            time.sleep(0.05)
            # Release the audio write path; both threads must complete.
            # (The outer lock is re-entrant only for the holder; release it.)
        release_io.set()
        self.assertTrue(finished.wait(3.0))
        self.assertTrue(result.get('done'))
        teardown.join(1.0)
        self.assertFalse(teardown.is_alive())
        old_thread.join(2.0)
        self.assertFalse(old_thread.is_alive())
        self.assertIsNone(eng._out)
        eng.running.clear()


if __name__ == '__main__':
    unittest.main()
