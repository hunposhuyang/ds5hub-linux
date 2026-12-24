"""Tests for MicDenoise/MicBridge decoupling, lifecycle, and Engine wiring."""
from __future__ import annotations

import os
import select
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import mic as mic_mod  # noqa: E402
from ds5 import rnnoise as rnnoise_mod  # noqa: E402
from ds5.audio import AudioError  # noqa: E402
from ds5.audio_routing import AudioRouting  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine  # noqa: E402
from ds5.mic import MicBridge, MicDenoise  # noqa: E402


def _make_config(values=None):
    tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
    try:
        import json
        json.dump(values or {}, tmp)
        tmp.close()
        return Config(tmp.name)
    finally:
        os.unlink(tmp.name)


class _FakeSinkCommands:
    def __init__(self, default='', sinks=(), set_result=True):
        self.default = default
        self.sinks = list(sinks)
        self.set_result = set_result
        self.default_calls = 0
        self.list_calls = 0
        self.set_calls = []
        self.default_gate = None

    def default_sink(self):
        self.default_calls += 1
        if self.default_gate is not None:
            self.default_gate[0].set()
            self.default_gate[1].wait(2.0)
        return self.default

    def list_sinks(self):
        self.list_calls += 1
        return list(self.sinks)

    def set_default_sink(self, name):
        self.set_calls.append(name)
        if not self.set_result or (self.sinks and name not in self.sinks):
            return False
        self.default = name
        return True


class _FakeProc:
    def __init__(self, stdout=None, stdin=None, rc=None):
        self.stdout = stdout
        self.stdin = stdin
        self.returncode = rc
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if self.returncode is None:
            self.returncode = 0

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode if self.returncode is not None else 0


def _pump_bridge(cap_rc=None, play_rc=None, cap_data=None, cap_open=False):
    b = MicBridge(source='fake-src', threshold_db=-80.0)
    b._sink_node_id = 88
    cap_r, cap_w = os.pipe()
    play_r, play_w = os.pipe()
    if cap_data:
        os.write(cap_w, cap_data)
    if not cap_open:
        os.close(cap_w)
        cap_w = None
    cap_file = os.fdopen(cap_r, 'rb', buffering=0)
    play_file = os.fdopen(play_w, 'wb', buffering=0)
    cap = _FakeProc(stdout=cap_file, rc=cap_rc)
    play = _FakeProc(stdin=play_file, rc=play_rc)
    b._cap = cap
    b._play = play
    b._denoise = b.denoise
    b._thread = threading.current_thread()
    with mock.patch.object(mic_mod, 'destroy_pw_node') as destroy:
        b._pump()
    st = b.status()
    try:
        os.close(play_r)
    except OSError:
        pass
    if cap_w is not None:
        try:
            os.close(cap_w)
        except OSError:
            pass
    for stream in (cap_file, play_file):
        try:
            stream.close()
        except Exception:
            pass
    return b, st, destroy


class MicBridgeLifecycleTests(unittest.TestCase):
    def test_pump_detects_playback_exit_and_records_error(self):
        chunk = np.zeros(480, dtype='<f4').tobytes()
        b, st, destroy = _pump_bridge(play_rc=7, cap_data=chunk)
        self.assertFalse(st['active'])
        self.assertIn('playback', (st['error'] or '').lower())
        self.assertIn('7', st['error'] or '')
        destroy.assert_called_once_with(88)
        self.assertIsNone(b._cap)
        self.assertIsNone(b._play)

    def test_pump_detects_capture_exit_with_rc(self):
        b, st, destroy = _pump_bridge(cap_rc=3, play_rc=None)
        self.assertFalse(st['active'])
        self.assertIn('capture', (st['error'] or '').lower())
        self.assertIn('3', st['error'] or '')
        destroy.assert_called_once_with(88)

    def test_pump_processes_capture_in_bounded_10ms_blocks(self):
        b = MicBridge(source='fake-src', threshold_db=-80.0)
        b._sink_node_id = 91
        cap_r, cap_w = os.pipe()
        play_r, play_w = os.pipe()
        total = 3 * 480
        os.write(cap_w, np.ones(total, dtype='<f4').tobytes())
        os.close(cap_w)
        cap_file = os.fdopen(cap_r, 'rb', buffering=0)
        play_file = os.fdopen(play_w, 'wb', buffering=0)
        cap = _FakeProc(stdout=cap_file)
        play = _FakeProc(stdin=play_file)
        b._cap = cap
        b._play = play
        seen = []
        orig = b.denoise.process

        def process(x):
            seen.append(int(len(x)))
            return orig(x)

        b._denoise = types.SimpleNamespace(process=process)
        b._thread = threading.current_thread()
        received = bytearray()

        def drain_playback():
            while True:
                chunk = os.read(play_r, 4096)
                if not chunk:
                    break
                received.extend(chunk)

        drainer = threading.Thread(target=drain_playback, daemon=True)
        drainer.start()
        try:
            with mock.patch.object(mic_mod, 'destroy_pw_node') as destroy:
                b._pump()
            destroy.assert_called_once_with(91)
        finally:
            try:
                play_file.close()
            except Exception:
                pass
            drainer.join(timeout=2.0)
            os.close(play_r)
            for stream in (cap_file, play_file):
                try:
                    stream.close()
                except Exception:
                    pass
        self.assertFalse(drainer.is_alive())
        self.assertEqual(len(received), total * 2 * 4)
        self.assertTrue(seen)
        self.assertLessEqual(max(seen), 480)
        self.assertEqual(sum(seen), total)

    def test_status_exposes_denoise_and_gate_state(self):
        b = MicBridge(source='fake', strength=0.3, threshold_db=-52.0,
                      enabled=False)
        st = b.status()
        self.assertFalse(st['denoise_enabled'])
        self.assertAlmostEqual(st['strength'], 0.3)
        self.assertTrue(st['gate_enabled'])
        self.assertAlmostEqual(st['threshold_db'], -52.0)
        b.set_threshold_db(-80.0)
        self.assertFalse(b.status()['gate_enabled'])
        b.set_denoise_enabled(True)
        self.assertTrue(b.status()['denoise_enabled'])
        b.stop()


