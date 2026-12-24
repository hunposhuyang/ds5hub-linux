"""Runtime debug telemetry, raw report capture and diagnostics bundle export.

This module is independent of GTK and of the engine's audio/HID hot paths;
hooks in ``engine.py``/``bridge.py`` only call the lightweight ``record_*``
methods.  A lock protects snapshot updates; hot-path cost is one small dict
build per input report (~785/s over Bluetooth) and nothing when no capture
is active.
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import time
import zipfile
from collections import deque
from pathlib import Path

from . import hidproto

MAX_CAPTURE_REPORTS = 200_000
MAX_CAPTURE_BYTES = 24 * 1024 * 1024
DEFAULT_CAPTURE_SECONDS = 10.0

_MAC_RE = re.compile(r'\b([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b')
_HOME_RE = re.compile(r'/home/[^/\s"\']+')
_ROOT_RE = re.compile(r'/root(?:/[^\s"\']*)?')
_RUN_USER_RE = re.compile(r'/run/user/\d+')
_TMP_RE = re.compile(r'/tmp/[^\s"\']+')
_DEV_RE = re.compile(r'/dev/hidraw\d+')
_SENSITIVE_KEYS = ('serial', 'uniq', 'serial_number')


def _json_safe(value):
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def redact_macs(text):
    """Replace MAC-like addresses in text output."""
    return _MAC_RE.sub('xx:xx:xx:xx:xx:xx', str(text))


def redact_text(text):
    """Redact MACs, identifiers and local paths from exported text."""
    text = redact_macs(text)
    text = _HOME_RE.sub('/home/<user>', text)
    text = _ROOT_RE.sub('/root/<path>', text)
    text = _RUN_USER_RE.sub('/run/user/<uid>', text)
    text = _DEV_RE.sub('/dev/hidrawN', text)
    text = _TMP_RE.sub('/tmp/<path>', text)
    return text


def _redact_obj(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = str(k)
            if (any(token in key.lower() for token in _SENSITIVE_KEYS)
                    and not isinstance(v, (dict, list))):
                out[key] = '<redacted>'
            else:
                out[key] = _redact_obj(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact_obj(v) for v in value]
    return value


class DebugState:
    """Thread-safe latest input/output snapshots, counters and raw capture."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.RLock()
        self._input = None
        self._output = None
        self._counters = {
            'in_packets': 0,
            'in_bytes': 0,
            'in_errors': 0,
            'out_packets': 0,
            'out_bytes': 0,
            'out_errors': 0,
        }
        self._in_rate = deque(maxlen=4096)
        self._out_rate = deque(maxlen=4096)
        self._capture = None
        self._last_stream_parse = 0.0

    def clear_input(self):
        with self._lock:
            self._input = None

    def input_snapshot(self):
        with self._lock:
            return dict(self._input) if self._input else None

    # -- recording hooks ---------------------------------------------------
    def record_input(self, raw, parsed=None, bus=None, virtual=False):
        raw = bytes(raw)
        now = self._clock()
        if parsed is None:
            try:
                if raw[:1] == bytes((hidproto.BT_INPUT_ID,)):
                    parsed = hidproto.parse_input_bt(raw)
                else:
                    parsed = hidproto.parse_input_usb(raw)
            except Exception:
                with self._lock:
                    self._counters['in_errors'] += 1
                return
        sticks = dict(parsed.get('sticks') or {})
        snapshot = {
            'ts': now,
            'bus': bus or 'usb',
            'virtual': bool(virtual),
            'raw_len': len(raw),
            'seq': parsed.get('seq'),
            'sticks': sticks,
            'sticks_norm': hidproto.normalize_sticks(sticks),
            'l2': parsed.get('l2', 0),
            'r2': parsed.get('r2', 0),
            'buttons': dict(parsed.get('buttons') or {}),
            'dpad': parsed.get('dpad'),
            'touchpad': [dict(p) for p in (parsed.get('touchpad') or [])],
            'gyro': tuple(parsed.get('gyro') or (0, 0, 0)),
            'accel': tuple(parsed.get('accel') or (0, 0, 0)),
            'timestamp': parsed.get('timestamp'),
            'battery': parsed.get('battery'),
            'battery_raw': parsed.get('battery_raw'),
            'headphone': parsed.get('headphone'),
            'mic_detected': parsed.get('mic_detected'),
            'mute': parsed.get('mute'),
            'status2': parsed.get('status2'),
        }
        with self._lock:
            self._input = snapshot
            self._counters['in_packets'] += 1
            self._counters['in_bytes'] += len(raw)
            self._in_rate.append((now, len(raw)))
            self._capture_append_locked('in', raw, now)
        return snapshot

    def record_input_error(self):
        with self._lock:
            self._counters['in_errors'] += 1

    def record_output(self, raw, source=''):
        raw = bytes(raw)
        now = self._clock()
        report_id = raw[0] if raw else None
        with self._lock:
            self._counters['out_packets'] += 1
            self._counters['out_bytes'] += len(raw)
            self._out_rate.append((now, len(raw)))
            self._capture_append_locked('out', raw, now)
            last_parse = self._last_stream_parse
            has_output = self._output is not None
        if report_id == hidproto.BT_AUDIO_CONTROL_ID:
            # 0x32 haptics-only reports carry no common block; keep the last
            # decoded common snapshot and only refresh the transport metadata.
            with self._lock:
                prev = self._output
                if prev is not None:
                    updated = dict(prev)
                    updated.update({'ts': now, 'len': len(raw),
                                    'id': report_id,
                                    'source': str(source or '')})
                    self._output = updated
                else:
                    self._output = {
                        'ts': now, 'len': len(raw), 'id': report_id,
                        'source': str(source or ''), 'common': None,
                    }
                return dict(self._output)
        # 0x36 stream packets arrive ~94/s; refresh the decoded output
        # snapshot at most every 0.2 s so the HID write path stays cheap.
        if (report_id == hidproto.BT_STREAM_ID and has_output
                and now - last_parse < 0.2):
            return None
        common = None
        try:
            block = hidproto.common_from_report(raw)
            if block is not None:
                common = hidproto.parse_common_output(block)
        except Exception:
            common = None
        snapshot = {
            'ts': now,
            'len': len(raw),
            'id': report_id,
            'source': str(source or ''),
            'common': common,
        }
        with self._lock:
            existing = self._output
            if existing is not None and existing.get('ts', 0) > snapshot['ts']:
                return None
            self._output = snapshot
            if report_id == hidproto.BT_STREAM_ID:
                self._last_stream_parse = now
        return snapshot

    def record_output_error(self):
        with self._lock:
            self._counters['out_errors'] += 1

    # -- rates -------------------------------------------------------------
    def _rates_locked(self, now):
        cutoff = now - 1.0
        while self._in_rate and self._in_rate[0][0] < cutoff:
            self._in_rate.popleft()
        while self._out_rate and self._out_rate[0][0] < cutoff:
            self._out_rate.popleft()
        return {
            'in_packets_per_s': len(self._in_rate),
            'in_bytes_per_s': sum(item[1] for item in self._in_rate),
            'out_packets_per_s': len(self._out_rate),
            'out_bytes_per_s': sum(item[1] for item in self._out_rate),
        }

    # -- capture -----------------------------------------------------------
    def start_capture(self, duration_s=DEFAULT_CAPTURE_SECONDS):
        try:
            duration = float(duration_s)
        except (TypeError, ValueError):
            duration = DEFAULT_CAPTURE_SECONDS
        if not math.isfinite(duration) or duration <= 0:
            duration = DEFAULT_CAPTURE_SECONDS
        duration = min(duration, 60.0)
        now = self._clock()
        with self._lock:
            self._capture = {
                'active': True,
                'started': now,
                'finished': None,
                'duration': duration,
                'reports': deque(),
                'count': 0,
                'dropped': 0,
                'bytes': 0,
                'mem_bytes': 0,
                'truncated': False,
            }
        return self.capture_status()

    def stop_capture(self):
        with self._lock:
            if self._capture is not None and self._capture['active']:
                self._capture['active'] = False
                self._capture['finished'] = self._clock()
        return self.capture_status()

    def clear_capture(self):
        with self._lock:
            self._capture = None

    def _capture_append_locked(self, direction, raw, now):
        cap = self._capture
        if cap is None or not cap['active']:
            return
        if now - cap['started'] >= cap['duration']:
            cap['active'] = False
            cap['finished'] = now
            return
        estimated = len(raw) * 3 + 128  # hex text + dict/string overhead
        if (len(cap['reports']) >= MAX_CAPTURE_REPORTS
                or cap.get('mem_bytes', 0) + estimated > MAX_CAPTURE_BYTES):
            cap['dropped'] += 1
            cap['truncated'] = True
            return
        cap['reports'].append({
            't': round((now - cap['started']) * 1000.0, 3),
            'dir': direction,
            'len': len(raw),
            'id': raw[0] if raw else None,
            'hex': raw.hex(),
        })
        cap['count'] += 1
        cap['bytes'] += len(raw)
        cap['mem_bytes'] = cap.get('mem_bytes', 0) + estimated

    def _expire_capture_locked(self, now):
        cap = self._capture
        if (cap is not None and cap['active']
                and now - cap['started'] >= cap['duration']):
            cap['active'] = False
            cap['finished'] = now

    def _capture_status_locked(self, now):
        self._expire_capture_locked(now)
        cap = self._capture
        if cap is None:
            return {
                'available': False, 'recording': False, 'count': 0,
                'bytes': 0, 'dropped': 0, 'duration': 0.0,
                'elapsed': 0.0, 'remaining': 0.0, 'truncated': False,
            }
        elapsed = (cap['finished'] if not cap['active'] else now) - cap['started']
        remaining = max(0.0, cap['duration'] - elapsed) if cap['active'] else 0.0
        return {
            'available': True,
            'recording': bool(cap['active']),
            'count': int(cap['count']),
            'bytes': int(cap['bytes']),
            'dropped': int(cap['dropped']),
            'duration': float(cap['duration']),
            'elapsed': max(0.0, float(elapsed)),
            'remaining': float(remaining),
            'truncated': bool(cap['truncated']),
        }

    def capture_status(self):
        now = self._clock()
        with self._lock:
            return self._capture_status_locked(now)

    def capture_payload(self):
        now = self._clock()
        with self._lock:
            self._expire_capture_locked(now)
            cap = self._capture
            if cap is None:
                return None
            started = cap['started']
            return {
                'started': started,
                'finished': cap['finished'],
                'duration': cap['duration'],
                'active': bool(cap['active']),
                'count': int(cap['count']),
                'dropped': int(cap['dropped']),
                'bytes': int(cap['bytes']),
                'truncated': bool(cap['truncated']),
                'now': now,
                'reports': list(cap['reports']),
            }

    # -- snapshot ----------------------------------------------------------
    def snapshot(self):
        now = self._clock()
        with self._lock:
            rates = self._rates_locked(now)
            return {
                'input': dict(self._input) if self._input else None,
                'output': _json_safe(self._output) if self._output else None,
                'counters': dict(self._counters),
                'rates': rates,
                'capture': self.capture_status(),
                'time': now,
            }

    def live_snapshot(self):
        """Lightweight live snapshot for 20 Hz UI ticks.

        Runs under the RLock and returns only input/counters/rates/capture/time;
        it never decodes/validates output and never calls ``_json_safe``.
        """
        now = self._clock()
        with self._lock:
            rates = self._rates_locked(now)
            return {
                'input': dict(self._input) if self._input else None,
                'counters': dict(self._counters),
                'rates': rates,
                'capture': self._capture_status_locked(now),
                'time': now,
            }

    def reset_stats(self):
        with self._lock:
            for key in self._counters:
                self._counters[key] = 0
            self._in_rate.clear()
            self._out_rate.clear()


