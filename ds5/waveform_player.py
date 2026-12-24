"""Deterministic local-cursor waveform player implementing WaveformSource.

The player is hosted by :class:`ds5.haptic_bus.HapticBus`.  It deliberately
never uses the Engine/global sample clock: every voice advances its own local
cursor only when ``render_at(start_sample, n)`` is actually called.  When the
bus pauses or is called with ``render_waveform=False`` the source is not
called, so playback position and loop phase freeze and resume without a jump.

Features
--------
* Frozen :class:`WaveformRequest` with strict validation and stable
  ``waveform_*`` error codes.
* Forward looping with a 5 ms (240-frame) linear seam crossfade between the
  last 240 frames of the loop and the first 240 frames of the loop head; after
  the first wrap the effective loop period is ``loop_len - 240`` and the
  cursor continues at ``loop_start + 240``.  Short/multi-wrap blocks are
  computed deterministically, independent of block size.
* Raised-cosine fade-in/fade-out, balance-law pan, linear intensity.
* Priority preemption (strictly higher than the current lowest priority only;
  oldest victim among the lowest), 8-voice pool, 4 preempt/fade tails.
* Bounded control queue (64 commands), max 8 commands drained and max 2 new
  voices started per rendered block; no I/O, JSON, decoding or SciPy in the
  audio render path.

The player does not apply the bus limiter or bus safety fade; those belong to
``HapticBus``.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
import sys
import threading
from typing import Any

import numpy as np

DEFAULT_RATE = 48000
MAX_VOICES = 8
MAX_PREEMPT_TAILS = 4
MAX_START_PER_BLOCK = 2
MAX_DRAIN_PER_BLOCK = 8
QUEUE_CAPACITY = 64
LOOP_CROSSFADE_FRAMES = 240
LOOP_MIN_FRAMES = 480
FADE_MIN_MS = 5.0
VARIANT_SELECTORS = ('default', 'random', 'auto')
MAX_ASSET_SAMPLE = 1.0
# 8 voices + 4 preemption tails each bounded to [-1, 1] sum to at most 12;
# anything far above that indicates corrupted/misused input.
MAX_SAFE_OUTPUT = 64.0
INITIAL_BUFFER_FRAMES = 1024


class WaveformError(Exception):
    """Player/request error with a stable ``waveform_*`` error code."""

    def __init__(self, code, message=''):
        self.code = str(code)
        self.message = message or self.code
        self.msg = self.message
        super().__init__(self.message)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _bad_request(message):
    raise WaveformError('waveform_invalid_request', message)


def _finite_range(value, name, lo, hi):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _bad_request(f'{name} must be a finite number')
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        _bad_request(f'{name} must be a finite number')
    if not math.isfinite(number) or number < lo or number > hi:
        _bad_request(f'{name} must be in [{lo}, {hi}]')
    return number


@dataclass(frozen=True)
class WaveformRequest:
    """Validated immutable waveform playback request."""

    asset_id: str
    variant: str = 'default'
    loop: bool = False
    loop_start_frame: int = 0
    loop_end_frame: int = 0
    intensity: float = 1.0
    pan: float = 0.0
    priority: int = 0
    fade_in_ms: float = 0.0
    fade_out_ms: float = 5.0
    seed: Any = None

    def __post_init__(self):
        if not isinstance(self.asset_id, str) or not self.asset_id:
            _bad_request('asset_id must be a non-empty string')
        if (not isinstance(self.variant, str)
                or self.variant not in VARIANT_SELECTORS):
            _bad_request("variant must be 'default', 'random' or 'auto'")
        if not isinstance(self.loop, bool):
            _bad_request('loop must be a bool')
        if not _is_int(self.loop_start_frame) or self.loop_start_frame < 0:
            _bad_request('loop_start_frame must be a non-negative integer')
        if not _is_int(self.loop_end_frame) or self.loop_end_frame < 0:
            _bad_request('loop_end_frame must be a non-negative integer')
        if self.loop:
            if self.loop_start_frame >= self.loop_end_frame:
                _bad_request('loop_start_frame must be smaller than loop_end_frame')
            if (self.loop_end_frame - self.loop_start_frame
                    < LOOP_MIN_FRAMES):
                _bad_request(
                    f'loop length must be at least {LOOP_MIN_FRAMES} frames')
        intensity = _finite_range(self.intensity, 'intensity', 0.0, 1.0)
        pan = _finite_range(self.pan, 'pan', -1.0, 1.0)
        if not _is_int(self.priority) or not 0 <= self.priority <= 10:
            _bad_request('priority must be an integer in [0, 10]')
        fade_in_ms = _finite_range(self.fade_in_ms, 'fade_in_ms', 0.0, 1000.0)
        fade_out_ms = _finite_range(
            self.fade_out_ms, 'fade_out_ms', 0.0, 1000.0)
        if self.seed is not None:
            if not _is_int(self.seed) or not 0 <= self.seed <= 0xFFFFFFFF:
                _bad_request('seed must be None or an integer in [0, 2^32-1]')
        object.__setattr__(self, 'intensity', float(intensity))
        object.__setattr__(self, 'pan', float(pan))
        object.__setattr__(self, 'fade_in_ms', float(fade_in_ms))
        object.__setattr__(self, 'fade_out_ms', float(fade_out_ms))


@dataclass(frozen=True)
class WaveformStart:
    """Immutable start command enqueued by the control thread."""

    asset: Any
    request: WaveformRequest
    play_id: int
    _view: Any = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class WaveformStop:
    """Immutable stop command for one play_id."""

    play_id: int


@dataclass(frozen=True)
class WaveformStopAll:
    """Immutable stop-all command."""


# Command aliases for callers/tests using shorter names.
StartCommand = WaveformStart
StopCommand = WaveformStop
StopAllCommand = WaveformStopAll


@dataclass(frozen=True)
class _AssetView:
    left: Any
    right: Any
    frames: int
    rate: int
    asset_id: str
    variant: str
    sha256: str


def _ms_to_frames(ms, rate):
    try:
        return max(0, int(round(float(ms) * float(rate) / 1000.0)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _tail_fade_frames(request, rate):
    frames = _ms_to_frames(request.fade_out_ms, rate)
    if frames <= 0:
        frames = _ms_to_frames(FADE_MIN_MS, rate)
    if frames <= 0:
        frames = 1
    return frames


def _pan_gains(pan):
    # Balance law identical to ds5.event_synth._pan_gains: exact hard edges
    # and unity on both channels at centre.
    p = max(-1.0, min(1.0, float(pan)))
    gl = 1.0 - max(0.0, p)
    gr = 1.0 + min(0.0, p)
    return gl, gr


def _prepare_asset_view(asset, request, rate):
    if asset is None:
        raise WaveformError('waveform_invalid_asset', 'asset is required')
    left_raw = getattr(asset, 'left', None)
    right_raw = getattr(asset, 'right', None)
    if left_raw is None or right_raw is None:
        raise WaveformError(
            'waveform_invalid_asset', 'asset must expose left/right arrays')
    try:
        left_arr = np.asarray(left_raw)
        right_arr = np.asarray(right_raw)
    except Exception as exc:
        raise WaveformError(
            'waveform_invalid_asset', f'invalid asset arrays: {exc}') from None
    if left_arr.ndim != 1 or right_arr.ndim != 1:
        raise WaveformError(
            'waveform_invalid_asset', 'asset arrays must be 1-D')
    if left_arr.shape[0] != right_arr.shape[0]:
        raise WaveformError(
            'waveform_invalid_asset', 'asset left/right lengths differ')
    if left_arr.dtype.kind not in 'fiu' or right_arr.dtype.kind not in 'fiu':
        raise WaveformError(
            'waveform_invalid_asset', 'asset arrays must be numeric')
    try:
        with np.errstate(over='ignore', invalid='ignore'):
            left_check = left_arr.astype(np.float64, copy=False)
            right_check = right_arr.astype(np.float64, copy=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise WaveformError(
            'waveform_invalid_asset', f'asset conversion failed: {exc}') from None
    if not (np.isfinite(left_check).all() and np.isfinite(right_check).all()):
        raise WaveformError(
            'waveform_invalid_asset', 'asset contains non-finite samples')
    if (np.any(left_check < -MAX_ASSET_SAMPLE)
            or np.any(left_check > MAX_ASSET_SAMPLE)
            or np.any(right_check < -MAX_ASSET_SAMPLE)
            or np.any(right_check > MAX_ASSET_SAMPLE)):
        raise WaveformError(
            'waveform_invalid_asset',
            f'asset samples must be in [{-MAX_ASSET_SAMPLE}, {MAX_ASSET_SAMPLE}]')
    try:
        with np.errstate(over='ignore', invalid='ignore'):
            left = np.ascontiguousarray(left_arr, dtype=np.float32)
            right = np.ascontiguousarray(right_arr, dtype=np.float32)
    except (TypeError, ValueError, OverflowError) as exc:
        raise WaveformError(
            'waveform_invalid_asset', f'asset conversion failed: {exc}') from None
    if not (np.isfinite(left).all() and np.isfinite(right).all()):
        raise WaveformError(
            'waveform_invalid_asset', 'asset contains non-finite samples')
    if left.shape[0] <= 0:
        raise WaveformError('waveform_invalid_asset', 'asset has no frames')
    frames_attr = getattr(asset, 'frames', None)
    if frames_attr is None:
        frames = int(left.shape[0])
    else:
        if not _is_int(frames_attr) or frames_attr <= 0:
            raise WaveformError(
                'waveform_invalid_asset', 'asset.frames must be a positive int')
        frames = int(frames_attr)
    if left.shape[0] != frames:
        raise WaveformError(
            'waveform_invalid_asset', 'asset.frames does not match arrays')
    asset_rate = getattr(asset, 'rate', None)
    if asset_rate is not None:
        if (not _is_int(asset_rate) or int(asset_rate) != int(rate)):
            raise WaveformError(
                'waveform_invalid_asset',
                f'asset rate {asset_rate!r} does not match player rate {rate}')
    if not (np.isfinite(left).all() and np.isfinite(right).all()):
        raise WaveformError(
            'waveform_invalid_asset', 'asset contains non-finite samples')
    asset_id = getattr(asset, 'asset_id', request.asset_id)
    if (isinstance(asset_id, str) and asset_id
            and asset_id != request.asset_id):
        raise WaveformError(
            'waveform_invalid_request',
            'request.asset_id does not match asset.asset_id')
    variant = getattr(asset, 'variant', '')
    sha256 = getattr(asset, 'sha256', '')
    return _AssetView(
        left=left, right=right, frames=frames, rate=int(rate),
        asset_id=request.asset_id, variant=str(variant or ''),
        sha256=str(sha256 or ''))


class _RenderScratch:
    """Reusable float64 workspace shared by every rendered voice block."""

    __slots__ = (
        'capacity', 'left', 'right', 'env', 'work', 'seq', 'cross_weights',
    )

    def __init__(self, capacity=INITIAL_BUFFER_FRAMES):
        self.capacity = 0
        self.left = None
        self.right = None
        self.env = None
        self.work = None
        self.seq = None
        self.cross_weights = (
            np.arange(1, LOOP_CROSSFADE_FRAMES + 1, dtype=np.float64)
            / float(LOOP_CROSSFADE_FRAMES))
        self.ensure(capacity)

    def ensure(self, needed):
        if needed <= self.capacity:
            return
        cap = max(int(needed), self.capacity * 2 if self.capacity else 0)
        self.left = np.zeros(cap, dtype=np.float64)
        self.right = np.zeros(cap, dtype=np.float64)
        self.env = np.zeros(cap, dtype=np.float64)
        self.work = np.zeros(cap, dtype=np.float64)
        self.seq = np.arange(cap, dtype=np.float64)
        self.capacity = cap


def _free_pool_refcount():
    """Calibrate the getrefcount baseline for a tuple-pool entry."""
    entry = (np.zeros(1, dtype=np.float32),)

    def probe():
        item = entry[0]
        return sys.getrefcount(item)

    return probe()


_FREE_POOL_REFS = _free_pool_refcount()


def _fill_loop_segment(scratch, left_src, right_src, out_offset, p, q,
                       tail_start, loop_start):
    """Copy one contiguous position segment and apply loop seam crossfade."""
    m = q - p
    if m <= 0:
        return
    end = out_offset + m
    left_buf = scratch.left
    right_buf = scratch.right
    np.copyto(
        left_buf[out_offset:end], left_src[p:q], casting='unsafe')
    np.copyto(
        right_buf[out_offset:end], right_src[p:q], casting='unsafe')
    if q <= tail_start:
        return
    ts = p if p >= tail_start else tail_start
    seg_len = q - ts
    if seg_len <= 0:
        return
    kk0 = ts - tail_start
    off = out_offset + (ts - p)
    off_end = off + seg_len
    weights = scratch.cross_weights[kk0:kk0 + seg_len]
    head_start = loop_start + kk0
    env = scratch.env
    work = scratch.work
    np.copyto(
        env[:seg_len], left_src[head_start:head_start + seg_len],
        casting='unsafe')
    np.multiply(weights, env[:seg_len], out=env[:seg_len])
    np.subtract(1.0, weights, out=work[:seg_len])
    np.multiply(work[:seg_len], left_buf[off:off_end],
                out=left_buf[off:off_end])
    np.add(left_buf[off:off_end], env[:seg_len], out=left_buf[off:off_end])
    np.copyto(
        env[:seg_len], right_src[head_start:head_start + seg_len],
        casting='unsafe')
    np.multiply(weights, env[:seg_len], out=env[:seg_len])
    np.multiply(work[:seg_len], right_buf[off:off_end],
                out=right_buf[off:off_end])
    np.add(right_buf[off:off_end], env[:seg_len], out=right_buf[off:off_end])


class _Playback:
    """Per-voice/per-tail local cursor, loop phase and envelope state."""

    __slots__ = (
        'view', 'request', 'play_id', 'rate', 'frames', 'priority',
        'loop', 'loop_start', 'loop_end', 'loop_crossfade', 'loop_period',
        'pos', 'played', 'fade_in_frames', 'natural_fade_frames',
        'left_gain', 'right_gain', 'tail_total', 'tail_index', 'scratch',
    )

    def __init__(self, view, request, play_id, rate, *, pos=0, played=0,
                 tail_total=0, scratch=None):
        self.view = view
        self.request = request
        self.play_id = int(play_id)
        self.rate = int(rate)
        self.frames = int(view.frames)
        self.priority = int(request.priority)
        self.loop = bool(request.loop)
        if self.loop:
            self.loop_start = int(request.loop_start_frame)
            self.loop_end = int(request.loop_end_frame)
            self.loop_crossfade = LOOP_CROSSFADE_FRAMES
            self.loop_period = (
                (self.loop_end - self.loop_start) - self.loop_crossfade)
        else:
            self.loop_start = 0
            self.loop_end = 0
            self.loop_crossfade = 0
            self.loop_period = 0
        self.pos = int(pos)
        self.played = int(played)
        self.fade_in_frames = _ms_to_frames(request.fade_in_ms, self.rate)
        requested_out = _ms_to_frames(request.fade_out_ms, self.rate)
        if not self.loop:
            effective = requested_out
            if effective <= 0:
                effective = _ms_to_frames(FADE_MIN_MS, self.rate)
            self.natural_fade_frames = min(effective, self.frames)
        else:
            self.natural_fade_frames = 0
        gl, gr = _pan_gains(request.pan)
        self.left_gain = float(request.intensity) * gl
        self.right_gain = float(request.intensity) * gr
        self.tail_total = int(tail_total)
        self.tail_index = 0
        self.scratch = scratch

    def clone_for_tail(self, tail_total):
        tail = _Playback(
            self.view, self.request, self.play_id, self.rate,
            pos=self.pos, played=self.played, tail_total=tail_total,
            scratch=self.scratch)
        return tail

    def __repr__(self):
        return (
            f'_Playback(play_id={self.play_id}, pos={self.pos}, '
            f'played={self.played}, loop={self.loop}, '
            f'tail={self.tail_total})')


def _render_playback_block(pb, n, *, tail):
    """Render up to *n* frames of one voice/tail; mutate only local state.

    The player shares a preallocated :class:`_RenderScratch` across voices so
    the steady-state audio path creates no temporary NumPy arrays; the exact
    per-sample arithmetic order of the original vectorised formulas is kept.
    """
    scratch = pb.scratch
    if tail:
        remaining_tail = pb.tail_total - pb.tail_index
        if remaining_tail <= 0:
            if scratch is not None:
                return (scratch.left[:0], scratch.right[:0], 0, True)
            return (np.zeros(0, np.float64), np.zeros(0, np.float64), 0, True)
        k = n if n < remaining_tail else remaining_tail
    elif pb.loop:
        k = n
    else:
        available = pb.frames - pb.pos
        if available <= 0:
            if scratch is not None:
                return (scratch.left[:0], scratch.right[:0], 0, True)
            return (np.zeros(0, np.float64), np.zeros(0, np.float64), 0, True)
        k = n if n < available else available
    if k <= 0:
        if scratch is not None:
            return (scratch.left[:0], scratch.right[:0], 0, True)
        return (np.zeros(0, np.float64), np.zeros(0, np.float64), 0, True)

    if scratch is None:
        scratch = _RenderScratch(k)
    else:
        scratch.ensure(k)
    left_buf = scratch.left
    right_buf = scratch.right
    env = scratch.env
    work = scratch.work
    seq = scratch.seq
    left_src = pb.view.left
    right_src = pb.view.right

    # --- positions and loop seam crossfade ------------------------------
    if not pb.loop:
        p = pb.pos
        q = p + k
        np.copyto(left_buf[:k], left_src[p:q], casting='unsafe')
        np.copyto(right_buf[:k], right_src[p:q], casting='unsafe')
        new_pos = q
        finished = new_pos >= pb.frames
    else:
        p0 = pb.pos
        start = pb.loop_start
        end = pb.loop_end
        cross = pb.loop_crossfade
        period = pb.loop_period
        tail_start = end - cross
        first_len = end - p0
        if k < first_len:
            _fill_loop_segment(
                scratch, left_src, right_src, 0, p0, p0 + k,
                tail_start, start)
            new_pos = p0 + k
        else:
            first = first_len if first_len > 0 else 0
            if first > 0:
                _fill_loop_segment(
                    scratch, left_src, right_src, 0, p0, p0 + first,
                    tail_start, start)
            rem = k - first
            if rem:
                base = start + cross
                r = 0
                while r < rem:
                    chunk = period
                    remaining = rem - r
                    if chunk > remaining:
                        chunk = remaining
                    _fill_loop_segment(
                        scratch, left_src, right_src, first + r,
                        base, base + chunk, tail_start, start)
                    r += chunk
                new_pos = base + (rem % period)
            else:
                new_pos = start + cross
        finished = False

    # --- raised-cosine envelopes ----------------------------------------
    env[:k].fill(1.0)
    fade_in = pb.fade_in_frames
    if fade_in > 1:
        m = fade_in - pb.played
        if m > k:
            m = k
        if m > 0:
            np.add(seq[:m], float(pb.played), out=work[:m])
            np.divide(work[:m], float(fade_in - 1), out=work[:m])
            np.multiply(work[:m], np.pi, out=work[:m])
            np.cos(work[:m], out=work[:m])
            np.multiply(work[:m], 0.5, out=work[:m])
            np.subtract(0.5, work[:m], out=env[:m])
    elif fade_in == 1:
        if pb.played == 0:
            env[0] = 0.0

    if (not pb.loop) and pb.natural_fade_frames > 0:
        natural = pb.natural_fade_frames
        fade_start = pb.frames - natural
        j0 = fade_start - pb.pos
        if j0 < 0:
            j0 = 0
        if j0 < k:
            m = k - j0
            if natural > 1:
                start_j = pb.pos + j0 - fade_start
                np.add(seq[:m], float(start_j), out=work[:m])
                np.divide(work[:m], float(natural - 1), out=work[:m])
                np.multiply(work[:m], np.pi, out=work[:m])
                np.cos(work[:m], out=work[:m])
                np.multiply(work[:m], 0.5, out=work[:m])
                np.add(0.5, work[:m], out=work[:m])
                np.multiply(env[j0:k], work[:m], out=env[j0:k])
            else:
                env[j0:k].fill(0.0)

    if tail:
        total = pb.tail_total
        if total > 1:
            np.add(seq[:k], float(pb.tail_index), out=work[:k])
            np.divide(work[:k], float(total - 1), out=work[:k])
            np.multiply(work[:k], np.pi, out=work[:k])
            np.cos(work[:k], out=work[:k])
            np.multiply(work[:k], 0.5, out=work[:k])
            np.add(0.5, work[:k], out=work[:k])
            np.multiply(env[:k], work[:k], out=env[:k])
        else:
            env[:k].fill(0.0)

    gain_l = pb.left_gain
    if gain_l == 0.0:
        left_buf[:k].fill(0.0)
    else:
        np.multiply(env[:k], gain_l, out=work[:k])
        np.multiply(left_buf[:k], work[:k], out=left_buf[:k])
    gain_r = pb.right_gain
    if gain_r == 0.0:
        right_buf[:k].fill(0.0)
    else:
        np.multiply(env[:k], gain_r, out=work[:k])
        np.multiply(right_buf[:k], work[:k], out=right_buf[:k])

    pb.pos = int(new_pos)
    pb.played += k
    if tail:
        pb.tail_index += k
        finished = pb.tail_index >= pb.tail_total
    return left_buf[:k], right_buf[:k], k, finished


class WaveformPlayer:
    """Bounded multi-voice deterministic waveform source.

    ``max_voices`` is allowed in 1..8 (default 8); the upper layer passes
    ``min(config, 8)``.  Control-thread methods validate and enqueue immutable
    commands; :meth:`render_at` drains at most 8 commands per block, starts at
    most 2 voices per block and never performs I/O, JSON, decoding or SciPy.
    """

    def __init__(self, max_voices=MAX_VOICES, *, rate=DEFAULT_RATE,
                 max_queue=QUEUE_CAPACITY):
        if (not _is_int(max_voices) or max_voices < 1
                or max_voices > MAX_VOICES):
            raise ValueError(f'max_voices must be an integer in [1, {MAX_VOICES}]')
        if not _is_int(rate) or rate <= 0:
            raise ValueError('rate must be a positive integer')
        if not _is_int(max_queue) or max_queue < 1:
            raise ValueError('max_queue must be a positive integer')
        self._max_voices = int(max_voices)
        self._rate = int(rate)
        self._max_queue = int(max_queue)
        self._lock = threading.RLock()
        self._queue = deque()
        self._voices = []
        self._tails = []
        self._next_play_id = 1
        # Counters (cleared by reset()).
        self._started = 0
        self._stopped = 0
        self._dropped_waveform_starts = 0
        self._dropped_waveforms = 0
        self._dropped_tails = 0
        self._queue_overflows = 0
        self._errors = 0
        # Preallocated audio-thread workspace and reusable output pool.
        self._scratch = _RenderScratch(INITIAL_BUFFER_FRAMES)
        self._acc_l = np.zeros(INITIAL_BUFFER_FRAMES, dtype=np.float64)
        self._acc_r = np.zeros(INITIAL_BUFFER_FRAMES, dtype=np.float64)
        self._flag = np.zeros(INITIAL_BUFFER_FRAMES, dtype=np.bool_)
        self._output_pool = [(
            np.zeros(INITIAL_BUFFER_FRAMES, dtype=np.float32),
            np.zeros(INITIAL_BUFFER_FRAMES, dtype=np.float32))]
        self._voice_snapshot = [None] * MAX_VOICES
        self._tail_snapshot = [None] * MAX_PREEMPT_TAILS
        self._finished_voice_snapshot = [None] * MAX_VOICES
        self._finished_tail_snapshot = [None] * MAX_PREEMPT_TAILS

    # -- properties ------------------------------------------------------
    @property
    def rate(self):
        return self._rate

    @property
    def max_voices(self):
        return self._max_voices

    @property
    def max_queue(self):
        return self._max_queue

    # -- buffers ---------------------------------------------------------
    def _ensure_buffers(self, n):
        if n <= self._scratch.capacity:
            return
        self._scratch.ensure(n)
        cap = self._scratch.capacity
        if self._acc_l.shape[0] < cap:
            self._acc_l = np.zeros(cap, dtype=np.float64)
            self._acc_r = np.zeros(cap, dtype=np.float64)
            self._flag = np.zeros(cap, dtype=np.bool_)

    def _acquire_output_buffers(self, n):
        for entry in self._output_pool:
            base_l, base_r = entry
            # Any caller-held view or slice adds a reference beyond the
            # calibrated free-pool baseline, so outputs stay immutable.
            if (base_l.shape[0] >= n
                    and sys.getrefcount(base_l) <= _FREE_POOL_REFS
                    and sys.getrefcount(base_r) <= _FREE_POOL_REFS):
                return base_l, base_r
            del base_l, base_r
        cap = max(n, INITIAL_BUFFER_FRAMES, self._scratch.capacity)
        base_l = np.zeros(cap, dtype=np.float32)
        base_r = np.zeros(cap, dtype=np.float32)
        self._output_pool.append((base_l, base_r))
        return base_l, base_r

    # -- control thread API ---------------------------------------------
    def enqueue_start(self, asset, request, *, play_id=None):
        """Validate and enqueue a start command; return its unique play_id.

        Raises :class:`WaveformError` with ``waveform_invalid_request``,
        ``waveform_invalid_asset`` or ``waveform_queue_full``.  Queue-full
        rejection never evicts already queued commands.
        """
        if not isinstance(request, WaveformRequest):
            raise WaveformError(
                'waveform_invalid_request',
                'request must be a WaveformRequest')
        view = _prepare_asset_view(asset, request, self._rate)
        if request.loop:
            if not (0 <= request.loop_start_frame
                    < request.loop_end_frame <= view.frames):
                raise WaveformError(
                    'waveform_invalid_request',
                    'loop bounds must satisfy 0 <= start < end <= frames')
            if request.loop_end_frame - request.loop_start_frame < LOOP_MIN_FRAMES:
                raise WaveformError(
                    'waveform_invalid_request',
                    f'loop length must be at least {LOOP_MIN_FRAMES} frames')
        with self._lock:
            if len(self._queue) >= self._max_queue:
                self._queue_overflows += 1
                raise WaveformError(
                    'waveform_queue_full', 'waveform command queue is full')
            if play_id is None:
                pid = self._next_play_id
                self._next_play_id += 1
            else:
                if not _is_int(play_id) or play_id < 1:
                    raise WaveformError(
                        'waveform_invalid_request',
                        'play_id must be a positive integer')
                if play_id < self._next_play_id:
                    raise WaveformError(
                        'waveform_invalid_request',
                        'play_id has already been used')
                pid = int(play_id)
                self._next_play_id = pid + 1
            command = WaveformStart(
                asset=asset, request=request, play_id=pid, _view=view)
            self._queue.append(command)
            return pid

    def enqueue_stop(self, play_id):
        """Enqueue an immutable stop command for *play_id*."""
        if not _is_int(play_id) or play_id < 1:
            raise WaveformError(
                'waveform_invalid_request',
                'play_id must be a positive integer')
        with self._lock:
            if len(self._queue) >= self._max_queue:
                self._queue_overflows += 1
                raise WaveformError(
                    'waveform_queue_full', 'waveform command queue is full')
            self._queue.append(WaveformStop(play_id=int(play_id)))

    def enqueue_stop_all(self):
        """Enqueue an immutable stop-all command."""
        with self._lock:
            if len(self._queue) >= self._max_queue:
                self._queue_overflows += 1
                raise WaveformError(
                    'waveform_queue_full', 'waveform command queue is full')
            self._queue.append(WaveformStopAll())

    def reset(self):
        """Clear voices, tails, queue and counters (play_id never reused)."""
        with self._lock:
            self._queue.clear()
            self._voices.clear()
            self._tails.clear()
            self._started = 0
            self._stopped = 0
            self._dropped_waveform_starts = 0
            self._dropped_waveforms = 0
            self._dropped_tails = 0
            self._queue_overflows = 0
            self._errors = 0

    def status(self):
        """Return the fixed-shape player status snapshot."""
        with self._lock:
            voices = len(self._voices)
            tails = len(self._tails)
            return {
                'voices': voices,
                'tails': tails,
                'queued': len(self._queue),
                'playing': voices + tails,
                'started': int(self._started),
                'stopped': int(self._stopped),
                'dropped_waveform_starts': int(self._dropped_waveform_starts),
                'dropped_waveforms': int(self._dropped_waveforms),
                'dropped_tails': int(self._dropped_tails),
                'queue_overflows': int(self._queue_overflows),
                'errors': int(self._errors),
            }

    snapshot = status

    # -- internal command application (called under lock) ----------------
    def _apply_start_locked(self, command):
        view = command._view
        request = command.request
        if view is None:  # pragma: no cover - commands are built internally
            self._errors += 1
            self._dropped_waveform_starts += 1
            self._dropped_waveforms += 1
            return
        if len(self._voices) >= self._max_voices:
            min_priority = min(v.priority for v in self._voices)
            if request.priority <= min_priority:
                self._dropped_waveform_starts += 1
                self._dropped_waveforms += 1
                return
            victim_index = None
            for index, voice in enumerate(self._voices):
                if voice.priority == min_priority:
                    victim_index = index
                    break
            if victim_index is None:  # pragma: no cover - invariant guard
                self._errors += 1
                self._dropped_waveform_starts += 1
                self._dropped_waveforms += 1
                return
            victim = self._voices.pop(victim_index)
            self._stopped += 1
            self._retire_to_tail_locked(victim)
        try:
            voice = _Playback(
                view, request, command.play_id, self._rate,
                scratch=self._scratch)
        except Exception:
            self._errors += 1
            self._dropped_waveform_starts += 1
            self._dropped_waveforms += 1
            return
        self._voices.append(voice)
        self._started += 1

    def _retire_to_tail_locked(self, voice):
        if voice.played <= 0:
            return
        tail_frames = _tail_fade_frames(voice.request, self._rate)
        if voice.loop:
            tail_total = tail_frames
        else:
            remaining = voice.frames - voice.pos
            if remaining <= 0:
                return
            tail_total = min(tail_frames, remaining)
        if tail_total <= 0:
            return
        tail = voice.clone_for_tail(tail_total)
        self._tails.append(tail)
        while len(self._tails) > MAX_PREEMPT_TAILS:
            self._tails.pop(0)
            self._dropped_tails += 1
            self._dropped_waveforms += 1

    def _apply_stop_locked(self, play_id):
        for index, voice in enumerate(self._voices):
            if voice.play_id == play_id:
                del self._voices[index]
                self._stopped += 1
                self._retire_to_tail_locked(voice)
                return

    def _apply_stop_all_locked(self):
        voices = self._voices
        self._voices = []
        for voice in voices:
            self._stopped += 1
            self._retire_to_tail_locked(voice)

    def _clear_snapshot_slots(self):
        for index in range(MAX_VOICES):
            self._voice_snapshot[index] = None
            self._finished_voice_snapshot[index] = None
        for index in range(MAX_PREEMPT_TAILS):
            self._tail_snapshot[index] = None
            self._finished_tail_snapshot[index] = None

    # -- audio thread API ------------------------------------------------
    def render_at(self, start_sample, n):
        """Render up to *n* frames; return float32 ``(left, right)`` or None.

        ``start_sample`` is intentionally ignored: voice progress is purely
        local to calls of this method.  Any internal failure is caught,
        counted in ``errors`` and returns ``None`` (safe idle output).
        """
        _ = start_sample
        try:
            if isinstance(n, bool):
                raise ValueError('n must be a positive integer')
            n = int(n)
            if n <= 0:
                raise ValueError('n must be a positive integer')
        except Exception:
            with self._lock:
                self._errors += 1
            return None

        try:
            with self._lock:
                starts_this_block = 0
                drained = 0
                while self._queue and drained < MAX_DRAIN_PER_BLOCK:
                    command = self._queue.popleft()
                    drained += 1
                    if isinstance(command, WaveformStart):
                        if starts_this_block >= MAX_START_PER_BLOCK:
                            self._dropped_waveform_starts += 1
                            self._dropped_waveforms += 1
                            continue
                        starts_this_block += 1
                        self._apply_start_locked(command)
                    elif isinstance(command, WaveformStop):
                        self._apply_stop_locked(command.play_id)
                    elif isinstance(command, WaveformStopAll):
                        self._apply_stop_all_locked()
                    else:
                        self._errors += 1
                voice_count = len(self._voices)
                tail_count = len(self._tails)
                if voice_count == 0 and tail_count == 0:
                    return None
                for index in range(voice_count):
                    self._voice_snapshot[index] = self._voices[index]
                for index in range(tail_count):
                    self._tail_snapshot[index] = self._tails[index]

            self._ensure_buffers(n)
            acc_l = self._acc_l[:n]
            acc_r = self._acc_r[:n]
            acc_l.fill(0.0)
            acc_r.fill(0.0)
            finished_v = 0
            finished_t = 0
            for index in range(voice_count):
                voice = self._voice_snapshot[index]
                left_b, right_b, k, done = _render_playback_block(
                    voice, n, tail=False)
                if k:
                    acc_l[:k] += left_b
                    acc_r[:k] += right_b
                if done:
                    self._finished_voice_snapshot[finished_v] = voice
                    finished_v += 1
            for index in range(tail_count):
                tail = self._tail_snapshot[index]
                left_b, right_b, k, done = _render_playback_block(
                    tail, n, tail=True)
                if k:
                    acc_l[:k] += left_b
                    acc_r[:k] += right_b
                if done:
                    self._finished_tail_snapshot[finished_t] = tail
                    finished_t += 1

            flag = self._flag[:n]
            np.isfinite(acc_l, out=flag)
            if not bool(flag.all()):
                raise ValueError('non-finite waveform output')
            np.isfinite(acc_r, out=flag)
            if not bool(flag.all()):
                raise ValueError('non-finite waveform output')
            np.greater(acc_l, MAX_SAFE_OUTPUT, out=flag)
            if bool(flag.any()):
                raise ValueError('waveform output out of range')
            np.less(acc_l, -MAX_SAFE_OUTPUT, out=flag)
            if bool(flag.any()):
                raise ValueError('waveform output out of range')
            np.greater(acc_r, MAX_SAFE_OUTPUT, out=flag)
            if bool(flag.any()):
                raise ValueError('waveform output out of range')
            np.less(acc_r, -MAX_SAFE_OUTPUT, out=flag)
            if bool(flag.any()):
                raise ValueError('waveform output out of range')

            base_l, base_r = self._acquire_output_buffers(n)
            out_l = base_l[:n]
            out_r = base_r[:n]
            np.copyto(out_l, acc_l, casting='unsafe')
            np.copyto(out_r, acc_r, casting='unsafe')
            # Re-check after the float64 -> float32 narrowing cast so the
            # caller can never receive inf/NaN from an overflow.
            np.isfinite(out_l, out=flag)
            if not bool(flag.all()):
                raise ValueError('non-finite waveform output')
            np.isfinite(out_r, out=flag)
            if not bool(flag.all()):
                raise ValueError('non-finite waveform output')

            with self._lock:
                for index in range(finished_v):
                    voice = self._finished_voice_snapshot[index]
                    self._finished_voice_snapshot[index] = None
                    try:
                        self._voices.remove(voice)
                    except ValueError:
                        continue
                    self._stopped += 1
                for index in range(finished_t):
                    tail = self._finished_tail_snapshot[index]
                    self._finished_tail_snapshot[index] = None
                    try:
                        self._tails.remove(tail)
                    except ValueError:
                        continue
            self._clear_snapshot_slots()
            return (out_l, out_r)
        except Exception:
            with self._lock:
                self._errors += 1
                self._voices.clear()
                self._tails.clear()
                self._clear_snapshot_slots()
            return None


__all__ = [
    'DEFAULT_RATE', 'FADE_MIN_MS', 'LOOP_CROSSFADE_FRAMES',
    'LOOP_MIN_FRAMES', 'MAX_DRAIN_PER_BLOCK', 'MAX_PREEMPT_TAILS',
    'MAX_START_PER_BLOCK', 'MAX_VOICES', 'QUEUE_CAPACITY',
    'StartCommand', 'StopAllCommand', 'StopCommand', 'WaveformError',
    'WaveformPlayer', 'WaveformRequest', 'WaveformStart', 'WaveformStop',
    'WaveformStopAll',
]
