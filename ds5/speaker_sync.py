"""P1-08 speaker cue lane, haptic delay ring and offline sync model.

This module is a leaf implementation for Wave4 P1-08 (ADR-0014 section 5).
It deliberately does not modify ``SpeakerReservoir``/Opus or any existing
Engine path.

Public pieces:

* :class:`DelayRing` / :class:`HapticDelayRing`: bounded forward-only delay
  line with 5 ms pause fade-out and immediate clear operations.
* :class:`SpeakerCueLane`: bounded, thread-safe speaker cue mixer.  Control
  threads copy/validate cues into an on-demand bounded pool; the audio thread
  drains at most four commands per block under a short lock and renders from
  an immutable snapshot without holding the lock.
* :func:`speaker_timebase`: deterministic offline 48 kHz -> 45 kHz
  reservoir/Opus timebase model (``measured=False``).
* :func:`resolve_sync_plan` / :class:`SyncPlan`: frozen truth table for
  ``speaker_cue_enabled`` x ``speaker_sync_enabled`` x target/transport.
"""
from __future__ import annotations

import math
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass

import numpy as np

from . import btcodec

DELAY_RATE_HZ = 48000
MAX_DELAY_FRAMES = 9600          # 200 ms at 48 kHz
DEFAULT_DELAY_FADE_FRAMES = 240  # 5 ms at 48 kHz
MAX_CUE_FRAMES = 96000           # 2 s at 48 kHz
TOTAL_CUE_FRAMES = 480000        # 10 s at 48 kHz (~3.84 MB stereo f32)
DEFAULT_QUEUE_CAPACITY = 64
DEFAULT_FADE_FRAMES = 240
MAX_CUE_GAIN = 4.0
MAX_DRAIN_COMMANDS = 4
MAX_DELAY_MS = 200.0
MAX_OPUS_LOOKAHEAD_MS = 1000.0

SPEAKER_CUE_STATUS_FIELDS = (
    'cue_enabled',
    'sync_enabled',
    'sync_target',
    'sync_side',
    'sync_noop_no_cue',
    'queued',
    'playing',
    'total_frames',
    'cancelled_queued',
    'cancelled_playing',
    'late_cues',
    'delay_clamped',
)

_UNSET = object()
_VALID_TARGETS = ('none', 'haptic', 'speaker')
_VALID_RESOLVE_TARGETS = ('auto', 'speaker', 'haptic')
_VALID_TRANSPORTS = ('usb', 'bt')


