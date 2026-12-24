"""Pure PipeWire metadata/layout parsing and MonitorTap argv tests."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5.audio import AudioError, MonitorTap, PwSinkLayout  # noqa: E402


def _node(name, media_class, *, node_id=10, channels=None, position=None):
    props = {'node.name': name, 'media.class': media_class}
    if channels is not None:
        props['audio.channels'] = channels
    if position is not None:
        props['audio.position'] = position
    return {
        'id': node_id,
        'type': 'PipeWire:Interface:Node',
        'info': {'props': props},
    }


def _metadata(key, value, *, name='default', meta_id=43):
    return {
        'id': meta_id,
        'type': 'PipeWire:Interface:Metadata',
        'props': {'metadata.name': name, 'object.serial': meta_id},
        'metadata': [{
            'subject': 0,
            'key': key,
            'type': 'Spa:String:JSON',
            'value': value,
        }],
    }


def _fixture():
    return [
        _metadata('default.audio.sink',
                  {'name': 'alsa_output.pci-0000_13_00.6.analog-stereo'}),
        _metadata('default.audio.source',
                  {'name': 'alsa_input.pci-0000_13_00.6.analog-stereo'}),
        _node('alsa_output.pci-0000_13_00.6.analog-stereo', 'Audio/Sink',
              node_id=51, channels=2, position='[ FL, FR ]'),
        _node('usb-DualSense-sink', 'Audio/Sink', node_id=77,
              channels=4, position='[ FL, FR, RL, RR ]'),
        _node('usb-DualSense-mic', 'Audio/Source', node_id=78,
              channels=1, position='[ MONO ]'),
    ]


class PwDumpParsingTests(unittest.TestCase):
    def test_pw_default_sink_parses_metadata_name_dict(self):
        payload = json.dumps(_fixture())
        with mock.patch.object(audio, '_run_cmd',
                               return_value=(0, payload, '')) as run:
            self.assertEqual(
                audio.pw_default_sink(),
                'alsa_output.pci-0000_13_00.6.analog-stereo')
        run.assert_called_once_with(['pw-dump'], timeout=2.0)

    def test_pw_default_sink_accepts_json_string_and_env(self):
        fixture = [_metadata('default.audio.sink', None)]
        # Metadata value expressed as a JSON string.
        fixture[0]['metadata'][0]['value'] = (
            '{"name": "sink-from-json"}')
        payload = json.dumps(fixture)
        env = {'CUSTOM': '1'}
        with mock.patch.object(audio, '_run_cmd',
                               return_value=(0, payload, '')) as run:
            self.assertEqual(audio.pw_default_sink(env=env),
                             'sink-from-json')
        run.assert_called_once_with(['pw-dump'], timeout=2.0, env=env)

    def test_pw_default_sink_failures_return_none(self):
        cases = (
            (1, '', 'failed'),
            (0, 'not json', ''),
            (0, json.dumps({'not': 'list'}), ''),
            (0, json.dumps([_metadata('default.audio.sink', {})]), ''),
            (0, json.dumps([_metadata('default.audio.sink',
                                      {'name': '-bad'})]), ''),
            (0, json.dumps([_metadata('default.audio.sink',
                                      {'name': 'bad name'})]), ''),
            (0, json.dumps([_metadata('default.audio.source',
                                      {'name': 'sink'})]), ''),
        )
        for rc, out, err in cases:
            with self.subTest(rc=rc, out=out[:30]):
                with mock.patch.object(audio, '_run_cmd',
                                       return_value=(rc, out, err)):
                    self.assertIsNone(audio.pw_default_sink())

    def test_pw_list_sinks_filters_and_parses_fields(self):
        fixture = _fixture()
        fixture.append({
            'id': 88,
            'type': 'PipeWire:Interface:Node',
            'info': {'props': {
                'node.name': 'string-channels-sink',
                'media.class': 'Audio/Sink',
                'audio.channels': '2',
                'audio.position': ['FL', 'FR'],
            }},
        })
        fixture.append({
            'id': 89,
            'type': 'PipeWire:Interface:Node',
            'info': {'props': {
                'node.name': 'unknown-layout-sink',
                'media.class': 'Audio/Sink',
            }},
        })
        with mock.patch.object(audio, '_run_cmd',
                               return_value=(0, json.dumps(fixture), '')):
            sinks = audio.pw_list_sinks()
        names = [sink['name'] for sink in sinks]
        self.assertEqual(
            names, ['alsa_output.pci-0000_13_00.6.analog-stereo',
                    'usb-DualSense-sink', 'string-channels-sink',
                    'unknown-layout-sink'])
        by_name = {sink['name']: sink for sink in sinks}
        d = by_name['usb-DualSense-sink']
        self.assertEqual(d['id'], 77)
        self.assertEqual(d['node_id'], 77)
        self.assertEqual(d['node_name'], 'usb-DualSense-sink')
        self.assertEqual(d['channels'], 4)
        self.assertEqual(d['channel_map'], 'FL,FR,RL,RR')
        string_sink = by_name['string-channels-sink']
        self.assertEqual(string_sink['channels'], 2)
        self.assertEqual(string_sink['channel_map'], 'FL,FR')
        unknown = by_name['unknown-layout-sink']
        self.assertIsNone(unknown['channels'])
        self.assertIsNone(unknown['channel_map'])

    def test_pw_sink_layout_4ch_2ch_unknown(self):
        fixture = _fixture()
        with mock.patch.object(audio, '_run_cmd',
                               return_value=(0, json.dumps(fixture), '')):
            four = audio.pw_sink_layout('usb-DualSense-sink')
            self.assertIsInstance(four, PwSinkLayout)
            self.assertEqual(four.node_name, 'usb-DualSense-sink')
            self.assertEqual(four.channels, 4)
            self.assertEqual(four.channel_map, 'FL,FR,RL,RR')
            self.assertEqual(four.source, 'pw-dump')
            two = audio.pw_sink_layout(
                'alsa_output.pci-0000_13_00.6.analog-stereo')
            self.assertEqual(two.channels, 2)
            self.assertEqual(two.channel_map, 'FL,FR')
            self.assertEqual(two.source, 'pw-dump')
            missing = audio.pw_sink_layout('missing-sink')
            self.assertEqual(missing.node_name, 'missing-sink')
            self.assertIsNone(missing.channels)
            self.assertIsNone(missing.channel_map)
            self.assertEqual(missing.source, '')
            # Audio/Source nodes are not sinks.
            source = audio.pw_sink_layout('usb-DualSense-mic')
            self.assertIsNone(source.channels)
        # Frozen dataclass.
        with self.assertRaises(Exception):
            four.channels = 2

    def test_pw_sink_layout_failure_is_unknown(self):
        with mock.patch.object(audio, '_run_cmd',
                               return_value=(1, '', 'failed')):
            layout = audio.pw_sink_layout('usb-DualSense-sink')
        self.assertEqual(layout.node_name, 'usb-DualSense-sink')
        self.assertIsNone(layout.channels)
        self.assertIsNone(layout.channel_map)
        self.assertEqual(layout.source, '')

    def test_pw_sink_node_id_delegates_to_node_lookup(self):
        with mock.patch.object(audio, 'pw_node_id_by_name',
                               return_value=77) as lookup:
            self.assertEqual(audio.pw_sink_node_id('usb-DualSense-sink'), 77)
        lookup.assert_called_once_with('usb-DualSense-sink')
        with mock.patch.object(audio, 'pw_node_id_by_name') as lookup:
            self.assertIsNone(audio.pw_sink_node_id(''))
            self.assertIsNone(audio.pw_sink_node_id(None))
        lookup.assert_not_called()


class MonitorTapPurePipewireTests(unittest.TestCase):
    def test_pure_source_never_appends_monitor_suffix(self):
        self.assertEqual(
            MonitorTap(sink='alsa_output.pci.analog-stereo',
                       pure_pipewire=True).source,
            'alsa_output.pci.analog-stereo')
        self.assertEqual(
            MonitorTap(sink='node', pure_pipewire=True).source, 'node')
        self.assertEqual(
            MonitorTap(source='node', pure_pipewire=True).source, 'node')
        # Legacy behavior is unchanged.
        self.assertEqual(MonitorTap(sink='node').source, 'node.monitor')
        self.assertEqual(MonitorTap(sink='node.monitor').source,
                         'node.monitor')
        self.assertIsNone(MonitorTap(pure_pipewire=True).source)
        tap = MonitorTap(source='node', pure_pipewire=True)
        self.assertTrue(tap.pure_pipewire)
        self.assertIsNone(tap.capture_mode)
        self.assertIsNone(tap.target)

    def test_pure_pipewire_argv_4ch(self):
        tap = MonitorTap(
            source='usb-DualSense-sink', channels=4, backend='pwcat',
            fallback=False, channel_map='FL,FR,RL,RR',
            pure_pipewire=True)
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            tap._spawn_pwcat('usb-DualSense-sink')
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd, [
            'pw-cat', '--record', '--raw', '--format=f32',
            '--rate=48000', '--channels=4',
            '--channel-map=FL,FR,RL,RR',
            '--latency=20ms', '-P', 'stream.capture.sink=true',
            '--target=usb-DualSense-sink', '-',
        ])
        self.assertNotIn('usb-DualSense-sink.monitor', cmd)

    def test_pure_pipewire_argv_2ch_and_nondefault_latency(self):
        tap = MonitorTap(
            source='alsa_output.pci.analog-stereo', channels=2,
            backend='pwcat', fallback=False, channel_map='FL,FR',
            pure_pipewire=True, latency_ms=40, process_time_ms=15)
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            tap._spawn_pwcat('alsa_output.pci.analog-stereo')
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd, [
            'pw-cat', '--record', '--raw', '--format=f32',
            '--rate=48000', '--channels=2', '--channel-map=FL,FR',
            '--latency=40ms', '-P', 'stream.capture.sink=true',
            '--target=alsa_output.pci.analog-stereo', '-',
        ])

    def test_legacy_nonpure_pwcat_argv_is_unchanged(self):
        tap = MonitorTap(source='fake.monitor', channels=4,
                         channel_map='front-left,front-right,rear-left,'
                                     'rear-right')
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            tap._spawn_pwcat('fake.monitor')
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd, [
            'pw-cat', '--record', '--raw', '--format=f32',
            '--rate=48000', '--channels=4',
            '--channel-map=FL,FR,RL,RR', '--latency=20ms',
            '--target=fake.monitor', '-',
        ])
        self.assertNotIn('-P', cmd)
        self.assertNotIn('stream.capture.sink=true', cmd)

    def test_pure_start_failure_cleans_up_and_leaves_attrs_unset(self):
        class DeadProc:
            def __init__(self):
                self.stdout = mock.Mock()
                self.terminated = 0
                self.killed = 0

            def poll(self):
                return 1

            def terminate(self):
                self.terminated += 1

            def kill(self):
                self.killed += 1

            def wait(self, timeout=None):
                return 1

        proc = DeadProc()
        tap = MonitorTap(
            source='usb-DualSense-sink', channels=4, backend='pwcat',
            fallback=False, channel_map='FL,FR,RL,RR',
            pure_pipewire=True)
        with mock.patch.object(audio, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(audio.subprocess, 'Popen',
                                  return_value=proc), \
                mock.patch.object(audio.time, 'sleep'):
            with self.assertRaises(AudioError) as cm:
                tap.start()
        self.assertIn('pw-cat exited', str(cm.exception))
        self.assertIsNone(tap._proc)
        self.assertIsNone(tap.capture_mode)
        self.assertIsNone(tap.target)
        proc.stdout.close.assert_called_once_with()


@unittest.skipUnless(
    os.environ.get('DS5_LIVE_PW_SMOKE') == '1'
    and shutil.which('pw-cat') and shutil.which('pw-dump'),
    'optional live pw-cat 2ch smoke (set DS5_LIVE_PW_SMOKE=1)')
class OptionalLivePwCatSmokeTests(unittest.TestCase):
    def test_live_pwcat_two_channel_raw_smoke(self):
        sink = audio.pw_default_sink()
        if not sink:
            self.skipTest('no PipeWire default sink')
        tap = MonitorTap(
            source=sink, channels=2, backend='pwcat', fallback=False,
            channel_map='FL,FR', pure_pipewire=True)
        try:
            tap.start()
            frames = tap.read(480, timeout=0.5)
            self.assertEqual(frames.shape[1], 2)
        finally:
            tap.close()


if __name__ == '__main__':
    unittest.main()
