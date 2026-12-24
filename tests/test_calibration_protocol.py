"""Offline protocol and state tests for DualSense stick calibration."""
from __future__ import annotations

import math
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import calibrate as cal  # noqa: E402
from ds5.calibrate import (  # noqa: E402
    CalibrationError, CalibrationHistory, CalibrationSession, DriftEstimator,
    ReachTracker, CenterStillMonitor, RangeTracker, FinetuneModel,
    AutoOuterSearch, analyze_reach, measure_sticks, parse_info, board_model,
    is_old_firmware, is_future_build, build_year, serial_color,
    history_key, model_max_ft, validate_finetune,
)
from ds5.hidproto import normalize_stick  # noqa: E402


def _pad(data, size=64):
    data = bytes(data)
    return (data + bytes(size))[:size]


def build_info_report(build_date='Jan 29 2024', build_time='12:34:56',
                      hwinfo=0x00000507, fwversion=0x0110002a,
                      updversion=0x0453, byte0=0x20):
    data = bytearray(64)
    data[0] = byte0
    data[1:1 + len(build_date)] = build_date.encode('ascii')
    data[12:12 + len(build_time)] = build_time.encode('ascii')
    data[20:22] = (1).to_bytes(2, 'little')
    data[24:28] = hwinfo.to_bytes(4, 'little')
    data[28:32] = fwversion.to_bytes(4, 'little')
    data[44:46] = updversion.to_bytes(2, 'little')
    return bytes(data)


