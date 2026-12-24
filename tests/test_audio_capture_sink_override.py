"""audio_capture_sink override precedence: config > engine sink > defaults."""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import audio_capture as cap  # noqa: E402
from ds5.audio import AudioError, AudioTuning, MonitorTap, PwSinkLayout  # noqa: E402
from ds5.audio_backend import PipeWireBackend, PulseBackend  # noqa: E402
from ds5.audio_probe import AudioProbe, Capability  # noqa: E402


def _probe():
    tools = {name: True for name in (
        'pactl', 'parec', 'pacat', 'pw-cli', 'pw-dump', 'pw-cat')}
    return AudioProbe(
        server='pipewire-pulse', pulse_connected=True, pulse_local=True,
        pulse_list_ok=True, pipewire_connected=True, pw_cat_raw=True,
        tools=tools, capabilities={
            'monitor': Capability(True, 'monitor'),
            'monitor_pipewire': Capability(True, 'pw'),
            'output': Capability(True, 'out'),
            'virtual_mic': Capability(True, 'mic'),
            'volume': Capability(True, 'vol'),
        })


class SinkOverrideMatrixTests(unittest.TestCase):
    def test_resolve_target_priority_all_modes(self):
        tuning = AudioTuning(capture_sink='config-target')
        kwargs = dict(engine_sink='engine-target',
                      routing_default='routing-default',
                      pw_default='pw-default')
        for mode in ('pulse', 'pipewire'):
            with self.subTest(mode=mode, case='config'):
                self.assertEqual(
                    cap.resolve_monitor_target(mode, tuning, **kwargs),
                    'config-target')
            with self.subTest(mode=mode, case='engine'):
                self.assertEqual(
                    cap.resolve_monitor_target(
                        mode, AudioTuning(), **kwargs),
                    'engine-target')
            with self.subTest(mode=mode, case='mode-default'):
                default_key = ('routing_default' if mode == 'pulse'
                               else 'pw_default')
                self.assertEqual(
                    cap.resolve_monitor_target(
                        mode, AudioTuning(), **{default_key:
                                                kwargs[default_key]}),
                    kwargs[default_key])
        # PipeWire config node is not stripped as a Pulse suffix.
        self.assertEqual(
            cap.resolve_monitor_target(
                'pipewire', AudioTuning(capture_sink='node.monitor')),
            'node.monitor')

    def test_pulse_backend_config_overrides_engine_and_default(self):
        backend = PulseBackend(_probe(), tuning=AudioTuning(
            capture_sink='usb-DualSense-config'))
        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=4), \
                mock.patch.object(MonitorTap, 'start', return_value=None), \
                mock.patch.object(backend, 'default_sink',
                                  return_value='routing-default'):
            tap = backend.open_monitor_policy(
                'usb-DualSense-engine', policy='pulse',
                tuning=backend.tuning)
        self.assertEqual(tap.source, 'usb-DualSense-config.monitor')
        self.assertEqual(tap.target, 'usb-DualSense-config')
        self.assertEqual(tap.channels, 4)

    def test_pulse_backend_no_config_uses_engine_sink(self):
        backend = PulseBackend(_probe(), tuning=AudioTuning())
        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=4), \
                mock.patch.object(MonitorTap, 'start', return_value=None), \
                mock.patch.object(backend, 'default_sink',
                                  return_value='routing-default'):
            tap = backend.open_monitor_policy(
                'usb-DualSense-engine', policy='pulse')
        self.assertEqual(tap.source, 'usb-DualSense-engine.monitor')
        self.assertEqual(tap.target, 'usb-DualSense-engine')

    def test_pulse_backend_no_engine_uses_routing_default(self):
        backend = PulseBackend(_probe(), tuning=AudioTuning())
        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=2), \
                mock.patch.object(MonitorTap, 'start', return_value=None), \
                mock.patch.object(backend, 'default_sink',
                                  return_value='routing-default'):
            tap = backend.open_monitor_policy(None, policy='pulse')
        self.assertEqual(tap.source, 'routing-default.monitor')
        self.assertEqual(tap.target, 'routing-default')

    def test_pipewire_backend_pure_target_priority(self):
        backend = PipeWireBackend(_probe(), tuning=AudioTuning(
            capture_sink='config-node'))
        layout = PwSinkLayout(node_name='config-node', channels=2,
                              channel_map='FL,FR', source='pw-dump')
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-default'), \
                mock.patch.object(audio, 'pw_sink_layout',
                                  return_value=layout), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            tap = backend.open_monitor_policy(
                'engine-node', policy='pipewire')
        self.assertEqual(tap.source, 'config-node')
        self.assertEqual(tap.target, 'config-node')

        backend2 = PipeWireBackend(_probe(), tuning=AudioTuning())
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-default'), \
                mock.patch.object(audio, 'pw_sink_layout',
                                  return_value=layout), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            tap2 = backend2.open_monitor_policy(
                'engine-node', policy='pipewire')
        self.assertEqual(tap2.target, 'engine-node')

        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-default'), \
                mock.patch.object(audio, 'pw_sink_layout',
                                  return_value=layout), \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            tap3 = cap.open_pure_pipewire_monitor(
                _probe(), None, AudioTuning())
        self.assertEqual(tap3.target, 'pw-default')

    def test_pipewire_config_overrides_engine_sink(self):
        tuning = AudioTuning(capture_sink='config-node')
        layout = PwSinkLayout(node_name='config-node', channels=2,
                              channel_map='FL,FR', source='pw-dump')
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-default'), \
                mock.patch.object(audio, 'pw_sink_layout',
                                  return_value=layout) as layout_fn, \
                mock.patch.object(MonitorTap, 'start', return_value=None):
            tap = cap.open_pure_pipewire_monitor(
                _probe(), 'engine-node', tuning)
        layout_fn.assert_called_once_with('config-node')
        self.assertEqual(tap.target, 'config-node')
        self.assertEqual(tap.source, 'config-node')

    def test_legacy_ignores_capture_sink_config(self):
        tuning = AudioTuning(capture_sink='usb-DualSense-config')
        pulse = PulseBackend(_probe(), tuning=tuning)
        with mock.patch.object(audio, 'MonitorTap') as ctor, \
                mock.patch.object(pulse, 'default_sink',
                                  return_value='routing-default'), \
                mock.patch.object(pulse, 'sink_channels',
                                  return_value=2):
            ctor.return_value = mock.Mock(channels=2)
            pulse.open_monitor_policy('engine-sink', policy='legacy')
        ctor.assert_called_once_with(
            source='routing-default.monitor', channels=2,
            backend='parec', fallback=False)

        pw = PipeWireBackend(_probe(), tuning=tuning)
        with mock.patch.object(PipeWireBackend, 'open_monitor',
                               return_value='legacy-tap') as old, \
                mock.patch.object(audio, 'pw_default_sink') as pw_default, \
                mock.patch.object(audio, 'pw_sink_layout') as layout:
            got = pw.open_monitor_policy(
                'engine-node', policy='legacy')
        self.assertEqual(got, 'legacy-tap')
        old.assert_called_once_with('engine-node')
        pw_default.assert_not_called()
        layout.assert_not_called()

    def test_config_override_failure_preserves_error(self):
        tuning = AudioTuning(capture_sink='usb-DualSense-config')
        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=2), \
                mock.patch.object(audio, 'MonitorTap') as ctor:
            ctor.return_value = mock.Mock(channels=2)
            with self.assertRaises(AudioError):
                cap.open_pulse_monitor_policy(
                    _probe(), 'engine-sink', tuning,
                    default_sink='routing-default')
        # DualSense config target with only 2ch is rejected even though the
        # engine/default targets differ.
        ctor.assert_not_called()


if __name__ == '__main__':
    unittest.main()
