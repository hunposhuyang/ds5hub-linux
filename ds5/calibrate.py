"""DualSense USB stick calibration and fine-tuning protocol.

The wire protocol and safety thresholds follow the behaviour documented in
the GamepadTester.cn PS controller calibration page and the MIT-licensed
dualshock-tools project (feature reports 0x80/0x81 test channel,
0x82/0x83 calibration channel).  This module is independent of GTK and the
engine: callers provide a ``FeatureTransport`` plus device flags, and tests
drive it with a scripted fake transport.

Supported: DualSense (0x0ce6) and DualSense Edge (0x0df2) over wired USB.
Bluetooth and virtual (BT-bridged) devices are rejected by the engine before
a session is created.
"""
from __future__ import annotations

import copy
import errno
import functools
import json
import math
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field

from . import hidproto

# ---------------------------------------------------------------------------
# Constants (aligned with the reference implementation)

FEATURE_TEST_SET = 0x80
FEATURE_TEST_GET = 0x81
FEATURE_CALIB_SET = 0x82
FEATURE_CALIB_GET = 0x83
FEATURE_INFO = 0x20
FEATURE_REPORT22 = 0x22

FEATURE_SIZE = 64
FEATURE_TIMEOUT = 3.0
TEST_COMMAND_RETRIES = 5
TEST_COMMAND_DELAY = 0.01

NVS_PENDING_REBOOT = 0x15010100
NVS_LOCKED = 0x03030201       # write-protected: calibration lives in RAM (temporary)
NVS_UNLOCKED = 0x03030200     # permanent/unlocked state

CENTER_BEGIN = 0x83010101
CENTER_END = 0x83010102
RANGE_BEGIN = 0x83010201
RANGE_END = 0x83010202
EDGE_CENTER_END_ACCEPTED = (0x83010103, 0x83010312)
EDGE_RANGE_END = 0x83010203

MAX_FT_DS5 = 65535
MAX_FT_EDGE = 4095
MIN_SAVE_BATTERY = 30

CENTER_SAMPLES = 5
CENTER_SAMPLE_DELAY = 0.1
FOUR_STEP_SAMPLE_DELAY = 0.15
CENTER_END_DELAY = 0.2
CENTER_END_SETTLE = 0.5
RESET_SETTLE = 1.5
EDGE_MODULE_SETTLE = 0.2
EDGE_MODULE_POLL_RETRIES = 10
EDGE_MODULE_POLL_DELAY = 0.05

SECTOR_COUNT = 36
SECTOR_DEG = 10.0
RANGE_MIN_RADIUS = 0.15
RANGE_EDGE_RADIUS = 0.8
RANGE_FILL_RATIO = 0.95
REQUIRED_CIRCLES = 4
RANGE_MIN_SECONDS = 15.0
RANGE_TICK_SECONDS = 0.15
REACH_IGNORE_RADIUS = 0.5
REACH_COVER_RATIO = 0.75
REACH_COVER_MIN = 27  # ceil(36 * 0.75)
REACH_PASS = 0.95
DRIFT_PASS = 0.10

CENTER_STILL_WINDOW = 0.3
CENTER_STILL_NEAR = 0.2
CENTER_STILL_SPREAD = 0.03
CENTER_REFUSE_RADIUS = 0.2
CIRCULARITY_OUTER = 0.8
CIRCULARITY_INNER = 0.2

FT_SUFFIXES = ('LL', 'LT', 'LR', 'LB', 'RL', 'RT', 'RR', 'RB',
               'LX', 'LY', 'RX', 'RY')
FT_INDEX = {
    'left': {'left': 0, 'up': 1, 'right': 4, 'down': 5},
    'right': {'left': 2, 'up': 3, 'right': 6, 'down': 7},
}
FT_CENTER_INDEX = {
    'left': {'x': 8, 'y': 9},
    'right': {'x': 10, 'y': 11},
}
OPPOSITE_DIR = {'left': 'right', 'right': 'left', 'up': 'down', 'down': 'up'}
# legacy conversion: test keep list order; see header doc.
_ = FT_SUFFIXES

BOARD_MODELS = {
    0x03: 'BDM-010', 0x04: 'BDM-020', 0x05: 'BDM-030',
    0x06: 'BDM-040', 0x07: 'BDM-050', 0x08: 'BDM-050',
    0x09: 'BDM-060R', 0x11: 'BDM-060M', 0x13: 'BDM-060X',
}

COLOR_NAMES = {
    '00': 'White', '01': 'Midnight Black', '02': 'Cosmic Red',
    '03': 'Nova Pink', '04': 'Galactic Purple', '05': 'Starlight Blue',
    '06': 'Grey Camouflage', '07': 'Volcanic Red', '08': 'Sterling Silver',
    '09': 'Cobalt Blue', '10': 'Chroma Teal', '11': 'Chroma Indigo',
    '12': 'Chroma Pearl', '13': 'HyperPop Techno Red',
    '14': 'HyperPop Remix Green', '15': 'HyperPop Rhythm Blue',
    '30': '30th Anniversary', 'Z1': 'God of War Ragnarok',
    'Z2': 'Spider-Man 2', 'Z3': 'Astro Bot', 'Z4': 'Fortnite',
    'Z5': 'Monster Hunter Wilds Limited Edition', 'Z6': 'The Last of Us',
}

_SERIAL_RE = re.compile(r'^[\x20-\x7e]{4,40}$')
_ZERO_MAC_RE = re.compile(r'^00(:00){5}$')
_YEAR_RE = re.compile(r'\b(\d{4})\b')
_OLD_FW_RE = re.compile(r' 2020| 2021')


class CalibrationError(Exception):
    """Calibration failure with a stable code for UI mapping."""

    def __init__(self, code, message='', *, saved=False):
        self.code = str(code)
        self.saved = bool(saved)
        super().__init__(message or self.code)


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _read_u32(raw, offset, byteorder='big'):
    return int.from_bytes(raw[offset:offset + 4], byteorder)


def _clean_serial(value):
    if value is None:
        return ''
    if isinstance(value, bytes):
        try:
            value = value.decode('ascii', 'ignore')
        except Exception:
            return ''
    text = str(value).replace('\x00', '').strip()
    if not _SERIAL_RE.fullmatch(text):
        return ''
    if text == 'error' or _ZERO_MAC_RE.fullmatch(text):
        return ''
    return text


def model_max_ft(is_edge):
    return MAX_FT_EDGE if is_edge else MAX_FT_DS5


def board_model(hwinfo, is_edge=False):
    if is_edge:
        return 'CFI-ZCP1'
    board = (int(hwinfo) >> 8) & 0xFF
    return BOARD_MODELS.get(board, f'Unknown (0x{board:02x})')


def parse_info(raw):
    """Parse a 64-byte 0x20 firmware info feature report."""
    data = bytes(raw)
    if len(data) < 64 or data[0] != FEATURE_INFO:
        raise CalibrationError('unreadable', 'Invalid DS5 info response')
    build_date = data[1:12].split(b'\x00', 1)[0].decode('ascii', 'ignore')
    build_time = data[12:20].split(b'\x00', 1)[0].decode('ascii', 'ignore')
    return {
        'build_date': build_date,
        'build_time': build_time,
        'firmware_date': f'{build_date} {build_time}',
        'fw_type': int.from_bytes(data[20:22], 'little'),
        'fw_series': int.from_bytes(data[22:24], 'little'),
        'hw_version_raw': int.from_bytes(data[24:28], 'little'),
        'sw_version_raw': int.from_bytes(data[28:32], 'little'),
        'update_version': int.from_bytes(data[44:46], 'little'),
        'update_info': data[46],
        'sbl_version': int.from_bytes(data[48:52], 'little'),
        'venom_version': int.from_bytes(data[52:56], 'little'),
        'spider_version': int.from_bytes(data[56:60], 'little'),
    }