class FakeDualSense:
    """Scripted feature-report emulator for DS5 / Edge calibration protocol."""

    def __init__(self, *, is_edge=False, build_date='Jan 29 2024',
                 nvs_state='locked', finetune=None, serial='A12305TEST000001',
                 lock_fails=False, reset_restores=True, unlock_modules=True):
        self.is_edge = is_edge
        self.build_date = build_date
        self.nvs_state = nvs_state
        self.lock_fails = lock_fails
        self.reset_restores = reset_restores
        self.unlock_modules_ok = unlock_modules
        self.serial = serial
        if finetune is None:
            finetune = list(range(4000, 4012)) if is_edge else [
                1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000,
                32768, 32768, 32768, 32768]
        self.finetune = list(finetune)
        self.saved_finetune = list(finetune)
        self.calls = []
        self.sleeps = []
        self.active_calib = None
        self.center_end_first_done = False
        self.range_end_first_done = False
        self.modules = [False, False]
        self.fail_center_end = False
        self.fail_range_end = False
        self.fail_read_info = False
        self.fail_finetune_read = False
        self.ignore_writes = False
        self.reject_unlock = False
        self.malformed_nvs = False
        self.next_test_reply = None
        self.next_calib_reply = None

    def get_feature(self, report_id, size=64):
        if report_id == 0x20:
            self.calls.append(('get', 0x20))
            if self.fail_read_info:
                raise TimeoutError('no answer')
            return _pad(build_info_report(self.build_date))
        if report_id == 0x81:
            self.calls.append(('get', 0x81))
            reply = self.next_test_reply
            self.next_test_reply = None
            return _pad(reply if reply is not None else bytes(64))
        if report_id == 0x83:
            self.calls.append(('get', 0x83))
            reply = self.next_calib_reply
            self.next_calib_reply = None
            return _pad(reply if reply is not None else bytes(64))
        raise OSError(f'unexpected get 0x{report_id:02x}')

    def set_feature(self, report_id, data):
        data = bytes(data)
        self.calls.append(('set', report_id, data.hex()))
        if report_id == 0x80:
            self._handle_test(data)
        elif report_id == 0x82:
            self._handle_calib(data)
        else:
            raise OSError(f'unexpected set 0x{report_id:02x}')
        return True

    def sleep(self, seconds):
        self.sleeps.append(float(seconds))

    def _test_reply(self, payload):
        self.next_test_reply = _pad(payload)

    def _handle_test(self, data):
        b = list(data)
        if not b:
            return
        cmd = b[0]
        if cmd == 1 and len(b) >= 2 and b[1] == 19:
            self._test_reply(bytes([0x81, 1, 19, 2]) + self.serial.encode('ascii'))
        elif cmd == 1 and len(b) >= 2 and b[1] == 1:
            if self.reset_restores:
                self.finetune = list(self.saved_finetune)
        elif cmd == 3 and len(b) >= 2 and b[1] == 3:
            if self.malformed_nvs:
                self._test_reply(bytes([0x80]))
                return
            raw = {'locked': 0x03030201, 'unlocked': 0x03030200,
                   'pending_reboot': 0x15010100}.get(self.nvs_state, 1)
            self._test_reply(bytes([0x81]) + raw.to_bytes(4, 'big'))
        elif cmd == 3 and len(b) >= 2 and b[1] == 1:
            if not self.lock_fails:
                self.nvs_state = 'locked'
            self._test_reply(bytes([0x81]))
        elif cmd == 3 and len(b) >= 2 and b[1] == 2:
            if not self.reject_unlock:
                self.nvs_state = 'unlocked'
            self._test_reply(bytes([0x81]))
        elif cmd == 12 and len(b) >= 2 and b[1] in (2, 4):
            if self.fail_finetune_read:
                self._test_reply(bytes([0x81]))
                return
            action = 4 if self.is_edge else 2
            if b[1] != action:
                self._test_reply(bytes([0x81]))
                return
            payload = bytearray([0x81, 12, b[1], 2])
            for v in self.finetune:
                payload += int(v).to_bytes(2, 'little')
            self._test_reply(bytes(payload))
        elif cmd == 12 and len(b) >= 2 and b[1] == 1:
            if len(b) < 2 + 24:
                self._test_reply(bytes([0x81]))
                return
            vals = [int.from_bytes(bytes(b[2 + i * 2:4 + i * 2]), 'little')
                    for i in range(12)]
            if not self.ignore_writes:
                self.finetune = vals
            self._test_reply(bytes([0x81, 12, 1, 2]))
        elif cmd == 21 and len(b) >= 4 and b[1] in (6, 4):
            idx = b[2]
            ok = self.unlock_modules_ok
            if b[1] == 6:
                if ok:
                    self.modules[idx] = True
                self._test_reply(bytes([0x81, 21, 6, 2 if ok else 1]))
            else:
                if ok:
                    self.modules[idx] = False
                self._test_reply(bytes([0x81, 21, 4, 2 if ok else 1]))
        else:
            self._test_reply(bytes([0x81]))

    def _calib_reply(self, code):
        # The first byte of the 0x83 response word is the report ID itself.
        self.next_calib_reply = _pad(code.to_bytes(4, 'big'))

    def _handle_calib(self, data):
        b = list(data)
        if len(b) < 3:
            self._calib_reply(0)
            return
        op, kind = b[0], b[2]
        if kind == 1:
            if op == 1:
                self.active_calib = 'center'
                self.center_end_first_done = False
                self._calib_reply(0x83010101)
            elif op == 3:
                self._calib_reply(0x83010101)
            elif op == 2:
                if self.fail_center_end:
                    self._calib_reply(0xFFFFFFFF)
                    return
                if self.is_edge and not self.center_end_first_done:
                    self.center_end_first_done = True
                    self._calib_reply(0x83010101)
                elif self.is_edge:
                    self._calib_reply(0x83010103)
                else:
                    self._calib_reply(0x83010102)
        elif kind == 2:
            if op == 1:
                self.active_calib = 'range'
                self.range_end_first_done = False
                self._calib_reply(0x83010201)
            elif op == 2:
                if self.fail_range_end:
                    self._calib_reply(0xFFFFFFFF)
                    return
                if self.is_edge and not self.range_end_first_done:
                    self.range_end_first_done = True
                    self._calib_reply(0x83010201)
                elif self.is_edge:
                    self._calib_reply(0x83010203)
                else:
                    self._calib_reply(0x83010202)
        else:
            self._calib_reply(0xFFFFFFFF)


class SessionFactory:
    def __init__(self, emu, **kwargs):
        self.emu = emu
        self.kwargs = kwargs
        self.tmp = tempfile.TemporaryDirectory()
        self.history = CalibrationHistory(
            os.path.join(self.tmp.name, 'history.json'))

    def session(self, **overrides):
        opts = dict(
            is_edge=self.emu.is_edge,
            bus='usb', virtual=False,
            product_id=0x0DF2 if self.emu.is_edge else 0x0CE6,
            battery_provider=lambda: {'percent': 80},
            history=self.history,
        )
        opts.update(self.kwargs)
        opts.update(overrides)
        return CalibrationSession(self.emu, **opts)

    def close(self):
        self.tmp.cleanup()


