"""Tests for debug parsing helpers, DebugState telemetry and bundle export."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import hidproto  # noqa: E402
from ds5.debug import DebugState, redact_macs  # noqa: E402


def _usb_input(**overrides):
    data = bytearray(64)
    data[0] = hidproto.USB_INPUT_ID
    data[1] = 0x90   # lx -> +0.13
    data[2] = 0x7f   # ly -> 0.0
    data[3] = 0x20   # rx
    data[4] = 0xe0   # ry
    data[5] = 100    # l2
    data[6] = 200    # r2
    data[7] = 0x09   # seq
    data[8] = 0x15   # dpad=5 + square (0x10)
    data[9] = 0x81   # l1 + r3
    data[10] = 0x14  # mute + fn1
    # gyro @15..20 (base=1 -> raw 16..21)
    data[16:18] = (-1234).to_bytes(2, 'little', signed=True)
    data[18:20] = (5678).to_bytes(2, 'little', signed=True)
    data[20:22] = (-32768).to_bytes(2, 'little', signed=True)
    # accel @21..26 (raw 22..27)
    data[22:24] = (8192).to_bytes(2, 'little', signed=True)
    data[24:26] = (-8192).to_bytes(2, 'little', signed=True)
    data[26:28] = (123).to_bytes(2, 'little', signed=True)
    # timestamp @27..30 (raw 28..31)
    data[28:32] = (123456).to_bytes(4, 'little')
    # touchpad @32..39 (raw 33..40)
    # point 1: active, id=2, x=0x345, y=0x678
    x, y = 0x345, 0x678
    base = 33
    data[base] = 0x02
    data[base + 1] = x & 0xff
    data[base + 2] = ((x >> 8) & 0x0f) | ((y & 0x0f) << 4)
    data[base + 3] = (y >> 4) & 0xff
    # point 2 inactive
    data[base + 4] = 0x80 | 7
    # status @52..54 raw 53..55
    data[53] = 0x05   # battery 5, discharging
    data[54] = 0x05   # headphone + mute
    data[55] = 0x02
    for key, value in overrides.items():
        data[int(key)] = value
    return bytes(data)


class HidprotoDebugTests(unittest.TestCase):
    def test_extended_input_parse(self):
        inp = hidproto.parse_input_usb(_usb_input())
        self.assertEqual(inp['seq'], 9)
        self.assertEqual(inp['l2'], 100)
        self.assertEqual(inp['r2'], 200)
        self.assertEqual(inp['gyro'], (-1234, 5678, -32768))
        self.assertEqual(inp['accel'], (8192, -8192, 123))
        self.assertEqual(inp['timestamp'], 123456)
        self.assertTrue(inp['buttons']['square'])
        self.assertFalse(inp['buttons']['circle'])
        self.assertTrue(inp['buttons']['l1'])
        self.assertTrue(inp['buttons']['mute'])
        self.assertTrue(inp['buttons']['fn1'])
        self.assertEqual(inp['touchpad'][0],
                         {'active': True, 'id': 2, 'x': 0x345, 'y': 0x678})
        self.assertFalse(inp['touchpad'][1]['active'])
        self.assertFalse(inp['headphone'] and False)
        self.assertTrue(inp['headphone'])
        self.assertTrue(inp['mute'])
        self.assertEqual(inp['battery'], 55)
        self.assertEqual(inp['battery_raw'], 0x05)

    def test_bt_input_parse_matches_usb(self):
        usb = _usb_input()
        bt = bytearray(78)
        bt[0] = hidproto.BT_INPUT_ID
        bt[1] = 0x11
        bt[2:65] = usb[1:64]
        parsed_bt = hidproto.parse_input_bt(bytes(bt))
        parsed_usb = hidproto.parse_input_usb(usb)
        self.assertEqual(parsed_bt, parsed_usb)

    def test_normalize_stick_matches_reference_rounding(self):
        self.assertEqual(hidproto.normalize_stick(128), 0.0)
        self.assertEqual(hidproto.normalize_stick(255), 1.0)
        self.assertEqual(hidproto.normalize_stick(0), -1.0)
        self.assertEqual(hidproto.normalize_stick(160), 0.25)
        # 127.5/128 round-trips near 0.0
        self.assertEqual(hidproto.normalize_stick(127), 0.0)
        self.assertEqual(hidproto.normalize_stick(126), -0.01)
        self.assertEqual(hidproto.normalize_stick(129), 0.01)
        norm = hidproto.normalize_sticks({'lx': 128, 'ly': 0, 'rx': 255})
        self.assertEqual(norm['lx'], 0.0)
        self.assertEqual(norm['ly'], -1.0)
        self.assertEqual(norm['rx'], 1.0)
        self.assertEqual(norm['ry'], 0.0)

    def test_common_output_decode_and_extract(self):
        common = bytearray(47)
        common[0] = 0xff
        common[1] = 0x1d
        common[4] = 0x7f
        common[5] = 0x64
        common[6] = 0x40
        common[8] = 1
        common[37] = 0x06
        common[38] = 0x04
        common[41] = 0x02
        common[42] = 0x80
        common[43] = 0x08
        common[44:47] = bytes((10, 20, 30))
        common[10:21] = bytes(range(11))
        common[21:32] = bytes(range(11, 22))
        parsed = hidproto.parse_common_output(common)
        self.assertEqual(parsed['valid_flag0'], 0xff)
        self.assertEqual(parsed['valid_flag1'], 0x1d)
        self.assertEqual(parsed['lightbar_rgb'], (10, 20, 30))
        self.assertEqual(parsed['speaker_volume'], 0x64)
        self.assertEqual(parsed['led_brightness'], 0x80)
        self.assertEqual(parsed['player_leds'], 0x08)
        self.assertEqual(parsed['right_trigger_effect'], bytes(range(11)).hex())
        self.assertEqual(parsed['left_trigger_effect'], bytes(range(11, 22)).hex())
        self.assertEqual(parsed['raw'], common.hex())
        # USB report 0x02
        usb = bytes([hidproto.USB_OUTPUT_ID]) + bytes(common) + bytes(15)
        self.assertEqual(hidproto.common_from_report(usb), bytes(common))
        # BT control report 0x31
        bt = bytes([hidproto.BT_OUTPUT_ID, 0, 0x10]) + bytes(common) + bytes(27) + bytes(4)
        self.assertEqual(hidproto.common_from_report(bt), bytes(common))
        # BT stream report 0x36 common at 13..60
        stream = bytearray(398)
        stream[0] = hidproto.BT_STREAM_ID
        stream[13:60] = common
        self.assertEqual(hidproto.common_from_report(bytes(stream)), bytes(common))
        self.assertIsNone(hidproto.common_from_report(bytes([0x32]) + bytes(141)))
        with self.assertRaises(ValueError):
            hidproto.parse_common_output(bytes(46))


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class DebugStateTests(unittest.TestCase):
    def test_input_snapshot_counts_rates_and_output_decode(self):
        clock = FakeClock()
        state = DebugState(clock=clock)
        raw = _usb_input()
        snap_in = state.record_input(raw, bus='usb')
        self.assertEqual(snap_in['sticks']['lx'], 0x90)
        self.assertEqual(snap_in['sticks_norm']['lx'], 0.13)
        self.assertTrue(snap_in['touchpad'][0]['active'])
        state.record_input(raw, bus='usb')
        clock.advance(0.4)
        common = bytearray(47)
        common[44:47] = bytes((1, 2, 3))
        report = bytes([hidproto.USB_OUTPUT_ID]) + bytes(common) + bytes(15)
        state.record_output(report, source='test')
        snap = state.snapshot()
        self.assertEqual(snap['counters']['in_packets'], 2)
        self.assertEqual(snap['counters']['in_bytes'], 128)
        self.assertEqual(snap['counters']['out_packets'], 1)
        self.assertEqual(snap['counters']['out_bytes'], len(report))
        self.assertEqual(snap['rates']['in_packets_per_s'], 2)
        self.assertEqual(snap['rates']['out_packets_per_s'], 1)
        self.assertEqual(snap['output']['common']['lightbar_rgb'], [1, 2, 3])
        self.assertEqual(snap['output']['source'], 'test')
        self.assertEqual(snap['output']['id'], hidproto.USB_OUTPUT_ID)
        json.dumps(snap)  # JSON serializable
        state.record_input_error()
        state.record_output_error()
        self.assertEqual(state.snapshot()['counters']['in_errors'], 1)
        self.assertEqual(state.snapshot()['counters']['out_errors'], 1)
        state.reset_stats()
        snap = state.snapshot()
        self.assertEqual(snap['counters']['in_packets'], 0)
        self.assertEqual(snap['rates']['in_packets_per_s'], 0)

    def test_live_snapshot_is_lightweight_single_clock_source_no_output(self):
        calls = []

        def clock():
            calls.append(1)
            return 100.5

        state = DebugState(clock=clock)
        state.start_capture(5.0)
        state.record_input(_usb_input(), bus='usb')
        common = bytearray(47)
        common[44:47] = bytes((1, 2, 3))
        report = bytes([hidproto.USB_OUTPUT_ID]) + bytes(common) + bytes(15)
        state.record_output(report, source='test')
        calls.clear()
        with mock.patch('ds5.debug._json_safe',
                        side_effect=AssertionError('_json_safe called')):
            live = state.live_snapshot()
        self.assertEqual(set(live), {
            'input', 'counters', 'rates', 'capture', 'time'})
        self.assertNotIn('output', live)
        self.assertEqual(len(calls), 1)
        self.assertEqual(live['time'], 100.5)
        self.assertEqual(live['input']['ts'], 100.5)
        self.assertEqual(live['input']['gyro'][0], -1234)
        self.assertEqual(live['counters']['in_packets'], 1)
        self.assertEqual(live['counters']['out_packets'], 1)
        self.assertEqual(live['rates']['in_packets_per_s'], 1)
        self.assertEqual(live['rates']['out_packets_per_s'], 1)
        self.assertTrue(live['capture']['recording'])
        self.assertEqual(live['capture']['count'], 2)
        # The full snapshot still decodes/validates output and is unchanged.
        full = state.snapshot()
        self.assertIn('output', full)
        self.assertEqual(full['output']['source'], 'test')

    def test_capture_duration_limits_and_payload(self):
        clock = FakeClock()
        state = DebugState(clock=clock)
        status = state.start_capture(1.0)
        self.assertTrue(status['recording'])
        state.record_input(_usb_input(), bus='usb')
        state.record_output(bytes([hidproto.USB_OUTPUT_ID]) + bytes(62), source='t')
        clock.advance(0.3)
        st = state.capture_status()
        self.assertEqual(st['count'], 2)
        self.assertAlmostEqual(st['remaining'], 0.7, places=3)
        clock.advance(0.8)
        state.record_input(_usb_input(), bus='usb')
        st = state.capture_status()
        self.assertFalse(st['recording'])
        self.assertEqual(st['count'], 2)  # report after duration ignored
        payload = state.capture_payload()
        self.assertEqual(len(payload['reports']), 2)
        self.assertEqual(payload['reports'][0]['dir'], 'in')
        self.assertEqual(payload['reports'][1]['dir'], 'out')
        self.assertEqual(bytes.fromhex(payload['reports'][0]['hex'])[0],
                         hidproto.USB_INPUT_ID)
        state.clear_capture()
        self.assertEqual(state.capture_status()['count'], 0)

    def test_clear_input_and_capture_duration_validation(self):
        clock = FakeClock()
        state = DebugState(clock=clock)
        state.record_input(_usb_input(), bus='usb')
        self.assertIsNotNone(state.input_snapshot())
        state.clear_input()
        self.assertIsNone(state.input_snapshot())
        self.assertIsNone(state.snapshot()['input'])
        state.start_capture(float('nan'))
        self.assertAlmostEqual(state.capture_status()['duration'], 10.0)
        state.clear_capture()

    def test_stream_output_parse_throttled(self):
        clock = FakeClock()
        state = DebugState(clock=clock)
        common = bytearray(47)
        common[44:47] = bytes((4, 5, 6))
        stream = bytearray(398)
        stream[0] = hidproto.BT_STREAM_ID
        stream[13:60] = common
        first = state.record_output(bytes(stream), source='bridge-bt')
        self.assertIsNotNone(first)
        self.assertEqual(first['common']['lightbar_rgb'], (4, 5, 6))
        clock.advance(0.05)
        self.assertIsNone(state.record_output(bytes(stream), source='bridge-bt'))
        snap = state.snapshot()
        self.assertEqual(snap['counters']['out_packets'], 2)
        self.assertEqual(snap['output']['common']['lightbar_rgb'], [4, 5, 6])
        clock.advance(0.3)
        common[44:47] = bytes((7, 8, 9))
        stream[13:60] = common
        second = state.record_output(bytes(stream), source='bridge-bt')
        self.assertIsNotNone(second)
        self.assertEqual(second['common']['lightbar_rgb'], (7, 8, 9))
        rep32 = bytes([0x32]) + bytes(141)
        out = state.record_output(rep32, source='bridge-bt')
        self.assertEqual(out['id'], 0x32)
        snap = state.snapshot()
        self.assertEqual(snap['counters']['out_packets'], 4)
        # 0x32 carries no common block: keep the last decoded output state.
        self.assertEqual(snap['output']['id'], 0x32)
        self.assertEqual(snap['output']['common']['lightbar_rgb'], [7, 8, 9])

    def test_capture_expires_without_new_reports(self):
        clock = FakeClock()
        state = DebugState(clock=clock)
        state.start_capture(1.0)
        state.record_input(_usb_input(), bus='usb')
        clock.advance(1.2)
        st = state.capture_status()
        self.assertFalse(st['recording'])
        self.assertEqual(st['count'], 1)
        payload = state.capture_payload()
        self.assertFalse(payload['active'])
        self.assertEqual(len(payload['reports']), 1)

    def test_capture_bounds_drop_reports(self):
        clock = FakeClock()
        state = DebugState(clock=clock)
        state.start_capture(10.0)
        import ds5.debug as debug_mod
        old = debug_mod.MAX_CAPTURE_REPORTS
        debug_mod.MAX_CAPTURE_REPORTS = 2
        try:
            for _ in range(4):
                state.record_input(_usb_input(), bus='usb')
        finally:
            debug_mod.MAX_CAPTURE_REPORTS = old
        st = state.capture_status()
        self.assertEqual(st['count'], 2)
        self.assertEqual(st['dropped'], 2)
        self.assertTrue(st['truncated'])

    def test_redact_macs(self):
        text = 'addr d4:2f:4b:5c:48:3f and a:b:c'
        self.assertEqual(redact_macs(text),
                         'addr xx:xx:xx:xx:xx:xx and a:b:c')


class FakeEngine:
    def __init__(self):
        self.config = type('C', (), {'data': {'haptic_intensity': 1.0}})()

    def debug_snapshot(self):
        return {
            'device': {'name': 'DualSense', 'bus': 'usb', 'virtual': False,
                       'battery': 80, 'bridge': 'usb'},
            'bridge': {'stream_mode': 'idle'},
            'events': {'port': 27832, 'events': 3},
            'counters': {'in_packets': 5, 'in_bytes': 300,
                         'out_packets': 1, 'out_bytes': 63,
                         'in_errors': 0, 'out_errors': 0},
            'rates': {'in_packets_per_s': 5, 'in_bytes_per_s': 300,
                      'out_packets_per_s': 1, 'out_bytes_per_s': 63},
            'capture': {'available': True, 'recording': False, 'count': 0},
        }

    def capture_payload(self):
        return {'reports': [{'t': 0.0, 'dir': 'in', 'len': 64,
                             'id': 1, 'hex': '01' + '00' * 63}],
                'count': 1, 'dropped': 0, 'bytes': 64, 'truncated': False}


class BundleExportTests(unittest.TestCase):
    def test_export_bundle_contains_expected_files(self):
        from ds5.debug import export_bundle
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'bundle.zip')
            out = export_bundle(path, FakeEngine(), include_reports=True)
            self.assertEqual(out, path)
            with zipfile.ZipFile(path) as zf:
                names = set(zf.namelist())
                self.assertIn('summary.txt', names)
                self.assertIn('debug_snapshot.json', names)
                self.assertIn('config.json', names)
                self.assertIn('raw_reports.jsonl', names)
                summary = zf.read('summary.txt').decode('utf-8')
                self.assertIn('DS5Hub Linux debug summary', summary)
                self.assertIn('in=5/s', summary)
                lines = zf.read('raw_reports.jsonl').decode('utf-8').strip().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertEqual(json.loads(lines[0])['dir'], 'in')
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_bundle_default_has_no_reports_and_redacts_identifiers(self):
        from ds5.debug import export_bundle

        class PrivacyEngine(FakeEngine):
            def __init__(self):
                super().__init__()
                self.config = type('C', (), {
                    'data': {'default_sink': '/home/alice/thing',
                             'note': 'controller aa:bb:cc:dd:ee:ff',
                             'serial': 'SERIAL-RAW-123'}})()

            def debug_snapshot(self):
                snap = super().debug_snapshot()
                snap['device']['error'] = (
                    'MAC d4:2f:4b:5c:48:3f at /dev/hidraw3 path /home/alice/x '
                    '/tmp/foo /run/user/1000/bar /root/secret')
                snap['device']['serial'] = 'SERIAL-RAW-123'
                snap['device']['uniq'] = 'd4:2f:4b:5c:48:3f'
                snap['bridge']['bt_write_error'] = 'addr aa:bb:cc:dd:ee:ff'
                return snap

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'bundle.zip')
            export_bundle(path, PrivacyEngine())
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with zipfile.ZipFile(path) as zf:
                names = set(zf.namelist())
                self.assertNotIn('raw_reports.jsonl', names)
                blob = b'\n'.join(zf.read(name) for name in names)
                text = blob.decode('utf-8')
                self.assertNotIn('aa:bb:cc:dd:ee:ff', text)
                self.assertNotIn('d4:2f:4b:5c:48:3f', text)
                self.assertNotIn('/home/alice', text)
                self.assertNotIn('/tmp/foo', text)
                self.assertNotIn('/run/user/1000', text)
                self.assertNotIn('/root/secret', text)
                self.assertNotIn('SERIAL-RAW-123', text)
                self.assertIn('xx:xx:xx:xx:xx:xx', text)
                self.assertIn('/home/<user>', text)
                self.assertIn('/dev/hidrawN', text)
                self.assertIn('<redacted>', text)


if __name__ == '__main__':
    unittest.main()
