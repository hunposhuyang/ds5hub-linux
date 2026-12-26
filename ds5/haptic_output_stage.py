"""Optional Engine output stage: actuator compensation, final limiter, delay.

ADR-0018 fixes the output chain position::

    DSP -> HapticMixer -> HapticBus -> HapticOutputStage -> _write_audio

Inside :class:`HapticOutputStage` the order is::

    ActuatorCompensator -> (final soft limiter only if applied) -> DelayRing

The stage is a no-op by default (``compensator=None, delay_ring=None``).  A
compensator reference can be swapped from a control thread with
:meth:`replace_compensator`; the audio thread reads the reference exactly once
at the start of each block, so a block never mixes two compensators.  Delay
ring state is preserved across compensator replacements.  The delay ring
(P1-08) is duck-typed and never imported from ``speaker_sync``.
"""
from __future__ import annotations

import threading
from collections.abc import Mapping

LIMITER_SCALE = 0.95


def _final_limiter(left, right):
    """Apply ``tanh(x / 0.95) * 0.95`` element-wise.

    Returns ``None`` when either output is non-finite so the stage can fall
    back instead of emitting NaN.  NumPy is imported lazily.
    """
    import numpy as np

    left_arr = np.asarray(left)
    right_arr = np.asarray(right)
    if not (np.all(np.isfinite(left_arr)) and np.all(np.isfinite(right_arr))):
        return None
    left_out = np.tanh(left_arr / LIMITER_SCALE) * LIMITER_SCALE
    right_out = np.tanh(right_arr / LIMITER_SCALE) * LIMITER_SCALE
    if not (np.all(np.isfinite(left_out)) and np.all(np.isfinite(right_out))):
        return None
    return left_out, right_out


