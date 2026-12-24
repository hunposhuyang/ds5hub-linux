"""Tests for backend policy dispatch/capability and unchanged backend output."""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import audio_backend as ab  # noqa: E402
from ds5.audio import AudioError, AudioTuning  # noqa: E402
from ds5.audio_backend import (  # noqa: E402
    AlsaBackend, AudioBackend, PipeWireBackend, PulseBackend,
    select_backend,
)
from ds5.audio_probe import AudioProbe, Capability  # noqa: E402


def _probe(*, pulse=True, local=True, list_ok=True, pipewire=False,
           raw=False, tools=('pactl', 'parec', 'pacat', 'pw-cli',
                             'pw-dump', 'pw-cat'),
           monitor=True, monitor_pw=None, server=None):
    tool_map = {name: name in tools for name in (
        'pactl', 'parec', 'pacat', 'pw-cli', 'pw-dump', 'pw-cat')}
    if monitor_pw is None:
        monitor_pw = bool(pipewire and raw and 'pw-cat' in tools
                          and ('pw-cli' in tools or 'pw-dump' in tools))
    caps = {
        'output': Capability(True, 'out'),
        'monitor': Capability(bool(monitor), 'pulse-reason'),
        'monitor_pipewire': Capability(
            bool(monitor_pw), 'pw-reason'),
        'virtual_mic': Capability(True, 'mic'),
        'volume': Capability(True, 'vol'),
    }
    return AudioProbe(
        server=server or ('pipewire-pulse' if pulse else 'pipewire'),
        pulse_connected=pulse, pulse_local=local, pulse_list_ok=list_ok,
        pipewire_connected=pipewire, pw_cat_raw=raw, tools=tool_map,
        capabilities=caps)


class SelectBackendPolicyUnchangedTests(unittest.TestCase):
    def test_output_backend_selection_is_unchanged_by_policy(self):
        tuning = AudioTuning(capture_policy='pipewire',
                             capture_sink='capture-node')
        pulse_probe = _probe(pipewire=True, raw=True)
        self.assertIsInstance(select_backend(probe=pulse_probe), PulseBackend)
        self.assertIsInstance(
            select_backend(probe=pulse_probe, tuning=tuning), PulseBackend)
        pw_probe = _probe(pulse=False, local=False, pipewire=True, raw=True,
                          tools=('pw-cli', 'pw-dump', 'pw-cat'))
        self.assertIsInstance(select_backend(probe=pw_probe), PipeWireBackend)
        self.assertIs(select_backend(probe=pw_probe, tuning=tuning).tuning,
                      tuning)
        alsa_probe = _probe(pulse=False, local=False, pipewire=False,
                            tools=(), monitor=False, monitor_pw=False)
        self.assertIsInstance(select_backend(probe=alsa_probe), AlsaBackend)
        self.assertIs(
            select_backend(probe=alsa_probe, tuning=tuning).tuning, tuning)


class LegacyPolicyTests(unittest.TestCase):
    def test_pulse_legacy_calls_old_open_monitor_verbatim(self):
        probe = _probe(pipewire=True, raw=True)
        backend = PulseBackend(probe, tuning=AudioTuning())
        tap = mock.Mock(channels=2)
        with mock.patch.object(audio, 'MonitorTap',
                               return_value=tap) as ctor, \
                mock.patch.object(backend, 'default_sink',
                                  return_value='desk-sink'), \
                mock.patch.object(backend, 'sink_channels',
                                  return_value=2), \
                mock.patch.object(ab, 'open_pulse_monitor_policy') as helper:
            got = backend.open_monitor_policy('ds-sink', policy='legacy')
        self.assertIs(got, tap)
        ctor.assert_called_once_with(
            source='desk-sink.monitor', channels=2, backend='parec',
            fallback=False)
        helper.assert_not_called()
        self.assertNotIn('capture_mode', tap.__dict__)

    def test_pipewire_legacy_calls_old_open_monitor_verbatim(self):
        probe = _probe(pipewire=True, raw=True)
        backend = PipeWireBackend(probe, tuning=AudioTuning())
        with mock.patch.object(PipeWireBackend, 'open_monitor',
                               return_value='legacy-tap') as old, \
                mock.patch.object(ab, 'open_pure_pipewire_monitor') as pure:
            got = backend.open_monitor_policy(
                'ds-sink', policy='legacy')
        self.assertEqual(got, 'legacy-tap')
        old.assert_called_once_with('ds-sink')
        pure.assert_not_called()

    def test_base_backend_legacy_delegates(self):
        backend = AudioBackend(_probe())
        with mock.patch.object(backend, 'open_monitor',
                               return_value='old') as old:
            self.assertEqual(
                backend.open_monitor_policy('sink', policy='legacy'), 'old')
        old.assert_called_once_with('sink')


