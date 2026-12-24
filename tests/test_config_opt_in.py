"""Opt-in config schema, sanitisation and persistence tests."""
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
from ds5.config import (  # noqa: E402
    CONFIG_SCHEMA,
    DEFAULTS,
    OPT_IN_DEFAULTS,
    Config,
)

EXPECTED_OPT_IN_DEFAULTS = {
    'waveform_bus_enabled': False,
    'haptic_waveform_enabled': False,
    'event_scheduler_enabled': False,
    'latency_telemetry_enabled': False,
    'speaker_cue_enabled': False,
    'speaker_sync_enabled': False,
    'haptic_compensation_enabled': False,
    'haptic_compensation_allow_firmware_mismatch': False,
    'device_capabilities_enabled': False,
    'bt_haptics_downsampler': 'legacy',
    'bt_haptics_dither': 'none',
    'bt_haptics_noise_shaping': 'none',
    'control_arbiter_mode': 'off',
    'audio_capture_backend': 'legacy',
    'speaker_sync_target': 'auto',
    'haptic_compensation_profile': 'auto',
    'bt_haptic_silence_level': 255,
    'bt_stream_latency_byte': 32,
    'bt_max_pending_packets': 3,
    'bt_iso_out_queue_max': 4,
    'audio_output_latency_ms': 20,
    'audio_capture_latency_ms': 20,
    'audio_capture_process_time_ms': 10,
    'speaker_cue_delay_ms': 0,
    'haptic_asset_max_file_bytes': 16777216,
    'haptic_asset_cache_bytes': 33554432,
    'haptic_asset_max_files': 256,
    'haptic_waveform_max_voices': 8,
    'haptic_waveform_seed': 0,
    'haptic_asset_max_duration_s': 30.0,
    'haptic_compensation_max_boost_db': 6.0,
    'haptic_compensation_headroom_db': 3.0,
    'audio_capture_sink': '',
    'haptic_assets_dir': '',
}

EXPECTED_ENUM_VALUES = {
    'bt_haptics_downsampler': {'legacy', 'quality'},
    'bt_haptics_dither': {'none', 'tpdf'},
    'bt_haptics_noise_shaping': {'none', 'first_order'},
    'control_arbiter_mode': {'off', 'observe', 'enforce'},
    'audio_capture_backend': {'legacy', 'auto', 'pulse', 'pipewire'},
    'speaker_sync_target': {'auto', 'speaker', 'haptic'},
    'haptic_compensation_profile': {'auto', 'none'},
}

BOOL_KEYS = (
    'waveform_bus_enabled',
    'haptic_waveform_enabled',
    'event_scheduler_enabled',
    'latency_telemetry_enabled',
    'speaker_cue_enabled',
    'speaker_sync_enabled',
    'haptic_compensation_enabled',
    'haptic_compensation_allow_firmware_mismatch',
    'device_capabilities_enabled',
)

ENUMS = {
    'bt_haptics_downsampler': ('legacy', 'quality'),
    'bt_haptics_dither': ('none', 'tpdf'),
    'bt_haptics_noise_shaping': ('none', 'first_order'),
    'control_arbiter_mode': ('off', 'observe', 'enforce'),
    'audio_capture_backend': ('legacy', 'auto', 'pulse', 'pipewire'),
    'speaker_sync_target': ('auto', 'speaker', 'haptic'),
    'haptic_compensation_profile': ('auto', 'none'),
}

INT_RANGES = {
    'bt_haptic_silence_level': (0, 32767),
    'bt_max_pending_packets': (1, 8),
    'bt_iso_out_queue_max': (1, 16),
    'audio_output_latency_ms': (2, 1000),
    'audio_capture_latency_ms': (2, 1000),
    'audio_capture_process_time_ms': (1, 100),
    'speaker_cue_delay_ms': (0, 200),
    'haptic_asset_max_file_bytes': (65536, 134217728),
    'haptic_asset_cache_bytes': (1048576, 268435456),
    'haptic_asset_max_files': (1, 4096),
    'haptic_waveform_max_voices': (1, 8),
    'haptic_waveform_seed': (0, 4294967295),
}

FLOAT_RANGES = {
    'haptic_asset_max_duration_s': (0.05, 120.0),
    'haptic_compensation_max_boost_db': (0.0, 12.0),
    'haptic_compensation_headroom_db': (0.0, 12.0),
}

BAD_NUMBERS = (
    float('nan'),
    float('inf'),
    float('-inf'),
    True,
    False,
    '5',
    None,
    [],
    {},
    10 ** 400,
)


