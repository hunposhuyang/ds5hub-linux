"""48 kHz host-domain actuator response compensator (ADR-0018).

The compensator runs in the Engine output stage, strictly in the 48 kHz host
domain and per channel in the fixed order::

    polarity -> gain_db -> biquad/FIR -> delay_samples

Filter and delay state is continuous across blocks.  NumPy is imported lazily
in the constructor and all processing state is preallocated there.  Large
boosts may exceed ``[-1, 1]``; final clipping safety is the output stage's
soft limiter, not a second limiter inside this module.

Failure contract
----------------
If the input contains NaN/Inf, has an invalid block shape, or processing
produces a non-finite sample, the compensator clears all state, increments its
error counter and returns a finite bypass block with ``applied=False``.  A
finite input is returned unchanged for that bypass; non-finite elements are
replaced with ``0.0``.  The output stage must not apply its final limiter on a
bypass block.
"""
from __future__ import annotations

import cmath
import math
from collections.abc import Mapping

from .actuator_limits import (
    MAX_BIQUADS,
    MAX_DELAY_SAMPLES,
    MAX_FIR_TAPS,
    MAX_GAIN_DB,
    MIN_GAIN_DB,
    POLE_LIMIT,
    SAMPLE_RATE,
)


def _finite_number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{name} must be a finite number')
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f'{name} must be finite')
    return number


def _parse_biquad(raw, context):
    if isinstance(raw, Mapping):
        names = ('b0', 'b1', 'b2', 'a0', 'a1', 'a2')
        missing = [name for name in names if name not in raw]
        if missing:
            raise ValueError(f'{context}: missing coefficients {missing!r}')
        values = [_finite_number(raw[name], f'{context}.{name}')
                  for name in names]
    elif isinstance(raw, (list, tuple)) and len(raw) == 6:
        values = [_finite_number(value, f'{context}[{index}]')
                  for index, value in enumerate(raw)]
    else:
        raise ValueError(f'{context} must be a biquad object or 6 coefficients')
    b0, b1, b2, a0, a1, a2 = values
    if abs(a0 - 1.0) > 1e-12:
        raise ValueError(f'{context}.a0 must be 1')
    # Validate pole stability with the standard library so an unvalidated
    # profile cannot enter the audio path with growing poles.
    root = cmath.sqrt(a1 * a1 - 4.0 * a2)
    for pole in ((-a1 + root) / 2.0, (-a1 - root) / 2.0):
        magnitude = abs(pole)
        if not math.isfinite(magnitude) or magnitude >= POLE_LIMIT:
            raise ValueError(
                f'{context}: unstable pole magnitude {magnitude:.9g}')
    return (b0, b1, b2, a1, a2)


def _parse_channel(profile, side):
    raw = profile.get(side)
    if raw is None and isinstance(profile.get('channels'), Mapping):
        raw = profile['channels'].get(side)
    if raw is None:
        raw = {'polarity': 1, 'gain_db': 0.0, 'delay_samples': 0,
               'biquads': [], 'fir': []}
    if not isinstance(raw, Mapping):
        raise ValueError(f'profile.{side} must be an object')
    polarity = raw.get('polarity', 1)
    if isinstance(polarity, bool) or polarity not in (-1, 1, -1.0, 1.0):
        raise ValueError(f'profile.{side}.polarity must be +1 or -1')
    gain_db = _finite_number(raw.get('gain_db', 0.0),
                             f'profile.{side}.gain_db')
    if gain_db < MIN_GAIN_DB or gain_db > MAX_GAIN_DB:
        raise ValueError(f'profile.{side}.gain_db out of range')
    delay_raw = raw.get('delay_samples', 0)
    if isinstance(delay_raw, bool):
        raise ValueError(f'profile.{side}.delay_samples must be an integer')
    if isinstance(delay_raw, float):
        if not math.isfinite(delay_raw) or not delay_raw.is_integer():
            raise ValueError(f'profile.{side}.delay_samples must be an integer')
        delay_raw = int(delay_raw)
    if not isinstance(delay_raw, int):
        raise ValueError(f'profile.{side}.delay_samples must be an integer')
    if delay_raw < 0 or delay_raw > MAX_DELAY_SAMPLES:
        raise ValueError(f'profile.{side}.delay_samples out of range')

    biquads_raw = raw.get('biquads', raw.get('biquad', []))
    if biquads_raw is None:
        biquads_raw = []
    if not isinstance(biquads_raw, list):
        raise ValueError(f'profile.{side}.biquads must be a list')
    if len(biquads_raw) > MAX_BIQUADS:
        raise ValueError(f'profile.{side} has too many biquads')
    biquads = [
        _parse_biquad(item, f'profile.{side}.biquads[{index}]')
        for index, item in enumerate(biquads_raw)
    ]

    fir_raw = raw.get('fir', raw.get('fir_taps', []))
    if fir_raw is None:
        fir_raw = []
    if not isinstance(fir_raw, list):
        raise ValueError(f'profile.{side}.fir must be a list')
    if len(fir_raw) > MAX_FIR_TAPS:
        raise ValueError(f'profile.{side} has too many FIR taps')
    fir = [_finite_number(item, f'profile.{side}.fir[{index}]')
           for index, item in enumerate(fir_raw)]
    return {
        'polarity': -1 if float(polarity) < 0 else 1,
        'gain_db': gain_db,
        'delay_samples': delay_raw,
        'biquads': biquads,
        'fir': fir,
    }