# ---------------------------------------------------------------------------
# Diagnostics bundle helpers


def _format_summary(snapshot, diagnostics_text=''):
    lines = ['DS5Hub Linux debug summary', '=' * 28, '']
    device = snapshot.get('device') or {}
    lines.append(f"device: {device.get('name')} bus={device.get('bus')} "
                 f"virtual={device.get('virtual')} bridge={device.get('bridge')}")
    lines.append(f"battery: {device.get('battery')}")
    rates = snapshot.get('rates') or {}
    lines.append(
        'rates: in={in_packets_per_s}/s ({in_bytes_per_s} B/s) '
        'out={out_packets_per_s}/s ({out_bytes_per_s} B/s)'.format(
            **{k: rates.get(k, 0) for k in (
                'in_packets_per_s', 'in_bytes_per_s',
                'out_packets_per_s', 'out_bytes_per_s')}))
    counters = snapshot.get('counters') or {}
    lines.append(
        'counters: in={in_packets} ({in_bytes} B) out={out_packets} '
        '({out_bytes} B) errors in={in_errors} out={out_errors}'.format(
            **{k: counters.get(k, 0) for k in (
                'in_packets', 'in_bytes', 'out_packets', 'out_bytes',
                'in_errors', 'out_errors')}))
    bridge = snapshot.get('bridge') or {}
    if bridge:
        lines.append('bridge: ' + json.dumps(_json_safe(bridge), ensure_ascii=False))
    events = snapshot.get('events') or {}
    if events:
        lines.append('events: ' + json.dumps(_json_safe(events), ensure_ascii=False))
    capture = snapshot.get('capture') or {}
    lines.append('capture: ' + json.dumps(_json_safe(capture), ensure_ascii=False))
    if diagnostics_text:
        lines.extend(['', '--- diagnostics ---', diagnostics_text])
    return redact_text('\n'.join(lines) + '\n')


