"""Config load/save validation and atomic rollback tests."""
import json
import math
import os
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import config as config_mod  # noqa: E402
from ds5.config import Config, DEFAULTS  # noqa: E402


class ConfigSanitizeTests(unittest.TestCase):
    def _load_json(self, text):
        fd, path = tempfile.mkstemp(suffix='.json')
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        return Config(path=path)

    def test_load_sanitizes_wrong_types_and_ranges(self):
        cfg = self._load_json(json.dumps({
            'connection': 'wifi',
            'bridge_auto': 'yes',
            'haptics_enabled': 0,
            'speaker_enabled': None,
            'speaker_volume': 150.6,
            'speaker_preamp': 99,
            'speaker_output': '蓝牙',
            'mic_denoise': [],
            'mic_rnnoise': 'no',
            'mic_denoise_strength': 5,
            'mic_gate_threshold_db': 12,
            'minimize_to_tray': 1,
        }))
        self.assertEqual(cfg.get('connection'), 'auto')
        self.assertIs(cfg.get('bridge_auto'), DEFAULTS['bridge_auto'])
        self.assertIs(cfg.get('haptics_enabled'), DEFAULTS['haptics_enabled'])
        self.assertIs(cfg.get('speaker_enabled'), DEFAULTS['speaker_enabled'])
        self.assertEqual(cfg.get('speaker_volume'), 100)
        self.assertEqual(cfg.get('speaker_preamp'), 7)
        self.assertEqual(cfg.get('speaker_output'), '扬声器')
        self.assertIs(cfg.get('mic_denoise'), DEFAULTS['mic_denoise'])
        self.assertIs(cfg.get('mic_rnnoise'), DEFAULTS['mic_rnnoise'])
        self.assertEqual(cfg.get('mic_denoise_strength'), 1.0)
        self.assertEqual(cfg.get('mic_gate_threshold_db'), -10.0)
        self.assertIs(cfg.get('minimize_to_tray'), DEFAULTS['minimize_to_tray'])

        cfg = self._load_json(json.dumps({
            'speaker_volume': -5,
            'speaker_preamp': -2,
            'mic_denoise_strength': -0.5,
            'mic_gate_threshold_db': -200,
            'speaker_output': '耳机',
        }))
        self.assertEqual(cfg.get('speaker_volume'), 0)
        self.assertEqual(cfg.get('speaker_preamp'), 0)
        self.assertEqual(cfg.get('mic_denoise_strength'), 0.0)
        self.assertEqual(cfg.get('mic_gate_threshold_db'), -80.0)
        self.assertEqual(cfg.get('speaker_output'), '耳机')

        cfg = self._load_json(json.dumps({
            'connection': 'usb',
            'speaker_volume': 'loud',
            'speaker_preamp': None,
            'speaker_output': 3,
            'mic_denoise_strength': 'x',
            'mic_gate_threshold_db': None,
        }))
        self.assertEqual(cfg.get('connection'), 'usb')
        self.assertEqual(cfg.get('speaker_volume'), 70)
        self.assertEqual(cfg.get('speaker_preamp'), 6)
        self.assertEqual(cfg.get('speaker_output'), '扬声器')
        self.assertEqual(cfg.get('mic_denoise_strength'), 0.3)
        self.assertEqual(cfg.get('mic_gate_threshold_db'), -55.0)

    def test_user_requested_audio_mic_defaults(self):
        self.assertEqual(DEFAULTS['speaker_volume'], 70)
        self.assertEqual(DEFAULTS['speaker_preamp'], 6)
        self.assertIs(DEFAULTS['mic_denoise'], True)
        self.assertIs(DEFAULTS['mic_rnnoise'], True)
        self.assertEqual(DEFAULTS['mic_denoise_strength'], 0.3)
        self.assertEqual(DEFAULTS['mic_gate_threshold_db'], -55.0)

    def test_load_rejects_nan_infinity_and_deep_nesting(self):
        for text in (
                '{"speaker_volume": NaN, "connection": "usb"}',
                '{"speaker_volume": Infinity, "connection": "usb"}',
                '{"mic_gate_threshold_db": -Infinity, "connection": "usb"}',
        ):
            with self.subTest(text=text):
                cfg = self._load_json(text)
                self.assertEqual(cfg.get('speaker_volume'),
                                 DEFAULTS['speaker_volume'])
                self.assertEqual(cfg.get('connection'), 'auto')
        nested = '{"connection": ' + ('[' * 2000 + '0' + ']' * 2000) + '}'
        cfg = self._load_json(nested)
        self.assertEqual(cfg.get('connection'), 'auto')

    def test_direct_nonfinite_values_are_rejected_by_sanitizer(self):
        cfg = self._load_json(json.dumps({
            'speaker_volume': 10,
            'mic_gate_threshold_db': -50.0,
        }))
        self.assertEqual(config_mod._sanitize_value(
            'speaker_volume', float('nan')), 70)
        self.assertEqual(config_mod._sanitize_value(
            'mic_gate_threshold_db', float('inf')), -55.0)
        self.assertEqual(config_mod._sanitize_value(
            'speaker_volume', True), 70)
        self.assertEqual(config_mod._sanitize_value(
            'speaker_volume', 10 ** 400), 70)
        self.assertFalse(math.isnan(cfg.get('mic_gate_threshold_db')))


