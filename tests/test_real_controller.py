"""Real DualSense hardware integration tests (read-only by default).

Run from the repository root with:

    .venv/bin/python -m unittest tests.test_real_controller -v

Safety guarantees:
- Devices are discovered via ``ds5.device.enumerate_devices()``; no fixed
  ``/dev/hidrawN`` path is hard-coded.
- HID reads use short non-blocking read-only opens and always close the fd.
- Feature reports are fetched read-only (``HIDIOCGFEATURE``); permission
  failures skip the test instead of failing the suite.
- No permissions, udev rules, PipeWire/PulseAudio configuration, or default
  output sinks are modified. No microphone or bridge is started.
- Output reports are only *built* and CRC-checked by default. A short safe
  vibration pulse followed immediately by a stop/trigger-off report is sent
  only when ``DS5_HARDWARE_ACTUATE=1`` is explicitly set.
- Each hardware interaction is short (total hardware tests aim for < 10 s).
"""
from __future__ import annotations

import errno
import json
import math
import os
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import PIDS, PID_EDGE, VID, audio, hidproto, triggers  # noqa: E402
from ds5.device import enumerate_devices  # noqa: E402


def _discover():
    try:
        return enumerate_devices(), None
    except Exception as exc:  # keep import safe even on restricted sysfs
        return [], f'{type(exc).__name__}: {exc}'


DEVICES, ENUM_ERROR = _discover()
_NO_DEVICE_REASON = 'no DualSense hidraw device enumerated'
if ENUM_ERROR:
    _NO_DEVICE_REASON += f' ({ENUM_ERROR})'


def _emit(section, payload):
    summary = {'section': section}
    summary.update(payload)
    try:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        sys.stdout.flush()
    except Exception:
        pass


def _summarize_ms(values):
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return {'count': 0, 'min_ms': None, 'p50_ms': None,
                'p95_ms': None, 'max_ms': None}
    ordered = sorted(vals)

    def _pct(q):
        if len(ordered) == 1:
            return ordered[0]
        pos = (len(ordered) - 1) * q
        lo = int(math.floor(pos))
        hi = int(math.ceil(pos))
        if lo == hi:
            return ordered[lo]
        frac = pos - lo
        return ordered[lo] * (1.0 - frac) + ordered[hi] * frac

    return {
        'count': len(ordered),
        'min_ms': round(ordered[0], 3),
        'p50_ms': round(_pct(0.50), 3),
        'p95_ms': round(_pct(0.95), 3),
        'max_ms': round(ordered[-1], 3),
    }


def _device_summary(dev):
    return {
        'path': dev.path,
        'vendor': f'0x{int(dev.vendor):04x}',
        'product': f'0x{int(dev.product):04x}',
        'bus': dev.bus,
        'name': dev.name,
        'uniq': dev.uniq,
        'hid_id': dev.hid_id,
        'virtual': bool(dev.virtual),
        'is_edge': bool(dev.is_edge),
    }


def _bus_rank(dev):
    bus = str(getattr(dev, 'bus', '')).lower()
    if bus == 'usb':
        return 0
    if bus == 'bt':
        return 1
    return 2


def _candidates():
    # Prefer a physical device over the vhci virtual node; USB before BT;
    # never rely on a fixed /dev/hidrawN path.
    return sorted(
        DEVICES,
        key=lambda d: (bool(getattr(d, 'virtual', False)),
                       _bus_rank(d), str(getattr(d, 'path', ''))))


def _is_permission_error(exc):
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, 'errno', None) in (errno.EACCES, errno.EPERM)


def _close_device(dev):
    if dev is None:
        return
    try:
        dev.close()
    except Exception:
        pass


def _open_first_readonly(test_case):
    failures = []
    for dev in _candidates():
        try:
            dev.open(readonly=True, nonblocking=True)
            return dev
        except OSError as exc:
            failures.append(
                f'{dev.path} ({dev.bus}): {type(exc).__name__}: {exc}')
            _close_device(dev)
    test_case.skipTest(
        'no DualSense hidraw node could be opened read-only: '
        + ('; '.join(failures) if failures else 'none enumerated'))