class SpeakerSyncError(ValueError):
    """Stable error carrying a ``speaker_cue_*`` error code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _is_int(value) -> bool:
    return isinstance(value, (int, np.integer)) and not isinstance(
        value, (bool, np.bool_))


def _positive_int(value, name):
    if not _is_int(value):
        raise ValueError(f'{name} must be a positive integer')
    value = int(value)
    if value <= 0:
        raise ValueError(f'{name} must be a positive integer')
    return value


def _nonneg_int(value, name):
    if not _is_int(value):
        raise ValueError(f'{name} must be a non-negative integer')
    value = int(value)
    if value < 0:
        raise ValueError(f'{name} must be a non-negative integer')
    return value


def _round(value, digits=3):
    return round(float(value), digits)


def _free_pool_refcount():
    """Calibrate the getrefcount baseline for a tuple-pool entry.

    A caller-held output view/slice adds a reference to the pooled base
    array; comparing against this runtime baseline lets the audio thread
    reuse buffers only when no caller still holds them (no per-block NumPy
    allocation in steady state, while held outputs stay immutable).
    """
    entry = (np.zeros(1, dtype=np.float32),)

    def probe():
        item = entry[0]
        return sys.getrefcount(item)

    return probe()


_FREE_POOL_REFS = _free_pool_refcount()


# ---------------------------------------------------------------------------
# DelayRing
# ---------------------------------------------------------------------------

class DelayRing:
    """Bounded forward-only stereo delay line (float32 output).

    ``max_frames`` defaults to 9600 frames (200 ms at 48 kHz).  Delays larger
    than ``max_frames`` are clamped and counted in ``delay_clamped``; negative
    delays raise ``SpeakerSyncError('speaker_cue_invalid_delay')``.

    ``process`` supports arbitrary block lengths and continuous state across
    blocks (including changing delays).  ``enabled=False`` is a pure
    pass-through that leaves the ring state untouched.  ``pause()`` fades the
    delayed output to zero over ``fade_frames`` frames (5 ms by default) and
    then clears the ring; ``clear_now()``/``reset()`` clear immediately.
    """

    def __init__(self, max_frames=MAX_DELAY_FRAMES,
                 fade_frames=DEFAULT_DELAY_FADE_FRAMES):
        self._max_frames = _positive_int(max_frames, 'max_frames')
        self._fade_frames = _nonneg_int(fade_frames, 'fade_frames')
        self._buf_l = np.zeros(self._max_frames, dtype=np.float32)
        self._buf_r = np.zeros(self._max_frames, dtype=np.float32)
        self._write = 0
        self._depth = 0
        self._delay_clamped = 0
        self._last_delay_frames = 0
        self._paused = False
        self._pause_pos = 0
        if self._fade_frames > 0:
            steps = np.arange(
                1, self._fade_frames + 1, dtype=np.float64) / float(
                    self._fade_frames)
            self._fade_out_ramp = (1.0 - steps).astype(np.float32)
        else:
            self._fade_out_ramp = np.empty(0, dtype=np.float32)

    @property
    def max_frames(self):
        return self._max_frames

    @property
    def fade_frames(self):
        return self._fade_frames

    def _coerce_pair(self, left, right):
        la = np.asarray(left)
        ra = np.asarray(right)
        if la.ndim != 1 or ra.ndim != 1:
            raise SpeakerSyncError('speaker_cue_invalid_samples')
        if la.shape[0] != ra.shape[0]:
            raise SpeakerSyncError('speaker_cue_invalid_samples')
        if la.dtype.kind not in 'biuf' or ra.dtype.kind not in 'biuf':
            raise SpeakerSyncError('speaker_cue_invalid_dtype')
        lf = np.asarray(la, dtype=np.float32)
        rf = np.asarray(ra, dtype=np.float32)
        if not (np.isfinite(lf).all() and np.isfinite(rf).all()):
            raise SpeakerSyncError('speaker_cue_non_finite')
        return lf, rf

    def _write_history(self, chunk_l, chunk_r):
        k = int(chunk_l.shape[0])
        cap = self._max_frames
        if k == 0:
            return
        if k >= cap:
            self._buf_l[:] = chunk_l[-cap:]
            self._buf_r[:] = chunk_r[-cap:]
            self._write = 0
            self._depth = cap
            return
        first = min(k, cap - self._write)
        self._buf_l[self._write:self._write + first] = chunk_l[:first]
        self._buf_r[self._write:self._write + first] = chunk_r[:first]
        remaining = k - first
        if remaining:
            self._buf_l[:remaining] = chunk_l[first:first + remaining]
            self._buf_r[:remaining] = chunk_r[first:first + remaining]
        self._write = (self._write + k) % cap
        self._depth = min(cap, self._depth + k)

    def _read_history_into(self, out, offset, src_index, count):
        if count <= 0:
            return
        cap = self._max_frames
        start = (self._write - self._depth + src_index) % cap
        first = min(count, cap - start)
        out[offset:offset + first] = self._buf_l[start:start + first]
        if count - first:
            out[offset + first:offset + count] = self._buf_l[:count - first]

    def _read_history_into_r(self, out, offset, src_index, count):
        if count <= 0:
            return
        cap = self._max_frames
        start = (self._write - self._depth + src_index) % cap
        first = min(count, cap - start)
        out[offset:offset + first] = self._buf_r[start:start + first]
        if count - first:
            out[offset + first:offset + count] = self._buf_r[:count - first]

    def _delay_chunk(self, out_l, out_r, base, k, in_l, in_r, delay,
                     record):
        cap = self._max_frames
        if delay == 0:
            if in_l is not None:
                out_l[base:base + k] = in_l
                out_r[base:base + k] = in_r
            else:
                out_l[base:base + k] = 0.0
                out_r[base:base + k] = 0.0
            if record and in_l is not None:
                self._write_history(in_l, in_r)
            return

        depth = self._depth
        pad = delay - depth
        zeros = min(k, pad) if pad > 0 else 0
        if zeros:
            out_l[base:base + zeros] = 0.0
            out_r[base:base + zeros] = 0.0
        t = zeros
        if t < k:
            idx0 = max(0, depth - delay)
            rem = k - t
            hist_avail = depth - idx0
            take_hist = min(rem, hist_avail)
            if take_hist > 0:
                self._read_history_into(
                    out_l, base + t, idx0, take_hist)
                self._read_history_into_r(
                    out_r, base + t, idx0, take_hist)
            take_in = rem - take_hist
            if take_in > 0:
                if in_l is not None:
                    src = idx0 + take_hist - depth
                    out_l[base + t + take_hist:base + t + take_hist + take_in] = (
                        in_l[src:src + take_in])
                    out_r[base + t + take_hist:base + t + take_hist + take_in] = (
                        in_r[src:src + take_in])
                else:
                    out_l[base + t + take_hist:base + t + take_hist + take_in] = 0.0
                    out_r[base + t + take_hist:base + t + take_hist + take_in] = 0.0
        if record and in_l is not None:
            self._write_history(in_l, in_r)

    def _process_paused(self, delay, n):
        out_l = np.zeros(n, dtype=np.float32)
        out_r = np.zeros(n, dtype=np.float32)
        remaining = self._fade_frames - self._pause_pos
        active = min(n, remaining) if remaining > 0 else 0
        if active > 0:
            # The paused stream is zero input; advancing the read offset by
            # ``pause_pos`` is equivalent to shrinking the remaining delay.
            effective_delay = max(0, delay - self._pause_pos)
            self._delay_chunk(
                out_l, out_r, 0, active, None, None, effective_delay,
                record=False)
            weights = self._fade_out_ramp[
                self._pause_pos:self._pause_pos + active]
            np.multiply(
                out_l[:active], weights, out=out_l[:active])
            np.multiply(
                out_r[:active], weights, out=out_r[:active])
        self._pause_pos = min(self._fade_frames, self._pause_pos + n)
        if self._pause_pos >= self._fade_frames:
            self._depth = 0
            self._write = 0
            self._paused = False
            self._pause_pos = 0
        return out_l, out_r

    def process(self, left, right, delay_frames, *, enabled=True):
        """Process one stereo block through the delay line."""
        if not _is_int(delay_frames):
            raise SpeakerSyncError('speaker_cue_invalid_delay')
        delay = int(delay_frames)
        if delay < 0:
            raise SpeakerSyncError('speaker_cue_invalid_delay')

        if not enabled:
            return left, right

        lf, rf = self._coerce_pair(left, right)
        n = int(lf.shape[0])
        if delay > self._max_frames:
            delay = self._max_frames
            self._delay_clamped += 1
        self._last_delay_frames = delay
        if n == 0:
            return np.empty(0, dtype=np.float32), np.empty(
                0, dtype=np.float32)

        if self._paused:
            return self._process_paused(delay, n)

        out_l = np.empty(n, dtype=np.float32)
        out_r = np.empty(n, dtype=np.float32)
        base = 0
        chunk_cap = self._max_frames
        while base < n:
            k = min(chunk_cap, n - base)
            in_l = lf[base:base + k]
            in_r = rf[base:base + k]
            self._delay_chunk(
                out_l, out_r, base, k, in_l, in_r, delay, record=True)
            base += k
        return out_l, out_r

    def pause(self):
        """Start a 5 ms fade-out of the delayed tail, then clear the ring."""
        if not self._paused:
            self._paused = True
            self._pause_pos = 0

    def clear_now(self):
        """Immediately clear the ring and any pause state."""
        self._write = 0
        self._depth = 0
        self._paused = False
        self._pause_pos = 0
        self._last_delay_frames = 0

    def reset(self):
        """Immediately clear ring state and the clamp counter."""
        self.clear_now()
        self._delay_clamped = 0

    def status(self):
        return {
            'max_frames': self._max_frames,
            'fade_frames': self._fade_frames,
            'delay_frames': self._last_delay_frames,
            'delay_clamped': int(self._delay_clamped),
            'depth': int(self._depth),
            'active': bool(self._depth > 0 or self._paused),
            'paused': bool(self._paused),
        }


class HapticDelayRing(DelayRing):
    """Thin :class:`DelayRing` alias used at the end of HapticOutputStage."""

    pass


# ---------------------------------------------------------------------------
# SpeakerCueLane
# ---------------------------------------------------------------------------

class _Cue:
    __slots__ = (
        'token', 'left', 'right', 'n', 'start_sample', 'delay_frames',
        'resolved_start', 'state', 'pos', 'cancel_pending',
        'cancel_requested', 'cancel_fade_pos',
    )

    def __init__(self, token, left, right, start_sample, delay_frames):
        self.token = token
        self.left = left
        self.right = right
        self.n = int(left.shape[0])
        self.start_sample = start_sample
        self.delay_frames = delay_frames
        self.resolved_start = None
        self.state = 'staged'
        self.pos = 0
        self.cancel_pending = False
        self.cancel_requested = False
        self.cancel_fade_pos = 0


class PreparedCue:
    """Validated, copied cue samples ready for an atomic lane commit.

    Built by :meth:`SpeakerCueLane.prepare_enqueue` outside any lane/engine
    lock so validation, dtype conversion, finite checks and gain scaling
    never block the audio thread.  :meth:`SpeakerCueLane.enqueue_prepared`
    performs only bounded capacity bookkeeping under the lane lock.
    """

    __slots__ = ('left', 'right', 'start_sample', 'delay_frames', 'frames')

    def __init__(self, left, right, start_sample, delay_frames):
        self.left = left
        self.right = right
        self.start_sample = start_sample
        self.delay_frames = delay_frames
        self.frames = int(left.shape[0])


def _validate_target(value, code='speaker_cue_invalid_target'):
    if not isinstance(value, str) or value not in _VALID_TARGETS:
        raise SpeakerSyncError(code)
    return value


def _validate_side(value, code='speaker_cue_invalid_side'):
    if not isinstance(value, str) or value not in _VALID_TARGETS:
        raise SpeakerSyncError(code)
    return value


class SpeakerCueLane:
    """Bounded additive speaker cue lane for Engine ``_write_audio`` ch0/1.

    Control-thread methods validate/copy samples into the bounded pool and
    stage commands in a bounded queue.  The audio thread's ``render_at``
    drains at most four commands under a short lock, renders outside the lock
    from immutable snapshot entries, and re-checks ``generation`` before
    committing state so ``clear_now()`` racing with a render discards stale
    output instead of writing it into the cleared lane.
    """

    def __init__(self, sample_rate=DELAY_RATE_HZ,
                 max_cue_frames=MAX_CUE_FRAMES,
                 total_frames=TOTAL_CUE_FRAMES,
                 queue_capacity=DEFAULT_QUEUE_CAPACITY,
                 fade_frames=DEFAULT_FADE_FRAMES,
                 cue_enabled=False,
                 sync_enabled=False,
                 sync_target='none',
                 sync_side='none',
                 sync_noop_no_cue=False,
                 delay_clamped=False):
        self._sample_rate = _positive_int(sample_rate, 'sample_rate')
        self._max_cue_frames = _positive_int(
            max_cue_frames, 'max_cue_frames')
        self._total_frames_capacity = _positive_int(
            total_frames, 'total_frames')
        self._queue_capacity = _positive_int(
            queue_capacity, 'queue_capacity')
        self._fade_frames = _nonneg_int(fade_frames, 'fade_frames')
        self._cue_enabled = bool(cue_enabled)
        self._sync_enabled = bool(sync_enabled)
        self._sync_target = _validate_target(sync_target)
        self._sync_side = _validate_side(sync_side)
        self._sync_noop_no_cue = bool(sync_noop_no_cue)
        self._delay_clamped = bool(delay_clamped)

        self._lock = threading.Lock()
        self._cues = {}
        self._pending_commands = deque()
        self._next_token = 1
        self._queued_count = 0
        self._playing_count = 0
        self._total_frames_count = 0
        self._cancelled_queued = 0
        self._cancelled_playing = 0
        self._late_cues = 0
        self._generation = 0
        self._last_drain_ns = 0

        self._paused = False
        self._pause_fade_pos = 0
        self._pause_cleared = False
        self._fade_in_pos = self._fade_frames

        if self._fade_frames > 0:
            steps = np.arange(
                1, self._fade_frames + 1, dtype=np.float64) / float(
                    self._fade_frames)
            self._fade_out_ramp = (1.0 - steps).astype(np.float32)
            self._fade_in_ramp = steps.astype(np.float32)
        else:
            self._fade_out_ramp = np.empty(0, dtype=np.float32)
            self._fade_in_ramp = np.empty(0, dtype=np.float32)

        # Preallocated, bounded scratch/output buffers.  Output arrays are
        # views into reusable pool entries; an entry is only reused when no
        # caller still holds a reference to either base array.
        initial_cap = 1024
        self._output_pool = [
            (np.zeros(initial_cap, dtype=np.float32),
             np.zeros(initial_cap, dtype=np.float32))]
        self._scratch_l = np.zeros(initial_cap, dtype=np.float32)
        self._scratch_r = np.zeros(initial_cap, dtype=np.float32)

    # -- read-only properties -------------------------------------------
    @property
    def sample_rate(self):
        return self._sample_rate

    @property
    def max_cue_frames(self):
        return self._max_cue_frames

    @property
    def total_frames_capacity(self):
        return self._total_frames_capacity

    @property
    def queue_capacity(self):
        return self._queue_capacity

    @property
    def fade_frames(self):
        return self._fade_frames

    @property
    def cue_enabled(self):
        with self._lock:
            return self._cue_enabled

    @property
    def last_drain_ns(self):
        """Read-only duration of the last render_at command drain phase."""
        return int(self._last_drain_ns)

    # -- buffers --------------------------------------------------------
    def _acquire_output_buffers(self, n):
        for entry in self._output_pool:
            base_l, base_r = entry
            # Any caller-held view or slice adds a reference to the pooled
            # base array beyond the calibrated free-pool baseline.
            if (base_l.shape[0] >= n
                    and sys.getrefcount(base_l) <= _FREE_POOL_REFS
                    and sys.getrefcount(base_r) <= _FREE_POOL_REFS):
                return base_l, base_r
            del base_l, base_r
        cap = max(n, 1024)
        base_l = np.zeros(cap, dtype=np.float32)
        base_r = np.zeros(cap, dtype=np.float32)
        self._output_pool.append((base_l, base_r))
        return base_l, base_r

    def _acquire_scratch(self, n):
        if self._scratch_l.shape[0] < n:
            cap = max(n, self._scratch_l.shape[0] * 2)
            self._scratch_l = np.zeros(cap, dtype=np.float32)
            self._scratch_r = np.zeros(cap, dtype=np.float32)
        return self._scratch_l, self._scratch_r

    def _zero_outputs(self, n):
        base_l, base_r = self._acquire_output_buffers(n)
        base_l[:n].fill(0.0)
        base_r[:n].fill(0.0)
        return base_l[:n], base_r[:n]

    # -- validation -----------------------------------------------------
    def _coerce_channel(self, values, name):
        arr = np.asarray(values)
        if arr.ndim != 1:
            raise SpeakerSyncError('speaker_cue_invalid_samples')
        if arr.dtype == np.dtype(np.int16):
            f32 = (
                arr.astype(np.float32)
                / np.float32(32768.0)
            )
            return np.array(f32, dtype=np.float32, copy=True)
        if arr.dtype in (np.dtype(np.float32), np.dtype(np.float64)):
            if not np.isfinite(arr).all():
                raise SpeakerSyncError('speaker_cue_non_finite')
            with np.errstate(over='ignore', invalid='ignore'):
                f32 = np.array(arr, dtype=np.float32, copy=True)
            if not np.isfinite(f32).all():
                raise SpeakerSyncError('speaker_cue_non_finite')
            return f32
        raise SpeakerSyncError('speaker_cue_invalid_dtype')

    @staticmethod
    def _validate_gain(gain):
        if isinstance(gain, (bool, np.bool_)):
            raise SpeakerSyncError('speaker_cue_invalid_gain')
        try:
            value = float(gain)
        except (TypeError, ValueError, OverflowError):
            raise SpeakerSyncError('speaker_cue_invalid_gain') from None
        if not math.isfinite(value) or value < 0.0 or value > MAX_CUE_GAIN:
            raise SpeakerSyncError('speaker_cue_invalid_gain')
        return value

    @staticmethod
    def _validate_start_sample(start_sample):
        if start_sample is None:
            return None
        if not _is_int(start_sample):
            raise SpeakerSyncError('speaker_cue_invalid_start')
        value = int(start_sample)
        if value < 0:
            raise SpeakerSyncError('speaker_cue_invalid_start')
        return value

    @staticmethod
    def _validate_delay_frames(delay_frames):
        if not _is_int(delay_frames):
            raise SpeakerSyncError('speaker_cue_invalid_delay')
        value = int(delay_frames)
        if value < 0 or value > MAX_DELAY_FRAMES:
            raise SpeakerSyncError('speaker_cue_invalid_delay')
        return value

    # -- control plane --------------------------------------------------
    def prepare_enqueue(self, left, right, *, start_sample=None, gain=1.0,
                        delay_frames=0):
        """Validate/copy/scale a cue without taking the lane lock.

        Returns a :class:`PreparedCue` for :meth:`enqueue_prepared`.  The
        caller may perform this preparation outside engine/lane locks; only
        the bounded commit touches lane state.
        """
        gain_value = self._validate_gain(gain)
        start_value = self._validate_start_sample(start_sample)
        delay_value = self._validate_delay_frames(delay_frames)

        lf = self._coerce_channel(left, 'left')
        rf = self._coerce_channel(right, 'right')
        if lf.shape[0] != rf.shape[0]:
            raise SpeakerSyncError('speaker_cue_invalid_samples')
        n = int(lf.shape[0])
        if n <= 0:
            raise SpeakerSyncError('speaker_cue_invalid_samples')
        if n > self._max_cue_frames:
            raise SpeakerSyncError('speaker_cue_too_long')

        if gain_value != 1.0:
            gain32 = np.float32(gain_value)
            with np.errstate(over='ignore', invalid='ignore'):
                np.multiply(lf, gain32, out=lf)
                np.multiply(rf, gain32, out=rf)
            if not (np.isfinite(lf).all() and np.isfinite(rf).all()):
                raise SpeakerSyncError('speaker_cue_non_finite')

        return PreparedCue(lf, rf, start_value, delay_value)

    def enqueue_prepared(self, prepared):
        """Atomically commit a :class:`PreparedCue`; returns a new token."""
        if not isinstance(prepared, PreparedCue):
            raise TypeError('prepared must be a PreparedCue')
        n = prepared.frames
        with self._lock:
            if self._total_frames_count + n > self._total_frames_capacity:
                raise SpeakerSyncError('speaker_cue_memory_full')
            if len(self._pending_commands) >= self._queue_capacity:
                raise SpeakerSyncError('speaker_cue_queue_full')
            token = self._next_token
            self._next_token += 1
            cue = _Cue(token, prepared.left, prepared.right,
                       prepared.start_sample, prepared.delay_frames)
            self._cues[token] = cue
            self._queued_count += 1
            self._total_frames_count += n
            self._pending_commands.append(('enqueue', cue))
            return token

    def enqueue(self, left, right, *, start_sample=None, gain=1.0,
                delay_frames=0):
        """Copy/validate a cue and stage it; returns a never-reused token."""
        return self.enqueue_prepared(
            self.prepare_enqueue(
                left, right, start_sample=start_sample, gain=gain,
                delay_frames=delay_frames))

    def cancel(self, token):
        """Non-blocking cancel request; queued/playing semantics per ADR."""
        if not _is_int(token):
            return False
        token = int(token)
        with self._lock:
            cue = self._cues.get(token)
            if cue is None:
                return False
            if cue.cancel_pending or cue.cancel_requested:
                return False
            if len(self._pending_commands) >= self._queue_capacity:
                raise SpeakerSyncError('speaker_cue_queue_full')
            cue.cancel_pending = True
            self._pending_commands.append(('cancel', token))
            return True

    def clear_now(self):
        """Immediately clear cues/commands and bump generation."""
        with self._lock:
            self._clear_locked(reset_counters=False)

    def reset(self):
        """Clear state immediately, reset cumulative counters; keep tokens."""
        with self._lock:
            self._clear_locked(reset_counters=True)

    def _clear_locked(self, reset_counters):
        self._generation += 1
        self._last_drain_ns = 0
        for cue in self._cues.values():
            cue.state = 'removed'
        self._cues.clear()
        self._pending_commands.clear()
        self._queued_count = 0
        self._playing_count = 0
        self._total_frames_count = 0
        self._paused = False
        self._pause_fade_pos = 0
        self._pause_cleared = False
        self._fade_in_pos = self._fade_frames
        if reset_counters:
            self._cancelled_queued = 0
            self._cancelled_playing = 0
            self._late_cues = 0

    def _pause_clear_locked(self):
        if not self._paused:
            self._paused = True
            self._pause_fade_pos = 0
            self._pause_cleared = False

    def _resume_locked(self):
        self._paused = False
        self._pause_fade_pos = 0
        self._pause_cleared = False
        self._fade_in_pos = 0 if self._fade_frames > 0 else self._fade_frames

    def pause_clear(self):
        """Fade out over 5 ms on subsequent renders, then clear queue/state."""
        with self._lock:
            self._pause_clear_locked()

    def set_enabled(self, enabled):
        """Enable/disable the lane (disable starts fade-out clear)."""
        enabled = bool(enabled)
        with self._lock:
            if enabled:
                self._cue_enabled = True
                if self._paused:
                    self._resume_locked()
            else:
                was_enabled = self._cue_enabled
                self._cue_enabled = False
                if was_enabled:
                    self._pause_clear_locked()

    def configure(self, *, cue_enabled=_UNSET, sync_enabled=_UNSET,
                  sync_target=_UNSET, sync_side=_UNSET,
                  sync_noop_no_cue=_UNSET, delay_clamped=_UNSET):
        """Update status/configuration fields without touching counters."""
        updates = {}
        if cue_enabled is not _UNSET:
            updates['cue_enabled'] = bool(cue_enabled)
        if sync_enabled is not _UNSET:
            updates['sync_enabled'] = bool(sync_enabled)
        if sync_target is not _UNSET:
            updates['sync_target'] = _validate_target(sync_target)
        if sync_side is not _UNSET:
            updates['sync_side'] = _validate_side(sync_side)
        if sync_noop_no_cue is not _UNSET:
            updates['sync_noop_no_cue'] = bool(sync_noop_no_cue)
        if delay_clamped is not _UNSET:
            updates['delay_clamped'] = bool(delay_clamped)

        with self._lock:
            if 'cue_enabled' in updates:
                new_value = updates['cue_enabled']
                was_enabled = self._cue_enabled
                self._cue_enabled = new_value
                if new_value:
                    if self._paused:
                        self._resume_locked()
                elif was_enabled:
                    self._pause_clear_locked()
            if 'sync_enabled' in updates:
                self._sync_enabled = updates['sync_enabled']
            if 'sync_target' in updates:
                self._sync_target = updates['sync_target']
            if 'sync_side' in updates:
                self._sync_side = updates['sync_side']
            if 'sync_noop_no_cue' in updates:
                self._sync_noop_no_cue = updates['sync_noop_no_cue']
            if 'delay_clamped' in updates:
                self._delay_clamped = updates['delay_clamped']

    def status(self):
        """Return the fixed 12-field status snapshot."""
        with self._lock:
            return {
                'cue_enabled': bool(self._cue_enabled),
                'sync_enabled': bool(self._sync_enabled),
                'sync_target': self._sync_target,
                'sync_side': self._sync_side,
                'sync_noop_no_cue': bool(self._sync_noop_no_cue),
                'queued': int(self._queued_count),
                'playing': int(self._playing_count),
                'total_frames': int(self._total_frames_count),
                'cancelled_queued': int(self._cancelled_queued),
                'cancelled_playing': int(self._cancelled_playing),
                'late_cues': int(self._late_cues),
                'delay_clamped': bool(self._delay_clamped),
            }

    def has_work(self):
        """Return True while queued or playing cue work remains.

        Read-only helper for Engine's Bluetooth cue-wake gating; it takes
        the lane's short state lock and does not change the fixed 12-field
        status schema.
        """
        with self._lock:
            return bool(self._queued_count > 0 or self._playing_count > 0)

    # -- audio thread helpers ------------------------------------------
    def _remove_cue_locked(self, cue):
        if self._cues.pop(cue.token, None) is None:
            return
        if cue.state in ('staged', 'queued'):
            self._queued_count = max(0, self._queued_count - 1)
        elif cue.state == 'playing':
            self._playing_count = max(0, self._playing_count - 1)
        self._total_frames_count = max(
            0, self._total_frames_count - cue.n)
        cue.state = 'removed'

    def _drain_commands_locked(self, start_sample, n):
        processed = 0
        while self._pending_commands and processed < MAX_DRAIN_COMMANDS:
            kind, payload = self._pending_commands.popleft()
            processed += 1
            if kind == 'enqueue':
                cue = payload
                if self._cues.get(cue.token) is not cue:
                    continue
                if cue.state != 'staged':
                    continue
                if cue.start_sample is None:
                    resolved = start_sample + cue.delay_frames
                else:
                    resolved = cue.start_sample + cue.delay_frames
                if resolved < start_sample:
                    self._late_cues += 1
                    self._remove_cue_locked(cue)
                else:
                    cue.resolved_start = resolved
                    cue.state = 'queued'
            elif kind == 'cancel':
                cue = self._cues.get(payload)
                if cue is None:
                    continue
                cue.cancel_pending = False
                if cue.state in ('staged', 'queued'):
                    self._remove_cue_locked(cue)
                    self._cancelled_queued += 1
                elif cue.state == 'playing':
                    if not cue.cancel_requested:
                        if self._fade_frames == 0:
                            self._remove_cue_locked(cue)
                            self._cancelled_playing += 1
                        else:
                            cue.cancel_requested = True
                            cue.cancel_fade_pos = 0

    def _drop_late_locked(self, start_sample):
        if not self._cues:
            return
        for cue in list(self._cues.values()):
            if (cue.state == 'queued'
                    and cue.resolved_start is not None
                    and cue.resolved_start < start_sample):
                self._late_cues += 1
                self._remove_cue_locked(cue)

    def _snapshot_active_locked(self, start_sample, n):
        entries = []
        block_end = start_sample + n
        for cue in self._cues.values():
            if cue.state == 'queued':
                start = cue.resolved_start
                if start is None or start >= block_end:
                    continue
                if start < start_sample:
                    continue
                offset = int(start - start_sample)
                pos = 0
                count = min(n - offset, cue.n)
                start_flag = True
            elif cue.state == 'playing':
                offset = 0
                pos = cue.pos
                count = min(n, cue.n - cue.pos)
                start_flag = False
                if count <= 0:
                    continue
            else:
                continue
            cancel_flag = bool(cue.cancel_requested)
            cancel_pos = cue.cancel_fade_pos if cancel_flag else 0
            if cancel_flag:
                remaining = self._fade_frames - cancel_pos
                if remaining <= 0:
                    continue
                if count > remaining:
                    count = remaining
            if count <= 0:
                continue
            entries.append((
                cue, offset, pos, count, start_flag, cancel_flag,
                cancel_pos))
        return entries

    def _snapshot_paused_locked(self, active_frames):
        entries = []
        if active_frames <= 0:
            return entries
        for cue in self._cues.values():
            if cue.state != 'playing':
                continue
            pos = cue.pos
            count = min(active_frames, cue.n - pos)
            if count <= 0:
                continue
            cancel_flag = bool(cue.cancel_requested)
            cancel_pos = cue.cancel_fade_pos if cancel_flag else 0
            if cancel_flag:
                remaining = self._fade_frames - cancel_pos
                if remaining <= 0:
                    continue
                if count > remaining:
                    count = remaining
            entries.append((
                cue, 0, pos, count, False, cancel_flag, cancel_pos))
        return entries

    def _mix_entries_into(self, out_l, out_r, entries, n,
                          fade_in_pos=None):
        if entries:
            need_tmp = any(entry[5] for entry in entries)
            if need_tmp:
                tmp_l, tmp_r = self._acquire_scratch(n)
            for (cue, offset, pos, count, _start_flag,
                 cancel_flag, cancel_pos) in entries:
                if cancel_flag:
                    weights = self._fade_out_ramp[
                        cancel_pos:cancel_pos + count]
                    np.multiply(
                        cue.left[pos:pos + count], weights,
                        out=tmp_l[:count])
                    out_l[offset:offset + count] += tmp_l[:count]
                    np.multiply(
                        cue.right[pos:pos + count], weights,
                        out=tmp_r[:count])
                    out_r[offset:offset + count] += tmp_r[:count]
                else:
                    out_l[offset:offset + count] += cue.left[pos:pos + count]
                    out_r[offset:offset + count] += cue.right[pos:pos + count]
        if fade_in_pos is not None and fade_in_pos < self._fade_frames:
            apply = min(n, self._fade_frames - fade_in_pos)
            if apply > 0:
                weights = self._fade_in_ramp[
                    fade_in_pos:fade_in_pos + apply]
                np.multiply(
                    out_l[:apply], weights, out=out_l[:apply])
                np.multiply(
                    out_r[:apply], weights, out=out_r[:apply])

    def _render_mix(self, entries, n, fade_in_pos):
        base_l, base_r = self._acquire_output_buffers(n)
        base_l[:n].fill(0.0)
        base_r[:n].fill(0.0)
        self._mix_entries_into(
            base_l, base_r, entries, n, fade_in_pos=fade_in_pos)
        return base_l[:n], base_r[:n]

    def _render_paused_mix(self, entries, n, active_frames, pause_pos):
        base_l, base_r = self._acquire_output_buffers(n)
        base_l[:n].fill(0.0)
        base_r[:n].fill(0.0)
        if active_frames > 0:
            self._mix_entries_into(
                base_l, base_r, entries, active_frames, fade_in_pos=None)
            weights = self._fade_out_ramp[
                pause_pos:pause_pos + active_frames]
            np.multiply(
                base_l[:active_frames], weights,
                out=base_l[:active_frames])
            np.multiply(
                base_r[:active_frames], weights,
                out=base_r[:active_frames])
        return base_l[:n], base_r[:n]

    def _commit_normal_locked(self, entries, n, gen):
        if self._generation != gen:
            return False
        for (cue, offset, pos, count, start_flag, cancel_flag,
             cancel_pos) in entries:
            if cue.state == 'removed':
                continue
            if start_flag:
                if cue.state != 'queued':
                    continue
                self._queued_count = max(0, self._queued_count - 1)
                if count >= cue.n:
                    self._total_frames_count = max(
                        0, self._total_frames_count - cue.n)
                    cue.state = 'removed'
                    self._cues.pop(cue.token, None)
                    continue
                cue.state = 'playing'
                cue.pos = count
                cue.cancel_fade_pos = 0
                self._playing_count += 1
                continue
            if cue.state != 'playing':
                continue
            cue.pos += count
            if cancel_flag or cue.cancel_requested:
                cue.cancel_fade_pos += count
            finished = cue.pos >= cue.n
            if cue.cancel_requested and (
                    cue.cancel_fade_pos >= self._fade_frames):
                finished = True
            if finished:
                was_canceled = cue.cancel_requested
                self._playing_count = max(0, self._playing_count - 1)
                self._total_frames_count = max(
                    0, self._total_frames_count - cue.n)
                cue.state = 'removed'
                self._cues.pop(cue.token, None)
                if was_canceled:
                    self._cancelled_playing += 1
        if self._fade_in_pos < self._fade_frames:
            self._fade_in_pos = min(
                self._fade_frames, self._fade_in_pos + n)
        return True

    def _clear_paused_locked(self):
        for cue in self._cues.values():
            cue.state = 'removed'
        self._cues.clear()
        self._pending_commands.clear()
        self._queued_count = 0
        self._playing_count = 0
        self._total_frames_count = 0
        self._pause_fade_pos = self._fade_frames
        self._pause_cleared = True
        self._generation += 1

    def _commit_paused_locked(self, entries, n, pause_pos, gen):
        if self._generation != gen:
            return False
        if pause_pos + n >= self._fade_frames:
            self._clear_paused_locked()
            return True
        self._pause_fade_pos = pause_pos + n
        for (cue, _offset, _pos, count, _start_flag, cancel_flag,
             _cancel_pos) in entries:
            if cue.state != 'playing':
                continue
            cue.pos += count
            if cancel_flag or cue.cancel_requested:
                cue.cancel_fade_pos += count
            finished = cue.pos >= cue.n
            if cue.cancel_requested and (
                    cue.cancel_fade_pos >= self._fade_frames):
                finished = True
            if finished:
                was_canceled = cue.cancel_requested
                self._playing_count = max(0, self._playing_count - 1)
                self._total_frames_count = max(
                    0, self._total_frames_count - cue.n)
                cue.state = 'removed'
                self._cues.pop(cue.token, None)
                if was_canceled:
                    self._cancelled_playing += 1
        return True

    def render_at(self, start_sample, n):
        """Render one block of the lane's own cue mix (float32 stereo)."""
        if not _is_int(start_sample):
            raise SpeakerSyncError('speaker_cue_invalid_render')
        if not _is_int(n) or int(n) <= 0:
            raise SpeakerSyncError('speaker_cue_invalid_render')
        start_sample = int(start_sample)
        n = int(n)

        paused_mode = False
        paused_done = False
        disabled = False
        entries = []
        gen = 0
        fade_in_pos = 0
        pause_pos = 0
        active_frames = 0

        with self._lock:
            self._last_drain_ns = 0
            if self._paused:
                paused_mode = True
                gen = self._generation
                if self._pause_cleared:
                    paused_done = True
                else:
                    pause_pos = self._pause_fade_pos
                    remaining = self._fade_frames - pause_pos
                    if remaining <= 0:
                        self._clear_paused_locked()
                        paused_done = True
                        gen = self._generation
                    else:
                        active_frames = min(n, remaining)
                        entries = self._snapshot_paused_locked(
                            active_frames)
            elif not self._cue_enabled:
                disabled = True
            else:
                gen = self._generation
                drain_start_ns = (
                    time.perf_counter_ns()
                    if self._pending_commands else None)
                self._drain_commands_locked(start_sample, n)
                if drain_start_ns is not None:
                    drain_ns = time.perf_counter_ns() - drain_start_ns
                    self._last_drain_ns = max(1, int(drain_ns))
                else:
                    self._last_drain_ns = 0
                self._drop_late_locked(start_sample)
                entries = self._snapshot_active_locked(start_sample, n)
                fade_in_pos = self._fade_in_pos

        if disabled:
            return self._zero_outputs(n)
        if paused_mode and paused_done:
            return self._zero_outputs(n)
        if paused_mode:
            out_l, out_r = self._render_paused_mix(
                entries, n, active_frames, pause_pos)
            with self._lock:
                if self._generation != gen:
                    out_l.fill(0.0)
                    out_r.fill(0.0)
                    return out_l, out_r
                self._commit_paused_locked(entries, n, pause_pos, gen)
            return out_l, out_r

        out_l, out_r = self._render_mix(entries, n, fade_in_pos)
        with self._lock:
            if self._generation != gen:
                out_l.fill(0.0)
                out_r.fill(0.0)
                return out_l, out_r
            self._commit_normal_locked(entries, n, gen)
        return out_l, out_r


