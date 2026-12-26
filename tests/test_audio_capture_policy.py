"""Offline tests for ds5.audio_capture policy/target/plan helpers."""
from __future__ import annotations

import inspect
import os
import sys
import types
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import audio_capture as cap  # noqa: E402
from ds5.audio import AudioError, AudioTuning  # noqa: E402


def _layout(channels, channel_map=None, node_name='sink'):
    return audio.PwSinkLayout(
        node_name=node_name, channels=channels, channel_map=channel_map,
        source='pw-dump')


class ResolveMonitorTargetTests(unittest.TestCase):
    def test_priority_capture_sink_engine_sink_mode_default(self):
        tuning = AudioTuning(capture_sink='config-sink')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pulse', tuning, engine_sink='engine-sink',
                routing_default='routing-sink'),
            'config-sink')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pulse', None, engine_sink='engine-sink',
                routing_default='routing-sink'),
            'engine-sink')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pulse', AudioTuning(), engine_sink=None,
                routing_default='routing-sink'),
            'routing-sink')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pipewire', AudioTuning(capture_sink='config-node'),
                engine_sink='engine-node', pw_default='pw-default'),
            'config-node')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pipewire', None, engine_sink='engine-node',
                pw_default='pw-default'),
            'engine-node')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pipewire', None, pw_default='pw-default'),
            'pw-default')

    def test_tuning_none_and_empty_invalid_targets(self):
        for mode in ('pulse', 'pipewire'):
            with self.subTest(mode=mode):
                self.assertEqual(
                    cap.resolve_monitor_target(mode, None), '')
                self.assertEqual(
                    cap.resolve_monitor_target(mode, AudioTuning()), '')
                self.assertEqual(
                    cap.resolve_monitor_target(
                        mode, None, engine_sink='   ',
                        routing_default=None, pw_default=None), '')
        self.assertEqual(
            cap.resolve_monitor_target('legacy', None,
                                       routing_default='sink'), '')
        self.assertEqual(
            cap.resolve_monitor_target('bogus', None,
                                       routing_default='sink'), '')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pulse', None, engine_sink='-bad', routing_default='sink'),
            '')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pulse', None, engine_sink='bad name',
                routing_default='sink'), '')
        self.assertEqual(
            cap.resolve_monitor_target(
                'pulse', None, engine_sink='.monitor'), '')

    def test_pulse_strips_all_trailing_monitor_suffixes_idempotently(self):
        for raw, expected in (
                ('foo', 'foo'),
                ('foo.monitor', 'foo'),
                ('foo.monitor.monitor', 'foo'),
                ('alsa_output.pci.sink.monitor', 'alsa_output.pci.sink'),
                ('foo.monitor.monitor.monitor', 'foo')):
            for source in ('engine_sink', 'capture_sink', 'routing_default'):
                with self.subTest(raw=raw, source=source):
                    kwargs = {}
                    tuning = None
                    if source == 'capture_sink':
                        tuning = AudioTuning(capture_sink=raw)
                    elif source == 'engine_sink':
                        kwargs['engine_sink'] = raw
                    else:
                        kwargs['routing_default'] = raw
                    got = cap.resolve_monitor_target(
                        'pulse', tuning, **kwargs)
                    self.assertEqual(got, expected)
                    # Idempotent: applying normalization again is stable.
                    self.assertEqual(
                        cap.resolve_monitor_target(
                            'pulse', None, engine_sink=got), expected)
        self.assertEqual(
            cap.resolve_monitor_target(
                'pulse', AudioTuning(capture_sink='foo.monitor.monitor'),
                engine_sink='bar'), 'foo')

    def test_pipewire_preserves_node_name_verbatim(self):
        for raw in ('node', 'node.monitor', 'node.monitor.monitor',
                    'alsa_output.usb-DualSense.sink'):
            self.assertEqual(
                cap.resolve_monitor_target(
                    'pipewire', None, pw_default=raw), raw)
        self.assertEqual(
            cap.resolve_monitor_target(
                'pipewire', AudioTuning(capture_sink='node.monitor'),
                pw_default='default'), 'node.monitor')