def _open_first_readwrite(test_case):
    failures = []
    for dev in _candidates():
        try:
            dev.open(readonly=False, nonblocking=True)
            return dev
        except OSError as exc:
            failures.append(
                f'{dev.path} ({dev.bus}): {type(exc).__name__}: {exc}')
            _close_device(dev)
    test_case.skipTest(
        'no DualSense hidraw node could be opened read/write: '
        + ('; '.join(failures) if failures else 'none enumerated'))


def _report_size(dev):
    return hidproto.BT_INPUT_SIZE if getattr(dev, 'bus', None) == 'bt' \
        else hidproto.USB_INPUT_SIZE


_FEATURE_CALL_TIMEOUT = 1.0
_FEATURE_TOTAL_TIMEOUT = 5.0


def _get_feature_with_timeout(dev, report_id, size, timeout):
    """Run a feature ioctl in a daemon thread so a block cannot hang tests."""
    outcome = {}

    def _worker():
        try:
            outcome['data'] = dev.get_feature(report_id, size)
        except Exception as exc:
            outcome['error'] = exc

    worker = threading.Thread(
        target=_worker, daemon=True,
        name=f'ds5-feature-{report_id:02x}')
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError(
            f'feature report 0x{report_id:02x} read timed out '
            f'after {timeout:.3f}s')
    if 'error' in outcome:
        raise outcome['error']
    return outcome.get('data')


def _parse_input_report(data):
    if not data:
        return None
    try:
        if data[0] == hidproto.USB_INPUT_ID and len(data) >= hidproto.USB_INPUT_SIZE:
            return hidproto.parse_input_usb(data)
        if data[0] == hidproto.BT_INPUT_ID and len(data) >= hidproto.BT_INPUT_SIZE:
            # BT input report 0x31 with low nibble 2 carries Opus mic frames.
            if len(data) > 1 and (data[1] & 0x0F) == 2:
                return None
            return hidproto.parse_input_bt(data)
    except (ValueError, IndexError):
        return None
    return None


def _measure_read_latency(dev, size, duration=0.5, timeout_ms=15,
                          max_calls=500):
    report_latencies = []
    timeout_latencies = []
    call_latencies = []
    report_intervals = []
    reports = []
    errors = []
    calls = 0
    last_report_at = None
    start = time.perf_counter()
    deadline = start + duration
    while time.perf_counter() < deadline and calls < max_calls:
        t0 = time.perf_counter()
        data = None
        error = None
        try:
            data = dev.read_report(size, timeout_ms=timeout_ms)
        except (BlockingIOError, InterruptedError):
            data = None
        except OSError as exc:
            error = exc
        dt_ms = (time.perf_counter() - t0) * 1000.0
        calls += 1
        call_latencies.append(dt_ms)
        if error is not None:
            errors.append(f'{type(error).__name__}: {error}')
            break
        if data is None:
            timeout_latencies.append(dt_ms)
        else:
            report_latencies.append(dt_ms)
            now = time.perf_counter()
            if last_report_at is not None:
                report_intervals.append((now - last_report_at) * 1000.0)
            last_report_at = now
            reports.append(bytes(data))
            if dt_ms < 0.2:
                time.sleep(0.0005)
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    return {
        'calls': calls,
        'received': len(reports),
        'timeouts': len(timeout_latencies),
        'errors': errors,
        'elapsed_ms': round(elapsed_ms, 3),
        'call_latency_ms': _summarize_ms(call_latencies),
        'report_latency_ms': _summarize_ms(report_latencies),
        'timeout_latency_ms': _summarize_ms(timeout_latencies),
        'report_interval_ms': _summarize_ms(report_intervals),
        'reports': reports,
    }


