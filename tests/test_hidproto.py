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
        right = tr.effect_feedback(3, 0)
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


class TestStreamReport(unittest.TestCase):
    def setUp(self):
        self.common = bytes((i + 1) & 0xFF for i in range(47))
        self.opus = bytes((i * 3) & 0xFF for i in range(200))
        self.haptics = bytes((i * 5 + 7) & 0xFF for i in range(64))

    def test_full_layout_sizes_and_offsets(self):
        report = hp.StreamReport().build(
            common47=self.common, latency=0x60,
            haptics64=self.haptics, opus200=self.opus,
        )
        self.assertEqual(len(report), 398)
        self.assertEqual(report[0], 0x36)
        self.assertEqual(report[1], 0x00)

        # Block 0x90: bytes 2..67 (65 bytes: 2 header + 63 payload).
        self.assertEqual(report[2:4], b'\x90\x3f')
        self.assertEqual(bytes(report[4:51]), self.common)
        self.assertEqual(bytes(report[51:67]), bytes(16))

        # Block 0x91: bytes 67..76 (9 bytes).
        self.assertEqual(report[67:70], b'\x91\x07\xfe')
        self.assertEqual(bytes(report[70:75]), bytes([0x60]) * 5)
        self.assertEqual(report[75], 0)

        # Block 0x95: bytes 76..278 (202 bytes).
        self.assertEqual(report[76:78], b'\x95\xc8')
        self.assertEqual(bytes(report[78:278]), self.opus)

        # Block 0x92: bytes 278..344 (66 bytes).
        self.assertEqual(report[278:280], b'\x92\x40')
        self.assertEqual(bytes(report[280:344]), self.haptics)

        self.assertEqual(2 + 65 + 9 + 202 + 66, 344)
        self.assertEqual(bytes(report[344:394]), bytes(50))
        self.assertEqual(bytes(report[394:398]), hp.crc32_for(0xA2, report))
        self.assertEqual(bytes(report[394:398]), ref_crc32(0xA2, report))

    def test_omit_opus_and_haptics(self):
        builder = hp.StreamReport()
        p1 = builder.build(common47=self.common)
        self.assertEqual(p1[76], 0)
        self.assertEqual(bytes(p1[76:394]), bytes(318))
        self.assertEqual(len(p1), 398)
        self.assertEqual(bytes(p1[394:398]), ref_crc32(0xA2, p1))

        p2 = builder.build(common47=self.common, haptics64=self.haptics)
        self.assertEqual(p2[76:78], b'\x92\x40')
        self.assertEqual(bytes(p2[78:142]), self.haptics)
        self.assertEqual(bytes(p2[142:394]), bytes(252))
        self.assertEqual(bytes(p2[394:398]), ref_crc32(0xA2, p2))

        p3 = builder.build(common47=self.common, opus200=self.opus, haptics64=None)
        self.assertEqual(p3[76:78], b'\x95\xc8')
        self.assertEqual(bytes(p3[78:278]), self.opus)
        self.assertEqual(bytes(p3[278:394]), bytes(116))
        self.assertEqual(bytes(p3[394:398]), ref_crc32(0xA2, p3))

    def test_counters_and_defaults(self):
        builder = hp.StreamReport(
            common47=self.common, latency=0x70, audio_seq=5,
            haptics64=self.haptics, opus200=self.opus,
        )
        p1 = builder.build()
        p2 = builder.build()
        p3 = builder.build()
        self.assertEqual([p[1] for p in (p1, p2, p3)], [0x00, 0x10, 0x20])
        self.assertEqual([p[75] for p in (p1, p2, p3)], [5, 6, 7])
        for p in (p1, p2, p3):
            self.assertEqual(bytes(p[70:75]), bytes([0x70]) * 5)
            self.assertEqual(bytes(p[394:398]), ref_crc32(0xA2, p))

        explicit = builder.build(audio_seq=200, seq=15)
        self.assertEqual(explicit[1], 0xF0)
        self.assertEqual(explicit[75], 200)
        wrapped = builder.build()
        self.assertEqual(wrapped[1], 0x00)
        self.assertEqual(wrapped[75], 201)

    def test_invalid_lengths(self):
        builder = hp.StreamReport()
        with self.assertRaises(ValueError):
            builder.build(common47=bytes(46))
        with self.assertRaises(ValueError):
            builder.build(common47=self.common, opus200=bytes(199))
        with self.assertRaises(ValueError):
            builder.build(common47=self.common, haptics64=bytes(65))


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
            hp.parse_input_bt(bytes(64))
        with self.assertRaises(ValueError):
            hp.battery(bytes(10))