class _FakeMicBridge:
    instances = []
    start_raises = None

    def __init__(self, source=None, sink_name='ds5-mic-dn', strength=0.5,
                 highpass=True, capture_backend='auto', threshold_db=-38.0,
                 enabled=True, rnnoise=False, backend=None, sink_commands=None,
                 routing=None):
        self.source = source
        self.sink_name = sink_name
        self.backend = backend
        self.sink_commands = sink_commands
        self.routing = routing
        self.denoise = MicDenoise(strength=strength, enabled=enabled,
                                  highpass=highpass,
                                  threshold_db=threshold_db, rnnoise=rnnoise)
        self.active = False
        self.stopped = 0
        self.started = 0
        self.ensure_calls = []
        self.metrics = {'level': 0.25, 'input_rms': 0.5, 'output_rms': 0.1}
        self.error = None
        _FakeMicBridge.instances.append(self)

    def start(self):
        if _FakeMicBridge.start_raises is not None:
            raise _FakeMicBridge.start_raises
        self.started += 1
        self.active = True
        return self

    def stop(self):
        self.stopped += 1
        self.active = False

    def set_threshold_db(self, threshold_db):
        self.denoise.set_threshold_db(threshold_db)
        return self

    def set_strength(self, strength):
        self.denoise.set_strength(strength)
        return self

    def set_denoise_enabled(self, enabled):
        self.denoise.set_enabled(enabled)
        return self

    def set_rnnoise_enabled(self, enabled):
        self.denoise.set_rnnoise_enabled(enabled)
        return self

    def ensure_default_sink(self, force=False):
        self.ensure_calls.append(bool(force))
        return False

    def status(self):
        return {
            'active': self.active,
            'source': self.source,
            'sink': self.sink_name,
            'level': self.metrics['level'] if self.active else 0.0,
            'input_rms': self.metrics['input_rms'] if self.active else 0.0,
            'output_rms': self.metrics['output_rms'] if self.active else 0.0,
            'error': self.error,
            'denoise_enabled': self.denoise.enabled,
            'strength': self.denoise.strength,
            'gate_enabled': self.denoise.gate_enabled,
            'threshold_db': self.denoise.threshold_db,
            'rnnoise_enabled': self.denoise.rnnoise_enabled,
            'rnnoise_available': self.denoise.rnnoise_available,
        }


class _FakeEngineBackend:
    name = 'pulse'

    def __init__(self, source='alsa_input.usb-DualSense.source'):
        self.source = source
        self.cap = types.SimpleNamespace(ok=True, reason='')
        self.probe = types.SimpleNamespace(capabilities={'virtual_mic': self.cap})

    def capability(self, name):
        if name == 'virtual_mic':
            return self.cap
        return types.SimpleNamespace(ok=False, reason='n/a')

    def find_source(self, card):
        return self.source