def _write_with_retry(dev, data, attempts=4):
    last_exc = None
    for attempt in range(attempts):
        try:
            return dev.write_report(data)
        except BlockingIOError as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(0.005)
    if last_exc is not None:
        raise last_exc
    return 0


@unittest.skipUnless(DEVICES, _NO_DEVICE_REASON)
class RealDevicePropertiesTests(unittest.TestCase):
    def test_enumerated_devices_have_valid_properties(self):
        devices = enumerate_devices()
        if not devices:
            self.skipTest('no DualSense device enumerated at test time')
        rows = []
        for dev in devices:
            self.assertEqual(dev.vendor, VID, dev.path)
            self.assertIn(dev.product, PIDS, dev.path)
            self.assertIn(dev.bus, ('usb', 'bt'), dev.path)
            self.assertIsInstance(dev.path, str)
            self.assertTrue(dev.path)
            self.assertTrue(os.path.basename(dev.path).startswith('hidraw'),
                            dev.path)
            self.assertIsInstance(dev.uniq, str)
            self.assertIsInstance(dev.hid_id, str)
            self.assertTrue(dev.hid_id, dev.path)
            self.assertIn('054C', dev.hid_id.upper(), dev.path)
            self.assertIsInstance(dev.virtual, bool)
            self.assertEqual(dev.is_edge, dev.product == PID_EDGE)
            rows.append(_device_summary(dev))
        _emit('real_device_properties', {
            'count': len(rows),
            'physical_count': sum(1 for r in rows if not r['virtual']),
            'virtual_count': sum(1 for r in rows if r['virtual']),
            'devices': rows,
        })


@unittest.skipUnless(DEVICES, _NO_DEVICE_REASON)
class RealHidInputTests(unittest.TestCase):
    def test_read_input_reports_readonly(self):
        dev = _open_first_readonly(self)
        try:
            size = _report_size(dev)
            result = _measure_read_latency(dev, size, duration=0.5,
                                           timeout_ms=15, max_calls=400)
        finally:
            _close_device(dev)
        reports = result.pop('reports', [])
        lengths = set()
        parsed_count = 0
        battery_samples = []
        for index, data in enumerate(reports):
            self.assertGreater(len(data), 0)
            self.assertLessEqual(len(data), size)
            lengths.add(len(data))
            parsed = _parse_input_report(data)
            if parsed is not None:
                parsed_count += 1
                if len(battery_samples) < 5:
                    battery_samples.append(parsed.get('battery'))
                if index == 0:
                    self.assertEqual(parsed['l2'], data[5]
                                     if data[0] == hidproto.USB_INPUT_ID
                                     else data[6])
        payload = {
            'device': _device_summary(dev),
            'report_size': size,
            'observed_lengths': sorted(lengths),
            'parsed_input_reports': parsed_count,
            'battery_samples': battery_samples,
        }
        payload.update(result)
        _emit('real_input_readonly', payload)
        if result['errors']:
            self.skipTest(
                f"hidraw read error on {dev.bus}: {result['errors'][-1]}")
        if result['received'] == 0:
            self.skipTest(
                'no input reports observed during 0.5 s read-only polling; '
                'cannot validate report parsing or latency')
        self.assertGreater(result['received'], 0)
        self.assertGreater(parsed_count, 0,
                           'received input reports were not parseable')
        self.assertLessEqual(parsed_count, result['received'])
        self.assertEqual(len(battery_samples), min(parsed_count, 5))
        self.assertGreaterEqual(result['calls'], 1)
        self.assertEqual(result['received'] + result['timeouts'],
                         result['calls'])
        self.assertGreaterEqual(result['call_latency_ms']['min_ms'], 0)
        self.assertIsNotNone(result['call_latency_ms']['p50_ms'])
        self.assertIsNotNone(result['call_latency_ms']['p95_ms'])

    def test_battery_parse_from_real_input_report(self):
        dev = _open_first_readonly(self)
        samples = []
        read_latencies = []
        try:
            size = _report_size(dev)
            deadline = time.perf_counter() + 0.75
            while time.perf_counter() < deadline and not samples:
                t0 = time.perf_counter()
                try:
                    data = dev.read_report(size, timeout_ms=15)
                except (BlockingIOError, InterruptedError):
                    data = None
                except OSError as exc:
                    if _is_permission_error(exc):
                        self.skipTest(
                            f'permission denied reading {dev.path}: {exc}')
                    self.skipTest(f'hidraw read failed on {dev.path}: {exc}')
                dt_ms = (time.perf_counter() - t0) * 1000.0
                read_latencies.append(dt_ms)
                if not data:
                    continue
                parsed = _parse_input_report(data)
                if parsed is None:
                    continue
                # parse_input_* exposes the integer battery level; the full
                # (level, state) tuple comes from battery_status_byte/battery.
                battery = parsed.get('battery')
                self.assertIsInstance(battery, int)
                self.assertTrue(0 <= battery <= 100)
                offset = 53 if data[0] == hidproto.USB_INPUT_ID else 54
                self.assertGreater(len(data), offset)
                raw_status = data[offset]
                status_pair = hidproto.battery_status_byte(raw_status)
                level, state = status_pair
                self.assertTrue(0 <= level <= 100)
                self.assertIn(state, ('full', 'charging', 'discharging',
                                      'not_charging', 'unknown'))
                self.assertEqual(battery, level)
                self.assertEqual(battery,
                                 hidproto.battery_status_byte(raw_status)[0])
                self.assertEqual(hidproto.battery(data), status_pair)
                self.assertEqual(battery, hidproto.battery(data)[0])
                samples.append({
                    'report_id': f'0x{data[0]:02x}',
                    'raw_status': f'0x{raw_status:02x}',
                    'level': level,
                    'state': state,
                    'latency_ms': round(dt_ms, 3),
                })
        finally:
            _close_device(dev)
        if not samples:
            self.skipTest(
                'no standard input report observed within 0.75 s; '
                'battery status not sampled')
        _emit('real_battery', {
            'device': _device_summary(dev),
            'samples': samples,
            'read_latency_ms': _summarize_ms(read_latencies),
        })


