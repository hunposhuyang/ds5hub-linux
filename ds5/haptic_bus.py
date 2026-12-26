"""Two-layer 48 kHz haptic waveform bus and PCM stream source.

The :class:`HapticBus` sits between the legacy mixed bed (DSP + event/layer
mixer) and the output stage.  Its priority contract is fixed:
``WaveformSource > legacy mixed bed``.  The bus owns a single continuous-knee
limiter applied exactly once per frame to the *raw* waveform value, plus a
240-frame (5 ms at 48 kHz) linear crossfade and safety tail state machine.
The state machine advances per frame regardless of block size, so short blocks
(48/100/480/512 frames) accumulate the exact same 240-frame ramp as full
blocks.

When no source is active and the crossfade/tail has fully decayed, the bed is
returned untouched (same objects, values and dtype; zero copy).  Any source
exception, contract violation, non-finite sample or malformed bed falls back
for that block to the bed and resets the waveform state without emitting NaN.

:class:`PcmStreamSource` is a bounded 40 ms float32 stereo ring buffer that
implements the :class:`WaveformSource` protocol.  It accepts pushes from any
thread under a short lock that only guards ring metadata and copies; audio
rendering never holds the lock across processing.  Partial blocks are finished
with a linear de-click ramp from the last valid sample to zero.
"""
from __future__ import annotations

import threading
from typing import Protocol, runtime_checkable

import numpy as np

LIMITER_HEADROOM = 0.9
LIMITER_KNEE = 0.1
DEFAULT_CROSSFADE_FRAMES = 240
DEFAULT_STREAM_MS = 40

_M_EPS = 1e-12


def limiter(x):
    """Continuous-knee limiter with 0.9 headroom (float32 output).

    ``|x| <= 0.9`` passes through unchanged.  Above the knee the output is
    ``sign(x) * (0.9 + 0.1 * tanh((|x| - 0.9) / 0.1))``, which is continuous
    at the knee and asymptotically bounded by +/-1.0.  Arrays and scalars are
    accepted; array-likes return a float32 array, scalars return a float32
    scalar.
    """
    arr = np.asarray(x)
    if arr.dtype.kind not in 'biuf':
        arr = arr.astype(np.float64)
    else:
        arr = arr.astype(np.float64, copy=False)
    magnitude = np.abs(arr)
    over = magnitude > LIMITER_HEADROOM
    if np.any(over):
        excess = (magnitude - LIMITER_HEADROOM) / LIMITER_KNEE
        limited = LIMITER_HEADROOM + LIMITER_KNEE * np.tanh(excess)
        out = np.where(over, np.sign(arr) * limited, arr)
    else:
        out = arr
    out32 = out.astype(np.float32)
    if np.ndim(x) == 0:
        return out32[()]
    return out32


@runtime_checkable
class WaveformSource(Protocol):
    """Contract for a waveform source hosted by :class:`HapticBus`.

    ``render_at(start_sample, n)`` returns ``(left, right)`` arrays (1-D,
    length ``n``, numeric and finite) for a block with valid waveform data, or
    ``None`` when the source has nothing to contribute for this block (not
    started, underrun, end of stream).  Sources may optionally expose
    ``status()``/``snapshot()``.
    """

    def render_at(self, start_sample, n):
        ...


def _dtype_ok(dtype) -> bool:
    return getattr(dtype, 'kind', '') in 'fiu'


def _coerce_finite_left_right(left, right, n):
    """Validate one source block and return float64 arrays (no allocation if
    already float64)."""
    la = np.asarray(left)
    ra = np.asarray(right)
    if la.ndim != 1 or ra.ndim != 1:
        raise ValueError('source output must be 1-D')
    if la.shape[0] != n or ra.shape[0] != n:
        raise ValueError('source output length must equal n')
    if not (_dtype_ok(la.dtype) and _dtype_ok(ra.dtype)):
        raise ValueError('source output must be numeric')
    lf = la.astype(np.float64, copy=False)
    rf = ra.astype(np.float64, copy=False)
    if not np.isfinite(lf).all() or not np.isfinite(rf).all():
        raise ValueError('source output must be finite')
    return lf, rf