class EngineMicWiringTests(unittest.TestCase):
    def setUp(self):
        _FakeMicBridge.instances = []
        _FakeMicBridge.start_raises = None
        self.patches = [
            mock.patch.object(mic_mod, 'MicBridge', _FakeMicBridge),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def _engine(self, values=None):
        cfg = _make_config(values)
        eng = Engine(cfg, manage_bridge=False)
        eng.running.set()
        eng.link = types.SimpleNamespace(
            stop=threading.Event(),
            dev=types.SimpleNamespace(bus='usb', virtual=False))
        eng._card = {'id': 'Controller_1'}
        eng._backend = _FakeEngineBackend()
        return eng

    def test_mic_bridge_runs_with_denoise_disabled_and_gate_independent(self):
        eng = self._engine({
            'mic_denoise': False,
            'mic_denoise_strength': 0.4,
            'mic_gate_threshold_db': -45.0,
        })
        eng._sync_mic()
        self.assertEqual(len(_FakeMicBridge.instances), 1)
        bridge = eng._mic
        self.assertIs(bridge, _FakeMicBridge.instances[0])
        self.assertIs(bridge.routing, eng._routing)
        self.assertEqual(bridge.source, 'alsa_input.usb-DualSense.source')
        self.assertFalse(bridge.denoise.enabled)
        self.assertTrue(bridge.denoise.gate_enabled)
        self.assertAlmostEqual(bridge.denoise.threshold_db, -45.0)
        self.assertAlmostEqual(bridge.denoise.strength, 0.4)
        self.assertTrue(eng.status['mic'])
        self.assertFalse(eng.status['mic_denoise'])
        self.assertTrue(eng.status['mic_gate'])
        self.assertAlmostEqual(eng.status['mic_gate_threshold_db'], -45.0)
        self.assertAlmostEqual(eng.status['mic_strength'], 0.4)
        self.assertAlmostEqual(eng.status['mic_level'], 0.25)
        self.assertAlmostEqual(eng.status['mic_input_rms'], 0.5)
        self.assertAlmostEqual(eng.status['mic_output_rms'], 0.1)

    def test_live_config_changes_update_running_mic(self):
        eng = self._engine({
            'mic_denoise': False,
            'mic_denoise_strength': 0.4,
            'mic_gate_threshold_db': -45.0,
        })
        eng._sync_mic()
        bridge = eng._mic
        self.assertFalse(bridge.denoise.enabled)

        eng.config.set('mic_denoise', True, save=False)
        eng.config.set('mic_denoise_strength', 0.9, save=False)
        eng.config.set('mic_gate_threshold_db', -55.0, save=False)
        eng._sync_mic()
        self.assertTrue(bridge.denoise.enabled)
        self.assertAlmostEqual(bridge.denoise.strength, 0.9)
        self.assertAlmostEqual(bridge.denoise.threshold_db, -55.0)
        self.assertTrue(eng.status['mic_denoise'])
        self.assertTrue(eng.status['mic_gate'])
        self.assertAlmostEqual(eng.status['mic_gate_threshold_db'], -55.0)
        self.assertAlmostEqual(eng.status['mic_strength'], 0.9)

        eng.config.set('mic_gate_threshold_db', -80.0, save=False)
        eng.config.set('mic_denoise', False, save=False)
        eng._sync_mic()
        self.assertFalse(bridge.denoise.enabled)
        self.assertFalse(bridge.denoise.gate_enabled)
        self.assertTrue(eng.status['mic'])
        self.assertFalse(eng.status['mic_denoise'])
        self.assertFalse(eng.status['mic_gate'])

    @unittest.skipUnless(rnnoise_mod.is_available(), 'librnnoise unavailable')
    def test_rnnoise_toggle_wired_through_engine_and_live_config(self):
        eng = self._engine({
            'mic_denoise': True,
            'mic_rnnoise': True,
        })
        eng._sync_mic()
        bridge = eng._mic
        self.assertTrue(bridge.denoise.rnnoise_enabled)
        self.assertTrue(eng.status['mic_rnnoise'])
        self.assertTrue(eng.status['mic_rnnoise_available'])

        eng.config.set('mic_rnnoise', False, save=False)
        eng._sync_mic()
        self.assertFalse(bridge.denoise.rnnoise_enabled)
        self.assertFalse(eng.status['mic_rnnoise'])
        self.assertTrue(eng.status['mic_rnnoise_available'])

        eng.config.set('mic_rnnoise', True, save=False)
        eng._sync_mic()
        self.assertTrue(bridge.denoise.rnnoise_enabled)
        self.assertTrue(eng.status['mic_rnnoise'])

        # The spectral denoise toggle stays independent of RNNoise.
        eng.config.set('mic_denoise', False, save=False)
        eng._sync_mic()
        self.assertTrue(bridge.denoise.rnnoise_enabled)
        self.assertFalse(bridge.denoise.enabled)
        self.assertFalse(eng.status['mic_denoise'])
        self.assertTrue(eng.status['mic_rnnoise'])

    def test_virtual_bridge_mic_runs_backend_chain_without_micbridge(self):
        class FakeBackend:
            def __init__(self):
                self.controls = None
                self.status = {
                    'active': True, 'level': 0.2, 'input_rms': 0.4,
                    'output_rms': 0.1, 'denoise_enabled': True,
                    'strength': 0.7, 'gate_enabled': True,
                    'threshold_db': -35.0, 'rnnoise_enabled': True,
                    'rnnoise_available': True, 'error': None,
                }

            def set_mic_controls(self, denoise, strength, threshold, rnnoise):
                self.controls = (denoise, strength, threshold, rnnoise)
                self.status.update(
                    denoise_enabled=denoise, strength=strength,
                    gate_enabled=threshold > -80.0, threshold_db=threshold,
                    rnnoise_enabled=bool(rnnoise
                                         and self.status['rnnoise_available']))

            def mic_status(self):
                return dict(self.status)

        class FakeBridge:
            def __init__(self):
                self.running = True
                self.backend = FakeBackend()

            def set_mic_controls(self, *args):
                self.backend.set_mic_controls(*args)

            def observe(self, include_metrics=True):
                backend = self.backend
                return {
                    'running': bool(self.running),
                    'backend_present': backend is not None,
                    'mic_status_available': bool(
                        backend is not None
                        and callable(getattr(backend, 'mic_status', None))),
                    'error': None,
                    'driver_state': None,
                    'driver_error': None,
                    'cleanup_errors': [],
                    'metrics': {},
                    'mic': self.mic_summary(),
                }

            def mic_status(self):
                return self.backend.mic_status()

            def mic_summary(self):
                return {
                    'packets': 0,
                    'enabled': bool(
                        getattr(self.backend, 'status', {}).get(
                            'mic_enabled', False)),
                    'stream_active': False,
                }

        eng = self._engine({
            'mic_denoise': True,
            'mic_rnnoise': True,
            'mic_denoise_strength': 0.7,
            'mic_gate_threshold_db': -35.0,
        })
        eng.link.dev.virtual = True
        bridge = FakeBridge()
        eng._bridge = bridge
        eng._sync_mic()
        self.assertEqual(_FakeMicBridge.instances, [])
        self.assertIsNone(eng._mic)
        self.assertEqual(bridge.backend.controls,
                         (True, 0.7, -35.0, True))
        self.assertTrue(eng.status['mic'])
        self.assertTrue(eng.status['mic_denoise'])
        self.assertTrue(eng.status['mic_rnnoise'])
        self.assertTrue(eng.status['mic_rnnoise_available'])
        self.assertTrue(eng.status['mic_gate'])
        self.assertAlmostEqual(eng.status['mic_gate_threshold_db'], -35.0)
        self.assertAlmostEqual(eng.status['mic_strength'], 0.7)
        self.assertAlmostEqual(eng.status['mic_level'], 0.2)
        self.assertAlmostEqual(eng.status['mic_input_rms'], 0.4)
        self.assertAlmostEqual(eng.status['mic_output_rms'], 0.1)

        eng.config.set('mic_rnnoise', False, save=False)
        eng.config.set('mic_denoise', False, save=False)
        eng.config.set('mic_gate_threshold_db', -80.0, save=False)
        eng._sync_mic()
        self.assertEqual(bridge.backend.controls,
                         (False, 0.7, -80.0, False))
        self.assertFalse(eng.status['mic_denoise'])
        self.assertFalse(eng.status['mic_rnnoise'])
        self.assertFalse(eng.status['mic_gate'])
        self.assertAlmostEqual(eng.status['mic_gate_threshold_db'], -80.0)

        bridge.running = False
        eng._sync_mic()
        self.assertFalse(eng.status['mic'])
        self.assertFalse(eng.status['mic_denoise'])

    def test_virtual_bridge_mic_status_branches_use_observe_flags(self):
        class FakeBridge:
            def __init__(self, observation, status_fn=None):
                self.running = True
                self.observation = observation
                self.status_fn = status_fn
                self.status_calls = 0

            def observe(self, include_metrics=True):
                return dict(self.observation)

            def mic_status(self):
                self.status_calls += 1
                if self.status_fn is None:
                    raise AssertionError('mic_status must not be called')
                return self.status_fn()

        def obs(backend_present=True, mic_status_available=True):
            return {
                'running': True,
                'backend_present': backend_present,
                'mic_status_available': mic_status_available,
                'error': None,
                'metrics': {},
                'mic': None,
            }

        eng = self._engine({'mic_denoise': True})
        eng.link.dev.virtual = True

        # No backend / no mic_status method: inactive without calling status.
        for observation in (
                obs(False, False),
                obs(True, False)):
            eng.status['mic_error'] = 'stale error'
            bridge = FakeBridge(observation)
            eng._bridge = bridge
            eng._sync_mic()
            self.assertFalse(eng.status['mic'])
            self.assertIsNone(eng.status['mic_error'])
            self.assertEqual(bridge.status_calls, 0)

        # Backend present and mic_status() returns None -> invalid.
        bridge = FakeBridge(obs(True, True), lambda: None)
        eng._bridge = bridge
        eng._sync_mic()
        self.assertFalse(eng.status['mic'])
        self.assertEqual(eng.status['mic_error'], 'invalid mic status')
        self.assertEqual(bridge.status_calls, 1)

        bridge = FakeBridge(obs(True, True), lambda: ['not', 'dict'])
        eng._bridge = bridge
        eng._sync_mic()
        self.assertEqual(eng.status['mic_error'], 'invalid mic status')

        def raises():
            raise ValueError('boom')

        bridge = FakeBridge(obs(True, True), raises)
        eng._bridge = bridge
        eng._sync_mic()
        self.assertFalse(eng.status['mic'])
        self.assertEqual(eng.status['mic_error'], 'status failed: boom')

        bridge = FakeBridge(
            obs(True, True),
            lambda: {'active': False, 'error': 'closed'})
        eng._bridge = bridge
        eng._sync_mic()
        self.assertFalse(eng.status['mic'])
        self.assertEqual(eng.status['mic_error'], 'closed')

        # Missing denoise_enabled is filled from config controls.
        eng.config.set('mic_denoise', True, save=False)
        eng.config.set('mic_denoise_strength', 0.6, save=False)
        eng.config.set('mic_gate_threshold_db', -35.0, save=False)
        eng.config.set('mic_rnnoise', True, save=False)
        bridge = FakeBridge(
            obs(True, True),
            lambda: {'active': True, 'level': 0.2})
        eng._bridge = bridge
        eng._sync_mic()
        self.assertTrue(eng.status['mic'])
        self.assertTrue(eng.status['mic_denoise'])
        self.assertTrue(eng.status['mic_gate'])
        self.assertAlmostEqual(eng.status['mic_gate_threshold_db'], -35.0)
        self.assertAlmostEqual(eng.status['mic_strength'], 0.6)
        self.assertTrue(eng.status['mic_rnnoise'])
        self.assertFalse(eng.status['mic_rnnoise_available'])
        self.assertFalse(hasattr(bridge, 'backend'))

    def test_legacy_bridge_with_public_backend_mic_status_without_observe(self):
        class FakeBackend:
            def __init__(self):
                self.controls = None
                self.status = {'active': True, 'level': 0.25}

            def set_mic_controls(self, denoise, strength, threshold, rnnoise):
                self.controls = (denoise, strength, threshold, rnnoise)

            def mic_status(self):
                return dict(self.status)

        class LegacyBridge:
            def __init__(self):
                self.running = True
                self.error = None
                self.backend = FakeBackend()

            def set_mic_controls(self, *args):
                self.backend.set_mic_controls(*args)

        eng = self._engine({
            'mic_denoise': True,
            'mic_denoise_strength': 0.3,
            'mic_gate_threshold_db': -55.0,
            'mic_rnnoise': False,
        })
        eng.link.dev.virtual = True
        bridge = LegacyBridge()
        eng._bridge = bridge
        eng._sync_mic()
        self.assertEqual(_FakeMicBridge.instances, [])
        self.assertIsNone(eng._mic)
        self.assertEqual(bridge.backend.controls,
                         (True, 0.3, -55.0, False))
        self.assertTrue(eng.status['mic'])
        self.assertAlmostEqual(eng.status['mic_level'], 0.25)

        bridge.running = False
        eng._sync_mic()
        self.assertFalse(eng.status['mic'])

    def test_sync_mic_waits_for_card_and_source_before_start(self):
        eng = self._engine({'mic_denoise': True})
        eng._card = None
        with mock.patch.object(mic_mod, 'MicBridge') as ctor:
            eng._sync_mic()
            ctor.assert_not_called()
        self.assertFalse(eng.status['mic'])
        self.assertIsNone(eng._mic)
        self.assertGreater(eng._mic_retry_at, time.monotonic())

        eng._card = {'id': 'Controller_1'}
        eng._mic_retry_at = 0.0
        with mock.patch.object(eng._backend, 'find_source',
                               return_value=None) as find, \
                mock.patch.object(mic_mod, 'MicBridge') as ctor:
            eng._sync_mic()
            ctor.assert_not_called()
            find.assert_called_with({'id': 'Controller_1'})
        self.assertFalse(eng.status['mic'])
        self.assertIsNone(eng._mic)
        self.assertGreater(eng._mic_retry_at, time.monotonic())
        self.assertTrue(eng.status['mic_error'])

        eng._mic_retry_at = 0.0
        eng._sync_mic()
        self.assertEqual(len(_FakeMicBridge.instances), 1)
        self.assertEqual(_FakeMicBridge.instances[0].source,
                         'alsa_input.usb-DualSense.source')
        self.assertTrue(eng.status['mic'])
        self.assertIsNone(eng.status['mic_error'])

    def test_inactive_bridge_is_cleaned_and_rebuilt(self):
        eng = self._engine({'mic_denoise': True})
        eng._sync_mic()
        first = eng._mic
        first.active = False
        first.error = 'capture exited rc=1'
        eng._sync_mic()
        self.assertEqual(first.stopped, 1)
        self.assertIsNone(eng._mic)
        self.assertFalse(eng.status['mic'])
        self.assertEqual(eng.status['mic_level'], 0.0)
        self.assertEqual(eng.status['mic_input_rms'], 0.0)
        self.assertEqual(eng.status['mic_output_rms'], 0.0)
        self.assertIn('capture exited rc=1', eng.status['mic_error'])
        self.assertGreater(eng._mic_retry_at, time.monotonic())

        eng._mic_retry_at = 0.0
        eng._sync_mic()
        self.assertEqual(len(_FakeMicBridge.instances), 2)
        self.assertIsNot(eng._mic, first)
        self.assertTrue(eng.status['mic'])
        self.assertTrue(eng._mic.active)
        self.assertIsNone(eng.status['mic_error'])

    def test_engine_tick_retries_mic_bridge_default_sink_restore(self):
        eng = self._engine({'mic_denoise': False})
        eng._sync_mic()
        bridge = eng._mic
        self.assertEqual(bridge.ensure_calls, [])
        eng._mic_default_sink_check_at = 0.0
        eng._sync_mic()
        self.assertEqual(bridge.ensure_calls, [True])
        # Throttled on the next tick (one pactl probe per second).
        eng._sync_mic()
        self.assertEqual(bridge.ensure_calls, [True])

    def test_expose_mic_status_gate_fallback_uses_minus_80_boundary(self):
        eng = self._engine({'mic_denoise': True})
        for threshold, expected in ((-80.0, False), (-79.0, True),
                                    (-38.0, True)):
            eng._expose_mic_status({'active': True}, True, 0.6, threshold)
            self.assertEqual(eng.status['mic_gate'], expected, threshold)

    def test_start_failure_reports_mic_error_and_allows_retry(self):
        eng = self._engine({'mic_denoise': False})
        _FakeMicBridge.start_raises = RuntimeError('pw-cli missing')
        eng._sync_mic()
        self.assertIsNone(eng._mic)
        self.assertFalse(eng.status['mic'])
        self.assertIn('pw-cli missing', eng.status['mic_error'])
        self.assertIn('mic:', eng.status['error'])
        self.assertGreater(eng._mic_retry_at, time.monotonic())

        _FakeMicBridge.start_raises = None
        eng._mic_retry_at = 0.0
        eng._sync_mic()
        self.assertTrue(eng.status['mic'])
        self.assertIsNone(eng.status['mic_error'])
        self.assertIsNone(eng.status['error'])


class MicBridgeDefaultSinkTests(unittest.TestCase):
    class _FakeThread:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs

        def start(self):
            pass

        def is_alive(self):
            return True

        def join(self, timeout=None):
            pass

    class _Backend:
        def __init__(self):
            self.name = 'pulse'
            self.current_default = 'builtin-sink'
            self.set_calls = []
            self.set_result = True
            self.sinks = ['builtin-sink', 'ds5-mic-dn']
            self.handle = types.SimpleNamespace(close=lambda: None,
                                                node_id=None)

        def default_sink(self):
            return self.current_default

        def list_sinks(self):
            return list(self.sinks)

        def set_default_sink(self, name):
            self.set_calls.append(name)
            if not self.set_result:
                return False
            self.current_default = name
            return True

        def create_virtual_sink(self, name, description=None, channels=2):
            self.current_default = name  # simulate switch-on-connect
            return self.handle

    def test_start_restores_default_sink_when_null_sink_took_over(self):
        backend = self._Backend()
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      backend=backend)
        play = _FakeProc()
        cap = _FakeProc()
        with mock.patch.object(b, '_spawn_playback', return_value=play), \
                mock.patch.object(b, '_spawn_capture',
                                  return_value=(cap, 'parec')), \
                mock.patch.object(mic_mod.threading, 'Thread',
                                  self._FakeThread):
            b.start()
        self.assertEqual(backend.set_calls, ['builtin-sink'])
        self.assertEqual(backend.current_default, 'builtin-sink')
        b.stop()

    def test_start_keeps_default_sink_when_null_sink_did_not_switch(self):
        class NoSwitchBackend(MicBridgeDefaultSinkTests._Backend):
            def create_virtual_sink(self, name, description=None, channels=2):
                return self.handle

        backend = NoSwitchBackend()
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      backend=backend)
        with mock.patch.object(b, '_spawn_playback',
                               return_value=_FakeProc()), \
                mock.patch.object(b, '_spawn_capture',
                                  return_value=(_FakeProc(), 'parec')), \
                mock.patch.object(mic_mod.threading, 'Thread',
                                  self._FakeThread):
            b.start()
        self.assertEqual(backend.set_calls, [])
        b.stop()

    def test_start_without_backend_restores_default_via_pactl(self):
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn')
        with mock.patch.object(mic_mod, 'pactl_default_sink',
                               side_effect=['builtin-sink', 'ds5-mic-dn']), \
                mock.patch.object(mic_mod, 'list_pulse_sinks',
                                  return_value=['builtin-sink', 'ds5-mic-dn']), \
                mock.patch.object(mic_mod, 'set_pulse_default_sink',
                                  return_value=True) as setdef, \
                mock.patch.object(mic_mod, 'create_null_sink',
                                  return_value=303), \
                mock.patch.object(mic_mod, 'destroy_pw_node'), \
                mock.patch.object(b, '_spawn_playback',
                                  return_value=_FakeProc()), \
                mock.patch.object(b, '_spawn_capture',
                                  return_value=(_FakeProc(), 'pwcat')), \
                mock.patch.object(mic_mod.threading, 'Thread',
                                  self._FakeThread):
            b.start()
            b.stop()
        setdef.assert_called_once_with('builtin-sink')

    def test_start_records_restore_failure_and_ensure_retries(self):
        backend = self._Backend()
        backend.set_result = False
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      backend=backend)
        with mock.patch.object(b, '_spawn_playback',
                               return_value=_FakeProc()), \
                mock.patch.object(b, '_spawn_capture',
                                  return_value=(_FakeProc(), 'parec')), \
                mock.patch.object(mic_mod.threading, 'Thread',
                                  self._FakeThread):
            b.start()
            st = b.status()
            self.assertTrue(st['active'])
            self.assertIsNotNone(st['default_sink_error'])
            self.assertIn('恢复默认输出失败', st['error'] or '')
            self.assertEqual(backend.set_calls, ['builtin-sink'])
            self.assertEqual(backend.current_default, 'ds5-mic-dn')

            backend.set_result = True
            self.assertTrue(b.ensure_default_sink(force=True))
            self.assertEqual(backend.set_calls,
                             ['builtin-sink', 'builtin-sink'])
            self.assertEqual(backend.current_default, 'builtin-sink')
            st = b.status()
            self.assertIsNone(st['default_sink_error'])
            self.assertIsNone(st['error'])
            b.stop()

    def test_late_switch_on_connect_after_start_is_restored_by_retry(self):
        class NoSwitchBackend(MicBridgeDefaultSinkTests._Backend):
            def create_virtual_sink(self, name, description=None, channels=2):
                return self.handle

        backend = NoSwitchBackend()
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      backend=backend)
        with mock.patch.object(b, '_spawn_playback',
                               return_value=_FakeProc()), \
                mock.patch.object(b, '_spawn_capture',
                                  return_value=(_FakeProc(), 'parec')), \
                mock.patch.object(mic_mod.threading, 'Thread',
                                  self._FakeThread):
            b.start()
            self.assertEqual(backend.set_calls, [])
            # switch-on-connect runs only after the immediate check.
            backend.current_default = 'ds5-mic-dn'
            self.assertTrue(b.ensure_default_sink(force=True))
            self.assertEqual(backend.set_calls, ['builtin-sink'])
            self.assertEqual(backend.current_default, 'builtin-sink')
            b.stop()

    def test_start_when_virtual_sink_already_default_chooses_other_sink(self):
        backend = self._Backend()
        backend.current_default = 'ds5-mic-dn'
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      backend=backend)
        with mock.patch.object(b, '_spawn_playback',
                               return_value=_FakeProc()), \
                mock.patch.object(b, '_spawn_capture',
                                  return_value=(_FakeProc(), 'parec')), \
                mock.patch.object(mic_mod.threading, 'Thread',
                                  self._FakeThread):
            b.start()
        self.assertEqual(backend.set_calls, ['builtin-sink'])
        self.assertEqual(backend.current_default, 'builtin-sink')
        self.assertIsNone(b.status()['default_sink_error'])
        b.stop()

    def test_previous_sink_gone_falls_back_to_available_sink(self):
        backend = self._Backend()
        backend.sinks = ['builtin-sink', 'ds5-mic-dn']
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      backend=backend)
        self.assertEqual(b._choose_default_sink_target('gone-sink'),
                         'builtin-sink')
        self.assertEqual(b._choose_default_sink_target('builtin-sink'),
                         'builtin-sink')

    def test_restore_does_not_list_sinks_when_default_is_not_virtual(self):
        routing = AudioRouting()
        commands = _FakeSinkCommands(
            default='builtin-sink', sinks=['builtin-sink', 'ds5-mic-dn'])
        routing.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      sink_commands=commands, routing=routing)
        self.assertFalse(b.ensure_default_sink(force=True))
        self.assertEqual(commands.default_calls, 1)
        self.assertEqual(commands.list_calls, 0)
        self.assertEqual(commands.set_calls, [])
        self.assertIsNone(routing.mic_error('ds5-mic-dn'))

    def test_start_without_other_sink_records_error(self):
        backend = self._Backend()
        backend.current_default = 'ds5-mic-dn'
        backend.sinks = ['ds5-mic-dn']
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      backend=backend)
        with mock.patch.object(b, '_spawn_playback',
                               return_value=_FakeProc()), \
                mock.patch.object(b, '_spawn_capture',
                                  return_value=(_FakeProc(), 'parec')), \
                mock.patch.object(mic_mod.threading, 'Thread',
                                  self._FakeThread):
            b.start()
        self.assertEqual(backend.set_calls, [])
        st = b.status()
        self.assertTrue(st['active'])
        self.assertIsNotNone(st['default_sink_error'])
        self.assertIn('没有可用的输出设备', st['error'] or '')
        b.stop()