class ActuatorCompensator:
    """Stateful stereo 48 kHz actuator response compensator."""

    def __init__(self, profile, sample_rate=SAMPLE_RATE):
        if isinstance(sample_rate, bool) or sample_rate != SAMPLE_RATE:
            raise ValueError('actuator compensation is defined only at 48000 Hz')
        if not isinstance(profile, Mapping):
            raise ValueError('profile must be a mapping')
        # Lazy import: the module itself can be imported without NumPy.
        import numpy as np

        self._np = np
        self._sample_rate = SAMPLE_RATE
        self._profile_id = str(profile.get('profile_id', '') or '')
        self._left = _parse_channel(profile, 'left')
        self._right = _parse_channel(profile, 'right')
        self._channels = (self._left, self._right)
        self._errors = 0
        self._blocks = 0
        self._applied_blocks = 0
        self._bypass_blocks = 0

        # Preallocated filter/delay state (float64 internal precision).
        self._bq_state = [
            [np.zeros(2, dtype=np.float64) for _ in channel['biquads']]
            for channel in self._channels
        ]
        self._fir_taps = []
        self._fir_hist = []
        for channel in self._channels:
            taps = channel['fir']
            if taps:
                self._fir_taps.append(np.asarray(taps, dtype=np.float64))
                self._fir_hist.append(
                    np.zeros(max(0, len(taps) - 1), dtype=np.float64))
            else:
                self._fir_taps.append(None)
                self._fir_hist.append(None)
        self._delay_hist = [
            np.zeros(channel['delay_samples'], dtype=np.float64)
            for channel in self._channels
        ]

    def __repr__(self):
        return (f'<ActuatorCompensator profile_id={self._profile_id!r} '
                f'errors={self._errors}>')

    @property
    def active(self):
        return True

    @property
    def profile_id(self):
        return self._profile_id

    @property
    def errors(self):
        return self._errors

    def _clear_state(self):
        for states in self._bq_state:
            for state in states:
                state.fill(0.0)
        for history in self._fir_hist:
            if history is not None:
                history.fill(0.0)
        for history in self._delay_hist:
            history.fill(0.0)

    def reset(self):
        """Clear all filter and delay state (error counters are retained)."""
        self._clear_state()

    def record_error(self):
        """Record an externally detected compensation error (stage limiter fallback)."""
        self._errors += 1
        return self._errors

    def _finiteized(self, original, array64):
        """Return a finite bypass value for one channel.

        A finite input is returned as the original object unchanged; a
        non-finite input has every non-finite element replaced with 0.0.
        """
        np = self._np
        if array64 is not None:
            try:
                finite = bool(np.all(np.isfinite(array64)))
            except Exception:
                finite = False
            if finite:
                return original
            try:
                replaced = np.where(np.isfinite(array64), array64, 0.0)
                if isinstance(original, np.ndarray):
                    if original.dtype.kind == 'f':
                        return replaced.astype(original.dtype, copy=False)
                    if original.dtype.kind in 'iu':
                        return replaced.astype(original.dtype, copy=False)
                return replaced
            except Exception:
                pass
        try:
            arr = np.asarray(original)
            if arr.dtype.kind in 'biuf':
                arr64 = arr.astype(np.float64, copy=False)
                if bool(np.all(np.isfinite(arr64))):
                    return original
                replaced = np.where(np.isfinite(arr64), arr64, 0.0)
                if arr.dtype.kind == 'f':
                    return replaced.astype(arr.dtype, copy=False)
                return replaced
        except Exception:
            pass
        try:
            return np.zeros_like(original)
        except Exception:
            return np.zeros(0, dtype=np.float64)

    def _error_bypass(self, left, right, left64=None, right64=None):
        self._errors += 1
        self._bypass_blocks += 1
        self._blocks += 1
        self._clear_state()
        return (self._finiteized(left, left64),
                self._finiteized(right, right64),
                False)

    def _process_channel(self, index, values):
        np = self._np
        channel = self._channels[index]
        x = values
        if channel['polarity'] < 0:
            x = x * -1.0
        if channel['gain_db'] != 0.0:
            x = x * (10.0 ** (channel['gain_db'] / 20.0))

        biquads = channel['biquads']
        if biquads:
            samples = x.tolist()
            for section_index, coeffs in enumerate(biquads):
                b0, b1, b2, a1, a2 = coeffs
                state = self._bq_state[index][section_index]
                s1 = float(state[0])
                s2 = float(state[1])
                out = [0.0] * len(samples)
                for sample_index, value in enumerate(samples):
                    y = b0 * value + s1
                    s1 = b1 * value - a1 * y + s2
                    s2 = b2 * value - a2 * y
                    out[sample_index] = y
                state[0] = s1
                state[1] = s2
                samples = out
            x = np.asarray(samples, dtype=np.float64)

        taps = self._fir_taps[index]
        if taps is not None:
            if len(taps) == 1:
                x = x * float(taps[0])
            else:
                history = self._fir_hist[index]
                combined = np.concatenate((history, x))
                convolved = np.convolve(combined, taps, mode='full')
                x = convolved[len(taps) - 1:len(taps) - 1 + len(x)]
                history[:] = combined[-(len(taps) - 1):]

        delay = channel['delay_samples']
        if delay > 0:
            history = self._delay_hist[index]
            combined = np.concatenate((history, x))
            x = combined[:len(x)]
            history[:] = combined[-delay:]
        return x

    def process(self, left, right):
        """Process one stereo block; return ``(out_l, out_r, applied)``."""
        np = self._np
        try:
            left_arr = np.asarray(left)
            right_arr = np.asarray(right)
        except Exception:
            return self._error_bypass(left, right)
        if (left_arr.ndim != 1 or right_arr.ndim != 1
                or left_arr.shape[0] != right_arr.shape[0]):
            return self._error_bypass(left, right)
        n = int(left_arr.shape[0])
        try:
            left64 = left_arr.astype(np.float64, copy=False)
            right64 = right_arr.astype(np.float64, copy=False)
        except Exception:
            return self._error_bypass(left, right)
        if n == 0:
            self._blocks += 1
            self._applied_blocks += 1
            return left, right, True
        if not (bool(np.all(np.isfinite(left64)))
                and bool(np.all(np.isfinite(right64)))):
            return self._error_bypass(left, right, left64, right64)
        try:
            with np.errstate(all='ignore'):
                out_l64 = self._process_channel(0, left64)
                out_r64 = self._process_channel(1, right64)
                if (not bool(np.all(np.isfinite(out_l64)))
                        or not bool(np.all(np.isfinite(out_r64)))):
                    return self._error_bypass(
                        left, right, left64, right64)
                dtype = np.float64
                if (left_arr.dtype.kind == 'f'
                        and right_arr.dtype.kind == 'f'):
                    dtype = np.result_type(left_arr.dtype, right_arr.dtype)
                out_l = out_l64.astype(dtype, copy=False)
                out_r = out_r64.astype(dtype, copy=False)
                # Casting back to the input dtype can overflow finite float64
                # results to +/-Inf (e.g. float32).  Treat that as an internal
                # compensation failure, not a valid output.
                if (not bool(np.all(np.isfinite(out_l)))
                        or not bool(np.all(np.isfinite(out_r)))):
                    return self._error_bypass(
                        left, right, left64, right64)
        except Exception:
            return self._error_bypass(left, right, left64, right64)
        self._blocks += 1
        self._applied_blocks += 1
        return out_l, out_r, True

    def status(self):
        left_delay = self._left['delay_samples']
        right_delay = self._right['delay_samples']
        return {
            'active': True,
            'errors': self._errors,
            'compensation_errors': self._errors,
            'applied_blocks': self._applied_blocks,
            'bypass_blocks': self._bypass_blocks,
            'delay_samples': max(left_delay, right_delay),
            'delay_samples_left': left_delay,
            'delay_samples_right': right_delay,
            'profile_id': self._profile_id,
            'sample_rate': self._sample_rate,
        }


__all__ = [
    'ActuatorCompensator',
    'SAMPLE_RATE',
    'MAX_BIQUADS',
    'MAX_FIR_TAPS',
    'MAX_DELAY_SAMPLES',
]