class OptInSchemaTests(unittest.TestCase):
    def test_schema_and_defaults_keys_match_and_do_not_overlap_defaults(self):
        self.assertEqual(len(DEFAULTS), 16)
        self.assertEqual(len(EXPECTED_OPT_IN_DEFAULTS), 34)
        self.assertEqual(OPT_IN_DEFAULTS, EXPECTED_OPT_IN_DEFAULTS)
        self.assertEqual(set(OPT_IN_DEFAULTS), set(CONFIG_SCHEMA))
        self.assertEqual(set(CONFIG_SCHEMA), set(EXPECTED_OPT_IN_DEFAULTS))
        self.assertFalse(set(OPT_IN_DEFAULTS) & set(DEFAULTS))
        for key, expected_default in EXPECTED_OPT_IN_DEFAULTS.items():
            with self.subTest(key=key):
                self.assertEqual(OPT_IN_DEFAULTS[key], expected_default)
                descriptor = CONFIG_SCHEMA[key]
                self.assertEqual(descriptor['default'], expected_default)
                self.assertIn('type', descriptor)
                self.assertIn(descriptor['type'],
                              ('bool', 'enum', 'int', 'float', 'str'))
                if descriptor['type'] == 'enum':
                    self.assertIn('values', descriptor)
                elif descriptor['type'] in ('int', 'float'):
                    if 'values' in descriptor:
                        self.assertIn('values', descriptor)
                    else:
                        self.assertIn('min', descriptor)
                        self.assertIn('max', descriptor)
                        self.assertLessEqual(descriptor['min'],
                                             descriptor['max'])
                        self.assertTrue(descriptor['min'] <=
                                        descriptor['default'] <=
                                        descriptor['max'])
                elif descriptor['type'] == 'str':
                    self.assertIn('kind', descriptor)
                    self.assertIn('max_length', descriptor)
        enum_keys = {key for key, descriptor in CONFIG_SCHEMA.items()
                     if descriptor['type'] == 'enum'}
        self.assertEqual(enum_keys, set(EXPECTED_ENUM_VALUES))
        for key, expected_values in EXPECTED_ENUM_VALUES.items():
            with self.subTest(key=key):
                self.assertEqual(
                    set(CONFIG_SCHEMA[key]['values']), expected_values)

    def test_default_config_data_and_opt_in_lookups(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(path=os.path.join(tmp, 'config.json'))
            self.assertEqual(cfg.data, DEFAULTS)
            self.assertFalse(any(k in cfg.data for k in OPT_IN_DEFAULTS))
            for key, default in OPT_IN_DEFAULTS.items():
                with self.subTest(key=key):
                    self.assertEqual(cfg.get(key), default)
            self.assertEqual(cfg.get('missing_key'), None)
            self.assertEqual(cfg.get('missing_key', 42), 42)
            # The opt-in default wins over the caller fallback.
            self.assertIs(cfg.get('waveform_bus_enabled', True), False)

    def test_schema_lookup_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(path=os.path.join(tmp, 'config.json'))
            cfg.data['speaker_volume'] = 11
            cfg.data['bt_max_pending_packets'] = 7
            self.assertEqual(cfg.get('speaker_volume'), 11)
            self.assertEqual(cfg.get('bt_max_pending_packets'), 7)
            cfg.data.pop('bt_max_pending_packets')
            self.assertEqual(cfg.get('bt_max_pending_packets'), 3)


class OptInSanitizeTests(unittest.TestCase):
    def test_bool_keys_require_exact_bool(self):
        for key in BOOL_KEYS:
            with self.subTest(key=key):
                self.assertIs(OPT_IN_DEFAULTS[key], False)
                self.assertIs(
                    config_mod._sanitize_opt_in_value(key, True), True)
                self.assertIs(
                    config_mod._sanitize_opt_in_value(key, False), False)
                for bad in (0, 1, 'true', 'false', None, [], {}, 0.0, 1.0):
                    with self.subTest(key=key, bad=repr(bad)):
                        self.assertIs(
                            config_mod._sanitize_opt_in_value(key, bad),
                            False)

    def test_enum_keys_valid_and_invalid(self):
        for key, values in ENUMS.items():
            with self.subTest(key=key):
                for value in values:
                    self.assertEqual(
                        config_mod._sanitize_opt_in_value(key, value), value)
                for bad in ('bogus', '', 'LEGACY', None, 1, True,
                            ['legacy'], {'legacy': 1}):
                    with self.subTest(key=key, bad=repr(bad)):
                        self.assertEqual(
                            config_mod._sanitize_opt_in_value(key, bad),
                            OPT_IN_DEFAULTS[key])

    def test_int_range_keys_clamp_round_and_reject_nonfinite(self):
        for key, (lo, hi) in INT_RANGES.items():
            default = OPT_IN_DEFAULTS[key]
            with self.subTest(key=key):
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, lo), lo)
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, hi), hi)
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, lo - 1), lo)
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, hi + 1), hi)
                if lo < hi:
                    self.assertEqual(
                        config_mod._sanitize_opt_in_value(key, lo + 0.4),
                        lo)
                    self.assertEqual(
                        config_mod._sanitize_opt_in_value(key, lo + 0.6),
                        lo + 1)
                for bad in BAD_NUMBERS:
                    with self.subTest(key=key, bad=repr(bad)):
                        self.assertEqual(
                            config_mod._sanitize_opt_in_value(key, bad),
                            default)

    def test_int_range_specific_boundaries(self):
        cases = (
            ('bt_haptic_silence_level', 0, 0),
            ('bt_haptic_silence_level', 32767, 32767),
            ('bt_haptic_silence_level', -1, 0),
            ('bt_haptic_silence_level', 40000, 32767),
            ('bt_haptic_silence_level', 254.4, 254),
            ('bt_haptic_silence_level', 254.6, 255),
            ('bt_max_pending_packets', 0, 1),
            ('bt_max_pending_packets', 9, 8),
            ('bt_max_pending_packets', 3.6, 4),
            ('bt_iso_out_queue_max', 0, 1),
            ('bt_iso_out_queue_max', 17, 16),
            ('audio_output_latency_ms', 1, 2),
            ('audio_output_latency_ms', 1001, 1000),
            ('audio_capture_latency_ms', 1, 2),
            ('audio_capture_latency_ms', 1001, 1000),
            ('audio_capture_process_time_ms', 0, 1),
            ('audio_capture_process_time_ms', 101, 100),
            ('speaker_cue_delay_ms', -1, 0),
            ('speaker_cue_delay_ms', 201, 200),
            ('haptic_asset_max_file_bytes', 65535, 65536),
            ('haptic_asset_max_file_bytes', 134217729, 134217728),
            ('haptic_asset_cache_bytes', 1048575, 1048576),
            ('haptic_asset_cache_bytes', 268435457, 268435456),
            ('haptic_asset_max_files', 0, 1),
            ('haptic_asset_max_files', 4097, 4096),
            ('haptic_waveform_max_voices', 0, 1),
            ('haptic_waveform_max_voices', 9, 8),
            ('haptic_waveform_seed', -1, 0),
            ('haptic_waveform_seed', 4294967296, 4294967295),
            ('haptic_asset_max_file_bytes', 10, 65536),
        )
        for key, value, expected in cases:
            with self.subTest(key=key, value=repr(value)):
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, value), expected)

    def test_bt_stream_latency_byte_only_accepts_16_32_64(self):
        for value in (16, 32, 64, 16.0, 32.0, 64.0):
            with self.subTest(value=value):
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(
                        'bt_stream_latency_byte', value),
                    int(value))
        self.assertEqual(
            config_mod._sanitize_opt_in_value(
                'bt_stream_latency_byte', 16.2), 16)
        for bad in (0, 8, 17, 31, 33, 63, 65, 128, -16, 16.6, 17.0, 32.6,
                    *BAD_NUMBERS):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(
                        'bt_stream_latency_byte', bad),
                    32)

    def test_float_keys_clamp_and_reject_nonfinite(self):
        for key, (lo, hi) in FLOAT_RANGES.items():
            default = OPT_IN_DEFAULTS[key]
            with self.subTest(key=key):
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, lo), lo)
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, hi), hi)
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, lo - 1), lo)
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, hi + 1), hi)
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, lo + 0.001),
                    lo + 0.001)
                self.assertIsInstance(
                    config_mod._sanitize_opt_in_value(key, 5), float)
                for bad in BAD_NUMBERS:
                    with self.subTest(key=key, bad=repr(bad)):
                        self.assertEqual(
                            config_mod._sanitize_opt_in_value(key, bad),
                            default)

    def test_audio_capture_sink_safety(self):
        key = 'audio_capture_sink'
        for good, expected in (
            ('', ''),
            ('alsa_output.pci-0000_00_1f.3.analog-stereo',
             'alsa_output.pci-0000_00_1f.3.analog-stereo'),
            ('my_sink', 'my_sink'),
            ('  padded  ', 'padded'),
            ('x' * 256, 'x' * 256),
        ):
            with self.subTest(good=good):
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, good), expected)
        for bad in (
            '-leading-dash',
            ' -leading-dash',
            '\t-dash',
            '   ',
            '\x00',
            'sink\x00name',
            'sink\x01name',
            'sink\nname',
            'sink\x1fname',
            'sink\x7fname',
            'sink\x85name',
            'sink\x9fname',
            '\ud800',
            'sink\ud800name',
            'sink\udfffname',
            'x' * 257,
            None,
            123,
            True,
            ['sink'],
            {'sink': 1},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, bad), '')

    def test_haptic_assets_dir_validation(self):
        key = 'haptic_assets_dir'
        for good in (
            '/srv/assets',
            '/tmp/a b/haptics',
            '~/assets',
            '~/assets/nested',
            '~',
            '/' + 'x' * 4095,
        ):
            with self.subTest(good=good[:40]):
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, good), good)
        self.assertEqual(
            config_mod._sanitize_opt_in_value(key, ''), '')
        for bad in (
            'relative/assets',
            './assets',
            '../assets',
            '~user/assets',
            ' /abs',
            '/tmp/a\x00b',
            '/tmp/a\x01b',
            '/tmp/a\nb',
            '/tmp/a\x7fb',
            '/tmp/a\x85b',
            '/tmp/\ud800',
            '/tmp/a\udfffb',
            '/' + 'x' * 4096,
            None,
            123,
            True,
            ['/tmp'],
            {'path': '/tmp'},
        ):
            with self.subTest(bad=repr(bad)[:60]):
                self.assertEqual(
                    config_mod._sanitize_opt_in_value(key, bad), '')

    def test_unknown_key_fallback(self):
        self.assertIsNone(
            config_mod._sanitize_opt_in_value('not_a_key', 'value'))
        self.assertIsNone(
            config_mod._sanitize_opt_in_value('speaker_volume', 150))

    def test_config_sanitize_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(path=os.path.join(tmp, 'config.json'))
            self.assertEqual(cfg.sanitize('speaker_volume', 150), 100)
            self.assertEqual(cfg.sanitize('connection', 'wifi'), 'auto')
            self.assertEqual(cfg.sanitize('bt_stream_latency_byte', 17), 32)
            self.assertIs(
                cfg.sanitize('haptic_waveform_enabled', 'x'), False)
            self.assertEqual(
                cfg.sanitize('audio_capture_sink', '-bad'), '')
            self.assertEqual(
                cfg.sanitize('haptic_assets_dir', 'relative'), '')
            sentinel = {'raw': object()}
            self.assertIs(cfg.sanitize('unknown_key', sentinel), sentinel)
            nan = float('nan')
            raw_nan = cfg.sanitize('unknown_key', nan)
            self.assertTrue(math.isnan(raw_nan))