class InfoParsingTests(unittest.TestCase):
    def test_parse_info_fields(self):
        info = parse_info(build_info_report('Mar 14 2024', '09:08:07',
                                            hwinfo=0x05001107,
                                            fwversion=0x0110002a,
                                            updversion=0x0453))
        self.assertEqual(info['build_date'], 'Mar 14 2024')
        self.assertEqual(info['build_time'], '09:08:07')
        self.assertEqual(info['firmware_date'], 'Mar 14 2024 09:08:07')
        self.assertEqual(info['hw_version_raw'], 0x05001107)
        self.assertEqual(info['sw_version_raw'], 0x0110002a)
        self.assertEqual(info['update_version'], 0x0453)
        self.assertEqual(build_year(info['firmware_date']), 2024)
        self.assertFalse(is_old_firmware(info['firmware_date']))
        self.assertTrue(is_old_firmware('Jan 29 2021 12:00:00'))
        self.assertTrue(is_future_build('Jan 29 2027 12:00:00', now_year=2026))
        self.assertFalse(is_future_build('Jan 29 2024 12:00:00', now_year=2026))
        self.assertEqual(board_model(0x00000507), 'BDM-030')
        self.assertEqual(board_model(0x00000307), 'BDM-010')
        self.assertEqual(board_model(0x00000907), 'BDM-060R')
        self.assertEqual(board_model(0x00001107), 'BDM-060M')
        self.assertEqual(board_model(0x00001307), 'BDM-060X')
        self.assertEqual(board_model(0, is_edge=True), 'CFI-ZCP1')
        self.assertTrue(board_model(0x99000000).startswith('Unknown'))
        self.assertEqual(serial_color('A12305xxx0000000'), 'Starlight Blue')
        self.assertEqual(serial_color('bad'), '')

    def test_invalid_info_rejected(self):
        with self.assertRaises(CalibrationError):
            parse_info(bytes(64))
        with self.assertRaises(CalibrationError):
            parse_info(build_info_report(byte0=0x21))


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.emu = FakeDualSense()
        self.factory = SessionFactory(self.emu)

    def tearDown(self):
        self.factory.close()

    def test_preflight_happy_path_locks_and_records_original(self):
        session = self.factory.session()
        info = session.preflight()
        self.assertTrue(info['genuine'])
        self.assertEqual(info['serial'], self.emu.serial)
        self.assertEqual(info['board'], 'BDM-030')
        self.assertEqual(info['finetune'], self.emu.finetune)
        self.assertEqual(info['nvs']['status'], 'locked')
        self.assertTrue(info['battery_ok'])
        self.assertEqual(session._saved_ft_baseline, self.emu.finetune)
        key = history_key(self.emu.serial)
        record = self.factory.history.get(key)
        self.assertEqual(record['original']['values'], self.emu.finetune)
        self.factory.history.clear(key)
        self.assertIsNotNone(self.factory.history.get(key)['original'])

    def test_preflight_unlocked_gets_locked_automatically(self):
        emu = FakeDualSense(nvs_state='unlocked')
        factory = SessionFactory(emu)
        try:
            session = factory.session()
            info = session.preflight()
            self.assertEqual(info['nvs']['status'], 'locked')
            sets = [call[2] for call in emu.calls if call[0] == 'set'
                    and call[1] == 0x80]
            self.assertTrue(any(h == '0301' for h in sets))
        finally:
            factory.close()

    def test_preflight_lock_failure_blocks(self):
        self.emu.lock_fails = True
        self.emu.nvs_state = 'unlocked'
        session = self.factory.session()
        with self.assertRaises(CalibrationError) as ctx:
            session.preflight()
        self.assertEqual(ctx.exception.code, 'cannot-lock')

    def test_preflight_pending_reboot_blocks(self):
        self.emu.nvs_state = 'pending_reboot'
        session = self.factory.session()
        with self.assertRaises(CalibrationError) as ctx:
            session.preflight()
        self.assertEqual(ctx.exception.code, 'pending-reboot')

    def test_preflight_clone_and_firmware_checks(self):
        self.emu.fail_read_info = True
        session = self.factory.session()
        with self.assertRaises(CalibrationError) as ctx:
            session.preflight()
        self.assertEqual(ctx.exception.code, 'no-answer')

        emu = FakeDualSense(build_date='Jan 29 2034')
        factory = SessionFactory(emu)
        try:
            session = factory.session()
            with self.assertRaises(CalibrationError) as ctx:
                session.preflight()
            self.assertEqual(ctx.exception.code, 'clone')
        finally:
            factory.close()

        emu = FakeDualSense(build_date='Jan 29 2021')
        factory = SessionFactory(emu)
        try:
            session = factory.session()
            with self.assertRaises(CalibrationError) as ctx:
                session.preflight()
            self.assertEqual(ctx.exception.code, 'old-firmware')
        finally:
            factory.close()

        emu = FakeDualSense()
        emu.fail_finetune_read = True
        factory = SessionFactory(emu)
        try:
            session = factory.session()
            with self.assertRaises(CalibrationError) as ctx:
                session.preflight()
            self.assertEqual(ctx.exception.code, 'clone')
        finally:
            factory.close()

    def test_availability_blocks_bt_virtual(self):
        session = self.factory.session(bus='bt')
        with self.assertRaises(CalibrationError) as ctx:
            session.preflight()
        self.assertEqual(ctx.exception.code, 'bluetooth')
        session = self.factory.session(virtual=True)
        with self.assertRaises(CalibrationError) as ctx:
            session.preflight()
        self.assertEqual(ctx.exception.code, 'virtual')


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.emu = FakeDualSense()
        self.factory = SessionFactory(self.emu)

    def tearDown(self):
        self.factory.close()

    def _set_payloads(self, rid):
        return [call for call in self.emu.calls
                if call[0] == 'set' and call[1] == rid]

    def test_center_quick_sequence_and_commands(self):
        session = self.factory.session()
        session.preflight()
        self.emu.calls.clear()
        self.emu.sleeps.clear()
        session.quick_center_calibration()
        calib = [call[2] for call in self._set_payloads(0x82)]
        self.assertEqual(calib, [
            '010101', '030101', '030101', '030101', '030101', '030101',
            '020101'])
        self.assertEqual(self.emu.sleeps.count(0.1), 5)

    def test_center_and_range_end_edge_double_send(self):
        emu = FakeDualSense(is_edge=True, finetune=[4000 + i for i in range(12)])
        factory = SessionFactory(emu)
        try:
            session = factory.session()
            session.preflight()
            emu.calls.clear()
            session.center_begin()
            session.center_sample()
            session.center_end()
            calib = [call[2] for call in emu.calls
                     if call[0] == 'set' and call[1] == 0x82]
            self.assertEqual(calib[-2:], ['020101', '020101'])
            session.range_begin()
            session.range_end()
            calib = [call[2] for call in emu.calls
                     if call[0] == 'set' and call[1] == 0x82]
            self.assertEqual(calib[-2:], ['020102', '020102'])
        finally:
            factory.close()

    def test_response_mismatch_raises(self):
        session = self.factory.session()
        session.preflight()
        self.emu.fail_center_end = True
        session.center_begin()
        with self.assertRaises(CalibrationError) as ctx:
            session.center_end()
        self.assertEqual(ctx.exception.code, 'calibration-failed')

    def test_finetune_read_write_and_edge_limits(self):
        session = self.factory.session()
        session.preflight()
        values = [v + 1 for v in self.emu.finetune]
        session.write_finetune(values)
        self.assertEqual(self.emu.finetune, values)
        last = [c for c in self.emu.calls
                if c[0] == 'set' and c[1] == 0x80][-1][2]
        self.assertTrue(last.startswith('0c01'))
        self.assertEqual(len(bytes.fromhex(last)), 26)
        self.assertEqual(session.read_finetune(), values)
        with self.assertRaises(CalibrationError):
            session.write_finetune([1] * 11)
        with self.assertRaises(CalibrationError):
            session.write_finetune([70000] + values[1:])

        emu = FakeDualSense(is_edge=True, finetune=[4000 + i for i in range(12)])
        factory = SessionFactory(emu)
        try:
            es = factory.session()
            es.preflight()
            self.assertEqual(es.read_finetune(), emu.finetune)
            with self.assertRaises(CalibrationError):
                es.write_finetune([5000] + emu.finetune[1:])
            sets = [c[2] for c in emu.calls
                    if c[0] == 'set' and c[1] == 0x80]
            self.assertTrue(any(h.startswith('0c04') for h in sets))
        finally:
            factory.close()

    def test_save_ds5_requires_battery_and_sequence(self):
        session = self.factory.session()
        session.preflight()
        session.save_permanent()
        pay = [c[2] for c in self.emu.calls if c[0] == 'set' and c[1] == 0x80]
        self.assertTrue(any(h == '03026532400c' for h in pay))
        self.assertTrue(any(h == '0301' for h in pay))
        idx_unlock = max(i for i, h in enumerate(pay) if h.startswith('0302'))
        idx_lock = max(i for i, h in enumerate(pay) if h == '0301')
        self.assertLess(idx_unlock, idx_lock)

        for battery in (None, {'percent': 29}, {'percent': 0}):
            emu = FakeDualSense()
            factory = SessionFactory(emu)
            try:
                s = factory.session(battery_provider=lambda b=battery: b)
                s.preflight()
                with self.assertRaises(CalibrationError) as ctx:
                    s.save_permanent()
                self.assertEqual(ctx.exception.code, 'low-battery')
                emu.calls.clear()
                with self.assertRaises(CalibrationError):
                    s.save_permanent()
                self.assertEqual(
                    [c for c in emu.calls if c[0] == 'set' and c[1] == 0x80], [])
            finally:
                factory.close()

    def test_save_edge_sequence_and_pending_reboot(self):
        emu = FakeDualSense(is_edge=True, finetune=[4000 + i for i in range(12)])
        factory = SessionFactory(emu)
        try:
            session = factory.session()
            session.preflight()
            emu.calls.clear()
            emu.sleeps.clear()
            session.save_permanent()
            test_cmds = [c[2] for c in emu.calls
                         if c[0] == 'set' and c[1] == 0x80]
            self.assertTrue(any(h.startswith('1506') for h in test_cmds))
            self.assertTrue(any(h.startswith('1504') for h in test_cmds))
            self.assertEqual(emu.modules, [False, False])
            self.assertTrue(any(h.startswith('0c01') for h in test_cmds))
            self.assertIn(0.1, emu.sleeps)
            self.assertIn(0.25, emu.sleeps)

            emu2 = FakeDualSense(is_edge=True,
                                 finetune=[4000 + i for i in range(12)])
            emu2.lock_fails = True
            factory2 = SessionFactory(emu2)
            try:
                s2 = factory2.session()
                s2.preflight()
                emu2.calls.clear()
                with self.assertRaises(CalibrationError):
                    s2.save_permanent()
                self.assertEqual(emu2.modules, [False, False])
                locked = [c[2] for c in emu2.calls
                          if c[0] == 'set' and c[1] == 0x80
                          and c[2].startswith('1504')]
                self.assertGreaterEqual(len(locked), 2)
            finally:
                factory2.close()
        finally:
            factory.close()

    def test_writes_require_preflight_and_save_can_flush_expected_values(self):
        session = self.factory.session()
        with self.assertRaises(CalibrationError) as ctx:
            session.write_finetune([1] * 12)
        self.assertEqual(ctx.exception.code, 'not-ready')
        with self.assertRaises(CalibrationError) as ctx:
            session.save_permanent()
        self.assertEqual(ctx.exception.code, 'not-ready')
        baseline = session.preflight()['finetune']
        expected = [v + 7 for v in baseline]
        session.save_permanent(expected_values=expected)
        self.assertEqual(self.emu.finetune, expected)
        self.assertEqual(session._finetune, expected)
        # expected values must be written before the unlock/lock flash
        pay = [c[2] for c in self.emu.calls
               if c[0] == 'set' and c[1] == 0x80]
        idx_write = max(i for i, h in enumerate(pay) if h.startswith('0c01'))
        idx_unlock = max(i for i, h in enumerate(pay) if h.startswith('0302'))
        self.assertLess(idx_write, idx_unlock)

    def test_save_lock_failure_raises_and_restores_attempt(self):
        session = self.factory.session()
        session.preflight()
        self.emu.lock_fails = True
        with self.assertRaises(CalibrationError) as ctx:
            session.save_permanent()
        self.assertEqual(ctx.exception.code, 'cannot-lock')
        # A second lock attempt must have been made after the failure.
        lock_cmds = [c[2] for c in self.emu.calls
                     if c[0] == 'set' and c[1] == 0x80 and c[2] == '0301']
        self.assertGreaterEqual(len(lock_cmds), 2)

    def test_save_readback_mismatch_raises_verify_failed(self):
        session = self.factory.session()
        baseline = session.preflight()['finetune']
        self.emu.ignore_writes = True
        with self.assertRaises(CalibrationError) as ctx:
            session.save_permanent(expected_values=[v + 9 for v in baseline])
        self.assertEqual(ctx.exception.code, 'verify-failed')
        # A failed readback (no response) must never be reported as success.
        emu = FakeDualSense()
        factory = SessionFactory(emu)
        try:
            s = factory.session()
            s.preflight()
            emu.fail_finetune_read = True
            with self.assertRaises(CalibrationError) as ctx:
                s.save_permanent()
            self.assertEqual(ctx.exception.code, 'verify-failed')
        finally:
            factory.close()

    def test_malformed_nvs_status_response_rejected(self):
        session = self.factory.session()
        session.preflight()
        self.emu.malformed_nvs = True
        with self.assertRaises(CalibrationError) as ctx:
            session.query_nv_status()
        self.assertEqual(ctx.exception.code, 'unreadable')

    def test_close_waits_for_active_transaction(self):
        import threading
        session = self.factory.session()
        session.preflight()
        session._tx.acquire()
        closed = []
        t = threading.Thread(target=lambda: (session.close(), closed.append(True)))
        t.start()
        import time as _time
        _time.sleep(0.05)
        self.assertTrue(t.is_alive())
        self.assertFalse(session._closed)
        session._tx.release()
        t.join(1.0)
        self.assertFalse(t.is_alive())
        self.assertTrue(session._closed)

    def test_save_rejected_unlock_does_not_report_success(self):
        session = self.factory.session()
        session.preflight()
        self.emu.reject_unlock = True
        with self.assertRaises(CalibrationError) as ctx:
            session.save_permanent()
        self.assertEqual(ctx.exception.code, 'save-rejected')
        self.assertEqual(self.emu.nvs_state, 'locked')

    def test_cancel_in_progress_resets_center_and_range(self):
        session = self.factory.session()
        session.preflight()
        self.emu.calls.clear()
        session.center_begin()
        self.assertTrue(session._center_active)
        session.cancel_in_progress()
        self.assertFalse(session._center_active)
        resets = [c for c in self.emu.calls
                  if c[0] == 'set' and c[1] == 0x80 and c[2].startswith('0101')]
        self.assertGreaterEqual(len(resets), 1)
        session.start_range()
        self.assertIsNotNone(session._range_tracker)
        session.cancel_in_progress()
        self.assertIsNone(session._range_tracker)
        ends = [c[2] for c in self.emu.calls
                if c[0] == 'set' and c[1] == 0x82]
        self.assertIn('020102', ends)

    def test_undo_temporary_restores_and_verifies(self):
        session = self.factory.session()
        baseline = session.preflight()['finetune']
        session.write_finetune([v + 5 for v in baseline])
        self.assertTrue(session.undo_temporary())
        self.assertEqual(self.emu.finetune, baseline)

        emu = FakeDualSense()
        factory = SessionFactory(emu)
        try:
            s = factory.session()
            base = s.preflight()['finetune']
            emu.reset_restores = False
            s.write_finetune([v + 3 for v in base])
            with self.assertRaises(CalibrationError) as ctx:
                s.undo_temporary()
            self.assertEqual(ctx.exception.code, 'undo-unverified')
        finally:
            factory.close()

        emu = FakeDualSense()
        factory = SessionFactory(emu)
        try:
            s = factory.session()
            base = s.preflight()['finetune']
            s.write_finetune([v + 3 for v in base])
            emu.fail_finetune_read = True
            with self.assertRaises(CalibrationError) as ctx:
                s.undo_temporary()
            self.assertEqual(ctx.exception.code, 'undo-unverified')
        finally:
            factory.close()


