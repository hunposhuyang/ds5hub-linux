"""Tests for ds5ctl waveform CLI subcommands and shell dependency gating."""
from __future__ import annotations

from array import array
import contextlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import cli  # noqa: E402
from ds5.config import Config  # noqa: E402


def _make_wav_bytes(frames=480, value=16000):
    values = [int(value)] * (int(frames) * 2)
    pcm = array('h', values)
    if sys.byteorder != 'little':
        pcm.byteswap()
    data = pcm.tobytes()
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + len(data), b'WAVE',
        b'fmt ', 16, 1, 2, 48000, 48000 * 4, 4, 16,
        b'data', len(data))
    return header + data


class _FakePlayEngine:
    instances = []

    def __init__(self, config, manage_bridge=False):
        self.config = config
        self.manage_bridge = manage_bridge
        self.link = object()
        self.status = {}
        self.started = 0
        self.stopped = 0
        self.closed = 0
        self.play_calls = []
        self.stop_all_calls = 0
        self.start_result = True
        self.play_result = {
            'ok': True, 'play_id': 11, 'error': None, 'message': ''}
        self.stop_result = {
            'ok': True, 'play_id': None, 'error': None, 'message': ''}
        type(self).instances.append(self)

    def start(self):
        self.started += 1
        return self.start_result

    def waveform_play(self, asset, **kwargs):
        self.play_calls.append((asset, dict(kwargs)))
        return dict(self.play_result)

    def waveform_stop_all(self):
        self.stop_all_calls += 1
        return dict(self.stop_result)

    def stop(self):
        self.stopped += 1

    def close(self):
        self.closed += 1


class WaveformCliTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='waveform-cli-')
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.assets = self.tmp / 'assets'
        self.assets.mkdir(mode=0o700)
        self._config_index = 0

    def _write_asset(self):
        (self.assets / 'tone.wav').write_bytes(_make_wav_bytes())
        (self.assets / 'manifest.json').write_text(
            json.dumps({'schema': 1, 'assets': [{
                'id': 'tone',
                'variants': [{'name': 'default', 'file': 'tone.wav'}],
            }]}),
            encoding='utf-8')

    def _config(self, values=None):
        self._config_index += 1
        path = self.tmp / f'config-{self._config_index}.json'
        path.write_text(json.dumps(values or {}), encoding='utf-8')
        return Config(str(path))

    def _run(self, argv, config=None):
        out = io.StringIO()
        patches = []
        if config is not None:
            patches.append(mock.patch('ds5.cli.Config',
                                      return_value=config))
        ctx = contextlib.ExitStack()
        with ctx:
            for patcher in patches:
                ctx.enter_context(patcher)
            with contextlib.redirect_stdout(out):
                rc = cli.main(argv)
        text = out.getvalue().strip()
        return rc, json.loads(text) if text else None


class WaveformListOfflineTests(WaveformCliTestCase):
    def _subprocess_list(self, config_values, *, extra_block=True):
        home = self.tmp / 'xdg'
        cfg_dir = home / 'ds5hub-linux'
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / 'config.json').write_text(
            json.dumps(config_values or {}), encoding='utf-8')
        script = (
            "import sys\n"
            "class Block:\n"
            "    def find_spec(self, fullname, path=None, target=None):\n"
            "        blocked = ('numpy', 'scipy')\n"
            "        if fullname == 'ds5.engine' or fullname.startswith(\n"
            "                ('numpy.', 'scipy.', 'ds5.engine.')) or (\n"
            "                fullname in blocked):\n"
            "            raise ImportError('blocked ' + fullname)\n"
            "        return None\n"
            "sys.meta_path.insert(0, Block())\n"
            "from ds5 import cli\n"
            "raise SystemExit(cli.main(['waveform', 'list']))\n"
        )
        env = dict(os.environ)
        env['XDG_CONFIG_HOME'] = str(home)
        env['HOME'] = str(self.tmp / 'home')
        env['PYTHONPATH'] = str(_ROOT)
        return subprocess.run(
            [sys.executable, '-c', script], cwd=str(_ROOT), env=env,
            capture_output=True, text=True, timeout=30)

    def test_list_runs_offline_without_numpy_or_engine(self):
        self._write_asset()
        proc = self._subprocess_list({
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(self.assets),
        })
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout.strip())
        self.assertEqual(payload, {
            'ok': True,
            'assets': [{
                'id': 'tone',
                'variants': [{'name': 'default', 'file': 'tone.wav'}],
            }],
        })

    def test_list_disabled_and_empty_dir_errors_without_numpy_engine(self):
        proc = self._subprocess_list({})
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout.strip())
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['error'], 'asset_disabled')
        self.assertIsInstance(payload['message'], str)

        proc2 = self._subprocess_list({
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': '',
        })
        self.assertEqual(proc2.returncode, 1)
        payload2 = json.loads(proc2.stdout.strip())
        self.assertEqual(payload2['error'], 'asset_dir_missing')

    def test_list_manifest_errors_keep_stable_codes(self):
        cfg = self._config({
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(self.assets),
        })
        rc, payload = self._run(['waveform', 'list'], config=cfg)
        self.assertEqual(rc, 1)
        self.assertEqual(payload['error'], 'asset_manifest_missing')
        (self.assets / 'manifest.json').write_text(
            'not json', encoding='utf-8')
        rc2, payload2 = self._run(['waveform', 'list'], config=cfg)
        self.assertEqual(rc2, 1)
        self.assertEqual(payload2['error'], 'asset_manifest_invalid')

    def test_list_requires_only_haptic_waveform_flag(self):
        self._write_asset()
        cfg = self._config({
            'haptic_waveform_enabled': True,
            'waveform_bus_enabled': False,
            'haptic_assets_dir': str(self.assets),
        })
        rc, payload = self._run(['waveform', 'list'], config=cfg)
        self.assertEqual(rc, 0)
        self.assertTrue(payload['ok'])
        self.assertEqual([a['id'] for a in payload['assets']], ['tone'])


