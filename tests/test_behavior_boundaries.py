"""Behavior boundary tests that run without real DualSense hardware.

Covers wire-format parsing/building boundaries, configuration sanitisation,
audio/mic DSP boundaries, event protocol/server/synth/mixer limits, simulated
backend/engine state transitions, and a deterministic mixed audio+event soak.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import audio  # noqa: E402
from ds5 import config as config_mod  # noqa: E402
from ds5 import hidproto as hp  # noqa: E402
from ds5 import triggers  # noqa: E402
from ds5.audio import (  # noqa: E402
    AlsaOut, AudioError, MonitorTap, PwOut, float32_to_s16,
)
from ds5.bridge import BridgeBackend  # noqa: E402
from ds5.btmic import MicStream, mic_control_report  # noqa: E402
from ds5.config import Config, DEFAULTS  # noqa: E402
from ds5.engine import Engine  # noqa: E402
from ds5.event_proto import (  # noqa: E402
    MAX_LINE_BYTES,
    PROTOCOL_VERSION,
    Control,
    Event,
    Hello,
    Layer,
    Ping,
    ProtocolError,
    SessionClosed,
    decode_json_line,
    encode_json,
    make_error,
    make_pong,
    make_welcome,
    parse_command,
    parse_hello,
)
from ds5.event_server import EventInbox, EventServer  # noqa: E402
from ds5.event_synth import (  # noqa: E402
    HOP,
    RATE,
    MAX_LAYERS,
    MAX_LAYERS_PER_SESSION,
    MAX_VOICES,
    TRANSIENT_VARIANTS,
    HapticSynth,
)
from ds5.haptic_mixer import HapticMixer  # noqa: E402
from ds5.mic import MicDenoise  # noqa: E402


def make_usb_report():
    data = bytearray(hp.USB_INPUT_SIZE)
    data[0] = hp.USB_INPUT_ID
    return data


def make_bt_report():
    data = bytearray(hp.BT_INPUT_SIZE)
    data[0] = hp.BT_INPUT_ID
    return data


BUTTON_BITS = (
    ('square', 0, 0x10), ('cross', 0, 0x20),
    ('circle', 0, 0x40), ('triangle', 0, 0x80),
    ('l1', 1, 0x01), ('r1', 1, 0x02), ('l2', 1, 0x04), ('r2', 1, 0x08),
    ('create', 1, 0x10), ('options', 1, 0x20), ('l3', 1, 0x40), ('r3', 1, 0x80),
    ('ps', 2, 0x01), ('touchpad', 2, 0x02), ('mute', 2, 0x04),
    ('fn1', 2, 0x10), ('fn2', 2, 0x20),
    ('paddle_left', 2, 0x40), ('paddle_right', 2, 0x80),
)
ALL_BUTTON_NAMES = {name for name, _, _ in BUTTON_BITS}


class HidInputBoundaryTests(unittest.TestCase):
    def test_exact_minimum_sizes_and_extra_trailing_bytes(self):
        usb = make_usb_report()
        bt = make_bt_report()
        parser_usb = hp.parse_input_usb(usb)
        parser_bt = hp.parse_input_bt(bt)
        self.assertEqual(parser_usb['sticks'],
                         {'lx': 0, 'ly': 0, 'rx': 0, 'ry': 0})
        self.assertEqual(parser_bt, parser_usb)
        # Extra trailing bytes beyond the fixed wire report are tolerated.
        self.assertEqual(hp.parse_input_usb(bytes(usb) + b'\x00'),
                         parser_usb)
        self.assertEqual(hp.parse_input_bt(bytes(bt) + b'\x00'),
                         parser_bt)
        # One byte short of the minimum fixed size is rejected.
        with self.assertRaises(ValueError):
            hp.parse_input_usb(bytes(63))
        with self.assertRaises(ValueError):
            hp.parse_input_bt(bytes(77))
        self.assertEqual(len(usb), 64)
        self.assertEqual(len(bt), 78)

    def test_wrong_report_ids_are_rejected(self):
        for report_id in (0x00, 0x02, 0x31, 0xFF):
            data = bytearray(64)
            data[0] = report_id
            with self.subTest(kind='usb', report_id=report_id):
                with self.assertRaises(ValueError):
                    hp.parse_input_usb(data)
        for report_id in (0x00, 0x01, 0x30, 0xFF):
            data = bytearray(78)
            data[0] = report_id
            with self.subTest(kind='bt', report_id=report_id):
                with self.assertRaises(ValueError):
                    hp.parse_input_bt(data)

    def test_all_button_bits_and_unassigned_bit(self):
        for label, parser, make, base in (
            ('usb', hp.parse_input_usb, make_usb_report, 1),
            ('bt', hp.parse_input_bt, make_bt_report, 2),
        ):
            with self.subTest(kind=label):
                data = make()
                data[base + 7] = 0xF0 | 0x08  # all face buttons, invalid hat 8
                data[base + 8] = 0xFF
                data[base + 9] = 0xFF
                parsed = parser(data)
                self.assertEqual(set(parsed['buttons']), ALL_BUTTON_NAMES)
                self.assertTrue(all(parsed['buttons'][name]
                                    for name in ALL_BUTTON_NAMES))
                self.assertIsNone(parsed['dpad'])
                # 0xF8 has low nibble 8 -> hat invalid, buttons all set.

                for name, index, mask in BUTTON_BITS:
                    one = make()
                    one[base + 7] = 0
                    one[base + 8] = 0
                    one[base + 9] = 0
                    one[base + 7 + index] = mask
                    parsed_one = parser(one)
                    for other in ALL_BUTTON_NAMES:
                        expected = (other == name)
                        self.assertIs(parsed_one['buttons'][other], expected,
                                      f'{label} bit {name} affected {other}')
                    self.assertEqual(parsed_one['dpad'], 0)

                # Unassigned bit 0x08 on button byte 2 must not set any button.
                b2 = make()
                b2[base + 9] = 0x08
                parsed_b2 = parser(b2)
                self.assertFalse(any(parsed_b2['buttons'].values()))

    def test_dpad_hat_boundaries(self):
        for label, parser, make, base in (
            ('usb', hp.parse_input_usb, make_usb_report, 1),
            ('bt', hp.parse_input_bt, make_bt_report, 2),
        ):
            for hat in range(8):
                data = make()
                data[base + 7] = hat | 0x20  # cross held with every valid hat
                parsed = parser(data)
                self.assertEqual(parsed['dpad'], hat, f'{label} hat={hat}')
                self.assertTrue(parsed['buttons']['cross'])
            for hat in (8, 9, 10, 14, 15):
                data = make()
                data[base + 7] = hat | 0xF0
                parsed = parser(data)
                self.assertIsNone(parsed['dpad'], f'{label} hat={hat}')
                self.assertTrue(parsed['buttons']['square'])
                self.assertTrue(parsed['buttons']['cross'])
                self.assertTrue(parsed['buttons']['circle'])
                self.assertTrue(parsed['buttons']['triangle'])

    def test_sticks_and_triggers_zero_and_255(self):
        for label, parser, make, base in (
            ('usb', hp.parse_input_usb, make_usb_report, 1),
            ('bt', hp.parse_input_bt, make_bt_report, 2),
        ):
            for values in (
                (0, 0, 0, 0, 0, 0),
                (255, 255, 255, 255, 255, 255),
                (0, 255, 0, 255, 0, 255),
                (255, 0, 255, 0, 255, 0),
            ):
                lx, ly, rx, ry, l2, r2 = values
                data = make()
                data[base + 0] = lx
                data[base + 1] = ly
                data[base + 2] = rx
                data[base + 3] = ry
                data[base + 4] = l2
                data[base + 5] = r2
                parsed = parser(data)
                self.assertEqual(parsed['sticks'],
                                 {'lx': lx, 'ly': ly, 'rx': rx, 'ry': ry})
                self.assertEqual((parsed['l2'], parsed['r2']), (l2, r2))

    def test_gyro_and_accel_signed_extremes(self):
        vectors = (
            (-32768, 32767, -1, 1, -32768, 32767),
            (32767, -32768, 0, -1, 1, 0),
        )
        for label, parser, make, base in (
            ('usb', hp.parse_input_usb, make_usb_report, 1),
            ('bt', hp.parse_input_bt, make_bt_report, 2),
        ):
            for vec in vectors:
                data = make()
                for i, value in enumerate(vec):
                    offset = base + 15 + 2 * i
                    data[offset:offset + 2] = int(value).to_bytes(
                        2, 'little', signed=True)
                parsed = parser(data)
                self.assertEqual(parsed['gyro'], tuple(vec[:3]))
                self.assertEqual(parsed['accel'], tuple(vec[3:]))

    def test_edge_extra_buttons_individual_bits(self):
        for label, parser, make, base in (
            ('usb', hp.parse_input_usb, make_usb_report, 1),
            ('bt', hp.parse_input_bt, make_bt_report, 2),
        ):
            base_parsed = parser(make())
            for key in ('fn1', 'fn2', 'paddle_left', 'paddle_right'):
                self.assertIs(base_parsed['buttons'][key], False)
            for key, bit in (('fn1', 0x10), ('fn2', 0x20),
                             ('paddle_left', 0x40), ('paddle_right', 0x80)):
                data = make()
                data[base + 9] = bit
                parsed = parser(data)
                self.assertIs(parsed['buttons'][key], True, f'{label} {key}')
                for other in ALL_BUTTON_NAMES:
                    if other != key:
                        self.assertIs(parsed['buttons'][other], False,
                                      f'{label} {key} leaked into {other}')

    def test_battery_status_byte_all_states_and_levels(self):
        for state in range(16):
            for level in range(16):
                status = (state << 4) | level
                result = hp.battery_status_byte(status)
                self.assertEqual(hp.battery(status), result)
                if state == 0x2:
                    expected = (100, 'full')
                elif state == 0x0:
                    expected = (min(level * 10 + 5, 100), 'discharging')
                elif state == 0x1:
                    expected = (min(level * 10 + 5, 100), 'charging')
                elif state in (0xA, 0xB):
                    expected = (0, 'not_charging')
                else:
                    expected = (0, 'unknown')
                self.assertEqual(result, expected,
                                 f'status byte 0x{status:02x}')
                self.assertTrue(0 <= result[0] <= 100)
                self.assertIn(result[1], ('full', 'charging', 'discharging',
                                          'not_charging', 'unknown'))
        # Out-of-byte inputs are masked to 8 bits.
        self.assertEqual(hp.battery_status_byte(0x125), (100, 'full'))
        self.assertEqual(hp.battery_status_byte(-1), (0, 'unknown'))
        # Parse uses byte 53 for USB and byte 54 for BT and exposes the
        # integer level; the full (level, state) tuple comes from battery().
        usb = make_usb_report()
        usb[53] = 0x0F
        usb_battery = hp.parse_input_usb(usb)['battery']
        self.assertIsInstance(usb_battery, int)
        self.assertEqual(usb_battery, 100)
        self.assertEqual(usb_battery, hp.battery_status_byte(usb[53])[0])
        self.assertEqual(hp.battery(usb), (100, 'discharging'))
        bt = make_bt_report()
        bt[54] = 0x2A
        bt_battery = hp.parse_input_bt(bt)['battery']
        self.assertIsInstance(bt_battery, int)
        self.assertEqual(bt_battery, 100)
        self.assertEqual(bt_battery, hp.battery_status_byte(bt[54])[0])
        self.assertEqual(hp.battery(bt), (100, 'full'))

    def test_battery_function_offset_bt_bytes_and_int_variants(self):
        self.assertEqual(hp.battery(0x05), (55, 'discharging'))
        self.assertEqual(hp.battery(0x15), (55, 'charging'))
        self.assertEqual(hp.battery(0x25), (100, 'full'))
        self.assertEqual(hp.battery(0xA0), (0, 'not_charging'))
        self.assertEqual(hp.battery(0x25, offset=999, bt=True), (100, 'full'))

        usb = make_usb_report()
        usb[53] = 0x23
        usb[54] = 0x18
        self.assertEqual(hp.battery(usb), (100, 'full'))
        self.assertEqual(hp.battery(usb, offset=53), (100, 'full'))
        self.assertEqual(hp.battery(usb, bt=False), (100, 'full'))
        self.assertEqual(hp.battery(usb, bt=True), (85, 'charging'))
        usb[53] = 0x07
        self.assertEqual(hp.battery(usb, bt=False), (75, 'discharging'))
        self.assertEqual(hp.battery(usb, bt=True), (85, 'charging'))

        bt = make_bt_report()
        bt[53] = 0x07
        bt[54] = 0x18
        self.assertEqual(hp.battery(bt), (85, 'charging'))
        self.assertEqual(hp.battery(bt, offset=54), (85, 'charging'))
        self.assertEqual(hp.battery(bt, offset=53), (75, 'discharging'))
        self.assertEqual(hp.battery(bt, bt=False), (75, 'discharging'))
        self.assertEqual(hp.battery(memoryview(bt)), (85, 'charging'))
        self.assertEqual(hp.battery(bytearray(bt)), (85, 'charging'))

        # A 64-byte report whose first byte happens to be 0x31 infers BT.
        short = bytearray(64)
        short[0] = hp.BT_INPUT_ID
        short[53] = 0x25
        short[54] = 0x06
        self.assertEqual(hp.battery(short), (65, 'discharging'))
        self.assertEqual(hp.battery(short, bt=False), (100, 'full'))

        # Boundary: report length must be > offset.
        with self.assertRaises(ValueError):
            hp.battery(bytes(53), offset=53)
        with self.assertRaises(ValueError):
            hp.battery(bytes(54), bt=True)
        self.assertEqual(hp.battery(bytes(54), bt=False),
                         hp.battery_status_byte(0))
        with self.assertRaises(ValueError):
            hp.battery(bytes(10))

    def test_crc32_boundaries_and_bad_lengths(self):
        for bad in (b'', b'\x00', b'\x00\x00', b'\x00\x00\x00'):
            with self.subTest(length=len(bad)):
                with self.assertRaises(ValueError):
                    hp.crc32_for(0xA1, bad)
        # Exactly 4 bytes is the minimum (CRC over seed alone).
        import zlib
        expected = (zlib.crc32(bytes((0xA1,))) & 0xFFFFFFFF).to_bytes(
            4, 'little')
        self.assertEqual(hp.crc32_for(0xA1, bytes(4)), expected)
        for length in (5, 17, 63, 64, 78, 398):
            data = bytes((i * 29 + length) & 0xFF for i in range(length))
            expected = (zlib.crc32(bytes((0xA2,)) + data[:-4])
                        & 0xFFFFFFFF).to_bytes(4, 'little')
            got = hp.crc32_for(0xA2, data)
            self.assertIsInstance(got, bytes)
            self.assertEqual(len(got), 4)
            self.assertEqual(got, expected)
        data = bytes(range(78))
        self.assertEqual(hp.crc32_for(0x1A2, data), hp.crc32_for(0xA2, data))
        self.assertEqual(hp.crc32_for(-1, data), hp.crc32_for(0xFF, data))
        self.assertEqual(hp.crc32_for(0xA2, bytearray(data)),
                         hp.crc32_for(0xA2, memoryview(data)))

    def test_usb_output_field_boundaries_and_effects(self):
        self.assertEqual(bytes(hp.usb_output()), bytes([hp.USB_OUTPUT_ID])
                         + bytes(hp.USB_OUTPUT_SIZE - 1))
        for name, offset in hp.COMMON_OFFSETS.items():
            out0 = hp.usb_output(**{name: 0})
            self.assertEqual(out0[1 + offset], 0)
            out255 = hp.usb_output(**{name: 255})
            self.assertEqual(out255[1 + offset], 255)
            skipped = hp.usb_output(**{name: None})
            self.assertEqual(skipped[1 + offset], 0)
            for bad in (-1, 256, 257, -1000, 1000, 'bad'):
                with self.subTest(field=name, bad=bad):
                    with self.assertRaises(ValueError):
                        hp.usb_output(**{name: bad})
        with self.assertRaises(TypeError):
            hp.usb_output(not_a_field=1)
        with self.assertRaises(TypeError):
            hp.usb_output(valid_flag0=0, nope=1)

        right = bytes(range(11))
        left = bytes(range(11, 22))
        out_r = hp.usb_output(right_effect=right)
        self.assertEqual(len(out_r), 63)
        self.assertEqual(out_r[1] & 0x04, 0x04)
        self.assertEqual(out_r[1] & 0x08, 0)
        self.assertEqual(bytes(out_r[11:22]), right)
        self.assertEqual(bytes(out_r[22:33]), bytes(11))
        out_l = hp.usb_output(left_effect=left)
        self.assertEqual(out_l[1] & 0x08, 0x08)
        self.assertEqual(out_l[1] & 0x04, 0)
        self.assertEqual(bytes(out_l[11:22]), bytes(11))
        self.assertEqual(bytes(out_l[22:33]), left)
        out_both = hp.usb_output(valid_flag0=0x80, right_effect=right,
                                 left_effect=left)
        self.assertEqual(out_both[1], 0x80 | 0x0C)
        for bad in (b'', bytes(10), bytes(12)):
            with self.subTest(effect=len(bad)):
                with self.assertRaises(ValueError):
                    hp.usb_output(right_effect=bad)
                with self.assertRaises(ValueError):
                    hp.usb_output(left_effect=bad)

    def test_bt_output_sequence_boundaries_and_crc(self):
        for seq, nibble in ((0, 0), (1, 1), (15, 15), (16, 0), (31, 15),
                            (-1, 15), (-16, 0)):
            with self.subTest(seq=seq):
                out = hp.bt_output(seq)
                self.assertEqual(len(out), 78)
                self.assertEqual(out[0], 0x31)
                self.assertEqual(out[1], (nibble << 4) & 0xFF)
                self.assertEqual(out[2], 0x10)
                self.assertEqual(bytes(out[3:50]), bytes(47))
                self.assertEqual(bytes(out[50:74]), bytes(24))
                self.assertEqual(bytes(out[74:78]),
                                 hp.crc32_for(hp.CRC_SEED_OUTPUT, out))
        for bad_seq in ('bad', None):
            with self.assertRaises((ValueError, TypeError)):
                hp.bt_output(bad_seq)
        right = bytes(range(11))
        left = triggers.effect_off()
        fields = dict(valid_flag0=0x80, motor_left=0x44,
                      lightbar_red=0x11, right_effect=right, left_effect=left)
        usb = hp.usb_output(**fields)
        bt = hp.bt_output(7, **fields)
        self.assertEqual(len(bt), 78)
        self.assertEqual(bt[1], 0x70)
        self.assertEqual(bytes(bt[3:50]), bytes(usb[1:48]))
        self.assertEqual(bt[3], 0x80 | 0x0C)
        self.assertEqual(bytes(bt[74:78]),
                         hp.crc32_for(hp.CRC_SEED_OUTPUT, bt))
        with self.assertRaises(ValueError):
            hp.bt_output(0, valid_flag0=256)
        with self.assertRaises(ValueError):
            hp.bt_output(0, right_effect=bytes(9))

    def test_stream_report_fixed_length_crc_and_validation(self):
        common = bytes((i + 1) & 0xFF for i in range(47))
        haptics = bytes((i * 5 + 7) & 0xFF for i in range(64))
        opus = bytes((i * 3) & 0xFF for i in range(200))
        default = hp.stream_report()
        self.assertEqual(len(default), 398)
        self.assertEqual(default[0], hp.BT_STREAM_ID)
        self.assertEqual(default[1], 0)
        self.assertEqual(default[2:5], b'\x91\x07\xfe')
        self.assertEqual(bytes(default[5:9]), bytes([0x40]) * 4)
        self.assertEqual(default[9], 0x20)
        self.assertEqual(default[10], 0)
        self.assertEqual(default[11:13], b'\x90\x3f')
        self.assertEqual(bytes(default[13:60]), bytes(47))
        self.assertEqual(bytes(default[60:394]), bytes(334))
        self.assertEqual(bytes(default[394:398]),
                         hp.crc32_for(hp.CRC_SEED_OUTPUT, default))

        full = hp.stream_report(
            common47=common, latency=0x60, haptics64=haptics,
            opus200=opus)
        self.assertEqual(full[13:60], common)
        self.assertEqual(full[9], 0x60)
        self.assertEqual(full[76:78], b'\x92\x40')
        self.assertEqual(bytes(full[78:142]), haptics)
        self.assertEqual(full[142:144], b'\x93\xc8')
        self.assertEqual(bytes(full[144:344]), opus)
        self.assertEqual(bytes(full[344:394]), bytes(50))
        self.assertEqual(bytes(full[394:398]),
                         hp.crc32_for(hp.CRC_SEED_OUTPUT, full))
        self.assertEqual(len(full), 398)

        # Opus without haptics keeps a silent haptics block at fixed offset.
        opus_only = hp.stream_report(common47=common, opus200=opus)
        self.assertEqual(opus_only[76:78], b'\x92\x40')
        self.assertEqual(bytes(opus_only[78:142]), bytes(64))
        self.assertEqual(opus_only[142:144], b'\x93\xc8')
        self.assertEqual(bytes(opus_only[144:344]), opus)
        # Haptics without opus leaves the speaker region empty.
        hap_only = hp.stream_report(common47=common, haptics64=haptics)
        self.assertEqual(hap_only[76:78], b'\x92\x40')
        self.assertEqual(bytes(hap_only[78:142]), haptics)
        self.assertEqual(bytes(hap_only[142:394]), bytes(252))

        # Mic flag only changes config mask and CRC; everything else is equal.
        no_mic = hp.stream_report(common47=common, mic=False)
        with_mic = hp.stream_report(common47=common, mic=True)
        self.assertEqual(no_mic[4], 0xFE)
        self.assertEqual(with_mic[4], 0xFF)
        self.assertEqual(bytes(no_mic[5:394]), bytes(with_mic[5:394]))

        # Explicit counter wrap and masking.
        p1 = hp.stream_report(common47=common, audio_seq=255, seq=15)
        p2 = hp.stream_report(common47=common, audio_seq=0, seq=0)
        self.assertEqual((p1[1], p1[10]), (0xF0, 255))
        self.assertEqual((p2[1], p2[10]), (0x00, 0))
        self.assertEqual(bytes(p1[394:398]),
                         hp.crc32_for(hp.CRC_SEED_OUTPUT, p1))
        p3 = hp.stream_report(audio_seq=7, seq=3)
        p5 = hp.stream_report(audio_seq=255, seq=16)
        self.assertEqual((p3[1], p3[10]), (0x30, 7))
        self.assertEqual((p5[1], p5[10]), (0x00, 255))

        # Validation of all fixed-size blocks and byte fields.
        for bad_len in (0, 46, 48):
            with self.subTest(common=bad_len):
                with self.assertRaises(ValueError):
                    hp.stream_report(common47=bytes(bad_len))
        self.assertEqual(hp.stream_report(common47=None)[13:60],
                         bytes(47))
        for bad_len in (0, 63, 65):
            with self.subTest(haptics=bad_len):
                with self.assertRaises(ValueError):
                    hp.stream_report(haptics64=bytes(bad_len))
        for bad_len in (0, 199, 201):
            with self.subTest(opus=bad_len):
                with self.assertRaises(ValueError):
                    hp.stream_report(opus200=bytes(bad_len))
        for bad_lat in (-1, 256):
            with self.subTest(latency=bad_lat):
                with self.assertRaises(ValueError):
                    hp.stream_report(latency=bad_lat)
        for bad_seq in (-1, 256):
            with self.subTest(audio_seq=bad_seq):
                with self.assertRaises(ValueError):
                    hp.stream_report(audio_seq=bad_seq)

        # Pure builders return bytearrays with the same wire layout.
        packed = hp.stream_report(common47=common, latency=0x10)
        self.assertEqual(len(packed), 398)
        self.assertEqual(packed[9], 0x10)
        raw = bytes(hp.stream_report(common47=common))
        self.assertEqual(len(raw), 398)
        self.assertEqual(raw[0], hp.BT_STREAM_ID)

    def test_trigger_effect_off_shape(self):
        off = triggers.effect_off()
        self.assertIsInstance(off, bytes)
        self.assertEqual(len(off), hp.EFFECT_SIZE)
        self.assertEqual(off, bytes([0x05] + [0] * 10))
        self.assertEqual(off[0], 0x05)
        self.assertEqual(triggers.effect_off(), off)


class ConfigBoundaryTests(unittest.TestCase):
    def _cfg(self, text=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, 'config.json')
        if text is not None:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(text)
        return Config(path=path)

    def test_defaults_and_lookup_fallback(self):
        self.assertEqual(DEFAULTS, {
            'connection': 'auto',
            'bridge_auto': True,
            'haptics_enabled': True,
            'speaker_enabled': True,
            'speaker_volume': 70,
            'speaker_preamp': 6,
            'speaker_output': '扬声器',
            'mic_denoise': True,
            'mic_rnnoise': True,
            'mic_denoise_strength': 0.3,
            'mic_gate_threshold_db': -55.0,
            'haptic_preset': 'default',
            'haptic_intensity': 1.0,
            'haptic_low_boost': 1.0,
            'haptic_detail_boost': 1.0,
            'minimize_to_tray': False,
        })
        cfg = self._cfg()
        self.assertEqual(cfg.data, DEFAULTS)
        self.assertEqual(cfg.get('speaker_volume'), 70)
        self.assertEqual(cfg.get('missing_key'), None)
        self.assertEqual(cfg.get('missing_key', 42), 42)

    def test_sanitize_connection_bool_and_output_boundaries(self):
        for value in ('auto', 'usb', 'bt'):
            self.assertEqual(config_mod._sanitize_value('connection', value),
                             value)
        for bad in ('USB', 'wifi', '', None, 1, [], {}):
            self.assertEqual(config_mod._sanitize_value('connection', bad),
                             'auto')
        for key in ('bridge_auto', 'haptics_enabled', 'speaker_enabled',
                    'mic_denoise', 'mic_rnnoise', 'minimize_to_tray'):
            self.assertIs(config_mod._sanitize_value(key, True), True)
            self.assertIs(config_mod._sanitize_value(key, False), False)
            for bad in (0, 1, 'true', None, [], {}):
                self.assertIs(config_mod._sanitize_value(key, bad),
                              DEFAULTS[key], f'{key}:{bad!r}')
        for value in ('扬声器', '耳机'):
            self.assertEqual(config_mod._sanitize_value('speaker_output', value),
                             value)
        for bad in ('', '蓝牙', 'speaker', None, 1, []):
            self.assertEqual(
                config_mod._sanitize_value('speaker_output', bad),
                DEFAULTS['speaker_output'])

    def test_sanitize_numeric_clamps_rounding_and_nonfinite(self):
        cases = (
            ('speaker_volume', 0, 0),
            ('speaker_volume', 100, 100),
            ('speaker_volume', 150.6, 100),
            ('speaker_volume', -5, 0),
            ('speaker_volume', 50.4, 50),
            ('speaker_volume', 50.6, 51),
            ('speaker_volume', float('nan'), 70),
            ('speaker_volume', float('inf'), 70),
            ('speaker_volume', float('-inf'), 70),
            ('speaker_volume', True, 70),
            ('speaker_volume', False, 70),
            ('speaker_volume', '50', 70),
            ('speaker_volume', None, 70),
            ('speaker_volume', 10 ** 400, 70),
            ('speaker_preamp', 0, 0),
            ('speaker_preamp', 7, 7),
            ('speaker_preamp', 99, 7),
            ('speaker_preamp', -2, 0),
            ('speaker_preamp', 3.4, 3),
            ('speaker_preamp', 3.6, 4),
            ('speaker_preamp', float('nan'), 6),
            ('speaker_preamp', True, 6),
            ('mic_denoise_strength', 0.0, 0.0),
            ('mic_denoise_strength', 1.0, 1.0),
            ('mic_denoise_strength', -0.5, 0.0),
            ('mic_denoise_strength', 5, 1.0),
            ('mic_denoise_strength', 0.333, 0.333),
            ('mic_denoise_strength', float('nan'), 0.3),
            ('mic_denoise_strength', float('inf'), 0.3),
            ('mic_denoise_strength', 'x', 0.3),
            ('mic_denoise_strength', True, 0.3),
            ('mic_gate_threshold_db', -80.0, -80.0),
            ('mic_gate_threshold_db', -10.0, -10.0),
            ('mic_gate_threshold_db', -200, -80.0),
            ('mic_gate_threshold_db', 12, -10.0),
            ('mic_gate_threshold_db', -55.5, -55.5),
            ('mic_gate_threshold_db', float('nan'), -55.0),
            ('mic_gate_threshold_db', float('inf'), -55.0),
            ('mic_gate_threshold_db', True, -55.0),
            ('mic_gate_threshold_db', None, -55.0),
        )
        for key, value, expected in cases:
            with self.subTest(key=key, value=repr(value)):
                self.assertEqual(config_mod._sanitize_value(key, value),
                                 expected)

    def test_load_rejects_bad_json_nonfinite_deep_nesting_and_unknown(self):
        for text in (
            '{"speaker_volume": NaN, "connection": "usb"}',
            '{"speaker_volume": Infinity, "connection": "usb"}',
            '{"mic_gate_threshold_db": -Infinity, "connection": "usb"}',
            '{bad json',
            '[]',
            'null',
            '"text"',
            123,
        ):
            with self.subTest(text=str(text)[:40]):
                raw = text if isinstance(text, str) else json.dumps(text)
                cfg = self._cfg(raw)
                self.assertEqual(cfg.get('connection'), 'auto')
                self.assertEqual(cfg.get('speaker_volume'), 70)
        nested = '{"connection": ' + ('[' * 2000 + '0' + ']' * 2000) + '}'
        cfg = self._cfg(nested)
        self.assertEqual(cfg.get('connection'), 'auto')
        # Valid known keys load, unknown keys are ignored.
        cfg = self._cfg(json.dumps({
            'connection': 'bt', 'speaker_volume': 42, 'unknown_key': 'x',
            'minimize_to_tray': True,
        }))
        self.assertEqual(cfg.get('connection'), 'bt')
        self.assertEqual(cfg.get('speaker_volume'), 42)
        self.assertIs(cfg.get('minimize_to_tray'), True)
        self.assertIsNone(cfg.get('unknown_key'))

    def test_set_update_reset_rollback_and_atomic_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'nested', 'config.json')
            cfg = Config(path=path)
            self.assertFalse(os.path.exists(path))
            cfg.set('speaker_volume', 33)
            self.assertTrue(os.path.isfile(path))
            with open(path, 'rb') as f:
                before = f.read()
            cfg.set('speaker_volume', float('nan'), save=False)
            with self.assertRaises(ValueError):
                cfg.save()
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), before)
            self.assertFalse(any(name.endswith('.tmp')
                                 for name in os.listdir(os.path.dirname(path))))

            cfg = Config(path=path)
            self.assertEqual(cfg.get('speaker_volume'), 33)
            with mock.patch.object(cfg, 'save', side_effect=OSError('ro')):
                with self.assertRaises(OSError):
                    cfg.set('speaker_volume', 44)
                self.assertEqual(cfg.get('speaker_volume'), 33)
                with self.assertRaises(OSError):
                    cfg.set('brand_new_key', 1)
                self.assertIsNone(cfg.get('brand_new_key'))
                with self.assertRaises(OSError):
                    cfg.update({'speaker_volume': 55, 'bridge_auto': False})
                self.assertEqual(cfg.get('speaker_volume'), 33)
                self.assertIs(cfg.get('bridge_auto'), True)
                cfg.set('speaker_preamp', 5, save=False)
                with self.assertRaises(OSError):
                    cfg.reset()
                self.assertEqual(cfg.get('speaker_preamp'), 5)
                self.assertEqual(cfg.get('speaker_volume'), 33)
                self.assertIs(cfg.get('bridge_auto'), True)
            reloaded = Config(path=path)
            self.assertEqual(reloaded.get('speaker_volume'), 33)
            self.assertEqual(reloaded.get('speaker_preamp'), 6)

            with mock.patch.object(config_mod.os, 'replace',
                                   side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    cfg.save()
            self.assertFalse(any(name.endswith('.tmp')
                                 for name in os.listdir(os.path.dirname(path))))
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), before)

    def test_notify_isolates_subscriber_exceptions(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(path=os.path.join(tmp, 'c.json'))
            seen = []

            def good(data):
                seen.append(('good', dict(data)))

            def bad(data):
                seen.append(('bad', dict(data)))
                raise RuntimeError('boom')

            def last(data):
                seen.append(('last', dict(data)))

            cfg.subscribe(good)
            cfg.subscribe(bad)
            cfg.subscribe(last)
            cfg.notify()
            self.assertEqual([name for name, _ in seen], ['good', 'bad', 'last'])
            self.assertEqual(seen[-1][1]['speaker_volume'], 70)


class AudioFormattingAndMicBoundaryTests(unittest.TestCase):
    def test_float32_to_s16_value_boundaries(self):
        frames = np.array([
            [-2.0, -1.0, -0.5, 0.0],
            [0.5, 1.0, 2.0, np.nan],
            [np.inf, -np.inf, -1e-9, 1e-9],
        ], dtype=np.float32)
        original = frames.copy()
        out = float32_to_s16(frames)
        self.assertEqual(out.dtype, np.int16)
        self.assertEqual(out.shape, (3, 4))
        self.assertTrue(out.flags['C_CONTIGUOUS'])
        np.testing.assert_array_equal(
            out[0], np.array([-32768, -32768, -16384, 0], dtype=np.int16))
        np.testing.assert_array_equal(
            out[1], np.array([16384, 32767, 32767, 0], dtype=np.int16))
        np.testing.assert_array_equal(
            out[2], np.array([32767, -32768, 0, 0], dtype=np.int16))
        np.testing.assert_array_equal(frames, original)

        # Empty frames and custom channel count.
        empty = float32_to_s16(np.zeros((0, 4), dtype=np.float32))
        self.assertEqual(empty.shape, (0, 4))
        self.assertEqual(empty.dtype, np.int16)
        stereo = float32_to_s16(
            np.array([[-1.0, 1.0]], dtype=np.float64), channels=2)
        np.testing.assert_array_equal(
            stereo, np.array([[-32768, 32767]], dtype=np.int16))
        # Non-contiguous input is accepted.
        view = np.arange(16, dtype=np.float32).reshape(4, 4)[::2]
        self.assertEqual(float32_to_s16(view).shape, (2, 4))
        for bad in (np.zeros(10, dtype=np.float32),
                    np.zeros((10, 2), dtype=np.float32),
                    np.zeros((2, 2, 4), dtype=np.float32),
                    np.array(0.0, dtype=np.float32)):
            with self.subTest(shape=getattr(bad, 'shape', None)):
                with self.assertRaises(ValueError):
                    float32_to_s16(bad)

    def test_mic_denoise_constructor_and_setter_boundaries(self):
        dn = MicDenoise()
        self.assertEqual(dn.strength, 0.5)
        self.assertEqual(dn.threshold_db, -38.0)
        self.assertTrue(dn.gate_enabled)
        self.assertTrue(dn.enabled)
        self.assertIs(dn.set_strength(0.0), dn)
        self.assertEqual(dn.strength, 0.0)
        self.assertIs(dn.set_strength(1.0), dn)
        self.assertEqual(dn.strength, 1.0)
        self.assertIs(dn.set_strength(-5.0), dn)
        self.assertEqual(dn.strength, 0.0)
        self.assertIs(dn.set_strength(5.0), dn)
        self.assertEqual(dn.strength, 1.0)
        for bad in (float('nan'), float('inf'), float('-inf'), 'x'):
            with self.subTest(strength=repr(bad)):
                with self.assertRaises(ValueError):
                    MicDenoise().set_strength(bad)
                with self.assertRaises(ValueError):
                    MicDenoise().set_threshold_db(bad)
        with self.assertRaises(ValueError):
            MicDenoise().set_strength(None)
        with self.assertRaises((TypeError, ValueError)):
            MicDenoise().set_threshold_db(None)
        for bad in (0, -48000):
            with self.assertRaises(ValueError):
                MicDenoise(sample_rate=bad)
        for bad in (0, 6, 7, 9):
            with self.assertRaises(ValueError):
                MicDenoise(frame_size=bad)
        with self.assertRaises(ValueError):
            MicDenoise(frame_size=480, hop_size=480)
        with self.assertRaises(ValueError):
            MicDenoise(frame_size=480, hop_size=200)
        valid = MicDenoise(frame_size=256, hop_size=128, threshold_db=-80.0)
        self.assertEqual(valid.frame_size, 256)
        self.assertEqual(valid.hop_size, 128)
        self.assertIs(valid.set_enabled(False), valid)
        self.assertFalse(valid.enabled)
        valid.close()
        valid.close()

    def test_mic_denoise_gate_threshold_boundaries(self):
        cases = (
            (-80.0, False, -80.0),
            (-79.0, True, -79.0),
            (-38.0, True, -38.0),
            (-10.0, True, -10.0),
            (np.nextafter(-80.0, 0.0), True, np.nextafter(-80.0, 0.0)),
            (-200.0, False, -80.0),
            (50.0, True, -10.0),
        )
        for requested, enabled, clamped in cases:
            with self.subTest(requested=requested):
                dn = MicDenoise(threshold_db=requested)
                self.assertEqual(dn.threshold_db, clamped)
                self.assertEqual(dn.gate_enabled, enabled)
        dn = MicDenoise(threshold_db=-80.0)
        dn.set_threshold_db(-79.0)
        self.assertTrue(dn.gate_enabled)
        dn.set_threshold_db(-80.0)
        self.assertFalse(dn.gate_enabled)
        dn.set_threshold_db(-80.0001)
        self.assertEqual(dn.threshold_db, -80.0)
        self.assertFalse(dn.gate_enabled)
        dn.set_threshold_db(np.nextafter(-10.0, 0.0))
        self.assertEqual(dn.threshold_db, -10.0)
        self.assertTrue(dn.gate_enabled)

        # Functional gate boundaries using the gate stage directly.
        loud = np.full(480, 0.1, dtype=np.float32)  # about -20 dBFS RMS
        quiet = np.full(480, 0.0005, dtype=np.float32)  # about -66 dBFS
        dn38 = MicDenoise(strength=0.5, threshold_db=-38.0)
        out = dn38._apply_gate(loud)
        self.assertTrue(dn38._gate_open)
        self.assertGreater(float(np.max(np.abs(out))), 0.02)
        for _ in range(15):
            dn38._apply_gate(quiet)
        self.assertFalse(dn38._gate_open)
        for _ in range(40):
            dn38._apply_gate(quiet)
        tail = dn38._apply_gate(quiet)
        self.assertLess(float(np.max(np.abs(tail))), 1e-4)

        dn10 = MicDenoise(strength=0.5, threshold_db=-10.0)
        out10 = dn10._apply_gate(loud)
        self.assertFalse(dn10._gate_open)
        self.assertLess(float(np.max(np.abs(out10))), 1e-3)

        dn79 = MicDenoise(strength=0.5, threshold_db=-79.0)
        dn79._apply_gate(np.full(480, 0.01, dtype=np.float32))
        self.assertTrue(dn79._gate_open)

        dn_off = MicDenoise(strength=0.5, threshold_db=-80.0)
        block = np.linspace(-0.5, 0.5, 480, dtype=np.float32)
        self.assertIs(dn_off._apply_gate(block), block)

    def test_mic_denoise_bypass_toggle_and_irregular_blocks(self):
        rng = np.random.default_rng(123)
        x = rng.uniform(-0.5, 0.5, 1000).astype(np.float32)
        dn = MicDenoise(enabled=False, threshold_db=-80.0)
        y = dn.process(x)
        np.testing.assert_array_equal(y, x)
        self.assertEqual(y.dtype, np.float32)

        dn.set_enabled(True)
        y2 = dn.process(x)
        self.assertEqual(y2.shape, x.shape)
        self.assertEqual(y2.dtype, np.float32)
        self.assertTrue(np.all(np.isfinite(y2)))

        # Irregular block sizes and partial hops preserve total length.
        mixed = np.linspace(-0.9, 0.9, 2000, dtype=np.float32)
        mixed[10] = np.nan
        mixed[11] = np.inf
        mixed[12] = -np.inf
        mixed[500] = 2.0
        mixed[501] = -2.0
        dn2 = MicDenoise(strength=0.5, threshold_db=-45.0)
        sizes = [0, 1, 7, 100, 333, 480, 128, 777, 240, 512]
        out = []
        i = 0
        k = 0
        while i < mixed.size:
            size = sizes[k % len(sizes)]
            part = dn2.process(mixed[i:i + size])
            self.assertEqual(part.ndim, 1)
            out.append(part)
            i += size
            k += 1
        y3 = np.concatenate(out)
        self.assertEqual(y3.shape, mixed.shape)
        self.assertEqual(y3.dtype, np.float32)
        self.assertTrue(np.all(np.isfinite(y3)))
        self.assertGreaterEqual(float(np.min(y3)), -1.0)
        self.assertLessEqual(float(np.max(y3)), 1.0)

        # Empty and (n, 1) blocks are accepted; multi-channel/scalar rejected.
        empty = dn2.process(np.zeros(0, dtype=np.float32))
        self.assertEqual(empty.shape, (0,))
        squeezed = dn2.process(np.zeros((10, 1), dtype=np.float32))
        self.assertEqual(squeezed.shape, (10,))
        with self.assertRaises(ValueError):
            dn2.process(np.zeros((10, 2), dtype=np.float32))
        with self.assertRaises(ValueError):
            dn2.process(np.zeros((2, 2, 1), dtype=np.float32))
        with self.assertRaises(ValueError):
            dn2.process(np.array(0.5, dtype=np.float32))

    def test_resolve_monitor_plan_boundaries(self):
        for channels in (2, 4, 6, 8):
            plan = audio.resolve_monitor_plan(
                'ds-sink', 'hdmi-sink', lambda _name, ch=channels: ch)
            self.assertEqual(plan.target, 'hdmi-sink')
            self.assertEqual(plan.channels, 2)
            self.assertIsNone(plan.channel_map)
            self.assertFalse(plan.is_dualsense)
        for name in ('usb-DualSense-controller', 'DualSense Edge',
                     'alsa_output.054c_0ce6', 'usb-054c-0df2'):
            with self.subTest(name=name):
                plan = audio.resolve_monitor_plan(
                    name, name, lambda _n: 4)
                self.assertEqual(plan.target, name)
                self.assertEqual(plan.channels, 4)
                self.assertEqual(plan.channel_map,
                                 audio.DEFAULT_4CH_CHANNEL_MAP)
                self.assertTrue(plan.is_dualsense)
        for detected in (4, 5, 8):
            plan = audio.resolve_monitor_plan(
                None, 'usb-DualSense', lambda _n, d=detected: d)
            self.assertEqual(plan.channels, 4)
            self.assertTrue(plan.is_dualsense)
        for detected in (0, 1, 2, 3):
            with self.subTest(detected=detected):
                with self.assertRaises(AudioError):
                    audio.resolve_monitor_plan(
                        'usb-DualSense', 'usb-DualSense',
                        lambda _n, d=detected: d)
        with self.assertRaises(AudioError):
            audio.resolve_monitor_plan(
                'usb-DualSense', 'usb-DualSense',
                lambda _n: (_ for _ in ()).throw(RuntimeError('boom')))
        with self.assertRaises(AudioError):
            audio.resolve_monitor_plan(
                'usb-DualSense', 'usb-DualSense', lambda _n: None)
        for default in (None, '', '   '):
            with self.assertRaises(AudioError):
                audio.resolve_monitor_plan('sink', default, lambda _n: 4)
        # A mismatching sink argument falls back to the default sink.
        plan = audio.resolve_monitor_plan(
            'usb-DualSense', 'hdmi-sink', lambda _n: 4)
        self.assertEqual(plan.target, 'hdmi-sink')
        self.assertEqual(plan.channels, 2)
        # Names not matching DualSense patterns stay stereo.
        for name in ('054c-only', 'generic-sink', 'hdmi-0ce6'):
            plan = audio.resolve_monitor_plan(name, name, lambda _n: 8)
            self.assertEqual(plan.channels, 2, name)
            self.assertFalse(plan.is_dualsense)

    def test_select_restore_default_sink_boundaries(self):
        self.assertEqual(audio.select_restore_default_sink(
            'builtin', 'ds5-mic-dn', ['ds5-mic-dn', 'hdmi']), 'builtin')
        self.assertEqual(audio.select_restore_default_sink(
            'builtin', 'ds5-mic-dn', ()), 'builtin')
        self.assertEqual(audio.select_restore_default_sink(
            'ds5-mic-dn', 'ds5-mic-dn', ['ds5-mic-dn', 'hdmi']), 'hdmi')
        self.assertEqual(audio.select_restore_default_sink(
            'ds5-mic-dn-2', 'ds5-mic-dn', ['ds5-mic-dn-3', 'other']), 'other')
        self.assertEqual(audio.select_restore_default_sink(
            None, 'ds5-mic-dn', [None, '', '   ', 'ds5-mic-dn', '  hdmi  ']),
            'hdmi')
        self.assertEqual(audio.select_restore_default_sink(
            '', 'ds5-mic-dn', ['ds5-mic-dn']), '')
        self.assertEqual(audio.select_restore_default_sink(
            '   ', '   ', [' ', 'builtin']), 'builtin')
        self.assertEqual(audio.select_restore_default_sink(
            'prev', 'virtual', (name for name in ('a', 'b'))), 'prev')
        self.assertEqual(audio.select_restore_default_sink(
            '', '', (name for name in ('a', 'b'))), 'a')

    def test_alsaout_parameter_and_write_boundaries(self):
        out = AlsaOut(card=2, device='1', rate='48000', channels='4',
                      latency_us='20000')
        self.assertEqual((out.card, out.device, out.rate, out.channels,
                          out.latency_us), (2, 1, 48000, 4, 20000))
        self.assertEqual(out.pcm_name, 'hw:2,1')
        self.assertEqual(AlsaOut().pcm_name, 'hw:?,0')
        self.assertFalse(out.is_open)
        for kwargs in ({'device': 'bad'}, {'rate': None},
                       {'channels': '4.5'}, {'latency_us': 'x'}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((ValueError, TypeError)):
                    AlsaOut(card=1, **kwargs)
        np.testing.assert_array_equal(
            AlsaOut.floats_to_s16(np.array([[0.0, 0.0, 0.0, 0.0]],
                                           dtype=np.float32)),
            float32_to_s16(np.array([[0.0, 0.0, 0.0, 0.0]],
                                    dtype=np.float32)))
        with self.assertRaises(ValueError):
            out.write_interleaved(np.zeros((2, 3), dtype=np.int16))
        with self.assertRaises(ValueError):
            out.write_floats(np.zeros((2, 3), dtype=np.float32))
        with self.assertRaises(AudioError):
            out.write_interleaved(np.zeros((2, 4), dtype=np.int16))
        with self.assertRaises(AudioError):
            out.write_floats(np.zeros((2, 4), dtype=np.float32))
        # Empty writes are no-ops even before open.
        self.assertIsNone(out.write_interleaved(
            np.zeros((0, 4), dtype=np.int16)))
        self.assertIsNone(out.write_floats(
            np.zeros((0, 4), dtype=np.float32)))

        # open() is idempotent when already open.
        pcm = object()
        out._pcm = pcm
        with mock.patch.object(audio, '_load_alsa',
                               side_effect=AssertionError('called')):
            self.assertIs(out.open(), out)
        self.assertIs(out._pcm, pcm)
        self.assertTrue(out.is_open)

        # close() tolerates drain failure and always closes native handle.
        class FakeLib:
            def __init__(self, fail_drain=False):
                self.closed = 0
                self.fail_drain = fail_drain

            def snd_pcm_drain(self, pcm):
                if self.fail_drain:
                    raise RuntimeError('drain boom')

            def snd_pcm_close(self, pcm):
                self.closed += 1

        lib = FakeLib(fail_drain=True)
        out._lib = lib
        out.close()
        self.assertEqual(lib.closed, 1)
        self.assertIsNone(out._pcm)
        self.assertIsNone(out._lib)
        self.assertFalse(out.is_open)
        out.close()
        self.assertEqual(lib.closed, 1)

        captured = {}
        out2 = AlsaOut(card=99)
        out2._write_all = lambda arr: captured.setdefault('arr', arr.copy())
        out2.write_floats(np.array([[0.5, -0.5, 1.0, -2.0]],
                                   dtype=np.float32))
        np.testing.assert_array_equal(
            captured['arr'],
            np.array([[16384, -16384, 32767, -32768]], dtype=np.int16))

    def test_pwout_parameter_validation_and_command_boundaries(self):
        for sink in ('a', 'A_-.:@+', 'sink' + 'x' * 508):
            with self.subTest(valid_sink=len(sink)):
                out = PwOut(sink)
                self.assertEqual(out.sink, sink)
                self.assertEqual(out.pcm_name, f'pw:{sink}')
                self.assertFalse(out.is_open)
        invalid_sinks = (
            '', '-sink', '.sink', 'sink name', 'sink;rm', 'sink$X',
            'sink\nline', 'sink\x00null', 'sink/name', 'sink|cat',
            'sink"quote', 'sink\\slash', 'a' * 513, None, 123,
        )
        for sink in invalid_sinks:
            with self.subTest(bad_sink=repr(sink)):
                with self.assertRaises(AudioError):
                    PwOut(sink)
        for rate in (0, -1, 384001, 'x', None):
            with self.subTest(rate=rate):
                with self.assertRaises(AudioError):
                    PwOut('sink', rate=rate)
        for channels in (0, -1, 9, 'x', None):
            with self.subTest(channels=channels):
                with self.assertRaises(AudioError):
                    PwOut('sink', channels=channels)
        for latency in (-1, 10001, 'x', None):
            with self.subTest(latency=latency):
                with self.assertRaises(AudioError):
                    PwOut('sink', latency_ms=latency)
        for transport in ('alsa', 'PULSE', '', None, 0):
            with self.subTest(transport=transport):
                with self.assertRaises(AudioError):
                    PwOut('sink', transport=transport)
        # Boundary values are accepted.
        for kwargs in (
            dict(rate=1), dict(rate=384000), dict(channels=1),
            dict(channels=8), dict(latency_ms=0), dict(latency_ms=10000),
            dict(transport='auto'), dict(transport='pulse'),
            dict(transport='pipewire'),
        ):
            with self.subTest(kwargs=kwargs):
                self.assertIsInstance(PwOut('sink', **kwargs), PwOut)

        # Environment sanitising rejects malformed entries and strips loaders.
        clean = audio.sanitize_audio_env({
            'PATH': '/bin', 'PULSE_SERVER': 'unix:/run/pulse',
            'LD_PRELOAD': 'bad.so', 'PYTHONPATH': '/bad', 'DS5_X': '1',
        })
        self.assertEqual(clean,
                         {'PATH': '/bin', 'PULSE_SERVER': 'unix:/run/pulse'})
        self.assertIsNone(audio.sanitize_audio_env(None))
        for bad_env in ('not-a-dict', [], {'': 'x'}, {'A=B': 'x'},
                        {'A\x00': 'x'}, {'A': 'x\x00y'}, {'A': None},
                        {1: 'x'}, {'A': 1}):
            with self.subTest(bad_env=repr(bad_env)):
                with self.assertRaises(AudioError):
                    audio.sanitize_audio_env(bad_env)
        out = PwOut('sink', env={'PATH': '/bin', 'LD_LIBRARY_PATH': '/bad'})
        self.assertEqual(out._env, {'PATH': '/bin'})
        with self.assertRaises(AudioError):
            out.write_floats(np.zeros((1, 4), dtype=np.float32))

        four = PwOut('dualsense-sink', rate=48000, channels=4,
                     latency_ms=20)
        pw = four._pwcat_cmd()
        self.assertEqual(pw[0], 'pw-cat')
        for token in ('--playback', '--raw', '--format=s16', '--rate=48000',
                      '--channels=4', '--channel-map=FL,FR,RL,RR',
                      '--latency=20ms', '-P', '--target=dualsense-sink', '-'):
            self.assertIn(token, pw)
        pa = four._pacat_cmd()
        self.assertEqual(pa[0], 'pacat')
        for token in ('--playback', '--raw', '--format=float32le',
                      '--rate=48000', '--channels=4',
                      '--channel-map=front-left,front-right,rear-left,rear-right',
                      '--device=dualsense-sink', '--latency-msec=20',
                      '--process-time-msec=10'):
            self.assertIn(token, pa)
        stereo = PwOut('ds-sink', channels=2, latency_ms=0)
        self.assertNotIn('--channel-map=FL,FR,RL,RR', stereo._pwcat_cmd())
        self.assertNotIn(
            '--channel-map=front-left,front-right,rear-left,rear-right',
            stereo._pacat_cmd())
        self.assertIn('--process-time-msec=1', stereo._pacat_cmd())
        self.assertIn(f'node.name={four.node_name}', four._properties())

    def test_monitortap_constructor_empty_timeout_backlog_and_close(self):
        with self.assertRaises(ValueError):
            MonitorTap(sink='sink', source='source')
        self.assertEqual(MonitorTap(sink='sink').source, 'sink.monitor')
        self.assertEqual(MonitorTap(sink='sink.monitor').source, 'sink.monitor')
        self.assertEqual(MonitorTap(source='src').source, 'src')
        self.assertIsNone(MonitorTap().source)
        four = MonitorTap(source='src', channels=4)
        self.assertEqual(four.channel_map, audio.DEFAULT_4CH_CHANNEL_MAP)
        two = MonitorTap(source='src', channels=2)
        self.assertIsNone(two.channel_map)
        explicit = MonitorTap(source='src', channels=4,
                              channel_map='front-left,front-right')
        self.assertEqual(explicit.channel_map, 'front-left,front-right')
        self.assertFalse(four.active)
        four.close()
        four.close()
        self.assertEqual(four.read(0, timeout=0.01).shape, (0, 4))
        with self.assertRaises(AudioError):
            four.read(10, timeout=0.01)

        class FakeProc:
            def __init__(self, stdout):
                self.stdout = stdout
                self.returncode = None
                self.terminated = 0
                self.killed = 0
                self.wait_calls = []

            def poll(self):
                return self.returncode

            def terminate(self):
                self.terminated += 1
                self.returncode = 0

            def kill(self):
                self.killed += 1
                self.returncode = -9

            def wait(self, timeout=None):
                self.wait_calls.append(timeout)
                return 0 if self.returncode is None else self.returncode

        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)
        proc = FakeProc(read_file)
        tap = MonitorTap(source='fake.monitor')
        try:
            with mock.patch.object(audio.subprocess, 'Popen',
                                   return_value=proc):
                tap.start()
            self.assertTrue(tap.active)
            got = tap.read(3, timeout=0.05)
            self.assertEqual(got.shape, (3, 2))
            self.assertEqual(got.dtype, np.float32)
            np.testing.assert_array_equal(
                got, np.zeros((3, 2), dtype=np.float32))
            zero = tap.read(2, timeout=0.0)
            np.testing.assert_array_equal(
                zero, np.zeros((2, 2), dtype=np.float32))
        finally:
            tap.close()
            try:
                os.close(wfd)
            except OSError:
                pass
            try:
                read_file.close()
            except Exception:
                pass
        self.assertFalse(tap.active)
        self.assertEqual(proc.terminated, 1)
        self.assertTrue(proc.wait_calls)
        with self.assertRaises(AudioError):
            tap.read(1, timeout=0.01)

        # Backlog cap drops whole oldest frames, keeping the newest window.
        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)
        proc = FakeProc(read_file)
        tap = MonitorTap(source='fake.monitor')
        frames = np.arange(1, 201, dtype='<f4').reshape(100, 2)
        os.write(wfd, frames.tobytes())
        try:
            with mock.patch.object(audio.subprocess, 'Popen',
                                   return_value=proc):
                tap.start()
            first = tap.read(2, timeout=0.1)
            np.testing.assert_allclose(first, frames[92:94])
            for start in (94, 96, 98):
                got = tap.read(2, timeout=0.1)
                np.testing.assert_allclose(got, frames[start:start + 2])
            tail = tap.read(2, timeout=0.0)
            np.testing.assert_array_equal(
                tail, np.zeros((2, 2), dtype=np.float32))
        finally:
            tap.close()
            try:
                os.close(wfd)
            except OSError:
                pass
            try:
                read_file.close()
            except Exception:
                pass

    def test_monitortap_fallback_boundaries(self):
        class FakeProc:
            def __init__(self, stdout=None, returncode=None):
                self.stdout = stdout
                self.returncode = returncode
                self.terminated = 0
                self.killed = 0
                self.wait_calls = []

            def poll(self):
                return self.returncode

            def terminate(self):
                self.terminated += 1
                self.returncode = 0

            def kill(self):
                self.killed += 1
                self.returncode = -9

            def wait(self, timeout=None):
                self.wait_calls.append(timeout)
                return 0 if self.returncode is None else self.returncode

        # Guard conditions that must not spawn a fallback process.
        guard_cases = (
            dict(fallback=False, backend='auto', alive=False),
            dict(fallback=True, backend='parec', alive=False),
            dict(fallback=True, backend='auto', alive=True),
        )
        for case in guard_cases:
            with self.subTest(case=case):
                tap = MonitorTap(source='fake.monitor',
                                 fallback=case['fallback'],
                                 backend=case['backend'])
                tap._proc = FakeProc(returncode=None if case['alive'] else 1)
                tap._out_fd = 99
                tap._active_backend = 'parec'
                tap._buf = bytearray()
                with mock.patch.object(
                        tap, '_spawn_pwcat',
                        side_effect=AssertionError('spawned')):
                    self.assertFalse(tap._maybe_fallback())
        tap = MonitorTap(source='fake.monitor', fallback=True, backend='auto')
        tap._proc = FakeProc(returncode=1)
        tap._out_fd = 99
        tap._active_backend = 'parec'
        tap._buf = bytearray(b'x')
        with mock.patch.object(tap, '_spawn_pwcat',
                               side_effect=AssertionError('spawned')):
            self.assertFalse(tap._maybe_fallback())
        tap.close()

        # Successful parec -> pw-cat fallback replaces the process.
        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)
        new_proc = FakeProc(read_file)
        old_proc = FakeProc(returncode=1)
        tap = MonitorTap(source='fake.monitor', fallback=True,
                         backend='auto')
        tap._proc = old_proc
        tap._out_fd = 99
        tap._active_backend = 'parec'
        tap._buf = bytearray()
        frame = np.array([[0.25, -0.5]], dtype='<f4')
        os.write(wfd, frame.tobytes())
        try:
            with mock.patch.object(audio, 'pw_cat_supports_raw',
                                   return_value=True), \
                    mock.patch.object(tap, '_spawn_pwcat',
                                      return_value=new_proc), \
                    mock.patch.object(audio.time, 'sleep'):
                self.assertTrue(tap._maybe_fallback())
            self.assertIs(tap._proc, new_proc)
            self.assertEqual(tap._active_backend, 'pwcat')
            self.assertTrue(old_proc.wait_calls)
            got = tap.read(1, timeout=0.1)
            np.testing.assert_allclose(got, frame)
        finally:
            tap.close()
            try:
                os.close(wfd)
            except OSError:
                pass
            try:
                read_file.close()
            except Exception:
                pass


class BridgeBackendBoundaryTests(unittest.TestCase):
    FEATS = {
        0x05: bytes.fromhex(
            '05feff0000f2ff91226bddaf2251dd85225fdd1c021c020f'
            '0000000000000000000000000000000000000000'),
        0x09: bytes.fromhex(
            '093f485c4b2fd40825001bf48545fde400000000'),
        0x20: bytes.fromhex(
            '204a756c202034203230323531303a33383a343003000b00')
            + bytes(40),
    }

    class FakeBt:
        def __init__(self, features=None):
            self.writes = []
            self.features = dict(BridgeBackendBoundaryTests.FEATS
                                 if features is None else features)
            self.reads = []
            self.lock = threading.Lock()
            self.uniq = 'd4:2f:4b:5c:48:3f'
            self.closed = False

        def write_report(self, data):
            with self.lock:
                self.writes.append(bytes(data))
            return len(data)

        def read_report(self, size=78, timeout_ms=50):
            with self.lock:
                if self.reads:
                    return self.reads.pop(0)
            time.sleep(0.001)
            return None

        def get_feature(self, report_id, size=64):
            raw = self.features.get(report_id)
            if raw is None:
                raise OSError('no such feature')
            return raw[:size]

        def close(self):
            self.closed = True

    def _backend(self, bt=None):
        backend = BridgeBackend(bt if bt is not None else self.FakeBt())
        self.addCleanup(backend.close)
        return backend

    def test_mic_controls_boundaries_status_and_lifecycle(self):
        bt = self.FakeBt()
        backend = self._backend(bt)
        st = backend.mic_status()
        self.assertTrue(st['active'])
        self.assertFalse(st['mic_enabled'])
        self.assertFalse(st['stream_active'])
        self.assertEqual(st['level'], 0.0)
        self.assertEqual(st['input_rms'], 0.0)
        self.assertEqual(st['output_rms'], 0.0)
        self.assertIsNone(backend.mic_denoise)

        self.assertIs(backend.set_mic_controls(
            False, -5.0, -200.0, False), backend)
        d = backend.mic_denoise
        self.assertIsNotNone(d)
        self.assertFalse(d.enabled)
        self.assertEqual(d.strength, 0.0)
        self.assertEqual(d.threshold_db, -80.0)
        self.assertFalse(d.gate_enabled)
        st = backend.mic_status()
        self.assertFalse(st['denoise_enabled'])
        self.assertEqual(st['strength'], 0.0)
        self.assertEqual(st['threshold_db'], -80.0)
        self.assertFalse(st['gate_enabled'])

        self.assertIs(backend.set_mic_controls(
            True, 5.0, 50.0, False), backend)
        self.assertIs(backend.mic_denoise, d)
        self.assertTrue(d.enabled)
        self.assertEqual(d.strength, 1.0)
        self.assertEqual(d.threshold_db, -10.0)
        self.assertTrue(d.gate_enabled)

        backend.on_alt_setting(1, 1)  # unrelated interface ignored
        self.assertFalse(backend.mic_enabled)
        backend.on_alt_setting(2, 1)
        self.assertTrue(backend.mic_enabled)
        st = backend.mic_status()
        self.assertTrue(st['active'])
        self.assertTrue(st['mic_enabled'])
        self.assertTrue(st['stream_active'])
        with bt.lock:
            writes = list(bt.writes)
        controls = [w for w in writes if len(w) == 142 and w[0] == 0x32]
        unmute = [w for w in writes if len(w) == 78 and w[0] == 0x31]
        self.assertEqual(len(controls), 1)
        self.assertEqual(controls[0][1] >> 4, 0)
        self.assertEqual(controls[0][4], 0x03)
        self.assertEqual(len(unmute), 1)
        self.assertEqual(unmute[0][1] >> 4, 1)
        self.assertEqual(unmute[0][4] & 0x03, 0x03)
        self.assertEqual(unmute[0][11], 0)
        self.assertEqual(unmute[0][12] & 0x10, 0)
        with bt.lock:
            bt.writes.clear()
        backend.on_alt_setting(2, 0)
        self.assertFalse(backend.mic_enabled)
        st = backend.mic_status()
        self.assertFalse(st['mic_enabled'])
        self.assertFalse(st['stream_active'])
        with bt.lock:
            off = [w for w in bt.writes if len(w) == 142 and w[0] == 0x32]
        self.assertEqual(len(off), 1)
        self.assertEqual(off[0][4], 0x02)

        # stop flag disables controls and status without rebuilding denoise.
        backend.stop.set()
        st = backend.mic_status()
        self.assertFalse(st['active'])
        self.assertFalse(st['stream_active'])
        with mock.patch('ds5.mic.RNNoiseDenoise',
                        side_effect=AssertionError('rebuilt rnnoise')):
            self.assertIs(backend.set_mic_controls(True, 0.9, -20.0, True),
                          backend)
            self.assertTrue(d.enabled)
            self.assertEqual(d.strength, 1.0)
            self.assertEqual(d.threshold_db, -10.0)
        backend.close()
        self.assertTrue(backend._resources_closed)
        with mock.patch('ds5.mic.RNNoiseDenoise',
                        side_effect=AssertionError('rebuilt rnnoise')):
            self.assertIs(backend.set_mic_controls(True, 0.5, -30.0, True),
                          backend)
        backend.close()

    def test_uac_volume_mute_and_scaling_boundaries(self):
        backend = self._backend()
        self.assertEqual(backend._speaker_gain(), 1.0)
        self.assertEqual(backend._mic_gain(), 1.0)
        self.assertIsNone(backend.get_audio_control(2, 2, 0))
        backend.on_audio_control(2, 1, 0, 1)   # speaker mute
        self.assertEqual(backend.get_audio_control(2, 1, 0), 1)
        self.assertEqual(backend._speaker_gain(), 0.0)
        backend.on_audio_control(2, 1, 0, 0)
        backend.on_audio_control(2, 2, 0, 0)
        self.assertEqual(backend._speaker_gain(), 1.0)
        backend.on_audio_control(2, 2, 0, -2560)  # -10 dB in Q8.8
        self.assertAlmostEqual(backend._speaker_gain(),
                               10 ** (-10.0 / 20.0), places=6)
        backend.on_audio_control(2, 2, 0, -25600)  # -100 dB floor
        self.assertAlmostEqual(backend._speaker_gain(), 10 ** (-100.0 / 20.0),
                               places=9)
        backend.on_audio_control(2, 2, 0, -100000)  # clamped to -100 dB
        self.assertAlmostEqual(backend._speaker_gain(), 10 ** (-100.0 / 20.0),
                               places=9)
        backend.on_audio_control(2, 2, 0, 2560)  # positive clamped to 0 dB
        self.assertEqual(backend._speaker_gain(), 1.0)
        backend.on_audio_control(2, 2, 1, 123)  # channel-specific entry
        self.assertEqual(backend.get_audio_control(2, 2, 1), 123)

        backend.on_audio_control(5, 1, 0, 1)  # mic mute
        self.assertEqual(backend._mic_gain(), 0.0)
        backend.on_audio_control(5, 1, 0, 0)
        backend.on_audio_control(5, 2, 0, 0)
        self.assertEqual(backend._mic_gain(), 1.0)
        backend.on_audio_control(5, 2, 0, 6 * 256)
        self.assertAlmostEqual(backend._mic_gain(), 10 ** (6.0 / 20.0),
                               places=6)
        backend.on_audio_control(5, 2, 0, 48 * 256)
        self.assertAlmostEqual(backend._mic_gain(), 10 ** (48.0 / 20.0),
                               places=6)
        backend.on_audio_control(5, 2, 0, 100 * 256)  # clamped to +48 dB
        self.assertAlmostEqual(backend._mic_gain(), 10 ** (48.0 / 20.0),
                               places=6)
        backend.on_audio_control(5, 2, 0, -2560)  # clamped to 0 dB
        self.assertEqual(backend._mic_gain(), 1.0)

        samples = np.array([-32768, -1, 0, 1000, 32767], dtype=np.int16)
        self.assertIs(backend._scale_s16(samples, 1.0), samples)
        np.testing.assert_array_equal(
            backend._scale_s16(samples, 0.0),
            np.zeros_like(samples, dtype=np.int16))
        np.testing.assert_array_equal(
            backend._scale_s16(samples, -2.0),
            np.zeros_like(samples, dtype=np.int16))
        scaled = backend._scale_s16(samples, 2.0)
        self.assertEqual(scaled.dtype, np.int16)
        np.testing.assert_array_equal(
            scaled, np.array([-32768, -2, 0, 2000, 32767], dtype=np.int16))
        half = backend._scale_s16(np.array([3, 5], dtype=np.int16), 0.5)
        np.testing.assert_array_equal(half, np.array([2, 2], dtype=np.int16))
        self.assertEqual(backend._s16_peak(np.zeros(0, dtype=np.int16)), 0)
        self.assertEqual(backend._s16_peak(
            np.array([1, -2], dtype=np.int16)), 2)
        self.assertEqual(backend._s16_peak(
            np.array([-32768, 0], dtype=np.int16)), 32768)
        self.assertEqual(backend._s16_peak(
            np.array([32767], dtype=np.int16)), 32767)

    def test_feature_report_cache_synthesis_and_set_boundaries(self):
        bt = self.FakeBt()
        backend = self._backend(bt)
        self.assertEqual(backend._virtualize_feature(
            0x09, bytes(range(10)))[6], 6 ^ 0x02)
        self.assertEqual(backend._virtualize_feature(
            0x09, bytes(range(6))), bytes(range(6)))
        self.assertEqual(backend._virtualize_feature(
            0x05, bytes(range(10))), bytes(range(10)))
        self.assertEqual(backend._fit_length(b'\x01\x02', 4),
                         b'\x01\x02\x00\x00')
        self.assertEqual(backend._fit_length(b'\x01\x02\x03', 2),
                         b'\x01\x02')

        live09 = backend.get_feature_report(0x09, 20)
        self.assertEqual(len(live09), 20)
        self.assertEqual(live09[0], 0x09)
        self.assertEqual(live09[6], self.FEATS[0x09][6] ^ 0x02)
        bt.features = {}
        cached09 = backend.get_feature_report(0x09, 20)
        self.assertEqual(cached09, live09)
        self.assertEqual(backend.get_feature_report(0x09, 10), live09[:10])
        padded09 = backend.get_feature_report(0x09, 25)
        self.assertEqual(padded09[:20], live09)
        self.assertEqual(padded09[20:], bytes(5))
        self.assertEqual(backend.get_feature_report(0x09, 0), b'\x09')
        self.assertEqual(backend.get_feature_report(0x09, -5), b'\x09')

        # Fresh backend without live 0x05 must synthesize a neutral report,
        # never replaying another machine's calibration cache.
        bt555 = self.FakeBt(features={})
        backend555 = self._backend(bt555)
        rep05 = backend555.get_feature_report(0x05, 41)
        self.assertEqual(len(rep05), 41)
        self.assertEqual(rep05[0], 0x05)
        self.assertEqual(rep05[1:], bytes(40))
        rep05_long = backend555.get_feature_report(0x05, 50)
        self.assertEqual(len(rep05_long), 50)
        self.assertEqual(rep05_long[0], 0x05)
        self.assertEqual(rep05_long[1:], bytes(49))
        self.assertEqual(backend555.get_feature_report(0x05, 1), b'\x05')

        # 0x20 uses the configured feature cache, pads/truncates, and falls
        # back to a synthetic zero report when the cache is invalid/missing.
        bt20 = self.FakeBt(features={})
        backend20 = self._backend(bt20)
        cached = bytes.fromhex('20' + 'ab' * 63)
        backend20.feature_cache = {'20': cached.hex()}
        rep20 = backend20.get_feature_report(0x20, 64)
        self.assertEqual(rep20, cached)
        self.assertEqual(backend20.get_feature_report(0x20, 10), cached[:10])
        self.assertEqual(backend20.get_feature_report(0x20, 70),
                         cached + bytes(6))
        backend20.feature_cache = {'20': 'zz-not-hex'}
        synth20 = backend20.get_feature_report(0x20, 64)
        self.assertEqual(len(synth20), 64)
        self.assertEqual(synth20[0], 0x20)
        self.assertEqual(synth20[1:], bytes(63))
        backend20.feature_cache = {}
        synth20b = backend20.get_feature_report(0x20, 70)
        self.assertEqual(len(synth20b), 70)
        self.assertEqual(synth20b[0], 0x20)
        self.assertEqual(synth20b[1:], bytes(69))

        # Unknown report ids: None without cache, fitted cache when present.
        self.assertIsNone(backend20.get_feature_report(0x33, 4))
        backend20.feature_cache = {'33': 'aabb'}
        self.assertEqual(backend20.get_feature_report(0x33, 4),
                         b'\xaa\xbb\x00\x00')

        # 0x09 synthetic fallback uses the local BT MAC with XOR virtualisation.
        btmac = self.FakeBt(features={})
        btmac.uniq = '11:22:33:44:55:66'
        backendmac = self._backend(btmac)
        synthetic09 = backendmac.get_feature_report(0x09, 20)
        expected_mac = bytes.fromhex('665544332211')
        expected_mac = expected_mac[:5] + bytes((expected_mac[5] ^ 0x02,))
        self.assertEqual(synthetic09[1:7], expected_mac)

        # Feature SET forwarding and error accounting.
        class SetBt(self.FakeBt):
            def __init__(self, result=True, fail=None):
                super().__init__()
                self.set_calls = []
                self.result = result
                self.fail = fail

            def set_feature(self, report_id, data):
                if self.fail is not None:
                    raise self.fail
                self.set_calls.append((report_id, bytes(data)))
                return self.result

        data = bytes([0x05]) + bytes(40)
        set_bt = SetBt(result=True)
        set_backend = self._backend(set_bt)
        self.assertTrue(set_backend.set_feature_report(0x05, data))
        self.assertEqual(set_bt.set_calls, [(0x05, data)])
        none_bt = SetBt(result=None)
        none_backend = self._backend(none_bt)
        self.assertTrue(none_backend.set_feature_report(0x05, data))
        fail_bt = SetBt(fail=OSError('ioctl denied'))
        fail_backend = self._backend(fail_bt)
        self.assertFalse(fail_backend.set_feature_report(0x05, data))
        self.assertIn('ioctl denied', fail_backend.feature_error or '')
        no_setter = self._backend(self.FakeBt())
        self.assertFalse(no_setter.set_feature_report(0x05, data))
        self.assertTrue(no_setter.feature_error)

    def test_stream_sequence_mic_flag_hid_out_and_thread_cleanup(self):
        backend = self._backend()
        rep = hp.stream_report(
            common47=bytes(47), haptics64=bytes(64), opus200=bytes(200),
            seq=3, audio_seq=4, latency=0x10, mic=True)
        self.assertEqual(len(rep), 398)
        self.assertEqual(rep[1], 0x30)
        self.assertEqual(rep[4], 0xFF)
        self.assertEqual(rep[9], 0x10)
        self.assertEqual(rep[10], 4)
        self.assertEqual(bytes(rep[394:398]),
                         hp.crc32_for(hp.CRC_SEED_OUTPUT, rep))
        rep_no_mic = hp.stream_report(
            common47=bytes(47), haptics64=bytes(64), opus200=bytes(200),
            seq=4, audio_seq=5, latency=0x10, mic=False)
        self.assertEqual(rep_no_mic[4], 0xFE)

        backend.seq = 15
        self.assertEqual(backend.next_seq(), 15)
        self.assertEqual(backend.seq, 0)
        self.assertEqual(backend.next_seq(), 0)
        self.assertEqual(backend.seq, 1)

        bt = self.FakeBt()
        backend2 = self._backend(bt)
        ok = backend2._send_bt_report(lambda seq: hp.bt_output(seq))
        self.assertTrue(ok)
        with bt.lock:
            writes = list(bt.writes)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][0], 0x31)
        self.assertEqual(writes[0][1], 0x00)
        self.assertEqual(backend2.seq, 1)

        unmute = backend2._unmute_mic_report(9)
        self.assertEqual(len(unmute), 78)
        self.assertEqual(unmute[0], 0x31)
        self.assertEqual(unmute[1], 0x90)
        self.assertEqual(unmute[4], 0x03)
        self.assertEqual(unmute[11], 0)
        self.assertEqual(unmute[12] & 0x10, 0)
        self.assertEqual(bytes(unmute[74:78]),
                         hp.crc32_for(hp.CRC_SEED_OUTPUT, unmute))

        common = bytes(range(47))
        usb_out = bytearray(63)
        usb_out[0] = hp.USB_OUTPUT_ID
        usb_out[1:48] = common
        bt_hid = self.FakeBt()
        backend_hid = self._backend(bt_hid)
        backend_hid.on_hid_out(bytes(usb_out))
        backend_hid.on_hid_out(bytes(usb_out))
        with bt_hid.lock:
            added = [w for w in bt_hid.writes
                     if len(w) == 78 and w[0] == 0x31]
        self.assertEqual(len(added), 2)
        self.assertEqual([w[1] >> 4 for w in added], [0, 1])
        for report in added:
            self.assertEqual(bytes(report[3:50]), common)
            self.assertEqual(bytes(report[74:78]),
                             hp.crc32_for(hp.CRC_SEED_OUTPUT, report))
        self.assertEqual(backend_hid.rx_usb_out, 2)
        bad_inputs = (b'', b'\x01' + bytes(62), b'\x02' + bytes(46),
                      None, 3, object())
        for bad in bad_inputs:
            backend_hid.on_hid_out(bad)
        with bt_hid.lock:
            still = [w for w in bt_hid.writes
                     if len(w) == 78 and w[0] == 0x31]
        self.assertEqual(len(still), 2)
        self.assertEqual(backend_hid.rx_usb_out, 2)

        # mic_control_report fixed layout and CRC.
        control = mic_control_report(3, True)
        self.assertEqual(len(control), 142)
        self.assertEqual(control[0], 0x32)
        self.assertEqual(control[1], 0x30)
        self.assertEqual(control[2], 0x91)
        self.assertEqual(control[3], 0x01)
        self.assertEqual(control[4], 0x03)
        self.assertEqual(bytes(control[138:142]),
                         hp.crc32_for(hp.CRC_SEED_OUTPUT, control))
        off = mic_control_report(16, False)
        self.assertEqual(off[1], 0x00)
        self.assertEqual(off[4], 0x02)
        self.assertEqual(bytes(off[138:142]),
                         hp.crc32_for(hp.CRC_SEED_OUTPUT, off))

        # Worker threads and queues are gone after stop_all().
        bt3 = self.FakeBt()
        backend3 = BridgeBackend(bt3)
        self.addCleanup(backend3.stop_all)
        backend3.start()
        time.sleep(0.03)
        self.assertTrue(any(t.is_alive() for t in backend3.threads))
        backend3.on_alt_setting(2, 1)
        backend3.pipeline.enqueue_opus(b'x' * 200)
        backend3.pipeline.enqueue_haptic(b'y' * 64)
        backend3.stop_all()
        deadline = time.monotonic() + 1.0
        while (time.monotonic() < deadline
               and any(t.is_alive() for t in backend3.threads)):
            time.sleep(0.01)
        self.assertTrue(backend3.stop.is_set())
        self.assertEqual(backend3.threads, [])
        self.assertFalse(any(t.is_alive() for t in backend3.threads))
        state3 = backend3.pipeline.snapshot()
        self.assertEqual(state3['opus_pending'], [])
        self.assertEqual(state3['haptic_pending'], [])
        self.assertIsNone(backend3.hid_in)
        self.assertEqual(list(backend3.hid_in_queue), [])
        self.assertFalse(backend3.mic_enabled)
        with bt3.lock:
            all_writes = list(bt3.writes)
        self.assertTrue(any(len(w) == 142 and w[0] == 0x32
                            and not (w[4] & 0x01) for w in all_writes))
        self.assertTrue(any(len(w) == 78 and w[0] == 0x31
                            and bytes(w[13:24]) == bytes([0x05] + [0] * 10)
                            for w in all_writes))


class _RoutingFakeClock:
    def __init__(self, now=100.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, delta):
        self.now += float(delta)


class _RoutingSinkCommands:
    def __init__(self, default_sink='', sinks=(), set_result=True):
        self.default = default_sink
        self.sinks = list(sinks)
        self.set_result = set_result
        self.set_calls = []

    def default_sink(self):
        return self.default

    def list_sinks(self):
        return list(self.sinks)

    def set_default_sink(self, name):
        self.set_calls.append(name)
        if not self.set_result or (self.sinks and name not in self.sinks):
            return False
        self.default = name
        return True


class EngineDefaultSinkBoundaryTests(unittest.TestCase):
    class FakeBackend:
        name = 'fake'

        def __init__(self, default_sink='', sinks=(), set_result=True,
                     default_error=None, list_error=None):
            self.default_sink_value = default_sink
            self.sinks = list(sinks)
            self.set_result = set_result
            self.default_error = default_error
            self.list_error = list_error
            self.calls = []

        def default_sink(self):
            self.calls.append(('default_sink',))
            if self.default_error is not None:
                raise self.default_error
            return self.default_sink_value

        def list_sinks(self):
            self.calls.append(('list_sinks',))
            if self.list_error is not None:
                raise self.list_error
            return list(self.sinks)

        def set_default_sink(self, name):
            self.calls.append(('set_default_sink', name))
            if not self.set_result or name not in self.sinks:
                return False
            self.default_sink_value = name
            return True

        def sink_channels(self, sink):
            return 4

    def _engine(self, values=None, clock=None):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump(values or {}, tmp)
            tmp.close()
            cfg = Config(tmp.name)
        finally:
            os.unlink(tmp.name)
        eng = Engine(cfg, manage_bridge=False, clock=clock)

        def cleanup():
            try:
                eng._teardown_pipeline()
            except Exception:
                pass

        self.addCleanup(cleanup)
        return eng

    def _seed(self, eng, sink):
        eng._routing.capture_baseline(
            _RoutingSinkCommands(default_sink=sink), wait=True)

    def _arm(self, eng, key=('dev', 'usb', True)):
        eng._routing.activate_output(key, output_sink=eng._sink)

    def test_sink_detection_and_virtual_mic_boundaries(self):
        eng = self._engine()
        self.assertFalse(eng._is_virtual_mic_sink(None))
        self.assertFalse(eng._is_virtual_mic_sink(''))
        self.assertTrue(eng._is_virtual_mic_sink('ds5-mic-dn'))
        self.assertTrue(eng._is_virtual_mic_sink('ds5-mic-dn-extra'))
        self.assertFalse(eng._is_virtual_mic_sink('builtin'))
        eng._mic = type('Mic', (), {'sink_name': 'custom-mic'})()
        self.assertTrue(eng._is_virtual_mic_sink('custom-mic'))
        self.assertFalse(eng._is_virtual_mic_sink('other'))
        eng._mic = None

        for name in ('', None, 'builtin', 'ds5-mic-dn', '054c-only',
                     'hdmi-0ce6'):
            self.assertFalse(eng._default_sink_is_dualsense(name), repr(name))
        for name in ('usb-DualSense-controller', 'DualSense Edge',
                     'alsa_output.054c_0ce6', 'usb-054c-0df2'):
            self.assertTrue(eng._default_sink_is_dualsense(name), name)
        eng._sink = 'custom-output'
        self.assertTrue(eng._default_sink_is_dualsense('custom-output'))
        self.assertFalse(eng._default_sink_is_dualsense('other-output'))
        eng._sink = 'ds5-mic-dn'
        self.assertFalse(eng._default_sink_is_dualsense('ds5-mic-dn'))

    def test_capture_baseline_boundaries(self):
        eng = self._engine()
        backend = self.FakeBackend(default_sink='builtin-sink')
        eng._backend = backend
        eng._capture_default_sink_baseline()
        self.assertEqual(eng._routing.snapshot().baseline, 'builtin-sink')
        self.assertEqual(eng.status['default_sink'], 'builtin-sink')

        eng2 = self._engine()
        backend2 = self.FakeBackend(default_sink='usb-DualSense-controller')
        eng2._backend = backend2
        eng2._capture_default_sink_baseline()
        self.assertEqual(eng2._routing.snapshot().baseline, '')
        self.assertEqual(eng2.status['default_sink'],
                         'usb-DualSense-controller')

        eng3 = self._engine()
        backend3 = self.FakeBackend(default_sink='ds5-mic-dn')
        eng3._backend = backend3
        eng3._capture_default_sink_baseline()
        self.assertEqual(eng3._routing.snapshot().baseline, '')
        self.assertEqual(eng3.status['default_sink'], 'ds5-mic-dn')

        eng4 = self._engine()
        eng4._backend = self.FakeBackend(
            default_sink='builtin', default_error=RuntimeError('boom'))
        eng4._capture_default_sink_baseline()
        self.assertEqual(eng4._routing.snapshot().baseline, '')
        self.assertEqual(eng4.status['default_sink'], '')

        eng5 = self._engine()
        with mock.patch.object(audio, 'pactl_default_sink',
                               return_value='builtin-sink') as pactl:
            eng5._capture_default_sink_baseline()
        self.assertEqual(eng5._routing.snapshot().baseline, 'builtin-sink')
        pactl.assert_called_once_with()

    def test_arm_restore_boundaries(self):
        fake = _RoutingFakeClock(500.0)
        eng = self._engine(clock=fake)
        self._seed(eng, 'builtin-sink')
        dev = type('Dev', (), {'path': '/dev/hidraw0', 'bus': 'usb',
                               'virtual': True})()
        eng._arm_default_sink_restore(dev)
        snap = eng._routing.snapshot()
        self.assertTrue(snap.restore_pending)
        self.assertEqual(snap.restore_prior, 'builtin-sink')
        self.assertEqual(snap.restore_deadline, 503.0)
        first_deadline = snap.restore_deadline
        eng._arm_default_sink_restore(dev)
        self.assertEqual(eng._routing.snapshot().restore_deadline,
                         first_deadline)

        fake.advance(1.0)
        eng._arm_default_sink_restore(
            type('Dev', (), {'path': '/dev/hidraw1', 'bus': 'usb',
                             'virtual': True})())
        self.assertEqual(eng._routing.snapshot().restore_deadline, 504.0)

        manual = self._engine(clock=fake)
        b = self.FakeBackend(default_sink='usb-DualSense',
                             sinks=['usb-DualSense'])
        manual._backend = b
        manual._observe_default_sink(backend=b)
        self.assertTrue(manual._routing.snapshot().manual_dualsense)
        manual._arm_default_sink_restore(
            type('Dev', (), {'path': '/dev/hidraw2', 'bus': 'usb',
                             'virtual': True})())
        snap = manual._routing.snapshot()
        self.assertFalse(snap.restore_pending)
        self.assertEqual(snap.restore_prior, '')

        for prior in ('', 'ds5-mic-dn', 'usb-DualSense-controller'):
            with self.subTest(prior=prior):
                e = self._engine(clock=fake)
                # capture_baseline filters virtual/DualSense sinks, so inject
                # the baseline directly to cover routing's activate filter;
                # routing tests cover the capture/observe paths directly.
                e._routing._baseline = prior
                e._arm_default_sink_restore(dev)
                snap = e._routing.snapshot()
                self.assertTrue(snap.restore_pending)
                self.assertEqual(snap.restore_prior, '')

    def test_observe_default_sink_restore_and_manual_boundaries(self):
        eng = self._engine()
        self.assertEqual(eng._observe_default_sink(backend=None), '')
        self.assertEqual(eng.status['default_sink'], '')

        backend = self.FakeBackend(default_sink='builtin-sink',
                                   sinks=['builtin-sink', 'ds-sink'])
        eng._backend = backend
        self.assertEqual(eng._observe_default_sink(backend=backend),
                         'builtin-sink')
        self.assertEqual(eng._routing.snapshot().baseline, 'builtin-sink')
        self.assertFalse(eng._routing.snapshot().manual_dualsense)
        self.assertFalse(eng.status['default_sink_is_dualsense'])
        self.assertIsNone(eng.status['default_sink_warning'])

        # Backend error resets displayed state without raising.
        err_backend = self.FakeBackend(
            default_sink='x', default_error=RuntimeError('pactl gone'))
        eng._backend = err_backend
        self.assertEqual(eng._observe_default_sink(backend=err_backend), '')
        self.assertEqual(eng.status['default_sink'], '')
        self.assertFalse(eng.status['default_sink_is_dualsense'])
        self.assertIsNone(eng.status['default_sink_warning'])
        self.assertFalse(eng.status['default_sink_restored'])
        self.assertFalse(eng.status['can_switch_default_sink'])

        # Pending restore succeeds once.
        fake = _RoutingFakeClock(100.0)
        e = self._engine(clock=fake)
        self._seed(e, 'builtin-sink')
        b = self.FakeBackend(default_sink='usb-DualSense',
                             sinks=['builtin-sink', 'usb-DualSense'])
        e._backend = b
        self._arm(e)
        self.assertEqual(e._observe_default_sink(backend=b), 'builtin-sink')
        self.assertEqual(b.default_sink_value, 'builtin-sink')
        self.assertIn(('set_default_sink', 'builtin-sink'), b.calls)
        snap = e._routing.snapshot()
        self.assertFalse(snap.restore_pending)
        self.assertEqual(snap.baseline, 'builtin-sink')
        self.assertFalse(snap.manual_dualsense)
        self.assertEqual(e.status['default_sink'], 'builtin-sink')
        self.assertFalse(e.status['default_sink_is_dualsense'])
        self.assertIsNone(e.status['default_sink_warning'])
        self.assertTrue(e.status['default_sink_restored'])
        self.assertFalse(e.status['can_switch_default_sink'])

        # Pending restore where baseline is no longer available skips SET.
        e2 = self._engine(clock=fake)
        self._seed(e2, 'builtin-sink')
        b2 = self.FakeBackend(default_sink='usb-DualSense',
                              sinks=['other-sink'])
        e2._backend = b2
        self._arm(e2)
        self.assertEqual(e2._observe_default_sink(backend=b2), 'usb-DualSense')
        self.assertFalse(any(c[0] == 'set_default_sink' for c in b2.calls))
        snap = e2._routing.snapshot()
        self.assertFalse(snap.restore_pending)
        self.assertTrue(snap.manual_dualsense)
        self.assertTrue(e2.status['default_sink_is_dualsense'])
        self.assertIsNotNone(e2.status['default_sink_warning'])
        self.assertTrue(e2.status['can_switch_default_sink'])
        self.assertFalse(e2.status['default_sink_restored'])

        # Pending restore SET failure warns and allows manual switching.
        e3 = self._engine(clock=fake)
        self._seed(e3, 'builtin-sink')
        b3 = self.FakeBackend(default_sink='usb-DualSense',
                              sinks=['builtin-sink', 'usb-DualSense'],
                              set_result=False)
        e3._backend = b3
        self._arm(e3)
        self.assertEqual(e3._observe_default_sink(backend=b3), 'usb-DualSense')
        self.assertIn(('set_default_sink', 'builtin-sink'), b3.calls)
        snap = e3._routing.snapshot()
        self.assertFalse(snap.restore_pending)
        self.assertTrue(snap.manual_dualsense)
        self.assertTrue(e3.status['default_sink_is_dualsense'])
        self.assertIsNotNone(e3.status['default_sink_warning'])
        self.assertTrue(e3.status['can_switch_default_sink'])
        self.assertFalse(e3.status['default_sink_restored'])

        # Expired restore window falls back to manual DualSense behaviour.
        exp_fake = _RoutingFakeClock(100.0)
        e4 = self._engine(clock=exp_fake)
        self._seed(e4, 'builtin-sink')
        b4 = self.FakeBackend(default_sink='usb-DualSense',
                              sinks=['builtin-sink', 'usb-DualSense'])
        e4._backend = b4
        self._arm(e4)
        exp_fake.advance(4.0)
        self.assertEqual(e4._observe_default_sink(backend=b4), 'usb-DualSense')
        snap = e4._routing.snapshot()
        self.assertFalse(snap.restore_pending)
        self.assertFalse(any(c[0] == 'set_default_sink' for c in b4.calls))
        self.assertTrue(snap.manual_dualsense)
        self.assertTrue(e4.status['default_sink_is_dualsense'])
        self.assertIsNotNone(e4.status['default_sink_warning'])
        self.assertTrue(e4.status['can_switch_default_sink'])

        # No available alternative sink leaves switching disabled.
        e5 = self._engine()
        b5 = self.FakeBackend(default_sink='usb-DualSense',
                              sinks=['usb-DualSense'])
        e5._backend = b5
        self.assertEqual(e5._observe_default_sink(backend=b5), 'usb-DualSense')
        self.assertTrue(e5.status['default_sink_is_dualsense'])
        self.assertIsNotNone(e5.status['default_sink_warning'])
        self.assertFalse(e5.status['can_switch_default_sink'])

    def test_virtual_mic_default_handling_boundaries(self):
        e = self._engine()
        self._seed(e, 'builtin-sink')
        b = self.FakeBackend(default_sink='ds5-mic-dn',
                             sinks=['builtin-sink', 'ds5-mic-dn', 'hdmi'])
        e._backend = b
        self.assertEqual(e._observe_default_sink(backend=b), 'builtin-sink')
        self.assertEqual(b.default_sink_value, 'builtin-sink')
        self.assertEqual(e.status['default_sink'], 'builtin-sink')
        self.assertFalse(e.status['default_sink_is_dualsense'])
        self.assertTrue(e.status['default_sink_restored'])
        self.assertIsNone(e.status['default_sink_warning'])
        self.assertFalse(e.status['can_switch_default_sink'])

        e2 = self._engine()
        b2 = self.FakeBackend(default_sink='ds5-mic-dn',
                              sinks=['ds5-mic-dn', 'hdmi'])
        e2._backend = b2
        self.assertEqual(e2._observe_default_sink(backend=b2), 'ds5-mic-dn')
        self.assertFalse(e2.status['default_sink_is_dualsense'])
        self.assertFalse(e2.status['default_sink_restored'])
        self.assertTrue(e2.status['can_switch_default_sink'])
        self.assertIsNotNone(e2.status['default_sink_warning'])
        self.assertEqual(e2.status['default_sink'], 'ds5-mic-dn')
        self.assertFalse(any(c[0] == 'set_default_sink' for c in b2.calls))

        e3 = self._engine()
        b3 = self.FakeBackend(default_sink='ds5-mic-dn',
                              sinks=['ds5-mic-dn'])
        e3._backend = b3
        self.assertEqual(e3._observe_default_sink(backend=b3), 'ds5-mic-dn')
        self.assertFalse(e3.status['can_switch_default_sink'])
        self.assertIsNotNone(e3.status['default_sink_warning'])
        self.assertFalse(e3.status['default_sink_restored'])

    def test_pick_switch_and_switch_default_sink_boundaries(self):
        e = self._engine()
        e._sink = 'ds-sink'
        b = self.FakeBackend(default_sink='', sinks=[])
        self.assertIsNone(e._pick_switch_default_sink(b))
        b.calls.clear()
        b.sinks = ['hdmi-sink', 'pci-sink', 'builtin-sink',
                   'ds-sink', 'ds5-mic-dn']
        self.assertEqual(e._pick_switch_default_sink(b), 'pci-sink')
        self._seed(e, 'builtin-sink')
        self.assertEqual(e._pick_switch_default_sink(b), 'builtin-sink')
        # DS baseline stays low priority unless DualSense switching is allowed.
        from ds5.audio_routing import select_switch_default_sink
        self.assertEqual(select_switch_default_sink(
            b.sinks, prior='ds-sink', output_sink=e._sink), 'pci-sink')
        self.assertEqual(select_switch_default_sink(
            b.sinks, prior='ds-sink', allow_dualsense=True,
            output_sink=e._sink), 'ds-sink')
        b.sinks = ['ds5-mic-dn', 'ds-sink']
        self.assertIsNone(e._pick_switch_default_sink(b))
        self.assertEqual(
            e._pick_switch_default_sink(b, allow_dualsense=True), 'ds-sink')
        b.sinks = ['ds5-mic-dn']
        e._sink = 'custom-sink'
        self.assertEqual(
            e._pick_switch_default_sink(b, allow_dualsense=True),
            'custom-sink')
        b.list_error = RuntimeError('pactl list failed')
        self.assertIsNone(e._pick_switch_default_sink(b))

        # switch_default_sink requires a backend and switches away.
        self.assertIsNone(self._engine().switch_default_sink())
        fake = _RoutingFakeClock(100.0)
        e2 = self._engine(clock=fake)
        b2 = self.FakeBackend(default_sink='usb-DualSense',
                              sinks=['builtin-sink', 'usb-DualSense'])
        e2._backend = b2
        self._seed(e2, 'builtin-sink')
        self._arm(e2)
        target = e2.switch_default_sink()
        self.assertEqual(target, 'builtin-sink')
        self.assertEqual(b2.default_sink_value, 'builtin-sink')
        snap = e2._routing.snapshot()
        self.assertFalse(snap.restore_pending)
        self.assertFalse(snap.manual_dualsense)
        self.assertEqual(snap.baseline, 'builtin-sink')
        self.assertEqual(e2.status['default_sink'], 'builtin-sink')
        self.assertFalse(e2.status['default_sink_is_dualsense'])
        self.assertIsNone(e2.status['default_sink_warning'])
        self.assertFalse(e2.status['default_sink_restored'])
        self.assertFalse(e2.status['can_switch_default_sink'])

        # From the virtual mic, allow_dualsense fallback can be selected.
        e3 = self._engine()
        b3 = self.FakeBackend(default_sink='ds5-mic-dn',
                              sinks=['ds5-mic-dn', 'usb-DualSense'])
        e3._backend = b3
        self.assertEqual(e3.switch_default_sink(), 'usb-DualSense')
        snap = e3._routing.snapshot()
        self.assertTrue(snap.manual_dualsense)
        self.assertEqual(snap.baseline, '')
        self.assertTrue(e3.status['default_sink_is_dualsense'])
        self.assertIsNotNone(e3.status['default_sink_warning'])

        # Failure to set leaves None and does not pretend success.
        e4 = self._engine()
        b4 = self.FakeBackend(default_sink='usb-DualSense',
                              sinks=['builtin-sink', 'usb-DualSense'],
                              set_result=False)
        e4._backend = b4
        self.assertIsNone(e4.switch_default_sink())
        self.assertEqual(e4.status['default_sink'], '')

    def test_engine_speaker_fields_boundaries(self):
        cases = (
            ({}, {'speaker_volume': 70, 'headphone_volume': 89,
                  'audio_control': 0x30, 'audio_control2': 6}),
            ({'speaker_volume': 0}, {'speaker_volume': 0,
                                     'headphone_volume': 0}),
            ({'speaker_volume': 100, 'speaker_output': '耳机',
              'speaker_preamp': 7},
             {'speaker_volume': 100, 'headphone_volume': 127,
              'audio_control': 0, 'audio_control2': 7}),
            ({'speaker_volume': -20, 'speaker_preamp': -5},
             {'speaker_volume': 0, 'headphone_volume': 0,
              'audio_control2': 0}),
            ({'speaker_volume': 999, 'speaker_preamp': 99},
             {'speaker_volume': 100, 'headphone_volume': 127,
              'audio_control2': 7}),
            ({'speaker_volume': 'bad', 'speaker_preamp': 'bad'},
             {'speaker_volume': 70, 'headphone_volume': 89,
              'audio_control2': 6}),
            ({'speaker_volume': float('nan'),
              'speaker_preamp': float('inf')},
             {'speaker_volume': 70, 'headphone_volume': 89,
              'audio_control2': 6}),
            ({'speaker_enabled': False, 'speaker_volume': 100,
              'speaker_preamp': 7},
             {'speaker_volume': 0, 'headphone_volume': 0,
              'audio_control': 0x30, 'audio_control2': 7}),
        )
        for values, expected in cases:
            with self.subTest(values=values):
                eng = self._engine(values)
                fields = eng._speaker_fields()
                self.assertEqual(fields['valid_flag0'], 0x10 | 0x20 | 0x80)
                self.assertEqual(fields['valid_flag1'], 0x80)
                for key, value in expected.items():
                    self.assertEqual(fields[key], value, key)
        # Directly injected non-finite values exercise Engine's own finite
        # fallback (bypassing Config.load's JSON sanitisation).
        eng = self._engine({})
        eng.config.data['speaker_volume'] = float('nan')
        eng.config.data['speaker_preamp'] = float('inf')
        fields = eng._speaker_fields()
        self.assertEqual(fields['speaker_volume'], 70)
        self.assertEqual(fields['headphone_volume'], 89)
        self.assertEqual(fields['audio_control2'], 6)
        eng.config.data['speaker_volume'] = True
        eng.config.data['speaker_preamp'] = False
        fields = eng._speaker_fields()
        self.assertEqual(fields['speaker_volume'], 70)
        self.assertEqual(fields['audio_control2'], 6)


class MicStreamBoundaryTests(unittest.TestCase):
    class DetMicStream(MicStream):
        def __init__(self):
            super().__init__()
            self.decode_value = 1000
            self.seen = []

        def _decode(self, packet):
            if self._closed:
                return None
            self.seen.append(bytes(packet))
            return np.full(480, self.decode_value, dtype=np.int16)

    def test_prebuffer_underflow_resume_and_target_clamps(self):
        self.assertEqual(MicStream.PREBUFFER, 720)
        self.assertEqual(MicStream.MIN_PREBUFFER, 480)
        self.assertEqual(MicStream.MAX_PREBUFFER, 2400)
        self.assertEqual(MicStream.UNDERRUN_STEP, 240)
        self.assertEqual(MicStream.RECOVERY_STEP, 120)
        self.assertEqual(MicStream.RECOVERY_PACKETS, 50)
        self.assertEqual(MicStream.MAX_BUFFER, 4800)
        self.assertEqual(MicStream.FADE_FRAMES, 48)
        s = self.DetMicStream()
        self.assertEqual(s.target_frames, 720)
        self.assertEqual(s.buffered_frames, 0)
        self.assertEqual(s.underruns, 0)
        self.assertFalse(s.has_signal())
        for n in (0, -1, -480):
            out = s.read(n)
            self.assertEqual(out.shape, (0,))
            self.assertEqual(out.dtype, np.int16)

        s.packet(0, b'a')
        self.assertEqual(s.buffered_frames, 480)
        pre = s.read(480)
        self.assertEqual(pre.shape, (480,))
        self.assertEqual(int(np.max(np.abs(pre))), 0)
        self.assertEqual(s.buffered_frames, 480)
        self.assertEqual(s.underruns, 0)
        self.assertFalse(s._playing)

        s.packet(1, b'b')
        first = s.read(480)
        self.assertEqual(first.size, 480)
        self.assertEqual(int(first[0]), 1000)
        self.assertEqual(s.underruns, 0)
        self.assertTrue(s._playing)
        self.assertEqual(s.buffered_frames, 480)

        partial = s.read(1000)
        self.assertEqual(partial.shape, (1000,))
        self.assertEqual(s.underruns, 1)
        self.assertFalse(s._playing)
        self.assertTrue(s._fade_in)
        self.assertEqual(s.target_frames, 960)
        self.assertEqual(s.buffered_frames, 0)
        self.assertEqual(int(partial[0]), 1000)
        # Underrun fade-out only ramps the last FADE_FRAMES (432..479) before
        # the zero padding starts at index 480.
        self.assertEqual(int(partial[431]), 1000)
        self.assertEqual(int(partial[432]), 1000)
        self.assertGreater(int(partial[432]), int(partial[479]))
        self.assertEqual(int(partial[479]), 0)
        self.assertEqual(int(partial[480]), 0)
        self.assertTrue(np.all(partial[480:] == 0))

        # Rebuffer to the raised target, then resume with fade-in.
        s.packet(2, b'c')
        self.assertEqual(int(np.max(np.abs(s.read(480)))), 0)
        s.packet(3, b'd')
        resumed = s.read(480)
        self.assertEqual(resumed.size, 480)
        self.assertEqual(s.underruns, 1)
        self.assertFalse(s._fade_in)
        self.assertEqual(int(resumed[0]), 0)
        self.assertEqual(int(resumed[MicStream.FADE_FRAMES]), 1000)
        self.assertEqual(int(resumed[-1]), 1000)

        # Target clamps at MAX_PREBUFFER on underrun.
        s2 = self.DetMicStream()
        s2._target = s2.MAX_PREBUFFER
        s2._playing = True
        s2._buf = np.zeros(10, dtype=np.int16)
        s2.read(480)
        self.assertEqual(s2.underruns, 1)
        self.assertEqual(s2.target_frames, s2.MAX_PREBUFFER)
        s2._target = s2.MAX_PREBUFFER - 10
        s2._playing = True
        s2._buf = np.zeros(10, dtype=np.int16)
        s2.read(480)
        self.assertEqual(s2.target_frames, s2.MAX_PREBUFFER)

        # Recovery stops at MIN_PREBUFFER.
        s3 = self.DetMicStream()
        s3._target = s3.MIN_PREBUFFER + s3.RECOVERY_STEP
        s3._stable_packets = s3.RECOVERY_PACKETS - 1
        s3.packet(0, b'x')
        self.assertEqual(s3.target_frames, s3.MIN_PREBUFFER)
        s3._stable_packets = s3.RECOVERY_PACKETS - 1
        s3.packet(1, b'y')
        self.assertEqual(s3.target_frames, s3.MIN_PREBUFFER)
        self.assertEqual(s3.packets, 2)

    def test_buffer_cap_and_lost_packet_gap_boundaries(self):
        s = self.DetMicStream()
        for i in range(10):
            s.decode_value = i + 1
            s.packet(i, b'x')
        self.assertEqual(s.buffered_frames, s.MAX_BUFFER)
        self.assertEqual(s.dropped, 0)
        self.assertEqual(int(s._buf[0]), 1)
        self.assertEqual(int(s._buf[-1]), 10)
        s.decode_value = 11
        s.packet(10, b'x')
        self.assertEqual(s.buffered_frames, s.MAX_BUFFER)
        self.assertEqual(s.dropped, 480)
        self.assertEqual(int(s._buf[0]), 2)
        self.assertEqual(int(s._buf[-1]), 11)
        self.assertEqual(s.packets, 11)

        for gap, conceal in ((1, True), (2, True), (4, True),
                             (5, False), (255, False)):
            with self.subTest(gap=gap):
                stream = self.DetMicStream()
                stream.packet(0, b'first')
                stream.packet((gap + 1) & 0xFF, b'second')
                expected_frames = (1 + (gap if conceal else 0) + 1) * 480
                self.assertEqual(stream.buffered_frames, expected_frames)
                self.assertEqual(stream.lost, gap if conceal else 0)
                self.assertEqual(stream.seen.count(b''),
                                 gap if conceal else 0)
        # Counter wrap-around 254 -> 0 is a single lost packet.
        wrap = self.DetMicStream()
        wrap.packet(254, b'first')
        wrap.packet(0, b'second')
        self.assertEqual(wrap.lost, 1)
        self.assertEqual(wrap.buffered_frames, 3 * 480)
        self.assertEqual(wrap.seen, [b'first', b'', b'second'])

    def test_fade_edges_boundaries(self):
        stream = MicStream()
        for size in (0, 1, 2, 48, 49, 64):
            with self.subTest(size=size):
                arr = (np.arange(size, dtype=np.int16) + 10)
                original = arr.copy()
                faded_in = stream._fade_edges(arr, True)
                faded_out = stream._fade_edges(arr, False)
                np.testing.assert_array_equal(arr, original)
                self.assertEqual(faded_in.shape, arr.shape)
                self.assertEqual(faded_out.shape, arr.shape)
                if size <= 1:
                    np.testing.assert_array_equal(faded_in, arr)
                    np.testing.assert_array_equal(faded_out, arr)
                    continue
                self.assertEqual(int(faded_in[0]), 0)
                self.assertEqual(int(faded_out[-1]), 0)
                self.assertEqual(int(faded_in[-1]), int(arr[-1]))
                self.assertEqual(int(faded_out[0]), int(arr[0]))
                if size > stream.FADE_FRAMES:
                    self.assertEqual(int(faded_in[stream.FADE_FRAMES]),
                                     int(arr[stream.FADE_FRAMES]))
                    self.assertEqual(
                        int(faded_out[-stream.FADE_FRAMES - 1]),
                        int(arr[-stream.FADE_FRAMES - 1]))

    def test_close_reset_decode_errors_and_has_signal_boundaries(self):
        class FakeDecoder:
            def __init__(self):
                self.closed = 0
                self.calls = []

            def decode(self, packet):
                self.calls.append(bytes(packet))
                return np.array([[2.0, -2.0, 0.5],
                                 [2.0, -2.0, -0.5]], dtype=np.float32)

            def close(self):
                self.closed += 1

        s = self.DetMicStream()
        decoder = FakeDecoder()
        s._decoder = decoder
        s.packet(0, b'x')
        self.assertEqual(s.buffered_frames, 480)
        s.close()
        s.close()
        self.assertTrue(s._closed)
        self.assertIsNone(s._decoder)
        self.assertEqual(decoder.closed, 1)
        s.packet(1, b'x')
        self.assertEqual(s.buffered_frames, 480)
        self.assertEqual(s.packets, 2)
        s.reset()
        s.reset()
        self.assertFalse(s._closed)
        self.assertIsNone(s._decoder)
        self.assertEqual(s.buffered_frames, 0)
        self.assertEqual(s.target_frames, s.PREBUFFER)
        self.assertEqual(s.packets, 0)
        self.assertEqual(s.lost, 0)
        self.assertEqual(s.underruns, 0)
        self.assertEqual(s.dropped, 0)
        self.assertEqual(s.last_packet_at, 0.0)
        self.assertEqual(s.peak, 0.0)
        self.assertEqual(s.pcm_peak, 0.0)
        self.assertIsNone(s.decode_error)
        self.assertIsNone(s.last_error)
        self.assertFalse(s._playing)
        self.assertFalse(s._fade_in)
        s.packet(0, b'x')
        self.assertEqual(s.buffered_frames, 480)

        with mock.patch('ds5.btmic.OpusDecoder',
                        side_effect=RuntimeError('no opus')):
            err_stream = MicStream()
            err_stream.packet(0, b'x')
        self.assertEqual(err_stream.packets, 1)
        self.assertEqual(err_stream.buffered_frames, 0)
        self.assertIn('no opus', err_stream.decode_error or '')
        self.assertIn('no opus', err_stream.last_error or '')
        self.assertGreater(err_stream.last_packet_at, 0.0)
        self.assertTrue(err_stream.has_signal())
        good = FakeDecoder()
        err_stream._decoder = good
        err_stream.packet(1, b'y')
        self.assertIsNone(err_stream.decode_error)
        self.assertIsNone(err_stream.last_error)
        self.assertEqual(err_stream.buffered_frames, 3)
        self.assertEqual(int(err_stream._buf[0]), 32767)
        self.assertEqual(int(err_stream._buf[1]), -32768)
        self.assertEqual(int(err_stream._buf[2]), 0)
        # np.abs(int16) wraps -32768, so the tracked peak is 32767.0.
        self.assertEqual(err_stream.peak, 32767.0)
        self.assertEqual(err_stream.pcm_peak, 32767.0)
        err_stream.close()

        # Decoder exceptions are captured and later cleared on success.
        class RaisingDecoder:
            def decode(self, packet):
                raise RuntimeError('decode boom')

            def close(self):
                pass

        err_stream._decoder = RaisingDecoder()
        err_stream._closed = False
        err_stream.packet(2, b'z')
        self.assertIn('decode boom', err_stream.decode_error or '')
        self.assertIn('decode boom', err_stream.last_error or '')

        sig = self.DetMicStream()
        self.assertFalse(sig.has_signal(window=0.5))
        sig.last_packet_at = time.monotonic()
        self.assertTrue(sig.has_signal(window=0.5))
        sig.last_packet_at = time.monotonic() - 1.0
        self.assertFalse(sig.has_signal(window=0.5))


class EventProtocolBoundaryTests(unittest.TestCase):
    def test_decode_json_line_bad_json_nonfinite_size_and_types(self):
        for raw in (b'', b'   ', b'\n', b'{not-json}', b'{"x":',
                    b'{"x": NaN}', b'{"x": Infinity}',
                    b'{"x": -Infinity}', b'{"x":"\xff"}'):
            with self.subTest(raw=raw):
                with self.assertRaises(ProtocolError) as ctx:
                    decode_json_line(raw)
                self.assertEqual(ctx.exception.code, 'bad_json')
                self.assertTrue(ctx.exception.fatal)
        for raw in ([], '{"type":"ping"}', memoryview(b'{}'), 42):
            with self.subTest(type=type(raw).__name__):
                with self.assertRaises(ProtocolError) as ctx:
                    decode_json_line(raw)
                self.assertEqual(ctx.exception.code, 'bad_json')
                self.assertTrue(ctx.exception.fatal)
        for raw in (b'[]', b'"x"', b'1', b'null', b'true'):
            with self.assertRaises(ProtocolError) as ctx:
                decode_json_line(raw)
            self.assertEqual(ctx.exception.code, 'bad_json')
            self.assertTrue(ctx.exception.fatal)
        nested = (b'[' * 2000) + b'0' + (b']' * 2000)
        with self.assertRaises(ProtocolError) as ctx:
            decode_json_line(nested)
        self.assertEqual(ctx.exception.code, 'bad_json')
        # Exactly MAX_LINE_BYTES is accepted, one more is too_large.
        base = b'{"type":"ping"}'
        exact = base + b' ' * (MAX_LINE_BYTES - len(base))
        self.assertEqual(len(exact), MAX_LINE_BYTES)
        self.assertEqual(decode_json_line(exact), {'type': 'ping'})
        with self.assertRaises(ProtocolError) as ctx:
            decode_json_line(exact + b' ')
        self.assertEqual(ctx.exception.code, 'too_large')
        self.assertTrue(ctx.exception.fatal)

    def test_hello_and_wire_message_helpers(self):
        self.assertEqual(parse_hello({'type': 'hello', 'v': 1, 'client': 'a'}),
                         Hello(v=1, client='a'))
        self.assertEqual(parse_hello(
            {'type': 'hello', 'v': 1, 'client': 'a' * 64}).client, 'a' * 64)
        self.assertEqual(parse_hello(
            {'type': 'hello', 'v': 1, 'client': 'a/b.c_d-1'}).client,
            'a/b.c_d-1')
        for bad in ('', '.a', '-a', 'a b', 'a$', 'a' * 65, 5, None):
            with self.subTest(client=repr(bad)):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_hello({'type': 'hello', 'v': PROTOCOL_VERSION,
                                 'client': bad})
                self.assertEqual(ctx.exception.code, 'bad_request')
        for v in (0, 2, '1', 1.0, True, None):
            with self.assertRaises(ProtocolError) as ctx:
                parse_hello({'type': 'hello', 'v': v, 'client': 'a'})
            self.assertEqual(ctx.exception.code, 'bad_version')
            self.assertTrue(ctx.exception.fatal)
        with self.assertRaises(ProtocolError) as ctx:
            parse_hello({'type': 'ping', 'v': 1, 'client': 'a'})
        self.assertEqual(ctx.exception.code, 'bad_request')
        self.assertEqual(make_error('bad_request', 'why'),
                         {'type': 'error', 'code': 'bad_request', 'msg': 'why'})
        self.assertEqual(make_pong(), {'type': 'pong'})
        welcome = make_welcome(7, lease_ms=123, max_clients=3, max_line=100)
        self.assertEqual(welcome, {
            'type': 'welcome', 'v': PROTOCOL_VERSION, 'sid': 7,
            'lease_ms': 123, 'limits': {'max_clients': 3, 'max_line': 100}})
        default_welcome = make_welcome(1)
        self.assertEqual(default_welcome['lease_ms'], 1000)
        self.assertEqual(default_welcome['limits']['max_line'],
                         MAX_LINE_BYTES)
        raw = encode_json({'type': 'ping', 'text': 'hé'})
        self.assertTrue(raw.endswith(b'\n'))
        self.assertEqual(json.loads(raw.decode('utf-8')),
                         {'type': 'ping', 'text': 'hé'})
        with self.assertRaises(ValueError):
            encode_json({'value': float('nan')})
        err = ProtocolError('bad_request', 'msg', fatal=True)
        self.assertEqual((err.code, err.msg, err.fatal, str(err)),
                         ('bad_request', 'msg', True, 'msg'))

    def test_event_command_variants_bounds_and_rejections(self):
        ev = parse_command({'type': 'event', 'event': 'ui.tick'})
        self.assertEqual(ev, Event(event='ui.tick', variant='default',
                                   intensity=0.6, pan=0.0, seq=None))
        max_seq = (1 << 53) - 1
        ev2 = parse_command({'type': 'event', 'event': 'weapon.fire',
                             'variant': 'sniper', 'intensity': 9,
                             'pan': -9, 'seq': max_seq, 'extra': 1})
        self.assertEqual((ev2.event, ev2.variant, ev2.intensity, ev2.pan,
                          ev2.seq),
                         ('weapon.fire', 'sniper', 1.0, -1.0, max_seq))
        ev3 = parse_command({'type': 'event', 'event': 'impact',
                             'intensity': -5, 'pan': 5, 'seq': 0})
        self.assertEqual((ev3.intensity, ev3.pan, ev3.seq), (0.0, 1.0, 0))
        for name, variants in TRANSIENT_VARIANTS.items():
            for variant in variants:
                with self.subTest(event=name, variant=variant):
                    parsed = parse_command({'type': 'event', 'event': name,
                                            'variant': variant})
                    self.assertEqual((parsed.event, parsed.variant),
                                     (name, variant))
        for payload in (
            {'type': 'event', 'event': 'nope'},
            {'type': 'event'},
            {'type': 'event', 'event': 5},
            {'type': 'event', 'event': 'ui.tick', 'variant': 'boom'},
            {'type': 'event', 'event': 'ui.tick', 'variant': None},
            {'type': 'event', 'event': 'ambience.weather',
             'variant': 'rain'},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command(payload)
                self.assertEqual(ctx.exception.code, 'unsupported_name')
                self.assertFalse(ctx.exception.fatal)
        for field, value in (
            ('intensity', 'loud'), ('intensity', True),
            ('intensity', float('nan')), ('intensity', float('inf')),
            ('intensity', 10 ** 400), ('pan', None), ('pan', False),
            ('pan', float('-inf')), ('pan', []),
        ):
            with self.subTest(field=field, value=repr(value)):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command({'type': 'event', 'event': 'impact',
                                   field: value})
                self.assertEqual(ctx.exception.code, 'bad_request')
        for seq in (-1, True, False, 1.0, '1', None, 2 ** 53, 2 ** 53 + 1):
            with self.subTest(seq=repr(seq)):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command({'type': 'event', 'event': 'impact',
                                   'seq': seq})
                self.assertEqual(ctx.exception.code, 'bad_request')

    def test_wire_catalog_alignment_missing_vs_explicit_none_and_order(self):
        from ds5 import haptic_catalog as cat
        self.assertIs(Event, cat.Event)
        self.assertIs(Layer, cat.Layer)
        # Valid wire builders agree with parse_command for the full catalog.
        for name, variants in TRANSIENT_VARIANTS.items():
            for variant in variants:
                with self.subTest(event=name, variant=variant):
                    self.assertEqual(
                        cat.build_wire_event(event=name, variant=variant),
                        parse_command({'type': 'event', 'event': name,
                                       'variant': variant}))
        for name in ('ambience.weather', 'motion.bow_draw'):
            for variant in cat.DEFAULT_CATALOG.variants('layer', name):
                with self.subTest(layer=name, variant=variant):
                    self.assertEqual(
                        cat.build_wire_layer(
                            'amb', event=name, variant=variant),
                        parse_command({'type': 'layer', 'id': 'amb',
                                       'event': name, 'variant': variant}))
        # Omitted fields use defaults; explicit None is rejected.
        self.assertEqual(
            parse_command({'type': 'event', 'event': 'impact'}),
            cat.build_wire_event(event='impact'))
        self.assertEqual(
            parse_command({'type': 'layer', 'id': 'a', 'on': False}),
            cat.build_wire_layer('a', on=False))
        cases = (
            ({'type': 'event', 'event': 'impact', 'variant': None},
             'unsupported_name', 'unknown event variant'),
            ({'type': 'event', 'event': 'impact', 'intensity': None},
             'bad_request', 'intensity must be a finite number'),
            ({'type': 'event', 'event': 'impact', 'pan': None},
             'bad_request', 'pan must be a finite number'),
            ({'type': 'event', 'event': 'impact', 'seq': None},
             'bad_request', 'seq must be an integer in [0, 2**53-1]'),
            ({'type': 'event', 'event': 'impact', 'intensity': 10 ** 400},
             'bad_request', 'intensity must be a finite number'),
            ({'type': 'layer', 'id': 'a', 'on': False, 'event': None},
             'unsupported_name', 'unknown layer event'),
            ({'type': 'layer', 'id': 'a', 'on': False,
              'event': 'ambience.weather', 'variant': None},
             'unsupported_name', 'unknown layer variant'),
            ({'type': 'layer', 'id': 'a', 'on': False, 'variant': None},
             'unsupported_name', 'unknown layer variant'),
            ({'type': 'layer', 'id': 'a', 'on': False, 'intensity': None},
             'bad_request', 'intensity must be a finite number'),
            ({'type': 'layer', 'id': 'a', 'on': False, 'pan': None},
             'bad_request', 'pan must be a finite number'),
        )
        for payload, code, msg in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command(payload)
                self.assertEqual(
                    (ctx.exception.code, ctx.exception.msg,
                     ctx.exception.fatal), (code, msg, False))
        # Validation ordering is unchanged across event/layer commands.
        ordered = (
            ({'type': 'event', 'event': 'nope', 'intensity': 'x'},
             'unsupported_name', 'unknown event'),
            ({'type': 'event', 'event': 'impact', 'variant': 'bad',
              'intensity': 'x'}, 'unsupported_name',
             'unknown event variant'),
            ({'type': 'event', 'event': 'impact', 'intensity': 'x',
              'pan': 'y'}, 'bad_request',
             'intensity must be a finite number'),
            ({'type': 'layer', 'id': '', 'on': 'bad', 'event': 'nope'},
             'bad_request', 'invalid layer id'),
            ({'type': 'layer', 'id': 'a', 'on': 'bad', 'event': 'nope'},
             'bad_request', 'on must be a boolean'),
            ({'type': 'layer', 'id': 'a', 'on': True, 'event': 'nope',
              'variant': 'bad', 'intensity': 'x'}, 'unsupported_name',
             'unknown layer event'),
            ({'type': 'layer', 'id': 'a', 'on': True,
              'event': 'ambience.weather', 'variant': 'bad',
              'intensity': 'x'}, 'unsupported_name',
             'unknown layer variant'),
        )
        for payload, code, msg in ordered:
            with self.subTest(order=msg):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command(payload)
                self.assertEqual(
                    (ctx.exception.code, ctx.exception.msg), (code, msg))

    def test_layer_control_and_ping_boundaries(self):
        layer = parse_command({'type': 'layer', 'id': 'a' * 32,
                               'event': 'ambience.weather'})
        self.assertEqual(layer, Layer(id='a' * 32, on=True,
                                      event='ambience.weather',
                                      variant='default', intensity=0.4,
                                      pan=0.0))
        for ident in ('a.b_c-d', '_', 'Z' * 32):
            parsed = parse_command({'type': 'layer', 'id': ident, 'on': False})
            self.assertFalse(parsed.on)
            self.assertIsNone(parsed.event)
            self.assertEqual(parsed.variant, 'default')
            self.assertEqual((parsed.intensity, parsed.pan), (0.0, 0.0))
        valid_off = parse_command({
            'type': 'layer', 'id': 'amb', 'on': False,
            'event': 'ambience.weather', 'variant': 'rain'})
        self.assertFalse(valid_off.on)
        self.assertIsNone(valid_off.event)
        self.assertEqual(valid_off.variant, 'default')
        self.assertEqual((valid_off.intensity, valid_off.pan), (0.0, 0.0))
        for ident in ('', 'a' * 33, 'bad id', 'bad/id', 'bad$id', None, 5):
            with self.subTest(ident=repr(ident)):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command({'type': 'layer', 'id': ident, 'on': False})
                self.assertEqual(ctx.exception.code, 'bad_request')
        for payload in (
            {'type': 'layer', 'id': 'a', 'on': 'yes'},
            {'type': 'layer', 'id': 'a', 'on': True},
            {'type': 'layer', 'id': 'a', 'on': True, 'event': 'nope'},
            {'type': 'layer', 'id': 'a', 'on': True,
             'event': 'ambience.weather', 'variant': 'nope'},
            {'type': 'layer', 'id': 'a', 'on': False, 'event': 'nope'},
            {'type': 'layer', 'id': 'a', 'on': False,
             'event': 'ambience.weather', 'variant': 'nope'},
            {'type': 'layer', 'id': 'a', 'on': False, 'variant': 'rain'},
            {'type': 'layer', 'id': 'a', 'on': False, 'variant': None},
            {'type': 'layer', 'id': 'a', 'on': True,
             'event': 'ambience.weather', 'intensity': 'loud'},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ProtocolError):
                    parse_command(payload)
        layer_clamped = parse_command({
            'type': 'layer', 'id': 'bow', 'on': True,
            'event': 'motion.bow_draw', 'variant': 'taut',
            'intensity': 7, 'pan': -4})
        self.assertEqual((layer_clamped.intensity, layer_clamped.pan),
                         (1.0, -1.0))
        self.assertEqual(parse_command({'type': 'control', 'op': 'clear'}),
                         Control('clear'))
        self.assertEqual(parse_command({'type': 'ping'}), Ping())
        for payload in (
            {'type': 'control'},
            {'type': 'control', 'op': 'reset'},
            {'type': 'control', 'op': True},
            {'type': 'bogus'},
            {'type': None},
            {},
            {'type': 'event', 'event': 'impact', 'intensity': None},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command(payload)
                self.assertEqual(ctx.exception.code, 'bad_request')
        with self.assertRaises(ProtocolError) as ctx:
            parse_command([])
        self.assertEqual(ctx.exception.code, 'bad_request')


class EventInboxBoundaryTests(unittest.TestCase):
    def test_capacity_overflow_clear_and_drain_boundaries(self):
        for bad in (0, -1, -100, 'x'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    EventInbox(maxsize=bad)
        inbox = EventInbox(maxsize=1)
        self.assertEqual(inbox.maxsize, 1)
        self.assertTrue(inbox.empty())
        self.assertEqual(inbox.qsize(), 0)
        self.assertEqual(inbox.dropped, 0)
        self.assertFalse(inbox.put_detailed(1, Ping()))
        self.assertEqual(inbox.qsize(), 1)
        self.assertEqual(inbox.dropped, 0)
        self.assertTrue(inbox.put_detailed(2, Control('clear')))
        self.assertEqual(inbox.qsize(), 1)
        self.assertEqual(inbox.dropped, 1)
        self.assertTrue(inbox.put(3, SessionClosed()))
        self.assertEqual(inbox.dropped, 2)
        for bad_max in (0, -1, None, 'bad'):
            self.assertEqual(inbox.drain(bad_max), [])
        self.assertEqual(inbox.qsize(), 1)
        drained = inbox.drain('10')
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0][0], 3)
        self.assertIsInstance(drained[0][1], SessionClosed)
        self.assertEqual(inbox.drain(10), [])
        self.assertTrue(inbox.empty())

        self.assertTrue(inbox.put_close(9))
        self.assertEqual(inbox.qsize(), 1)
        inbox.clear()
        self.assertTrue(inbox.empty())
        self.assertEqual(inbox.qsize(), 0)
        self.assertEqual(inbox.dropped, 2)
        self.assertEqual(inbox.drain(10), [])
        self.assertFalse(inbox.put_detailed(1, Ping()))
        self.assertEqual(inbox.dropped, 2)


class HapticSynthBoundaryTests(unittest.TestCase):
    @staticmethod
    def _event(name='ui.tick', variant='move', intensity=1.0, pan=0.0):
        return Event(event=name, variant=variant, intensity=intensity,
                     pan=pan)

    @staticmethod
    def _layer(ident, on=True, event='ambience.weather', variant='rain',
               intensity=0.5, pan=0.0):
        return Layer(id=ident, on=on,
                     event=event if on else None,
                     variant=variant if on else 'default',
                     intensity=intensity if on else 0.0,
                     pan=pan if on else 0.0)

    def test_voice_cap_and_mute_output_boundaries(self):
        synth = HapticSynth()
        self.assertEqual(synth.status(), {'voices': 0, 'layers': 0,
                                          'dropped': 0})
        with self.assertRaises(ValueError):
            HapticSynth(rate=0)
        with self.assertRaises(ValueError):
            HapticSynth(rate=-1)
        for bad_n in (-1, 'x'):
            with self.assertRaises(ValueError):
                synth.process(bad_n)
        zero_l, zero_r = synth.process(0)
        self.assertEqual(zero_l.shape, (0,))
        self.assertEqual(synth.sample_pos, 0)

        # Unknown events, zero intensity, and malformed commands are ignored.
        synth.handle_event(1, self._event('no.such.event', 'default'))
        synth.handle_event(1, self._event('ui.tick', 'move', intensity=0.0))
        synth.handle_event(1, object())
        self.assertFalse(synth.active())
        self.assertEqual(synth.status()['dropped'], 0)
        z_l, z_r = synth.process(HOP)
        np.testing.assert_array_equal(z_l, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(z_r, np.zeros(HOP, dtype=np.float32))

        for i in range(MAX_VOICES):
            synth.handle_event(1, self._event('ui.tick', 'move', 1.0,
                                              pan=0.0))
        self.assertEqual(synth.status()['voices'], MAX_VOICES)
        self.assertEqual(synth.status()['dropped'], 0)
        synth.handle_event(1, self._event('ui.tick', 'move', 1.0, pan=0.0))
        self.assertEqual(synth.status()['voices'], MAX_VOICES)
        self.assertEqual(synth.status()['dropped'], 1)
        wl, wr = synth.process(HOP)
        self.assertTrue(np.all(np.isfinite(wl)))
        self.assertTrue(np.all(np.isfinite(wr)))
        self.assertLessEqual(float(np.max(np.abs(wl))), MAX_VOICES * 1.05)
        self.assertLessEqual(float(np.max(np.abs(wr))), MAX_VOICES * 1.05)
        synth.clear_all()
        self.assertFalse(synth.active())
        self.assertEqual(synth.status()['voices'], 0)

        # Single-event bound for a representative loud recipe.
        bounded = HapticSynth()
        bounded.handle_event(1, self._event('weapon.fire', 'pistol', 1.0, 0.0))
        while bounded.active():
            wl, wr = bounded.process(HOP)
            self.assertTrue(np.all(np.isfinite(wl)))
            self.assertTrue(np.all(np.isfinite(wr)))
            self.assertLessEqual(float(np.max(np.abs(wl))), 1.05)
            self.assertLessEqual(float(np.max(np.abs(wr))), 1.05)

    def test_layer_caps_eviction_lease_expiry_and_clear(self):
        synth = HapticSynth()
        for i in range(MAX_LAYERS_PER_SESSION):
            synth.handle_layer(
                1, self._layer(f'l{i}'), lease_ms=5000)
        self.assertEqual(synth.layer_count, MAX_LAYERS_PER_SESSION)
        self.assertEqual(synth.status()['dropped'], 0)
        synth.handle_layer(1, self._layer('overflow'), lease_ms=5000)
        self.assertEqual(synth.status()['dropped'], 1)
        self.assertEqual(synth.layer_count, MAX_LAYERS_PER_SESSION)

        for i in range(MAX_LAYERS_PER_SESSION):
            synth.handle_layer(2, self._layer(f's2-{i}'), lease_ms=5000)
        self.assertEqual(synth.layer_count, MAX_LAYERS)
        self.assertEqual(synth.status()['dropped'], 1)
        synth.handle_layer(3, self._layer('s3-0'), lease_ms=5000)
        self.assertEqual(synth.status()['dropped'], 2)
        self.assertEqual(synth.layer_count, MAX_LAYERS)

        # Releasing one layer allows its fading slot to be evicted by a new
        # active layer without increasing capacity.
        synth.handle_layer(1, self._layer('l0', on=False))
        synth.handle_layer(3, self._layer('s3-1'), lease_ms=5000)
        self.assertEqual(synth.status()['dropped'], 2)
        self.assertEqual(synth.layer_count, MAX_LAYERS)

        # Lease expiry fades out and clears well within one second.
        exp = HapticSynth()
        exp.handle_layer(1, self._layer('rain'), lease_ms=50)
        self.assertTrue(exp.has_active_layers())
        for _ in range(6):
            exp.process(HOP)
        self.assertTrue(exp.has_active_layers())  # fading
        inactive_at = None
        for _ in range(60):
            exp.process(HOP)
            if not exp.active():
                inactive_at = exp.sample_pos
                break
        self.assertIsNotNone(inactive_at)
        self.assertEqual(exp.layer_count, 0)
        z_l, z_r = exp.process(HOP)
        np.testing.assert_array_equal(z_l, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(z_r, np.zeros(HOP, dtype=np.float32))

        # lease_ms=0 expires immediately and clears on the first process.
        zero = HapticSynth()
        zero.handle_layer(1, self._layer('zero'), lease_ms=0)
        zero.handle_layer(1, self._layer('zero'), lease_ms=-50)
        zero.process(HOP)
        self.assertFalse(zero.active())
        self.assertEqual(zero.layer_count, 0)
        # Invalid/omitted lease values are sanitized.
        odd = HapticSynth()
        odd.handle_layer(1, self._layer('nan'), lease_ms=float('nan'))
        odd.handle_layer(1, self._layer('str'), lease_ms='bad')
        self.assertEqual(odd.layer_count, 2)

        # Session-scoped clear removes only matching voices/layers.
        iso = HapticSynth()
        iso.handle_layer(1, self._layer('a1'), lease_ms=5000)
        iso.handle_layer(2, self._layer('a2', event='motion.bow_draw',
                                        variant='taut'), lease_ms=5000)
        iso.handle_event(101, self._event('weapon.fire', 'rifle', 1.0, -1.0))
        iso.handle_event(202, self._event('combat.hit', 'heavy', 1.0, 1.0))
        for _ in range(2):
            iso.process(HOP)
        self.assertEqual(iso.layer_count, 2)
        self.assertEqual(iso.status()['voices'], 2)
        iso.clear_session(101)
        self.assertEqual(iso.status()['voices'], 1)
        self.assertEqual(iso.layer_count, 2)
        iso.clear_session(999)
        self.assertEqual(iso.layer_count, 2)
        iso.clear_session(1)
        self.assertEqual(iso.layer_count, 1)
        iso.clear_all()
        self.assertFalse(iso.active())
        self.assertEqual(iso.status()['voices'], 0)
        self.assertEqual(iso.status()['layers'], 0)
        l, r = iso.process(HOP)
        np.testing.assert_array_equal(l, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(r, np.zeros(HOP, dtype=np.float32))

        # Zero-intensity layers stay active but output silence.
        mute = HapticSynth()
        mute.handle_layer(1, self._layer('mute', intensity=0.0), lease_ms=5000)
        self.assertTrue(mute.has_active_layers())
        for _ in range(5):
            l, r = mute.process(HOP)
            self.assertTrue(np.all(np.isfinite(l)))
            self.assertTrue(np.all(np.isfinite(r)))
            self.assertLessEqual(float(np.max(np.abs(l))), 1e-6)
            self.assertLessEqual(float(np.max(np.abs(r))), 1e-6)


class HapticMixerBoundaryTests(unittest.TestCase):
    class FakeInbox:
        def __init__(self, items=None, with_clear=True):
            self.items = list(items or [])
            self.dropped = 0
            self.drain_calls = []
            self.clear_calls = 0
            if with_clear:
                self.clear = self._clear

        def _clear(self):
            self.clear_calls += 1
            self.items.clear()

        def push(self, sid, cmd):
            self.items.append((sid, cmd))

        def drain(self, max_items=64):
            self.drain_calls.append(max_items)
            batch = self.items[:max_items]
            del self.items[:max_items]
            return batch

        def __len__(self):
            return len(self.items)

    @staticmethod
    def _event(seq=1):
        return Event(event='ui.tick', variant='move', intensity=1.0,
                     pan=0.0, seq=seq)

    @staticmethod
    def _layer(on=True):
        return Layer(id='rain', on=on,
                     event='ambience.weather' if on else None,
                     variant='rain' if on else 'default',
                     intensity=0.8 if on else 0.0,
                     pan=0.0 if on else 0.0)

    def test_idle_passthrough_disabled_zero_and_burst_cap(self):
        inbox = self.FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        rng = np.random.default_rng(7)
        for _ in range(5):
            left = rng.uniform(-0.5, 0.5, HOP).astype(np.float32)
            right = rng.uniform(-0.5, 0.5, HOP).astype(np.float32)
            out_l, out_r = mixer.process(left, right, enabled=True)
            np.testing.assert_array_equal(out_l, left)
            np.testing.assert_array_equal(out_r, right)
        self.assertEqual(mixer.duck, 1.0)

        # Disabled mode zeroes output, drops queued work, and resets duck.
        for i in range(4):
            inbox.push(1, self._event(i))
        inbox.push(1, self._layer())
        left = np.full(HOP, 0.4, dtype=np.float32)
        right = np.full(HOP, -0.4, dtype=np.float32)
        out_l, out_r = mixer.process(left, right, enabled=False)
        np.testing.assert_array_equal(out_l, np.zeros_like(left))
        np.testing.assert_array_equal(out_r, np.zeros_like(right))
        self.assertEqual(len(inbox), 0)
        self.assertEqual(mixer.duck, 1.0)
        self.assertFalse(mixer.synth.active())
        self.assertEqual(mixer.status()['events'], 0)
        self.assertEqual(mixer.status()['layers'], 0)

        # Per-block event cap is two; excess events are counted as dropped.
        inbox2 = self.FakeInbox()
        mixer2 = HapticMixer(inbox=inbox2)
        for i in range(5):
            inbox2.push(1, self._event(i))
        z = np.zeros(HOP, dtype=np.float32)
        out_l, out_r = mixer2.process(z, z, enabled=True)
        self.assertTrue(np.all(np.isfinite(out_l)))
        self.assertTrue(np.all(np.isfinite(out_r)))
        self.assertLessEqual(float(np.max(np.abs(out_l))), 0.950001)
        st = mixer2.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['dropped_events'], 3)
        self.assertEqual(st['inbox_dropped'], 0)
        self.assertEqual(len(inbox2), 0)
        self.assertEqual(mixer2.synth.status()['voices'], 2)

        # Loud input plus events always stays within the 0.95 ceiling.
        loud_l = np.ones(HOP, dtype=np.float32)
        loud_r = -np.ones(HOP, dtype=np.float32)
        out_l, out_r = mixer2.process(loud_l, loud_r, enabled=True)
        self.assertTrue(np.all(np.isfinite(out_l)))
        self.assertTrue(np.all(np.isfinite(out_r)))
        self.assertLessEqual(float(np.max(np.abs(out_l))), 0.950001)
        self.assertLessEqual(float(np.max(np.abs(out_r))), 0.950001)

        # Empty input shapes are preserved.
        e = np.zeros(0, dtype=np.float32)
        out_l, out_r = mixer2.process(e, e, enabled=True)
        self.assertEqual(out_l.shape, (0,))
        self.assertEqual(out_r.shape, (0,))

    def test_layer_duck_recovery_and_clear_session_commands(self):
        inbox = self.FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        inbox.push(3, self._layer(on=True))
        t = np.arange(HOP, dtype=np.float32) / RATE
        tone_l = (0.5 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
        tone_r = (0.5 * np.sin(2 * np.pi * 550.0 * t)).astype(np.float32)
        for _ in range(20):
            out_l, out_r = mixer.process(tone_l, tone_r, enabled=True)
            self.assertTrue(np.all(np.isfinite(out_l)))
            self.assertTrue(np.all(np.isfinite(out_r)))
            self.assertLessEqual(float(np.max(np.abs(out_l))), 0.950001)
            self.assertLessEqual(float(np.max(np.abs(out_r))), 0.950001)
        self.assertTrue(mixer.synth.has_active_layers())
        self.assertLess(mixer.duck, 0.3)
        self.assertEqual(mixer.status()['layers'], 1)

        inbox.push(3, self._layer(on=False))
        z = np.zeros(HOP, dtype=np.float32)
        for _ in range(260):
            mixer.process(z, z, enabled=True)
        self.assertFalse(mixer.synth.active())
        self.assertEqual(mixer.duck, 1.0)
        self.assertEqual(mixer.status()['duck'], 1.0)
        # Idle path is bit-exact passthrough again.
        out_l, out_r = mixer.process(tone_l, tone_r, enabled=True)
        np.testing.assert_array_equal(out_l, tone_l)
        np.testing.assert_array_equal(out_r, tone_r)

        # Control clear and SessionClosed both clear and count.
        inbox2 = self.FakeInbox()
        mixer2 = HapticMixer(inbox=inbox2)
        inbox2.push(4, Control('clear'))
        inbox2.push(5, SessionClosed())
        out_l, out_r = mixer2.process(z, z, enabled=True)
        np.testing.assert_array_equal(out_l, z)
        np.testing.assert_array_equal(out_r, z)
        st = mixer2.status()
        self.assertEqual(st['sessions_cleared'], 2)
        self.assertFalse(mixer2.synth.active())

        # discard_pending drops queued items without touching counters.
        inbox3 = self.FakeInbox()
        mixer3 = HapticMixer(inbox=inbox3)
        inbox3.push(1, self._event(1))
        mixer3.process(z, z, enabled=True)
        events_before = mixer3.status()['events']
        inbox3.push(1, self._event(2))
        inbox3.push(1, self._layer())
        mixer3.clear()
        self.assertEqual(len(inbox3), 0)
        self.assertFalse(mixer3.synth.active())
        self.assertEqual(mixer3.duck, 1.0)
        self.assertEqual(mixer3.status()['events'], events_before)
        out_l, out_r = mixer3.process(z, z, enabled=True)
        np.testing.assert_array_equal(out_l, z)
        np.testing.assert_array_equal(out_r, z)


class _WireClient:
    def __init__(self, port, timeout=2.0):
        self.sock = socket.create_connection(('127.0.0.1', port),
                                             timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = bytearray()

    def close(self):
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def send_raw(self, data):
        if isinstance(data, str):
            data = data.encode('utf-8')
        self.sock.sendall(data)

    def send_obj(self, obj):
        raw = json.dumps(obj, separators=(',', ':')).encode('utf-8') + b'\n'
        self.send_raw(raw)

    def recv_line(self, timeout=2.0):
        deadline = time.monotonic() + timeout
        while True:
            newline = self._buf.find(b'\n')
            if newline >= 0:
                raw = bytes(self._buf[:newline])
                del self._buf[:newline + 1]
                return json.loads(raw.decode('utf-8'))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('timed out waiting for JSON line')
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout as exc:
                raise TimeoutError('timed out waiting for JSON line') from exc
            except (ConnectionResetError, BrokenPipeError) as exc:
                raise EOFError('connection closed') from exc
            if not chunk:
                raise EOFError('connection closed')
            self._buf.extend(chunk)

    def expect_eof(self, timeout=2.0):
        deadline = time.monotonic() + timeout
        while True:
            if self._buf:
                raise AssertionError(
                    f'unexpected buffered data: {bytes(self._buf)!r}')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError('timed out waiting for connection close')
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(1024)
            except socket.timeout as exc:
                raise AssertionError(
                    'timed out waiting for connection close') from exc
            except (ConnectionResetError, BrokenPipeError):
                return
            if not chunk:
                return
            raise AssertionError(f'unexpected data before close: {chunk!r}')


class EventServerBoundaryTests(unittest.TestCase):
    def _start(self, **kwargs):
        inbox = kwargs.pop('inbox', None)
        if inbox is None:
            inbox = EventInbox()
        server = EventServer(inbox, port=0, **kwargs)
        ok = server.start()
        self.assertTrue(ok, server.status())
        self.addCleanup(server.stop)
        return inbox, server

    def _client(self, server, timeout=2.0):
        conn = _WireClient(server.port, timeout=timeout)
        self.addCleanup(conn.close)
        return conn

    def _hello(self, conn, name='boundary-client'):
        conn.send_obj({'type': 'hello', 'v': PROTOCOL_VERSION,
                       'client': name})
        msg = conn.recv_line()
        self.assertEqual(msg.get('type'), 'welcome')
        self.assertEqual(msg.get('v'), PROTOCOL_VERSION)
        return msg

    def _wait_items(self, inbox, predicate, timeout=1.5):
        collected = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            batch = inbox.drain(64)
            if batch:
                collected.extend(batch)
                if predicate(collected):
                    return collected
            time.sleep(0.01)
        self.fail(f'timed out waiting for inbox items; got {collected!r}')

    def _wait_status(self, server, predicate, timeout=1.5):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = server.status()
            if predicate(last):
                return last
            time.sleep(0.01)
        self.fail(f'timed out waiting for status; last={last!r}')

    def test_handshake_and_heartbeat_timeouts(self):
        _, server = self._start(hello_timeout=0.15, heartbeat_timeout=0.25)
        first = self._client(server, timeout=1.0)
        t0 = time.monotonic()
        first.expect_eof(timeout=1.5)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.5)
        self.assertGreaterEqual(elapsed, 0.05)

        second = self._client(server, timeout=1.0)
        self._hello(second)
        t0 = time.monotonic()
        second.expect_eof(timeout=1.5)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.5)
        self.assertGreaterEqual(elapsed, 0.1)

    def test_max_clients_limit_and_disconnect_close_marker(self):
        inbox, server = self._start(max_clients=1)
        first = self._client(server, timeout=1.0)
        sid = self._hello(first)['sid']
        self.assertEqual(sid, 1)
        second = self._client(server, timeout=1.0)
        err = second.recv_line()
        self.assertEqual(err.get('type'), 'error')
        self.assertEqual(err.get('code'), 'rate_limited')
        second.expect_eof(timeout=1.0)
        st = self._wait_status(
            server, lambda s: s['clients'] == 1 and s['errors'] >= 1)
        self.assertEqual(st['clients'], 1)
        first.send_obj({'type': 'ping'})
        self.assertEqual(first.recv_line(), {'type': 'pong'})
        first.close()
        items = self._wait_items(
            inbox,
            lambda got: any(s == sid and isinstance(c, SessionClosed)
                            for s, c in got))
        self.assertEqual(
            [s for s, c in items if isinstance(c, SessionClosed)], [sid])
        self._wait_status(server, lambda s: s['clients'] == 0)

    def test_event_rate_limit_burst_and_limits(self):
        inbox, server = self._start(
            event_rate_hz=5, event_burst=2, send_rate_limit_per_s=100.0)
        conn = self._client(server, timeout=1.5)
        sid = self._hello(conn)['sid']
        payload = b''.join(
            json.dumps({'type': 'event', 'event': 'ui.tick',
                        'variant': 'move', 'intensity': 0.5, 'pan': 0.0,
                        'seq': i}, separators=(',', ':')).encode('utf-8')
            + b'\n' for i in range(5))
        conn.send_raw(payload)
        errors = [conn.recv_line() for _ in range(3)]
        self.assertEqual([e.get('type') for e in errors], ['error'] * 3)
        self.assertEqual([e.get('code') for e in errors],
                         ['rate_limited'] * 3)
        items = self._wait_items(inbox, lambda got: len(got) >= 2)
        self.assertEqual(len(items), 2)
        self.assertTrue(all(s == sid for s, _ in items))
        self.assertTrue(all(isinstance(c, Event) for _, c in items))
        self.assertEqual(sorted(c.seq for _, c in items), [0, 1])
        st = self._wait_status(
            server,
            lambda s: s['received'] >= 2 and s['rate_limited'] >= 3)
        self.assertEqual(st['received'], 2)
        self.assertGreaterEqual(st['rate_limited'], 3)
        self.assertGreaterEqual(st['drops'], 3)
        # Rate limits do not close the connection.
        conn.send_obj({'type': 'ping'})
        self.assertEqual(conn.recv_line(), {'type': 'pong'})

        # Exactly MAX_LINE_BYTES is accepted; one byte more is fatal.
        exact_conn = self._client(server, timeout=1.5)
        self._hello(exact_conn, 'line-limit')
        base = b'{"type":"ping"}'
        exact = base + b' ' * (MAX_LINE_BYTES - len(base))
        exact_conn.send_raw(exact + b'\n')
        self.assertEqual(exact_conn.recv_line(), {'type': 'pong'})

        over_conn = self._client(server, timeout=1.5)
        self._hello(over_conn, 'over-limit')
        over_conn.send_raw(b'x' * (MAX_LINE_BYTES + 1))
        too_large = over_conn.recv_line()
        self.assertEqual(too_large.get('type'), 'error')
        self.assertEqual(too_large.get('code'), 'too_large')
        over_conn.expect_eof(timeout=1.5)

        bad_conn = self._client(server, timeout=1.5)
        self._hello(bad_conn, 'bad-json')
        bad_conn.send_raw(b'{not-json}\n')
        bad = bad_conn.recv_line()
        self.assertEqual(bad.get('type'), 'error')
        self.assertEqual(bad.get('code'), 'bad_json')
        bad_conn.expect_eof(timeout=1.5)

        nan_conn = self._client(server, timeout=1.5)
        self._hello(nan_conn, 'nonfinite')
        nan_conn.send_raw(
            b'{"type":"event","event":"impact","intensity":NaN}\n')
        nan = nan_conn.recv_line()
        self.assertEqual(nan.get('type'), 'error')
        self.assertEqual(nan.get('code'), 'bad_json')
        nan_conn.expect_eof(timeout=1.5)

        unknown_conn = self._client(server, timeout=1.5)
        self._hello(unknown_conn, 'unknown-event')
        unknown_conn.send_obj({'type': 'event', 'event': 'no.such.event'})
        unknown = unknown_conn.recv_line()
        self.assertEqual(unknown.get('type'), 'error')
        self.assertEqual(unknown.get('code'), 'unsupported_name')
        unknown_conn.send_obj({'type': 'ping'})
        self.assertEqual(unknown_conn.recv_line(), {'type': 'pong'})

    def test_stop_releases_port_clients_inbox_and_threads(self):
        inbox, server = self._start(hello_timeout=1.0, heartbeat_timeout=2.0)
        port = server.port
        c1 = self._client(server, timeout=1.0)
        sid1 = self._hello(c1, 'one')['sid']
        c2 = self._client(server, timeout=1.0)
        sid2 = self._hello(c2, 'two')['sid']
        c1.send_obj({'type': 'ping'})
        self.assertEqual(c1.recv_line(), {'type': 'pong'})
        server.stop()
        st = server.status()
        self.assertFalse(st['running'])
        self.assertEqual(st['clients'], 0)
        c1.expect_eof(timeout=1.0)
        c2.expect_eof(timeout=1.0)
        items = self._wait_items(
            inbox,
            lambda got: ({s for s, c in got
                          if isinstance(c, SessionClosed)} >= {sid1, sid2}))
        closes = [s for s, c in items if isinstance(c, SessionClosed)]
        self.assertEqual(sorted(closes), [sid1, sid2])
        deadline = time.monotonic() + 1.0
        alive = []
        while time.monotonic() < deadline:
            alive = [t for t in threading.enumerate()
                     if t.is_alive() and (
                         t.name == 'event-server-accept'
                         or t.name.startswith('event-client-'))]
            if not alive:
                break
            time.sleep(0.01)
        self.assertEqual(alive, [])
        probe = None
        try:
            probe = socket.create_connection(('127.0.0.1', port),
                                             timeout=0.3)
            self.fail('port still accepting after stop')
        except OSError:
            pass
        finally:
            if probe is not None:
                probe.close()
        # Repeated stop is harmless and emits no duplicate close markers.
        server.stop()
        time.sleep(0.02)
        extra = inbox.drain(64)
        self.assertFalse(any(isinstance(c, SessionClosed)
                             for _, c in extra))
        inbox.put(1, Ping())
        inbox.clear()
        self.assertTrue(inbox.empty())


class SimulationBoundaryTests(unittest.TestCase):
    def test_simulated_minute_random_events_audio_layers_and_reset(self):
        threads_before = {t.ident for t in threading.enumerate()}
        rng = np.random.default_rng(20261222)
        inbox = EventInbox(maxsize=512)
        synth = HapticSynth()
        mixer = HapticMixer(inbox, synth)
        names = list(TRANSIENT_VARIANTS)
        sessions = (1, 2, 3)
        total_events = 1000
        total_blocks = 6000  # 60 s at 10 ms per block
        sent = 0
        layer_cmds = 0
        clears = 0
        max_abs = 0.0
        last_layer = None

        for block in range(total_blocks):
            if block % 5 == 0 and sent < total_events:
                name = names[sent % len(names)]
                variants = TRANSIENT_VARIANTS[name]
                variant = variants[(sent // len(names)) % len(variants)]
                inbox.put(
                    sessions[sent % len(sessions)],
                    Event(event=name, variant=variant,
                          intensity=float(rng.uniform(0.05, 1.0)),
                          pan=float(rng.uniform(-1.0, 1.0)), seq=sent))
                sent += 1
            if block % 300 == 0:
                idx = block // 300
                if last_layer is not None:
                    inbox.put(
                        last_layer[0],
                        Layer(id=last_layer[1], on=False, event=None,
                              variant='default', intensity=0.0, pan=0.0))
                    layer_cmds += 1
                session = sessions[idx % len(sessions)]
                ident = f'layer{idx % 4}'
                if idx % 2 == 0:
                    ev, var = 'ambience.weather', 'rain'
                else:
                    ev, var = 'motion.bow_draw', 'taut'
                inbox.put(
                    session,
                    Layer(id=ident, on=True, event=ev, variant=var,
                          intensity=0.4, pan=0.0))
                layer_cmds += 1
                last_layer = (session, ident)
            if block % 900 == 450:
                inbox.put(sessions[(block // 900) % len(sessions)],
                          Control('clear'))
                clears += 1

            t = np.arange(HOP, dtype=np.float32) / RATE
            amp = 0.1 + 0.2 * float(rng.random())
            freq_l = 180.0 + (block % 13) * 20.0
            freq_r = 240.0 + (block % 11) * 15.0
            left = (amp * np.sin(2.0 * np.pi * freq_l * t)).astype(np.float32)
            right = (amp * np.cos(2.0 * np.pi * freq_r * t)).astype(np.float32)
            out_l, out_r = mixer.process(left, right, enabled=True)
            if (out_l.shape != left.shape or out_r.shape != right.shape
                    or out_l.dtype != np.float32
                    or out_r.dtype != np.float32):
                self.fail(f'bad output shape/dtype at block {block}')
            if not (np.all(np.isfinite(out_l)) and np.all(np.isfinite(out_r))):
                self.fail(f'non-finite output at block {block}')
            peak = max(float(np.max(np.abs(out_l))),
                       float(np.max(np.abs(out_r))))
            if peak > max_abs:
                max_abs = peak
            if peak > 0.950001:
                self.fail(f'output bound exceeded at block {block}: {peak}')

        self.assertEqual(sent, total_events)
        self.assertEqual(layer_cmds, 39)
        self.assertEqual(clears, 7)
        self.assertLessEqual(max_abs, 0.950001)
        self.assertGreater(max_abs, 0.0)

        if last_layer is not None:
            inbox.put(last_layer[0],
                      Layer(id=last_layer[1], on=False, event=None,
                            variant='default', intensity=0.0, pan=0.0))
            layer_cmds += 1
        z = np.zeros(HOP, dtype=np.float32)
        for _ in range(260):
            out_l, out_r = mixer.process(z, z, enabled=True)
            self.assertTrue(np.all(np.isfinite(out_l)))
            self.assertTrue(np.all(np.isfinite(out_r)))
            self.assertLessEqual(float(np.max(np.abs(out_l))), 0.950001)
            self.assertLessEqual(float(np.max(np.abs(out_r))), 0.950001)
        self.assertFalse(synth.active())
        self.assertEqual(synth.status()['voices'], 0)
        self.assertEqual(synth.status()['layers'], 0)
        self.assertEqual(mixer.duck, 1.0)
        st = mixer.status()
        self.assertEqual(st['events'], total_events)
        self.assertEqual(st['dropped_events'], 0)
        self.assertEqual(st['events'] + st['dropped_events'], total_events)
        self.assertEqual(st['layers'], layer_cmds)
        self.assertEqual(st['sessions_cleared'], clears)

        # Pending work is dropped on reset, with no stale queue/synth/duck and
        # no new background threads left behind.
        for i in range(20):
            inbox.put(1, Event('ui.tick', 'move', 0.5, 0.0, seq=i))
        inbox.put(1, Layer(id='pending', on=True,
                           event='ambience.weather', variant='wind',
                           intensity=0.5, pan=0.0))
        inbox.put(1, Control('clear'))
        mixer.clear()
        self.assertTrue(inbox.empty())
        self.assertEqual(inbox.qsize(), 0)
        self.assertEqual(inbox.dropped, 0)
        self.assertFalse(synth.active())
        self.assertEqual(synth.status()['voices'], 0)
        self.assertEqual(synth.status()['layers'], 0)
        self.assertEqual(mixer.duck, 1.0)
        out_l, out_r = mixer.process(z, z, enabled=True)
        np.testing.assert_array_equal(out_l, z)
        np.testing.assert_array_equal(out_r, z)
        new_threads = [
            t for t in threading.enumerate()
            if t.is_alive() and t.ident not in threads_before
        ]
        self.assertEqual(new_threads, [])


if __name__ == '__main__':
    unittest.main()