class HidTransportTests(unittest.TestCase):
    def _link(self, result=True):
        return types.SimpleNamespace(
            calls=[],
            result=result,
            get_feature=lambda rid, size=64: bytes([rid]) + bytes(size - 1),
            set_feature=lambda rid, data: (self._record(rid, data), True)[1],
        )

    @staticmethod
    def _record(rid, data):
        pass

    def test_set_feature_prefix_padding_and_false_result(self):
        from ds5.calibrate import HidTransport
        sets = []

        class Link:
            def set_feature(self, rid, data):
                sets.append((rid, bytes(data)))
                return True

            def get_feature(self, rid, size=64):
                return bytes([rid]) + bytes(size - 1)

        tr = HidTransport(Link())
        tr.set_feature(0x80, bytes((1, 2)))
        rid, data = sets[-1]
        self.assertEqual(rid, 0x80)
        self.assertEqual(len(data), 64)
        self.assertEqual(data[:3], bytes((0x80, 1, 2)))
        self.assertEqual(tr.get_feature(0x81)[0], 0x81)

        class RejectLink(Link):
            def set_feature(self, rid, data):
                return False

        tr2 = HidTransport(RejectLink())
        with self.assertRaises(CalibrationError) as ctx:
            tr2.set_feature(0x80, bytes((1, 2)))
        self.assertEqual(ctx.exception.code, 'io-error')


