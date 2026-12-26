"""Wave 3 Engine integration tests.

Covers P1-07 capture-policy wiring (monitor open/refresh and MicBridge),
P0-04b control ownership integration and P0-01 HapticBus wiring.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import audio_capture  # noqa: E402
from ds5 import control_sink  # noqa: E402
from ds5 import engine as engine_mod  # noqa: E402
from ds5 import hidproto  # noqa: E402
from ds5 import triggers  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine, HOP, ObservedLink  # noqa: E402
from ds5.haptic_bus import HapticBus  # noqa: E402


class _FakeDsp:
    def process(self, left, right):
        return ((left * 0.5).astype(np.float32),
                (right * 0.5).astype(np.float32))


class _FakeOut:
    def __init__(self):
        self.buf = None
        self.sink = 'ds-sink'
        self.closed = 0

    def write_floats(self, frames):
        self.buf = np.array(frames, copy=True)

    def close(self):
        self.closed += 1


class _FakeTap:
    def __init__(self, channels=2, active=True):
        self.channels = channels
        self.active = active
        self.closed = 0
        self.telemetry = None

    def set_telemetry(self, telemetry):
        self.telemetry = telemetry

    def close(self):
        self.active = False
        self.closed += 1


class _LegacyMonitorBackend:
    name = 'pulse'

    def __init__(self, *, default_sink='builtin-sink', channels=2,
                 monitor_cap=True, reason='', open_error=None, tap=None):
        self.default_sink_value = default_sink
        self.sinks = ['builtin-sink', 'ds-sink']
        self.channels = channels
        self.monitor_cap = monitor_cap
        self.reason = reason
        self.open_error = open_error
        self.tap = tap or _FakeTap(channels=channels)
        self.calls = []
        self.capability_calls = []
        self.sink_channels_calls = []

    def capability(self, name):
        self.capability_calls.append(name)
        return types.SimpleNamespace(
            ok=bool(self.monitor_cap), reason=self.reason)

    def open_monitor(self, sink=None):
        self.calls.append(('open_monitor', sink))
        if self.open_error is not None:
            raise self.open_error
        return self.tap

    def default_sink(self):
        self.calls.append(('default_sink',))
        return self.default_sink_value

    def list_sinks(self):
        return list(self.sinks)

    def set_default_sink(self, name):
        return False

    def sink_channels(self, sink):
        self.sink_channels_calls.append(sink)
        return self.channels

    def sink_volume(self, sink):
        return 1.0, False


class _PolicyBackend:
    """Backend exposing the ADR-0017 monitor policy interface."""

    name = 'pipewire'

    def __init__(self, *, monitor_cap=True, reason='', open_error=None,
                 handler=None, default_sink='builtin-sink'):
        self.monitor_cap = monitor_cap
        self.reason = reason
        self.open_error = open_error
        self.handler = handler
        self.default_sink_value = default_sink
        self.cap_calls = []
        self.open_calls = []
        self.sink_channels_calls = []

    def monitor_policy_capability(self, policy='legacy'):
        self.cap_calls.append(policy)
        return types.SimpleNamespace(
            ok=bool(self.monitor_cap), reason=self.reason)

    def open_monitor_policy(self, sink=None, *, policy='legacy', tuning=None,
                            default_sink=''):
        self.open_calls.append({
            'sink': sink, 'policy': policy, 'tuning': tuning,
            'default_sink': default_sink,
        })
        if self.open_error is not None:
            raise self.open_error
        if self.handler is not None:
            return self.handler(sink, policy, tuning, default_sink)
        return _FakeTap(2)

    def default_sink(self):
        return self.default_sink_value

    def list_sinks(self):
        return [self.default_sink_value, 'ds-sink']

    def set_default_sink(self, name):
        return False

    def sink_channels(self, sink):
        self.sink_channels_calls.append(sink)
        return 2


class _FakePwMonitorTap:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = dict(kwargs)
        self.source = kwargs.get('source')
        self.channels = kwargs.get('channels', 2)
        self.pure_pipewire = bool(kwargs.get('pure_pipewire', False))
        self.active = False
        self.closed = 0
        self.telemetry = None
        self.started = 0
        type(self).instances.append(self)

    def start(self):
        self.started += 1
        self.active = True
        return self

    def close(self):
        self.active = False
        self.closed += 1

    def set_telemetry(self, telemetry):
        self.telemetry = telemetry


class _FakeMic:
    def __init__(self, **kwargs):
        self.kwargs = dict(kwargs)
        self.denoise = None
        self.started = 0
        self.stopped = 0
        self.active = True

    def set_strength(self, value):
        pass

    def set_denoise_enabled(self, value):
        pass

    def set_threshold_db(self, value):
        pass

    def set_rnnoise_enabled(self, value):
        pass

    def start(self):
        self.started += 1
        return self

    def stop(self):
        self.stopped += 1

    def status(self):
        return {'active': bool(self.active), 'error': None}


class _RawLink:
    def __init__(self, dev, *, return_value=True):
        self.dev = dev
        self.stop = threading.Event()
        self.error = None
        self._closed = False
        self.closed = 0
        self.sent = []
        self.writes = []
        self.return_value = return_value

    def send_output(self, **fields):
        self.sent.append(dict(fields))
        return self.return_value

    def write(self, data):
        self.writes.append(bytes(data))
        return True

    def get_feature(self, report_id, size=64):
        raise OSError('no feature')

    def close(self):
        self.closed += 1
        self._closed = True
        self.stop.set()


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


class _Wave3TestCase(unittest.TestCase):
    def _config(self, values=None):
        tmp = tempfile.NamedTemporaryFile(
            'w', suffix='.json', delete=False)
        try:
            json.dump(values or {}, tmp)
            tmp.close()
            return Config(tmp.name)
        finally:
            os.unlink(tmp.name)

    def _engine(self, values=None, *, running=False):
        eng = Engine(self._config(values), manage_bridge=False)
        eng._engine = _FakeDsp()
        if running:
            eng.running.set()
        return eng

    def _dev(self, *, virtual=False):
        return types.SimpleNamespace(
            path='/dev/hidraw0', bus='usb', virtual=virtual)

    def _card(self, *, virtual=True):
        return {
            'id': 'Controller',
            'index': 4,
            'device_path': ('/sys/devices/vhci/card4' if virtual
                            else '/sys/devices/pci0000:00/card4'),
        }


class MonitorPolicyEngineTests(_Wave3TestCase):
    def test_legacy_backend_old_path_unchanged(self):
        eng = self._engine(running=True)
        eng._out = _FakeOut()
        eng._sink = 'ds-sink'
        tap = _FakeTap(channels=4)
        backend = _LegacyMonitorBackend(channels=4, tap=tap)
        eng._backend = backend
        self.assertTrue(eng._monitor_session.ensure(force=True))
        self.assertEqual(backend.capability_calls, ['monitor'])
        self.assertEqual(backend.calls[0], ('open_monitor', 'ds-sink'))
        self.assertIs(eng._monitor_session.tap_snapshot(), tap)
        self.assertIs(tap.telemetry, eng._telemetry)
        snap = eng._monitor_session.status()
        self.assertEqual(snap.mode, 'legacy')
        self.assertEqual(snap.channels, 4)
        self.assertEqual(snap.captured_default, 'builtin-sink')
        self.assertEqual(snap.target, 'builtin-sink')
        self.assertTrue(eng.status['monitor'])
        self.assertIsNone(eng.status['monitor_error'])
        self.assertEqual(backend.sink_channels_calls, [])

        # Legacy refresh uses routing snapshot + backend.sink_channels +
        # resolve_monitor_plan and does not touch the new policy interface.
        backend.default_sink_value = 'dualsense-sink'
        backend.sinks.append('dualsense-sink')
        backend.channels = 4
        eng._monitor_session.refresh()
        self.assertIn('dualsense-sink', backend.sink_channels_calls)
        self.assertTrue(eng.status['monitor'])
        self.assertEqual(
            eng._monitor_session.status().captured_default,
            'dualsense-sink')

    def test_legacy_backend_without_policy_methods_ignores_nonlegacy_config(
            self):
        eng = self._engine({
            'audio_capture_backend': 'pipewire',
            'audio_capture_sink': 'configured',
        }, running=True)
        eng._out = _FakeOut()
        eng._sink = 'ds-sink'
        tap = _FakeTap(channels=2)
        backend = _LegacyMonitorBackend(tap=tap)
        eng._backend = backend
        self.assertTrue(eng._monitor_session.ensure(force=True))
        self.assertEqual(backend.capability_calls, ['monitor'])
        self.assertIn(('open_monitor', 'ds-sink'), backend.calls)
        self.assertIs(eng._monitor_session.tap_snapshot(), tap)

    def test_pure_pipewire_policy_4ch_dualsense_success(self):
        _FakePwMonitorTap.instances = []
        target = 'alsa_output.usb-DualSense-00.analog-stereo'
        eng = self._engine({
            'audio_capture_backend': 'pipewire',
        }, running=True)
        eng._out = _FakeOut()
        eng._sink = target
        backend = _PolicyBackend(
            handler=lambda sink, policy, tuning, default_sink:
            audio_capture.open_pure_pipewire_monitor(None, sink, tuning))
        eng._backend = backend
        layout = audio.PwSinkLayout(
            node_name=target, channels=4,
            channel_map='[ FL, FR, RL, RR ]', source='pw-dump')
        with mock.patch('ds5.audio.pw_default_sink', return_value='pw-default'), \
                mock.patch('ds5.audio.pw_sink_layout', return_value=layout) as lay, \
                mock.patch('ds5.audio.MonitorTap', _FakePwMonitorTap):
            self.assertTrue(eng._monitor_session.ensure(force=True))
        self.assertEqual(backend.cap_calls, ['pipewire'])
        self.assertEqual(len(backend.open_calls), 1)
        call = backend.open_calls[0]
        self.assertEqual(call['policy'], 'pipewire')
        self.assertEqual(call['default_sink'], '')
        self.assertEqual(call['sink'], target)
        lay.assert_called_with(target)
        tap = eng._monitor_session.tap_snapshot()
        self.assertIsInstance(tap, _FakePwMonitorTap)
        self.assertEqual(tap.source, target)
        self.assertEqual(tap.channels, 4)
        self.assertEqual(tap.kwargs['channel_map'], 'FL,FR,RL,RR')
        self.assertTrue(tap.pure_pipewire)
        self.assertEqual(tap.capture_mode, 'pipewire')
        self.assertEqual(tap.target, target)
        snap = eng._monitor_session.status()
        self.assertEqual(snap.mode, 'pipewire')
        self.assertEqual(snap.target, target)
        self.assertEqual(snap.captured_default, '')
        self.assertEqual(snap.channels, 4)
        self.assertTrue(eng.status['monitor'])
        self.assertIsNone(eng.status['monitor_error'])
        self.assertIs(tap.telemetry, eng._telemetry)

    def test_pure_pipewire_non_dualsense_2ch_success(self):
        _FakePwMonitorTap.instances = []
        target = 'builtin-sink'
        eng = self._engine({
            'audio_capture_backend': 'pipewire',
        }, running=True)
        eng._out = _FakeOut()
        eng._sink = target
        backend = _PolicyBackend(
            handler=lambda sink, policy, tuning, default_sink:
            audio_capture.open_pure_pipewire_monitor(None, sink, tuning))
        eng._backend = backend
        layout = audio.PwSinkLayout(
            node_name=target, channels=2,
            channel_map='[ FL, FR ]', source='pw-dump')
        with mock.patch('ds5.audio.pw_default_sink', return_value='pw-default'), \
                mock.patch('ds5.audio.pw_sink_layout', return_value=layout), \
                mock.patch('ds5.audio.MonitorTap', _FakePwMonitorTap):
            self.assertTrue(eng._monitor_session.ensure(force=True))
        tap = eng._monitor_session.tap_snapshot()
        self.assertEqual(tap.source, target)
        self.assertEqual(tap.channels, 2)
        self.assertEqual(tap.capture_mode, 'pipewire')
        self.assertEqual(tap.target, target)
        snap = eng._monitor_session.status()
        self.assertEqual(snap.target, target)
        self.assertEqual(snap.channels, 2)

    def test_pure_pipewire_rejects_dualsense_unknown_or_2ch_layout(self):
        target = 'alsa_output.usb-DualSense-00.analog-stereo'
        for channels in (None, 2):
            with self.subTest(channels=channels):
                _FakePwMonitorTap.instances = []
                eng = self._engine({
                    'audio_capture_backend': 'pipewire',
                }, running=True)
                eng._out = _FakeOut()
                eng._sink = target
                backend = _PolicyBackend(
                    handler=lambda sink, policy, tuning, default_sink:
                    audio_capture.open_pure_pipewire_monitor(
                        None, sink, tuning))
                eng._backend = backend
                layout = audio.PwSinkLayout(
                    node_name=target, channels=channels,
                    channel_map=None, source='pw-dump')
                with mock.patch('ds5.audio.pw_default_sink',
                                return_value='pw-default'), \
                        mock.patch('ds5.audio.pw_sink_layout',
                                   return_value=layout), \
                        mock.patch('ds5.audio.MonitorTap',
                                   _FakePwMonitorTap):
                    self.assertFalse(
                        eng._monitor_session.ensure(force=True))
                self.assertIsNone(eng._monitor_session.tap_snapshot())
                self.assertFalse(eng.status['monitor'])
                self.assertIn('4 声道', eng.status['monitor_error'])
                snap = eng._monitor_session.status()
                self.assertGreater(snap.retry_at, 0.0)
                self.assertEqual(snap.channels, 2)
                self.assertEqual(snap.target, '')
                self.assertEqual(_FakePwMonitorTap.instances, [])

    def test_pipewire_capture_sink_and_engine_sink_priority(self):
        eng = self._engine({
            'audio_capture_backend': 'pipewire',
            'audio_capture_sink': 'capture-node',
        }, running=True)
        eng._out = _FakeOut()
        eng._sink = 'engine-sink'
        backend = _PolicyBackend(
            handler=lambda sink, policy, tuning, default_sink:
            audio_capture.open_pure_pipewire_monitor(None, sink, tuning))
        eng._backend = backend
        seen = []

        def layout_for(name):
            seen.append(name)
            return audio.PwSinkLayout(
                node_name=name, channels=2, channel_map=None,
                source='pw-dump')

        with mock.patch('ds5.audio.pw_default_sink', return_value='pw-default'), \
                mock.patch('ds5.audio.pw_sink_layout', side_effect=layout_for), \
                mock.patch('ds5.audio.MonitorTap', _FakePwMonitorTap):
            self.assertTrue(eng._monitor_session.ensure(force=True))
        self.assertEqual(seen, ['capture-node'])
        self.assertEqual(
            eng._monitor_session.status().target, 'capture-node')

        # Empty capture_sink falls back to Engine._sink, then pw default.
        eng2 = self._engine({'audio_capture_backend': 'pipewire'},
                            running=True)
        eng2._out = _FakeOut()
        eng2._sink = 'engine-sink'
        backend2 = _PolicyBackend(
            handler=lambda sink, policy, tuning, default_sink:
            audio_capture.open_pure_pipewire_monitor(None, sink, tuning))
        eng2._backend = backend2
        with mock.patch('ds5.audio.pw_default_sink', return_value='pw-default'), \
                mock.patch('ds5.audio.pw_sink_layout', side_effect=layout_for), \
                mock.patch('ds5.audio.MonitorTap', _FakePwMonitorTap):
            self.assertTrue(eng2._monitor_session.ensure(force=True))
        self.assertEqual(
            eng2._monitor_session.status().target, 'engine-sink')

        eng3 = self._engine({'audio_capture_backend': 'pipewire'},
                            running=True)
        eng3._out = _FakeOut()
        eng3._sink = None
        backend3 = _PolicyBackend(
            handler=lambda sink, policy, tuning, default_sink:
            audio_capture.open_pure_pipewire_monitor(None, sink, tuning))
        eng3._backend = backend3
        with mock.patch('ds5.audio.pw_default_sink', return_value='pw-default'), \
                mock.patch('ds5.audio.pw_sink_layout', side_effect=layout_for), \
                mock.patch('ds5.audio.MonitorTap', _FakePwMonitorTap):
            self.assertTrue(eng3._monitor_session.ensure(force=True))
        self.assertEqual(
            eng3._monitor_session.status().target, 'pw-default')

    def test_refresh_pipewire_does_not_reopen_repeatedly_without_pulse_default(
            self):
        _FakePwMonitorTap.instances = []
        target = 'builtin-sink'
        eng = self._engine({'audio_capture_backend': 'pipewire'},
                           running=True)
        eng._out = _FakeOut()
        eng._sink = target
        backend = _PolicyBackend(
            handler=lambda sink, policy, tuning, default_sink:
            audio_capture.open_pure_pipewire_monitor(None, sink, tuning))
        # Simulate PipeWireBackend.default_sink() returning None.
        backend.default_sink = lambda: None
        eng._backend = backend
        layout = audio.PwSinkLayout(
            node_name=target, channels=2, channel_map=None,
            source='pw-dump')
        with mock.patch('ds5.audio.pw_default_sink', return_value='pw-default'), \
                mock.patch('ds5.audio.pw_sink_layout', return_value=layout), \
                mock.patch('ds5.audio.MonitorTap', _FakePwMonitorTap):
            self.assertTrue(eng._monitor_session.ensure(force=True))
            for _ in range(3):
                eng._monitor_session.refresh()
        self.assertEqual(len(backend.open_calls), 1)
        self.assertEqual(len(_FakePwMonitorTap.instances), 1)
        snap = eng._monitor_session.status()
        self.assertEqual(snap.target, target)
        self.assertEqual(snap.channels, 2)

    def test_refresh_pipewire_multichannel_non_dualsense_uses_plan_channels(
            self):
        _FakePwMonitorTap.instances = []
        target = 'surround-sink'
        eng = self._engine({'audio_capture_backend': 'pipewire'},
                           running=True)
        eng._out = _FakeOut()
        eng._sink = target
        backend = _PolicyBackend(
            handler=lambda sink, policy, tuning, default_sink:
            audio_capture.open_pure_pipewire_monitor(None, sink, tuning))
        backend.default_sink = lambda: None
        eng._backend = backend
        layout = audio.PwSinkLayout(
            node_name=target, channels=6, channel_map=None,
            source='pw-dump')
        with mock.patch('ds5.audio.pw_default_sink', return_value='pw-default'), \
                mock.patch('ds5.audio.pw_sink_layout', return_value=layout), \
                mock.patch('ds5.audio.MonitorTap', _FakePwMonitorTap):
            self.assertTrue(eng._monitor_session.ensure(force=True))
            self.assertEqual(
                eng._monitor_session.status().channels, 2)
            for _ in range(3):
                eng._monitor_session.refresh()
        self.assertEqual(len(backend.open_calls), 1)
        self.assertEqual(len(_FakePwMonitorTap.instances), 1)

    def test_auto_fallback_saves_actual_pipewire_mode_and_refreshes(self):
        _FakePwMonitorTap.instances = []
        target = 'pw-fallback-node'
        seen_routing = []

        def auto_handler(sink, policy, tuning, default_sink):
            seen_routing.append((policy, default_sink))
            # Emulate the one-time pulse failure then pure PipeWire fallback.
            tap = _FakePwMonitorTap(
                source=target, channels=2, backend='pwcat',
                fallback=False, pure_pipewire=True)
            tap.start()
            tap.capture_mode = 'pipewire'
            tap.target = target
            return tap

        eng = self._engine({'audio_capture_backend': 'auto'},
                           running=True)
        eng._out = _FakeOut()
        eng._sink = None
        backend = _PolicyBackend(handler=auto_handler)
        eng._backend = backend
        layout = audio.PwSinkLayout(
            node_name=target, channels=2, channel_map=None,
            source='pw-dump')
        with mock.patch.object(
                eng, '_observe_default_snapshot',
                return_value=types.SimpleNamespace(
                    default_sink='routing-default')), \
                mock.patch('ds5.audio.pw_default_sink',
                           return_value=target), \
                mock.patch('ds5.audio.pw_sink_layout',
                           return_value=layout):
            self.assertTrue(eng._monitor_session.ensure(force=True))
            self.assertEqual(seen_routing[-1],
                             ('auto', 'routing-default'))
            snap = eng._monitor_session.status()
            self.assertEqual(snap.mode, 'pipewire')
            self.assertEqual(snap.target, target)
            self.assertEqual(snap.channels, 2)
            # Refresh uses the actual saved mode and does not reopen.
            for _ in range(3):
                eng._monitor_session.refresh()
        self.assertEqual(len(backend.open_calls), 1)
        snap = eng._monitor_session.status()
        self.assertEqual(snap.mode, 'pipewire')
        self.assertEqual(snap.target, target)

    def test_pulse_refresh_uses_pulse_plan_not_backend_sink_channels(self):
        _FakePwMonitorTap.instances = []
        target = 'alsa_output.usb-DualSense-00.analog-stereo'
        eng = self._engine({
            'audio_capture_backend': 'pulse',
        }, running=True)
        eng._out = _FakeOut()
        eng._sink = target
        backend = _PolicyBackend()

        def handler(sink, policy, tuning, default_sink):
            tap = _FakeTap(channels=4)
            tap.capture_mode = 'pulse'
            tap.target = target
            return tap

        backend.handler = handler
        eng._backend = backend
        with mock.patch.object(
                eng, '_observe_default_snapshot',
                return_value=types.SimpleNamespace(
                    default_sink='routing-default')), \
                mock.patch('ds5.audio.pulse_sink_channels',
                           return_value=4) as channels_fn:
            self.assertTrue(eng._monitor_session.ensure(force=True))
            self.assertEqual(backend.open_calls[0]['default_sink'],
                             'routing-default')
            snap = eng._monitor_session.status()
            self.assertEqual(snap.mode, 'pulse')
            self.assertEqual(snap.target, target)
            self.assertEqual(snap.channels, 4)
            channels_fn.reset_mock()
            for _ in range(3):
                eng._monitor_session.refresh()
            self.assertEqual(backend.sink_channels_calls, [])
            self.assertGreaterEqual(channels_fn.call_count, 3)
        self.assertEqual(len(backend.open_calls), 1)

    def test_monitor_capability_unavailable_keeps_old_error_semantics(self):
        eng = self._engine({'audio_capture_backend': 'pipewire'},
                           running=True)
        eng._out = _FakeOut()
        backend = _PolicyBackend(monitor_cap=False, reason='pw unavailable')
        eng._backend = backend
        self.assertFalse(eng._monitor_session.ensure(force=True))
        self.assertEqual(backend.cap_calls, ['pipewire'])
        self.assertFalse(eng.status['monitor'])
        self.assertEqual(eng.status['monitor_error'], 'pw unavailable')
        snap = eng._monitor_session.status()
        self.assertGreater(snap.retry_at, 0.0)
        self.assertEqual(snap.channels, 2)
        self.assertEqual(backend.open_calls, [])


class MicPolicyEngineTests(_Wave3TestCase):
    def _setup_mic_engine(self, values):
        eng = self._engine(values, running=True)
        eng._card = {'id': 'Controller', 'index': 4}
        eng.link = types.SimpleNamespace(
            stop=threading.Event(),
            dev=types.SimpleNamespace(virtual=False))
        backend = types.SimpleNamespace(
            name='pulse',
            capability=lambda name: types.SimpleNamespace(ok=True, reason=''),
            find_source=mock.Mock(side_effect=AssertionError('must not use')))
        eng._backend = backend
        created = []

        def factory(**kwargs):
            mic = _FakeMic(**kwargs)
            created.append(mic)
            return mic

        return eng, backend, created, factory

    def test_legacy_mic_construction_unchanged(self):
        eng, backend, created, factory = self._setup_mic_engine(
            {'mic_denoise': False, 'mic_rnnoise': False})
        backend.find_source = mock.Mock(return_value='legacy-src')
        with mock.patch('ds5.mic.MicBridge', side_effect=factory):
            eng._sync_mic()
        self.assertEqual(len(created), 1)
        kwargs = created[0].kwargs
        self.assertEqual(kwargs['source'], 'legacy-src')
        backend.find_source.assert_called_once_with(eng._card)
        self.assertEqual(set(kwargs), {
            'source', 'strength', 'threshold_db', 'rnnoise', 'backend',
            'routing'})

    def test_pulse_policy_uses_only_pulse_source_and_kwargs(self):
        eng, backend, created, factory = self._setup_mic_engine({
            'mic_denoise': False,
            'mic_rnnoise': False,
            'audio_capture_backend': 'pulse',
        })
        with mock.patch('ds5.audio.find_pulse_source_for_card',
                        return_value='pulse-src') as pulse_fn, \
                mock.patch('ds5.audio.find_source_for_card',
                           side_effect=AssertionError('must not use pw')) as pw_fn, \
                mock.patch('ds5.mic.MicBridge', side_effect=factory):
            eng._sync_mic()
        pulse_fn.assert_called_once_with(eng._card)
        pw_fn.assert_not_called()
        backend.find_source.assert_not_called()
        self.assertEqual(len(created), 1)
        kwargs = created[0].kwargs
        self.assertEqual(kwargs['source'], 'pulse-src')
        self.assertEqual(kwargs['capture_policy'], 'pulse')
        self.assertEqual(kwargs['capture_backend'], 'parec')
        self.assertNotIn('source_pipewire', kwargs)

    def test_pipewire_policy_uses_pw_source_and_bypasses_pulse_guard(self):
        eng, backend, created, factory = self._setup_mic_engine({
            'mic_denoise': False,
            'mic_rnnoise': False,
            'audio_capture_backend': 'pipewire',
        })
        backend.name = 'pulse'
        with mock.patch('ds5.audio.find_source_for_card',
                        return_value='pw-src') as pw_fn, \
                mock.patch('ds5.audio.find_pulse_source_for_card',
                           side_effect=AssertionError('must not use pulse')), \
                mock.patch('ds5.mic.MicBridge', side_effect=factory):
            eng._sync_mic()
        pw_fn.assert_called_once_with(eng._card)
        backend.find_source.assert_not_called()
        self.assertEqual(len(created), 1)
        kwargs = created[0].kwargs
        self.assertEqual(kwargs['source'], 'pw-src')
        self.assertEqual(kwargs['capture_policy'], 'pipewire')
        self.assertEqual(kwargs['capture_backend'], 'pwcat')

    def test_auto_policy_resolves_both_sources_and_passes_fallback(self):
        eng, backend, created, factory = self._setup_mic_engine({
            'mic_denoise': False,
            'mic_rnnoise': False,
            'audio_capture_backend': 'auto',
        })
        with mock.patch('ds5.audio.find_pulse_source_for_card',
                        return_value='pulse-src'), \
                mock.patch('ds5.audio.find_source_for_card',
                           return_value='pw-src'), \
                mock.patch('ds5.mic.MicBridge', side_effect=factory):
            eng._sync_mic()
        self.assertEqual(len(created), 1)
        kwargs = created[0].kwargs
        self.assertEqual(kwargs['source'], 'pulse-src')
        self.assertEqual(kwargs['source_pipewire'], 'pw-src')
        self.assertEqual(kwargs['capture_policy'], 'auto')
        self.assertEqual(kwargs['capture_backend'], 'auto')

        # No Pulse source: PipeWire source is still passed as primary.
        eng2, _backend2, created2, factory2 = self._setup_mic_engine({
            'mic_denoise': False,
            'mic_rnnoise': False,
            'audio_capture_backend': 'auto',
        })
        with mock.patch('ds5.audio.find_pulse_source_for_card',
                        return_value=None), \
                mock.patch('ds5.audio.find_source_for_card',
                           return_value='pw-only'), \
                mock.patch('ds5.mic.MicBridge', side_effect=factory2):
            eng2._sync_mic()
        kwargs2 = created2[0].kwargs
        self.assertEqual(kwargs2['source'], 'pw-only')
        self.assertEqual(kwargs2['source_pipewire'], 'pw-only')

    def test_missing_source_keeps_old_error_text(self):
        cases = (
            ('pulse',
             mock.patch('ds5.audio.find_pulse_source_for_card',
                        return_value=None)),
            ('pipewire',
             mock.patch('ds5.audio.find_source_for_card',
                        return_value=None)),
        )
        for policy, patcher in cases:
            with self.subTest(policy=policy):
                eng, backend, created, factory = self._setup_mic_engine({
                    'mic_denoise': False,
                    'audio_capture_backend': policy,
                })
                with patcher, \
                        mock.patch('ds5.mic.MicBridge',
                                   side_effect=factory):
                    eng._sync_mic()
                self.assertEqual(created, [])
                self.assertFalse(eng.status['mic'])
                self.assertIn('手柄麦克风源未就绪',
                              eng.status['mic_error'] or '')
                self.assertGreater(eng._mic_retry_at, 0.0)

        eng, backend, created, factory = self._setup_mic_engine({
            'mic_denoise': False,
            'audio_capture_backend': 'auto',
        })
        with mock.patch('ds5.audio.find_pulse_source_for_card',
                        return_value=None), \
                mock.patch('ds5.audio.find_source_for_card',
                           return_value=None), \
                mock.patch('ds5.mic.MicBridge', side_effect=factory):
            eng._sync_mic()
        self.assertEqual(created, [])
        self.assertIn('手柄麦克风源未就绪', eng.status['mic_error'] or '')

    def test_nonlegacy_preserves_capture_latency_and_process_kwargs(self):
        eng, backend, created, factory = self._setup_mic_engine({
            'mic_denoise': False,
            'mic_rnnoise': False,
            'audio_capture_backend': 'pulse',
            'audio_capture_latency_ms': 40,
            'audio_capture_process_time_ms': 15,
        })
        with mock.patch('ds5.audio.find_pulse_source_for_card',
                        return_value='pulse-src'), \
                mock.patch('ds5.mic.MicBridge', side_effect=factory):
            eng._sync_mic()
        kwargs = created[0].kwargs
        self.assertEqual(kwargs['capture_latency_ms'], 40)
        self.assertEqual(kwargs['capture_process_time_ms'], 15)
        self.assertEqual(kwargs['capture_policy'], 'pulse')
        self.assertEqual(kwargs['capture_backend'], 'parec')


class ControlOwnershipEngineTests(_Wave3TestCase):
    def _default_control(self):
        return {
            'mode': 'off',
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        }

    def test_default_off_speaker_and_close_keep_legacy_paths(self):
        eng = self._engine()
        raw = _RawLink(self._dev(virtual=True))
        eng.link = raw
        fields = eng._speaker_fields()
        eng._apply_speaker()
        self.assertEqual(len(raw.sent), 1)
        self.assertEqual(raw.sent[0], fields)
        self.assertEqual(eng._control_session.speaker_sig,
                         tuple(sorted(fields.items())))
        eng._apply_speaker()
        self.assertEqual(len(raw.sent), 1)
        self.assertIsNone(eng._control_session.usb_coordinator)
        self.assertEqual(eng.control_status(), self._default_control())

        eng._close_link(raw)
        self.assertEqual(len(raw.sent), 2)
        off = bytes(triggers.effect_off())
        self.assertEqual(raw.sent[1]['right_effect'], off)
        self.assertEqual(raw.sent[1]['left_effect'], off)
        self.assertEqual(raw.closed, 1)
        self.assertIsNone(eng.link)
        self.assertIsNone(eng._control_session.usb_coordinator)

    def _run_through_link(self, eng, dev, raw, setup):
        recorded = {}

        def setup_pipeline(dev_arg):
            setup(dev_arg, recorded)
            eng.running.clear()

        eng._pick_device = lambda timeout: dev
        eng._collect_device_snapshots = lambda dev_arg, link: None
        eng._setup_pipeline = setup_pipeline
        eng._teardown_pipeline = lambda: None
        eng.running.set()
        with mock.patch.object(engine_mod, 'PadLink', return_value=raw), \
                mock.patch.object(engine_mod.time, 'sleep'):
            eng._run()
        return recorded

    def test_enforce_usb_creates_coordinator_writes_speaker_and_releases(self):
        eng = self._engine({'control_arbiter_mode': 'enforce'})
        dev = self._dev(virtual=False)
        raw = _RawLink(dev)
        seen = {}

        def setup(dev_arg, recorded):
            coordinator = eng._control_session.usb_coordinator
            recorded['coordinator'] = coordinator
            recorded['claim_before'] = eng._control_session.speaker_claim
            self.assertIsInstance(coordinator,
                                  control_sink.ControlCoordinator)
            self.assertIs(type(coordinator.sink),
                          control_sink.HidrawControlSink)
            eng._apply_speaker()
            eng._apply_speaker()
            recorded['claims_after_write'] = coordinator.snapshot()['claims']

        seen = self._run_through_link(eng, dev, raw, setup)
        coordinator = seen['coordinator']
        self.assertIsNotNone(coordinator)
        self.assertEqual(len(raw.sent), 1)
        fields = raw.sent[0]
        self.assertEqual(fields['headphone_volume'], 89)
        self.assertEqual(fields['speaker_volume'], 70)
        self.assertEqual(fields['audio_control'], 3 << 4)
        self.assertEqual(fields['audio_control2'], 6)
        self.assertNotIn('left_effect', fields)
        self.assertNotIn('right_effect', fields)
        self.assertEqual(len(seen['claims_after_write']), 1)
        self.assertEqual(seen['claims_after_write'][0]['fields'],
                         sorted([
                             'headphone_volume', 'speaker_volume',
                             'audio_control', 'audio_control2']))
        # close released all claims and did not send legacy trigger-off.
        self.assertTrue(all(
            'left_effect' not in f and 'right_effect' not in f
            for f in raw.sent))
        self.assertEqual(coordinator.snapshot()['claims'], [])
        self.assertIsNone(eng._control_session.usb_coordinator)
        self.assertIsNone(eng._control_session.speaker_claim)
        self.assertEqual(raw.closed, 1)
        self.assertIsNone(eng.status['control_error'])

    def test_enforce_virtual_uses_bridge_coordinator_for_speaker_claim(self):
        eng = self._engine({'control_arbiter_mode': 'enforce'})
        raw = _RawLink(self._dev(virtual=True))
        eng.link = raw
        sink = control_sink.MemoryControlSink()
        coordinator = control_sink.ControlCoordinator(sink, mode='enforce')
        eng._bridge = types.SimpleNamespace(
            control_coordinator=coordinator, control_snapshot=None)
        eng._apply_speaker()
        snapshot = coordinator.snapshot()
        self.assertEqual(len(snapshot['claims']), 1)
        self.assertEqual(snapshot['claims'][0]['fields'], sorted([
            'headphone_volume', 'speaker_volume',
            'audio_control', 'audio_control2']))
        self.assertEqual(len(sink.writes), 1)
        values = sink.writes[0]['values']
        self.assertEqual(values, {
            'headphone_volume': 89,
            'speaker_volume': 70,
            'audio_control': 3 << 4,
            'audio_control2': 6,
        })
        self.assertEqual(sink.writes[0]['valid_flags'],
                         {'valid_flag0': 0xB0, 'valid_flag1': 0x80,
                          'valid_flag2': 0})
        self.assertEqual(raw.sent, [])
        eng._apply_speaker()
        self.assertEqual(len(sink.writes), 1)
        eng.config.data['speaker_volume'] = 40
        eng._apply_speaker()
        self.assertEqual(len(sink.writes), 2)
        self.assertEqual(sink.writes[1]['values']['speaker_volume'], 40)

    def test_enforce_speaker_no_coordinator_does_not_fallback(self):
        eng = self._engine({'control_arbiter_mode': 'enforce'})
        raw = _RawLink(self._dev(virtual=False))
        eng.link = raw
        eng._apply_speaker()
        self.assertEqual(raw.sent, [])
        self.assertIsNone(eng._control_session.speaker_sig)

    def test_enforce_speaker_write_failure_cleans_claim_without_fallback(self):
        eng = self._engine({'control_arbiter_mode': 'enforce'})
        raw = _RawLink(self._dev(virtual=True))
        eng.link = raw
        sink = control_sink.MemoryControlSink()
        sink.fail_next_write(1)
        coordinator = control_sink.ControlCoordinator(sink, mode='enforce')
        eng._bridge = types.SimpleNamespace(
            control_coordinator=coordinator, control_snapshot=None)
        eng._apply_speaker()
        self.assertEqual(raw.sent, [])
        self.assertEqual(len(sink.writes), 0)
        self.assertIsNone(eng._control_session.speaker_claim)
        self.assertIsNone(eng._control_session.speaker_sig)
        self.assertEqual(coordinator.snapshot()['claims'], [])
        # Next tick retries cleanly and succeeds.
        eng._apply_speaker()
        self.assertEqual(len(sink.writes), 1)
        self.assertIsNotNone(eng._control_session.speaker_sig)
        self.assertEqual(raw.sent, [])

    def test_enforce_close_without_claims_does_not_write_or_trigger_off(self):
        eng = self._engine({'control_arbiter_mode': 'enforce'})
        raw = _RawLink(self._dev(virtual=False))
        eng.link = raw
        sink = control_sink.MemoryControlSink()
        coordinator = control_sink.ControlCoordinator(sink, mode='enforce')
        eng._control_session.install_usb_coordinator(coordinator)
        eng._close_link(raw)
        self.assertEqual(raw.sent, [])
        self.assertEqual(sink.writes, [])
        self.assertEqual(raw.closed, 1)
        self.assertIsNone(eng._control_session.usb_coordinator)
        self.assertIsNone(eng.status['control_error'])

    def test_enforce_close_release_failure_is_recorded_without_raising(self):
        eng = self._engine({'control_arbiter_mode': 'enforce'})
        raw = _RawLink(self._dev(virtual=False))
        eng.link = raw
        sink = control_sink.MemoryControlSink(fail_releases=99)
        coordinator = control_sink.ControlCoordinator(sink, mode='enforce')
        claim = coordinator.claim(control_sink.SPEAKER_VOLUME)
        eng._control_session.install_usb_coordinator(coordinator)
        self.assertTrue(claim.fields == frozenset({'speaker_volume'}))
        eng._close_link(raw)
        self.assertEqual(raw.closed, 1)
        self.assertEqual(raw.sent, [])
        self.assertIsNone(eng._control_session.usb_coordinator)
        self.assertIn('release failed',
                      eng.status['control_error'] or '')

    def test_observe_virtual_wrapper_forwards_exact_fields_and_notes_bridge(
            self):
        eng = self._engine({'control_arbiter_mode': 'observe'})
        raw = _RawLink(self._dev(virtual=True))
        bridge = types.SimpleNamespace()
        notes = []

        def note(fields=None, values=None, valid_flags=None):
            notes.append((list(fields), dict(values), dict(valid_flags)))

        bridge.note_app_control_write = note
        eng._bridge = bridge
        wrapper = ObservedLink(raw, eng)
        fields = eng._speaker_fields()
        result = wrapper.send_output(**fields)
        self.assertIs(result, True)
        self.assertEqual(raw.sent, [fields])
        self.assertEqual(len(notes), 1)
        note_fields, note_values, note_flags = notes[0]
        self.assertEqual(note_fields, sorted([
            'headphone_volume', 'speaker_volume',
            'audio_control', 'audio_control2']))
        self.assertEqual(note_values, {
            'headphone_volume': 89,
            'speaker_volume': 70,
            'audio_control': 3 << 4,
            'audio_control2': 6,
        })
        self.assertEqual(note_flags, {
            'valid_flag0': 0xB0, 'valid_flag1': 0x80, 'valid_flag2': 0})

        # Exact output bytes are unchanged relative to the raw link.
        expected = bytes(hidproto.usb_output(**fields))
        raw2 = _RawLink(self._dev(virtual=True))
        raw2.return_value = expected
        wrapper2 = ObservedLink(raw2, eng)
        self.assertEqual(wrapper2.send_output(**fields), expected)
        self.assertEqual(raw2.sent, [fields])
        notes_after_sends = len(notes)

        # write() forwards bytes untouched and never counts as app intent.
        data = b'\x02\x00\x01\x02\x03'
        self.assertTrue(wrapper.write(data))
        self.assertEqual(raw.writes, [data])
        self.assertEqual(len(notes), notes_after_sends)

    def test_observe_usb_records_local_intent_without_bridge_note(self):
        eng = self._engine({'control_arbiter_mode': 'observe'})
        raw = _RawLink(self._dev(virtual=False))
        bridge = types.SimpleNamespace(
            note_app_control_write=mock.Mock(
                side_effect=AssertionError('must not note bridge')))
        eng._bridge = bridge
        wrapper = ObservedLink(raw, eng)
        fields = eng._speaker_fields()
        wrapper.send_output(**fields)
        self.assertEqual(raw.sent, [fields])
        bridge.note_app_control_write.assert_not_called()
        observed = eng._control_session.observed_intent_snapshot()
        self.assertEqual(observed['fields'], sorted([
            'headphone_volume', 'speaker_volume',
            'audio_control', 'audio_control2']))
        self.assertEqual(observed['values'], {
            'headphone_volume': 89,
            'speaker_volume': 70,
            'audio_control': 3 << 4,
            'audio_control2': 6,
        })
        self.assertEqual(observed['valid_flags'], {
            'valid_flag0': 0xB0, 'valid_flag1': 0x80, 'valid_flag2': 0})
        wrapper.write(b'unchanged')
        self.assertEqual(raw.writes, [b'unchanged'])

    def test_observe_close_keeps_legacy_trigger_off_through_wrapper(self):
        eng = self._engine({'control_arbiter_mode': 'observe'})
        raw = _RawLink(self._dev(virtual=True))
        bridge = types.SimpleNamespace()
        notes = []
        bridge.note_app_control_write = (
            lambda fields=None, values=None, valid_flags=None:
            notes.append((list(fields), dict(values), dict(valid_flags))))
        eng._bridge = bridge
        eng.link = ObservedLink(raw, eng)
        eng._close_link(eng.link)
        self.assertEqual(raw.closed, 1)
        self.assertIsNone(eng.link)
        off = bytes(triggers.effect_off())
        trigger_sends = [
            f for f in raw.sent
            if f.get('left_effect') == off and f.get('right_effect') == off
        ]
        self.assertEqual(len(trigger_sends), 1)
        trigger_notes = [
            n for n in notes
            if set(n[0]) == {'trigger_left', 'trigger_right'}
        ]
        self.assertEqual(len(trigger_notes), 1)
        self.assertEqual(trigger_notes[0][1], {
            'trigger_left': off, 'trigger_right': off})

    def test_run_link_is_not_wrapped_off_and_wrapped_observe(self):
        for mode, wrapped in (('off', False), ('observe', True)):
            with self.subTest(mode=mode):
                eng = self._engine({'control_arbiter_mode': mode})
                dev = self._dev(virtual=True)
                raw = _RawLink(dev)
                recorded = {}

                def setup(dev_arg, rec):
                    rec['link'] = eng.link

                rec = self._run_through_link(eng, dev, raw, setup)
                recorded.update(rec)
                if wrapped:
                    self.assertIsInstance(recorded['link'], ObservedLink)
                    self.assertIs(recorded['link'].dev, dev)
                else:
                    self.assertIs(recorded['link'], raw)

    def test_bridge_receives_control_arbiter_mode_kwarg(self):
        created = []

        class CapturingBridge:
            def __init__(self, backend_options=None, **kwargs):
                self.backend_options = backend_options
                self.kwargs = kwargs
                self.running = False
                self.error = None
                self.driver_state = 'bound'
                self.driver_error = None
                self.cleanup_errors = []
                created.append(self)

            def start(self):
                self.running = True
                return True

            def stop(self):
                self.running = False

            def observe(self, include_metrics=True):
                return {
                    'running': self.running,
                    'backend_present': False,
                    'mic_status_available': False,
                    'error': self.error,
                    'driver_state': self.driver_state,
                    'driver_error': self.driver_error,
                    'cleanup_errors': [],
                    'metrics': {},
                    'mic': None,
                }

            def set_mic_controls(self, *args):
                pass

        eng = Engine(self._config({
            'connection': 'auto',
            'bridge_auto': True,
            'control_arbiter_mode': 'enforce',
        }), manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=[]), \
                mock.patch.object(engine_mod, 'find_device',
                                  return_value=raw), \
                mock.patch('ds5.bridge.Bridge', CapturingBridge), \
                mock.patch.object(eng, '_refresh_virtual_capabilities'):
            eng._bridge_step()
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].kwargs.get('control_arbiter_mode'),
                         'enforce')
        opts = created[0].backend_options()
        self.assertNotIn('control_arbiter_mode', opts)
        self.assertIs(opts['telemetry'], eng._telemetry)

    def test_legacy_bridge_signature_typeerror_fallback(self):
        def make_bridge_cls(record):
            class LegacyBridge:
                def __init__(self, backend_options=None):
                    record.append(self)
                    self.backend_options = backend_options
                    self.running = False
                    self.error = None
                    self.driver_state = 'bound'
                    self.driver_error = None
                    self.cleanup_errors = []

                def start(self):
                    self.running = True
                    return True

                def stop(self):
                    self.running = False

                def observe(self, include_metrics=True):
                    return {
                        'running': self.running,
                        'backend_present': False,
                        'mic_status_available': False,
                        'error': None,
                        'driver_state': self.driver_state,
                        'driver_error': None,
                        'cleanup_errors': [],
                        'metrics': {},
                        'mic': None,
                    }

            return LegacyBridge

        record = []
        eng = Engine(self._config({
            'connection': 'auto',
            'bridge_auto': True,
            'control_arbiter_mode': 'observe',
        }), manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=[]), \
                mock.patch.object(engine_mod, 'find_device',
                                  return_value=raw), \
                mock.patch('ds5.bridge.Bridge', make_bridge_cls(record)), \
                mock.patch.object(eng, '_refresh_virtual_capabilities'):
            eng._bridge_step()
        self.assertEqual(len(record), 1)
        self.assertIsNotNone(record[0].backend_options)

    def test_control_status_default_coordinator_bridge_and_exceptions(self):
        eng = self._engine()
        first = eng.control_status()
        self.assertEqual(first, self._default_control())
        self.assertEqual(eng.control_snapshot(), first)
        first['claims'].append({'fields': ['speaker_volume']})
        first['foreign_write_conflicts']['speaker_volume'] = 1
        self.assertEqual(eng.control_status(), self._default_control())

        sink = control_sink.MemoryControlSink()
        coordinator = control_sink.ControlCoordinator(sink, mode='enforce')
        claim = coordinator.claim(['speaker_volume'])
        coordinator.write(claim, {'speaker_volume': 9})
        eng._control_session.install_usb_coordinator(coordinator)
        snap = eng.control_status()
        self.assertEqual(snap, coordinator.snapshot())
        self.assertEqual(snap['mode'], 'enforce')
        self.assertEqual(snap['claims'][0]['fields'], ['speaker_volume'])
        telemetry = eng.runtime_status().telemetry()
        self.assertEqual(telemetry['control'], snap)
        telemetry['control']['mode'] = 'off'
        self.assertEqual(eng.runtime_status().telemetry()['control']['mode'],
                         'enforce')

        # Bridge fallback when Engine has no USB coordinator.
        eng._control_session.install_usb_coordinator(None)

        class BridgeSnapshot:
            def control_snapshot(self):
                return {
                    'mode': 'observe',
                    'claims': [],
                    'foreign_write_conflicts': {'mic_volume': 2},
                    'pending_unreleased': [],
                    'release_failures': [],
                }

        eng._bridge = BridgeSnapshot()
        bridge_snap = eng.control_status()
        self.assertEqual(bridge_snap['mode'], 'observe')
        self.assertEqual(bridge_snap['foreign_write_conflicts'],
                         {'mic_volume': 2})
        self.assertEqual(
            eng.runtime_status().telemetry()['control'], bridge_snap)

        # Snapshot errors degrade to fixed defaults and never raise.
        class BadCoordinator:
            def snapshot(self):
                raise RuntimeError('coordinator snapshot boom')

        eng._control_session.install_usb_coordinator(BadCoordinator())
        self.assertEqual(eng.control_status(), self._default_control())
        eng._control_session.install_usb_coordinator(None)

        class BadBridge:
            def control_snapshot(self):
                raise RuntimeError('bridge snapshot boom')

        eng._bridge = BadBridge()
        self.assertEqual(eng.control_status(), self._default_control())
        self.assertEqual(
            eng.runtime_status().telemetry()['control'],
            self._default_control())


class HapticBusEngineTests(_Wave3TestCase):
    def _block(self, value=0.4):
        return np.full((HOP, 2), value, dtype=np.float32)

    def _install_bus(self, eng, bus):
        """Inject *bus* through the public config/factory reconciliation path."""
        eng.config.data['waveform_bus_enabled'] = True
        with mock.patch('ds5.haptic_bus.HapticBus', return_value=bus):
            eng.sync_waveform_runtime(force=True)
        runtime = eng.waveform_runtime
        self.assertIsNotNone(runtime)
        self.assertIs(runtime.bus, bus)
        return runtime

    def test_default_disabled_does_not_create_bus_and_output_is_unchanged(self):
        eng = self._engine()
        self.assertIsNone(eng.waveform_runtime)
        out = _FakeOut()
        eng._out = out
        with mock.patch('ds5.haptic_bus.HapticBus',
                        side_effect=AssertionError('must not construct')):
            eng._process_block(self._block(0.4))
        self.assertIsNotNone(out.buf)
        np.testing.assert_allclose(
            out.buf[:, 2], 0.2, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:, 3], 0.2, rtol=0, atol=1e-6)
        self.assertIsNone(eng.waveform_runtime)

    def test_enabled_bus_render_output_reaches_write_audio(self):
        class FakeBus:
            def __init__(self):
                self.pause_calls = 0
                self.resume_calls = 0
                self.render_calls = []
                self.paused = False

            def pause(self):
                self.pause_calls += 1
                self.paused = True

            def resume(self):
                self.resume_calls += 1
                self.paused = False

            def render(self, wl, wr, start_sample, *,
                       render_waveform=True):
                self.render_calls.append({
                    'bed_l': np.array(wl, copy=True),
                    'bed_r': np.array(wr, copy=True),
                    'start_sample': start_sample,
                    'render_waveform': render_waveform,
                })
                return (np.full(len(wl), 0.25, dtype=np.float32),
                        np.full(len(wr), 0.5, dtype=np.float32))

        eng = self._engine()
        bus = FakeBus()
        self._install_bus(eng, bus)
        out = _FakeOut()
        eng._out = out
        eng._process_block(self._block(0.8))
        self.assertEqual(len(bus.render_calls), 1)
        call = bus.render_calls[0]
        self.assertEqual(call['start_sample'], 0)
        self.assertIs(call['render_waveform'], True)
        np.testing.assert_allclose(call['bed_l'], 0.4, rtol=0, atol=1e-6)
        np.testing.assert_allclose(call['bed_r'], 0.4, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:, 2], 0.25, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:, 3], 0.5, rtol=0, atol=1e-6)
        self.assertEqual(eng._sample_clock.position, HOP)

    def test_enabled_bus_uses_block_start_sample_before_advance(self):
        class FakeBus:
            def __init__(self):
                self.starts = []
                self.paused = False

            def pause(self):
                self.paused = True

            def resume(self):
                self.paused = False

            def render(self, wl, wr, start_sample, *,
                       render_waveform=True):
                self.starts.append(start_sample)
                return wl, wr

        eng = self._engine()
        bus = FakeBus()
        self._install_bus(eng, bus)
        eng._out = _FakeOut()
        eng._sample_clock.advance(1234)
        eng._process_block(self._block(0.4))
        self.assertEqual(bus.starts, [1234])
        self.assertEqual(eng._sample_clock.position, 1234 + HOP)
        eng._process_block(self._block(0.4))
        self.assertEqual(bus.starts, [1234, 1234 + HOP])

    def test_hold_pauses_without_consuming_source_and_active_resumes(self):
        class Source:
            def __init__(self):
                self.calls = []

            def render_at(self, start_sample, n):
                self.calls.append((start_sample, n))
                arr = np.full(n, 0.5, dtype=np.float32)
                return arr, arr.copy()

        class Mixer:
            def __init__(self):
                self.enabled_values = []

            def process(self, left, right, enabled=True):
                self.enabled_values.append(enabled)
                return left, right

        for trigger in ('disabled', 'calibration'):
            with self.subTest(trigger=trigger):
                eng = self._engine()
                source = Source()
                bus = HapticBus()
                bus.add_source(source)
                runtime = self._install_bus(eng, bus)
                out = _FakeOut()
                eng._out = out
                mixer = Mixer()
                eng._haptic_mixer = mixer
                if trigger == 'disabled':
                    eng.config.data['haptics_enabled'] = False
                else:
                    eng._calibration_hold = True
                eng._process_block(self._block(0.6))
                self.assertEqual(source.calls, [])
                self.assertTrue(bus.paused)
                self.assertTrue(runtime.paused)
                self.assertEqual(mixer.enabled_values, [False])
                np.testing.assert_array_equal(
                    out.buf[:, 2:4],
                    np.zeros((HOP, 2), dtype=np.float32))

                # Leaving hold resumes and consumes the source again.
                eng._calibration_hold = False
                eng.config.data['haptics_enabled'] = True
                eng._process_block(self._block(0.6))
                self.assertEqual(len(source.calls), 1)
                self.assertFalse(bus.paused)
                self.assertFalse(runtime.paused)
                self.assertGreater(
                    float(np.max(np.abs(out.buf[:, 2]))), 0.0)

    def test_sink_mute_pauses_waveform_without_consuming_and_resumes(self):
        class Source:
            def __init__(self):
                self.calls = []

            def render_at(self, start_sample, n):
                self.calls.append((start_sample, n))
                arr = np.full(n, 0.5, dtype=np.float32)
                return arr, arr.copy()

        eng = self._engine()
        source = Source()
        bus = HapticBus()
        bus.add_source(source)
        self._install_bus(eng, bus)
        out = _FakeOut()
        eng._out = out
        eng._sink_mute = True
        eng._process_block(self._block(0.6))
        self.assertEqual(source.calls, [])
        np.testing.assert_array_equal(
            out.buf[:, 2:4], np.zeros((HOP, 2), dtype=np.float32))
        eng._sink_mute = False
        eng._process_block(self._block(0.6))
        self.assertEqual(len(source.calls), 1)
        self.assertGreater(float(np.max(np.abs(out.buf[:, 2]))), 0.0)

    def test_enabled_lifecycle_creates_bus_and_disable_next_open_clears(self):
        out = _FakeOut()

        class Backend:
            name = 'pulse'

            def find_sink(self, card):
                return 'ds-sink'

            def open_output(self, card, sink=None):
                return out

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
                raise AssertionError('must not open')

        eng = self._engine({
            'waveform_bus_enabled': True,
            'mic_denoise': False,
        }, running=True)
        dev = self._dev(virtual=True)
        eng.link = types.SimpleNamespace(
            stop=threading.Event(), dev=dev)
        backend = Backend()
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(virtual=True)]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend), \
                mock.patch.object(engine_mod.threading, 'Thread', _NoThread):
            try:
                self.assertTrue(eng._open_audio(dev))
                runtime = eng.waveform_runtime
                self.assertIsNotNone(runtime)
                self.assertIsInstance(runtime.bus, HapticBus)
            finally:
                eng.running.clear()
                try:
                    eng._teardown_pipeline()
                except Exception:
                    pass

        eng2 = self._engine({
            'waveform_bus_enabled': True,
            'mic_denoise': False,
        }, running=True)
        eng2.link = types.SimpleNamespace(
            stop=threading.Event(), dev=dev)
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(virtual=True)]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=Backend()), \
                mock.patch.object(engine_mod.threading, 'Thread', _NoThread):
            try:
                self.assertTrue(eng2._open_audio(dev))
                runtime2 = eng2.waveform_runtime
                self.assertIsNotNone(runtime2)
                self.assertIsInstance(runtime2.bus, HapticBus)
                eng2.config.data['waveform_bus_enabled'] = False
                self.assertTrue(eng2._open_audio(dev))
                self.assertIsNone(eng2.waveform_runtime)
            finally:
                eng2.running.clear()
                try:
                    eng2._teardown_pipeline()
                except Exception:
                    pass

    def test_start_lifecycle_syncs_bus_config_for_next_start(self):
        from ds5.engine import Engine as _Engine  # noqa: F401

        class FailingThread:
            def __init__(self, *args, **kwargs):
                self.ident = None

            def start(self):
                raise RuntimeError('thread start boom')

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine({
                'waveform_bus_enabled': True,
                'mic_denoise': False,
            })
            captured = {}

            def capture_runtime():
                captured['runtime'] = eng.waveform_runtime

            with mock.patch.dict(os.environ,
                                 {'XDG_RUNTIME_DIR': tmp}, clear=False), \
                    mock.patch.object(eng, '_capture_default_sink_baseline',
                                      capture_runtime), \
                    mock.patch.object(eng, '_start_event_server'), \
                    mock.patch.object(engine_mod.threading, 'Thread',
                                      FailingThread):
                self.assertFalse(eng.start())
                runtime = captured.get('runtime')
                self.assertIsNotNone(runtime)
                self.assertIsInstance(runtime.bus, HapticBus)
                # Failed start tears down the retired generation runtime.
                self.assertTrue(runtime.released)
                self.assertIsNone(eng.waveform_runtime)
                eng.config.data['waveform_bus_enabled'] = False
                self.assertFalse(eng.start())
                self.assertIsNone(eng.waveform_runtime)

if __name__ == '__main__':
    unittest.main()