class WaveformPlayCliTests(WaveformCliTestCase):
    def _play_config(self, **overrides):
        values = {
            'haptic_waveform_enabled': True,
            'waveform_bus_enabled': True,
            'haptic_assets_dir': str(self.assets),
        }
        values.update(overrides)
        return self._config(values)

    def test_play_config_disabled_returns_asset_disabled_without_engine(self):
        for values in ({}, {'haptic_waveform_enabled': True},
                       {'waveform_bus_enabled': True}):
            with self.subTest(values=values):
                cfg = self._config(values)
                with mock.patch(
                        'ds5.engine.Engine',
                        side_effect=AssertionError('must not construct')):
                    rc, payload = self._run(
                        ['waveform', 'play', 'tone',
                         '--duration-ms', '0'],
                        config=cfg)
                self.assertEqual(rc, 1)
                self.assertFalse(payload['ok'])
                self.assertEqual(payload['error'], 'asset_disabled')

    def test_play_success_passes_options_stops_and_cleans_up(self):
        _FakePlayEngine.instances = []
        fake = _FakePlayEngine(self._play_config())
        cfg = self._play_config()
        with mock.patch('ds5.engine.Engine', return_value=fake):
            rc, payload = self._run([
                'waveform', 'play', 'tone',
                '--variant', 'random',
                '--loop',
                '--loop-start-frame', '480',
                '--loop-end-frame', '1440',
                '--intensity', '0.5',
                '--pan', '-0.25',
                '--priority', '3',
                '--fade-in-ms', '10',
                '--fade-out-ms', '20',
                '--seed', '9',
                '--duration-ms', '0',
            ], config=cfg)
        self.assertEqual(rc, 0, payload)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['asset'], 'tone')
        self.assertEqual(payload['play_id'], 11)
        self.assertFalse(payload['interrupted'])
        self.assertEqual(payload['stop']['ok'], True)
        self.assertEqual(fake.started, 1)
        self.assertEqual(fake.play_calls, [('tone', {
            'variant': 'random',
            'loop': True,
            'loop_start_frame': 480,
            'loop_end_frame': 1440,
            'intensity': 0.5,
            'pan': -0.25,
            'priority': 3,
            'fade_in_ms': 10.0,
            'fade_out_ms': 20.0,
            'seed': 9,
        })])
        self.assertEqual(fake.stop_all_calls, 1)
        self.assertEqual(fake.stopped, 1)
        self.assertEqual(fake.closed, 1)

    def test_play_wait_timeout_returns_error_and_cleans_up(self):
        cfg = self._play_config()
        fake = _FakePlayEngine(cfg)
        fake.link = None
        with mock.patch('ds5.engine.Engine', return_value=fake), \
                mock.patch.object(
                    cli, '_wait_engine_ready', return_value=False):
            rc, payload = self._run(
                ['waveform', 'play', 'tone', '--duration-ms', '0'],
                config=cfg)
        self.assertEqual(rc, 1)
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['error'], 'engine_not_ready')
        self.assertEqual(fake.started, 1)
        self.assertEqual(fake.stopped, 1)
        self.assertEqual(fake.stop_all_calls, 1)

    def test_play_start_failure_returns_error_and_cleans_up(self):
        cfg = self._play_config()
        fake = _FakePlayEngine(cfg)
        fake.start_result = False
        with mock.patch('ds5.engine.Engine', return_value=fake):
            rc, payload = self._run(
                ['waveform', 'play', 'tone', '--duration-ms', '0'],
                config=cfg)
        self.assertEqual(rc, 1)
        self.assertEqual(payload['error'], 'engine_start_failed')
        self.assertEqual(fake.stopped, 1)
        self.assertEqual(fake.stop_all_calls, 1)

    def test_play_keyboard_interrupt_still_stops_and_summarizes(self):
        cfg = self._play_config()
        fake = _FakePlayEngine(cfg)
        with mock.patch('ds5.engine.Engine', return_value=fake), \
                mock.patch.object(
                    cli.time, 'sleep',
                    side_effect=KeyboardInterrupt):
            rc, payload = self._run(
                ['waveform', 'play', 'tone', '--duration-ms', '50'],
                config=cfg)
        self.assertEqual(rc, 0, payload)
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['interrupted'])
        self.assertEqual(payload['play_id'], 11)
        self.assertEqual(fake.play_calls[0][0], 'tone')
        self.assertEqual(fake.stop_all_calls, 1)
        self.assertEqual(fake.stopped, 1)
        self.assertEqual(fake.closed, 1)

    def test_play_engine_error_result_is_stable_json(self):
        cfg = self._play_config()
        fake = _FakePlayEngine(cfg)
        fake.play_result = {
            'ok': False, 'play_id': None, 'error': 'asset_dir_missing',
            'message': 'asset directory unavailable'}
        with mock.patch('ds5.engine.Engine', return_value=fake):
            rc, payload = self._run(
                ['waveform', 'play', 'tone', '--duration-ms', '0'],
                config=cfg)
        self.assertEqual(rc, 1)
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['error'], 'asset_dir_missing')
        self.assertIn('asset directory', payload['message'])
        self.assertEqual(fake.stop_all_calls, 1)
        self.assertEqual(fake.stopped, 1)

    def test_play_invalid_duration_is_error(self):
        cfg = self._play_config()
        with mock.patch(
                'ds5.engine.Engine',
                side_effect=AssertionError('must not construct')):
            rc, payload = self._run(
                ['waveform', 'play', 'tone', '--duration-ms', '-1'],
                config=cfg)
        self.assertEqual(rc, 1)
        self.assertEqual(payload['error'], 'invalid_argument')