class ResolveCapturePlanTests(unittest.TestCase):
    def test_empty_and_monitor_target_rejected(self):
        with self.assertRaises(AudioError) as cm:
            cap.resolve_capture_monitor_plan('')
        self.assertIn('无法确定默认输出 sink', str(cm.exception))
        with self.assertRaises(AudioError) as cm:
            cap.resolve_capture_monitor_plan('foo.monitor')
        self.assertIn('采集目标必须是 sink 名称而不是 monitor 源',
                      str(cm.exception))
        with self.assertRaises(AudioError):
            cap.resolve_capture_monitor_plan(None)

    def test_default_sink_channels_and_resolve_plan_call(self):
        calls = []

        def fake_channels(name):
            calls.append(name)
            return 4

        with mock.patch.object(audio, 'pulse_sink_channels',
                               side_effect=fake_channels) as fn:
            plan = cap.resolve_capture_monitor_plan(
                'usb-DualSense-controller')
        self.assertEqual(calls, ['usb-DualSense-controller'])
        fn.assert_called_once_with('usb-DualSense-controller')
        self.assertEqual(plan.target, 'usb-DualSense-controller')
        self.assertEqual(plan.channels, 4)
        self.assertEqual(plan.channel_map, audio.DEFAULT_4CH_CHANNEL_MAP)
        self.assertTrue(plan.is_dualsense)

    def test_explicit_target_is_never_overridden_by_default_sink(self):
        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=2):
            plan = cap.resolve_capture_monitor_plan('ds-sink')
        self.assertEqual(plan.target, 'ds-sink')
        self.assertEqual(plan.channels, 2)
        self.assertIsNone(plan.channel_map)

        # Passing target != default must still call resolve_monitor_plan
        # with target as both sink and default.
        with mock.patch.object(audio, 'resolve_monitor_plan',
                               return_value=audio.MonitorPlan(
                                   'ds-sink', 2, None, False)) as resolver, \
                mock.patch.object(audio, 'pulse_sink_channels',
                                  return_value=2) as channels_fn:
            plan = cap.resolve_capture_monitor_plan(
                'ds-sink', sink_channels_fn=channels_fn)
        self.assertEqual(plan.target, 'ds-sink')
        resolver.assert_called_once_with('ds-sink', 'ds-sink', channels_fn)

    def test_sink_channels_fn_override_used(self):
        seen = []

        def fake(name):
            seen.append(name)
            return 4

        plan = cap.resolve_capture_monitor_plan(
            'DualSense USB', sink_channels_fn=fake)
        self.assertEqual(seen, ['DualSense USB'])
        self.assertEqual(plan.channels, 4)
        self.assertEqual(plan.target, 'DualSense USB')

    def test_resolver_errors_are_wrapped_as_audio_error(self):
        with mock.patch.object(audio, 'resolve_monitor_plan',
                               side_effect=ValueError('monitor resolver')):
            with self.assertRaises(AudioError) as cm:
                cap.resolve_capture_monitor_plan('ds-sink')
        self.assertIn('monitor resolver', str(cm.exception))

        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=2):
            with self.assertRaises(AudioError) as cm:
                cap.resolve_capture_monitor_plan('usb-DualSense-controller')
        self.assertIn('无法以 4 声道', str(cm.exception))
        self.assertIn('拒绝 2 声道下混', str(cm.exception))

    def test_target_mismatch_is_rejected(self):
        with mock.patch.object(audio, 'resolve_monitor_plan',
                               return_value=audio.MonitorPlan(
                                   'other-sink', 2, None, False)):
            with self.assertRaises(AudioError) as cm:
                cap.resolve_capture_monitor_plan('ds-sink')
        self.assertIn('采集目标解析不一致', str(cm.exception))