@unittest.skipUnless(DEVICES, _NO_DEVICE_REASON)
class RealInputLatencyTests(unittest.TestCase):
    def test_usb_or_bt_read_latency_percentiles_and_timeouts(self):
        dev = _open_first_readonly(self)
        try:
            size = _report_size(dev)
            result = _measure_read_latency(dev, size, duration=0.5,
                                           timeout_ms=15, max_calls=500)
        finally:
            _close_device(dev)
        reports = result.pop('reports', [])
        result.update({
            'device': _device_summary(dev),
            'connection': dev.bus,
            'is_usb': dev.bus == 'usb',
            'is_bt': dev.bus == 'bt',
            'observed_lengths': sorted({len(r) for r in reports}),
            'mode': 'read-only hidraw polling; bridge backend not started',
        })
        _emit('real_input_latency', result)
        if result['errors']:
            self.skipTest(
                f"hidraw read error on {dev.bus}: {result['errors'][-1]}")
        self.assertIn(dev.bus, ('usb', 'bt'))
        self.assertGreaterEqual(result['calls'], 1)
        self.assertEqual(result['received'] + result['timeouts'],
                         result['calls'])
        self.assertIsNotNone(result['call_latency_ms']['p50_ms'])
        self.assertIsNotNone(result['call_latency_ms']['p95_ms'])
        if result['received']:
            self.assertIsNotNone(result['report_latency_ms']['p50_ms'])
            self.assertIsNotNone(result['report_latency_ms']['p95_ms'])
        else:
            # Timeout-only behavior is valid; timeout latency is recorded.
            self.assertGreater(result['timeouts'], 0)
            self.assertIsNotNone(result['timeout_latency_ms']['p50_ms'])
            self.assertIsNotNone(result['timeout_latency_ms']['p95_ms'])