def build_year(firmware_date):
    match = _YEAR_RE.search(str(firmware_date or ''))
    return int(match.group(1)) if match else None


def is_old_firmware(firmware_date):
    return bool(_OLD_FW_RE.search(str(firmware_date or '')))


def is_future_build(firmware_date, now_year=None):
    year = build_year(firmware_date)
    if year is None:
        return False
    if now_year is None:
        now_year = time.localtime().tm_year
    return year > max(int(now_year), 2026)


def serial_color(serial):
    if isinstance(serial, str) and len(serial) >= 6:
        return COLOR_NAMES.get(serial[4:6], '')
    return ''


def validate_finetune(values, is_edge):
    if not isinstance(values, (list, tuple)) or len(values) != 12:
        return False
    limit = model_max_ft(is_edge)
    return all(isinstance(v, int) and not isinstance(v, bool)
               and 0 <= v <= limit for v in values)


# ---------------------------------------------------------------------------
# Feature transport


class HidTransport:
    """Feature-report transport over an existing hidraw PadLink/device."""

    def __init__(self, link, *, timeout=FEATURE_TIMEOUT, sleep=None):
        self.link = link
        self.timeout = float(timeout)
        self._sleep = sleep or time.sleep
        self._lock = threading.RLock()

    def _get(self, report_id, size=FEATURE_SIZE):
        getter = getattr(self.link, 'get_feature', None)
        if getter is None:
            raise CalibrationError('unsupported', 'device has no feature access')
        try:
            return bytes(getter(report_id, size=size))
        except OSError as exc:
            raise CalibrationError('io-error', str(exc) or str(exc.errno)) from exc

    def get_feature(self, report_id, size=FEATURE_SIZE):
        with self._lock:
            return self._get(report_id, size=size)

    def set_feature(self, report_id, data):
        setter = getattr(self.link, 'set_feature', None)
        if setter is None:
            raise CalibrationError('unsupported', 'device has no feature access')
        raw = bytes(data)
        if not raw or raw[0] != report_id:
            raw = bytes((report_id,)) + raw
        if len(raw) < FEATURE_SIZE:
            raw = raw + bytes(FEATURE_SIZE - len(raw))
        try:
            with self._lock:
                result = setter(report_id, raw)
            if result is False:
                raise CalibrationError('io-error', 'feature report write rejected')
            return result
        except OSError as exc:
            raise CalibrationError('io-error', str(exc) or str(exc.errno)) from exc

    def sleep(self, seconds):
        try:
            self._sleep(float(seconds))
        except Exception:
            pass


FakeTransport = None  # scripts/tests provide their own object


# ---------------------------------------------------------------------------
# Pure trackers and analysis


class _WindowMonitor:
    """Sliding-window sample monitor used for drift/rest and still checks."""

    def __init__(self, *, window, near, spread, smooth=0.0, keep=2.0,
                 gap=0.1):
        self.window = float(window)
        self.near = float(near)
        self.spread = float(spread)
        self.smooth = float(smooth)
        self.keep = float(keep)
        self.gap = float(gap)
        self._samples = []
        self._rest_start = None
        self._candidate = None
        self._last_candidate = None
        self._last = None

    def reset(self):
        self._samples = []
        self._rest_start = None
        self._candidate = None
        self._last_candidate = None
        self._last = None

    def _mean(self, start, end):
        total_x = total_y = count = 0.0
        for ts, x, y in self._samples:
            if start <= ts <= end:
                total_x += x
                total_y += y
                count += 1
        if not count:
            return None
        return total_x / count, total_y / count

    def push(self, t, x, y):
        t = float(t)
        x = float(x)
        y = float(y)
        if self._last is not None and t - self._last > self.gap:
            self._samples = []
            if self._rest_start is not None:
                self._last_candidate = self._candidate
            self._rest_start = None
            self._candidate = None
        self._last = t
        self._samples.append((t, x, y))
        while self._samples and t - self._samples[0][0] > self.keep:
            self._samples.pop(0)
        if not self._samples or t - self._samples[0][0] < self.window:
            return False
        recent = [s for s in self._samples if s[0] >= t - self.window]
        if not recent:
            return False
        mean = self._mean(t - self.window, t)
        if mean is None:
            return False
        resting = all(
            math.hypot(sx, sy) < self.near
            and math.hypot(sx - mean[0], sy - mean[1]) <= self.spread
            for _, sx, sy in recent)
        if not resting:
            if self._rest_start is not None:
                self._last_candidate = self._candidate
            self._rest_start = None
            self._candidate = None
            return False
        if self._rest_start is None:
            self._rest_start = t - self.window
            self._candidate = None
        smooth_window = self.smooth if self.smooth > 0 else self.window
        smooth_mean = self._mean(max(self._rest_start, t - smooth_window), t)
        if smooth_mean is not None:
            mag = math.hypot(*smooth_mean)
            if self._candidate is None or mag > self._candidate['mag']:
                self._candidate = {'x': smooth_mean[0], 'y': smooth_mean[1],
                                   'mag': mag}
        return True

    @property
    def candidate(self):
        current = getattr(self, '_candidate', None)
        last = getattr(self, '_last_candidate', None)
        return current or last

    @property
    def resting(self):
        return self._rest_start is not None


class DriftEstimator:
    """Resting drift vector (500 ms window, near 0.35, spread 0.08, 100 ms smooth)."""

    def __init__(self):
        self._monitor = _WindowMonitor(
            window=0.5, near=0.35, spread=0.08, smooth=0.1,
            keep=2.0, gap=0.1)
        self._last_candidate = None

    def reset(self):
        self._monitor.reset()
        self._last_candidate = None

    def push(self, t, x, y):
        self._monitor.push(t, x, y)
        if self._monitor.candidate is not None:
            self._last_candidate = self._monitor.candidate
        cand = self._monitor.candidate
        if self._monitor._rest_start is None and cand is not None:
            # Keep the last candidate across a movement break.
            self._last_candidate = cand
        return cand

    @property
    def drift(self):
        return self._monitor.candidate or self._last_candidate


class CenterStillMonitor:
    """Near-center stability monitor: 300 ms, near 0.2, spread 0.03."""

    def __init__(self):
        self._monitor = _WindowMonitor(
            window=CENTER_STILL_WINDOW, near=CENTER_STILL_NEAR,
            spread=CENTER_STILL_SPREAD, keep=1.0, gap=0.15)
        self._last_result = False

    def reset(self):
        self._monitor.reset()
        self._last_result = False

    def push(self, t, x, y):
        ok = self._monitor.push(t, x, y)
        # When not resting but the window is full, report False.
        if not self._monitor.resting:
            ok = False
        self._last_result = bool(ok)
        return self._last_result

    @property
    def still(self):
        return bool(self._last_result)


