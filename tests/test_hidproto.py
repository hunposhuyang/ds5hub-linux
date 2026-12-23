import sys
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import hidproto as hp
from ds5 import triggers as tr


def ref_crc32(seed, data):
    """Bit-by-bit reflected CRC32-0xEDB88320, init/xorout 0xFFFFFFFF, seed first."""
    raw = bytes(data)
    msg = bytes((seed,)) + raw[:-4]
    crc = 0xFFFFFFFF
    for byte in msg:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xEDB88320 if crc & 1 else 0)
    return ((~crc) & 0xFFFFFFFF).to_bytes(4, 'little')


class TestCRC32(unittest.TestCase):
    def test_reference_matches_zlib_and_implementation(self):
        vectors = [
            (0xA1, 64),
            (0xA2, 78),
            (0xA3, 64),
            (0x53, 64),
            (0xA2, 398),
            (0x00, 17),
            (0xFF, 5),
        ]
        for seed, length in vectors:
            data = bytes((i * 37 + length) & 0xFF for i in range(length))
            expected = ref_crc32(seed, data)
            fast = (zlib.crc32(bytes((seed,)) + data[:-4]) & 0xFFFFFFFF).to_bytes(4, 'little')
            self.assertEqual(hp.crc32_for(seed, data), expected)
            self.assertEqual(hp.crc32_for(seed, data), fast)

    def test_known_kernel_style_vectors(self):
        self.assertEqual(hp.crc32_for(0xA2, bytes(range(78))), bytes.fromhex('d78a7737'))
        self.assertEqual(hp.crc32_for(0xA1, bytes(range(64))), bytes.fromhex('21196f24'))
        self.assertEqual(hp.crc32_for(0xA3, bytes(range(64))), bytes.fromhex('5f83f5df'))
        self.assertEqual(hp.crc32_for(0x53, bytes(range(64))), bytes.fromhex('76bfb4f6'))
        self.assertEqual(hp.crc32_for(0xA2, bytes((i * 7) & 0xFF for i in range(398))),
                         bytes.fromhex('ca57d253'))

    def test_short_data_rejected(self):
        with self.assertRaises(ValueError):
            hp.crc32_for(0xA1, b'\x01\x02\x03')