@unittest.skipUnless(DEVICES, _NO_DEVICE_REASON)
class RealFeatureReportTests(unittest.TestCase):
    FEATURES = (
        (0x09, 20, 'pairing_info'),
        (0x05, 41, 'calibration'),
        (0x20, 64, 'firmware_info'),
    )

    def test_read_feature_reports_readonly_and_latency(self):
        dev = _open_first_readonly(self)
        samples = {}
        errors = {}
        permission_error = None
        timeout_error = None
        deadline = time.monotonic() + _FEATURE_TOTAL_TIMEOUT
        try:
            for report_id, size, label in self.FEATURES:
                latencies = []
                last_data = None
                try:
                    for _ in range(3):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            timeout_error = TimeoutError(
                                f'feature report phase exceeded '
                                f'{_FEATURE_TOTAL_TIMEOUT:.1f}s deadline')
                            errors[f'0x{report_id:02x}'] = (
                                f'TimeoutError: {timeout_error}')
                            break
                        try:
                            t0 = time.perf_counter()
                            data = _get_feature_with_timeout(
                                dev, report_id, size,
                                min(_FEATURE_CALL_TIMEOUT, remaining))
                        except TimeoutError as exc:
                            timeout_error = exc
                            errors[f'0x{report_id:02x}'] = (
                                f'TimeoutError: {exc}')
                            # Closing the fd may fail/unblock the daemon ioctl.
                            _close_device(dev)
                            break
                        dt_ms = (time.perf_counter() - t0) * 1000.0
                        self.assertIsInstance(data, (bytes, bytearray))
                        self.assertEqual(len(data), size)
                        self.assertEqual(data[0], report_id)
                        last_data = bytes(data)
                        latencies.append(dt_ms)
                except PermissionError as exc:
                    permission_error = exc
                    errors[f'0x{report_id:02x}'] = (
                        f'PermissionError: {exc}')
                    break
                except OSError as exc:
                    errors[f'0x{report_id:02x}'] = (
                        f'{type(exc).__name__}: {exc}')
                    if _is_permission_error(exc):
                        permission_error = exc
                        break
                    continue
                if timeout_error is not None:
                    break
                samples[f'0x{report_id:02x}'] = {
                    'label': label,
                    'size': size,
                    'prefix_hex': last_data[:8].hex() if last_data else '',
                    'latency_ms': _summarize_ms(latencies),
                }
        finally:
            _close_device(dev)
        _emit('real_feature_reports', {
            'device': _device_summary(dev),
            'samples': samples,
            'errors': errors,
            'timed_out': timeout_error is not None,
        })
        if timeout_error is not None:
            self.skipTest(
                'feature report ioctl timed out; skipping to avoid blocking '
                f'the test process: {timeout_error}')
        if permission_error is not None:
            self.skipTest(
                'feature report ioctl requires permissions: '
                f'{permission_error}')
        if not samples:
            self.skipTest(f'no feature report readable: {errors}')
        self.assertEqual(set(samples), {'0x09', '0x05', '0x20'},
                         f'missing feature reports: {errors}')
        for key, sample in samples.items():
            self.assertEqual(sample['latency_ms']['count'], 3, key)
            self.assertIsNotNone(sample['latency_ms']['p50_ms'], key)
            self.assertIsNotNone(sample['latency_ms']['p95_ms'], key)


