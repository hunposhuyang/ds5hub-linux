"""Target priority/default-sink independence and open/refresh consistency."""
from __future__ import annotations

import os
import sys
import types
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import audio_backend as ab  # noqa: E402
from ds5 import audio_capture as cap  # noqa: E402
from ds5.audio import AudioError, AudioTuning, MonitorTap  # noqa: E402
from ds5.audio_backend import PipeWireBackend, PulseBackend  # noqa: E402
from ds5.audio_probe import AudioProbe, Capability  # noqa: E402


def _probe():
    tools = {name: True for name in (
        'pactl', 'parec', 'pacat', 'pw-cli', 'pw-dump', 'pw-cat')}
    return AudioProbe(
        server='pipewire-pulse', pulse_connected=True, pulse_local=True,
        pulse_list_ok=True, pipewire_connected=True, pw_cat_raw=True,
        tools=tools, capabilities={
            'output': Capability(True, 'out'),
            'monitor': Capability(True, 'monitor'),
            'monitor_pipewire': Capability(True, 'pw monitor'),
            'virtual_mic': Capability(True, 'mic'),
            'volume': Capability(True, 'vol'),
        })


class TargetOverrideTests(unittest.TestCase):
    def test_config_capture_sink_overrides_engine_sink_and_routing_default(self):
        # config nonempty, self._sink is a different DualSense, default is a
        # different 2ch sink.
        tuning = AudioTuning(capture_sink='usb-DualSense-config')
        default_sink = 'desk-default'
        engine_sink = 'usb-DualSense-engine'

        def channels(name):
            return 4 if 'DualSense' in name else 2

        with mock.patch.object(audio, 'pulse_sink_channels',
                               side_effect=channels), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            tap = cap.open_pulse_monitor_policy(
                _probe(), engine_sink, tuning, default_sink=default_sink)
        self.assertEqual(tap.source, 'usb-DualSense-config.monitor')
        self.assertEqual(tap.target, 'usb-DualSense-config')
        self.assertEqual(tap.capture_mode, 'pulse')
        self.assertEqual(tap.channels, 4)
        plan = cap.resolve_capture_monitor_plan(
            'usb-DualSense-config', sink_channels_fn=channels)
        self.assertEqual(plan.target, 'usb-DualSense-config')
        self.assertEqual(plan.channels, 4)
        refresh_target = cap.resolve_monitor_target(
            'pulse', tuning, engine_sink=engine_sink,
            routing_default=default_sink)
        self.assertEqual(refresh_target, tap.target)

    def test_engine_sink_wins_over_default_without_config(self):
        tuning = AudioTuning()
        engine_sink = 'usb-DualSense-engine'
        default_sink = 'desk-default'

        def channels(name):
            return 4 if 'DualSense' in name else 2

        with mock.patch.object(audio, 'pulse_sink_channels',
                               side_effect=channels), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            tap = cap.open_pulse_monitor_policy(
                _probe(), engine_sink, tuning, default_sink=default_sink)
        self.assertEqual(tap.source, 'usb-DualSense-engine.monitor')
        self.assertEqual(tap.target, 'usb-DualSense-engine')
        self.assertEqual(tap.channels, 4)
        self.assertNotIn('desk-default', tap.source)

        refresh_target = cap.resolve_monitor_target(
            'pulse', tuning, engine_sink=engine_sink,
            routing_default=default_sink)
        self.assertEqual(refresh_target, engine_sink)
        refresh_plan = cap.monitor_plan_for_mode(
            'pulse', refresh_target, channels)
        self.assertEqual(refresh_plan.target, tap.target)
        self.assertEqual(refresh_plan.channels, tap.channels)
        # Repeated refresh ticks resolve the same target/channels.
        for _ in range(3):
            self.assertEqual(
                cap.resolve_monitor_target(
                    'pulse', tuning, engine_sink=engine_sink,
                    routing_default=default_sink),
                tap.target)

    def test_no_config_and_no_engine_sink_uses_mode_default(self):
        tuning = AudioTuning()
        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=2), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            tap = cap.open_pulse_monitor_policy(
                _probe(), None, tuning, default_sink='desk-default')
        self.assertEqual(tap.source, 'desk-default.monitor')
        self.assertEqual(tap.target, 'desk-default')
        self.assertEqual(tap.channels, 2)
        self.assertEqual(
            cap.resolve_monitor_target(
                'pulse', tuning, engine_sink=None,
                routing_default='desk-default'),
            tap.target)

        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='desk-default'), \
                mock.patch.object(
                    audio, 'pw_sink_layout',
                    return_value=audio.PwSinkLayout(
                        node_name='desk-default', channels=2,
                        channel_map='FL,FR', source='pw-dump')), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            pure = cap.open_pure_pipewire_monitor(
                _probe(), None, tuning)
        self.assertEqual(pure.source, 'desk-default')
        self.assertEqual(pure.target, 'desk-default')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pipewire', tuning, pw_default='desk-default'),
            pure.target)

    def test_tuning_none_uses_engine_sink_and_default_safely(self):
        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=2), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            tap = cap.open_pulse_monitor_policy(
                _probe(), 'engine-sink', None,
                default_sink='desk-default')
        self.assertEqual(tap.target, 'engine-sink')
        self.assertEqual(tap.source, 'engine-sink.monitor')
        self.assertEqual(tap.latency_ms, 20)
        self.assertEqual(tap.process_time_ms, 10)

        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-default'), \
                mock.patch.object(
                    audio, 'pw_sink_layout',
                    return_value=audio.PwSinkLayout(
                        node_name='pw-default', channels=2,
                        channel_map='FL,FR', source='pw-dump')), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            pure = cap.open_pure_pipewire_monitor(
                _probe(), 'engine-node', None)
        self.assertEqual(pure.target, 'engine-node')
        self.assertEqual(pure.source, 'engine-node')

    def test_suffix_normalization_through_open_pulse(self):
        tuning = AudioTuning(capture_sink='foo.monitor.monitor')
        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=2), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            tap = cap.open_pulse_monitor_policy(
                _probe(), None, tuning, default_sink='desk-default')
        self.assertEqual(tap.source, 'foo.monitor')
        self.assertEqual(tap.target, 'foo')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pulse', tuning, routing_default='desk-default'),
            'foo')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pulse', None, engine_sink='foo.monitor.monitor'),
            'foo')