class HapticOutputStage:
    """Identity-by-default output stage wrapping compensation and delay."""

    def __init__(self, compensator=None, delay_ring=None):
        self._compensator = compensator
        self._delay_ring = delay_ring
        self._lock = threading.Lock()
        self._compensation_errors = 0

    def __repr__(self):
        return (f'<HapticOutputStage enabled={self.enabled} '
                f'compensator={self._compensator is not None} '
                f'delay_ring={self._delay_ring is not None}>')

    @property
    def enabled(self):
        # Reference checks are atomic enough for an immutable ring and a
        # lock-protected compensator; read once to give a consistent snapshot.
        with self._lock:
            compensator = self._compensator
        return compensator is not None or self._delay_ring is not None

    @property
    def compensator(self):
        with self._lock:
            return self._compensator

    @property
    def delay_ring(self):
        return self._delay_ring

    def replace_compensator(self, comp_or_none):
        """Atomically replace the compensator reference; ring state is kept."""
        with self._lock:
            self._compensator = comp_or_none

    def _current_compensator(self):
        with self._lock:
            return self._compensator

    @staticmethod
    def _reset_compensator(compensator):
        reset = getattr(compensator, 'reset', None)
        if callable(reset):
            try:
                reset()
            except Exception:
                pass

    def _record_compensation_error(self, compensator):
        """Count a stage-detected compensation error when supported."""
        for name in ('record_error', 'record_compensation_error'):
            method = getattr(compensator, name, None)
            if callable(method):
                try:
                    method()
                    return
                except Exception:
                    pass
        try:
            errors = getattr(compensator, 'errors', None)
        except Exception:
            errors = None
        if isinstance(errors, int) and not isinstance(errors, bool):
            try:
                setattr(compensator, 'errors', errors + 1)
                return
            except Exception:
                pass
        self._compensation_errors += 1

    def process(self, left, right, start_sample, *, delay_frames=0,
                delay_enabled=False):
        """Process one stereo block and return ``(left, right)``.

        The compensator reference and delay-ring reference are read once at
        block start.  The final limiter runs only when compensation actually
        applied; a compensator bypass (``applied=False``) and a delay-only
        stage never pass through the limiter.
        """
        compensator = self._current_compensator()
        ring = self._delay_ring
        out_l, out_r = left, right

        if compensator is not None:
            try:
                result = compensator.process(left, right)
            except Exception:
                result = None
            if (isinstance(result, (tuple, list)) and len(result) == 3):
                comp_l, comp_r, applied = result
                if applied:
                    limited = _final_limiter(comp_l, comp_r)
                    if limited is not None:
                        out_l, out_r = limited
                    else:
                        # Safety fallback: never emit non-finite audio and do
                        # not claim compensated output for this block.  Clear
                        # filter state and record the compensation error.
                        self._reset_compensator(compensator)
                        self._record_compensation_error(compensator)
                        out_l, out_r = left, right
                else:
                    out_l, out_r = comp_l, comp_r
            else:
                out_l, out_r = left, right

        if ring is not None and delay_enabled:
            try:
                delayed = ring.process(out_l, out_r, delay_frames)
            except Exception:
                delayed = None
            if isinstance(delayed, (tuple, list)) and len(delayed) == 2:
                out_l, out_r = delayed

        return out_l, out_r

    def pause_modes(self):
        """Pause/clear filter and delay state for calibration hold modes."""
        ring = self._delay_ring
        if ring is not None:
            pause = getattr(ring, 'pause', None)
            if callable(pause):
                try:
                    pause()
                except Exception:
                    pass
        compensator = self._current_compensator()
        if compensator is not None:
            reset = getattr(compensator, 'reset', None)
            if callable(reset):
                try:
                    reset()
                except Exception:
                    pass

    def advance_pause(self, frames):
        """Advance an active pause fade for a ring advertising ``advance_pause``.

        Explicit capability replacing module-name probing: only rings that
        implement :meth:`advance_pause` (the speaker delay ring) are
        zero-filled to advance the 5 ms fade; duck-typed test rings without
        the capability are left untouched.  Exception isolation is preserved.
        """
        ring = self._delay_ring
        if ring is None:
            return
        try:
            frames = int(frames)
        except (TypeError, ValueError, OverflowError):
            return
        if frames <= 0:
            return
        advance = getattr(ring, 'advance_pause', None)
        if not callable(advance):
            return
        try:
            advance(frames)
        except Exception:
            pass

    def clear_now(self):
        """Clear delay ring contents and compensator state immediately."""
        ring = self._delay_ring
        if ring is not None:
            clear = getattr(ring, 'clear_now', None)
            if not callable(clear):
                clear = getattr(ring, 'reset', None)
            if callable(clear):
                try:
                    clear()
                except Exception:
                    pass
        compensator = self._current_compensator()
        if compensator is not None:
            reset = getattr(compensator, 'reset', None)
            if callable(reset):
                try:
                    reset()
                except Exception:
                    pass

    @staticmethod
    def _compensator_status(compensator):
        if compensator is None:
            return False, None, 0
        status = None
        getter = getattr(compensator, 'status', None)
        if callable(getter):
            try:
                status = getter()
            except Exception:
                status = None
        if not isinstance(status, Mapping):
            status = None
        active = None
        profile_id = None
        errors = 0
        if status is not None:
            active = status.get('active', None)
            profile_id = status.get('profile_id', None)
            errors = status.get('errors',
                                status.get('compensation_errors', 0))
        if active is None:
            try:
                active = getattr(compensator, 'active', True)
            except Exception:
                active = True
        if profile_id is None:
            try:
                profile_id = getattr(compensator, 'profile_id', None)
            except Exception:
                profile_id = None
        if status is None:
            try:
                errors = getattr(compensator, 'errors',
                                 getattr(compensator, 'compensation_errors', 0))
            except Exception:
                errors = 0
        if errors is None:
            errors = 0
        try:
            errors = int(errors)
        except (TypeError, ValueError, OverflowError):
            errors = 0
        return bool(active), profile_id, errors

    @staticmethod
    def _delay_ring_status(ring):
        if ring is None:
            return None
        for name in ('status', 'snapshot'):
            getter = getattr(ring, name, None)
            if not callable(getter):
                continue
            try:
                value = getter()
            except Exception as exc:
                return {'error': type(exc).__name__}
            if isinstance(value, Mapping):
                return dict(value)
            return value
        return None

    def status(self):
        compensator = self._current_compensator()
        active, profile_id, errors = self._compensator_status(compensator)
        return {
            'enabled': self.enabled,
            'compensation_active': bool(compensator is not None and active),
            'profile_id': profile_id,
            'compensation_errors': errors + self._compensation_errors,
            'delay_ring': self._delay_ring_status(self._delay_ring),
        }


__all__ = ['HapticOutputStage', 'LIMITER_SCALE']