@unittest.skipUnless(DEVICES, _NO_DEVICE_REASON)
class RealOutputBuildSafetyTests(unittest.TestCase):
    def test_build_output_reports_and_crc_without_writing(self):
        dev = _candidates()[0]
        off = triggers.effect_off()
        self.assertIsInstance(off, bytes)
        self.assertEqual(len(off), hidproto.EFFECT_SIZE)
        self.assertEqual(off, bytes([0x05] + [0] * 10))

        usb = hidproto.usb_output(
            valid_flag0=hidproto.VALID_FLAG0_COMPATIBLE_VIBRATION,
            motor_left=0, motor_right=0,
            right_effect=off, left_effect=off)
        self.assertEqual(len(usb), hidproto.USB_OUTPUT_SIZE)
        self.assertEqual(usb[0], hidproto.USB_OUTPUT_ID)
        self.assertEqual(usb[1] & 0x0C, 0x0C)
        self.assertEqual(bytes(usb[11:22]), off)
        self.assertEqual(bytes(usb[22:33]), off)

        bt = hidproto.bt_output(
            3, valid_flag0=hidproto.VALID_FLAG0_COMPATIBLE_VIBRATION,
            motor_left=0, motor_right=0,
            right_effect=off, left_effect=off)
        self.assertEqual(len(bt), hidproto.BT_OUTPUT_SIZE)
        self.assertEqual(bt[0], hidproto.BT_OUTPUT_ID)
        self.assertEqual(bt[1], 0x30)
        self.assertEqual(bt[2], 0x10)
        self.assertEqual(bytes(bt[13:24]), off)
        self.assertEqual(bytes(bt[24:35]), off)
        self.assertEqual(bytes(bt[74:78]),
                         hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, bt))

        stream = hidproto.StreamReport(
            common47=bytes(hidproto.COMMON_SIZE),
            latency=hidproto.STREAM_DEFAULT_LATENCY,
            haptics64=bytes(64), opus200=bytes(200))
        packet = stream.build(seq=0, audio_seq=0, mic=(dev.bus == 'bt'))
        self.assertEqual(len(packet), hidproto.BT_STREAM_SIZE)
        self.assertEqual(packet[0], hidproto.BT_STREAM_ID)
        self.assertEqual(packet[4], 0xFF if dev.bus == 'bt' else 0xFE)
        self.assertEqual(bytes(packet[394:398]),
                         hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT,
                                            packet))
        _emit('real_output_build_safe', {
            'device': _device_summary(dev),
            'usb_output_len': len(usb),
            'bt_output_len': len(bt),
            'bt_crc_tail': bytes(bt[74:78]).hex(),
            'stream_len': len(packet),
            'stream_crc_tail': bytes(packet[394:398]).hex(),
            'wrote_to_device': False,
        })

    def test_optional_safe_pulse_actuation(self):
        if os.environ.get('DS5_HARDWARE_ACTUATE') != '1':
            self.skipTest(
                'set DS5_HARDWARE_ACTUATE=1 to enable a short safe pulse')
        dev = _open_first_readwrite(self)
        pulse_written = False
        stop_written = False
        write_error = None
        stop_error = None
        pulse = b''
        stop = b''
        t0 = time.perf_counter()
        try:
            effects = triggers.effect_off()
            pulse_fields = dict(
                valid_flag0=hidproto.VALID_FLAG0_COMPATIBLE_VIBRATION,
                motor_left=0x30, motor_right=0x30)
            stop_fields = dict(
                valid_flag0=hidproto.VALID_FLAG0_COMPATIBLE_VIBRATION,
                motor_left=0, motor_right=0,
                right_effect=effects, left_effect=effects)
            if dev.bus == 'bt':
                pulse = hidproto.bt_output(0, **pulse_fields)
                stop = hidproto.bt_output(1, **stop_fields)
                self.assertEqual(bytes(pulse[74:78]),
                                 hidproto.crc32_for(
                                     hidproto.CRC_SEED_OUTPUT, pulse))
                self.assertEqual(bytes(stop[74:78]),
                                 hidproto.crc32_for(
                                     hidproto.CRC_SEED_OUTPUT, stop))
            else:
                pulse = hidproto.usb_output(**pulse_fields)
                stop = hidproto.usb_output(**stop_fields)
            self.assertEqual(
                len(pulse),
                hidproto.BT_OUTPUT_SIZE if dev.bus == 'bt'
                else hidproto.USB_OUTPUT_SIZE)
            self.assertEqual(len(stop), len(pulse))
            try:
                _write_with_retry(dev, pulse)
                pulse_written = True
                time.sleep(0.02)
            except OSError as exc:
                write_error = exc
            finally:
                try:
                    _write_with_retry(dev, stop)
                    stop_written = True
                except OSError as exc:
                    stop_error = exc
        finally:
            _close_device(dev)
        duration_ms = (time.perf_counter() - t0) * 1000.0
        _emit('real_output_actuation', {
            'device': _device_summary(dev),
            'bus': dev.bus,
            'pulse_len': len(pulse),
            'stop_len': len(stop),
            'pulse_written': pulse_written,
            'stop_written': stop_written,
            'duration_ms': round(duration_ms, 3),
            'write_error': None if write_error is None else str(write_error),
            'stop_error': None if stop_error is None else str(stop_error),
        })
        if write_error is not None and not pulse_written:
            if _is_permission_error(write_error):
                self.skipTest(f'output report write permission denied: '
                              f'{write_error}')
            self.fail(f'safe pulse write failed: {write_error}')
        self.assertTrue(pulse_written)
        if not stop_written:
            self.fail(f'safe stop report write failed: {stop_error}')