class TestUsbOutput(unittest.TestCase):
    def test_constants_and_sizes(self):
        self.assertEqual((hp.USB_INPUT_ID, hp.USB_INPUT_SIZE), (0x01, 64))
        self.assertEqual((hp.USB_OUTPUT_ID, hp.USB_OUTPUT_SIZE), (0x02, 63))
        self.assertEqual((hp.BT_INPUT_ID, hp.BT_INPUT_SIZE), (0x31, 78))
        self.assertEqual((hp.BT_OUTPUT_ID, hp.BT_OUTPUT_SIZE), (0x31, 78))
        self.assertEqual((hp.BT_STREAM_ID, hp.BT_STREAM_SIZE), (0x36, 398))

    def test_empty_build_is_noop(self):
        out = hp.usb_output()
        self.assertEqual(len(out), 63)
        self.assertEqual(out, bytes([0x02]) + bytes(62))

    def test_field_offsets(self):
        out = hp.usb_output(
            valid_flag0=0x01, valid_flag1=0x02, motor_right=0x03, motor_left=0x04,
            headphone_volume=0x05, speaker_volume=0x06, mic_volume=0x07,
            audio_control=0x08, mute_button_led=0x09, power_save_control=0x0A,
            audio_control2=0x0D, valid_flag2=0x0E, lightbar_setup=0x0F,
            led_brightness=0x10, player_leds=0x11, lightbar_red=0x12,
            lightbar_green=0x13, lightbar_blue=0x14,
        )
        self.assertEqual(out[0], 0x02)
        expected = {
            1: 0x01, 2: 0x02, 3: 0x03, 4: 0x04, 5: 0x05, 6: 0x06, 7: 0x07,
            8: 0x08, 9: 0x09, 10: 0x0A, 38: 0x0D, 39: 0x0E, 42: 0x0F,
            43: 0x10, 44: 0x11, 45: 0x12, 46: 0x13, 47: 0x14,
        }
        for offset, value in expected.items():
            self.assertEqual(out[offset], value, f'offset {offset}')
        reserved = [i for i in range(1, 63) if i not in expected and not (11 <= i <= 32)]
        for offset in reserved:
            self.assertEqual(out[offset], 0, f'reserved offset {offset}')

    def test_flag_bit_constants(self):
        self.assertEqual(hp.VALID_FLAG0_COMPATIBLE_VIBRATION, 0x01)
        self.assertEqual(hp.VALID_FLAG0_HAPTICS_SELECT, 0x02)
        self.assertEqual(hp.VALID_FLAG0_RIGHT_TRIGGER, 0x04)
        self.assertEqual(hp.VALID_FLAG0_LEFT_TRIGGER, 0x08)
        self.assertEqual(hp.VALID_FLAG0_HEADPHONE_VOLUME, 0x10)
        self.assertEqual(hp.VALID_FLAG0_SPEAKER_VOLUME, 0x20)
        self.assertEqual(hp.VALID_FLAG0_MIC_VOLUME, 0x40)
        self.assertEqual(hp.VALID_FLAG0_AUDIO_CONTROL, 0x80)
        self.assertEqual(hp.VALID_FLAG1_AUDIO_CONTROL2, 0x80)
        self.assertEqual(hp.VALID_FLAG2_LIGHTBAR_SETUP, 0x02)
        self.assertEqual(hp.VALID_FLAG2_COMPATIBLE_VIBRATION2, 0x04)

    def test_trigger_effect_blocks_and_auto_flags(self):
        right = bytes(range(0xA0, 0xAB))
        left = bytes(range(0xB0, 0xBB))
        out = hp.usb_output(right_effect=right, left_effect=left)
        self.assertEqual(out[1], 0x0C)
        self.assertEqual(bytes(out[11:22]), right)
        self.assertEqual(bytes(out[22:33]), left)

        only_right = hp.usb_output(right_effect=right)
        self.assertEqual(only_right[1], 0x04)
        self.assertEqual(bytes(only_right[11:22]), right)
        self.assertEqual(bytes(only_right[22:33]), bytes(11))

        only_left = hp.usb_output(left_effect=left)
        self.assertEqual(only_left[1], 0x08)
        self.assertEqual(bytes(only_left[22:33]), left)

        combined = hp.usb_output(valid_flag0=0x80, right_effect=right)
        self.assertEqual(combined[1], 0x84)

    def test_bad_fields(self):
        with self.assertRaises(TypeError):
            hp.usb_output(nope=1)
        with self.assertRaises(ValueError):
            hp.usb_output(right_effect=bytes(10))
        with self.assertRaises(ValueError):
            hp.usb_output(valid_flag0=256)


class TestBluetoothOutput(unittest.TestCase):
    def test_bt_output_mirrors_common_and_signs(self):
        right = bytes(range(0xA0, 0xAB))
        left = tr.effect_off()
        fields = dict(
            valid_flag0=0x80, motor_left=0x44, lightbar_red=0x11,
            right_effect=right, left_effect=left,
        )
        usb = hp.usb_output(**fields)
        out = hp.bt_output(7, **fields)
        self.assertEqual(len(out), 78)
        self.assertEqual(out[0], 0x31)
        self.assertEqual(out[1], 0x70)
        self.assertEqual(out[2], 0x10)
        self.assertEqual(bytes(out[3:50]), bytes(usb[1:48]))
        self.assertEqual(out[3], 0x80 | 0x0C)
        self.assertEqual(bytes(out[50:74]), bytes(24))
        self.assertEqual(bytes(out[74:78]), hp.crc32_for(0xA2, out))
        self.assertEqual(bytes(out[74:78]), ref_crc32(0xA2, out))

    def test_bt_seq_nibble_and_crc_per_seq(self):
        for seq in (0, 1, 15):
            out = hp.bt_output(seq, valid_flag0=0xFF)
            self.assertEqual(out[1], (seq & 0x0F) << 4)
            self.assertEqual(bytes(out[74:78]), ref_crc32(0xA2, out))
        self.assertEqual(hp.bt_output(16)[1], 0x00)