class MicBridgeGenerationTests(unittest.TestCase):
    def test_start_failure_cleans_partial_sink_and_processes(self):
        b = MicBridge(source='fake-src', sink_name='test-sink')
        play = _FakeProc()
        with mock.patch.object(mic_mod, 'create_null_sink',
                               return_value=303), \
                mock.patch.object(b, '_spawn_playback', return_value=play), \
                mock.patch.object(b, '_spawn_capture',
                                  side_effect=RuntimeError('capture boom')), \
                mock.patch.object(mic_mod, 'destroy_pw_node') as destroy:
            with self.assertRaises(RuntimeError):
                b.start()
        destroy.assert_called_once_with(303)
        self.assertFalse(b.status()['active'])
        self.assertIsNone(b._sink_node_id)
        self.assertIsNone(b._play)
        self.assertIsNone(b._thread)
        self.assertTrue(play.terminated)

    def test_old_pump_after_timeout_cannot_touch_restarted_instance(self):
        b = MicBridge(source='fake-src', sink_name='test-sink')
        old_cap_r, old_cap_w = os.pipe()
        old_play_r, old_play_w = os.pipe()
        new_cap_r, new_cap_w = os.pipe()
        new_play_r, new_play_w = os.pipe()
        files = []
        raw_fds = []

        def proc_pair(cap_r, cap_w, play_r, play_w):
            cap_file = os.fdopen(cap_r, 'rb', buffering=0)
            play_file = os.fdopen(play_w, 'wb', buffering=0)
            files.extend((cap_file, play_file))
            raw_fds.extend((cap_w, play_r))
            return (_FakeProc(stdout=cap_file), _FakeProc(stdin=play_file))

        old_cap, old_play = proc_pair(old_cap_r, old_cap_w,
                                      old_play_r, old_play_w)
        new_cap, new_play = proc_pair(new_cap_r, new_cap_w,
                                      new_play_r, new_play_w)
        old_fd = old_cap.stdout.fileno()
        entered_old = threading.Event()
        release_old = threading.Event()
        real_select = select.select

        def selective_select(r, w, x, timeout):
            if r and r[0] == old_fd:
                entered_old.set()
                release_old.wait(2.0)
                return ([], [], [])
            return real_select(r, w, x, timeout)

        try:
            with mock.patch.object(mic_mod, 'create_null_sink',
                                   side_effect=[101, 202]), \
                    mock.patch.object(b, '_spawn_playback',
                                      side_effect=[old_play, new_play]), \
                    mock.patch.object(b, '_spawn_capture',
                                      side_effect=[(old_cap, 'pwcat'),
                                                   (new_cap, 'pwcat')]), \
                    mock.patch.object(mic_mod, 'destroy_pw_node') as destroy, \
                    mock.patch.object(mic_mod.select, 'select',
                                      side_effect=selective_select), \
                    mock.patch.object(mic_mod, 'STOP_JOIN_TIMEOUT', 0.05):
                b.start()
                old_thread = b._thread
                old_stop = b._stop
                self.assertTrue(entered_old.wait(1.0))
                b.stop()
                self.assertTrue(old_stop.is_set())
                self.assertFalse(b.status()['active'])
                self.assertIsNone(b._sink_node_id)
                destroy.assert_any_call(101)
                self.assertTrue(old_thread.is_alive())

                b.start()
                new_thread = b._thread
                self.assertIsNot(new_thread, old_thread)
                self.assertTrue(b.status()['active'])
                self.assertEqual(b._sink_node_id, 202)
                self.assertIs(b._cap, new_cap)
                self.assertIs(b._play, new_play)
                self.assertIsNot(b._stop, old_stop)

                release_old.set()
                old_thread.join(timeout=2.0)
                self.assertFalse(old_thread.is_alive())
                self.assertEqual(b._sink_node_id, 202)
                self.assertIs(b._cap, new_cap)
                self.assertIs(b._play, new_play)
                self.assertTrue(b.status()['active'])
                self.assertNotIn(mock.call(202), destroy.call_args_list)
                self.assertFalse(new_cap.terminated)
                self.assertFalse(new_play.terminated)
                self.assertIsNone(b.status()['error'])

                b.stop()
                self.assertIn(mock.call(202), destroy.call_args_list)
                self.assertFalse(b.status()['active'])
        finally:
            release_old.set()
            try:
                b._stop.set()
            except Exception:
                pass
            for f in files:
                try:
                    f.close()
                except Exception:
                    pass
            for fd in raw_fds:
                try:
                    os.close(fd)
                except OSError:
                    pass