class RealAudioProbeTests(unittest.TestCase):
    def test_dualsense_audio_card_probe_readonly(self):
        try:
            cards = audio.list_dualsense_cards()
        except Exception as exc:
            self.skipTest(
                f'audio card discovery unavailable: {type(exc).__name__}: {exc}')
        if not cards:
            self.skipTest(
                'no DualSense ALSA card found in /proc/asound/cards and '
                '/sys/class/sound (BT connection or snd-usb-audio not loaded)')

        proc_text = ''
        proc_readable = False
        try:
            with open('/proc/asound/cards', 'r', encoding='utf-8',
                      errors='replace') as f:
                proc_text = f.read()
            proc_readable = True
        except OSError:
            pass
        sys_sound_entries = []
        sys_sound_listed = False
        try:
            sys_sound_entries = sorted(os.listdir('/sys/class/sound'))
            sys_sound_listed = True
        except OSError:
            pass

        rows = []
        for card in cards:
            self.assertIsInstance(card.get('index'), int)
            self.assertGreaterEqual(card['index'], 0)
            self.assertIsInstance(card.get('id'), str)
            self.assertIsInstance(card.get('name'), str)
            self.assertIsInstance(card.get('bus'), str)
            sysfs = card.get('sysfs', '')
            self.assertTrue(sysfs)
            self.assertTrue(os.path.isdir(sysfs),
                            f'sysfs card path missing: {sysfs}')
            card_node = f"card{card['index']}"
            if sys_sound_listed:
                self.assertIn(card_node, sys_sound_entries)
            rows.append({
                'index': card['index'],
                'id': card['id'],
                'name': card['name'],
                'vendor': f"0x{int(card.get('vendor', 0)):04x}",
                'product': f"0x{int(card.get('product', 0)):04x}",
                'bus': card['bus'],
                'is_edge': bool(card.get('is_edge', False)),
                'sysfs': sysfs,
                'device_path': card.get('device_path', ''),
                'longname': card.get('longname', ''),
                'driver': card.get('driver', ''),
                'listed_in_proc_asound': (
                    f"[{card['id']}]" in proc_text
                    if proc_readable else None),
            })
        _emit('real_audio_probe', {
            'cards': rows,
            'proc_asound_cards_readable': proc_readable,
            'proc_asound_cards_len': len(proc_text),
            'sys_class_sound_listed': sys_sound_listed,
            'sys_class_sound_entries': sys_sound_entries[:50],
            'notes': 'read-only probe; no pactl/PipeWire/default-sink changes',
        })


if __name__ == '__main__':
    unittest.main()