class TestStreamBuilders(unittest.TestCase):
    def setUp(self):
        self.common = bytes((i + 1) & 0xFF for i in range(47))
        self.opus = bytes((i * 3) & 0xFF for i in range(200))
        self.haptics = bytes((i * 5 + 7) & 0xFF for i in range(64))

    def test_full_layout_sizes_and_offsets(self):
        report = hp.stream_report(
            common47=self.common, latency=0x60,
            haptics64=self.haptics, opus200=self.opus,
        )
        self.assertEqual(len(report), 398)
        self.assertEqual(report[0], 0x36)
        self.assertEqual(report[1], 0x00)

        # Block 0x91 (config): bytes 2..11 (9 bytes: 2 header + 7 payload).
        # Bytes 5..8 stay 0x40; byte 9 is the audio buffer depth.
        self.assertEqual(report[2:5], b'\x91\x07\xfe')
        self.assertEqual(bytes(report[5:9]), bytes([0x40]) * 4)
        self.assertEqual(report[9], 0x60)
        self.assertEqual(report[10], 0)

        # Block 0x90 (state): bytes 11..76 (65 bytes: 2 header + 63 payload).
        self.assertEqual(report[11:14], b'\x90\x3f' + self.common[:1])
        self.assertEqual(bytes(report[13:60]), self.common)
        self.assertEqual(bytes(report[60:76]), bytes(16))

        # Block 0x92 (haptics): bytes 76..142 (66 bytes).
        self.assertEqual(report[76:79], b'\x92\x40' + self.haptics[:1])
        self.assertEqual(bytes(report[78:142]), self.haptics)

        # Block 0x93 (speaker): bytes 142..344 (202 bytes).
        self.assertEqual(report[142:145], b'\x93\xc8' + self.opus[:1])
        self.assertEqual(bytes(report[144:344]), self.opus)

        self.assertEqual(bytes(report[344:394]), bytes(50))
        self.assertEqual(bytes(report[394:398]), hp.crc32_for(0xA2, report))
        self.assertEqual(bytes(report[394:398]), ref_crc32(0xA2, report))

    def test_config_buffer_depth_default_mic_and_overrides(self):
        default = hp.stream_report(common47=self.common)
        self.assertEqual(default[2:5], b'\x91\x07\xfe')
        self.assertEqual(bytes(default[5:9]), bytes([0x40]) * 4)
        self.assertEqual(default[9], 0x20)
        self.assertEqual(default[10], 0)

        # Explicit latency override supports A/B tests (e.g. 0x10 / 0x40).
        low = hp.stream_report(common47=self.common, latency=0x10)
        self.assertEqual(bytes(low[5:9]), bytes([0x40]) * 4)
        self.assertEqual(low[9], 0x10)
        low2 = hp.stream_report(
            common47=self.common, latency=0x40)
        self.assertEqual(low2[9], 0x40)

        # Mic mask: only mask and CRC change; byte 9 is explicit.
        mic = hp.stream_report(
            common47=self.common, latency=0x08, mic=True)
        self.assertEqual(mic[4], 0xFF)
        self.assertEqual(bytes(mic[5:9]), bytes([0x40]) * 4)
        self.assertEqual(mic[9], 0x08)
        self.assertEqual(bytes(mic[394:398]), ref_crc32(0xA2, mic))

    def test_omit_opus_and_haptics(self):
        p1 = hp.stream_report(common47=self.common)
        self.assertEqual(p1[76], 0)
        self.assertEqual(bytes(p1[76:394]), bytes(318))
        self.assertEqual(len(p1), 398)
        self.assertEqual(bytes(p1[394:398]), ref_crc32(0xA2, p1))

        p2 = hp.stream_report(common47=self.common,
                              haptics64=self.haptics)
        self.assertEqual(p2[76:78], b'\x92\x40')
        self.assertEqual(bytes(p2[78:142]), self.haptics)
        self.assertEqual(bytes(p2[142:394]), bytes(252))
        self.assertEqual(bytes(p2[394:398]), ref_crc32(0xA2, p2))

        p3 = hp.stream_report(common47=self.common, opus200=self.opus,
                              haptics64=None)
        # The haptics block stays present (silence) so speaker stays at 142.
        self.assertEqual(p3[76:78], b'\x92\x40')
        self.assertEqual(bytes(p3[78:142]), bytes(64))
        self.assertEqual(p3[142:144], b'\x93\xc8')
        self.assertEqual(bytes(p3[144:344]), self.opus)
        self.assertEqual(bytes(p3[344:394]), bytes(50))
        self.assertEqual(bytes(p3[394:398]), ref_crc32(0xA2, p3))

    def test_explicit_sequences_defaults_and_bounds(self):
        p1 = hp.stream_report(
            common47=self.common, latency=0x70, audio_seq=5, seq=0,
            haptics64=self.haptics, opus200=self.opus,
        )
        p2 = hp.stream_report(
            common47=self.common, latency=0x70, audio_seq=6, seq=1,
            haptics64=self.haptics, opus200=self.opus,
        )
        p3 = hp.stream_report(
            common47=self.common, latency=0x70, audio_seq=7, seq=2,
            haptics64=self.haptics, opus200=self.opus,
        )
        self.assertEqual([p[1] for p in (p1, p2, p3)],
                         [0x00, 0x10, 0x20])
        self.assertEqual([p[10] for p in (p1, p2, p3)], [5, 6, 7])
        for p in (p1, p2, p3):
            self.assertEqual(bytes(p[5:9]), bytes([0x40]) * 4)
            self.assertEqual(p[9], 0x70)
            self.assertEqual(bytes(p[394:398]), ref_crc32(0xA2, p))

        explicit = hp.stream_report(audio_seq=200, seq=15)
        self.assertEqual(explicit[1], 0xF0)
        self.assertEqual(explicit[10], 200)
        wrapped = hp.stream_report(audio_seq=0, seq=0)
        self.assertEqual(wrapped[1], 0x00)
        self.assertEqual(wrapped[10], 0)
        masked = hp.stream_report(audio_seq=255, seq=16)
        self.assertEqual((masked[1], masked[10]), (0x00, 255))

    def test_invalid_lengths(self):
        with self.assertRaises(ValueError):
            hp.stream_report(common47=bytes(46))
        with self.assertRaises(ValueError):
            hp.stream_report(common47=self.common, opus200=bytes(199))
        with self.assertRaises(ValueError):
            hp.stream_report(common47=self.common, haptics64=bytes(65))