class OptInLoadTests(unittest.TestCase):
    def _load_json(self, payload):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, 'config.json')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(json.dumps(payload))
        return path, Config(path=path)

    def test_load_sanitizes_opt_in_keys_and_ignores_unknown(self):
        path, cfg = self._load_json({
            'waveform_bus_enabled': True,
            'bt_stream_latency_byte': 64,
            'bt_max_pending_packets': 99,
            'bt_haptics_downsampler': 'quality',
            'bt_haptics_dither': 'bogus',
            'audio_capture_sink': 'safe_sink',
            'haptic_assets_dir': 'relative/path',
            'haptic_asset_max_duration_s': 12.5,
            'haptic_waveform_enabled': 'yes',
            'unknown_key': {'nested': True},
            'speaker_volume': 150,
            'connection': 'wifi',
        })
        self.assertIs(cfg.get('waveform_bus_enabled'), True)
        self.assertEqual(cfg.get('bt_stream_latency_byte'), 64)
        self.assertEqual(cfg.get('bt_max_pending_packets'), 8)
        self.assertEqual(cfg.get('bt_haptics_downsampler'), 'quality')
        self.assertEqual(cfg.get('bt_haptics_dither'), 'none')
        self.assertEqual(cfg.get('audio_capture_sink'), 'safe_sink')
        self.assertEqual(cfg.get('haptic_assets_dir'), '')
        self.assertEqual(cfg.get('haptic_asset_max_duration_s'), 12.5)
        self.assertIs(cfg.get('haptic_waveform_enabled'), False)
        self.assertIsNone(cfg.get('unknown_key'))
        self.assertNotIn('unknown_key', cfg.data)
        # Old keys keep the original sanitizer behaviour.
        self.assertEqual(cfg.get('speaker_volume'), 100)
        self.assertEqual(cfg.get('connection'), 'auto')
        # Sanitized values are persisted by save and survive a reload.
        cfg.save()
        with open(path, encoding='utf-8') as f:
            stored = json.load(f)
        self.assertEqual(stored['bt_max_pending_packets'], 8)
        self.assertIs(stored['haptic_waveform_enabled'], False)
        self.assertNotIn('unknown_key', stored)
        reloaded = Config(path=path)
        self.assertEqual(reloaded.get('bt_stream_latency_byte'), 64)
        self.assertEqual(reloaded.get('bt_max_pending_packets'), 8)
        self.assertEqual(reloaded.get('audio_capture_sink'), 'safe_sink')

    def test_old_config_does_not_grow_opt_in_keys(self):
        path, cfg = self._load_json({
            'speaker_volume': 42,
            'mic_denoise': False,
            'unknown': 1,
        })
        self.assertEqual(cfg.get('speaker_volume'), 42)
        self.assertIs(cfg.get('mic_denoise'), False)
        self.assertEqual(set(cfg.data), set(DEFAULTS))
        self.assertFalse(any(k in cfg.data for k in OPT_IN_DEFAULTS))
        self.assertNotIn('unknown', cfg.data)
        cfg.save()
        with open(path, encoding='utf-8') as f:
            stored = json.load(f)
        self.assertEqual(set(stored), set(DEFAULTS))
        self.assertFalse(any(k in stored for k in OPT_IN_DEFAULTS))
        self.assertNotIn('unknown', stored)

    def test_load_without_file_has_only_old_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            cfg = Config(path=path)
            self.assertEqual(cfg.data, DEFAULTS)
            self.assertFalse(any(k in cfg.data for k in OPT_IN_DEFAULTS))

    def test_load_rejects_surrogates_and_saves_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            with open(path, 'w', encoding='utf-8') as f:
                # ensure_ascii=True escapes lone surrogates, so the input file
                # itself is valid ASCII JSON.
                f.write(json.dumps({
                    'audio_capture_sink': '\ud800',
                    'haptic_assets_dir': '/tmp/\ud800',
                    'waveform_bus_enabled': True,
                }))
            cfg = Config(path=path)
            self.assertEqual(cfg.get('audio_capture_sink'), '')
            self.assertEqual(cfg.get('haptic_assets_dir'), '')
            self.assertEqual(cfg.data['audio_capture_sink'], '')
            self.assertEqual(cfg.data['haptic_assets_dir'], '')
            self.assertIs(cfg.get('waveform_bus_enabled'), True)
            # Saving must not raise UnicodeEncodeError for the sanitized data.
            cfg.save()
            with open(path, encoding='utf-8') as f:
                stored = json.load(f)
            self.assertEqual(stored['audio_capture_sink'], '')
            self.assertEqual(stored['haptic_assets_dir'], '')
            self.assertIs(stored['waveform_bus_enabled'], True)
            reloaded = Config(path=path)
            self.assertEqual(reloaded.get('audio_capture_sink'), '')
            self.assertEqual(reloaded.get('haptic_assets_dir'), '')