def export_bundle(path, engine, include_reports=False):
    """Write a zip diagnostics bundle securely (0600, atomic replace)."""
    path = Path(path)
    snapshot = _redact_obj(_json_safe(engine.debug_snapshot()))
    config_data = _redact_obj(
        _json_safe(dict(getattr(engine.config, 'data', {}) or {})))
    diagnostics_text = ''
    try:
        from .diagnostics import collect_diagnostics, format_details, summarize_report
        report = collect_diagnostics()
        diagnostics_text = format_details(report, summarize_report(report))
    except Exception as exc:  # diagnostics must never block export
        diagnostics_text = f'diagnostics unavailable: {type(exc).__name__}: {exc}'

    capture = engine.capture_payload() if include_reports else None
    reports = capture.get('reports', []) if capture else []
    directory = path.parent if str(path.parent) else Path('.')
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix='.ds5hub-debug-', suffix='.zip.tmp',
                               dir=str(directory))
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, 'wb') as fh:
            fd = -1
            with zipfile.ZipFile(fh, 'w',
                                 compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr('summary.txt',
                            _format_summary(snapshot, diagnostics_text))
                zf.writestr('debug_snapshot.json',
                            json.dumps(snapshot, ensure_ascii=False, indent=2))
                zf.writestr('config.json',
                            json.dumps(config_data, ensure_ascii=False, indent=2))
                if diagnostics_text:
                    zf.writestr('diagnostics.txt', redact_text(diagnostics_text))
                if include_reports and capture is not None:
                    lines = '\n'.join(
                        json.dumps(item, ensure_ascii=False) for item in reports)
                    zf.writestr('raw_reports.jsonl',
                                lines + ('\n' if lines else ''))
        os.replace(tmp, path)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return str(path)
