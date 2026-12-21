"""Tests for ds5.audio_backend and Pulse/libpulse-agnostic audio helpers."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import audio_backend as ab  # noqa: E402
from ds5 import mic as mic_mod  # noqa: E402
from ds5.audio import AudioError, PwOut  # noqa: E402
from ds5.audio_backend import (  # noqa: E402
    AlsaBackend,
    PipeWireBackend,
    PulseBackend,
    select_backend,
)
from ds5.audio_probe import AudioProbe, Capability  # noqa: E402
from ds5.mic import MicBridge  # noqa: E402


def _probe(server='pipewire-pulse', *, pulse=True, local=True,
           pipewire=False, raw=False, tools=(), failed=(),
           reason='不可用'):
    tool_map = {name: name in tools for name in (
        'pactl', 'parec', 'pacat', 'pw-cli', 'pw-dump', 'pw-cat')}
    caps = {}
    for name in ('output', 'monitor', 'virtual_mic', 'volume'):
        ok = name not in failed
        if reason == 'all-unavailable':
            ok = False
        caps[name] = Capability(ok, '可用' if ok else reason)
    return AudioProbe(
        server=server, pulse_connected=pulse, pulse_local=local,
        pipewire_connected=pipewire, pw_cat_raw=raw, tools=tool_map,
        capabilities=caps)


class SelectBackendTests(unittest.TestCase):
    def test_local_pulse_wins_even_when_pipewire_is_present(self):
        probe = _probe(tools=('pactl', 'parec', 'pacat', 'pw-dump',
                              'pw-cat'), pipewire=True, raw=True)
        self.assertIsInstance(select_backend(probe=probe), PulseBackend)

    def test_remote_pulse_does_not_select_pulse_backend(self):
        probe = _probe(pulse=True, local=False,
                       tools=('pactl', 'parec', 'pacat'))
        self.assertIsInstance(select_backend(probe=probe), AlsaBackend)
        probe = _probe(server='pipewire', pulse=False, local=False,
                       pipewire=True, raw=True,
                       tools=('pw-dump', 'pw-cat'))
        self.assertIsInstance(select_backend(probe=probe), PipeWireBackend)

    def test_pure_pipewire_requires_raw_pwcat(self):
        probe = _probe(server='pipewire', pulse=False, local=False,
                       pipewire=True, raw=True,
                       tools=('pw-dump', 'pw-cat'))
        self.assertIsInstance(select_backend(probe=probe), PipeWireBackend)
        probe = _probe(server='pipewire', pulse=False, local=False,
                       pipewire=True, raw=False,
                       tools=('pw-dump', 'pw-cat'))
        self.assertIsInstance(select_backend(probe=probe), AlsaBackend)

    def test_no_server_selects_alsa_backend(self):
        probe = _probe(server='alsa', pulse=False, local=False,
                       tools=(), reason='all-unavailable')
        self.assertIsInstance(select_backend(probe=probe), AlsaBackend)

    def test_pulse_listing_failure_skips_pulse_backend(self):
        probe = _probe(tools=('pactl', 'parec', 'pacat'))
        probe = AudioProbe(
            server=probe.server, pulse_connected=True, pulse_local=True,
            pulse_list_ok=False, tools=probe.tools,
            capabilities=probe.capabilities)
        self.assertIsInstance(select_backend(probe=probe), AlsaBackend)


class PulseEndpointDiscoveryTests(unittest.TestCase):
    def _run_pactl(self, sinks=None, sources=None):
        sinks = sinks or []
        sources = sources or []

        def fake_run(cmd, timeout=3.0, **kwargs):
            if cmd[:2] == ['pactl', '-f'] and cmd[-1] in ('sinks', 'sources'):
                kind = cmd[-1]
                if kind == 'sinks':
                    return 0, json.dumps(sinks), ''
                if kind == 'sources':
                    return 0, json.dumps(sources), ''
            return 1, '', 'unexpected'
        return fake_run

    def test_matches_sink_by_pulseaudio_alsa_card_property(self):
        card = {'id': 'Controller', 'index': 4, 'name': 'DualSense'}
        sink = {
            'name': 'alsa_output.usb-Sony_DualSense-00.analog',
            'description': 'DualSense',
            'properties': {'alsa.card': '4', 'alsa.card_name': 'DualSense',
                           'device.description': 'DualSense'},
        }
        virtual = {
            'name': 'ds5-mic-dn',
            'description': 'DualSense_denoised_microphone',
            'properties': {'device.description': 'DualSense'},
        }
        with mock.patch.object(audio, '_run_cmd',
                               side_effect=self._run_pactl(
                                   sinks=[sink, virtual])):
            self.assertEqual(audio.find_pulse_sink_for_card(card), sink['name'])

    def test_ambiguous_matching_card_returns_none(self):
        card = {'index': 2, 'id': 'Controller'}
        sinks = [
            {'name': 's1', 'properties': {'alsa.card': '2'}},
            {'name': 's2', 'properties': {'alsa.card': '2'}},
        ]
        with mock.patch.object(audio, '_run_cmd',
                               side_effect=self._run_pactl(sinks=sinks)):
            self.assertIsNone(audio.find_pulse_sink_for_card(card))

    def test_source_excludes_monitor_and_virtual_mic(self):
        card = {'index': 4, 'id': 'Controller'}
        sources = [
            {'name': 'ds5-mic-dn.monitor',
             'properties': {'alsa.card': '4', 'device.class': 'monitor'}},
            {'name': 'alsa_output.usb-DualSense.monitor',
             'properties': {'alsa.card': '4', 'device.class': 'monitor'}},
            {'name': 'alsa_input.usb-DualSense.mic',
             'description': 'DualSense microphone',
             'properties': {'alsa.card': '4', 'device.class': 'sound'}},
            {'name': 'ds5-mic-dn',
             'description': 'DualSense denoised microphone',
             'properties': {'alsa.card': '4'}},
        ]
        with mock.patch.object(audio, '_run_cmd',
                               side_effect=self._run_pactl(sources=sources)):
            self.assertEqual(audio.find_pulse_source_for_card(card),
                             'alsa_input.usb-DualSense.mic')

    def test_unique_text_fallback_when_props_missing(self):
        card = {'index': 4, 'id': 'Controller'}
        sinks = [{'name': 'alsa_output.usb-DualSense.sink',
                  'description': 'DualSense sink', 'properties': {}}]
        with mock.patch.object(audio, '_run_cmd',
                               side_effect=self._run_pactl(sinks=sinks)):
            self.assertEqual(audio.find_pulse_sink_for_card(card),
                             sinks[0]['name'])

    def test_sink_channels_from_channel_map_and_spec(self):
        def fake_run(cmd, timeout=3.0, **kwargs):
            if cmd == ['pactl', '-f', 'json', 'list', 'sinks']:
                return 0, json.dumps([
                    {'name': 'four', 'channel_map':
                        'front-left,front-right,rear-left,rear-right'},
                    {'name': 'two', 'sample_specification':
                        'float32le 2ch 48000Hz'},
                    {'name': 'props', 'properties': {'audio.channels': '6'}},
                ]), ''
            return 1, '', ''

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            self.assertEqual(audio.pulse_sink_channels('four'), 4)
            self.assertEqual(audio.pulse_sink_channels('two'), 2)
            self.assertEqual(audio.pulse_sink_channels('props'), 6)
            self.assertEqual(audio.pulse_sink_channels('missing'), 2)


class PulseVirtualSinkTests(unittest.TestCase):
    def test_load_confirm_and_idempotent_close(self):
        state = {'loaded': False, 'module': None, 'unloaded': []}

        def fake_run(cmd, timeout=3.0, **kwargs):
            if cmd[:2] == ['pactl', '-f'] and cmd[-1] == 'sinks':
                if state['loaded']:
                    return 0, json.dumps([
                        {'name': 'ds5-mic-dn',
                         'owner_module': state['module'],
                         'properties': {}}]), ''
                return 0, '[]', ''
            if cmd[:3] == ['pactl', 'load-module', 'module-null-sink']:
                state['loaded'] = True
                state['module'] = 77
                self.assertIn('sink_name=ds5-mic-dn', cmd[3])
                self.assertIn('channels=2', cmd[3])
                self.assertIn('channel_map=front-left,front-right', cmd[3])
                self.assertIn('DualSense_denoised_microphone', cmd[3])
                return 0, '77\n', ''
            if cmd[:3] == ['pactl', 'unload-module', '77']:
                state['loaded'] = False
                state['unloaded'].append(77)
                return 0, '', ''
            if cmd[:4] == ['pactl', 'list', 'short', 'modules']:
                if state['loaded']:
                    return (0, '77\tmodule-null-sink\t'
                               'sink_name=ds5-mic-dn rate=48000 channels=2\n', '')
                return 0, '', ''
            if cmd[:3] == ['pactl', 'list', 'short']:
                kind = cmd[3]
                if state['loaded'] and kind == 'sinks':
                    return 0, '1\tds5-mic-dn\tPipeWire\n', ''
                if state['loaded'] and kind == 'sources':
                    return 0, '2\tds5-mic-dn.monitor\tPipeWire\n', ''
                return 0, '', ''
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run), \
                mock.patch.object(audio.time, 'sleep'):
            handle = audio.create_pulse_null_sink(
                'ds5-mic-dn', description='DualSense denoised microphone',
                timeout=0.5)
            self.assertEqual(handle.module_id, 77)
            self.assertIsInstance(handle, audio.PulseVirtualSink)
            handle.close()
            handle.close()
        self.assertEqual(state['unloaded'], [77])

    def test_stale_sink_is_unloaded_before_loading(self):
        calls = []
        state = {'stale': True, 'loaded': False}

        def fake_run(cmd, timeout=3.0, **kwargs):
            calls.append(list(cmd))
            if cmd[:2] == ['pactl', '-f'] and cmd[-1] == 'sinks':
                if state['stale']:
                    return 0, json.dumps([
                        {'name': 'ds5-mic-dn', 'owner_module': 42}]), ''
                return 0, '[]', ''
            if cmd[:3] == ['pactl', 'unload-module', '42']:
                state['stale'] = False
                return 0, '', ''
            if cmd[:3] == ['pactl', 'load-module', 'module-null-sink']:
                state['loaded'] = True
                return 0, '99\n', ''
            if cmd[:4] == ['pactl', 'list', 'short', 'modules']:
                if state['stale']:
                    return (0, '42\tmodule-null-sink\t'
                               'sink_name=ds5-mic-dn\n', '')
                return 0, '', ''
            if cmd[:3] == ['pactl', 'list', 'short']:
                if state['stale']:
                    return 0, '1\tds5-mic-dn\tPipeWire\n', ''
                if state['loaded'] and cmd[3] == 'sinks':
                    return 0, '2\tds5-mic-dn\tPipeWire\n', ''
                if state['loaded'] and cmd[3] == 'sources':
                    return 0, '3\tds5-mic-dn.monitor\tPipeWire\n', ''
                return 0, '', ''
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run), \
                mock.patch.object(audio.time, 'sleep'):
            handle = audio.create_pulse_null_sink('ds5-mic-dn', timeout=0.5)
        self.assertEqual(handle.module_id, 99)
        self.assertIn(['pactl', 'unload-module', '42'], calls)

    def test_missing_monitor_cleans_up_module_and_raises(self):
        unloaded = []

        def fake_run(cmd, timeout=3.0, **kwargs):
            if cmd[:2] == ['pactl', '-f'] and cmd[-1] == 'sinks':
                return 0, '[]', ''
            if cmd[:3] == ['pactl', 'load-module', 'module-null-sink']:
                return 0, '55\n', ''
            if cmd[:3] == ['pactl', 'unload-module', '55']:
                unloaded.append(55)
                return 0, '', ''
            if cmd[:3] == ['pactl', 'list', 'short']:
                if cmd[3] == 'sinks':
                    return 0, '1\tds5-mic-dn\tPipeWire\n', ''
                return 0, '', ''
            return 1, '', ''

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run), \
                mock.patch.object(audio.time, 'sleep'):
            with self.assertRaises(AudioError):
                audio.create_pulse_null_sink('ds5-mic-dn', timeout=0.05)
        self.assertEqual(unloaded, [55])

    def test_foreign_stale_module_is_not_unloaded(self):
        calls = []

        def fake_run(cmd, timeout=3.0, **kwargs):
            calls.append(list(cmd))
            if cmd[:2] == ['pactl', '-f'] and cmd[-1] == 'sinks':
                return 0, json.dumps([
                    {'name': 'ds5-mic-dn', 'owner_module': 42}]), ''
            if cmd[:4] == ['pactl', 'list', 'short', 'modules']:
                return 0, '42\tmodule-alsa-card\tdevice_id=0\n', ''
            return 0, '[]', ''

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            with self.assertRaises(AudioError):
                audio.create_pulse_null_sink('ds5-mic-dn', timeout=0.05)
        self.assertFalse(any(c[:2] == ['pactl', 'unload-module'] for c in calls))

    def test_pipewire_sentinel_owner_module_resolves_from_module_list(self):
        def fake_run(cmd, timeout=3.0, **kwargs):
            if cmd[:2] == ['pactl', '-f'] and cmd[-1] == 'sinks':
                return 0, json.dumps([{
                    'name': 'ds5-mic-dn',
                    'owner_module': 4294967295,
                    'properties': {},
                }]), ''
            if cmd == ['pactl', '-f', 'json', 'list', 'modules']:
                # pipewire-pulse JSON module samples carry no module index.
                return 0, json.dumps([{
                    'name': 'module-null-sink',
                    'argument': 'sink_name=ds5-mic-dn rate=48000 channels=2',
                }]), ''
            if cmd == ['pactl', 'list', 'short', 'modules']:
                return (0, '42\tmodule-null-sink\t'
                           'sink_name=ds5-mic-dn rate=48000 channels=2\n', '')
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            self.assertEqual(
                audio._pulse_module_id_for_sink('ds5-mic-dn'), 42)

    def test_pipewire_json_modules_with_index_are_recognized(self):
        def fake_run(cmd, timeout=3.0, **kwargs):
            if cmd == ['pactl', '-f', 'json', 'list', 'modules']:
                return 0, json.dumps([{
                    'index': 536870916,
                    'name': 'module-null-sink',
                    'argument': 'sink_name=ds5-mic-dn channels=2',
                }]), ''
            if cmd == ['pactl', 'list', 'short', 'modules']:
                return 1, '', 'unavailable'
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            self.assertTrue(audio._pulse_module_is_null_sink(
                536870916, 'ds5-mic-dn'))

    def test_pipewire_sentinel_stale_sink_is_unloaded_and_replaced(self):
        state = {'stale': True, 'loaded': False}
        unloaded = []

        def fake_run(cmd, timeout=3.0, **kwargs):
            if cmd[:2] == ['pactl', '-f'] and cmd[-1] == 'sinks':
                if state['stale']:
                    return 0, json.dumps([{
                        'name': 'ds5-mic-dn',
                        'owner_module': 4294967295,
                        'properties': {},
                    }]), ''
                if state['loaded']:
                    return 0, json.dumps([{
                        'name': 'ds5-mic-dn',
                        'owner_module': 99,
                        'properties': {'pulse.module.id': '99'},
                    }]), ''
                return 0, '[]', ''
            if cmd == ['pactl', '-f', 'json', 'list', 'modules']:
                return 0, json.dumps([{
                    'name': 'module-null-sink',
                    'argument': 'sink_name=ds5-mic-dn channels=2',
                }]), ''
            if cmd == ['pactl', 'list', 'short', 'modules']:
                if state['stale']:
                    return (0, '42\tmodule-null-sink\t'
                               'sink_name=ds5-mic-dn channels=2\n', '')
                if state['loaded']:
                    return (0, '99\tmodule-null-sink\t'
                               'sink_name=ds5-mic-dn channels=2\n', '')
                return 0, '', ''
            if cmd[:3] == ['pactl', 'load-module', 'module-null-sink']:
                state['loaded'] = True
                return 0, '99\n', ''
            if cmd[:3] == ['pactl', 'unload-module', '42']:
                state['stale'] = False
                unloaded.append(42)
                return 0, '', ''
            if cmd[:3] == ['pactl', 'unload-module', '99']:
                state['loaded'] = False
                unloaded.append(99)
                return 0, '', ''
            if cmd[:3] == ['pactl', 'list', 'short']:
                if state['stale'] and cmd[3] == 'sinks':
                    return 0, '1\tds5-mic-dn\tPipeWire\n', ''
                if state['loaded'] and cmd[3] == 'sinks':
                    return 0, '2\tds5-mic-dn\tPipeWire\n', ''
                if state['loaded'] and cmd[3] == 'sources':
                    return 0, '3\tds5-mic-dn.monitor\tPipeWire\n', ''
                return 0, '', ''
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run), \
                mock.patch.object(audio.time, 'sleep'):
            handle = audio.create_pulse_null_sink('ds5-mic-dn', timeout=0.5)
            self.assertEqual(handle.module_id, 99)
            handle.close()
        self.assertEqual(unloaded, [42, 99])

    def test_text_listing_fallback_when_json_unavailable(self):
        calls = []

        def fake_run(cmd, timeout=3.0, **kwargs):
            calls.append(list(cmd))
            if cmd[:2] == ['pactl', '-f'] and cmd[-1] == 'sinks':
                return 1, '', 'unknown option'
            if cmd == ['pactl', 'list', 'sinks']:
                return 0, (
                    'Sink #52\n'
                    '\tName: alsa_output.usb-DualSense-00.analog\n'
                    '\tDescription: DualSense\n'
                    '\tSample Specification: float32le 4ch 48000Hz\n'
                    '\tChannel Map: front-left,front-right,rear-left,rear-right\n'
                    '\tOwner Module: 7\n'
                    '\tMute: no\n'
                    '\tVolume: front-left: 65536 / 50% / -18 dB, '
                    'front-right: 65536 / 50% / -18 dB\n'
                    '\tProperties:\n'
                    '\t\talsa.card = "4"\n'
                    '\t\talsa.card_name = "DualSense"\n'
                    '\t\tdevice.description = "DualSense"\n'), ''
            return 1, '', ''

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            items = audio._pactl_json_items('sinks')
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]['name'],
                             'alsa_output.usb-DualSense-00.analog')
            self.assertEqual(items[0]['properties']['alsa.card'], '4')
            self.assertEqual(audio.pulse_sink_channels(
                'alsa_output.usb-DualSense-00.analog'), 4)
            self.assertEqual(audio.find_pulse_sink_for_card(
                {'index': 4, 'id': 'Controller'}),
                'alsa_output.usb-DualSense-00.analog')
            self.assertEqual(audio.sink_volume(
                'alsa_output.usb-DualSense-00.analog')[0], 0.5)
        self.assertIn(['pactl', 'list', 'sinks'], calls)


class PulseBackendTests(unittest.TestCase):
    def setUp(self):
        self.probe = _probe(tools=(
            'pactl', 'parec', 'pacat', 'pw-cli', 'pw-dump', 'pw-cat'),
            pipewire=True, raw=True)
        self.backend = PulseBackend(self.probe)

    def test_open_output_uses_pacat_transport_and_keeps_user_volume(self):
        out = mock.Mock()
        out.sink = 'ds-sink'
        with mock.patch.object(audio, 'PwOut', return_value=out) as pwout, \
                mock.patch.object(self.backend, 'set_sink_volume') as setvol:
            got = self.backend.open_output({'index': 4}, 'ds-sink')
        self.assertIs(got, out)
        pwout.assert_called_once_with('ds-sink', transport='pulse')
        out.open.assert_called_once_with()
        setvol.assert_not_called()

    def test_open_output_falls_back_to_alsa_and_closes_failed_pulse(self):
        pulse_out = mock.Mock()
        pulse_out.open.side_effect = AudioError('pacat failed')
        alsa_out = mock.Mock()
        with mock.patch.object(audio, 'PwOut', return_value=pulse_out), \
                mock.patch.object(audio, 'AlsaOut', return_value=alsa_out) as alsa:
            got = self.backend.open_output({'index': 7}, 'ds-sink')
        self.assertIs(got, alsa_out)
        pulse_out.close.assert_called_once_with()
        alsa.assert_called_once_with(card=7)
        alsa_out.open.assert_called_once_with()

    def test_open_monitor_uses_four_channels_only_for_dualsense_default(self):
        tap = mock.Mock()
        tap.channels = 4
        with mock.patch.object(audio, 'MonitorTap', return_value=tap) as ctor, \
                mock.patch.object(self.backend, 'default_sink',
                                  return_value='usb-DualSense-controller'), \
                mock.patch.object(self.backend, 'sink_channels',
                                  return_value=4):
            self.assertIs(
                self.backend.open_monitor('usb-DualSense-controller'), tap)
        ctor.assert_called_once_with(
            source='usb-DualSense-controller.monitor', channels=4,
            backend='parec', fallback=False,
            channel_map='front-left,front-right,rear-left,rear-right')
        tap.start.assert_called_once_with()

        tap2 = mock.Mock()
        tap2.channels = 2
        with mock.patch.object(audio, 'MonitorTap', return_value=tap2) as ctor, \
                mock.patch.object(self.backend, 'default_sink',
                                  return_value='desk-sink'), \
                mock.patch.object(self.backend, 'sink_channels',
                                  return_value=2):
            self.backend.open_monitor('ds-sink')
        ctor.assert_called_once_with(
            source='desk-sink.monitor', channels=2, backend='parec',
            fallback=False)

    def test_open_monitor_uses_two_channels_for_non_dualsense_high_channel_sink(
            self):
        for detected in (4, 6):
            tap = mock.Mock()
            tap.channels = 2
            with mock.patch.object(audio, 'MonitorTap', return_value=tap) as ctor, \
                    mock.patch.object(self.backend, 'default_sink',
                                      return_value='hdmi-sink'), \
                    mock.patch.object(self.backend, 'sink_channels',
                                      return_value=detected):
                self.assertIs(self.backend.open_monitor('ds-sink'), tap)
            ctor.assert_called_once_with(
                source='hdmi-sink.monitor', channels=2, backend='parec',
                fallback=False)
            self.assertNotIn('channel_map', ctor.call_args.kwargs)

    def test_open_monitor_sink_none_uses_shared_target_and_channel_plan(self):
        tap = mock.Mock()
        tap.channels = 4
        with mock.patch.object(audio, 'MonitorTap', return_value=tap) as ctor, \
                mock.patch.object(self.backend, 'default_sink',
                                  return_value='dualsense-usb'), \
                mock.patch.object(self.backend, 'sink_channels',
                                  return_value=4):
            self.assertIs(self.backend.open_monitor(None), tap)
        ctor.assert_called_once_with(
            source='dualsense-usb.monitor', channels=4, backend='parec',
            fallback=False,
            channel_map='front-left,front-right,rear-left,rear-right')

        tap2 = mock.Mock()
        tap2.channels = 2
        with mock.patch.object(audio, 'MonitorTap', return_value=tap2) as ctor, \
                mock.patch.object(self.backend, 'default_sink',
                                  return_value='hdmi-7.1'), \
                mock.patch.object(self.backend, 'sink_channels',
                                  return_value=8):
            self.backend.open_monitor(None)
        ctor.assert_called_once_with(
            source='hdmi-7.1.monitor', channels=2, backend='parec',
            fallback=False)
        self.assertNotIn('channel_map', ctor.call_args.kwargs)

    def test_open_monitor_refuses_two_channel_downmix_for_dualsense_sink(self):
        with mock.patch.object(audio, 'MonitorTap') as ctor, \
                mock.patch.object(self.backend, 'default_sink',
                                  return_value='usb-DualSense-controller'), \
                mock.patch.object(self.backend, 'sink_channels',
                                  return_value=2):
            with self.assertRaises(AudioError) as ctx:
                self.backend.open_monitor('usb-DualSense-controller')
        ctor.assert_not_called()
        self.assertIn('4 声道', str(ctx.exception))

    def test_open_monitor_four_channel_failure_does_not_retry_two_channel(self):
        tap = mock.Mock()
        tap.start.side_effect = AudioError('parec 4ch failed')
        with mock.patch.object(audio, 'MonitorTap',
                               return_value=tap) as ctor, \
                mock.patch.object(self.backend, 'default_sink',
                                  return_value='usb-DualSense-controller'), \
                mock.patch.object(self.backend, 'sink_channels',
                                  return_value=4):
            with self.assertRaises(AudioError):
                self.backend.open_monitor('usb-DualSense-controller')
        ctor.assert_called_once()
        tap.start.assert_called_once()

    def test_list_sinks_and_set_default_sink_use_pactl(self):
        calls = []

        def fake_run(cmd, timeout=3.0, **kwargs):
            calls.append(list(cmd))
            if cmd == ['pactl', 'list', 'short', 'sinks']:
                return 0, ('1\tbuiltin-sink\tPipeWire\ts16le 2ch\tRUNNING\n'
                           '2\tds-sink\tPipeWire\ts16le 4ch\tSUSPENDED\n'), ''
            if cmd[:2] == ['pactl', 'set-default-sink']:
                return 0, '', ''
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            self.assertEqual(self.backend.list_sinks(),
                             ['builtin-sink', 'ds-sink'])
            self.assertTrue(self.backend.set_default_sink('builtin-sink'))
            self.assertTrue(audio.set_pulse_default_sink('builtin-sink'))
            self.assertFalse(audio.set_pulse_default_sink(''))
        self.assertIn(['pactl', 'set-default-sink', 'builtin-sink'], calls)
        self.assertEqual(calls.count(['pactl', 'set-default-sink',
                                      'builtin-sink']), 2)

    def test_open_monitor_without_default_sink_raises(self):
        with mock.patch.object(self.backend, 'default_sink', return_value=None):
            with self.assertRaises(AudioError):
                self.backend.open_monitor('ds-sink')

    def test_open_monitor_respects_capability_reason(self):
        probe = _probe(tools=('pactl', 'parec', 'pacat'),
                       failed=('monitor',), reason='cap-unavailable')
        backend = PulseBackend(probe)
        with self.assertRaises(AudioError) as ctx:
            backend.open_monitor('ds-sink')
        self.assertIn('cap-unavailable', str(ctx.exception))

    def test_create_virtual_sink_delegates_to_pulse_helper(self):
        handle = mock.Mock()
        with mock.patch.object(audio, 'create_pulse_null_sink',
                               return_value=handle) as create, \
                mock.patch.object(self.backend, 'default_sink',
                                  return_value='desk-sink'):
            got = self.backend.create_virtual_sink(
                'ds5-mic-dn', description='desc', channels=2)
        self.assertIs(got, handle)
        create.assert_called_once_with(
            'ds5-mic-dn', description='desc', channels=2)

    def test_create_virtual_sink_falls_back_to_native_on_recoverable_error(self):
        recoverable = (
            audio.PulseNullSinkUnavailable('module-null-sink unavailable'),
            AudioError('pactl load-module module-null-sink failed (rc=1): '
                       'unknown module'),
        )
        for exc in recoverable:
            with self.subTest(exc=str(exc)):
                with mock.patch.object(
                        audio, 'create_pulse_null_sink',
                        side_effect=exc), \
                        mock.patch.object(audio, 'pw_node_id_by_name',
                                          return_value=None), \
                        mock.patch.object(audio, 'create_null_sink',
                                          return_value=88) as create_native, \
                        mock.patch.object(self.backend, 'default_sink',
                                          return_value='desk-sink'):
                    handle = self.backend.create_virtual_sink(
                        'ds5-mic-dn', description='desc', channels=2)
                self.assertIsInstance(handle, audio.PipeWireVirtualSink)
                self.assertEqual(handle.node_id, 88)
                create_native.assert_called_once_with(
                    'ds5-mic-dn', description='desc', channels=2)

    def test_create_virtual_sink_native_fallback_failure_reports_both(self):
        with mock.patch.object(
                audio, 'create_pulse_null_sink',
                side_effect=audio.PulseNullSinkUnavailable(
                    'pulse rejected module-null-sink')), \
                mock.patch.object(audio, 'pw_node_id_by_name',
                                  return_value=None), \
                mock.patch.object(audio, 'create_null_sink',
                                  side_effect=AudioError('native failed')), \
                mock.patch.object(self.backend, 'default_sink',
                                  return_value='desk-sink'):
            with self.assertRaises(AudioError) as ctx:
                self.backend.create_virtual_sink('ds5-mic-dn')
        message = str(ctx.exception)
        self.assertIn('pulse rejected module-null-sink', message)
        self.assertIn('native failed', message)

    def test_create_virtual_sink_safety_error_never_falls_back(self):
        errors = (
            AudioError('virtual sink name ds5-mic-dn is already used by '
                       'another module'),
            RuntimeError('unexpected pulse failure'),
        )
        for exc in errors:
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(
                        audio, 'create_pulse_null_sink',
                        side_effect=exc), \
                        mock.patch.object(audio, 'create_null_sink') as native:
                    with self.assertRaises(type(exc)):
                        self.backend.create_virtual_sink('ds5-mic-dn')
                native.assert_not_called()

    def test_create_virtual_sink_pulse_unsafe_recoverable_subclass_no_fallback(
            self):
        errors = (
            audio.PulseNullSinkUnavailable(
                'pactl load-module module-null-sink failed (rc=1): '
                'Permission denied'),
            audio.PulseNullSinkUnavailable(
                'pactl load-module module-null-sink failed (rc=1): '
                'Access denied'),
            audio.PulseNullSinkUnavailable(
                'virtual sink name ds5-mic-dn is already in use'),
        )
        for exc in errors:
            with self.subTest(exc=str(exc)):
                with mock.patch.object(
                        audio, 'create_pulse_null_sink',
                        side_effect=exc), \
                        mock.patch.object(audio, 'create_null_sink') as native:
                    with self.assertRaises(audio.AudioError):
                        self.backend.create_virtual_sink('ds5-mic-dn')
                native.assert_not_called()

    def test_create_virtual_sink_validates_name_and_channels(self):
        cases = (
            ('bad name', 2),
            ('..', 2),
            ('ds5-mic-dn', 0),
            ('ds5-mic-dn', 9),
            ('ds5-mic-dn', 'abc'),
        )
        for name, channels in cases:
            with self.subTest(name=name, channels=channels):
                with mock.patch.object(
                        audio, 'create_pulse_null_sink') as pulse, \
                        mock.patch.object(audio, 'create_null_sink') as native:
                    with self.assertRaises(AudioError):
                        self.backend.create_virtual_sink(name, channels=channels)
                pulse.assert_not_called()
                native.assert_not_called()

    def test_create_virtual_sink_blocks_foreign_node_before_native_fallback(self):
        with mock.patch.object(
                audio, 'create_pulse_null_sink',
                side_effect=audio.PulseNullSinkUnavailable(
                    'module-null-sink unavailable')), \
                mock.patch.object(audio, 'pw_node_id_by_name',
                                  return_value=55), \
                mock.patch.object(audio, '_pw_node_is_managed_null_sink',
                                  return_value=False) as managed, \
                mock.patch.object(audio, 'create_null_sink') as native, \
                mock.patch.object(audio, 'destroy_pw_node') as destroy, \
                mock.patch.object(self.backend, 'default_sink',
                                  return_value='desk-sink'):
            with self.assertRaises(AudioError) as ctx:
                self.backend.create_virtual_sink(
                    'ds5-mic-dn', description='desc', channels=2)
        self.assertIn('already in use', str(ctx.exception))
        managed.assert_called_once()
        native.assert_not_called()
        destroy.assert_not_called()

    def test_create_virtual_sink_allows_replacing_managed_native_sink(self):
        with mock.patch.object(
                audio, 'create_pulse_null_sink',
                side_effect=audio.PulseNullSinkUnavailable(
                    'module-null-sink unavailable')), \
                mock.patch.object(audio, 'pw_node_id_by_name',
                                  return_value=55), \
                mock.patch.object(audio, '_pw_node_is_managed_null_sink',
                                  return_value=True), \
                mock.patch.object(audio, 'create_null_sink',
                                  return_value=88) as native, \
                mock.patch.object(self.backend, 'default_sink',
                                  return_value='desk-sink'):
            handle = self.backend.create_virtual_sink(
                'ds5-mic-dn', description='desc', channels=2)
        self.assertEqual(handle.node_id, 88)
        native.assert_called_once_with(
            'ds5-mic-dn', description='desc', channels=2)

    def test_create_virtual_sink_restores_default_sink_after_null_switch(self):
        handle = mock.Mock()
        with mock.patch.object(audio, 'create_pulse_null_sink',
                               return_value=handle), \
                mock.patch.object(self.backend, 'default_sink',
                                  side_effect=['desk-sink', 'ds5-mic-dn']), \
                mock.patch.object(self.backend, 'list_sinks',
                                  return_value=['desk-sink', 'ds5-mic-dn']), \
                mock.patch.object(self.backend, 'set_default_sink',
                                  return_value=True) as setdef:
            got = self.backend.create_virtual_sink(
                'ds5-mic-dn', description='desc', channels=2)
        self.assertIs(got, handle)
        setdef.assert_called_once_with('desk-sink')

    def test_create_virtual_sink_leaves_default_sink_when_not_switched(self):
        handle = mock.Mock()
        with mock.patch.object(audio, 'create_pulse_null_sink',
                               return_value=handle), \
                mock.patch.object(self.backend, 'default_sink',
                                  side_effect=['desk-sink', 'desk-sink']), \
                mock.patch.object(self.backend, 'set_default_sink') as setdef:
            self.backend.create_virtual_sink('ds5-mic-dn')
        setdef.assert_not_called()
        self.assertIsNone(self.backend.default_sink_restore_error)

    def test_create_virtual_sink_records_restore_failure_and_can_retry(self):
        handle = mock.Mock()
        with mock.patch.object(audio, 'create_pulse_null_sink',
                               return_value=handle), \
                mock.patch.object(self.backend, 'default_sink',
                                  side_effect=['desk-sink', 'ds5-mic-dn']), \
                mock.patch.object(self.backend, 'list_sinks',
                                  return_value=['desk-sink', 'ds5-mic-dn']), \
                mock.patch.object(self.backend, 'set_default_sink',
                                  return_value=False) as setdef:
            self.backend.create_virtual_sink('ds5-mic-dn')
        setdef.assert_called_once_with('desk-sink')
        self.assertIsNotNone(self.backend.default_sink_restore_error)

        with mock.patch.object(self.backend, 'default_sink',
                               return_value='ds5-mic-dn'), \
                mock.patch.object(self.backend, 'list_sinks',
                                  return_value=['desk-sink', 'ds5-mic-dn']), \
                mock.patch.object(self.backend, 'set_default_sink',
                                  return_value=True) as setdef:
            self.assertTrue(self.backend.restore_default_sink_after_virtual(
                'ds5-mic-dn', 'desk-sink'))
        setdef.assert_called_once_with('desk-sink')
        self.assertIsNone(self.backend.default_sink_restore_error)

    def test_create_virtual_sink_replaces_stale_virtual_default_with_other_sink(
            self):
        handle = mock.Mock()
        with mock.patch.object(audio, 'create_pulse_null_sink',
                               return_value=handle), \
                mock.patch.object(self.backend, 'default_sink',
                                  side_effect=['ds5-mic-dn', 'ds5-mic-dn']), \
                mock.patch.object(self.backend, 'list_sinks',
                                  return_value=['builtin-sink', 'ds5-mic-dn']), \
                mock.patch.object(self.backend, 'set_default_sink',
                                  return_value=True) as setdef:
            self.backend.create_virtual_sink('ds5-mic-dn')
        setdef.assert_called_once_with('builtin-sink')
        self.assertIsNone(self.backend.default_sink_restore_error)

    def test_create_virtual_sink_reports_when_no_restore_target_exists(self):
        handle = mock.Mock()
        with mock.patch.object(audio, 'create_pulse_null_sink',
                               return_value=handle), \
                mock.patch.object(self.backend, 'default_sink',
                                  side_effect=['ds5-mic-dn', 'ds5-mic-dn']), \
                mock.patch.object(self.backend, 'list_sinks',
                                  return_value=['ds5-mic-dn']), \
                mock.patch.object(self.backend, 'set_default_sink') as setdef:
            self.backend.create_virtual_sink('ds5-mic-dn')
        setdef.assert_not_called()
        self.assertIsNotNone(self.backend.default_sink_restore_error)

    def test_late_switch_on_connect_is_restored_by_backend_retry(self):
        handle = mock.Mock()
        with mock.patch.object(audio, 'create_pulse_null_sink',
                               return_value=handle), \
                mock.patch.object(self.backend, 'default_sink',
                                  side_effect=['desk-sink', 'desk-sink']), \
                mock.patch.object(self.backend, 'set_default_sink') as setdef:
            self.backend.create_virtual_sink('ds5-mic-dn')
        setdef.assert_not_called()
        # switch-on-connect lands after create_virtual_sink returned.
        with mock.patch.object(self.backend, 'default_sink',
                               return_value='ds5-mic-dn'), \
                mock.patch.object(self.backend, 'list_sinks',
                                  return_value=['desk-sink', 'ds5-mic-dn']), \
                mock.patch.object(self.backend, 'set_default_sink',
                                  return_value=True) as setdef:
            self.assertTrue(self.backend.restore_default_sink_after_virtual(
                'ds5-mic-dn', 'desk-sink'))
        setdef.assert_called_once_with('desk-sink')

    def test_restore_default_sink_after_virtual_skips_missing_previous(self):
        with mock.patch.object(self.backend, 'default_sink',
                               return_value='ds5-mic-dn'), \
                mock.patch.object(self.backend, 'list_sinks',
                                  return_value=['builtin-sink', 'ds5-mic-dn']), \
                mock.patch.object(self.backend, 'set_default_sink',
                                  return_value=True) as setdef:
            self.assertTrue(self.backend.restore_default_sink_after_virtual(
                'ds5-mic-dn', 'gone-sink'))
        setdef.assert_called_once_with('builtin-sink')
        self.assertIsNone(self.backend.default_sink_restore_error)


class PipeWireBackendTests(unittest.TestCase):
    def _backend(self, *, raw=True, cap_ok=True, reason=''):
        probe = _probe(
            server='pipewire', pulse=False, local=False,
            pipewire=True, raw=raw,
            tools=('pw-cli', 'pw-dump', 'pw-cat'),
            failed=() if cap_ok else ('virtual_mic',),
            reason='cap-unavailable' if not cap_ok else reason)
        return PipeWireBackend(probe)

    def test_create_virtual_sink_skips_pulse_confirmation(self):
        backend = self._backend()
        with mock.patch.object(audio, 'create_null_sink', return_value=88) as create, \
                mock.patch.object(audio, '_pw_node_is_managed_null_sink',
                                  return_value=True) as managed, \
                mock.patch.object(audio, 'destroy_pw_node') as destroy:
            handle = backend.create_virtual_sink(
                'ds5-mic-dn', description='desc', channels=2)
            self.assertIsInstance(handle, audio.PipeWireVirtualSink)
            self.assertEqual(handle.node_id, 88)
            create.assert_called_once_with(
                'ds5-mic-dn', description='desc', channels=2,
                confirm_sink=False)
            handle.close()
            handle.close()
        managed.assert_called_once_with('ds5-mic-dn', 88)
        destroy.assert_called_once_with(88)

    def test_create_virtual_sink_restores_default_sink_after_native_switch(self):
        backend = self._backend()
        handle = audio.PipeWireVirtualSink('ds5-mic-dn', 88)
        with mock.patch.object(audio, 'create_null_sink', return_value=88), \
                mock.patch.object(backend, 'default_sink',
                                  side_effect=['desk-sink', 'ds5-mic-dn']), \
                mock.patch.object(backend, 'set_default_sink',
                                  return_value=True) as setdef:
            got = backend.create_virtual_sink('ds5-mic-dn')
        self.assertIs(got.name, 'ds5-mic-dn')
        setdef.assert_called_once_with('desk-sink')

    def test_create_virtual_sink_records_native_restore_failure(self):
        backend = self._backend()
        with mock.patch.object(audio, 'create_null_sink', return_value=88), \
                mock.patch.object(backend, 'default_sink',
                                  side_effect=['desk-sink', 'ds5-mic-dn']), \
                mock.patch.object(backend, 'set_default_sink',
                                  return_value=False):
            backend.create_virtual_sink('ds5-mic-dn')
        self.assertIsNotNone(backend.default_sink_restore_error)

    def test_monitor_unsupported_reports_reason(self):
        backend = self._backend()
        with tempfile.TemporaryDirectory() as snd:
            probe = _probe(
                server='pipewire', pulse=False, local=False,
                pipewire=True, raw=True,
                tools=('pw-cli', 'pw-dump', 'pw-cat'))
        # Replace capability with a concrete monitor reason.
        probe = AudioProbe(
            server=probe.server, pulse_connected=False, pulse_local=False,
            pipewire_connected=True, pw_cat_raw=True, tools=probe.tools,
            capabilities={
                'monitor': Capability(
                    False, '纯 PipeWire 原生系统监听暂不支持（需要 pipewire-pulse）'),
                'output': Capability(True, 'PipeWire 原生输出'),
                'virtual_mic': Capability(True, 'ok'),
                'volume': Capability(False, 'x'),
            })
        backend = PipeWireBackend(probe)
        with self.assertRaises(AudioError) as ctx:
            backend.open_monitor()
        self.assertIn('pipewire-pulse', str(ctx.exception))

    def test_output_uses_pwcat_and_falls_back_to_alsa(self):
        backend = self._backend()
        out = mock.Mock()
        out.sink = 'pw-sink'
        with mock.patch.object(audio, 'PwOut', return_value=out) as pwout:
            got = backend.open_output({'index': 3}, 'pw-sink')
        self.assertIs(got, out)
        pwout.assert_called_once_with('pw-sink', transport='pipewire')

        failing = mock.Mock()
        failing.open.side_effect = AudioError('pw-cat failed')
        alsa_out = mock.Mock()
        with mock.patch.object(audio, 'PwOut', return_value=failing), \
                mock.patch.object(audio, 'AlsaOut', return_value=alsa_out) as alsa:
            got = backend.open_output({'index': 3}, 'pw-sink')
        self.assertIs(got, alsa_out)
        alsa.assert_called_once_with(card=3)

    def test_capability_unavailable_rejects_virtual_sink(self):
        backend = self._backend(cap_ok=False)
        with self.assertRaises(AudioError) as ctx:
            backend.create_virtual_sink('ds5-mic-dn')
        self.assertIn('cap-unavailable', str(ctx.exception))

    def test_monitor_delegates_to_pulse_when_local_pactl_parec_available(self):
        probe = _probe(
            tools=('pactl', 'parec', 'pw-cli', 'pw-dump', 'pw-cat'),
            pipewire=True, raw=True)
        backend = PipeWireBackend(probe)
        tap = mock.Mock()
        with mock.patch.object(PulseBackend, 'open_monitor',
                               return_value=tap) as pulse_monitor:
            got = backend.open_monitor('ds-sink')
        self.assertIs(got, tap)
        pulse_monitor.assert_called_once_with('ds-sink')

    def test_remote_pulse_never_runs_local_pactl_volume_or_channels(self):
        probe = _probe(server='pipewire', pulse=True, local=False,
                       pipewire=True, raw=True,
                       tools=('pactl', 'pw-cli', 'pw-dump', 'pw-cat'))
        backend = PipeWireBackend(probe)
        with mock.patch.object(audio, '_run_cmd') as run:
            self.assertFalse(backend.set_sink_volume('ds-sink', 100))
            self.assertEqual(backend.sink_volume('ds-sink'), (1.0, False))
            self.assertEqual(backend.sink_channels('ds-sink'), 2)
            self.assertEqual(backend.list_sinks(), [])
            self.assertFalse(backend.set_default_sink('builtin-sink'))
        run.assert_not_called()


class AlsaBackendTests(unittest.TestCase):
    def test_alsa_backend_only_offers_direct_output(self):
        probe = _probe(server='alsa', pulse=False, local=False, tools=(),
                       reason='all-unavailable')
        backend = AlsaBackend(probe)
        self.assertIsNone(backend.find_sink({'index': 0}))
        self.assertIsNone(backend.find_source({'index': 0}))
        out = mock.Mock()
        with mock.patch.object(audio, 'AlsaOut', return_value=out) as alsa:
            got = backend.open_output({'index': 5})
        self.assertIs(got, out)
        alsa.assert_called_once_with(card=5)
        out.open.assert_called_once_with()
        with self.assertRaises(AudioError):
            backend.open_monitor()
        with self.assertRaises(AudioError):
            backend.create_virtual_sink('ds5-mic-dn')


class PwOutTransportTests(unittest.TestCase):
    def test_pulse_transport_never_spawns_pwcat(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        with mock.patch.object(audio, 'pw_cat_supports_raw', return_value=True), \
                mock.patch.object(audio.subprocess, 'Popen', return_value=proc) as popen, \
                mock.patch.object(audio.time, 'sleep'):
            out = PwOut('sink', transport='pulse')
            out.open()
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], 'pacat')
        self.assertEqual(popen.call_count, 1)

    def test_pipewire_transport_only_spawns_pwcat(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        with mock.patch.object(audio, 'pw_cat_supports_raw', return_value=True), \
                mock.patch.object(audio.subprocess, 'Popen', return_value=proc) as popen, \
                mock.patch.object(audio.time, 'sleep'):
            out = PwOut('sink', transport='pipewire')
            out.open()
        self.assertEqual(popen.call_args.args[0][0], 'pw-cat')
        self.assertEqual(popen.call_count, 1)

    def test_pipewire_transport_fails_without_raw_pwcat(self):
        with mock.patch.object(audio, 'pw_cat_supports_raw', return_value=False):
            out = PwOut('sink', transport='pipewire')
            with self.assertRaises(AudioError):
                out.open()


class MicBridgeBackendTests(unittest.TestCase):
    class _Handle:
        def __init__(self, name='ds5-mic-dn'):
            self.name = name
            self.node_id = None
            self.closed = 0

        def close(self):
            self.closed += 1

    class _Backend:
        def __init__(self, name='pulse'):
            self.name = name
            self.handle = MicBridgeBackendTests._Handle()
            self.created = []

        def create_virtual_sink(self, name, description=None, channels=2):
            self.created.append((name, description, channels))
            return self.handle

    class _Proc:
        def __init__(self):
            self.stdout = None
            self.stdin = None
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    def test_pulse_backend_capture_prefers_parec(self):
        backend = self._Backend('pulse')
        b = MicBridge(source='src', backend=backend)
        proc = self._Proc()
        with mock.patch.object(mic_mod.subprocess, 'Popen',
                               return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, name = b._spawn_capture('src')
        self.assertIs(got, proc)
        self.assertEqual(name, 'parec')
        self.assertEqual(popen.call_args.args[0][0], 'parec')

    def test_pulse_backend_playback_uses_pacat_only(self):
        backend = self._Backend('pulse')
        b = MicBridge(source='src', backend=backend)
        proc = self._Proc()
        with mock.patch.object(mic_mod.subprocess, 'Popen',
                               return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got = b._spawn_playback('ds5-mic-dn')
        self.assertIs(got, proc)
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(popen.call_args.args[0][0], 'pacat')

    def test_pipewire_backend_capture_uses_raw_pwcat(self):
        backend = self._Backend('pipewire')
        b = MicBridge(source='src', backend=backend)
        proc = self._Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, name = b._spawn_capture('src')
        self.assertIs(got, proc)
        self.assertEqual(name, 'pwcat')
        self.assertEqual(popen.call_args.args[0][0], 'pw-cat')
        self.assertIn('--raw', popen.call_args.args[0])

    def test_start_uses_backend_sink_and_stop_closes_handle(self):
        backend = self._Backend('pulse')
        b = MicBridge(source='src', backend=backend)
        play = self._Proc()
        cap = self._Proc()

        class FakeThread:
            def __init__(self, *args, **kwargs):
                self.kwargs = kwargs
                self.started = False

            def start(self):
                self.started = True

            def is_alive(self):
                return self.started

            def join(self, timeout=None):
                pass

        with mock.patch.object(b, '_spawn_playback', return_value=play), \
                mock.patch.object(b, '_spawn_capture',
                                  return_value=(cap, 'parec')), \
                mock.patch.object(mic_mod.threading, 'Thread', FakeThread):
            b.start()
            self.assertTrue(b.status()['active'])
            self.assertEqual(len(backend.created), 1)
            self.assertEqual(backend.created[0][0], 'ds5-mic-dn')
            self.assertIs(b._sink_handle, backend.handle)
            self.assertIsNone(b._sink_node_id)
            b.stop()
            b.stop()
        self.assertEqual(backend.handle.closed, 1)
        self.assertIsNone(b._sink_handle)
        self.assertIsNone(b._sink_node_id)

    def test_start_failure_cleans_backend_sink_handle(self):
        backend = self._Backend('pulse')
        b = MicBridge(source='src', backend=backend)
        with mock.patch.object(b, '_spawn_playback',
                               side_effect=RuntimeError('play fail')):
            with self.assertRaises(RuntimeError):
                b.start()
        self.assertEqual(backend.handle.closed, 1)
        self.assertIsNone(b._sink_handle)
        self.assertFalse(b.status()['active'])


if __name__ == '__main__':
    unittest.main()