class MicBridgeBackendSelectionTests(unittest.TestCase):
    def test_capture_auto_falls_back_to_parec_when_raw_unsupported(self):
        b = MicBridge(source='fake-src', capture_backend='auto')
        proc = _FakeProc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=False), \
                mock.patch.object(mic_mod, 'host_env',
                                  return_value={'HOST': '1'}), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, backend = b._spawn_capture('src')
        self.assertIs(got, proc)
        self.assertEqual(backend, 'parec')
        self.assertEqual(popen.call_count, 1)
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], 'parec')
        self.assertIn('--raw', cmd)
        self.assertIn('--format=float32le', cmd)
        self.assertIn('--device=src', cmd)
        self.assertEqual(popen.call_args.kwargs['env'], {'HOST': '1'})

    def test_capture_explicit_pwcat_rejects_unsupported_raw(self):
        b = MicBridge(source='fake-src', capture_backend='pwcat')
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=False), \
                mock.patch.object(mic_mod.subprocess, 'Popen') as popen:
            with self.assertRaises(AudioError):
                b._spawn_capture('src')
        popen.assert_not_called()

    def test_capture_explicit_parec_does_not_probe_pwcat_when_it_starts(self):
        b = MicBridge(source='fake-src', capture_backend='parec')
        proc = _FakeProc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw') as probe, \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, backend = b._spawn_capture('src')
        self.assertIs(got, proc)
        self.assertEqual(backend, 'parec')
        self.assertEqual(popen.call_args.args[0][0], 'parec')
        probe.assert_not_called()

    def test_playback_skips_pwcat_when_raw_unsupported(self):
        b = MicBridge(source='fake-src')
        proc = _FakeProc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=False), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got = b._spawn_playback('test-sink')
        self.assertIs(got, proc)
        self.assertEqual(popen.call_count, 1)
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], 'pacat')
        self.assertIn('--playback', cmd)
        self.assertIn('--device=test-sink', cmd)

    def test_capture_still_prefers_pwcat_when_raw_supported(self):
        b = MicBridge(source='fake-src', capture_backend='auto')
        proc = _FakeProc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, backend = b._spawn_capture('src')
        self.assertIs(got, proc)
        self.assertEqual(backend, 'pwcat')
        self.assertEqual(popen.call_args.args[0][0], 'pw-cat')
        self.assertIn('--raw', popen.call_args.args[0])

    def test_playback_still_prefers_pwcat_when_raw_supported(self):
        b = MicBridge(source='fake-src')
        proc = _FakeProc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got = b._spawn_playback('test-sink')
        self.assertIs(got, proc)
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], 'pw-cat')
        self.assertIn('--raw', cmd)
        self.assertIn('--target=test-sink', cmd)