class OpenPulsePolicyTests(unittest.TestCase):
    def test_uses_resolved_target_not_default_sink(self):
        tuning = AudioTuning(capture_sink='config-sink')
        tap = mock.Mock(channels=2)
        with mock.patch.object(audio, 'MonitorTap',
                               return_value=tap) as ctor, \
                mock.patch.object(audio, 'pulse_sink_channels',
                                  return_value=2):
            got = cap.open_pulse_monitor_policy(
                mock.Mock(), 'engine-sink', tuning,
                default_sink='other-default')
        self.assertIs(got, tap)
        self.assertEqual(ctor.call_args.kwargs['source'],
                         'config-sink.monitor')
        self.assertEqual(tap.target, 'config-sink')
        self.assertEqual(tap.capture_mode, 'pulse')
        ctor.assert_called_once_with(
            source='config-sink.monitor', channels=2, backend='parec',
            fallback=False, channel_map=None)
        tap.start.assert_called_once_with()

    def test_normalizes_monitor_suffix_and_plan_target(self):
        tap = mock.Mock(channels=4)
        with mock.patch.object(audio, 'MonitorTap',
                               return_value=tap) as ctor, \
                mock.patch.object(audio, 'pulse_sink_channels',
                                  return_value=4):
            got = cap.open_pulse_monitor_policy(
                mock.Mock(), 'usb-DualSense.monitor.monitor', AudioTuning(),
                default_sink='desk-sink')
        self.assertIs(got, tap)
        ctor.assert_called_once_with(
            source='usb-DualSense.monitor', channels=4, backend='parec',
            fallback=False,
            channel_map=audio.DEFAULT_4CH_CHANNEL_MAP)
        self.assertEqual(tap.target, 'usb-DualSense')
        self.assertEqual(tap.capture_mode, 'pulse')

    def test_missing_target_raises_legacy_error(self):
        with self.assertRaises(AudioError) as cm:
            cap.open_pulse_monitor_policy(
                mock.Mock(), None, None, default_sink='')
        self.assertIn('无法确定默认输出 sink', str(cm.exception))

    def test_nondefault_tuning_is_forwarded(self):
        tuning = AudioTuning(capture_latency_ms=40,
                             capture_process_time_ms=15)
        tap = mock.Mock(channels=2)
        with mock.patch.object(audio, 'MonitorTap',
                               return_value=tap) as ctor, \
                mock.patch.object(audio, 'pulse_sink_channels',
                                  return_value=2):
            cap.open_pulse_monitor_policy(
                mock.Mock(), 'sink', tuning, default_sink='sink')
        kwargs = ctor.call_args.kwargs
        self.assertEqual(kwargs['latency_ms'], 40)
        self.assertEqual(kwargs['process_time_ms'], 15)

    def test_failure_closes_and_does_not_expose_attributes(self):
        tap = mock.Mock(channels=2)
        tap.start.side_effect = AudioError('parec boom')
        with mock.patch.object(audio, 'MonitorTap', return_value=tap), \
                mock.patch.object(audio, 'pulse_sink_channels',
                                  return_value=2):
            with self.assertRaises(AudioError) as cm:
                cap.open_pulse_monitor_policy(
                    mock.Mock(), 'sink', None, default_sink='sink')
        self.assertIn('parec boom', str(cm.exception))
        tap.close.assert_called_once_with()
        self.assertNotIn('capture_mode', tap.__dict__)
        self.assertNotIn('target', tap.__dict__)

    def test_close_error_is_swallowed_original_reraised(self):
        tap = mock.Mock(channels=2)
        original = AudioError('start failed')
        tap.start.side_effect = original
        tap.close.side_effect = RuntimeError('close failed')
        with mock.patch.object(audio, 'MonitorTap', return_value=tap), \
                mock.patch.object(audio, 'pulse_sink_channels',
                                  return_value=2):
            with self.assertRaises(AudioError) as cm:
                cap.open_pulse_monitor_policy(
                    mock.Mock(), 'sink', None, default_sink='sink')
        self.assertIs(cm.exception, original)
        tap.close.assert_called_once_with()