class ExplicitPolicyTests(unittest.TestCase):
    def test_explicit_pipewire_uses_pure_pw_on_both_backends(self):
        probe = _probe(pipewire=True, raw=True)
        tuning = AudioTuning(capture_sink='pw-node',
                             capture_latency_ms=30,
                             capture_process_time_ms=12)
        for backend_cls in (PulseBackend, PipeWireBackend):
            with self.subTest(backend=backend_cls.__name__):
                backend = backend_cls(probe, tuning=AudioTuning())
                with mock.patch.object(
                        ab, 'open_pure_pipewire_monitor',
                        return_value='pure-tap') as pure, \
                        mock.patch.object(ab, 'open_pulse_monitor_policy') \
                        as pulse, \
                        mock.patch.object(backend, 'open_monitor') as old:
                    got = backend.open_monitor_policy(
                        'engine-sink', policy='pipewire', tuning=tuning)
                self.assertEqual(got, 'pure-tap')
                pure.assert_called_once_with(
                    probe, 'engine-sink', tuning)
                pulse.assert_not_called()
                old.assert_not_called()

    def test_explicit_pulse_uses_policy_helper_with_pulse_channels_fn(self):
        probe = _probe(pipewire=True, raw=True)
        backend = PipeWireBackend(probe)
        tuning = AudioTuning(capture_sink='usb-DualSense')
        sentinel_tap = mock.Mock(channels=4)
        with mock.patch.object(
                ab, 'open_pulse_monitor_policy',
                return_value=sentinel_tap) as pulse, \
                mock.patch.object(backend, 'default_sink',
                                  return_value='default-sink') as defsink, \
                mock.patch.object(backend, 'sink_channels',
                                  side_effect=AssertionError(
                                      'sink_channels must not be used')):
            got = backend.open_monitor_policy(
                'engine-sink', policy='pulse', tuning=tuning,
                default_sink='')
        self.assertIs(got, sentinel_tap)
        defsink.assert_called_once_with()
        args, kwargs = pulse.call_args
        self.assertEqual(args[:3], (probe, 'engine-sink', tuning))
        self.assertEqual(kwargs['default_sink'], 'default-sink')
        self.assertIs(kwargs['sink_channels_fn'],
                      ab.audio_mod.pulse_sink_channels)

    def test_explicit_pulse_honors_explicit_default_sink(self):
        probe = _probe()
        backend = PulseBackend(probe)
        with mock.patch.object(ab, 'open_pulse_monitor_policy',
                               return_value='tap') as pulse, \
                mock.patch.object(backend, 'default_sink') as defsink:
            backend.open_monitor_policy(
                'sink', policy='pulse', default_sink='routing-default')
        defsink.assert_not_called()
        self.assertEqual(
            pulse.call_args.kwargs['default_sink'], 'routing-default')

    def test_explicit_modes_do_not_cross_fallback(self):
        probe = _probe(pipewire=True, raw=True, monitor_pw=True)
        for backend_cls in (PulseBackend, PipeWireBackend):
            backend = backend_cls(probe)
            with self.subTest(backend=backend_cls.__name__,
                              policy='pulse'):
                with mock.patch.object(
                        ab, 'open_pulse_monitor_policy',
                        side_effect=AudioError('pulse failed')), \
                        mock.patch.object(ab, 'open_pure_pipewire_monitor') \
                        as pure, \
                        mock.patch.object(audio, 'pactl_default_sink',
                                          return_value='default-sink'):
                    with self.assertRaises(AudioError):
                        backend.open_monitor_policy(
                            policy='pulse', tuning=AudioTuning())
                pure.assert_not_called()
            with self.subTest(backend=backend_cls.__name__,
                              policy='pipewire'):
                with mock.patch.object(
                        ab, 'open_pure_pipewire_monitor',
                        side_effect=AudioError('pw failed')), \
                        mock.patch.object(ab, 'open_pulse_monitor_policy') \
                        as pulse:
                    with self.assertRaises(AudioError):
                        backend.open_monitor_policy(
                            policy='pipewire', tuning=AudioTuning())
                pulse.assert_not_called()