class MicDenoiseValidationAndCleanupTests(unittest.TestCase):
    def test_sample_rate_and_hop_size_validation(self):
        for sample_rate in (0, -48000):
            with self.assertRaises(ValueError):
                MicDenoise(sample_rate=sample_rate)
        for hop in (0, 120, 240 + 1, 480, -240):
            with self.assertRaises(ValueError):
                MicDenoise(frame_size=480, hop_size=hop)
        dn = MicDenoise(frame_size=480, hop_size=240, threshold_db=-80.0)
        y = dn.process(np.zeros(480, dtype=np.float32))
        self.assertEqual(y.shape, (480,))
        dn2 = MicDenoise(frame_size=256, hop_size=128, threshold_db=-80.0)
        self.assertEqual(dn2.hop_size, 128)
        y = dn2.process(np.zeros(256, dtype=np.float32))
        self.assertEqual(y.shape, (256,))

    def test_strength_rejects_non_finite_and_invalid_values(self):
        dn = MicDenoise(threshold_db=-80.0)
        for bad in (float('nan'), float('inf'), float('-inf'), 'bad', None):
            with self.assertRaises(ValueError):
                dn.set_strength(bad)
        self.assertAlmostEqual(dn.strength, 0.5)
        dn.set_strength(2.0)
        self.assertEqual(dn.strength, 1.0)
        dn.set_strength(-1.0)
        self.assertEqual(dn.strength, 0.0)

    def test_close_releases_rnnoise_and_is_idempotent(self):
        dn = MicDenoise(threshold_db=-80.0)
        fake = mock.Mock()
        fake.available = True
        fake.error = None
        dn._rnnoise = fake
        dn._rnnoise_enabled = True
        self.assertIs(dn.close(), dn)
        fake.close.assert_called_once_with()
        self.assertIsNone(dn._rnnoise)
        self.assertFalse(dn._rnnoise_enabled)
        self.assertFalse(dn.rnnoise_enabled)
        dn.close()
        fake.close.assert_called_once_with()
        y = dn.process(np.zeros(480, dtype=np.float32))
        self.assertEqual(y.shape, (480,))

    def test_del_is_safe_when_close_fails(self):
        dn = MicDenoise(threshold_db=-80.0)
        with mock.patch.object(dn, 'close',
                               side_effect=RuntimeError('close boom')):
            dn.__del__()

    def test_bridge_stop_closes_denoise(self):
        b = MicBridge(source='fake', threshold_db=-80.0)
        with mock.patch.object(b.denoise, 'close') as close:
            b.stop()
        close.assert_called_once_with()


