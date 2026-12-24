"""Tests for ds5.audio_probe (stdlib-only audio environment probing)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from unittest import mock

from ds5 import audio_probe  # noqa: E402


def _resolver(tools):
    paths = {name: f'/usr/bin/{name}' for name in tools}
    return lambda name: paths.get(name)


def _runner(handler):
    def run(cmd, timeout=2.0):
        key = tuple(cmd)
        result = handler(key)
        if result is not None:
            return result
        if key == ('pactl', '-f', 'json', 'list', 'sinks'):
            return 0, '[]', ''
        if key == ('pactl', 'list', 'sinks'):
            return 0, '', ''
        return 1, '', 'not handled'
    return run


class AudioProbeTests(unittest.TestCase):
    def test_pipewire_pulse_reports_full_capabilities(self):
        def handle(cmd):
            if cmd == ('pactl', 'info'):
                return 0, 'Server Name: PulseAudio (on PipeWire 1.0.5)\n', ''
            if cmd == ('pw-dump',):
                return 0, '[]', ''
            if cmd == ('pw-cat', '--help'):
                return 0, '--raw\n-P, --properties\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin', 'XDG_RUNTIME_DIR': '/run/user/1000'},
            resolve=_resolver(audio_probe.AUDIO_TOOLS), run=_runner(handle),
            snd_dir='/nonexistent')
        self.assertTrue(probe.pulse_connected)
        self.assertTrue(probe.pulse_local)
        self.assertFalse(probe.remote_pulse)
        self.assertEqual(probe.server, 'pipewire-pulse')
        self.assertTrue(probe.pipewire_connected)
        self.assertTrue(probe.pw_cat_raw)
        self.assertIn('pipewire-pulse', probe.server_label())
        for name in ('output', 'monitor', 'virtual_mic', 'volume'):
            self.assertTrue(probe.capability(name).ok, name)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(True, 'Pulse 监听采集 (parec)'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(
                True, '纯 PipeWire 原生监听（opt-in；真机 4 声道仍待验证）'))

    def test_pure_pulseaudio_without_pipewire_tools(self):
        def handle(cmd):
            if cmd == ('pactl', 'info'):
                return 0, 'Server Name: pulseaudio\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin'},
            resolve=_resolver(('pactl', 'parec', 'pacat')),
            run=_runner(handle), snd_dir='/nonexistent')
        self.assertEqual(probe.server, 'pulseaudio')
        self.assertFalse(probe.pipewire_connected)
        self.assertFalse(probe.pw_cat_raw)
        self.assertEqual(probe.server_label(), 'PulseAudio')
        for name in ('output', 'monitor', 'virtual_mic', 'volume'):
            self.assertTrue(probe.capability(name).ok, name)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(True, 'Pulse 监听采集 (parec)'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(False, '未连接到 PipeWire 原生服务'))

    def test_pure_pipewire_without_pulse_server(self):
        def handle(cmd):
            if cmd == ('pw-dump',):
                return 0, '[]', ''
            if cmd == ('pw-cat', '--help'):
                return 0, '--raw\n--properties\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin'},
            resolve=_resolver(('pw-cli', 'pw-dump', 'pw-cat')),
            run=_runner(handle), snd_dir='/nonexistent')
        self.assertEqual(probe.server, 'pipewire')
        self.assertFalse(probe.pulse_connected)
        self.assertTrue(probe.capability('output').ok)
        self.assertIn('PipeWire', probe.capability('output').reason)
        self.assertTrue(probe.capability('virtual_mic').ok)
        self.assertFalse(probe.capability('monitor').ok)
        self.assertIn('PipeWire', probe.capability('monitor').reason)
        self.assertFalse(probe.capability('volume').ok)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(
                False, '纯 PipeWire 原生系统监听暂不支持（需要 pipewire-pulse）'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(
                True, '纯 PipeWire 原生监听（opt-in；真机 4 声道仍待验证）'))

    def test_pure_alsa_without_any_server(self):
        with tempfile.TemporaryDirectory() as snd:
            probe = audio_probe.probe_audio(
                env={'PATH': '/usr/bin'}, resolve=_resolver(()),
                run=_runner(lambda cmd: None), snd_dir=snd)
        self.assertEqual(probe.server, 'alsa')
        self.assertIn('ALSA', probe.server_label())
        self.assertTrue(probe.capability('output').ok)
        self.assertIn('ALSA', probe.capability('output').reason)
        self.assertFalse(probe.capability('monitor').ok)
        self.assertIn('ALSA', probe.capability('monitor').reason)
        self.assertFalse(probe.capability('virtual_mic').ok)
        self.assertFalse(probe.capability('volume').ok)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(
                False, '未连接到 PulseAudio/PipeWire-Pulse（纯 ALSA 无系统监听）'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(False, '未连接到 PipeWire 原生服务'))

    def test_no_audio_server_or_dev_snd(self):
        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin'}, resolve=_resolver(()),
            run=_runner(lambda cmd: None), snd_dir='/nonexistent')
        self.assertEqual(probe.server, 'none')
        self.assertFalse(probe.capability('output').ok)
        self.assertIn('未检测到', probe.capability('output').reason)

    def test_remote_pulse_server_disables_local_capabilities(self):
        def handle(cmd):
            if cmd == ('pactl', 'info'):
                return 0, 'Server Name: pulseaudio\n', ''
            if cmd == ('pw-dump',):
                return 1, '', 'no pipewire'
            if cmd == ('pw-cat', '--help'):
                return 0, '--raw\n-P\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin', 'PULSE_SERVER': 'tcp:192.168.1.5:4713'},
            resolve=_resolver(audio_probe.AUDIO_TOOLS), run=_runner(handle),
            snd_dir='/nonexistent')
        self.assertTrue(probe.pulse_connected)
        self.assertTrue(probe.remote_pulse)
        self.assertFalse(probe.pulse_local)
        self.assertIn('远程', probe.server_label())
        self.assertFalse(probe.capability('monitor').ok)
        self.assertIn('PULSE_SERVER', probe.capability('monitor').reason)
        self.assertFalse(probe.capability('virtual_mic').ok)
        self.assertIn('PULSE_SERVER', probe.capability('virtual_mic').reason)
        self.assertFalse(probe.capability('volume').ok)
        self.assertFalse(probe.capability('output').ok)
        self.assertIn('PULSE_SERVER', probe.capability('output').reason)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(
                False, 'PULSE_SERVER 指向远程服务，无法捕获本地监听'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(False, '未连接到 PipeWire 原生服务'))

    def test_local_pulse_server_paths_are_accepted(self):
        env = {'PULSE_SERVER': 'unix:/run/user/1000/pulse/native',
               'XDG_RUNTIME_DIR': '/run/user/1000'}
        self.assertTrue(audio_probe._pulse_server_is_local(env))
        env = {'PULSE_SERVER': 'unix:/tmp/other-pulse',
               'XDG_RUNTIME_DIR': '/run/user/1000'}
        self.assertFalse(audio_probe._pulse_server_is_local(env))
        self.assertTrue(audio_probe._pulse_server_is_local(
            {'PULSE_SERVER': 'tcp:localhost:4713'}))

    def test_client_conf_remote_server_is_not_local(self):
        content = 'default-server = tcp:10.0.0.2:4713\n'
        with mock.patch('builtins.open', mock.mock_open(read_data=content)):
            self.assertFalse(audio_probe._pulse_server_is_local(
                {'PULSE_SERVER': '', 'PULSE_CLIENTCONFIG': '/tmp/client.conf'}))

    def test_remote_pipewire_env_disables_native_detection(self):
        def handle(cmd):
            if cmd == ('pw-cat', '--help'):
                return 0, '--raw\n-P\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin', 'PIPEWIRE_REMOTE': 'remote-node'},
            resolve=_resolver(('pw-cli', 'pw-dump', 'pw-cat')),
            run=_runner(handle), snd_dir='/nonexistent')
        self.assertTrue(probe.remote_pipewire)
        self.assertFalse(probe.pipewire_connected)
        self.assertIn('PIPEWIRE_REMOTE', probe.server_label())
        self.assertFalse(probe.capability('output').ok)
        self.assertIn('PIPEWIRE_REMOTE', probe.capability('output').reason)
        self.assertFalse(probe.capability('virtual_mic').ok)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(
                False, 'PIPEWIRE_REMOTE 指向远程 PipeWire 服务'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(
                False, 'PIPEWIRE_REMOTE 指向远程 PipeWire 服务'))

    def test_pactl_json_failure_falls_back_to_text_listing(self):
        def handle(cmd):
            if cmd == ('pactl', 'info'):
                return 0, 'Server Name: pulseaudio\n', ''
            if cmd == ('pactl', '-f', 'json', 'list', 'sinks'):
                return 1, '', 'unknown format'
            if cmd == ('pactl', 'list', 'sinks'):
                return 0, 'Sink #1\n\tName: ds-sink\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin'},
            resolve=_resolver(('pactl', 'parec', 'pacat')),
            run=_runner(handle), snd_dir='/nonexistent')
        self.assertTrue(probe.pulse_connected)
        self.assertTrue(probe.pulse_list_ok)
        self.assertTrue(probe.capability('output').ok)
        self.assertTrue(probe.capability('monitor').ok)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(True, 'Pulse 监听采集 (parec)'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(False, '未连接到 PipeWire 原生服务'))

    def test_pactl_listing_failure_disables_pulse_capabilities(self):
        def handle(cmd):
            if cmd == ('pactl', 'info'):
                return 0, 'Server Name: pulseaudio\n', ''
            if cmd in (('pactl', '-f', 'json', 'list', 'sinks'),
                       ('pactl', 'list', 'sinks')):
                return 1, '', 'list failed'
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin'},
            resolve=_resolver(('pactl', 'parec', 'pacat')),
            run=_runner(handle), snd_dir='/nonexistent')
        self.assertFalse(probe.pulse_list_ok)
        self.assertFalse(probe.capability('output').ok)
        self.assertFalse(probe.capability('monitor').ok)
        self.assertFalse(probe.capability('virtual_mic').ok)
        self.assertIn('枚举', probe.capability('output').reason)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(False, 'pactl 无法枚举音频端点'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(False, '未连接到 PipeWire 原生服务'))

    def test_missing_command_reasons_are_specific(self):
        def handle(cmd):
            if cmd == ('pactl', 'info'):
                return 0, 'Server Name: pulseaudio\n', ''
            if cmd == ('pw-cat', '--help'):
                return 0, '--raw\n-P\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin'}, resolve=_resolver(('pactl',)),
            run=_runner(handle), snd_dir='/nonexistent')
        self.assertFalse(probe.capability('monitor').ok)
        self.assertIn('parec', probe.capability('monitor').reason)
        self.assertFalse(probe.capability('virtual_mic').ok)
        reason = probe.capability('virtual_mic').reason
        self.assertIn('parec', reason)
        self.assertIn('pacat', reason)
        self.assertFalse(probe.capability('output').ok)
        self.assertIn('pacat', probe.capability('output').reason)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(False, '缺少命令: parec'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(False, '未连接到 PipeWire 原生服务'))

    def test_pw_cat_without_raw_blocks_native_virtual_mic(self):
        def handle(cmd):
            if cmd == ('pw-dump',):
                return 0, '[]', ''
            if cmd == ('pw-cat', '--help'):
                return 0, 'Usage: pw-cat\n  -P, --properties\n', ''
            return None

        with tempfile.TemporaryDirectory() as snd:
            probe = audio_probe.probe_audio(
                env={'PATH': '/usr/bin'},
                resolve=_resolver(('pw-cli', 'pw-dump', 'pw-cat')),
                run=_runner(handle), snd_dir=snd)
        self.assertEqual(probe.server, 'pipewire')
        self.assertFalse(probe.pw_cat_raw)
        self.assertFalse(probe.capability('virtual_mic').ok)
        self.assertIn('pw-cat', probe.capability('virtual_mic').reason)
        self.assertTrue(probe.capability('output').ok)
        self.assertIn('ALSA', probe.capability('output').reason)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(
                False, '纯 PipeWire 原生系统监听暂不支持（需要 pipewire-pulse）'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(
                False, '缺少支持 --raw/-P 的 pw-cat'))

    def test_pw_dump_failure_falls_back_to_pw_cli_connection(self):
        def handle(cmd):
            if cmd == ('pw-dump',):
                return 1, '', 'pw-dump failed'
            if cmd == ('pw-cli', 'ls', 'Node'):
                return (0, '\tid 81, type PipeWire:Interface:Node/3\n'
                           '\t\tnode.name = "ds-sink"\n', '')
            if cmd == ('pw-cat', '--help'):
                return 0, '--raw\n-P, --properties\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin'},
            resolve=_resolver(('pw-cli', 'pw-dump', 'pw-cat')),
            run=_runner(handle), snd_dir='/nonexistent')
        self.assertTrue(probe.pipewire_connected)
        self.assertEqual(probe.server, 'pipewire')
        self.assertTrue(probe.capability('output').ok)
        self.assertIn('PipeWire', probe.capability('output').reason)
        self.assertTrue(probe.capability('virtual_mic').ok)
        self.assertFalse(probe.capability('monitor').ok)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(
                False, '纯 PipeWire 原生系统监听暂不支持（需要 pipewire-pulse）'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(
                True, '纯 PipeWire 原生监听（opt-in；真机 4 声道仍待验证）'))

    def test_pw_dump_and_pw_cli_failure_leave_pipewire_disconnected(self):
        def handle(cmd):
            if cmd in (('pw-dump',), ('pw-cli', 'ls', 'Node')):
                return 1, '', 'failed'
            if cmd == ('pw-cat', '--help'):
                return 0, '--raw\n-P\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin'},
            resolve=_resolver(('pw-cli', 'pw-dump', 'pw-cat')),
            run=_runner(handle), snd_dir='/nonexistent')
        self.assertFalse(probe.pipewire_connected)
        self.assertFalse(probe.capability('output').ok)
        self.assertFalse(probe.capability('virtual_mic').ok)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(
                False, '未连接到 PulseAudio/PipeWire-Pulse（纯 ALSA 无系统监听）'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(False, '未连接到 PipeWire 原生服务'))

    def test_monitor_pipewire_missing_pw_cat_reason(self):
        def handle(cmd):
            if cmd == ('pw-dump',):
                return 0, '[]', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin'}, resolve=_resolver(('pw-cli', 'pw-dump')),
            run=_runner(handle), snd_dir='/nonexistent')
        self.assertTrue(probe.pipewire_connected)
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(False, '缺少命令: pw-cat'))
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(
                False, '纯 PipeWire 原生系统监听暂不支持（需要 pipewire-pulse）'))

    def test_monitor_pipewire_requires_raw_and_properties(self):
        def handle(cmd):
            if cmd == ('pw-dump',):
                return 0, '[]', ''
            if cmd == ('pw-cat', '--help'):
                return 0, 'Usage: pw-cat\n  --raw\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin'},
            resolve=_resolver(('pw-cli', 'pw-dump', 'pw-cat')),
            run=_runner(handle), snd_dir='/nonexistent')
        self.assertFalse(probe.pw_cat_raw)
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(
                False, '缺少支持 --raw/-P 的 pw-cat'))
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(
                False, '纯 PipeWire 原生系统监听暂不支持（需要 pipewire-pulse）'))

    def test_remote_pulse_keeps_legacy_reason_and_native_monitor_pipewire(self):
        def handle(cmd):
            if cmd == ('pactl', 'info'):
                return 0, 'Server Name: pulseaudio\n', ''
            if cmd == ('pw-dump',):
                return 0, '[]', ''
            if cmd == ('pw-cat', '--help'):
                return 0, '--raw\n-P, --properties\n', ''
            return None

        probe = audio_probe.probe_audio(
            env={'PATH': '/usr/bin', 'PULSE_SERVER': 'tcp:192.168.1.5:4713'},
            resolve=_resolver(audio_probe.AUDIO_TOOLS), run=_runner(handle),
            snd_dir='/nonexistent')
        self.assertTrue(probe.remote_pulse)
        self.assertTrue(probe.pipewire_connected)
        self.assertEqual(
            probe.capabilities['monitor'],
            audio_probe.Capability(
                False, 'PULSE_SERVER 指向远程服务，无法捕获本地监听'))
        self.assertEqual(
            probe.capabilities['monitor_pipewire'],
            audio_probe.Capability(
                True, '纯 PipeWire 原生监听（opt-in；真机 4 声道仍待验证）'))

    def test_exec_probe_requests_replacement_decoding(self):
        proc = mock.Mock(returncode=0, stdout='', stderr='')
        with mock.patch.object(audio_probe.subprocess, 'run',
                               return_value=proc) as run:
            audio_probe._exec_probe(['pactl', 'info'], {'PATH': '/bin'})
        self.assertEqual(run.call_args.kwargs.get('errors'), 'replace')

    def test_host_env_strips_overrides_and_preserves_session_vars(self):
        env = {key: f'/injected/{key}' for key in audio_probe.STRIPPED_ENV_KEYS}
        env.update({
            'PULSE_SERVER': 'unix:/run/user/1000/pulse/native',
            'XDG_RUNTIME_DIR': '/run/user/1000',
            'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1000/bus',
            'DISPLAY': ':0',
        })
        cleaned = audio_probe.host_env(env)
        for key in audio_probe.STRIPPED_ENV_KEYS:
            self.assertNotIn(key, cleaned)
        for key in ('PULSE_SERVER', 'XDG_RUNTIME_DIR',
                    'DBUS_SESSION_BUS_ADDRESS', 'DISPLAY'):
            self.assertEqual(cleaned[key], env[key])


if __name__ == '__main__':
    unittest.main()