class AutoPolicyTests(unittest.TestCase):
    def test_pulse_backend_auto_falls_back_once_to_pure_pw(self):
        probe = _probe(pipewire=True, raw=True, monitor=True,
                       monitor_pw=True)
        backend = PulseBackend(probe)
        pure_tap = mock.Mock()
        with mock.patch.object(
                ab, 'open_pulse_monitor_policy',
                side_effect=AudioError('parec failed')) as pulse, \
                mock.patch.object(ab, 'open_pure_pipewire_monitor',
                                  return_value=pure_tap) as pure, \
                mock.patch.object(audio, 'pactl_default_sink',
                                  return_value='default-sink'):
            got = backend.open_monitor_policy(
                'ds-sink', policy='auto', tuning=AudioTuning())
        self.assertIs(got, pure_tap)
        self.assertEqual(pulse.call_count, 1)
        self.assertEqual(pure.call_count, 1)

    def test_pulse_backend_auto_without_pipewire_raises_original_error(self):
        probe = _probe(pipewire=True, raw=True, monitor=True,
                       monitor_pw=False)
        backend = PulseBackend(probe)
        original = AudioError('parec failed')
        with mock.patch.object(
                ab, 'open_pulse_monitor_policy', side_effect=original), \
                mock.patch.object(ab, 'open_pure_pipewire_monitor') as pure, \
                mock.patch.object(audio, 'pactl_default_sink',
                                  return_value='default-sink'):
            with self.assertRaises(AudioError) as cm:
                backend.open_monitor_policy(
                    'ds-sink', policy='auto', tuning=AudioTuning())
        self.assertIs(cm.exception, original)
        pure.assert_not_called()

    def test_pipewire_backend_auto_prefers_pulse_then_one_fallback(self):
        probe = _probe(pulse=True, local=True, list_ok=True,
                       pipewire=True, raw=True, monitor=True,
                       monitor_pw=True)
        backend = PipeWireBackend(probe)
        pure_tap = mock.Mock()
        with mock.patch.object(
                ab, 'open_pulse_monitor_policy',
                side_effect=AudioError('pulse start failed')) as pulse, \
                mock.patch.object(ab, 'open_pure_pipewire_monitor',
                                  return_value=pure_tap) as pure, \
                mock.patch.object(audio, 'pactl_default_sink',
                                  return_value='default-sink'):
            got = backend.open_monitor_policy(
                'engine-sink', policy='auto', tuning=AudioTuning(),
                default_sink='routing')
        self.assertIs(got, pure_tap)
        self.assertEqual(pulse.call_count, 1)
        self.assertEqual(pure.call_count, 1)
        self.assertEqual(pulse.call_args.kwargs['default_sink'], 'routing')

    def test_pipewire_backend_auto_without_pulse_goes_direct_pure(self):
        probe = _probe(pulse=False, local=False, pipewire=True, raw=True,
                       tools=('pw-cli', 'pw-dump', 'pw-cat'),
                       monitor=False, monitor_pw=True)
        backend = PipeWireBackend(probe)
        pure_tap = mock.Mock()
        with mock.patch.object(
                ab, 'open_pulse_monitor_policy') as pulse, \
                mock.patch.object(ab, 'open_pure_pipewire_monitor',
                                  return_value=pure_tap) as pure:
            got = backend.open_monitor_policy(
                'pw-node', policy='auto', tuning=AudioTuning())
        self.assertIs(got, pure_tap)
        pulse.assert_not_called()
        pure.assert_called_once_with(probe, 'pw-node', AudioTuning())

    def test_pipewire_backend_auto_failure_falls_back_once_without_pw_cap(self):
        probe = _probe(pipewire=True, raw=True, monitor=True,
                       monitor_pw=False)
        backend = PipeWireBackend(probe)
        pure_error = AudioError('pw failed')
        with mock.patch.object(
                ab, 'open_pulse_monitor_policy',
                side_effect=AudioError('pulse failed')) as pulse, \
                mock.patch.object(ab, 'open_pure_pipewire_monitor',
                                  side_effect=pure_error) as pure, \
                mock.patch.object(audio, 'pactl_default_sink',
                                  return_value='default-sink'):
            with self.assertRaises(AudioError) as cm:
                backend.open_monitor_policy(
                    policy='auto', tuning=AudioTuning())
        self.assertIs(cm.exception, pure_error)
        self.assertEqual(pulse.call_count, 1)
        self.assertEqual(pure.call_count, 1)

    def test_fallback_is_not_retried_in_loop(self):
        probe = _probe(pipewire=True, raw=True, monitor=True,
                       monitor_pw=True)
        backend = PulseBackend(probe)
        with mock.patch.object(
                ab, 'open_pulse_monitor_policy',
                side_effect=AudioError('pulse failed')) as pulse, \
                mock.patch.object(
                    ab, 'open_pure_pipewire_monitor',
                    side_effect=AudioError('pw failed')) as pure:
            with self.assertRaises(AudioError) as cm:
                backend.open_monitor_policy(
                    'sink', policy='auto', tuning=AudioTuning())
        self.assertIn('pw failed', str(cm.exception))
        self.assertEqual(pulse.call_count, 1)
        self.assertEqual(pure.call_count, 1)