class MicBridgeWriteTests(unittest.TestCase):
    def test_pump_marks_playback_pipe_nonblocking(self):
        b = MicBridge(source='fake', threshold_db=-80.0)
        cap_r, cap_w = os.pipe()
        play_r, play_w = os.pipe()
        cap_file = os.fdopen(cap_r, 'rb', buffering=0)
        play_file = os.fdopen(play_w, 'wb', buffering=0)
        cap = _FakeProc(stdout=cap_file)
        play = _FakeProc(stdin=play_file)
        b._cap = cap
        b._play = play
        b._denoise = b.denoise
        b._thread = threading.current_thread()
        stop = threading.Event()
        stop.set()
        try:
            b._pump(stop_event=stop, cap=cap, play=play,
                    sink_node_id=None, sink_handle=None)
            self.assertFalse(os.get_blocking(play_file.fileno()))
        finally:
            os.close(cap_w)
            os.close(play_r)
            for stream in (cap_file, play_file):
                try:
                    stream.close()
                except Exception:
                    pass

    def test_write_all_is_interruptible_when_pipe_is_full(self):
        b = MicBridge(source='fake', threshold_db=-80.0)
        read_fd, write_fd = os.pipe()
        try:
            os.set_blocking(write_fd, False)
            try:
                while True:
                    os.write(write_fd, b'x' * 4096)
            except BlockingIOError:
                pass
            stop = threading.Event()
            timer = threading.Timer(0.05, stop.set)
            timer.start()
            t0 = time.monotonic()
            try:
                b._write_all(write_fd, b'y' * 1000, stop_event=stop,
                             play=None)
            finally:
                timer.cancel()
            elapsed = time.monotonic() - t0
            self.assertTrue(stop.is_set())
            self.assertLess(elapsed, 1.0)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_write_all_handles_short_writes(self):
        b = MicBridge(source='fake', threshold_db=-80.0)
        read_fd, write_fd = os.pipe()
        payload = b'abcdefghijklmnopqrstuvwxyz'
        written = bytearray()
        calls = []
        real_write = os.write

        def fake_write(fd, view):
            if fd != write_fd:
                return real_write(fd, view)
            raw = bytes(view)
            n = min(7, len(raw))
            written.extend(raw[:n])
            calls.append(n)
            return n

        try:
            with mock.patch.object(mic_mod.os, 'write',
                                   side_effect=fake_write):
                b._write_all(write_fd, payload,
                             stop_event=threading.Event(), play=None)
            self.assertEqual(bytes(written), payload)
            self.assertEqual(calls, [7, 7, 7, 5])
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_write_all_detects_playback_exit(self):
        b = MicBridge(source='fake', threshold_db=-80.0)
        read_fd, write_fd = os.pipe()
        play = _FakeProc(rc=7)
        try:
            with self.assertRaises(BrokenPipeError):
                b._write_all(write_fd, b'abc',
                             stop_event=threading.Event(), play=play)
        finally:
            os.close(read_fd)
            os.close(write_fd)


class MicBridgeLifecycleConcurrencyTests(unittest.TestCase):
    def test_stop_during_blocked_start_cancels_and_destroys_sink(self):
        b = MicBridge(source='fake-src', sink_name='test-sink',
                      sink_commands=_FakeSinkCommands())
        entered = threading.Event()
        release = threading.Event()

        def slow_sink(*args, **kwargs):
            entered.set()
            release.wait(2.0)
            return 303

        result = {}

        def run_start():
            try:
                result['value'] = b.start()
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        try:
            with mock.patch.object(mic_mod, 'create_null_sink',
                                   side_effect=slow_sink), \
                    mock.patch.object(mic_mod, 'destroy_pw_node') as destroy, \
                    mock.patch.object(b, '_spawn_playback') as spawn_play:
                thread = threading.Thread(target=run_start, daemon=True)
                thread.start()
                self.assertTrue(entered.wait(1.0))
                # status()/stop() must not be blocked by the in-flight start.
                self.assertFalse(b.status()['active'])
                t0 = time.monotonic()
                b.stop()
                self.assertLess(time.monotonic() - t0, 1.0)
                release.set()
                thread.join(timeout=2.0)
                self.assertFalse(thread.is_alive())
                self.assertNotIn('error', result)
                self.assertIs(result['value'], b)
                destroy.assert_called_once_with(303)
                spawn_play.assert_not_called()
            self.assertFalse(b.status()['active'])
            self.assertIsNone(b._sink_node_id)
        finally:
            release.set()

    def test_stop_during_blocked_ensure_releases_claim_without_blocking(self):
        routing = AudioRouting()
        entered = threading.Event()
        release = threading.Event()

        class BlockingSecondDefault(_FakeSinkCommands):
            def default_sink(self):
                self.default_calls += 1
                if self.default_calls == 1:
                    return self.default
                entered.set()
                release.wait(2.0)
                return self.default

        commands = BlockingSecondDefault(
            default='builtin-sink', sinks=['builtin-sink', 'ds5-mic-dn'])
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      sink_commands=commands, routing=routing)
        results = {}

        def run_start():
            try:
                results['value'] = b.start()
            except BaseException as exc:  # pragma: no cover
                results['error'] = exc

        try:
            with mock.patch.object(mic_mod, 'create_null_sink',
                                   return_value=303), \
                    mock.patch.object(mic_mod, 'destroy_pw_node') as destroy, \
                    mock.patch.object(b, '_spawn_playback') as spawn_play:
                thread = threading.Thread(target=run_start, daemon=True)
                thread.start()
                self.assertTrue(entered.wait(1.0))
                self.assertEqual(routing.active_claim_names(),
                                 ('ds5-mic-dn',))
                t0 = time.monotonic()
                b.stop()
                self.assertLess(time.monotonic() - t0, 1.0)
                self.assertEqual(routing.active_claim_names(), ())
                self.assertEqual(commands.set_calls, [])
                release.set()
                thread.join(timeout=2.0)
                self.assertFalse(thread.is_alive())
                self.assertNotIn('error', results)
                self.assertIs(results['value'], b)
                self.assertIn(mock.call(303), destroy.call_args_list)
                spawn_play.assert_not_called()
            self.assertFalse(b.status()['active'])
        finally:
            release.set()

    def test_stop_timeout_defers_stream_close_to_pump_thread(self):
        b = MicBridge(source='fake-src', sink_name='test-sink',
                      sink_commands=_FakeSinkCommands())
        cap_r, cap_w = os.pipe()
        play_r, play_w = os.pipe()
        cap_file = os.fdopen(cap_r, 'rb', buffering=0)
        play_file = os.fdopen(play_w, 'wb', buffering=0)
        cap = _FakeProc(stdout=cap_file)
        play = _FakeProc(stdin=play_file)
        entered = threading.Event()
        release = threading.Event()
        old_fd = cap_file.fileno()
        real_select = select.select

        def selective_select(r, w, x, timeout):
            if r and r[0] == old_fd:
                entered.set()
                release.wait(2.0)
                return ([], [], [])
            return real_select(r, w, x, timeout)

        try:
            with mock.patch.object(mic_mod, 'create_null_sink',
                                   return_value=101), \
                    mock.patch.object(mic_mod, 'destroy_pw_node') as destroy, \
                    mock.patch.object(b, '_spawn_playback',
                                      return_value=play), \
                    mock.patch.object(b, '_spawn_capture',
                                      return_value=(cap, 'pwcat')), \
                    mock.patch.object(mic_mod.select, 'select',
                                      side_effect=selective_select), \
                    mock.patch.object(mic_mod, 'STOP_JOIN_TIMEOUT', 0.05):
                b.start()
                old_thread = b._thread
                self.assertTrue(entered.wait(1.0))
                b.stop()
                self.assertFalse(b.status()['active'])
                destroy.assert_any_call(101)
                self.assertTrue(old_thread.is_alive())
                # The still-running pump keeps ownership of its raw fds.
                self.assertFalse(cap_file.closed)
                self.assertFalse(play_file.closed)
                release.set()
                old_thread.join(timeout=2.0)
                self.assertFalse(old_thread.is_alive())
                self.assertTrue(cap_file.closed)
                self.assertTrue(play_file.closed)
        finally:
            release.set()
            try:
                os.close(cap_w)
            except OSError:
                pass
            try:
                os.close(play_r)
            except OSError:
                pass
            for stream in (cap_file, play_file):
                try:
                    stream.close()
                except Exception:
                    pass


