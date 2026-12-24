"""Tests for the shared stdlib-only audio host-environment helper."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import audio_env  # noqa: E402
from ds5 import audio_probe  # noqa: E402


class AudioEnvTests(unittest.TestCase):
    def test_stripped_keys_are_shared_verbatim(self):
        expected = (
            'LD_LIBRARY_PATH', 'LD_PRELOAD', 'LD_AUDIT', 'GCONV_PATH',
            'LOCPATH', 'PYTHONPATH', 'PYTHONHOME', 'GI_TYPELIB_PATH',
            'GSETTINGS_SCHEMA_DIR', 'GDK_PIXBUF_MODULE_FILE',
            'PYTHONSAFEPATH', 'DS5_LIB_DIR',
        )
        self.assertEqual(audio_env.STRIPPED_ENV_KEYS, expected)
        self.assertEqual(audio._STRIPPED_ENV_KEYS, expected)
        self.assertEqual(audio_probe.STRIPPED_ENV_KEYS, expected)

    def test_host_env_copies_strips_and_forces_c_locale(self):
        dirty = {key: f'/injected/{key}'
                 for key in audio_env.STRIPPED_ENV_KEYS}
        dirty.update({
            'LD_NOT_EXACT': 'keep-me',
            'PYTHONCUSTOM': 'keep-me-too',
            'LC_ALL': 'zh_CN.UTF-8',
            'XDG_RUNTIME_DIR': '/run/user/1000',
            'PULSE_SERVER': 'unix:/run/user/1000/pulse/native',
            'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1000/bus',
        })
        original = dict(dirty)
        cleaned = audio_env.host_env(dirty)
        self.assertEqual(dirty, original)  # input not mutated
        for key in audio_env.STRIPPED_ENV_KEYS:
            self.assertNotIn(key, cleaned)
        self.assertEqual(cleaned['LD_NOT_EXACT'], 'keep-me')
        self.assertEqual(cleaned['PYTHONCUSTOM'], 'keep-me-too')
        self.assertEqual(cleaned['LC_ALL'], 'C')
        self.assertEqual(cleaned['XDG_RUNTIME_DIR'], '/run/user/1000')
        self.assertEqual(cleaned['PULSE_SERVER'],
                         'unix:/run/user/1000/pulse/native')
        self.assertEqual(cleaned['DBUS_SESSION_BUS_ADDRESS'],
                         'unix:path=/run/user/1000/bus')

    def test_audio_wrapper_supports_no_arg_and_optional_env(self):
        with mock.patch.dict(os.environ, {
                'LD_PRELOAD': '/bad.so', 'KEEP': '1'}, clear=True):
            cleaned = audio.host_env()
            self.assertNotIn('LD_PRELOAD', cleaned)
            self.assertEqual(cleaned['KEEP'], '1')
            self.assertEqual(cleaned['LC_ALL'], 'C')
            self.assertEqual(os.environ.get('LD_PRELOAD'), '/bad.so')

        explicit = audio.host_env({'LD_LIBRARY_PATH': '/lib', 'X': '2'})
        self.assertNotIn('LD_LIBRARY_PATH', explicit)
        self.assertEqual(explicit['X'], '2')
        self.assertEqual(explicit['LC_ALL'], 'C')

    def test_probe_alias_delegates_to_shared_helper(self):
        cleaned = audio_probe.host_env({'PYTHONPATH': '/app', 'X': '1'})
        self.assertNotIn('PYTHONPATH', cleaned)
        self.assertEqual(cleaned['X'], '1')
        self.assertEqual(cleaned['LC_ALL'], 'C')

    def test_sanitize_audio_env_validation_stays_in_audio(self):
        self.assertIsNone(audio.sanitize_audio_env(None))
        with self.assertRaises(audio.AudioError):
            audio.sanitize_audio_env(['bad'])
        with self.assertRaises(audio.AudioError):
            audio.sanitize_audio_env({'': 'x'})
        with self.assertRaises(audio.AudioError):
            audio.sanitize_audio_env({'BAD=KEY': 'x'})
        with self.assertRaises(audio.AudioError):
            audio.sanitize_audio_env({'KEY': 'bad\x00value'})
        cleaned = audio.sanitize_audio_env({
            'LD_PRELOAD': '/bad.so', 'PYTHONPATH': '/app',
            'DS5_CUSTOM': 'x', 'KEEP': '1',
        })
        self.assertEqual(cleaned, {'KEEP': '1'})


class LightweightImportGuardTests(unittest.TestCase):
    def test_routing_and_env_imports_do_not_load_heavy_deps(self):
        code = """
import sys

BLOCKED = ("numpy", "scipy", "gi")


class Blocker:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in BLOCKED:
            raise ImportError("blocked " + fullname)
        return None


sys.meta_path.insert(0, Blocker())

import ds5.audio_env as audio_env
import ds5.audio_routing as routing

assert audio_env.host_env({"PYTHONPATH": "/x", "KEEP": "1"}) == {
    "KEEP": "1", "LC_ALL": "C"}
assert routing.VIRTUAL_RETRY_INTERVAL == 1.0
assert routing.DEFAULT_SINK_RESTORE_WINDOW == 3.0
assert routing.is_virtual_mic_sink("ds5-mic-dn") is True
assert routing.is_dualsense_sink("custom", "custom") is True
assert routing.select_switch_default_sink(
    ["builtin-sink"], output_sink="ds-sink") == "builtin-sink"


class Commands:
    def default_sink(self):
        return "builtin-sink"

    def list_sinks(self):
        return ["builtin-sink"]

    def set_default_sink(self, name):
        return True


cfg = routing.AudioRouting(clock=lambda: 0.0)
snap = cfg.capture_baseline(Commands())
assert snap.baseline == "builtin-sink"
assert cfg.observe(Commands(), wait=True).baseline == "builtin-sink"
loaded = [name for name in sys.modules
          if name.split(".")[0] in BLOCKED]
assert not loaded, loaded
print("ok")
"""
        result = subprocess.run(
            [sys.executable, '-c', code], cwd=_ROOT,
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('ok', result.stdout)


if __name__ == '__main__':
    unittest.main()