class WaveformStopStatusCliTests(WaveformCliTestCase):
    def test_stop_and_status_report_no_daemon_exit_two(self):
        for argv in (['waveform', 'stop'], ['waveform', 'status']):
            with self.subTest(argv=argv):
                rc, payload = self._run(argv)
                self.assertEqual(rc, 2)
                self.assertFalse(payload['ok'])
                self.assertEqual(payload['error'],
                                 'waveform_cli_no_daemon')
                self.assertIsInstance(payload['message'], str)
                self.assertTrue(payload['message'])


class Ds5ctlWaveformGatingTests(WaveformCliTestCase):
    def _fake_python(self, name, body):
        path = self.tmp / name
        path.write_text(body, encoding='utf-8')
        path.chmod(0o755)
        return path

    def _run_ds5ctl(self, fake_python, args):
        capture = self.tmp / f'capture-{fake_python.name}-{args[1]}.txt'
        capture.write_text('', encoding='utf-8')
        env = dict(os.environ)
        env['DS5_PYTHON'] = str(fake_python)
        env['CAPTURE_FILE'] = str(capture)
        proc = subprocess.run(
            [str(_ROOT / 'ds5ctl')] + list(args),
            env=env, capture_output=True, text=True, timeout=30)
        return proc, capture.read_text(encoding='utf-8')

    def test_shell_syntax_still_valid(self):
        subprocess.run(
            ['/bin/sh', '-n', str(_ROOT / 'ds5ctl')], check=True)

    def test_waveform_play_requires_deps_but_list_stop_status_do_not(self):
        fake = self._fake_python('fakepy', (
            '#!/bin/sh\n'
            'printf "%s\\n" "$*" >> "$CAPTURE_FILE"\n'
            'exit 0\n'))
        proc, captured = self._run_ds5ctl(fake, ['waveform', 'list'])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('-m ds5.cli waveform list', captured)
        self.assertNotIn('import numpy, scipy', captured)

        proc2, captured2 = self._run_ds5ctl(
            fake, ['waveform', 'status'])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn('-m ds5.cli waveform status', captured2)
        self.assertNotIn('import numpy, scipy', captured2)

        proc3, captured3 = self._run_ds5ctl(
            fake, ['waveform', 'play', 'tone', '--duration-ms', '0'])
        self.assertEqual(proc3.returncode, 0, proc3.stderr)
        self.assertIn('import numpy, scipy', captured3)
        self.assertIn('-m ds5.cli waveform play tone', captured3)

    def test_waveform_play_dependency_failure_prints_envcheck_message(self):
        fake = self._fake_python('fakepy_nodeps', (
            '#!/bin/sh\n'
            'printf "%s\\n" "$*" >> "$CAPTURE_FILE"\n'
            'case "$*" in\n'
            '  "-c import numpy, scipy") exit 1 ;;\n'
            '  *) exit 0 ;;\n'
            'esac\n'))
        proc, captured = self._run_ds5ctl(
            fake, ['waveform', 'play', 'tone', '--duration-ms', '0'])
        self.assertEqual(proc.returncode, 1)
        self.assertIn('numpy', proc.stderr)
        self.assertIn('import numpy, scipy', captured)
        self.assertNotIn('-m ds5.cli waveform play', captured)


if __name__ == '__main__':
    unittest.main()