class OpenPurePipewireMonitorTests(unittest.TestCase):
    def test_dualsense_four_channel_plan_and_kwargs(self):
        tap = mock.Mock(channels=4)
        tuning = AudioTuning(capture_sink='usb-DualSense-node',
                             capture_latency_ms=35,
                             capture_process_time_ms=12)
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='desk-default'), \
                mock.patch.object(
                    audio, 'pw_sink_layout',
                    return_value=_layout(4, 'FL,FR,RL,RR',
                                         'usb-DualSense-node')) as layout, \
                mock.patch.object(audio, 'MonitorTap',
                                  return_value=tap) as ctor:
            got = cap.open_pure_pipewire_monitor(
                mock.Mock(), 'engine-node', tuning)
        self.assertIs(got, tap)
        layout.assert_called_once_with('usb-DualSense-node')
        ctor.assert_called_once_with(
            source='usb-DualSense-node', channels=4, backend='pwcat',
            fallback=False, channel_map=cap.PURE_PW_4CH_CHANNEL_MAP,
            pure_pipewire=True, latency_ms=35, process_time_ms=12)
        tap.start.assert_called_once_with()
        self.assertEqual(tap.capture_mode, 'pipewire')
        self.assertEqual(tap.target, 'usb-DualSense-node')

    def test_non_dualsense_two_channel_and_unknown_layout(self):
        tap = mock.Mock(channels=2)
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='desk-node'), \
                mock.patch.object(
                    audio, 'pw_sink_layout',
                    return_value=_layout(2, 'FL,FR', 'desk-node')), \
                mock.patch.object(audio, 'MonitorTap',
                                  return_value=tap) as ctor:
            cap.open_pure_pipewire_monitor(mock.Mock(), None, None)
        ctor.assert_called_once_with(
            source='desk-node', channels=2, backend='pwcat', fallback=False,
            channel_map='FL,FR', pure_pipewire=True, latency_ms=20,
            process_time_ms=10)
        self.assertEqual(tap.capture_mode, 'pipewire')
        self.assertEqual(tap.target, 'desk-node')

        for layout in (_layout(None),
                       _layout(2, None, 'usb-DualSense-node'),
                       _layout(3, 'FL,FR,FC', 'usb-DualSense-node')):
            with self.subTest(layout=layout):
                with mock.patch.object(audio, 'pw_default_sink',
                                       return_value='usb-DualSense-node'), \
                        mock.patch.object(audio, 'pw_sink_layout',
                                          return_value=layout), \
                        mock.patch.object(audio, 'MonitorTap') as ctor:
                    with self.assertRaises(AudioError) as cm:
                        cap.open_pure_pipewire_monitor(
                            mock.Mock(), None, None)
                self.assertIn('无法以 4 声道采集系统监听',
                              str(cm.exception))
                self.assertIn('拒绝 2 声道下混', str(cm.exception))
                ctor.assert_not_called()

    def test_unresolved_target_raises_and_layout_not_called(self):
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value=None), \
                mock.patch.object(audio, 'pw_sink_layout') as layout:
            with self.assertRaises(AudioError) as cm:
                cap.open_pure_pipewire_monitor(
                    mock.Mock(), None, AudioTuning())
        self.assertIn('monitor_target_unresolved', str(cm.exception))
        layout.assert_not_called()

    def test_failure_cleanup_and_attrs_only_after_success(self):
        tap = mock.Mock(channels=2)
        original = AudioError('pw-cat failed')
        tap.start.side_effect = original
        tap.close.side_effect = RuntimeError('close failed')
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='desk-node'), \
                mock.patch.object(audio, 'pw_sink_layout',
                                  return_value=_layout(2, 'FL,FR')), \
                mock.patch.object(audio, 'MonitorTap', return_value=tap):
            with self.assertRaises(AudioError) as cm:
                cap.open_pure_pipewire_monitor(
                    mock.Mock(), None, AudioTuning())
        self.assertIs(cm.exception, original)
        tap.close.assert_called_once_with()
        self.assertNotIn('capture_mode', tap.__dict__)
        self.assertNotIn('target', tap.__dict__)

    def test_capture_sink_overrides_engine_and_pw_default(self):
        tap = mock.Mock(channels=2)
        tuning = AudioTuning(capture_sink='config-node')
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-default'), \
                mock.patch.object(audio, 'pw_sink_layout',
                                  return_value=_layout(2, 'FL,FR')) as layout, \
                mock.patch.object(audio, 'MonitorTap',
                                  return_value=tap):
            cap.open_pure_pipewire_monitor(
                mock.Mock(), 'engine-node', tuning)
        layout.assert_called_once_with('config-node')
        self.assertEqual(tap.target, 'config-node')