class HapticBus:
    """Priority waveform bus with single-limiter crossfade/tail state machine.

    The bus is intended to be owned by the audio thread.  Control-plane
    mutations (``add_source``/``remove_source``/``pause``/``resume``/``reset``)
    are documented as control/teardown operations; ``render`` is the audio
    thread entry point.
    """

    def __init__(self, rate=48000, crossfade_frames=DEFAULT_CROSSFADE_FRAMES,
                 sources=()):
        if isinstance(rate, bool):
            raise ValueError('rate must be a positive integer')
        try:
            rate = int(rate)
        except (TypeError, ValueError):
            raise ValueError('rate must be a positive integer') from None
        if rate <= 0:
            raise ValueError('rate must be a positive integer')
        if isinstance(crossfade_frames, bool):
            raise ValueError('crossfade_frames must be a positive integer')
        try:
            crossfade_frames = int(crossfade_frames)
        except (TypeError, ValueError):
            raise ValueError(
                'crossfade_frames must be a positive integer') from None
        if crossfade_frames <= 0:
            raise ValueError('crossfade_frames must be a positive integer')
        self._rate = rate
        self._crossfade = crossfade_frames
        self._sources = []
        self._next_handle = 1
        # Mixing state.
        self._m = 0.0
        self._residual_start_l = 0.0
        self._residual_start_r = 0.0
        self._residual_left = 0
        self._prev_active = False
        self._last_active_raw_l = 0.0
        self._last_active_raw_r = 0.0
        self._last_wave_out_l = 0.0
        self._last_wave_out_r = 0.0
        self._paused = False
        # Counters.
        self._blocks = 0
        self._active_blocks = 0
        self._inactive_blocks = 0
        self._idle_blocks = 0
        self._paused_blocks = 0
        self._errors = 0
        if sources is None:
            sources = ()
        for source in sources:
            self.add_source(source)

    # -- source registry -------------------------------------------------
    def add_source(self, source):
        """Register *source* and return an opaque handle for removal."""
        if not hasattr(source, 'render_at') or not callable(source.render_at):
            raise TypeError('source must define a callable render_at')
        handle = self._next_handle
        self._next_handle += 1
        self._sources.append((handle, source))
        return handle

    def remove_source(self, handle):
        """Remove the source registered under *handle*.

        Returns ``True`` when a source was removed, ``False`` when the handle
        is unknown.  Removing a source does not alter the mixing/tail state;
        the next block simply sees one fewer source and follows the normal
        active/inactive transitions.
        """
        for index, (existing, source) in enumerate(self._sources):
            if existing == handle or source is handle:
                del self._sources[index]
                return True
        return False

    def has_source(self, source):
        """Return whether *source* (or its handle) is currently registered.

        Read-only probe for control-plane ownership checks; it never mutates
        bus state.  ``source`` may be the source object itself or the opaque
        handle returned by :meth:`add_source`.
        """
        for handle, existing in list(self._sources):
            if existing is source or handle == source:
                return True
        return False

    @property
    def rate(self):
        return self._rate

    @property
    def crossfade_frames(self):
        return self._crossfade

    @property
    def paused(self):
        return self._paused

    # -- state helpers ---------------------------------------------------
    def _clear_mix_state(self):
        self._m = 0.0
        self._residual_start_l = 0.0
        self._residual_start_r = 0.0
        self._residual_left = 0
        self._prev_active = False
        self._last_active_raw_l = 0.0
        self._last_active_raw_r = 0.0
        self._last_wave_out_l = 0.0
        self._last_wave_out_r = 0.0

    def _clear_all_state(self):
        self._clear_mix_state()
        self._paused = False
        self._blocks = 0
        self._active_blocks = 0
        self._inactive_blocks = 0
        self._idle_blocks = 0
        self._paused_blocks = 0
        self._errors = 0

    @staticmethod
    def _safe_bed(bed):
        """Return *bed* unchanged when finite; otherwise a zeroed copy.

        Falls back to the original object when it is not a floating ndarray;
        malformed bed inputs are returned as passed (never raising from the
        audio-thread fallback path).
        """
        if isinstance(bed, np.ndarray) and bed.dtype.kind == 'f':
            if not np.isfinite(bed).all():
                return np.nan_to_num(
                    bed, copy=True, nan=0.0, posinf=0.0, neginf=0.0)
        return bed

    def _error_fallback(self, bed_l, bed_r):
        """Fallback for one failed block: reset waveform state, count error."""
        self._errors += 1
        self._clear_mix_state()
        return self._safe_bed(bed_l), self._safe_bed(bed_r)

    def _validate_bed_shape(self, bed_l, bed_r):
        if not isinstance(bed_l, np.ndarray) or not isinstance(bed_r, np.ndarray):
            return False
        if bed_l.ndim != 1 or bed_r.ndim != 1:
            return False
        if bed_l.shape[0] != bed_r.shape[0]:
            return False
        if not (_dtype_ok(bed_l.dtype) and _dtype_ok(bed_r.dtype)):
            return False
        return True

    def _m_curve(self, m_start, n, increase):
        steps = np.arange(1, n + 1, dtype=np.float64) / float(self._crossfade)
        if increase:
            values = np.minimum(1.0, m_start + steps)
        else:
            values = np.maximum(0.0, m_start - steps)
        # Snap floating-point dust at both ends so the exact 240-frame
        # accumulation lands on 0.0 / 1.0 regardless of block partitioning.
        values = np.where(
            (values > 0.0) & (values < _M_EPS), 0.0, values)
        values = np.where(
            (values < 1.0) & (values > 1.0 - _M_EPS), 1.0, values)
        return values

    def _residual_curve(self, residual_start, residual_left, n):
        if residual_left <= 0 or residual_start == 0.0:
            return np.zeros(n, dtype=np.float64)
        k = np.arange(n, dtype=np.float64)
        factors = np.maximum(0.0, residual_left - k) / float(self._crossfade)
        return residual_start * factors

    def _render_sources(self, start_sample, n):
        """Call every registered source; return summed float64 arrays or None.

        Any contract violation propagates as an exception to the caller,
        which converts it to the block fallback.  ``None`` from every source
        means the block is inactive.
        """
        if not self._sources:
            return None
        total_l = None
        total_r = None
        for _handle, source in list(self._sources):
            block = source.render_at(start_sample, n)
            if block is None:
                continue
            if not isinstance(block, (tuple, list)) or len(block) != 2:
                raise ValueError(
                    'source.render_at must return (left, right) or None')
            left, right = block
            lf, rf = _coerce_finite_left_right(left, right, n)
            if total_l is None:
                total_l = lf.copy()
                total_r = rf.copy()
            else:
                total_l += lf
                total_r += rf
        if total_l is None:
            return None
        return total_l, total_r

    # -- control plane ---------------------------------------------------
    def pause(self):
        """Pause waveform processing and clear mix/tail state.

        Sources are not called and their queues/voices are preserved.  The
        next :meth:`render` returns the bed untouched until :meth:`resume`.
        """
        self._paused = True
        self._clear_mix_state()

    def resume(self):
        """Resume waveform processing with a fresh 0 -> 1 crossfade.

        Source queues/voices are preserved; the first active block after
        resume starts at ``m = 0`` and advances to ``1/240`` on its first frame.
        """
        self._paused = False
        self._clear_mix_state()

    def reset(self, clear_sources=True):
        """Clear bus state and counters.

        With ``clear_sources=True`` (teardown/stop) every registered source
        that exposes ``reset()`` or ``clear()`` is reset first (``reset``
        preferred, otherwise ``clear``).  Sources stay registered.  With
        ``clear_sources=False`` only the bus state and counters are cleared,
        leaving source queues/voices intact.
        """
        if clear_sources:
            for _handle, source in self._sources:
                reset_fn = getattr(source, 'reset', None)
                if callable(reset_fn):
                    reset_fn()
                    continue
                clear_fn = getattr(source, 'clear', None)
                if callable(clear_fn):
                    clear_fn()
        self._clear_all_state()

    def snapshot(self):
        """Return a stable-shape snapshot of bus state and counters."""
        return {
            'rate': self._rate,
            'crossfade_frames': self._crossfade,
            'sources': len(self._sources),
            'paused': self._paused,
            'm': self._m,
            'residual_left': self._residual_left,
            'residual_start': (
                self._residual_start_l, self._residual_start_r),
            'residual_start_left': self._residual_start_l,
            'residual_start_right': self._residual_start_r,
            'prev_active': self._prev_active,
            'last_active_raw': (
                self._last_active_raw_l, self._last_active_raw_r),
            'last_active_raw_left': self._last_active_raw_l,
            'last_active_raw_right': self._last_active_raw_r,
            'last_wave_out': (
                self._last_wave_out_l, self._last_wave_out_r),
            'last_wave_out_left': self._last_wave_out_l,
            'last_wave_out_right': self._last_wave_out_r,
            'blocks': self._blocks,
            'active_blocks': self._active_blocks,
            'inactive_blocks': self._inactive_blocks,
            'idle_blocks': self._idle_blocks,
            'paused_blocks': self._paused_blocks,
            'errors': self._errors,
            'error': self._errors,
        }

    def status(self):
        """Alias of :meth:`snapshot` (no side effects)."""
        return self.snapshot()

    # -- audio thread ----------------------------------------------------
    def render(self, bed_l, bed_r, start_sample, *, render_waveform=True):
        """Render one block over the bed and return ``(left, right)``.

        ``render_waveform=False`` and paused state skip all sources, reset
        the crossfade/tail state and return the bed objects unchanged.
        Otherwise every source is called for the block; an invalid or failing
        source (or non-finite bed on a processed block) falls back to the bed
        and resets state.  When no source is active and the tail has finished,
        the original bed objects are returned unchanged.
        """
        if not self._validate_bed_shape(bed_l, bed_r):
            self._blocks += 1
            return self._error_fallback(bed_l, bed_r)
        n = bed_l.shape[0]
        if n <= 0:
            return bed_l, bed_r

        if self._paused or not render_waveform:
            self._paused_blocks += 1
            self._clear_mix_state()
            return bed_l, bed_r

        # Determine block activity by polling sources (None means no data).
        try:
            sum_pair = self._render_sources(start_sample, n)
        except Exception:
            self._blocks += 1
            return self._error_fallback(bed_l, bed_r)
        active = sum_pair is not None

        state_idle = (
            self._m <= 0.0
            and self._residual_left <= 0
            and not self._prev_active
            and not active
        )
        if state_idle:
            self._blocks += 1
            self._idle_blocks += 1
            self._m = 0.0
            self._residual_start_l = 0.0
            self._residual_start_r = 0.0
            self._residual_left = 0
            self._prev_active = False
            return bed_l, bed_r

        # A processed block requires finite bed samples to avoid emitting NaN.
        if not (np.isfinite(bed_l).all() and np.isfinite(bed_r).all()):
            self._blocks += 1
            return self._error_fallback(bed_l, bed_r)

        try:
            return self._render_processed(
                bed_l, bed_r, n, active, sum_pair)
        except Exception:
            self._blocks += 1
            return self._error_fallback(bed_l, bed_r)

    def _render_processed(self, bed_l, bed_r, n, active, sum_pair):
        bed_l64 = np.asarray(bed_l, dtype=np.float64)
        bed_r64 = np.asarray(bed_r, dtype=np.float64)

        if active:
            sum_l, sum_r = sum_pair
            m_values = self._m_curve(self._m, n, increase=True)
            res_l = self._residual_curve(
                self._residual_start_l, self._residual_left, n)
            res_r = self._residual_curve(
                self._residual_start_r, self._residual_left, n)
            raw_l = sum_l + res_l
            raw_r = sum_r + res_r
            if not (np.isfinite(raw_l).all() and np.isfinite(raw_r).all()):
                raise ValueError('raw waveform overflow')
            residual_left_new = max(0, self._residual_left - n)
            out_wave_l = limiter(raw_l)
            out_wave_r = limiter(raw_r)
            self._prev_active = True
            self._last_active_raw_l = float(raw_l[-1])
            self._last_active_raw_r = float(raw_r[-1])
        else:
            if self._prev_active:
                # active -> inactive: start a fresh 240-frame safety tail from
                # the last active block's raw (unlimited) value.
                self._residual_start_l = self._last_active_raw_l
                self._residual_start_r = self._last_active_raw_r
                self._residual_left = self._crossfade
            m_values = self._m_curve(self._m, n, increase=False)
            res_l = self._residual_curve(
                self._residual_start_l, self._residual_left, n)
            res_r = self._residual_curve(
                self._residual_start_r, self._residual_left, n)
            raw_l = res_l
            raw_r = res_r
            residual_left_new = max(0, self._residual_left - n)
            out_wave_l = limiter(raw_l)
            out_wave_r = limiter(raw_r)
            self._prev_active = False

        one_minus_m = 1.0 - m_values
        out_l = (
            out_wave_l.astype(np.float64) * m_values
            + bed_l64 * one_minus_m
        ).astype(np.float32)
        out_r = (
            out_wave_r.astype(np.float64) * m_values
            + bed_r64 * one_minus_m
        ).astype(np.float32)

        self._m = float(m_values[-1])
        self._residual_left = residual_left_new
        if residual_left_new == 0:
            self._residual_start_l = 0.0
            self._residual_start_r = 0.0
        self._last_wave_out_l = float(out_wave_l[-1])
        self._last_wave_out_r = float(out_wave_r[-1])
        self._blocks += 1
        if active:
            self._active_blocks += 1
        else:
            self._inactive_blocks += 1
        return out_l, out_r