class BackendPolicyPriorityTests(unittest.TestCase):
    def test_pulse_backend_policy_pulse_uses_engine_target_not_default(self):
        backend = PulseBackend(_probe())
        target = 'usb-DualSense-engine'
        channels = mock.Mock(return_value=4)
        with mock.patch.object(audio, 'pulse_sink_channels', channels), \
                mock.patch.object(MonitorTap, 'start', return_value=None), \
                mock.patch.object(backend, 'default_sink',
                                  return_value='desk-default'):
            tap = backend.open_monitor_policy(
                target, policy='pulse', tuning=AudioTuning())
        self.assertEqual(tap.source, 'usb-DualSense-engine.monitor')
        self.assertEqual(tap.target, 'usb-DualSense-engine')
        self.assertEqual(tap.channels, 4)
        channels.assert_called_with(target)

    def test_pipewire_backend_policy_pulse_ignores_sink_channels_two(self):
        backend = PipeWireBackend(_probe())
        target = 'usb-DualSense-engine'
        channels = mock.Mock(return_value=4)
        with mock.patch.object(audio, 'pulse_sink_channels', channels), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            tap = backend.open_monitor_policy(
                target, policy='pulse', tuning=AudioTuning(),
                default_sink='desk-default')
        self.assertEqual(tap.source, 'usb-DualSense-engine.monitor')
        self.assertEqual(tap.target, 'usb-DualSense-engine')
        self.assertEqual(tap.channels, 4)
        self.assertEqual(tap.capture_mode, 'pulse')
        channels.assert_called_with(target)

        # PipeWireBackend.sink_channels itself keeps its old return value.
        probe_no_pulse = _probe()
        probe_no_pulse = AudioProbe(
            server='pipewire', pulse_connected=False, pulse_local=False,
            pipewire_connected=True, pw_cat_raw=True,
            tools=probe_no_pulse.tools,
            capabilities=probe_no_pulse.capabilities)
        self.assertEqual(
            PipeWireBackend(probe_no_pulse).sink_channels(target), 2)

    def test_policy_pulse_and_auto_target_consistency(self):
        probe = _probe()
        tuning = AudioTuning(capture_sink='usb-DualSense-config')
        for cls in (PulseBackend, PipeWireBackend):
            with self.subTest(backend=cls.__name__):
                backend = cls(probe)
                with mock.patch.object(audio, 'pulse_sink_channels',
                                       return_value=4), \
                        mock.patch.object(MonitorTap, 'start',
                                          return_value=None):
                    tap = backend.open_monitor_policy(
                        'engine-sink', policy='pulse', tuning=tuning,
                        default_sink='desk-default')
                self.assertEqual(tap.source, 'usb-DualSense-config.monitor')
                self.assertEqual(tap.target, 'usb-DualSense-config')
                self.assertEqual(tap.capture_mode, 'pulse')

    def test_auto_fallback_returns_actual_capture_mode_and_target(self):
        probe = _probe()
        pure_tap = types.SimpleNamespace(
            capture_mode='pipewire', target='pw-node', source='pw-node',
            channels=2, start=lambda: None, close=lambda: None)
        with mock.patch.object(
                ab, 'open_pulse_monitor_policy',
                side_effect=AudioError('pulse failed')) as pulse, \
                mock.patch.object(ab, 'open_pure_pipewire_monitor',
                                  return_value=pure_tap) as pure:
            got = PulseBackend(probe).open_monitor_policy(
                'engine-sink', policy='auto', tuning=AudioTuning(),
                default_sink='desk-default')
        self.assertIs(got, pure_tap)
        self.assertEqual(got.capture_mode, 'pipewire')
        self.assertEqual(pulse.call_count, 1)
        self.assertEqual(pure.call_count, 1)

    def test_legacy_policy_ignores_capture_sink_config(self):
        probe = _probe()
        tuning = AudioTuning(capture_sink='usb-DualSense-config')
        backend = PulseBackend(probe, tuning=tuning)
        with mock.patch.object(audio, 'MonitorTap') as ctor, \
                mock.patch.object(backend, 'default_sink',
                                  return_value='desk-default'), \
                mock.patch.object(backend, 'sink_channels',
                                  return_value=2):
            tap = mock.Mock(channels=2)
            ctor.return_value = tap
            backend.open_monitor_policy(
                'usb-DualSense-engine', policy='legacy')
        ctor.assert_called_once_with(
            source='desk-default.monitor', channels=2, backend='parec',
            fallback=False)
        # Legacy does not consult/relabel capture_sink or new attributes.
        self.assertNotIn('capture_mode', tap.__dict__)

        pw_backend = PipeWireBackend(probe, tuning=tuning)
        with mock.patch.object(ab, 'open_pure_pipewire_monitor') as pure, \
                mock.patch.object(PipeWireBackend, 'open_monitor',
                                  return_value='legacy') as old:
            self.assertEqual(
                pw_backend.open_monitor_policy(
                    'usb-DualSense-engine', policy='legacy'),
                'legacy')
        old.assert_called_once_with('usb-DualSense-engine')
        pure.assert_not_called()


if __name__ == '__main__':
    unittest.main()