class LegacyPositionalSignatureCompatibilityTests(unittest.TestCase):
    def test_public_helpers_keep_legacy_probe_first_signatures(self):
        pure = list(inspect.signature(
            cap.open_pure_pipewire_monitor).parameters.values())
        self.assertEqual(
            [(p.name, p.kind, p.default) for p in pure],
            [('probe', inspect.Parameter.POSITIONAL_OR_KEYWORD,
              inspect.Parameter.empty),
             ('sink', inspect.Parameter.POSITIONAL_OR_KEYWORD, None),
             ('tuning', inspect.Parameter.POSITIONAL_OR_KEYWORD, None)])
        pulse = list(inspect.signature(
            cap.open_pulse_monitor_policy).parameters.values())
        self.assertEqual(
            [(p.name, p.kind, p.default) for p in pulse],
            [('probe', inspect.Parameter.POSITIONAL_OR_KEYWORD,
              inspect.Parameter.empty),
             ('sink', inspect.Parameter.POSITIONAL_OR_KEYWORD, None),
             ('tuning', inspect.Parameter.POSITIONAL_OR_KEYWORD, None),
             ('default_sink', inspect.Parameter.KEYWORD_ONLY, ''),
             ('sink_channels_fn', inspect.Parameter.KEYWORD_ONLY, None)])

    def test_legacy_probe_sink_tuning_positional_calls_bind_correctly(self):
        probe = object()
        tuning = AudioTuning(capture_sink='config-sink')
        tap = mock.Mock(channels=2)
        with mock.patch.object(audio, 'MonitorTap',
                               return_value=tap) as ctor, \
                mock.patch.object(audio, 'pulse_sink_channels',
                                  return_value=2):
            got = cap.open_pulse_monitor_policy(
                probe, 'engine-sink', tuning,
                default_sink='other-default')
        self.assertIs(got, tap)
        ctor.assert_called_once_with(
            source='config-sink.monitor', channels=2, backend='parec',
            fallback=False, channel_map=None)

        # Two-argument legacy (probe, sink) call must not bind probe as sink.
        tap2 = mock.Mock(channels=2)
        with mock.patch.object(audio, 'MonitorTap',
                               return_value=tap2) as ctor, \
                mock.patch.object(audio, 'pulse_sink_channels',
                                  return_value=2):
            cap.open_pulse_monitor_policy(
                probe, 'engine-sink', default_sink='other-default')
        self.assertEqual(ctor.call_args.kwargs['source'],
                         'engine-sink.monitor')
        self.assertEqual(tap2.target, 'engine-sink')

        pw_tap = mock.Mock(channels=2)
        tuning_pw = AudioTuning(capture_sink='config-node')
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-default'), \
                mock.patch.object(
                    audio, 'pw_sink_layout',
                    return_value=_layout(2, 'FL,FR', 'config-node')) as layout, \
                mock.patch.object(audio, 'MonitorTap',
                                  return_value=pw_tap):
            got = cap.open_pure_pipewire_monitor(
                probe, 'engine-node', tuning_pw)
        self.assertIs(got, pw_tap)
        layout.assert_called_once_with('config-node')
        self.assertEqual(pw_tap.target, 'config-node')

        pw_tap2 = mock.Mock(channels=2)
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-default'), \
                mock.patch.object(
                    audio, 'pw_sink_layout',
                    return_value=_layout(2, 'FL,FR', 'engine-node')), \
                mock.patch.object(audio, 'MonitorTap',
                                  return_value=pw_tap2):
            cap.open_pure_pipewire_monitor(probe, 'engine-node')
        self.assertEqual(pw_tap2.target, 'engine-node')

    def test_legacy_none_none_positional_calls_still_resolve_defaults(self):
        pw_tap = mock.Mock(channels=2)
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='desk-node'), \
                mock.patch.object(
                    audio, 'pw_sink_layout',
                    return_value=_layout(2, 'FL,FR', 'desk-node')), \
                mock.patch.object(audio, 'MonitorTap',
                                  return_value=pw_tap):
            got = cap.open_pure_pipewire_monitor(None, None)
        self.assertIs(got, pw_tap)
        self.assertEqual(pw_tap.target, 'desk-node')

        pulse_tap = mock.Mock(channels=2)
        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=2), \
                mock.patch.object(audio, 'MonitorTap',
                                  return_value=pulse_tap):
            got = cap.open_pulse_monitor_policy(
                None, None, default_sink='desk-default')
        self.assertIs(got, pulse_tap)
        self.assertEqual(pulse_tap.target, 'desk-default')