class CapabilityAndAlsaTests(unittest.TestCase):
    def test_policy_capabilities_for_backends(self):
        pulse_ok = _probe(monitor=True, monitor_pw=False)
        for backend_cls in (PulseBackend, PipeWireBackend):
            backend = backend_cls(pulse_ok)
            self.assertIs(
                backend.monitor_policy_capability('legacy'),
                pulse_ok.capability('monitor'))
            self.assertIs(
                backend.monitor_policy_capability('pulse'),
                pulse_ok.capability('monitor'))
            self.assertIs(
                backend.monitor_policy_capability('pipewire'),
                pulse_ok.capability('monitor_pipewire'))
            self.assertTrue(
                backend.monitor_policy_capability('auto').ok)

        pw_ok = _probe(monitor=False, monitor_pw=True)
        backend = PipeWireBackend(pw_ok)
        self.assertFalse(
            backend.monitor_policy_capability('legacy').ok)
        self.assertTrue(
            backend.monitor_policy_capability('pipewire').ok)
        auto = backend.monitor_policy_capability('auto')
        self.assertTrue(auto.ok)
        self.assertEqual(auto.reason, 'pw-reason')

    def test_alsa_keeps_legacy_error_for_every_policy(self):
        probe = _probe(pulse=False, local=False, list_ok=False,
                       pipewire=False, raw=False, tools=(),
                       monitor=False, monitor_pw=False)
        backend = AlsaBackend(probe)
        for policy in ('legacy', 'auto', 'pulse', 'pipewire'):
            with self.subTest(policy=policy):
                with self.assertRaises(AudioError) as cm:
                    backend.open_monitor_policy(
                        'sink', policy=policy, tuning=AudioTuning())
                self.assertIn('pulse-reason', str(cm.exception))


if __name__ == '__main__':
    unittest.main()