# ---------------------------------------------------------------------------
# Offline timebase model
# ---------------------------------------------------------------------------

def _bt_packet_period_ms():
    return (
        float(btcodec.OPUS_FRAME_SAMPLES)
        / float(btcodec.RESERVOIR_RATE)
        * 1000.0
    )


def _validate_opus_lookahead_ms(value):
    """Validate an optional modeled Opus lookahead in milliseconds.

    The value must be finite and within ``0..MAX_OPUS_LOOKAHEAD_MS``.  The
    upper bound prevents huge finite inputs from overflowing frame/history
    arithmetic or producing absurd timing values.  All failures surface as
    the stable ``speaker_sync_invalid_lookahead`` error code.
    """
    if value is None:
        return None
    if isinstance(value, (bool, np.bool_)):
        raise SpeakerSyncError('speaker_sync_invalid_lookahead')
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise SpeakerSyncError('speaker_sync_invalid_lookahead') from None
    if (not math.isfinite(number)
            or number < 0.0
            or number > MAX_OPUS_LOOKAHEAD_MS):
        raise SpeakerSyncError('speaker_sync_invalid_lookahead')
    return number


def _query_libopus_lookahead():
    """Query OpusEncoder.get_lookahead() without changing codec state."""
    encoder = None
    try:
        encoder = btcodec.OpusEncoder()
        samples = int(encoder.get_lookahead())
        return samples, None
    except Exception as exc:  # pragma: no cover - depends on host libopus
        return None, f'libopus lookahead query failed: {exc}'
    finally:
        if encoder is not None:
            try:
                encoder.close()
            except Exception:
                pass


