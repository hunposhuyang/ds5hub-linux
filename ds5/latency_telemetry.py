"""Opt-in host-side latency telemetry (P0-03, schema 1).

The module is intentionally standard-library only and has no import-time side
effects.  Telemetry is disabled by default: every ``record_*`` method returns
immediately without reading a clock, allocating containers or touching the
fixed sample rings.  Callers opt in explicitly by constructing
``LatencyTelemetry(enabled=True)`` (or by toggling :attr:`enabled`).

Units in the snapshot are fixed:

* ``ms``      -- wall-clock milliseconds (``time.monotonic_ns`` based)
* ``samples`` -- sample counts / lateness in samples
* ``ppm``     -- parts per million for the 60 s host sample-clock window

Percentiles use linear interpolation between order statistics (the same
``(n - 1) * q`` definition as numpy's default ``percentile``).  With zero
samples a percentile is ``None``; with fewer than ``ring_size`` samples only
the samples recorded so far are used.  All snapshot keys are always present.
"""
from __future__ import annotations

from array import array
import math
import time

TELEMETRY_SCHEMA_VERSION = 1
DEFAULT_RATE = 48000
DEFAULT_RING_SIZE = 600
DEFAULT_WINDOW_SECONDS = 60.0
_NS_PER_SECOND = 1_000_000_000


def _monotonic_seconds():
    """Read the monotonic clock via ``time.monotonic_ns`` as seconds."""
    return time.monotonic_ns() / _NS_PER_SECOND


def _coerce_positive_int(value, name):
    if isinstance(value, bool):
        raise ValueError(f'{name} must be a positive integer')
    if isinstance(value, int):
        number = int(value)
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f'{name} must be a positive integer')
        number = int(value)
    else:
        raise ValueError(f'{name} must be a positive integer')
    if number <= 0:
        raise ValueError(f'{name} must be a positive integer')
    return number


def _coerce_positive_seconds(value):
    if isinstance(value, bool):
        raise ValueError('window_seconds must be a positive finite number')
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(
                'window_seconds must be a positive finite number') from None
    else:
        raise ValueError('window_seconds must be a positive finite number')
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError('window_seconds must be a positive finite number')
    return number

#: Snapshot fields in stable schema order.  ``schema`` and ``enabled`` are
#: added by :meth:`LatencyTelemetry.snapshot`.
SNAPSHOT_FIELDS = (
    'blocks',
    'sample_pos',
    'block_deadline_late',
    'block_process_ms',
    'mixer_process_ms',
    'write_ms',
    'cue_drain_ms',
    'due_events_late',
    'due_latency_samples',
    'monitor_underrun_blocks',
    'monitor_short_samples',
    'iso_queue_len',
    'iso_queue_age_ms',
    'iso_queue_age_available',
    'bt_pending_max',
    'bt_stream_mode',
    'host_sample_clock_ppm_60s',
    'stale_blocks',
    'dropped_events',
    'inbox_due_rejected',
)