class TestHapticsOnlyReport(unittest.TestCase):
    def test_layout_size_crc_and_mic_bit(self):
        haptics = bytes((i * 7 + 3) & 0xFF for i in range(64))
        report = hp.haptics_only_report(
            haptics64=haptics, latency=0x20, audio_seq=5, seq=3, mic=False)
        self.assertEqual(len(report), 142)
        self.assertEqual(
            (hp.BT_HAPTICS_ONLY_ID, hp.BT_HAPTICS_ONLY_SIZE),
            (0x32, 142))
        self.assertEqual(report[0], 0x32)
        self.assertEqual(report[1], 0x30)
        self.assertEqual(report[2:4], b'\x91\x04')
        self.assertEqual(report[4], 0x66)
        self.assertEqual(report[5:7], b'\x20\x20')
        self.assertEqual(report[7], 5)
        self.assertEqual(report[8:10], b'\x92\x40')
        self.assertEqual(bytes(report[10:74]), haptics)
        self.assertEqual(bytes(report[74:138]), bytes(64))
        self.assertEqual(bytes(report[138:142]), hp.crc32_for(0xA2, report))
        self.assertEqual(bytes(report[138:142]), ref_crc32(0xA2, report))

        mic = hp.haptics_only_report(
            haptics64=haptics, seq=4, latency=0x40, audio_seq=6, mic=True)
        self.assertEqual(mic[4], 0x67)
        self.assertEqual(mic[5:7], b'\x40\x40')
        self.assertEqual(mic[7], 6)
        self.assertEqual(bytes(mic[138:142]), ref_crc32(0xA2, mic))

    def test_shared_audio_counter_wrap(self):
        hap1 = hp.haptics_only_report(
            haptics64=bytes(64), latency=0x20, audio_seq=255, seq=15)
        self.assertEqual((hap1[1], hap1[7]), (0xF0, 255))
        full = hp.stream_report(common47=bytes(47), audio_seq=0, seq=0)
        self.assertEqual((full[1], full[10]), (0x00, 0))
        hap2 = hp.haptics_only_report(
            haptics64=bytes(64), latency=0x20, audio_seq=1, seq=1)
        self.assertEqual((hap2[1], hap2[7]), (0x10, 1))

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            hp.haptics_only_report(haptics64=bytes(63))
        with self.assertRaises(ValueError):
            hp.haptics_only_report(haptics64=bytes(65))
        with self.assertRaises(ValueError):
            hp.haptics_only_report(haptics64=bytes(64), latency=256)
        with self.assertRaises(ValueError):
            hp.haptics_only_report(haptics64=bytes(64), audio_seq=256)