class SharedHelpersTests(unittest.TestCase):
    def test_resolve_monitor_target_is_single_open_refresh_expression(self):
        tuning = AudioTuning(capture_sink='cfg')
        args = dict(engine_sink='eng', routing_default='rout',
                    pw_default='pw')
        for mode in ('pulse', 'pipewire'):
            self.assertEqual(
                cap.resolve_monitor_target(mode, tuning, **args), 'cfg')
            self.assertEqual(
                cap.resolve_monitor_target(mode, None, **args), 'eng')
        self.assertFalse(hasattr(cap, 'capture_default_sink'))

    def test_monitor_plan_for_mode_pulse_and_pipewire(self):
        with mock.patch.object(audio, 'pulse_sink_channels',
                               return_value=4):
            plan = cap.monitor_plan_for_mode(
                'pulse', 'usb-DualSense')
        self.assertEqual(plan.target, 'usb-DualSense')
        self.assertEqual(plan.channels, 4)
        self.assertEqual(plan.channel_map, audio.DEFAULT_4CH_CHANNEL_MAP)

        with mock.patch.object(
                audio, 'pw_sink_layout',
                return_value=_layout(4, 'FL,FR,RL,RR',
                                     'usb-DualSense-node')):
            plan = cap.monitor_plan_for_mode(
                'pipewire', 'usb-DualSense-node')
        self.assertEqual(plan.target, 'usb-DualSense-node')
        self.assertEqual(plan.channels, 4)
        self.assertEqual(plan.channel_map, cap.PURE_PW_4CH_CHANNEL_MAP)

    def test_policy_matrix_backend_capabilities(self):
        from ds5.audio_backend import (
            AudioBackend, AlsaBackend, PipeWireBackend, PulseBackend)
        from ds5.audio_probe import AudioProbe, Capability

        def probe(monitor_ok=True, pw_ok=True):
            caps = {
                'monitor': Capability(monitor_ok, 'pulse-reason'),
                'monitor_pipewire': Capability(pw_ok, 'pw-reason'),
                'output': Capability(False, 'out'),
                'virtual_mic': Capability(False, 'mic'),
            }
            return AudioProbe(server='pipewire',
                              tools={}, capabilities=caps)

        p = probe(True, False)
        for backend in (AudioBackend(p), PulseBackend(p), PipeWireBackend(p),
                        AlsaBackend(p)):
            self.assertTrue(backend.monitor_policy_capability('legacy').ok)
            self.assertTrue(backend.monitor_policy_capability('pulse').ok)
            self.assertFalse(
                backend.monitor_policy_capability('pipewire').ok)
            self.assertTrue(backend.monitor_policy_capability('auto').ok)

        p2 = probe(False, True)
        for backend in (AudioBackend(p2), PulseBackend(p2)):
            cap_legacy = backend.monitor_policy_capability('legacy')
            self.assertFalse(cap_legacy.ok)
            self.assertEqual(cap_legacy.reason, 'pulse-reason')
            cap_pw = backend.monitor_policy_capability('pipewire')
            self.assertTrue(cap_pw.ok)
            self.assertEqual(cap_pw.reason, 'pw-reason')
            cap_auto = backend.monitor_policy_capability('auto')
            self.assertTrue(cap_auto.ok)
            self.assertEqual(cap_auto.reason, 'pw-reason')

        p3 = probe(False, False)
        cap_auto = PulseBackend(p3).monitor_policy_capability('auto')
        self.assertFalse(cap_auto.ok)
        self.assertIn('pulse-reason', cap_auto.reason)
        self.assertIn('pw-reason', cap_auto.reason)

    def test_alsa_policy_keeps_legacy_errors(self):
        from ds5.audio_backend import AlsaBackend
        from ds5.audio_probe import AudioProbe, Capability
        p = AudioProbe(server='alsa', capabilities={
            'monitor': Capability(False, 'no server monitor'),
            'monitor_pipewire': Capability(False, 'no pipewire'),
        })
        backend = AlsaBackend(p)
        for policy in ('legacy', 'auto', 'pulse', 'pipewire'):
            with self.subTest(policy=policy):
                with mock.patch.object(backend, 'open_monitor',
                                       side_effect=AudioError(
                                           'no server monitor')) as old:
                    with self.assertRaises(AudioError) as cm:
                        backend.open_monitor_policy(
                            policy=policy, tuning=AudioTuning())
                self.assertIn('no server monitor', str(cm.exception))
                old.assert_called_once_with(None)


if __name__ == '__main__':
    unittest.main()