class MicConcurrencyTests(unittest.TestCase):
    def test_concurrent_parameter_updates_stay_finite(self):
        dn = MicDenoise(strength=0.5, enabled=True, threshold_db=-45.0)
        stop = threading.Event()
        errors = []

        def updater():
            try:
                i = 0
                while not stop.is_set():
                    dn.set_enabled(bool(i % 2))
                    dn.set_strength((i % 10) / 10.0)
                    dn.set_threshold_db(-80.0 if i % 3 == 0 else -45.0)
                    i += 1
                    time.sleep(0.001)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        t = threading.Thread(target=updater, daemon=True)
        t.start()
        rng = np.random.default_rng(4)
        try:
            for _ in range(40):
                x = rng.normal(0.0, 0.2, 480).astype(np.float32)
                y = dn.process(x)
                self.assertEqual(y.shape, x.shape)
                self.assertTrue(np.all(np.isfinite(y)))
                self.assertGreaterEqual(float(np.min(y)), -1.0)
                self.assertLessEqual(float(np.max(y)), 1.0)
                time.sleep(0.001)
        finally:
            stop.set()
            t.join(timeout=1.0)
        self.assertEqual(errors, [])


class MicBridgeRoutingIntegrationTests(unittest.TestCase):
    class _FakeThread:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs

        def start(self):
            pass

        def is_alive(self):
            return True

        def join(self, timeout=None):
            pass

    def test_injected_sink_commands_and_routing_own_claim_lifecycle(self):
        routing = AudioRouting()
        commands = _FakeSinkCommands(
            default='builtin-sink', sinks=['builtin-sink', 'ds5-mic-dn'])
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      sink_commands=commands, routing=routing)

        def create_sink(*args, **kwargs):
            commands.default = 'ds5-mic-dn'
            return 303

        with mock.patch.object(mic_mod, 'create_null_sink',
                               side_effect=create_sink), \
                mock.patch.object(mic_mod, 'destroy_pw_node'), \
                mock.patch.object(b, '_spawn_playback',
                                  return_value=_FakeProc()), \
                mock.patch.object(b, '_spawn_capture',
                                  return_value=(_FakeProc(), 'pwcat')), \
                mock.patch.object(mic_mod.threading, 'Thread',
                                  self._FakeThread):
            b.start()
            self.assertEqual(commands.set_calls, ['builtin-sink'])
            self.assertEqual(routing.active_claim_names(), ('ds5-mic-dn',))
            self.assertEqual(routing.virtual_target('ds5-mic-dn'),
                             'builtin-sink')
            self.assertIsNone(routing.mic_error('ds5-mic-dn'))
            st = b.status()
            self.assertTrue(st['active'])
            self.assertIsNone(st['default_sink_error'])
            b.stop()
            self.assertEqual(routing.active_claim_names(), ())
            self.assertEqual(routing.virtual_target('ds5-mic-dn'),
                             'builtin-sink')
            self.assertEqual(routing.mic_error('ds5-mic-dn'), None)

    def test_ensure_default_sink_delegates_nonblocking_wait_false(self):
        routing = AudioRouting()
        commands = _FakeSinkCommands()
        b = MicBridge(source='fake-src', sink_commands=commands,
                      routing=routing)
        with mock.patch.object(routing, 'ensure_virtual_sink',
                               return_value=True) as ensure:
            self.assertTrue(b.ensure_default_sink(force=True))
        ensure.assert_called_once_with(
            commands, 'ds5-mic-dn', force=True, wait=False)

    def test_status_reports_injected_routing_error_after_stop(self):
        routing = AudioRouting()
        commands = _FakeSinkCommands(
            default='ds5-mic-dn', sinks=['ds5-mic-dn'])
        b = MicBridge(source='fake-src', sink_name='ds5-mic-dn',
                      sink_commands=commands, routing=routing)
        with mock.patch.object(mic_mod, 'create_null_sink',
                               return_value=303), \
                mock.patch.object(mic_mod, 'destroy_pw_node'), \
                mock.patch.object(b, '_spawn_playback',
                                  return_value=_FakeProc()), \
                mock.patch.object(b, '_spawn_capture',
                                  return_value=(_FakeProc(), 'pwcat')), \
                mock.patch.object(mic_mod.threading, 'Thread',
                                  self._FakeThread):
            b.start()
            st = b.status()
            self.assertIn('没有可用的输出设备',
                          st['default_sink_error'] or '')
            self.assertIn('没有可用的输出设备', st['error'] or '')
            b.stop()
        st = b.status()
        self.assertIn('没有可用的输出设备', st['default_sink_error'] or '')
        self.assertEqual(routing.active_claim_names(), ())
        self.assertEqual(routing.mic_error('ds5-mic-dn'),
                         st['default_sink_error'])


if __name__ == '__main__':
    unittest.main()