def speaker_timebase(*, downsampler='quality', opus_lookahead_ms=None,
                     libopus_available=False):
    """Deterministic offline speaker timebase model (measured=False).

    Uses the actual ``ds5/btcodec.py`` constants: 48 kHz input, 45 kHz
    reservoir, 480-frame @ 45 kHz packets (10.667 ms cadence, 93.75
    packets/s) encoded with a nominal 48 kHz / 480-sample (10 ms) Opus frame.
    The quality haptics FIR group delay is 5.323 ms; the legacy resampler
    delay remains unknown (None).  Nothing here is a hardware measurement.
    """
    warnings = []
    if downsampler not in ('legacy', 'quality'):
        warnings.append(
            f'unknown downsampler {downsampler!r}; treated as legacy')
        normalized_downsampler = 'legacy'
    else:
        normalized_downsampler = downsampler
    if normalized_downsampler == 'legacy':
        warnings.append(
            'legacy 48k->45k resampler group delay unknown/pending '
            '(legacy_resampler_delay_ms=None)')

    lookahead_ms = None
    lookahead_samples = None
    if opus_lookahead_ms is not None:
        value = _validate_opus_lookahead_ms(opus_lookahead_ms)
        lookahead_ms = value
        try:
            lookahead_samples = int(round(value * 48.0))
        except (OverflowError, ValueError):
            raise SpeakerSyncError(
                'speaker_sync_invalid_lookahead') from None
        if not libopus_available:
            warnings.append(
                'libopus unavailable; using caller-provided '
                'opus_lookahead_ms (get_lookahead is modeled)')
    elif libopus_available:
        samples, error = _query_libopus_lookahead()
        if error is not None:
            warnings.append(error)
        elif samples is not None:
            lookahead_samples = samples
            lookahead_ms = samples / 48.0
    else:
        warnings.append(
            'libopus unavailable: Opus get_lookahead unknown (None); '
            'speaker path timing incomplete')

    period_ms = _bt_packet_period_ms()
    nominal_ms = (
        float(btcodec.OPUS_FRAME_SAMPLES) / float(btcodec.OPUS_RATE)
        * 1000.0)
    packet_rate_hz = (
        float(btcodec.RESERVOIR_RATE)
        / float(btcodec.OPUS_FRAME_SAMPLES))
    nominal_packet_rate_hz = (
        float(btcodec.OPUS_RATE) / float(btcodec.OPUS_FRAME_SAMPLES))
    input_frames_per_packet = (
        float(btcodec.OPUS_FRAME_SAMPLES) * float(btcodec.INPUT_RATE)
        / float(btcodec.RESERVOIR_RATE))
    first_packet_delay_ms = _round(
        period_ms + (lookahead_ms or 0.0), 3)

    return {
        'schema': 1,
        'measured': False,
        'pending_hardware': True,
        'downsampler': normalized_downsampler,
        'input_rate_hz': int(btcodec.INPUT_RATE),
        'reservoir_rate_hz': int(btcodec.RESERVOIR_RATE),
        'opus_rate_hz': int(btcodec.OPUS_RATE),
        'opus_frame_samples': int(btcodec.OPUS_FRAME_SAMPLES),
        'reservoir_frame_samples': int(btcodec.HAPTIC_BLOCK_SAMPLES_45K),
        'opus_packet_rate_hz': round(packet_rate_hz, 6),
        'opus_nominal_packet_rate_hz': round(nominal_packet_rate_hz, 6),
        'opus_nominal_frame_ms': _round(nominal_ms, 3),
        'bt_packet_interval_ms': _round(period_ms, 3),
        'bt_packet_interval_exact_ms': period_ms,
        'reservoir_fill_ms': _round(period_ms, 3),
        'frame_period_delta_ms': _round(period_ms - nominal_ms, 3),
        'input_frames_per_packet': round(input_frames_per_packet, 6),
        'quality_group_delay_samples': float(
            btcodec.QUALITY_HAPTIC_GROUP_DELAY_SAMPLES),
        'quality_group_delay_ms': float(
            btcodec.QUALITY_HAPTIC_GROUP_DELAY_MS),
        'legacy_resampler_delay_ms': None,
        'opus_lookahead_ms': lookahead_ms,
        'get_lookahead': lookahead_samples,
        'first_packet_delay_ms': first_packet_delay_ms,
        'libopus_available': bool(libopus_available),
        'warnings': warnings,
    }