def percentile(values, q):
    """Return the linearly interpolated ``q`` quantile (0..1) or ``None``.

    ``values`` may be any iterable of finite numbers.  An empty input yields
    ``None``.  The input is copied and sorted; the function is only used from
    :meth:`LatencyTelemetry.snapshot`, never from the per-block hot path.
    """
    try:
        ordered = sorted(float(value) for value in values)
    except (TypeError, ValueError):
        return None
    n = len(ordered)
    if n == 0:
        return None
    if n == 1:
        return ordered[0]
    try:
        q = float(q)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(q):
        return None
    if q <= 0.0:
        return ordered[0]
    if q >= 1.0:
        return ordered[-1]
    pos = (n - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def p50_p95(values):
    """Return ``(p50, p95)`` for ``values`` (``(None, None)`` if empty)."""
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return None, None
    return percentile(ordered, 0.50), percentile(ordered, 0.95)


def default_snapshot(enabled=False):
    """Return a fresh schema-1 default snapshot (all fields present)."""
    return {
        'schema': TELEMETRY_SCHEMA_VERSION,
        'enabled': bool(enabled),
        'blocks': 0,
        'sample_pos': 0,
        'block_deadline_late': {'count': 0, 'max_ms': 0.0},
        'block_process_ms': {'last': None, 'p50': None, 'p95': None},
        'mixer_process_ms': {'last': None, 'p50': None, 'p95': None},
        'write_ms': None,
        'cue_drain_ms': None,
        'due_events_late': 0,
        'due_latency_samples': {'last': None, 'p50': None, 'p95': None},
        'monitor_underrun_blocks': 0,
        'monitor_short_samples': 0,
        'iso_queue_len': 0,
        'iso_queue_age_ms': {'p50': None, 'p95': None, 'max': None},
        'iso_queue_age_available': True,
        'bt_pending_max': 0,
        'bt_stream_mode': '',
        'host_sample_clock_ppm_60s': None,
        'stale_blocks': 0,
        'dropped_events': 0,
        'inbox_due_rejected': 0,
    }


class LatencyTelemetry:
    """Fixed-ring host latency telemetry collector.

    Parameters
    ----------
    enabled:
        When false (the default) every ``record_*`` call is an early return:
        no clock read, no allocation and no ring mutation.
    rate:
        Host sample rate used for the 60 s sample-clock drift window.
    ring_size:
        Number of recent samples retained for each percentile ring.
    window_seconds:
        Window length for ``host_sample_clock_ppm_60s`` (seconds).
    """

    __slots__ = (
        'enabled',
        'rate',
        'ring_size',
        'window_seconds',
        '_blocks',
        '_sample_pos',
        '_deadline_late_count',
        '_deadline_late_max_ms',
        '_block_process_last',
        '_mixer_last',
        '_due_events_late',
        '_due_latency_last',
        '_write_ms',
        '_cue_drain_ms',
        '_monitor_underrun_blocks',
        '_monitor_short_samples',
        '_iso_queue_len',
        '_iso_queue_age_available',
        '_bt_pending_max',
        '_bt_stream_mode',
        '_stale_blocks',
        '_dropped_events',
        '_inbox_due_rejected',
        '_block_process_ring',
        '_block_process_idx',
        '_block_process_count',
        '_mixer_ring',
        '_mixer_idx',
        '_mixer_count',
        '_due_ring',
        '_due_idx',
        '_due_count',
        '_iso_age_ring',
        '_iso_age_idx',
        '_iso_age_count',
        '_drift_start_now',
        '_drift_start_sample',
        '_drift_last_now',
        '_drift_last_sample',
        '_clock_ppm',
    )

    def __init__(self, enabled=False, rate=48000, ring_size=600,
                 window_seconds=60.0):
        rate = _coerce_positive_int(rate, 'rate')
        ring_size = _coerce_positive_int(ring_size, 'ring_size')
        window_seconds = _coerce_positive_seconds(window_seconds)

        self.enabled = bool(enabled)
        self.rate = rate
        self.ring_size = ring_size
        self.window_seconds = window_seconds

        self._blocks = 0
        self._sample_pos = 0
        self._deadline_late_count = 0
        self._deadline_late_max_ms = 0.0
        self._block_process_last = None
        self._mixer_last = None
        self._due_events_late = 0
        self._due_latency_last = None
        self._write_ms = None
        self._cue_drain_ms = None
        self._monitor_underrun_blocks = 0
        self._monitor_short_samples = 0
        self._iso_queue_len = 0
        self._iso_queue_age_available = True
        self._bt_pending_max = 0
        self._bt_stream_mode = ''
        self._stale_blocks = 0
        self._dropped_events = 0
        self._inbox_due_rejected = 0

        # Rings are allocated when enabled at construction or lazily on the
        # first enabled record call after a runtime toggle; disabled instances
        # with the default constructor perform no allocation at all.
        self._block_process_ring = None
        self._block_process_idx = 0
        self._block_process_count = 0
        self._mixer_ring = None
        self._mixer_idx = 0
        self._mixer_count = 0
        self._due_ring = None
        self._due_idx = 0
        self._due_count = 0
        self._iso_age_ring = None
        self._iso_age_idx = 0
        self._iso_age_count = 0

        self._drift_start_now = None
        self._drift_start_sample = None
        self._drift_last_now = None
        self._drift_last_sample = None
        self._clock_ppm = None

        # Enabled collectors pre-allocate their fixed rings; disabled
        # collectors allocate nothing at all.
        if self.enabled:
            self._ensure_rings()

    # ---------- internal helpers -----------------------------------------
    def _ensure_rings(self):
        if self._block_process_ring is not None:
            return
        size = self.ring_size
        zero = array('d', [0.0]) * size
        block_ring = array('d', zero)
        mixer_ring = array('d', zero)
        due_ring = array('d', zero)
        iso_age_ring = array('d', zero)
        # Publish the non-guard rings first and the guard last so a thread
        # that observes a non-None guard also observes every other ring.
        self._mixer_ring = mixer_ring
        self._due_ring = due_ring
        self._iso_age_ring = iso_age_ring
        self._block_process_ring = block_ring

    def _reset_rings(self):
        for name in ('_block_process_ring', '_mixer_ring', '_due_ring',
                     '_iso_age_ring'):
            ring = getattr(self, name)
            if ring is not None:
                # Zeroing keeps old samples out of reach; counts are reset too.
                for index in range(len(ring)):
                    ring[index] = 0.0
        self._block_process_idx = 0
        self._block_process_count = 0
        self._mixer_idx = 0
        self._mixer_count = 0
        self._due_idx = 0
        self._due_count = 0
        self._iso_age_idx = 0
        self._iso_age_count = 0

    @staticmethod
    def _ring_values(ring, count):
        if ring is None or count <= 0:
            return []
        if count >= len(ring):
            return list(ring)
        return list(ring[:count])

    @staticmethod
    def _ring_stats(ring, count, last):
        values = LatencyTelemetry._ring_values(ring, count)
        if not values:
            return {'last': last, 'p50': None, 'p95': None}
        ordered = sorted(values)
        return {
            'last': last,
            'p50': percentile(ordered, 0.50),
            'p95': percentile(ordered, 0.95),
        }

    @staticmethod
    def _finite_float(value):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None

    def _update_drift(self, sample_pos, now):
        now = self._finite_float(now)
        if now is None:
            return
        try:
            sample_pos = int(sample_pos)
        except (TypeError, ValueError, OverflowError):
            return
        if self._drift_start_now is None:
            self._drift_start_now = now
            self._drift_start_sample = sample_pos
            self._drift_last_now = now
            self._drift_last_sample = sample_pos
            return
        if now < self._drift_start_now or \
                sample_pos < self._drift_start_sample:
            # Audio reopen / clock restart: begin a fresh window.
            self._drift_start_now = now
            self._drift_start_sample = sample_pos
            self._drift_last_now = now
            self._drift_last_sample = sample_pos
            self._clock_ppm = None
            return
        elapsed = now - self._drift_start_now
        if elapsed >= self.window_seconds:
            sample_elapsed = (sample_pos - self._drift_start_sample) / self.rate
            if elapsed > 0.0:
                self._clock_ppm = (
                    (sample_elapsed - elapsed) / elapsed) * 1e6
            self._drift_start_now = now
            self._drift_start_sample = sample_pos
        self._drift_last_now = now
        self._drift_last_sample = sample_pos

    # ---------- lifecycle / drift window ---------------------------------
    def reset(self):
        """Reset all counters, rings, drift window and cached ppm value."""
        self._blocks = 0
        self._sample_pos = 0
        self._deadline_late_count = 0
        self._deadline_late_max_ms = 0.0
        self._block_process_last = None
        self._mixer_last = None
        self._due_events_late = 0
        self._due_latency_last = None
        self._write_ms = None
        self._cue_drain_ms = None
        self._monitor_underrun_blocks = 0
        self._monitor_short_samples = 0
        self._iso_queue_len = 0
        self._iso_queue_age_available = True
        self._bt_pending_max = 0
        self._bt_stream_mode = ''
        self._stale_blocks = 0
        self._dropped_events = 0
        self._inbox_due_rejected = 0
        self._reset_rings()
        self._drift_start_now = None
        self._drift_start_sample = None
        self._drift_last_now = None
        self._drift_last_sample = None
        self._clock_ppm = None

    def reset_clock_window(self):
        """Start a fresh 60 s sample-clock drift window (no timing read)."""
        self._drift_start_now = None
        self._drift_start_sample = None
        self._drift_last_now = None
        self._drift_last_sample = None
        self._clock_ppm = None

    # Convenient aliases used by callers around audio reopen/suspend.
    reset_drift_window = reset_clock_window
    reset_host_clock_window = reset_clock_window
    reset_sample_clock_window = reset_clock_window
    restart_clock_window = reset_clock_window
    mark_clock_window_reset = reset_clock_window

    # ---------- recording methods ----------------------------------------
    def record_block(self, sample_pos, process_ms, *, deadline_late_ms=0.0,
                     mixer_ms=None, write_ms=None, cue_drain_ms=None,
                     stale=0, dropped_events=0, inbox_due_rejected=0,
                     now=None):
        """Record one completed Engine audio block.

        ``process_ms`` is the full ``_process_block`` wall time (including
        mixer, HapticBus/output stage, cue drain and ``_write_audio``).
        Sub-timings are recorded independently when supplied.  ``now`` is
        injectable (seconds) for deterministic tests and defaults to
        ``time.monotonic_ns()`` converted to seconds.
        """
        if not self.enabled:
            return
        if now is None:
            now = _monotonic_seconds()
        self._ensure_rings()

        try:
            sample_pos = int(sample_pos)
        except (TypeError, ValueError, OverflowError):
            sample_pos = self._sample_pos
        self._sample_pos = sample_pos

        self._blocks += 1

        process_value = self._finite_float(process_ms)
        if process_value is not None:
            self._block_process_last = process_value
            idx = self._block_process_idx
            self._block_process_ring[idx] = process_value
            idx += 1
            if idx == self.ring_size:
                idx = 0
            self._block_process_idx = idx
            if self._block_process_count < self.ring_size:
                self._block_process_count += 1

        late = self._finite_float(deadline_late_ms)
        if late is not None and late > 0.0:
            self._deadline_late_count += 1
            if late > self._deadline_late_max_ms:
                self._deadline_late_max_ms = late

        if mixer_ms is not None:
            mixer_value = self._finite_float(mixer_ms)
            if mixer_value is not None:
                self._mixer_last = mixer_value
                idx = self._mixer_idx
                self._mixer_ring[idx] = mixer_value
                idx += 1
                if idx == self.ring_size:
                    idx = 0
                self._mixer_idx = idx
                if self._mixer_count < self.ring_size:
                    self._mixer_count += 1

        if write_ms is not None:
            write_value = self._finite_float(write_ms)
            if write_value is not None:
                self._write_ms = write_value
        if cue_drain_ms is not None:
            cue_value = self._finite_float(cue_drain_ms)
            if cue_value is not None:
                self._cue_drain_ms = cue_value

        if stale:
            try:
                self._stale_blocks += int(stale)
            except (TypeError, ValueError, OverflowError):
                pass
        if dropped_events:
            try:
                self._dropped_events += int(dropped_events)
            except (TypeError, ValueError, OverflowError):
                pass
        if inbox_due_rejected:
            try:
                self._inbox_due_rejected += int(inbox_due_rejected)
            except (TypeError, ValueError, OverflowError):
                pass

        self._update_drift(sample_pos, now)

    def record_due(self, late_samples):
        """Record lateness (in samples) of a due event application."""
        if not self.enabled:
            return
        value = self._finite_float(late_samples)
        if value is None:
            return
        self._ensure_rings()
        self._due_latency_last = value
        idx = self._due_idx
        self._due_ring[idx] = value
        idx += 1
        if idx == self.ring_size:
            idx = 0
        self._due_idx = idx
        if self._due_count < self.ring_size:
            self._due_count += 1
        if value > 0.0:
            self._due_events_late += 1

    def record_scheduler(self, *, inbox_due_rejected=0, dropped_events=0):
        """Record scheduler rejection/drop counters from the haptic mixer.

        The counters map onto the existing schema-1 ``inbox_due_rejected``
        and ``dropped_events`` fields.  Disabled telemetry returns immediately
        without allocating containers or reading a clock.
        """
        if not self.enabled:
            return
        if inbox_due_rejected:
            try:
                self._inbox_due_rejected += int(inbox_due_rejected)
            except (TypeError, ValueError, OverflowError):
                pass
        if dropped_events:
            try:
                self._dropped_events += int(dropped_events)
            except (TypeError, ValueError, OverflowError):
                pass

    def record_monitor(self, underrun_block=False, short_samples=0):
        """Record MonitorTap underrun/short-read counters."""
        if not self.enabled:
            return
        if underrun_block:
            self._monitor_underrun_blocks += 1
        if short_samples:
            try:
                short = int(short_samples)
            except (TypeError, ValueError, OverflowError):
                short = 0
            if short > 0:
                self._monitor_short_samples += short

    def record_iso_queue(self, queue_len, age_ms=None, available=True):
        """Record ISO output queue length and optional pop age in ms."""
        if not self.enabled:
            return
        try:
            self._iso_queue_len = max(0, int(queue_len))
        except (TypeError, ValueError, OverflowError):
            self._iso_queue_len = 0
        self._iso_queue_age_available = bool(available)
        if available and age_ms is not None:
            age = self._finite_float(age_ms)
            if age is not None:
                self._ensure_rings()
                idx = self._iso_age_idx
                self._iso_age_ring[idx] = age
                idx += 1
                if idx == self.ring_size:
                    idx = 0
                self._iso_age_idx = idx
                if self._iso_age_count < self.ring_size:
                    self._iso_age_count += 1

    def record_bt(self, pending_len, mode):
        """Record BT stream pending packet length and latest stream mode."""
        if not self.enabled:
            return
        try:
            pending = int(pending_len)
        except (TypeError, ValueError, OverflowError):
            pending = 0
        if pending > self._bt_pending_max:
            self._bt_pending_max = pending
        self._bt_stream_mode = '' if mode is None else str(mode)

    def record_drift(self, sample_pos, now=None):
        """Update the 60 s host sample-clock drift window.

        ``now`` is injectable in seconds; by default ``time.monotonic_ns``
        is converted to seconds.  Disabled telemetry never reads a clock.
        """
        if not self.enabled:
            return
        if now is None:
            now = _monotonic_seconds()
        self._update_drift(sample_pos, now)

    # ---------- snapshot --------------------------------------------------
    def snapshot(self):
        """Return a fresh, deep-copied schema-1 telemetry snapshot."""
        block_stats = self._ring_stats(
            self._block_process_ring, self._block_process_count,
            self._block_process_last)
        mixer_stats = self._ring_stats(
            self._mixer_ring, self._mixer_count, self._mixer_last)
        due_stats = self._ring_stats(
            self._due_ring, self._due_count, self._due_latency_last)

        iso_values = self._ring_values(
            self._iso_age_ring, self._iso_age_count)
        if iso_values:
            ordered = sorted(iso_values)
            iso_stats = {
                'p50': percentile(ordered, 0.50),
                'p95': percentile(ordered, 0.95),
                'max': ordered[-1],
            }
        else:
            iso_stats = {'p50': None, 'p95': None, 'max': None}

        return {
            'schema': TELEMETRY_SCHEMA_VERSION,
            'enabled': bool(self.enabled),
            'blocks': int(self._blocks),
            'sample_pos': int(self._sample_pos),
            'block_deadline_late': {
                'count': int(self._deadline_late_count),
                'max_ms': float(self._deadline_late_max_ms),
            },
            'block_process_ms': block_stats,
            'mixer_process_ms': mixer_stats,
            'write_ms': self._write_ms,
            'cue_drain_ms': self._cue_drain_ms,
            'due_events_late': int(self._due_events_late),
            'due_latency_samples': due_stats,
            'monitor_underrun_blocks': int(self._monitor_underrun_blocks),
            'monitor_short_samples': int(self._monitor_short_samples),
            'iso_queue_len': int(self._iso_queue_len),
            'iso_queue_age_ms': iso_stats,
            'iso_queue_age_available': bool(self._iso_queue_age_available),
            'bt_pending_max': int(self._bt_pending_max),
            'bt_stream_mode': str(self._bt_stream_mode),
            'host_sample_clock_ppm_60s': self._clock_ppm,
            'stale_blocks': int(self._stale_blocks),
            'dropped_events': int(self._dropped_events),
            'inbox_due_rejected': int(self._inbox_due_rejected),
        }


__all__ = [
    'TELEMETRY_SCHEMA_VERSION',
    'DEFAULT_RATE',
    'DEFAULT_RING_SIZE',
    'DEFAULT_WINDOW_SECONDS',
    'SNAPSHOT_FIELDS',
    'LatencyTelemetry',
    'default_snapshot',
    'p50_p95',
    'percentile',
]