class SessionIncrementTests(unittest.TestCase):
    def setUp(self):
        self.emu = FakeDualSense()
        self.factory = SessionFactory(self.emu)

    def tearDown(self):
        self.factory.close()

    def test_saved_baseline_copy_and_sleep_public(self):
        session = self.factory.session()
        self.assertIsNone(session.saved_baseline)
        session.preflight()
        baseline = session.saved_baseline
        self.assertEqual(baseline, self.emu.finetune)
        baseline[0] = 1234
        self.assertEqual(session.saved_baseline, self.emu.finetune)
        self.emu.sleeps.clear()
        session.sleep(0.25)
        self.assertEqual(self.emu.sleeps, [0.25])
        session.sleep(0.1)
        self.assertEqual(self.emu.sleeps, [0.25, 0.1])

    def test_reload_finetune_trace_and_errors(self):
        session = self.factory.session()
        with self.assertRaises(CalibrationError) as ctx:
            session.reload_finetune()
        self.assertEqual(ctx.exception.code, 'not-ready')
        self.assertEqual(self.emu.calls, [])

        session.preflight()
        self.emu.calls.clear()
        self.emu.sleeps.clear()
        values = session.reload_finetune()
        self.assertEqual(values, self.emu.finetune)
        self.assertEqual(self.emu.sleeps, [0.1])
        self.assertEqual(self.emu.calls, [
            ('set', 0x80, '0303'), ('get', 0x81),
            ('set', 0x80, '0c02'), ('get', 0x81)])
        # _finetune updated, _ft_model untouched (still None).
        self.assertEqual(session._finetune, self.emu.finetune)
        self.assertIsNone(session._ft_model)

        self.emu.calls.clear()
        self.emu.fail_finetune_read = True
        with self.assertRaises(CalibrationError) as ctx:
            session.reload_finetune()
        self.assertEqual(ctx.exception.code, 'clone')
        self.assertEqual(self.emu.calls, [
            ('set', 0x80, '0303'), ('get', 0x81),
            ('set', 0x80, '0c02'), ('get', 0x81)])
        self.assertEqual(self.emu.sleeps, [0.1, 0.1])

    def test_load_finetune_wrapper_trace_model_and_baseline(self):
        # No info => implicit preflight happens once.
        session = self.factory.session()
        values = session.load_finetune()
        self.assertEqual(values, self.emu.finetune)
        infos = [c for c in self.emu.calls if c[0] == 'get' and c[1] == 0x20]
        self.assertEqual(len(infos), 1)
        model = session._ft_model
        self.assertIsNotNone(model)
        self.assertEqual(model.saved, self.emu.finetune)

        # Info present => no new preflight; existing model not modified.
        session2 = self.factory.session()
        session2.preflight()
        existing = FinetuneModel([50] * 12, is_edge=False)
        existing.saved = [60] * 12
        session2._ft_model = existing
        session2._saved_ft_baseline = [777] * 12
        self.emu.calls.clear()
        self.emu.sleeps.clear()
        vals2 = session2.load_finetune()
        self.assertEqual(vals2, self.emu.finetune)
        self.assertIs(session2._ft_model, existing)
        self.assertEqual(existing.saved, [60] * 12)
        self.assertFalse(any(c[0] == 'get' and c[1] == 0x20
                             for c in self.emu.calls))
        self.assertEqual(self.emu.calls, [
            ('set', 0x80, '0303'), ('get', 0x81),
            ('set', 0x80, '0c02'), ('get', 0x81)])
        self.assertEqual(self.emu.sleeps, [0.1])

        # Model created from reload values, baseline copied when truthy.
        session3 = self.factory.session()
        session3.preflight()
        session3._saved_ft_baseline = [888] * 12
        session3._ft_model = None
        session3.load_finetune()
        self.assertEqual(session3._ft_model.saved, [888] * 12)

    def _entry(self, values, *, note=''):
        return {
            'id': 'flash-123456', 'ts': 123.456, 'type': 'save',
            'values': list(values), 'saved': True, 'note': note,
            'before': {'L': {'drift': 0.01}}, 'after': None,
        }

    def test_save_permanent_history_entry_and_baseline_ds5(self):
        session = self.factory.session()
        info = session.preflight()
        base = info['finetune']
        session.load_finetune()
        expected = [v + 5 for v in base]
        entry = self._entry(expected)
        result = session.save_permanent(expected_values=expected,
                                       history_entry=entry)
        self.assertTrue(result['success'])
        self.assertFalse(result['pending_reboot'])
        self.assertIsNone(result['history_error'])
        self.assertEqual(session.saved_baseline, expected)
        self.assertEqual(session._saved_ft_baseline, expected)
        self.assertEqual(session._ft_model.saved, expected)
        key = history_key(self.emu.serial)
        record = self.factory.history.get(key)
        self.assertEqual(record['saved_values'], expected)
        self.assertEqual(record['entries'][-1]['id'], 'flash-123456')
        self.assertEqual(record['entries'][-1]['values'], expected)
        self.assertTrue(record['entries'][-1]['saved'])
        self.assertEqual(record['entries'][-1]['type'], 'save')

    def test_save_permanent_pending_reboot_edge_updates_baseline_history(self):
        import unittest.mock as mock_mod
        emu = FakeDualSense(is_edge=True, finetune=[4000 + i for i in range(12)])
        factory = SessionFactory(emu)
        try:
            session = factory.session()
            info = session.preflight()
            base = info['finetune']
            expected = [v + 3 for v in base]
            entry = self._entry(expected, note='Edge 保存后需重启')
            q = {'status': 'locked', 'locked': True}
            q2 = {'status': 'unlocked', 'locked': False}
            q3 = {'status': 'pending_reboot', 'locked': None}
            with mock_mod.patch.object(
                    session, 'query_nv_status', side_effect=[q, q2, q3]):
                result = session.save_permanent(
                    expected_values=expected, history_entry=entry)
            self.assertTrue(result['pending_reboot'])
            self.assertIsNone(result['history_error'])
            self.assertEqual(session.saved_baseline, expected)
            key = history_key(emu.serial)
            self.assertEqual(factory.history.get_saved_values(key), expected)
            self.assertEqual(
                factory.history.get(key)['entries'][-1]['note'],
                'Edge 保存后需重启')
        finally:
            factory.close()

    def test_save_permanent_history_error_skipped_without_serial(self):
        class BrokenHistory:
            def set_saved_values(self, *_a, **_k):
                raise OSError('disk full')

            def add_entry(self, *_a, **_k):
                raise AssertionError('add_entry must be skipped after failure')

        session = self.factory.session()
        info = session.preflight()
        expected = [v + 1 for v in info['finetune']]
        session.history = BrokenHistory()
        result = session.save_permanent(
            expected_values=expected,
            history_entry=self._entry(expected))
        self.assertTrue(result['success'])
        self.assertEqual(result['history_error'], 'disk full')
        self.assertEqual(session.saved_baseline, expected)

        emu = FakeDualSense(serial='')
        factory = SessionFactory(emu)
        try:
            s = factory.session(serial_hint='')
            info = s.preflight()
            self.assertEqual(info['serial'], '')
            expected = [v + 2 for v in info['finetune']]
            result = s.save_permanent(
                expected_values=expected,
                history_entry=self._entry(expected))
            self.assertIsNone(result['history_error'])
            self.assertEqual(s.saved_baseline, expected)
            self.assertEqual(factory.history.controllers(), {})
        finally:
            factory.close()

    def test_save_permanent_history_error_empty_message_uses_type_name(self):
        class EmptyErrorHistory:
            def set_saved_values(self, *_a, **_k):
                raise OSError()

            def add_entry(self, *_a, **_k):
                raise AssertionError('add_entry must be skipped after failure')

        session = self.factory.session()
        info = session.preflight()
        expected = [v + 2 for v in info['finetune']]
        session.history = EmptyErrorHistory()
        result = session.save_permanent(
            expected_values=expected,
            history_entry=self._entry(expected))
        self.assertTrue(result['success'])
        self.assertEqual(result['history_error'], 'OSError')
        self.assertEqual(session.saved_baseline, expected)

    def test_save_failure_does_not_touch_baseline_or_history(self):
        session = self.factory.session()
        info = session.preflight()
        base = info['finetune']
        session.load_finetune()
        key = history_key(self.emu.serial)
        before_entries = list(self.factory.history.get(key)['entries'])
        self.emu.ignore_writes = True
        expected = [v + 9 for v in base]
        with self.assertRaises(CalibrationError) as ctx:
            session.save_permanent(expected_values=expected,
                                   history_entry=self._entry(expected))
        self.assertEqual(ctx.exception.code, 'verify-failed')
        self.assertEqual(session.saved_baseline, base)
        self.assertEqual(session._ft_model.saved, base)
        record = self.factory.history.get(key)
        self.assertEqual(record['saved_values'], base)
        self.assertEqual(record['entries'], before_entries)

    def test_undo_temporary_trace_single_range_end(self):
        session = self.factory.session()
        session.preflight()
        session.start_range()
        self.emu.calls.clear()
        self.emu.sleeps.clear()
        self.assertTrue(session.undo_temporary())
        calib = [c[2] for c in self.emu.calls
                 if c[0] == 'set' and c[1] == 0x82]
        self.assertEqual(calib.count('020102'), 1)
        self.assertEqual(calib, ['020102'])
        # Reset is sent after range end; verify sleep order/values.
        test_sets = [c[2] for c in self.emu.calls
                     if c[0] == 'set' and c[1] == 0x80]
        self.assertIn('0101', test_sets)
        self.assertEqual(self.emu.sleeps[0], cal.RESET_SETTLE)
        self.assertIn(0.1, self.emu.sleeps)


if __name__ == '__main__':
    unittest.main()