class OptInLegacyMigrationTests(unittest.TestCase):
    def _paths(self, tmp):
        xdg = os.path.join(tmp, 'xdg')
        legacy_path = os.path.join(xdg, 'dualsense-linux', 'config.json')
        new_path = os.path.join(xdg, 'ds5hub-linux', 'config.json')
        os.makedirs(os.path.dirname(legacy_path))
        return xdg, new_path, legacy_path

    def _migrate(self, new_path, legacy_path):
        # Match the module-level default path so Config.load takes the real
        # index>0 legacy migration branch (with a real save, not a mock).
        with mock.patch.object(config_mod, 'CONFIG_PATH', new_path), \
                mock.patch.object(config_mod, 'LEGACY_CONFIG_PATH',
                                  legacy_path):
            return Config(path=new_path)

    def test_legacy_old_config_migration_saves_exact_default_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg, new_path, legacy_path = self._paths(tmp)
            payload = json.dumps({
                'speaker_volume': 42,
                'mic_denoise': False,
                'unknown_key': 'ignored',
            })
            with open(legacy_path, 'w', encoding='utf-8') as f:
                f.write(payload)
            with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': xdg}):
                cfg = self._migrate(new_path, legacy_path)
            self.assertEqual(cfg.get('speaker_volume'), 42)
            self.assertIs(cfg.get('mic_denoise'), False)
            self.assertTrue(os.path.isfile(new_path))
            with open(new_path, encoding='utf-8') as f:
                stored = json.load(f)
            self.assertEqual(set(stored), set(DEFAULTS))
            self.assertEqual(len(stored), 16)
            self.assertEqual(stored, {**DEFAULTS, 'speaker_volume': 42,
                                      'mic_denoise': False})
            self.assertNotIn('unknown_key', stored)
            self.assertFalse(any(k in stored for k in OPT_IN_DEFAULTS))
            # The legacy file stays as the rollback backup.
            with open(legacy_path, encoding='utf-8') as f:
                self.assertEqual(f.read(), payload)

    def test_legacy_opt_in_payload_is_sanitized_before_migration_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg, new_path, legacy_path = self._paths(tmp)
            payload = json.dumps({
                'speaker_volume': 150,
                'waveform_bus_enabled': True,
                'haptic_waveform_enabled': 'yes',
                'bt_stream_latency_byte': 17,
                'bt_haptics_dither': 'tpdf',
                'bt_haptics_downsampler': 'bogus',
                'audio_capture_sink': '-bad',
                'haptic_assets_dir': '~/assets',
                'haptic_asset_max_duration_s': 500,
                'unknown_key': 'ignored',
            })
            with open(legacy_path, 'w', encoding='utf-8') as f:
                f.write(payload)
            with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': xdg}):
                cfg = self._migrate(new_path, legacy_path)
            self.assertTrue(os.path.isfile(new_path))
            with open(new_path, encoding='utf-8') as f:
                stored = json.load(f)
            self.assertEqual(stored['speaker_volume'], 100)
            self.assertIs(stored['waveform_bus_enabled'], True)
            self.assertIs(stored['haptic_waveform_enabled'], False)
            self.assertEqual(stored['bt_stream_latency_byte'], 32)
            self.assertEqual(stored['bt_haptics_dither'], 'tpdf')
            self.assertEqual(stored['bt_haptics_downsampler'], 'legacy')
            self.assertEqual(stored['audio_capture_sink'], '')
            self.assertEqual(stored['haptic_assets_dir'], '~/assets')
            self.assertEqual(stored['haptic_asset_max_duration_s'], 120.0)
            self.assertNotIn('unknown_key', stored)
            self.assertEqual(
                set(stored),
                set(DEFAULTS) | {
                    'waveform_bus_enabled',
                    'haptic_waveform_enabled',
                    'bt_stream_latency_byte',
                    'bt_haptics_dither',
                    'bt_haptics_downsampler',
                    'audio_capture_sink',
                    'haptic_assets_dir',
                    'haptic_asset_max_duration_s',
                })
            # Reloading the migrated file keeps the sanitized values.
            reloaded = Config(path=new_path)
            self.assertEqual(reloaded.get('speaker_volume'), 100)
            self.assertEqual(reloaded.get('bt_stream_latency_byte'), 32)
            self.assertIs(reloaded.get('haptic_waveform_enabled'), False)
            self.assertEqual(reloaded.get('haptic_assets_dir'), '~/assets')
            with open(legacy_path, encoding='utf-8') as f:
                self.assertEqual(f.read(), payload)


class OptInSetUpdateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, 'config.json')
        self.cfg = Config(path=self.path)

    def test_set_sanitizes_opt_in_keys(self):
        self.cfg.set('bt_stream_latency_byte', 17)
        self.assertEqual(self.cfg.get('bt_stream_latency_byte'), 32)
        self.assertEqual(self.cfg.data['bt_stream_latency_byte'], 32)
        self.cfg.set('haptic_waveform_enabled', 'x')
        self.assertIs(self.cfg.get('haptic_waveform_enabled'), False)
        self.assertIs(self.cfg.data['haptic_waveform_enabled'], False)
        self.cfg.set('haptic_waveform_enabled', True)
        self.assertIs(self.cfg.get('haptic_waveform_enabled'), True)
        self.cfg.set('bt_max_pending_packets', 100)
        self.assertEqual(self.cfg.get('bt_max_pending_packets'), 8)
        self.cfg.set('audio_capture_sink', '-bad')
        self.assertEqual(self.cfg.get('audio_capture_sink'), '')
        self.cfg.set('haptic_assets_dir', '/ok/dir')
        self.assertEqual(self.cfg.get('haptic_assets_dir'), '/ok/dir')
        reloaded = Config(path=self.path)
        self.assertEqual(reloaded.get('bt_stream_latency_byte'), 32)
        self.assertEqual(reloaded.get('bt_max_pending_packets'), 8)
        self.assertEqual(reloaded.get('haptic_assets_dir'), '/ok/dir')

    def test_set_old_keys_stays_raw_and_nan_contract(self):
        self.cfg.set('speaker_volume', 33)
        with open(self.path, 'rb') as f:
            before = f.read()
        self.cfg.set('speaker_volume', float('nan'), save=False)
        self.assertTrue(math.isnan(self.cfg.data['speaker_volume']))
        with self.assertRaises(ValueError):
            self.cfg.save()
        with open(self.path, 'rb') as f:
            self.assertEqual(f.read(), before)
        self.assertFalse(any(name.endswith('.tmp')
                             for name in os.listdir(self._tmp.name)))

    def test_set_unknown_key_stays_raw(self):
        self.cfg.set('not_in_schema', float('nan'), save=False)
        self.assertTrue(math.isnan(self.cfg.data['not_in_schema']))
        self.cfg.set('not_in_schema', {'x': 1}, save=False)
        self.assertEqual(self.cfg.get('not_in_schema'), {'x': 1})

    def test_set_rejects_surrogates_and_saves_safely(self):
        self.cfg.set('audio_capture_sink', '\ud800')
        self.assertEqual(self.cfg.get('audio_capture_sink'), '')
        self.assertEqual(self.cfg.data['audio_capture_sink'], '')
        self.cfg.set('haptic_assets_dir', '/tmp/\ud800')
        self.assertEqual(self.cfg.get('haptic_assets_dir'), '')
        self.assertEqual(self.cfg.data['haptic_assets_dir'], '')
        reloaded = Config(path=self.path)
        self.assertEqual(reloaded.get('audio_capture_sink'), '')
        self.assertEqual(reloaded.get('haptic_assets_dir'), '')

    def test_set_rolls_back_opt_in_and_old_keys_on_save_failure(self):
        self.cfg.set('bt_max_pending_packets', 5)
        self.cfg.set('speaker_volume', 33)
        with mock.patch.object(self.cfg, 'save', side_effect=OSError('ro')):
            with self.assertRaises(OSError):
                self.cfg.set('bt_max_pending_packets', 8)
            self.assertEqual(self.cfg.get('bt_max_pending_packets'), 5)
            self.assertEqual(self.cfg.data['bt_max_pending_packets'], 5)
            with self.assertRaises(OSError):
                self.cfg.set('waveform_bus_enabled', True)
            self.assertIs(self.cfg.get('waveform_bus_enabled'), False)
            self.assertNotIn('waveform_bus_enabled', self.cfg.data)
            with self.assertRaises(OSError):
                self.cfg.set('speaker_volume', 44)
            self.assertEqual(self.cfg.get('speaker_volume'), 33)
            with self.assertRaises(OSError):
                self.cfg.set('unknown_key_2', 1)
            self.assertIsNone(self.cfg.get('unknown_key_2'))
        reloaded = Config(path=self.path)
        self.assertEqual(reloaded.get('bt_max_pending_packets'), 5)
        self.assertEqual(reloaded.get('speaker_volume'), 33)

    def test_update_sanitizes_opt_in_and_keeps_old_keys_raw(self):
        self.cfg.update({
            'bt_stream_latency_byte': 63,
            'haptic_waveform_enabled': 'yes',
            'speaker_cue_delay_ms': 999,
            'audio_capture_sink': ' -sink',
            'speaker_volume': 42,
            'unknown_key': 'raw',
        }, save=False)
        self.assertEqual(self.cfg.data['bt_stream_latency_byte'], 32)
        self.assertIs(self.cfg.data['haptic_waveform_enabled'], False)
        self.assertEqual(self.cfg.data['speaker_cue_delay_ms'], 200)
        self.assertEqual(self.cfg.data['audio_capture_sink'], '')
        self.assertEqual(self.cfg.data['speaker_volume'], 42)
        self.assertEqual(self.cfg.data['unknown_key'], 'raw')

        self.cfg.update({'speaker_volume': float('nan')}, save=False)
        self.assertTrue(math.isnan(self.cfg.data['speaker_volume']))
        with self.assertRaises(ValueError):
            self.cfg.save()

    def test_update_saves_sanitized_values(self):
        self.cfg.update({
            'bt_haptics_dither': 'tpdf',
            'haptic_waveform_seed': 4294967296,
        })
        reloaded = Config(path=self.path)
        self.assertEqual(reloaded.get('bt_haptics_dither'), 'tpdf')
        self.assertEqual(reloaded.get('haptic_waveform_seed'), 4294967295)

    def test_update_mixed_rolls_back_atomically_on_save_failure(self):
        self.cfg.set('bt_iso_out_queue_max', 6)
        self.cfg.set('speaker_volume', 33)
        with mock.patch.object(self.cfg, 'save', side_effect=OSError('ro')):
            with self.assertRaises(OSError):
                self.cfg.update({
                    'bt_iso_out_queue_max': 12,
                    'waveform_bus_enabled': True,
                    'speaker_volume': 55,
                    'bridge_auto': False,
                    'unknown_key': 1,
                })
            self.assertEqual(self.cfg.get('bt_iso_out_queue_max'), 6)
            self.assertEqual(self.cfg.data['bt_iso_out_queue_max'], 6)
            self.assertIs(self.cfg.get('waveform_bus_enabled'), False)
            self.assertNotIn('waveform_bus_enabled', self.cfg.data)
            self.assertEqual(self.cfg.get('speaker_volume'), 33)
            self.assertIs(self.cfg.get('bridge_auto'), True)
            self.assertNotIn('unknown_key', self.cfg.data)
        reloaded = Config(path=self.path)
        self.assertEqual(reloaded.get('bt_iso_out_queue_max'), 6)
        self.assertEqual(reloaded.get('speaker_volume'), 33)

    def test_update_save_false_does_not_roll_back(self):
        with mock.patch.object(self.cfg, 'save',
                               side_effect=AssertionError('save called')):
            self.cfg.update({
                'bt_max_pending_packets': 0,
                'speaker_volume': 55,
            }, save=False)
        self.assertEqual(self.cfg.get('bt_max_pending_packets'), 1)
        self.assertEqual(self.cfg.get('speaker_volume'), 55)


class OptInResetAndSaveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, 'config.json')
        self.cfg = Config(path=self.path)

    def test_reset_clears_opt_in_overrides_and_saves_old_defaults(self):
        self.cfg.set('haptic_waveform_enabled', True, save=False)
        self.cfg.set('bt_stream_latency_byte', 64, save=False)
        self.cfg.set('speaker_volume', 10, save=False)
        self.assertIn('haptic_waveform_enabled', self.cfg.data)
        self.assertIn('bt_stream_latency_byte', self.cfg.data)
        self.cfg.reset()
        self.assertEqual(self.cfg.data, DEFAULTS)
        self.assertFalse(any(k in self.cfg.data for k in OPT_IN_DEFAULTS))
        self.assertIs(self.cfg.get('haptic_waveform_enabled'), False)
        self.assertEqual(self.cfg.get('bt_stream_latency_byte'), 32)
        with open(self.path, encoding='utf-8') as f:
            stored = json.load(f)
        self.assertEqual(stored, DEFAULTS)
        self.assertEqual(list(stored), list(DEFAULTS))

    def test_reset_rolls_back_on_save_failure_including_opt_in(self):
        self.cfg.set('haptic_waveform_enabled', True, save=False)
        self.cfg.set('speaker_volume', 10, save=False)
        with mock.patch.object(self.cfg, 'save', side_effect=OSError('ro')):
            with self.assertRaises(OSError):
                self.cfg.reset()
            self.assertIs(self.cfg.get('haptic_waveform_enabled'), True)
            self.assertEqual(self.cfg.get('speaker_volume'), 10)
            self.assertIn('haptic_waveform_enabled', self.cfg.data)

    def test_default_save_writes_only_the_old_16_keys(self):
        cfg = Config(path=self.path)
        self.assertEqual(cfg.data, DEFAULTS)
        cfg.save()
        with open(self.path, encoding='utf-8') as f:
            stored = json.load(f)
        self.assertEqual(set(stored), set(DEFAULTS))
        self.assertEqual(len(stored), 16)
        self.assertEqual(list(stored), list(DEFAULTS))
        self.assertEqual(stored, DEFAULTS)
        self.assertFalse(any(k in stored for k in OPT_IN_DEFAULTS))


if __name__ == '__main__':
    unittest.main()