# ---------------------------------------------------------------------------
# Sync plan resolution
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SyncPlan:
    sync_target: str
    sync_side: str
    sync_noop_no_cue: bool
    haptic_delay_frames: int
    speaker_delay_frames: int
    delay_clamped: bool
    warnings: list

    def as_dict(self):
        return {
            'sync_target': self.sync_target,
            'sync_side': self.sync_side,
            'sync_noop_no_cue': self.sync_noop_no_cue,
            'haptic_delay_frames': self.haptic_delay_frames,
            'speaker_delay_frames': self.speaker_delay_frames,
            'delay_clamped': self.delay_clamped,
            'warnings': list(self.warnings),
        }


def _delay_ms_to_frames(ms):
    return int(round(float(ms) * 48.0))


def _resolve_delay_value(delay_ms, auto_diff_ms):
    """Return ``(clamped_ms, delay_clamped)`` for manual or auto delay."""
    if delay_ms > 0.0:
        value = delay_ms
        was_clamped = False
    else:
        value = auto_diff_ms
        was_clamped = False
    if value > MAX_DELAY_MS:
        value = MAX_DELAY_MS
        was_clamped = True
    return value, was_clamped


def resolve_sync_plan(cue_enabled, sync_enabled, target, delay_ms, *,
                      transport='usb', downsampler='quality',
                      opus_lookahead_ms=0.0, libopus_available=False):
    """Resolve the frozen P1-08 cue/sync truth table into a ``SyncPlan``."""
    cue_enabled = bool(cue_enabled)
    sync_enabled = bool(sync_enabled)
    if not isinstance(target, str) or target not in _VALID_RESOLVE_TARGETS:
        raise SpeakerSyncError('speaker_cue_invalid_target')
    if not isinstance(transport, str) or transport.lower() not in _VALID_TRANSPORTS:
        raise SpeakerSyncError('speaker_cue_invalid_transport')
    transport = transport.lower()

    lookahead_ms = 0.0
    if opus_lookahead_ms is not None:
        lookahead_ms = _validate_opus_lookahead_ms(opus_lookahead_ms)

    if not sync_enabled:
        return SyncPlan(
            sync_target='none',
            sync_side='none',
            sync_noop_no_cue=False,
            haptic_delay_frames=0,
            speaker_delay_frames=0,
            delay_clamped=False,
            warnings=[],
        )

    if delay_ms is None:
        delay_value = 0.0
    elif isinstance(delay_ms, (bool, np.bool_)):
        raise SpeakerSyncError('speaker_cue_invalid_delay')
    else:
        try:
            delay_value = float(delay_ms)
        except (TypeError, ValueError, OverflowError):
            raise SpeakerSyncError('speaker_cue_invalid_delay') from None
        if not math.isfinite(delay_value) or delay_value < 0.0:
            raise SpeakerSyncError('speaker_cue_invalid_delay')

    manual_clamped = False
    if delay_value > MAX_DELAY_MS:
        manual_ms = MAX_DELAY_MS
        manual_clamped = True
    else:
        manual_ms = delay_value

    warnings = []
    haptic_ms = 0.0
    speaker_ms = 0.0
    need_model = (
        transport == 'bt'
        and (target == 'auto' or manual_ms == 0.0)
    )
    if transport == 'bt' and need_model:
        if downsampler == 'quality':
            haptic_ms = float(btcodec.QUALITY_HAPTIC_GROUP_DELAY_MS)
        else:
            haptic_ms = 0.0
            warnings.append(
                'BT legacy haptics downsampler delay unknown; modeled as '
                '0.0 ms')
        if not libopus_available:
            warnings.append(
                'libopus unavailable; Opus lookahead unknown/modeled from '
                'provided value')
        if opus_lookahead_ms is None or lookahead_ms <= 0.0:
            warnings.append(
                'Opus lookahead unavailable/zero; modeled as 0.0 ms')
        speaker_ms = lookahead_ms + _bt_packet_period_ms()
    elif transport == 'bt':
        # Manual delay overrides the auto difference; model values are not
        # needed for resolution, but explicit target still needs no diff.
        haptic_ms = (
            float(btcodec.QUALITY_HAPTIC_GROUP_DELAY_MS)
            if downsampler == 'quality' else 0.0)
        speaker_ms = lookahead_ms + _bt_packet_period_ms()

    delay_clamped = False
    if target == 'haptic':
        resolved_target = 'haptic'
        sync_side = 'haptic'
        sync_noop_no_cue = False
        if transport == 'bt':
            auto_diff_ms = max(0.0, speaker_ms - haptic_ms)
        else:
            auto_diff_ms = 0.0
        effective_ms, auto_clamped = _resolve_delay_value(
            manual_ms if manual_ms > 0.0 else 0.0, auto_diff_ms)
        if manual_ms > 0.0:
            delay_clamped = manual_clamped
        else:
            delay_clamped = auto_clamped
    elif target == 'speaker':
        resolved_target = 'speaker'
        if cue_enabled:
            sync_side = 'speaker'
            sync_noop_no_cue = False
        else:
            sync_side = 'none'
            sync_noop_no_cue = True
        if transport == 'bt':
            auto_diff_ms = max(0.0, haptic_ms - speaker_ms)
        else:
            auto_diff_ms = 0.0
        effective_ms, auto_clamped = _resolve_delay_value(
            manual_ms if manual_ms > 0.0 else 0.0, auto_diff_ms)
        if manual_ms > 0.0:
            delay_clamped = manual_clamped
        else:
            delay_clamped = auto_clamped
    else:  # auto
        if transport == 'bt':
            if speaker_ms > haptic_ms:
                selected = 'haptic'
                auto_diff_ms = speaker_ms - haptic_ms
            elif haptic_ms > speaker_ms:
                selected = 'speaker'
                auto_diff_ms = haptic_ms - speaker_ms
            else:
                selected = 'speaker' if cue_enabled else 'haptic'
                auto_diff_ms = 0.0
        else:
            selected = 'speaker' if cue_enabled else 'haptic'
            auto_diff_ms = 0.0
        resolved_target = selected
        if selected == 'speaker':
            if cue_enabled:
                sync_side = 'speaker'
                sync_noop_no_cue = False
            else:
                sync_side = 'none'
                sync_noop_no_cue = True
        else:
            sync_side = 'haptic'
            sync_noop_no_cue = False
        effective_ms, auto_clamped = _resolve_delay_value(
            manual_ms if manual_ms > 0.0 else 0.0, auto_diff_ms)
        if manual_ms > 0.0:
            delay_clamped = manual_clamped
        else:
            delay_clamped = auto_clamped

    if sync_side == 'none':
        haptic_delay_frames = 0
        speaker_delay_frames = 0
    else:
        frames = _delay_ms_to_frames(effective_ms)
        if frames > MAX_DELAY_FRAMES:
            frames = MAX_DELAY_FRAMES
            delay_clamped = True
        if sync_side == 'haptic':
            haptic_delay_frames = frames
            speaker_delay_frames = 0
        else:
            haptic_delay_frames = 0
            speaker_delay_frames = frames

    return SyncPlan(
        sync_target=resolved_target,
        sync_side=sync_side,
        sync_noop_no_cue=sync_noop_no_cue,
        haptic_delay_frames=haptic_delay_frames,
        speaker_delay_frames=speaker_delay_frames,
        delay_clamped=delay_clamped,
        warnings=warnings,
    )


__all__ = [
    'DELAY_RATE_HZ',
    'MAX_DELAY_FRAMES',
    'DEFAULT_DELAY_FADE_FRAMES',
    'MAX_CUE_FRAMES',
    'TOTAL_CUE_FRAMES',
    'DEFAULT_QUEUE_CAPACITY',
    'DEFAULT_FADE_FRAMES',
    'MAX_CUE_GAIN',
    'MAX_DRAIN_COMMANDS',
    'MAX_DELAY_MS',
    'MAX_OPUS_LOOKAHEAD_MS',
    'SPEAKER_CUE_STATUS_FIELDS',
    'SpeakerSyncError',
    'DelayRing',
    'HapticDelayRing',
    'SpeakerCueLane',
    'SyncPlan',
    'resolve_sync_plan',
    'speaker_timebase',
]