class TestTriggerPresets(unittest.TestCase):
    EXPECTED = {
        '声音震动': None,
        '关闭': '0500000000000000000000',
        '轻阻力': '21ff039224491200000000',
        '重阻力': '21ff03b66ddb3600000000',
        '后段阻力': '21e0030080b62d00000000',
        '渐重': '21fe0340b4b13e00000000',
        '枪械扳机': '2548000500000000000000',
        '连发震动': '26fc0340dbb62d00001400',
    }

    def test_names_and_constants(self):
        self.assertEqual(tr.NAMES, tuple(self.EXPECTED))
        self.assertEqual(tr.RANGES, dict(start=(0, 90), strength=(1, 8), end=(20, 80), freq=(5, 60)))
        self.assertEqual(tr.key('start', 'L'), 'trig_start_L')
        self.assertEqual(tr.preset_key('R'), 'trig_preset_R')
        defaults = tr.scene_defaults()
        self.assertEqual(defaults['trig_preset_L'], tr.SOUND)
        self.assertEqual(defaults['trig_preset_R'], tr.SOUND)
        self.assertEqual(defaults['trig_strength_L'], 5)
        self.assertEqual(defaults['trig_end_R'], 60)

    def test_values_for_and_uses(self):
        self.assertEqual(tr.values_for('轻阻力'), dict(start=0, strength=3, end=60, freq=20))
        self.assertEqual(tr.values_for('连发震动'), dict(start=20, strength=6, end=60, freq=20))
        self.assertEqual(tr.values_for('枪械扳机'), dict(start=30, strength=6, end=60, freq=20))
        self.assertEqual(tr.uses('声音震动'), ())
        self.assertEqual(tr.uses('关闭'), ())
        self.assertEqual(tr.uses('轻阻力'), ('start', 'strength'))
        self.assertEqual(tr.uses('枪械扳机'), ('start', 'strength', 'end'))
        self.assertEqual(tr.uses('连发震动'), ('start', 'strength', 'freq'))

    def test_preset_byte_outputs(self):
        for name, hex_expected in self.EXPECTED.items():
            cfg = {tr.preset_key('R'): name, tr.preset_key('L'): tr.SOUND}
            expected = None if hex_expected is None else bytes.fromhex(hex_expected)
            self.assertEqual(tr.effect(cfg, 'R'), expected, name)
            self.assertIsNone(tr.effect(cfg, 'L'), name)
            if expected is not None:
                self.assertEqual(tr.effects(cfg), (None, expected))

    def test_effect_encoders(self):
        self.assertEqual(tr.effect_off(), bytes([0x05] + [0] * 10))

        fb = tr.effect_feedback(3, 0)
        self.assertEqual(fb[0], 0x21)
        self.assertEqual(fb[1:3], (0x3FF).to_bytes(2, 'little'))
        self.assertEqual(fb[3:7], (0x12492492).to_bytes(4, 'little'))
        self.assertEqual(fb[9], 0)
        self.assertEqual(tr.effect_feedback(0), tr.effect_off())
        self.assertEqual(tr.effect_feedback(99, 0), tr.effect_feedback(8, 0))

        zones = tr.effect_zones([0, 1, 2, 3, 4, 4, 5, 6, 7, 8])
        self.assertEqual(zones, bytes.fromhex('21fe0340b4b13e00000000'))
        self.assertEqual(tr.effect_zones([0] * 10), tr.effect_off())

        weapon = tr.effect_weapon(3, 6, 6)
        self.assertEqual(weapon[0], 0x25)
        self.assertEqual(weapon[1:3], ((1 << 3) | (1 << 6)).to_bytes(2, 'little'))
        self.assertEqual(weapon[3], 5)
        self.assertEqual(weapon[4:], bytes(7))

        vib = tr.effect_vibration(6, 20, 2)
        self.assertEqual(vib[0], 0x26)
        self.assertEqual(vib[9], 20)
        self.assertEqual(vib[1:3], (0x3FC).to_bytes(2, 'little'))
        self.assertEqual(tr.effect_vibration(0, 20), tr.effect_off())

    def test_slider_override_and_clamping(self):
        cfg = {tr.preset_key('L'): '枪械扳机'}
        cfg[tr.key('start', 'L')] = 10   # clamps to zone 2
        cfg[tr.key('end', 'L')] = 10     # raised above start
        cfg[tr.key('strength', 'L')] = 99
        out = tr.effect(cfg, 'L')
        self.assertEqual(out[0], 0x25)
        self.assertEqual(out[1:3], ((1 << 2) | (1 << 3)).to_bytes(2, 'little'))
        self.assertEqual(out[3], 7)

        cfg = {tr.preset_key('R'): '连发震动'}
        cfg[tr.key('freq', 'R')] = 1     # clamps to 5
        cfg[tr.key('strength', 'R')] = 0  # clamps to 1
        out = tr.effect(cfg, 'R')
        self.assertEqual(out[0], 0x26)
        self.assertEqual(out[9], 5)
        self.assertEqual(out[1:3], (0x3FC).to_bytes(2, 'little'))


if __name__ == '__main__':
    unittest.main()