class ReachTracker:
    """36-sector maximum-radius tracker used for before/after measurement."""

    def __init__(self, sectors=SECTOR_COUNT, ignore_radius=REACH_IGNORE_RADIUS):
        self._sector_count = int(sectors)
        self.ignore_radius = float(ignore_radius)
        self._bins = [0.0] * self._sector_count

    def reset(self):
        self._bins = [0.0] * self._sector_count

    def push(self, x, y):
        x = float(x)
        y = float(y)
        radius = math.hypot(x, y)
        if radius <= self.ignore_radius:
            return
        angle = (math.atan2(y, x) + 2 * math.pi) % (2 * math.pi)
        idx = int(angle / (2 * math.pi) * self._sector_count) % self._sector_count
        if radius > self._bins[idx]:
            self._bins[idx] = radius

    @property
    def sectors(self):
        return list(self._bins)

    @property
    def covered(self):
        return sum(1 for r in self._bins if r > 0)

    @property
    def error(self):
        if self.covered < math.ceil(self._sector_count * REACH_COVER_RATIO):
            return None
        values = [abs(r - 1.0) for r in self._bins if r > 0]
        return sum(values) / len(values) * 100.0 if values else None


class RangeTracker:
    """Range-calibration live tracker (36×10° sectors, 0.8 edge, 95% fill)."""

    def __init__(self, sides=('L', 'R')):
        self.sides = tuple(sides)
        self.state = {side: [0.0] * SECTOR_COUNT for side in self.sides}
        self.circles = {side: 0 for side in self.sides}
        self.cover = {side: 0.0 for side in self.sides}

    def reset(self, side=None):
        targets = self.sides if side is None else (side,)
        for s in targets:
            self.state[s] = [0.0] * SECTOR_COUNT
            self.circles[s] = 0
            self.cover[s] = 0.0

    def feed(self, side, x, y):
        if side not in self.state:
            return
        x = float(x)
        y = float(y)
        radius = math.hypot(x, y)
        if radius <= RANGE_MIN_RADIUS:
            return
        angle = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
        idx = int(angle // SECTOR_DEG) % SECTOR_COUNT
        if radius > self.state[side][idx]:
            self.state[side][idx] = radius

    def tick(self):
        for side in self.sides:
            bins = self.state[side]
            filled = sum(1 for r in bins if r >= RANGE_EDGE_RADIUS)
            if filled / SECTOR_COUNT >= RANGE_FILL_RATIO:
                self.circles[side] += 1
                self.state[side] = [0.0] * SECTOR_COUNT
                bins = self.state[side]
                filled = 0
            self.cover[side] = min(1.0, filled / SECTOR_COUNT)

    def can_finish(self, elapsed, required=REQUIRED_CIRCLES,
                   min_seconds=RANGE_MIN_SECONDS):
        if all(self.circles[s] >= required for s in self.sides):
            return True
        return float(elapsed) >= float(min_seconds)

    def lacking(self):
        return [s for s in self.sides if self.circles[s] < 1]


def _octagon_factor(angle_deg):
    t = (angle_deg % 45.0 + 45.0) % 45.0 - 22.5
    return math.cos(math.radians(22.5)) / math.cos(math.radians(t))


def _shape_factor(shape, angle_deg):
    return _octagon_factor(angle_deg) if shape == 'octagon' else 1.0


def analyze_reach(sectors, short_threshold=REACH_PASS):
    """Analyze 36 reach sectors: shape, harmonics, min/max and short runs."""
    values = [float(v) for v in sectors]
    count = len(values)
    covered = sum(1 for v in values if v > 0)
    if not covered:
        return {'covered': 0, 'ready': False, 'shape': None, 'a4': None,
                'a8': None, 'error': None, 'max': None, 'min': None,
                'short': [], 'runs': []}
    mean = sum(v for v in values if v > 0) / covered
    a4_sum = a8_sum = 0.0
    for i, v in enumerate(values):
        if v <= 0:
            continue
        angle = (i + 0.5) / count * 360.0
        a4_sum += (v - mean) * math.cos(math.radians(4 * angle))
        a8_sum += (v - mean) * math.cos(math.radians(8 * angle))
    a4 = 2.0 * a4_sum / covered
    a8 = 2.0 * a8_sum / covered
    ready = covered >= math.ceil(count * REACH_COVER_RATIO)
    shape = None
    if ready:
        if a4 < -0.04:
            shape = 'square'
        elif a8 > 0.012:
            shape = 'octagon'
        else:
            shape = 'circle'
    short = []
    if ready:
        for i, v in enumerate(values):
            if v <= 0:
                continue
            angle = (i + 0.5) / count * 360.0
            if v < short_threshold * _shape_factor(shape, angle) - 1e-6:
                short.append(i)
    runs = []
    if short:
        seen = set()
        short_set = set(short)
        for start in short:
            if start in seen:
                continue
            left = start
            while (left - 1) % count in short_set and (left - 1) % count != start:
                left = (left - 1) % count
            right = start
            while (right + 1) % count in short_set and (right + 1) % count != left:
                right = (right + 1) % count
            run = []
            cur = left
            while True:
                run.append(cur)
                seen.add(cur)
                if cur == right:
                    break
                cur = (cur + 1) % count
            min_val = min(values[i] for i in run)
            min_at = min(run, key=lambda i: values[i])
            mid = ((left + 0.5) + (len(run) - 1) / 2.0) * 360.0 / count % 360.0
            runs.append({'from': left, 'to': right, 'len': len(run),
                         'min': min_val, 'at': min_at, 'mid': mid})
        runs.sort(key=lambda r: r['min'])
    nonzero = [v for v in values if v > 0]
    return {
        'covered': covered,
        'ready': ready,
        'shape': shape,
        'a4': a4,
        'a8': a8,
        'error': (sum(abs(v - 1.0) for v in nonzero) / len(nonzero) * 100.0
                  if ready else None),
        'max': max(nonzero) if nonzero else None,
        'min': min(nonzero) if nonzero else None,
        'short': short,
        'runs': runs,
    }


def measure_sticks(drift_estimator, reach_tracker):
    """Summarize a side's ready state/metrics for before/after comparison."""
    drift = drift_estimator.drift if drift_estimator is not None else None
    analysis = analyze_reach(reach_tracker.sectors) if reach_tracker else None
    min_val = analysis['min'] if analysis and analysis['ready'] else None
    return {
        'drift': drift['mag'] if drift else None,
        'min': min_val,
        'covered': analysis['covered'] if analysis else 0,
        'ready': bool(drift is not None and analysis and analysis['ready']),
        'short': len(analysis['short']) if analysis and analysis['ready'] else 0,
        'shape': analysis['shape'] if analysis else None,
    }


# ---------------------------------------------------------------------------
# Fine-tune editing model


class FinetuneModel:
    """12-value fine-tune state with undo/redo and center/circularity edits."""

    def __init__(self, values, *, is_edge=False):
        if not validate_finetune(values, is_edge):
            raise CalibrationError('bad-values', 'invalid fine-tune values')
        self.is_edge = bool(is_edge)
        self.max_value = model_max_ft(self.is_edge)
        self.start = [int(v) for v in values]
        self.saved = [int(v) for v in values]
        self.values = [int(v) for v in values]
        self._undo = []
        self._redo = []

    def clone(self):
        other = FinetuneModel(self.values, is_edge=self.is_edge)
        other.start = list(self.start)
        other.saved = list(self.saved)
        other._undo = list(self._undo)
        other._redo = list(self._redo)
        return other

    def _record(self):
        self._undo.append(list(self.values))
        if len(self._undo) > 200:
            self._undo.pop(0)
        self._redo.clear()

    def set_values(self, values, record=True):
        if not validate_finetune(values, self.is_edge):
            raise CalibrationError('bad-values', 'invalid fine-tune values')
        if record and list(values) != self.values:
            self._record()
        self.values = [int(v) for v in values]
        return list(self.values)

    def set_saved(self, values):
        """Replace the saved baseline without touching values/undo/redo."""
        if not validate_finetune(values, self.is_edge):
            raise CalibrationError('bad-values', 'invalid fine-tune values')
        self.saved = [int(v) for v in values]
        return list(self.saved)

    def set_value(self, index, value, record=True):
        if not 0 <= index < 12:
            raise IndexError(index)
        value = max(0, min(self.max_value, _as_int(value, 0)))
        if value == self.values[index]:
            return self.values[index]
        if record:
            self._record()
        self.values[index] = value
        return value

    def adjust(self, index, delta):
        return self.set_value(index, self.values[index] + int(delta))

    def can_undo(self):
        return bool(self._undo)

    def can_redo(self):
        return bool(self._redo)

    def undo(self):
        if not self._undo:
            return False
        self._redo.append(list(self.values))
        self.values = self._undo.pop()
        return True

    def redo(self):
        if not self._redo:
            return False
        self._undo.append(list(self.values))
        self.values = self._redo.pop()
        return True

    def to_start(self):
        if self.values != self.start:
            self._record()
            self.values = list(self.start)
            return True
        return False

    def to_saved(self):
        if self.values != self.saved:
            self._record()
            self.values = list(self.saved)
            return True
        return False

    def mark_saved(self):
        self.saved = list(self.values)

    def diff(self):
        return [v - s for v, s in zip(self.values, self.saved)]

    def is_dirty(self):
        return self.values != self.saved

    def apply_center(self, stick, pressed, step, x, y):
        """Apply a center-mode direction press; returns updated values or None."""
        if math.hypot(x, y) > CENTER_REFUSE_RADIUS:
            return None
        idx_x = FT_CENTER_INDEX[stick]['x']
        idx_y = FT_CENTER_INDEX[stick]['y']
        out = list(self.values)
        changed = False
        if pressed.get('left'):
            out[idx_x] = max(0, out[idx_x] - step)
            changed = True
        if pressed.get('right'):
            out[idx_x] = min(self.max_value, out[idx_x] + step)
            changed = True
        if pressed.get('up'):
            out[idx_y] = max(0, out[idx_y] - step)
            changed = True
        if pressed.get('down'):
            out[idx_y] = min(self.max_value, out[idx_y] + step)
            changed = True
        if not changed:
            return None
        self.set_values(out)
        return list(out)

    def apply_circularity(self, stick, pressed, step, x, y):
        """Apply a circularity-mode direction press mirroring the site logic."""
        if max(abs(x), abs(y)) <= CIRCULARITY_OUTER or min(abs(x), abs(y)) > CIRCULARITY_INNER:
            return None
        if abs(x) > abs(y):
            push_dir = 'right' if x > 0 else 'left'
        else:
            push_dir = 'down' if y > 0 else 'up'
        same = bool(pressed.get(push_dir))
        opposite = bool(pressed.get(OPPOSITE_DIR[push_dir]))
        if same == opposite:
            return None
        idx = FT_INDEX[stick][push_dir]
        sign = 1 if push_dir in ('left', 'up') else -1
        delta = sign if opposite else -sign
        out = list(self.values)
        out[idx] = max(0, min(self.max_value, out[idx] + delta * step))
        self.set_values(out)
        return list(out)


class AutoOuterSearch:
    """L2/R2 auto outer-boundary binary search (reference: ±500, 20 iters, 0.99)."""

    def __init__(self, model, stick, x, y):
        self.model = model
        self.stick = stick
        self.active = False
        self.idx = None
        self.lo = 0
        self.hi = model.max_value
        self.iter = 0
        self.mid = None
        self.suffix = ''
        if max(abs(x), abs(y)) <= CIRCULARITY_OUTER:
            return
        if min(abs(x), abs(y)) > CIRCULARITY_INNER:
            return
        if abs(x) > abs(y):
            push_dir = 'right' if x > 0 else 'left'
        else:
            push_dir = 'down' if y > 0 else 'up'
        self.idx = FT_INDEX[stick][push_dir]
        self.suffix = FT_SUFFIXES[self.idx]
        current = int(model.values[self.idx])
        self.lo = max(0, current - 500)
        self.hi = min(model.max_value, current + 500)
        self.active = True

    def candidate(self, values):
        if not self.active or self.iter >= 20:
            return None
        if self.iter == 0:
            value = int(values[self.idx])
        else:
            value = (self.lo + self.hi) // 2
        self.mid = value
        return value

    def observe(self, axis_value):
        if not self.active:
            return True
        try:
            axis_value = float(axis_value)
        except (TypeError, ValueError):
            self.active = False
            return True
        if abs(axis_value - 0.99) < 0.005:
            self.active = False
            return True
        inverted = self.suffix.endswith('R') or self.suffix.endswith('B')
        if (axis_value < 0.99) == inverted:
            self.hi = self.mid
        else:
            self.lo = self.mid
        self.iter += 1
        if self.iter >= 20 or self.lo >= self.hi:
            self.active = False
        return not self.active


# ---------------------------------------------------------------------------
# Protocol session


@dataclass
class DeviceInfo:
    is_edge: bool = False
    serial: str = ''
    firmware_date: str = ''
    color: str = ''
    board: str = ''
    hw_version_raw: int = 0
    sw_version_raw: int = 0
    genuine: bool = True
    clone_reason: str = ''
    old_firmware: bool = False
    nvs: dict = field(default_factory=dict)
    finetune: list | None = None
    battery: dict | None = None
    battery_ok: bool = False

    def as_dict(self):
        return {
            'is_edge': self.is_edge,
            'serial': self.serial,
            'firmware_date': self.firmware_date,
            'color': self.color,
            'board': self.board,
            'hw_version_raw': self.hw_version_raw,
            'sw_version_raw': self.sw_version_raw,
            'genuine': self.genuine,
            'clone_reason': self.clone_reason,
            'old_firmware': self.old_firmware,
            'nvs': dict(self.nvs),
            'finetune': list(self.finetune) if self.finetune is not None else None,
            'battery': dict(self.battery) if self.battery else None,
            'battery_ok': self.battery_ok,
        }


def _session_locked(fn):
    """Serialize multi-step calibration protocol operations across threads."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._tx:
            return fn(self, *args, **kwargs)
    return wrapper


class CalibrationSession:
    """Protocol driver for one USB DualSense calibration session.

    ``transport`` must provide ``get_feature(id, size=64)``,
    ``set_feature(id, data)`` and ``sleep(seconds)``.  Device flags
    (is_edge, bus, virtual, product) are supplied by the engine; the session
    itself only enforces protocol-level rules.
    """

    def __init__(self, transport, *, is_edge=False, bus='usb', virtual=False,
                 product_id=None, serial_hint='', battery_provider=None,
                 history=None, on_hold=None, clock=time.monotonic):
        self.transport = transport
        self._tx = threading.RLock()
        self.is_edge = bool(is_edge) or product_id == 0x0DF2 or product_id == 0x0df2
        self.bus = str(bus or '')
        self.virtual = bool(virtual)
        self.product_id = product_id
        self.serial_hint = str(serial_hint or '')
        self._battery_provider = battery_provider
        self.history = history
        self._on_hold = on_hold
        self._clock = clock
        self._closed = False
        self._info = None
        self._nvs = {'status': 'unknown', 'locked': None, 'raw': None}
        self._finetune = None
        self._preflight = None
        self._ft_model = None
        self._saved_ft_baseline = None
        self._range_started_at = None
        self._range_tracker = None
        self._center_active = False
        self._hold = False

    # -- availability ------------------------------------------------------
    @property
    def saved_baseline(self):
        """Copy of the last saved fine-tune baseline, or None."""
        if self._saved_ft_baseline is None:
            return None
        return list(self._saved_ft_baseline)

    def check_availability(self):
        if self.bus != 'usb':
            raise CalibrationError('bluetooth', '仅支持 USB 有线连接校准')
        if self.virtual:
            raise CalibrationError('virtual', '请用 USB 数据线直连手柄，不能在蓝牙桥接虚拟设备上校准')
        return True

    def _ensure_open(self):
        if self._closed:
            raise CalibrationError('closed', '校准会话已关闭')

    def _require_ready(self):
        if (self._preflight is None or self._info is None
                or not getattr(self._info, 'genuine', False)):
            raise CalibrationError('not-ready', '尚未通过校准前检查')

    # -- feature helpers ---------------------------------------------------
    def _get(self, report_id, size=FEATURE_SIZE):
        self._ensure_open()
        try:
            data = self.transport.get_feature(report_id, size=size)
        except CalibrationError:
            raise
        except TimeoutError as exc:
            raise CalibrationError('no-answer', str(exc) or 'no answer') from exc
        except OSError as exc:
            raise CalibrationError('io-error', str(exc)) from exc
        if data is None:
            raise CalibrationError('no-answer', f'no feature report 0x{report_id:02x}')
        return bytes(data)

    def _set(self, report_id, payload):
        self._ensure_open()
        try:
            return self.transport.set_feature(report_id, bytes(payload))
        except CalibrationError:
            raise
        except TimeoutError as exc:
            raise CalibrationError('no-answer', str(exc) or 'no answer') from exc
        except OSError as exc:
            raise CalibrationError('io-error', str(exc)) from exc

    def _sleep(self, seconds):
        try:
            self.transport.sleep(seconds)
        except Exception:
            time.sleep(seconds)

    def sleep(self, seconds):
        """Public sleep seam used by workflow workers; delegates to _sleep."""
        self._sleep(seconds)

    def _test_command(self, device, action, length):
        # SET 0x80 [device, action]; poll 0x81 until echo matches.
        # The reference site reads once and validates; the dualshock-tools
        # implementation retries a few times.  Bounded retries cover slow
        # firmware while an unanswered probe still returns None.
        self._set(FEATURE_TEST_SET, bytes((device, action)))
        for attempt in range(TEST_COMMAND_RETRIES):
            data = self._get(FEATURE_TEST_GET)
            if (len(data) >= 4 and data[0] == FEATURE_TEST_GET
                    and data[1] == device and data[2] == action
                    and data[3] == 0x02):
                return bytes(data[4:4 + length])
            if attempt + 1 < TEST_COMMAND_RETRIES:
                self._sleep(TEST_COMMAND_DELAY)
        return None

    def read_info(self):
        data = self._get(FEATURE_INFO)
        info = parse_info(data)
        info['is_edge'] = self.is_edge
        info['board'] = board_model(info['hw_version_raw'], self.is_edge)
        serial_raw = self._test_command(1, 19, 17)
        serial = ''
        if serial_raw is not None:
            serial = _clean_serial(serial_raw)
        if not serial:
            serial = _clean_serial(self.serial_hint)
        info['serial'] = serial
        info['color'] = serial_color(serial)
        info['old_firmware'] = is_old_firmware(info['firmware_date'])
        return info

    @_session_locked
    def query_nv_status(self):
        self._set(FEATURE_TEST_SET, bytes((3, 3)))
        data = self._get(FEATURE_TEST_GET)
        if len(data) < 5 or data[0] != FEATURE_TEST_GET:
            raise CalibrationError('unreadable', 'invalid NVS status response')
        raw = _read_u32(data, 1, 'big')
        if raw == NVS_PENDING_REBOOT:
            self._nvs = {'status': 'pending_reboot', 'locked': None, 'code': 4, 'raw': raw}
        elif raw == NVS_LOCKED:
            self._nvs = {'status': 'locked', 'locked': True, 'mode': 'temporary',
                         'code': 1, 'raw': raw}
        elif raw == NVS_UNLOCKED:
            self._nvs = {'status': 'unlocked', 'locked': False, 'mode': 'permanent',
                         'code': 0, 'raw': raw}
        else:
            self._nvs = {'status': 'unknown', 'locked': None, 'code': raw, 'raw': raw}
        return dict(self._nvs)

    @_session_locked
    def nvs_unlock(self):
        try:
            self._set(FEATURE_TEST_SET, bytes((3, 2, 101, 50, 64, 12)))
            self._get(FEATURE_TEST_GET)
            return True
        except CalibrationError:
            self._sleep(0.5)
            raise

    @_session_locked
    def nvs_lock(self):
        try:
            self._set(FEATURE_TEST_SET, bytes((3, 1)))
            self._get(FEATURE_TEST_GET)
            return True
        except CalibrationError as exc:
            raise CalibrationError('cannot-lock', str(exc)) from exc

    def reset(self):
        """Send controller reset (clears in-memory temporary calibration)."""
        self._set(FEATURE_TEST_SET, bytes((1, 1)))

    @_session_locked
    def ensure_locked(self):
        nv = self.query_nv_status()
        if nv['status'] == 'pending_reboot':
            raise CalibrationError('pending-reboot', '保存后需要重启手柄')
        if nv.get('locked') is True:
            return True
        self.nvs_lock()
        nv = self.query_nv_status()
        if nv['status'] == 'pending_reboot':
            raise CalibrationError('pending-reboot', '保存后需要重启手柄')
        if nv.get('locked') is not True:
            raise CalibrationError('cannot-lock', '写入保护未锁定，已暂停')
        return True

    @_session_locked
    def read_finetune(self):
        action = 4 if self.is_edge else 2
        self._set(FEATURE_TEST_SET, bytes((12, action)))
        self._sleep(0.1)
        data = self._get(FEATURE_TEST_GET)
        if len(data) < 28:
            return None
        if (data[0] != FEATURE_TEST_GET or data[1] != 12
                or data[2] not in (2, 4) or data[3] != 2):
            return None
        values = [int.from_bytes(data[4 + i * 2:6 + i * 2], 'little')
                  for i in range(12)]
        if not validate_finetune(values, self.is_edge):
            return None
        return values

    @_session_locked
    def write_finetune(self, values):
        self._require_ready()
        if not validate_finetune(values, self.is_edge):
            raise CalibrationError('bad-values', 'invalid fine-tune values')
        pkg = bytearray((12, 1))
        for value in values:
            pkg += bytes((value & 0xFF, (value >> 8) & 0xFF))
        self._set(FEATURE_TEST_SET, pkg)
        self._finetune = [int(v) for v in values]

    def _read_calib_code(self, data):
        if len(data) < 4:
            raise CalibrationError('calibration-failed', 'empty calibration response')
        if data[0] != FEATURE_CALIB_GET:
            raise CalibrationError(
                'calibration-failed',
                f'malformed calibration response 0x{data[0]:02x}')
        return _read_u32(data, 0, 'big')

    def _calib_command(self, payload, expected):
        self._set(FEATURE_CALIB_SET, bytes(payload))
        data = self._get(FEATURE_CALIB_GET)
        raw = self._read_calib_code(data)
        if raw != expected:
            raise CalibrationError(
                'calibration-failed',
                f'calibration response 0x{raw:08x}, expected 0x{expected:08x}')
        return raw

    # -- center / range commands ------------------------------------------
    @_session_locked
    def center_begin(self):
        self._require_ready()
        self._calib_command((1, 1, 1), CENTER_BEGIN)
        self._center_active = True

    @_session_locked
    def center_sample(self):
        self._require_ready()
        self._calib_command((3, 1, 1), CENTER_BEGIN)

    @_session_locked
    def center_end(self):
        self._require_ready()
        if not self.is_edge:
            self._calib_command((2, 1, 1), CENTER_END)
            self._center_active = False
            return
        self.center_end_edge()
        self._center_active = False

    def center_end_edge(self):
        # First call expects CENTER_BEGIN, second accepts either final code.
        self._set(FEATURE_CALIB_SET, bytes((2, 1, 1)))
        data = self._get(FEATURE_CALIB_GET)
        raw = self._read_calib_code(data)
        if raw != CENTER_BEGIN:
            raise CalibrationError('calibration-failed',
                                   f'Edge center end step 1 failed: 0x{raw:08x}')
        self._set(FEATURE_CALIB_SET, bytes((2, 1, 1)))
        data = self._get(FEATURE_CALIB_GET)
        raw = self._read_calib_code(data)
        if raw not in EDGE_CENTER_END_ACCEPTED:
            raise CalibrationError('calibration-failed',
                                   f'Edge center end step 2 failed: 0x{raw:08x}')

    @_session_locked
    def range_begin(self):
        self._require_ready()
        self._calib_command((1, 1, 2), RANGE_BEGIN)

    @_session_locked
    def range_end(self):
        self._require_ready()
        if not self.is_edge:
            self._calib_command((2, 1, 2), RANGE_END)
            return
        self._set(FEATURE_CALIB_SET, bytes((2, 1, 2)))
        data = self._get(FEATURE_CALIB_GET)
        raw = self._read_calib_code(data)
        if raw != RANGE_BEGIN:
            raise CalibrationError('calibration-failed',
                                   f'Edge range end step 1 failed: 0x{raw:08x}')
        self._set(FEATURE_CALIB_SET, bytes((2, 1, 2)))
        data = self._get(FEATURE_CALIB_GET)
        raw = self._read_calib_code(data)
        if raw != EDGE_RANGE_END:
            raise CalibrationError('calibration-failed',
                                   f'Edge range end step 2 failed: 0x{raw:08x}')

    @_session_locked
    def quick_center_calibration(self):
        """Begin, 5×(100 ms + sample), end (reference quick method)."""
        self._require_ready()
        self.ensure_locked()
        self.center_begin()
        for _ in range(CENTER_SAMPLES):
            self._sleep(CENTER_SAMPLE_DELAY)
            self.center_sample()
        self.center_end()
        self._finetune = None
        return {'samples': CENTER_SAMPLES}

    # -- preflight ---------------------------------------------------------
    def read_battery(self):
        if self._battery_provider is None:
            return None
        try:
            value = self._battery_provider()
        except Exception:
            return None
        if isinstance(value, dict):
            return value
        return None

    def battery_ok(self, battery=None):
        battery = battery if battery is not None else self.read_battery()
        if not battery:
            return False
        level = battery.get('percent')
        if level is None:
            level = battery.get('level')
        try:
            level = float(level)
        except (TypeError, ValueError):
            return False
        return level >= MIN_SAVE_BATTERY

    @_session_locked
    def preflight(self, *, save_baseline=True):
        """Run the full preflight checks and return a DeviceInfo dict."""
        self.check_availability()
        info = DeviceInfo(is_edge=self.is_edge)
        try:
            parsed = self.read_info()
        except CalibrationError as exc:
            if exc.code in ('no-answer', 'io-error', 'unreadable'):
                info.genuine = False
                info.clone_reason = ''
                raise CalibrationError('no-answer' if exc.code == 'no-answer'
                                       else 'unreadable',
                                       '读不到手柄信息，不开放校准') from exc
            raise
        info.serial = parsed['serial']
        info.firmware_date = parsed['firmware_date']
        info.color = parsed['color']
        info.board = parsed['board']
        info.hw_version_raw = parsed['hw_version_raw']
        info.sw_version_raw = parsed['sw_version_raw']
        info.old_firmware = parsed['old_firmware']
        if is_future_build(parsed['firmware_date']):
            info.genuine = False
            info.clone_reason = 'build-date'
            raise CalibrationError(
                'clone',
                f"固件日期写着{build_year(parsed['firmware_date'])}年，晚于今年："
                '原装手柄不会这样，不开放校准')
        if info.old_firmware:
            raise CalibrationError(
                'old-firmware',
                '这只 DualSense 的固件太旧（2020/2021 不支持校准）：请先更新手柄固件')
        # Genuine controllers answer the fine-tune query.
        ft = self.read_finetune()
        if ft is None:
            info.genuine = False
            info.clone_reason = 'finetune'
            raise CalibrationError(
                'clone', '读不到摇杆的微调数值，原装 DualSense 都能读到：不开放校准')
        info.finetune = list(ft)
        self._finetune = list(ft)
        info.battery = self.read_battery()
        info.battery_ok = self.battery_ok(info.battery)
        # Acquire the write-protection lock (temporary/RAM state).
        try:
            self.ensure_locked()
            info.nvs = dict(self._nvs)
        except CalibrationError as exc:
            info.nvs = dict(self._nvs)
            if exc.code == 'pending-reboot':
                raise
            raise CalibrationError('cannot-lock', '写入保护锁不上，已暂停') from exc
        self._info = info
        self._preflight = info
        saved = None
        if save_baseline and self.history is not None and info.serial:
            try:
                key = history_key(info.serial)
                self.history.add_original(key, info.finetune, serial=info.serial)
                saved = self.history.get_saved_values(key)
            except Exception:
                saved = None
        if saved is not None and not validate_finetune(saved, self.is_edge):
            saved = None
        self._saved_ft_baseline = saved or info.finetune
        return info.as_dict()

    # -- fine-tune ---------------------------------------------------------
    @_session_locked
    def reload_finetune(self):
        """Reload fine-tune values under the lock without preflight/model changes."""
        self._require_ready()
        self.ensure_locked()
        ft = self.read_finetune()
        if ft is None:
            raise CalibrationError('clone', '读不到微调数据')
        self._finetune = list(ft)
        return list(ft)

    @_session_locked
    def load_finetune(self):
        if self._info is None:
            self.preflight()
        values = self.reload_finetune()
        if self._ft_model is None:
            self._ft_model = FinetuneModel(values, is_edge=self.is_edge)
            if self._saved_ft_baseline:
                self._ft_model.saved = list(self._saved_ft_baseline)
        return list(values)

    def make_finetune_model(self, values, saved=None):
        model = FinetuneModel(values, is_edge=self.is_edge)
        if saved is not None and validate_finetune(saved, self.is_edge):
            model.saved = list(saved)
        self._ft_model = model
        return model

    def write_finetune_model(self, model):
        values = list(model.values)
        self.write_finetune(values)
        self._finetune = list(values)
        return values

    # -- range workflow ----------------------------------------------------
    @_session_locked
    def start_range(self):
        self._require_ready()
        self.ensure_locked()
        self.range_begin()
        self._range_started_at = self._clock()
        self._range_tracker = RangeTracker(('L', 'R'))
        return self._range_tracker

    @_session_locked
    def finish_range(self):
        self._require_ready()
        if self._range_tracker is None:
            raise CalibrationError('range-not-started', '外圈校准尚未开始')
        self.range_end()
        self._range_tracker = None
        self._range_started_at = None
        self._finetune = None

    @_session_locked
    def cancel_range_best_effort(self):
        if self._range_tracker is None:
            return
        try:
            self.range_end()
        except Exception:
            pass
        self._range_tracker = None
        self._range_started_at = None

    @_session_locked
    def cancel_in_progress(self):
        """Best-effort leave calibration mode and clear RAM calibration.

        Used when the calibration window closes or a wizard is cancelled so
        the controller is never left in a dangling center/range calibration
        state.  No-op when no calibration flow is active.
        """
        self.cancel_range_best_effort()
        if self._center_active:
            try:
                self.reset()
            finally:
                self._center_active = False

    # -- save --------------------------------------------------------------
    @_session_locked
    def save_permanent(self, expected_values=None, *, history_entry=None):
        self._require_ready()
        if not self.battery_ok():
            raise CalibrationError('low-battery',
                                   f'电量低于 {MIN_SAVE_BATTERY}%，充电后才能永久保存')
        self.ensure_locked()
        if expected_values is not None:
            # Flush the latest UI values under the same session lock so no
            # concurrent fine-tune write can race with the permanent save.
            self.write_finetune(expected_values)
        if self.is_edge:
            self._save_edge()
        else:
            try:
                self.nvs_unlock()
                nv_after_unlock = self.query_nv_status()
                if nv_after_unlock.get('status') != 'unlocked':
                    raise CalibrationError(
                        'save-rejected', '手柄未接受解锁/保存命令，未写入存储')
                self.nvs_lock()
            except CalibrationError:
                self._restore_lock_best_effort()
                raise
        try:
            nv = self.query_nv_status()
        except CalibrationError as exc:
            self._restore_lock_best_effort()
            raise CalibrationError('cannot-lock', '保存后无法确认写入保护状态') from exc
        pending = nv.get('status') == 'pending_reboot'
        if not pending and nv.get('locked') is not True:
            self._restore_lock_best_effort()
            raise CalibrationError(
                'cannot-lock', '保存后写入保护未锁定，请检查手柄状态',
                saved=False)
        if not pending:
            try:
                back = self.read_finetune()
            except CalibrationError as exc:
                raise CalibrationError(
                    'verify-failed', '保存后无法回读微调值，无法确认保存结果') from exc
            expected = (list(expected_values) if expected_values is not None
                        else self._finetune)
            if expected is None or back is None or list(back) != list(expected):
                raise CalibrationError(
                    'verify-failed', '保存后回读微调值与预期不一致，请重新检查')
        # Device persistence succeeded (including pending_reboot): commit the
        # saved baseline and optional history entry inside the same tx.
        source = (expected_values if expected_values is not None
                  else self._finetune)
        baseline = None
        if source is not None:
            baseline = [int(v) for v in source]
            self._saved_ft_baseline = list(baseline)
            if self._ft_model is not None:
                if validate_finetune(baseline, self.is_edge):
                    self._ft_model.set_saved(baseline)
                else:
                    self._ft_model.saved = list(baseline)
        history_error = None
        if history_entry is not None and self.history is not None:
            serial = ''
            info = self._info if self._info is not None else self._preflight
            if info is not None:
                try:
                    serial = getattr(info, 'serial', '') or ''
                except Exception:
                    serial = ''
            key = history_key(serial) if serial else ''
            if key:
                try:
                    values = (list(baseline) if baseline is not None
                              else list(history_entry.get('values') or []))
                    self.history.set_saved_values(key, values)
                    self.history.add_entry(key, history_entry)
                except Exception as exc:
                    history_error = str(exc) or type(exc).__name__
        return {'success': True, 'pending_reboot': pending, 'nvs': nv,
                'history_error': history_error}

    def _restore_lock_best_effort(self):
        """Re-establish NVS write protection after a failed save."""
        for _ in range(2):
            try:
                nv = self.query_nv_status()
                if (nv.get('status') == 'pending_reboot'
                        or nv.get('locked') is True):
                    return True
            except Exception:
                pass
            try:
                self.nvs_lock()
            except Exception:
                pass
        try:
            nv = self.query_nv_status()
            return (nv.get('status') == 'pending_reboot'
                    or nv.get('locked') is True)
        except Exception:
            return False

    def _save_edge(self):
        self._sleep(0.1)
        try:
            self._unlock_module(0)
            self._unlock_module(1)
            self.nvs_unlock()
            nv_after_unlock = self.query_nv_status()
            if nv_after_unlock.get('status') != 'unlocked':
                raise CalibrationError(
                    'save-rejected', '手柄未接受解锁/保存命令，未写入存储')
            self._sleep(0.05)
            data = self.read_finetune()
            if data is None:
                raise CalibrationError('clone', '读不到摇杆微调数据')
            self.write_finetune(data)
            self._sleep(0.1)
            self._lock_module(0)
            self._lock_module(1)
            self._sleep(0.1)
            self.nvs_lock()
            self._sleep(0.25)
        except Exception:
            # Best effort: re-lock both modules and restore NVS write
            # protection so a failed save never leaves the device unlocked.
            for _ in range(2):
                for idx in (0, 1):
                    try:
                        self._lock_module(idx)
                    except Exception:
                        pass
                if self._restore_lock_best_effort():
                    break
            raise

    def _wait_test_written(self, device, action):
        for attempt in range(EDGE_MODULE_POLL_RETRIES):
            data = self._get(FEATURE_TEST_GET)
            if (len(data) >= 4 and data[0] == FEATURE_TEST_GET
                    and data[1] == device and data[2] == action
                    and data[3] == 0x02):
                return True
            self._sleep(EDGE_MODULE_POLL_DELAY)
        return False

    def _unlock_module(self, index):
        self._set(FEATURE_TEST_SET, bytes((21, 6, int(index), 11)))
        self._sleep(EDGE_MODULE_SETTLE)
        if not self._wait_test_written(21, 6):
            raise CalibrationError('module-lock', f'无法解锁摇杆模块 {index}')

    def _lock_module(self, index):
        self._set(FEATURE_TEST_SET, bytes((21, 4, int(index), 8)))
        self._sleep(EDGE_MODULE_SETTLE)
        if not self._wait_test_written(21, 4):
            raise CalibrationError('module-lock', f'无法锁定摇杆模块 {index}')

    # -- undo --------------------------------------------------------------
    @_session_locked
    def undo_temporary(self, *, expect_values=None):
        """Reset the controller to clear RAM calibration and verify state."""
        self._require_ready()
        self.cancel_range_best_effort()
        try:
            self.reset()
        except CalibrationError:
            pass
        self._sleep(RESET_SETTLE)
        self._finetune = None
        self._ft_model = None
        baseline = expect_values if expect_values is not None else self._saved_ft_baseline
        if baseline:
            try:
                self.ensure_locked()
                now_values = self.read_finetune()
            except CalibrationError as exc:
                raise CalibrationError(
                    'undo-unverified',
                    '无法确认撤销结果：请拔掉 USB 线，长按 PS 键约 10 秒关机后重连') from exc
            if now_values is None or list(now_values) != list(baseline):
                raise CalibrationError(
                    'undo-unverified',
                    '撤销没有生效：手柄里仍是校准后的数值；请拔掉 USB 线，'
                    '长按 PS 键约 10 秒关机后重新连接')
        return True

    def close(self):
        # Wait for any in-flight transaction (e.g. permanent save + rollback)
        # before closing so rollback commands are never rejected as closed.
        with self._tx:
            try:
                self.cancel_in_progress()
            except Exception:
                pass
            self._closed = True

    def cancel_in_progress_best_effort(self):
        acquired = False
        try:
            acquired = self._tx.acquire(timeout=0.25)
            if acquired:
                self.cancel_in_progress()
        except Exception:
            pass
        finally:
            if acquired:
                try:
                    self._tx.release()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# History storage


def history_key(serial):
    serial = str(serial or '').strip()
    return serial or ''


def default_history_path():
    from . import config as cfgmod
    return os.path.join(cfgmod.CONFIG_DIR, 'calibration_history.json')


class CalibrationHistory:
    """Per-controller calibration records persisted atomically as JSON."""

    MAX_ENTRIES = 50

    def __init__(self, path=None):
        self.path = path or default_history_path()
        self._lock = threading.RLock()
        self._data = {'version': 1, 'controllers': {}}
        self.load()

    @staticmethod
    def _reject_constant(token):
        raise ValueError(f'non-finite JSON constant: {token}')

    @classmethod
    def _all_finite(cls, value):
        if isinstance(value, float):
            return math.isfinite(value)
        if isinstance(value, dict):
            return all(cls._all_finite(v) for v in value.values())
        if isinstance(value, (list, tuple)):
            return all(cls._all_finite(v) for v in value)
        return True

    @classmethod
    def _clean_entry(cls, item):
        if not isinstance(item, dict):
            return None
        ident = item.get('id')
        if not isinstance(ident, str) or not ident or len(ident) > 128:
            return None
        values = item.get('values')
        if (not validate_finetune(values, True)
                and not validate_finetune(values, False)):
            return None
        ts = item.get('ts')
        if (isinstance(ts, bool) or not isinstance(ts, (int, float))
                or not math.isfinite(float(ts))):
            return None
        kind = item.get('type')
        if not isinstance(kind, str):
            kind = 'record'
        return {
            'id': ident,
            'ts': float(ts),
            'type': kind[:32],
            'values': [int(v) for v in values],
            'saved': bool(item.get('saved')),
            'note': str(item.get('note') or '')[:256],
            'before': item.get('before') if isinstance(item.get('before'), (dict, list, type(None))) else None,
            'after': item.get('after') if isinstance(item.get('after'), (dict, list, type(None))) else None,
        }

    def load(self):
        with self._lock:
            try:
                try:
                    if os.path.getsize(self.path) > 2 * 1024 * 1024:
                        raise ValueError('history file too large')
                except OSError:
                    pass
                with open(self.path, 'r', encoding='utf-8') as fh:
                    raw = json.load(fh, parse_constant=self._reject_constant)
                if not isinstance(raw, dict) or not self._all_finite(raw):
                    raise ValueError('invalid history object')
                controllers = raw.get('controllers')
                if not isinstance(controllers, dict) or len(controllers) > 1024:
                    raise ValueError('invalid controllers map')
                clean = {}
                for key, entry in controllers.items():
                    if not isinstance(key, str) or not isinstance(entry, dict):
                        continue
                    if len(clean) >= 512:
                        break
                    original = entry.get('original')
                    entries = entry.get('entries')
                    clean_entries = []
                    if isinstance(entries, list):
                        for item in entries:
                            cleaned = self._clean_entry(item)
                            if cleaned is not None:
                                clean_entries.append(cleaned)
                    clean_entry = {
                        'serial': str(entry.get('serial') or key)[:128],
                        'original': self._clean_original(original),
                        'entries': clean_entries[-self.MAX_ENTRIES:],
                        'saved_values': entry.get('saved_values')
                        if validate_finetune(entry.get('saved_values'), True)
                        or validate_finetune(entry.get('saved_values'), False)
                        else None,
                    }
                    clean[key] = clean_entry
                self._data = {'version': 1, 'controllers': clean}
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            except FileNotFoundError:
                self._data = {'version': 1, 'controllers': {}}
            except Exception:
                try:
                    if os.path.exists(self.path):
                        corrupt = self.path + '.corrupt'
                        os.replace(self.path, corrupt)
                        try:
                            os.chmod(corrupt, 0o600)
                        except OSError:
                            pass
                except OSError:
                    pass
                self._data = {'version': 1, 'controllers': {}}

    @staticmethod
    def _clean_original(original):
        if not isinstance(original, dict):
            return None
        values = original.get('values')
        if not validate_finetune(values, True) and not validate_finetune(values, False):
            return None
        ts = original.get('ts')
        if (isinstance(ts, bool) or not isinstance(ts, (int, float))
                or not math.isfinite(float(ts))):
            ts = None
        return {
            'ts': ts,
            'values': [int(v) for v in values],
            'note': str(original.get('note') or '')[:256],
        }

    def _save_locked(self):
        directory = os.path.dirname(self.path) or '.'
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        except OSError:
            pass
        data = json.dumps(self._data, ensure_ascii=False, indent=2,
                          allow_nan=False)
        fd, tmp = tempfile.mkstemp(prefix='.calib-', suffix='.tmp', dir=directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                fh.write(data)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def controllers(self):
        with self._lock:
            return copy.deepcopy(self._data['controllers'])

    def get(self, key):
        with self._lock:
            entry = self._data['controllers'].get(str(key))
            return copy.deepcopy(entry) if entry else None

    def get_saved_values(self, key):
        with self._lock:
            entry = self._data['controllers'].get(str(key))
            if not entry:
                return None
            values = entry.get('saved_values')
            if validate_finetune(values, True) or validate_finetune(values, False):
                return list(values)
            return None

    def set_saved_values(self, key, values):
        if not validate_finetune(values, True) and not validate_finetune(values, False):
            raise ValueError('invalid fine-tune values')
        with self._lock:
            # Memory is authoritative within this process: update it before
            # touching disk so a failed write leaves the latest saved values
            # visible to a subsequent preflight/session (disk may lag/fail).
            container = self._ensure_controller_locked(key)
            container['saved_values'] = [int(v) for v in values]
            self._save_locked()

    def add_original(self, key, values, *, serial='', ts=None, note=''):
        if not validate_finetune(values, True) and not validate_finetune(values, False):
            raise ValueError('invalid fine-tune values')
        with self._lock:
            container = self._ensure_controller_locked(key)
            if serial and not container.get('serial'):
                container['serial'] = str(serial)
            if container.get('original') is None:
                container['original'] = {
                    'ts': float(ts if ts is not None else time.time()),
                    'values': [int(v) for v in values],
                    'note': str(note or ''),
                }
                if container.get('saved_values') is None:
                    container['saved_values'] = [int(v) for v in values]
                self._save_locked()

    def add_entry(self, key, entry):
        with self._lock:
            # As with set_saved_values(), memory commits before the disk write:
            # a failed persist leaves entries/saved_values updated in-process.
            container = self._ensure_controller_locked(key)
            entries = container.setdefault('entries', [])
            if entry.get('id'):
                entries[:] = [e for e in entries if e.get('id') != entry['id']]
            entries.append(copy.deepcopy(entry))
            if len(entries) > self.MAX_ENTRIES:
                del entries[:len(entries) - self.MAX_ENTRIES]
            if entry.get('saved') and (
                    validate_finetune(entry.get('values'), True)
                    or validate_finetune(entry.get('values'), False)):
                container['saved_values'] = [int(v) for v in entry['values']]
            self._save_locked()
            return copy.deepcopy(entry)

    def delete_entry(self, key, entry_id):
        with self._lock:
            container = self._data['controllers'].get(str(key))
            if not container:
                return False
            entries = container.get('entries') or []
            new_entries = [e for e in entries if e.get('id') != entry_id]
            if len(new_entries) == len(entries):
                return False
            container['entries'] = new_entries
            self._save_locked()
            return True

    def clear(self, key):
        with self._lock:
            container = self._data['controllers'].get(str(key))
            if not container:
                return
            container['entries'] = []
            self._save_locked()

    def _ensure_controller_locked(self, key):
        key = str(key)
        controllers = self._data['controllers']
        container = controllers.get(key)
        if container is None:
            container = {'serial': key, 'original': None, 'entries': [],
                         'saved_values': None}
            controllers[key] = container
        return container