class PcmStreamSource:
    """Thread-safe bounded PCM stream implementing :class:`WaveformSource`.

    The source owns a preallocated 40 ms (``max_frames``, default 1920 at
    48 kHz) float32 stereo ring buffer.  ``push`` converts/validates outside
    the lock and copies into the ring while holding a short lock that guards
    only metadata and buffer copies.  ``render_at`` copies the available
    frames under the same short lock and builds any de-click ramp afterwards,
    so no Python-level per-sample loop and no lock across audio processing
    occurs.

    State machine:

    - empty queue and not finished -> ``None``; ``underrun_events`` += 1;
    - ``0 < k < n`` frames available -> consume ``k``, fill the remaining
      ``n - k`` frames with a linear ramp from the last valid sample to zero
      (exactly zero when the last sample is zero), ``underrun_samples +=
      n - k`` and return the block;
    - empty queue after ``finish()`` -> ``None`` (normal end, not counted as
      underrun);
    - overflow drops the oldest queued frames (keep latest data) and counts
      ``dropped_frames``;
    - ``push`` after ``finish()`` is rejected (returns ``0``) and never
      revives a finished stream; call ``reset()`` to start over.
    """

    def __init__(self, rate=48000, max_frames=1920):
        if isinstance(rate, bool):
            raise ValueError('rate must be a positive integer')
        try:
            rate = int(rate)
        except (TypeError, ValueError):
            raise ValueError('rate must be a positive integer') from None
        if rate <= 0:
            raise ValueError('rate must be a positive integer')
        if isinstance(max_frames, bool):
            raise ValueError('max_frames must be a positive integer')
        try:
            max_frames = int(max_frames)
        except (TypeError, ValueError):
            raise ValueError('max_frames must be a positive integer') from None
        if max_frames <= 0:
            raise ValueError('max_frames must be a positive integer')
        self._rate = rate
        self._max_frames = max_frames
        self._buf_l = np.zeros(max_frames, dtype=np.float32)
        self._buf_r = np.zeros(max_frames, dtype=np.float32)
        self._read = 0
        self._write = 0
        self._count = 0
        self._finished = False
        self._started = False
        self._underrun_events = 0
        self._underrun_samples = 0
        self._dropped_frames = 0
        self._pushed_frames = 0
        self._rendered_frames = 0
        self._lock = threading.Lock()

    @property
    def rate(self):
        return self._rate

    @property
    def max_frames(self):
        return self._max_frames

    @staticmethod
    def _coerce_channel(values, name):
        arr = np.asarray(values)
        if arr.ndim != 1:
            raise ValueError(f'{name} must be a 1-D array')
        if arr.dtype not in (
                np.dtype(np.int16), np.dtype(np.int32),
                np.dtype(np.float32), np.dtype(np.float64)):
            raise ValueError(
                f'{name} dtype must be int16/int32/float32/float64')
        if arr.dtype.kind == 'f':
            if not np.isfinite(arr).all():
                raise ValueError(f'{name} contains non-finite samples')
        with np.errstate(over='ignore'):
            f32 = arr.astype(np.float32)
        if not np.isfinite(f32).all():
            raise ValueError(f'{name} overflows float32')
        return f32

    def push(self, left, right):
        """Enqueue stereo frames (any thread).  Returns frames enqueued.

        ``left``/``right`` must be equal-length 1-D int16/int32/float32/
        float64 arrays.  Invalid shapes/dtypes/non-finite values raise
        ``ValueError`` before touching the ring.  Enqueuing more than the
        ring capacity keeps the newest frames and counts the evicted older
        frames in ``dropped_frames``.
        """
        lf = self._coerce_channel(left, 'left')
        rf = self._coerce_channel(right, 'right')
        if lf.shape[0] != rf.shape[0]:
            raise ValueError('left and right must have equal length')
        m = int(lf.shape[0])
        with self._lock:
            if self._finished or m == 0:
                return 0
            cap = self._max_frames
            if m > cap:
                # Keep the newest cap frames of the new input; all queued
                # frames are older and are dropped too.
                dropped = self._count + (m - cap)
                self._dropped_frames += dropped
                lf = lf[-cap:]
                rf = rf[-cap:]
                m = cap
                self._read = 0
                self._write = 0
                self._count = 0
            else:
                overflow = self._count + m - cap
                if overflow > 0:
                    self._read = (self._read + overflow) % cap
                    self._count -= overflow
                    self._dropped_frames += overflow
            next_write = self._write
            first = min(m, cap - next_write)
            self._buf_l[next_write:next_write + first] = lf[:first]
            self._buf_r[next_write:next_write + first] = rf[:first]
            remaining = m - first
            if remaining:
                self._buf_l[:remaining] = lf[first:first + remaining]
                self._buf_r[:remaining] = rf[first:first + remaining]
            self._write = (next_write + m) % cap
            self._count += m
            self._pushed_frames += m
            return m

    def finish(self):
        """Mark end of stream; queued frames are still rendered before None."""
        with self._lock:
            self._finished = True

    def reset(self):
        """Clear queue, finish flag, started flag and all counters."""
        with self._lock:
            self._read = 0
            self._write = 0
            self._count = 0
            self._finished = False
            self._started = False
            self._underrun_events = 0
            self._underrun_samples = 0
            self._dropped_frames = 0
            self._pushed_frames = 0
            self._rendered_frames = 0

    def _copy_out_locked(self, out, buf, read, k):
        cap = self._max_frames
        first = min(k, cap - read)
        out[:first] = buf[read:read + first]
        remaining = k - first
        if remaining:
            out[first:first + remaining] = buf[:remaining]

    def render_at(self, start_sample, n):
        """Render *n* frames according to the bounded-ring state machine."""
        if isinstance(n, bool):
            raise ValueError('n must be a positive integer')
        try:
            n = int(n)
        except (TypeError, ValueError):
            raise ValueError('n must be a positive integer') from None
        if n <= 0:
            raise ValueError('n must be a positive integer')
        out_l = np.empty(n, dtype=np.float32)
        out_r = np.empty(n, dtype=np.float32)
        with self._lock:
            if self._count == 0:
                if not self._finished:
                    self._underrun_events += 1
                return None
            cap = self._max_frames
            k = min(n, self._count)
            self._copy_out_locked(out_l, self._buf_l, self._read, k)
            self._copy_out_locked(out_r, self._buf_r, self._read, k)
            self._read = (self._read + k) % cap
            self._count -= k
            self._rendered_frames += k
            self._started = True
            missing = n - k
            if missing:
                self._underrun_samples += missing
        if missing:
            # De-click ramp from the last valid sample towards zero; the
            # final frame is exactly zero (and an all-zero tail stays zero).
            r = missing
            ramp = 1.0 - (
                np.arange(1, r + 1, dtype=np.float64) / float(r))
            last_l = float(out_l[k - 1])
            last_r = float(out_r[k - 1])
            if last_l == 0.0:
                out_l[k:] = 0.0
            else:
                out_l[k:] = (last_l * ramp).astype(np.float32)
            if last_r == 0.0:
                out_r[k:] = 0.0
            else:
                out_r[k:] = (last_r * ramp).astype(np.float32)
        return out_l, out_r

    def status(self):
        """Return a snapshot of the bounded-ring state and counters."""
        with self._lock:
            return {
                'rate': self._rate,
                'max_frames': self._max_frames,
                'queued_frames': self._count,
                'underrun_events': self._underrun_events,
                'underrun_samples': self._underrun_samples,
                'dropped_frames': self._dropped_frames,
                'finished': self._finished,
                'started': self._started,
                'pushed_frames': self._pushed_frames,
                'rendered_frames': self._rendered_frames,
            }

    def snapshot(self):
        """Alias of :meth:`status`."""
        return self.status()