class TestInputParsing(unittest.TestCase):
    def _make_usb(self):
        data = bytearray(64)
        data[0] = 0x01
        data[1:5] = bytes([0x10, 0x20, 0x30, 0x40])
        data[5], data[6] = 100, 200
        data[8] = 0x25       # dpad=5 plus cross
        data[9] = 0x0A       # R1 + R2 bits
        data[10] = 0x05      # PS + mute
        data[16:18] = (-1234).to_bytes(2, 'little', signed=True)
        data[18:20] = (5678).to_bytes(2, 'little', signed=True)
        data[20:22] = (-32768).to_bytes(2, 'little', signed=True)
        data[22:24] = (8192).to_bytes(2, 'little', signed=True)
        data[24:26] = (-8192).to_bytes(2, 'little', signed=True)
        data[26:28] = (123).to_bytes(2, 'little', signed=True)
        data[53] = 0x15      # level 5, charging
        return data

    def test_usb_parse(self):
        parsed = hp.parse_input_usb(self._make_usb())
        self.assertEqual((parsed['l2'], parsed['r2']), (100, 200))
        self.assertEqual(parsed['dpad'], 5)
        self.assertEqual(parsed['sticks'], {'lx': 0x10, 'ly': 0x20, 'rx': 0x30, 'ry': 0x40})
        self.assertTrue(parsed['buttons']['cross'])
        self.assertFalse(parsed['buttons']['square'])
        self.assertTrue(parsed['buttons']['r1'])
        self.assertTrue(parsed['buttons']['r2'])
        self.assertTrue(parsed['buttons']['ps'])
        self.assertTrue(parsed['buttons']['mute'])
        self.assertFalse(parsed['buttons']['touchpad'])
        self.assertEqual(parsed['gyro'], (-1234, 5678, -32768))
        self.assertEqual(parsed['accel'], (8192, -8192, 123))
        self.assertEqual(hp.battery(self._make_usb()), (55, 'charging'))

    def test_bt_parse_matches_usb(self):
        usb = self._make_usb()
        bt = bytearray(78)
        bt[0] = 0x31
        bt[1] = 0x70
        bt[2:65] = usb[1:64]
        self.assertEqual(hp.parse_input_bt(bt), hp.parse_input_usb(usb))
        self.assertEqual(hp.battery(bt), (55, 'charging'))
        self.assertEqual(hp.battery(bt, offset=54), (55, 'charging'))

    def test_usb_parse_edge_buttons(self):
        base = self._make_usb()
        parsed_base = hp.parse_input_usb(base)
        edge_keys = ('fn1', 'fn2', 'paddle_left', 'paddle_right')
        for key in edge_keys:
            self.assertIn(key, parsed_base['buttons'])
            self.assertIs(parsed_base['buttons'][key], False)

        data = bytearray(base)
        data[10] = 0xF5  # Edge extra buttons + PS + mute
        parsed = hp.parse_input_usb(data)
        for key in edge_keys:
            self.assertIs(parsed['buttons'][key], True)
        self.assertIs(parsed['buttons']['ps'], True)
        self.assertIs(parsed['buttons']['mute'], True)
        self.assertIs(parsed['buttons']['touchpad'], False)
        for key, value in parsed_base['buttons'].items():
            if key not in edge_keys:
                self.assertIs(parsed['buttons'][key], value, key)
        for key in parsed_base:
            if key != 'buttons':
                self.assertEqual(parsed[key], parsed_base[key], key)

        # Partial edge bits map to the expected individual buttons.
        data[10] = 0x15
        parsed = hp.parse_input_usb(data)
        self.assertIs(parsed['buttons']['fn1'], True)
        self.assertIs(parsed['buttons']['fn2'], False)
        self.assertIs(parsed['buttons']['paddle_left'], False)
        self.assertIs(parsed['buttons']['paddle_right'], False)

    def test_bt_parse_edge_buttons(self):
        usb = self._make_usb()
        usb[10] = 0xF5
        bt = bytearray(78)
        bt[0] = 0x31
        bt[1] = 0x70
        bt[2:65] = usb[1:64]
        self.assertEqual(bt[11], 0xF5)
        parsed = hp.parse_input_bt(bt)
        self.assertEqual(parsed, hp.parse_input_usb(usb))
        edge_keys = ('fn1', 'fn2', 'paddle_left', 'paddle_right')
        for key in edge_keys:
            self.assertIs(parsed['buttons'][key], True)

        bt[11] = 0x45  # paddle_left + PS + mute
        parsed = hp.parse_input_bt(bt)
        self.assertIs(parsed['buttons']['fn1'], False)
        self.assertIs(parsed['buttons']['fn2'], False)
        self.assertIs(parsed['buttons']['paddle_left'], True)
        self.assertIs(parsed['buttons']['paddle_right'], False)
        self.assertIs(parsed['buttons']['ps'], True)
        self.assertIs(parsed['buttons']['mute'], True)
        self.assertIs(parsed['buttons']['touchpad'], False)
        self.assertEqual(parsed['dpad'], 5)
        self.assertTrue(parsed['buttons']['cross'])
        self.assertTrue(parsed['buttons']['r1'])
        self.assertEqual(parsed['sticks'], {'lx': 0x10, 'ly': 0x20, 'rx': 0x30, 'ry': 0x40})

    def test_battery_states(self):
        self.assertEqual(hp.battery(0x05), (55, 'discharging'))
        self.assertEqual(hp.battery(0x15), (55, 'charging'))
        self.assertEqual(hp.battery(0x25), (100, 'full'))
        self.assertEqual(hp.battery(0xA3), (0, 'not_charging'))
        self.assertEqual(hp.battery(0xB3), (0, 'not_charging'))
        self.assertEqual(hp.battery(0x3F), (0, 'unknown'))
        self.assertEqual(hp.battery(0x0F), (100, 'discharging'))

    def test_short_input_rejected(self):
        with self.assertRaises(ValueError):
            hp.parse_input_usb(bytes(63))
        with self.assertRaises(ValueError):
            hp.parse_input_usb(bytes([hp.USB_INPUT_ID]) + bytes(62))
        with self.assertRaises(ValueError):
            hp.parse_input_bt(bytes(64))
        with self.assertRaises(ValueError):
            hp.parse_input_bt(bytes([hp.BT_INPUT_ID]) + bytes(76))
        with self.assertRaises(ValueError):
            hp.battery(bytes(10))

    def test_parse_input_validates_report_id(self):
        usb = self._make_usb()
        usb[0] = 0x31
        with self.assertRaises(ValueError):
            hp.parse_input_usb(usb)
        usb[0] = 0x00
        with self.assertRaises(ValueError):
            hp.parse_input_usb(usb)

        bt = bytearray(78)
        bt[0] = 0x01
        with self.assertRaises(ValueError):
            hp.parse_input_bt(bt)
        bt[0] = 0x00
        with self.assertRaises(ValueError):
            hp.parse_input_bt(bt)

        # Exact minimum sizes with the correct report IDs still parse.
        self.assertEqual(hp.parse_input_usb(self._make_usb())['l2'], 100)
        valid_bt = bytearray(78)
        valid_bt[0] = hp.BT_INPUT_ID
        valid_bt[2:65] = self._make_usb()[1:64]
        self.assertEqual(hp.parse_input_bt(valid_bt)['l2'], 100)


class TestTriggerOff(unittest.TestCase):
    def test_effect_off(self):
        self.assertEqual(tr.effect_off(), bytes([0x05] + [0] * 10))


if __name__ == '__main__':
    unittest.main()