class ConfigPersistenceTests(unittest.TestCase):
    def test_save_rejects_nan_without_touching_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            cfg = Config(path=path)
            cfg.set('speaker_volume', 33)
            with open(path, 'rb') as f:
                before = f.read()
            cfg.set('speaker_volume', float('nan'), save=False)
            with self.assertRaises(ValueError):
                cfg.save()
            with open(path, 'rb') as f:
                after = f.read()
            self.assertEqual(before, after)
            self.assertFalse(any(name.endswith('.tmp')
                                 for name in os.listdir(tmp)))

    def test_set_and_update_roll_back_memory_when_save_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            cfg = Config(path=path)
            cfg.set('speaker_volume', 33)
            with mock.patch.object(cfg, 'save', side_effect=OSError('ro')):
                with self.assertRaises(OSError):
                    cfg.set('speaker_volume', 44)
                self.assertEqual(cfg.get('speaker_volume'), 33)
                with self.assertRaises(OSError):
                    cfg.set('brand_new_key', 1)
                self.assertIsNone(cfg.get('brand_new_key'))
                with self.assertRaises(OSError):
                    cfg.update({'speaker_volume': 55,
                                'bridge_auto': False})
                self.assertEqual(cfg.get('speaker_volume'), 33)
                self.assertIs(cfg.get('bridge_auto'), True)
            reloaded = Config(path=path)
            self.assertEqual(reloaded.get('speaker_volume'), 33)
            self.assertIs(reloaded.get('bridge_auto'), True)


class ConfigXDGTests(unittest.TestCase):
    def test_invalid_xdg_config_home_falls_back_to_dot_config(self):
        bad_paths = [
            '',
            'relative/config',
            '/tmp/../config',
            '/tmp/config..backup',
            '/tmp/bad\nname',
            '/tmp/bad\x01name',
            '/tmp/bad\x7fname',
        ]
        with mock.patch.object(config_mod.os.path, 'expanduser',
                               return_value='/home/tester/.config'):
            for bad in bad_paths:
                with self.subTest(bad=bad):
                    with mock.patch.dict(
                            os.environ, {'XDG_CONFIG_HOME': bad},
                            clear=False):
                        self.assertEqual(
                            config_mod._config_dir(),
                            '/home/tester/.config/dualsense-linux')
        with mock.patch.object(config_mod.os.path, 'expanduser') as expandume:
            with mock.patch.dict(
                    os.environ, {'XDG_CONFIG_HOME': '/custom/xdg'},
                    clear=False):
                self.assertEqual(config_mod._config_dir(),
                                 '/custom/xdg/dualsense-linux')
            expandume.assert_not_called()


if __name__ == '__main__':
    unittest.main()
