"""Host haptic mixer: blend host event layers into system audio with ducking.

The audio thread feeds 480-sample stereo blocks through :meth:`HapticMixer.process`.
Inbox protocol commands are drained in phase 2: commands without a due sample
(and events already due at the block start) are applied directly at the block
start, while future-due events are submitted to the internal
:class:`~ds5.timeline.Timeline` (which can reject them when full).  Explicitly
scheduled commands live in the same timeline and transient events carry an
optional absolute sample due position resolved against the shared
:class:`~ds5.sample_clock.SampleClock` (offset 0 within the block gives
sample-accurate triggering); layers/control commands keep their legacy
block-start semantics.  The resulting event-layer output is mixed on top of
the (optionally ducked) system audio. Sustained layers pull the audio bed far
down; transient events duck it moderately and hold briefly in their release
window.

Duck/hold envelopes remain block-level: they are updated once per processing
block from the active state, not per scheduled sample.
"""
from __future__ import annotations

import threading
import time
from collections import deque

import numpy as np

from .event_proto import Event, Layer, Control, SessionClosed, LEASE_MS
from .event_synth import HapticSynth, HOP
from .sample_clock import SampleClock
from .timeline import Timeline

_DRAIN_BATCH = 32
_MAX_DRAIN_ITEMS = 512
_EVENTS_PER_BLOCK = 2
_LAYER_DUCK = 0.18
_EVENT_DUCK = 0.35
_ATTACK_S = 0.015
_RELEASE_S = 0.280
_HOLD_S = 0.120
_CEIL = 0.95
_SNAP_EPS = 1e-3


class _BlockState:
    """Mutable per-block application state shared across apply phases."""

    __slots__ = ('cutoffs', 'events_applied', 'event_t0')

    def __init__(self):
        self.cutoffs = {}
        self.events_applied = 0
        self.event_t0 = None


class HapticMixer:
    """Mix synthetic haptic events into system audio (audio-thread owned).

    An injected ``synth`` must provide ``rate``, ``seek`` and ``render_at``
    (the :class:`~ds5.event_synth.HapticSynth` render/seek interface) plus the
    event/layer/clear methods; missing attributes raise ``TypeError`` /
    ``ValueError`` at construction time instead of failing later on the audio
    thread.  Passing ``prepared`` (a :class:`~ds5.synth_preparation.PreparedSynth`)
    constructs the default :class:`~ds5.event_synth.HapticSynth` bound to that
    explicit preparation product.
    """

    def __init__(self, inbox=None, synth=None, lease_ms=LEASE_MS, *,
                 clock=None, scheduler_enabled=False, telemetry=None,
                 prepared=None):
        self.inbox = inbox
        if synth is not None and prepared is not None:
            raise ValueError(
                'prepared cannot be combined with an explicit synth')
        if synth is None:
            if prepared is not None:
                synth = HapticSynth(rate=getattr(prepared, 'rate', None),
                                    prepared=prepared)
            else:
                synth = HapticSynth()
        for attr in ('rate', 'seek', 'render_at'):
            if not hasattr(synth, attr):
                raise TypeError(
                    f'synth must define {attr} (got {type(synth).__name__})')
        for attr in ('seek', 'render_at'):
            if not callable(getattr(synth, attr)):
                raise TypeError(f'synth.{attr} must be callable')
        raw_rate = synth.rate
        if isinstance(raw_rate, bool):
            raise ValueError('synth rate must be a positive integer')
        try:
            rate = int(raw_rate)
        except (TypeError, ValueError):
            raise ValueError('synth rate must be a positive integer') from None
        if rate <= 0:
            raise ValueError('synth rate must be a positive integer')
        self.synth = synth
        self.lease_ms = int(lease_ms)
        self._rate = rate
        if clock is None:
            clock = SampleClock(self._rate)
            self._owns_clock = True
        else:
            try:
                clock_rate = clock.rate
            except AttributeError:
                raise ValueError(
                    'clock rate must match synth rate') from None
            if (isinstance(clock_rate, bool)
                    or clock_rate != self._rate):
                raise ValueError('clock rate must match synth rate')
            self._owns_clock = False
        self._clock = clock
        self._timeline = Timeline()
        self._lock = threading.RLock()
        self._duck = 1.0
        self._hold = 0
        self._hold_samples = max(1, int(round(_HOLD_S * self._rate)))
        self._events = 0
        self._layers = 0
        self._sessions_cleared = 0
        self._dropped_events = 0
        self._timeline_cancelled = 0
        self._scheduler_enabled = bool(scheduler_enabled)
        self._telemetry = telemetry
        self._inbox_due_rejected = 0
        self._inbox_due_late = 0
        self._inbox_due_late_samples = 0
        self._latency_ms = deque(maxlen=64)
        steps = np.arange(1, HOP + 1, dtype=np.float64)
        self._attack_decay = np.exp(-steps / (_ATTACK_S * self._rate))
        self._release_decay = np.exp(-steps / (_RELEASE_S * self._rate))

    @property
    def duck(self) -> float:
        with self._lock:
            return float(self._duck)

    def set_inbox(self, inbox):
        with self._lock:
            self.inbox = inbox

    # -- opt-in latency telemetry hooks ----------------------------------
    def _telemetry_enabled(self):
        telemetry = self._telemetry
        return telemetry is not None and bool(
            getattr(telemetry, 'enabled', False))

    def _record_due_late(self, late_samples):
        if not self._telemetry_enabled():
            return
        self._telemetry.record_due(late_samples)

    def _record_scheduler(self, *, inbox_due_rejected=0, dropped_events=0):
        if not self._telemetry_enabled():
            return
        self._telemetry.record_scheduler(
            inbox_due_rejected=inbox_due_rejected,
            dropped_events=dropped_events)

    # -- command scheduling ----------------------------------------------
    def schedule(self, session_id, command, due_sample=None) -> bool:
        """Queue a command with an optional absolute due sample.

        Only :class:`Event` commands may carry an explicit non-negative
        ``due_sample``; layers/control/session-closed are block-level and
        reject a non-None due position.  An Event's own ``due_sample`` field
        and the explicit argument must agree when both are present; when only
        the Event carries one it is used.  Invalid values are rejected by
        :meth:`Timeline.submit`.
        """
        with self._lock:
            if due_sample is not None and not isinstance(command, Event):
                raise ValueError('only Event supports due_sample')
            if isinstance(command, Event):
                event_due = getattr(command, 'due_sample', None)
                if event_due is not None:
                    if due_sample is not None and due_sample != event_due:
                        raise ValueError('conflicting due_sample values')
                    if due_sample is None:
                        due_sample = event_due
            return self._timeline.submit(session_id, command, due_sample)

    # -- command handling -------------------------------------------------
    def _drain_batch(self):
        if self.inbox is None:
            return None
        items = self.inbox.drain(max_items=_DRAIN_BATCH)
        if items is None:
            return None
        return list(items)

    def _drop_queued(self):
        """Drop queued commands without touching synth state (bounded work)."""
        if self.inbox is None:
            return 0
        clear_fn = getattr(self.inbox, 'clear', None)
        if clear_fn is not None:
            clear_fn()
            return 0
        total = 0
        while total < _MAX_DRAIN_ITEMS:
            batch = self._drain_batch()
            if not batch:
                break
            total += len(batch)
        return total

    def _reset_duck(self):
        self._duck = 1.0
        self._hold = 0

    def _clear_timeline(self):
        removed = self._timeline.clear()
        self._timeline_cancelled += int(removed)
        return removed

    def _advance_clock(self, n):
        # Externally supplied clocks are owned by the caller (the engine) and
        # must never be advanced by the mixer.
        if self._owns_clock:
            self._clock.advance(int(n))

    def discard_pending(self):
        """Drop queued commands and clear synth/timeline/duck state."""
        with self._lock:
            self._drop_queued()
            self.synth.clear_all()
            self._clear_timeline()
            self._reset_duck()

    def clear(self):
        """Reset inbox, synth, timeline and duck state."""
        self.discard_pending()

    # -- audio thread -----------------------------------------------------
    def _duck_curve(self, n, target):
        """Per-sample exponential approach to *target* within one block."""
        d0 = self._duck
        if n <= 0:
            return np.ones(0, dtype=np.float32)
        tau = _ATTACK_S if target < d0 else _RELEASE_S
        if target == d0:
            return np.full(n, d0, dtype=np.float32)
        if n == HOP:
            decay = self._attack_decay if target < d0 else self._release_decay
        else:
            steps = np.arange(1, n + 1, dtype=np.float64)
            decay = np.exp(-steps / (tau * self._rate))
        curve = target + (d0 - target) * decay
        d_end = float(curve[-1])
        if target >= 1.0 and 1.0 - d_end <= _SNAP_EPS:
            d_end = 1.0
        self._duck = d_end
        return curve.astype(np.float32)

    def _apply_clear(self, session_id, state, cutoff=None):
        """Clear a session's synth state and cancel affected timeline work.

        ``cutoff`` is the admission sequence of a timeline clear/close op, so
        only older pending entries are cancelled.  ``cutoff=None`` marks an
        inbox ASAP clear/close: every pending timeline entry for the session
        was admitted earlier, so all of them are cancelled and all already-due
        ops from this block for the session are skipped via the cutoff map.
        """
        self.synth.clear_session(session_id)
        if cutoff is None:
            removed = self._timeline.clear_session(session_id)
            cutoff = self._timeline.admission_seq + 1
        else:
            removed = self._timeline.cancel_session_before(session_id, cutoff)
        self._timeline_cancelled += int(removed)
        previous = state.cutoffs.get(session_id, -1)
        if cutoff > previous:
            state.cutoffs[session_id] = cutoff
        self._sessions_cleared += 1

    def _apply_event(self, session_id, cmd, at_sample, state):
        if state.events_applied >= _EVENTS_PER_BLOCK:
            self._dropped_events += 1
            self._record_scheduler(dropped_events=1)
            return
        state.events_applied += 1
        if state.event_t0 is None:
            state.event_t0 = time.monotonic()
        self.synth.handle_event(session_id, cmd, at_sample=at_sample)
        self._events += 1

    def _apply_due(self, due, start, state):
        """Apply resolved timeline ops in order; return ``event_t0``.

        ``due`` contains ops for one phase (offset 0 or offset > 0) in
        ``(effective_due, admission_seq)`` order.  Ops cut off by an earlier
        clear/SessionClosed in the same block are skipped and counted as
        ``timeline_cancelled`` without consuming the event cap or touching
        event/layer/dropped counters.
        """
        for op in due:
            if op.late_samples > 0:
                self._record_due_late(op.late_samples)
            sid = op.session_id
            cmd = op.command
            cutoff = state.cutoffs.get(sid)
            if cutoff is not None and op.admission_seq < cutoff:
                self._timeline_cancelled += 1
                continue
            if isinstance(cmd, Control):
                if getattr(cmd, 'op', None) == 'clear':
                    self._apply_clear(
                        sid, state, cutoff=op.admission_seq)
                continue
            if isinstance(cmd, SessionClosed) or cmd is SessionClosed:
                self._apply_clear(sid, state, cutoff=op.admission_seq)
                continue
            if isinstance(cmd, Event):
                self._apply_event(
                    sid, cmd, start + int(op.offset), state)
                continue
            if isinstance(cmd, Layer):
                self.synth.handle_layer(sid, cmd, lease_ms=self.lease_ms)
                self._layers += 1
                continue
        return state.event_t0

    def _apply_batch(self, batch, start, state):
        """Apply inbox commands in drain order during phase 2.

        Events without ``due_sample`` and events already due at ``start`` are
        applied immediately at the block start in drain order.  Future due
        events are submitted to the timeline without being applied yet; a
        full timeline rejects them (counted on the scheduler status without
        consuming the per-block event cap).
        """
        for session_id, cmd in batch:
            if isinstance(cmd, Control):
                if getattr(cmd, 'op', None) == 'clear':
                    self._apply_clear(session_id, state)
                continue
            if isinstance(cmd, SessionClosed) or cmd is SessionClosed:
                self._apply_clear(session_id, state)
                continue
            if isinstance(cmd, Event):
                due = getattr(cmd, 'due_sample', None)
                if due is not None and due > start:
                    if not self._timeline.submit(session_id, cmd, due):
                        self._inbox_due_rejected += 1
                        self._record_scheduler(inbox_due_rejected=1)
                    continue
                if due is not None and due < start:
                    self._inbox_due_late += 1
                    self._inbox_due_late_samples += start - due
                    self._record_due_late(start - due)
                self._apply_event(session_id, cmd, start, state)
                continue
            if isinstance(cmd, Layer):
                self.synth.handle_layer(
                    session_id, cmd, lease_ms=self.lease_ms)
                self._layers += 1
                continue
        return state.event_t0

    def process(self, audio_left, audio_right, enabled=True):
        left = np.asarray(audio_left, dtype=np.float32)
        right = np.asarray(audio_right, dtype=np.float32)
        n = int(left.shape[0]) if left.ndim > 0 else 0

        with self._lock:
            start = int(self._clock.position)
            if not enabled:
                self._drop_queued()
                self.synth.clear_all()
                self._clear_timeline()
                self._reset_duck()
                self._advance_clock(n)
                return (np.zeros_like(left, dtype=np.float32),
                        np.zeros_like(right, dtype=np.float32))

            # Re-align the synth cursor to the shared clock before applying
            # any commands.  An idle/disabled gap has no active state, so the
            # seek succeeds; normal blocks are no-ops.
            self.synth.seek(start)

            # Four-phase block processing:
            # 1. existing timeline ops already due at block start;
            # 2. drain inbox commands (immediate / future submit / clear);
            # 3. resolve timeline ops newly submitted in phase 2;
            # 4. merge phase-1 later ops with phase-3 new due ops.
            end = start + n if n > 0 else start
            due = self._timeline.take_due(start, end)
            at_start = []
            later = []
            for op in due:
                if op.offset == 0:
                    at_start.append(op)
                else:
                    later.append(op)
            batch = self._drain_batch()

            state = _BlockState()
            event_t0 = None
            if at_start:
                event_t0 = self._apply_due(at_start, start, state)
            if batch:
                event_t0 = self._apply_batch(batch, start, state)
            new_due = self._timeline.take_due(start, end)
            pending_later = later
            if new_due:
                pending_later = sorted(
                    later + new_due,
                    key=lambda op: (op.effective_due, op.admission_seq))
            if pending_later:
                event_t0 = self._apply_due(pending_later, start, state)

            if n <= 0:
                self._advance_clock(0)
                return (np.zeros_like(left, dtype=np.float32),
                        np.zeros_like(right, dtype=np.float32))

            voices_before = bool(self.synth.has_active_voices())
            el, er = self.synth.render_at(start, n)
            el = np.asarray(el, dtype=np.float32)
            er = np.asarray(er, dtype=np.float32)
            if event_t0 is not None:
                self._latency_ms.append(
                    max(0.0, (time.monotonic() - event_t0) * 1000.0))

            layers_active = bool(self.synth.has_active_layers())
            voices_active = bool(self.synth.has_active_voices())
            event_output = False
            if not voices_before and not voices_active and not layers_active:
                event_output = bool(np.any(el) or np.any(er))
            # A nonzero event layer with no active layer may be the last block of a
            # voice; keep the event hold/release window alive for it.
            voice_active = voices_before or voices_active or (event_output and not layers_active)
            hold_active = voice_active or self._hold > 0

            if voice_active:
                self._hold = self._hold_samples
            elif self._hold > 0:
                self._hold = max(0, self._hold - n)

            if layers_active:
                target = _LAYER_DUCK
            elif hold_active:
                target = _EVENT_DUCK
            else:
                target = 1.0

            if target >= 1.0 and self._duck >= 1.0 and not (layers_active or hold_active):
                # Idle: preserve the legacy audio path bit-for-bit.
                self._advance_clock(n)
                return left, right

            curve = self._duck_curve(n, target)
            if curve.ndim == 1 and left.ndim > 1:
                curve = curve.reshape((-1,) + (1,) * (left.ndim - 1))
            mix_l = np.multiply(left, curve)
            mix_r = np.multiply(right, curve)
            np.add(mix_l, el, out=mix_l)
            np.add(mix_r, er, out=mix_r)
            np.divide(mix_l, _CEIL, out=mix_l)
            np.divide(mix_r, _CEIL, out=mix_r)
            np.tanh(mix_l, out=mix_l)
            np.tanh(mix_r, out=mix_r)
            np.multiply(mix_l, _CEIL, out=mix_l)
            np.multiply(mix_r, _CEIL, out=mix_r)
            np.nan_to_num(mix_l, copy=False, nan=0.0, posinf=_CEIL, neginf=-_CEIL)
            np.nan_to_num(mix_r, copy=False, nan=0.0, posinf=_CEIL, neginf=-_CEIL)
            self._advance_clock(n)
            return mix_l.astype(np.float32, copy=False), mix_r.astype(np.float32, copy=False)

    def status(self):
        with self._lock:
            inbox_dropped = getattr(self.inbox, 'dropped', 0) if self.inbox is not None else 0
            samples = sorted(self._latency_ms)
            if samples:
                def pct(p):
                    idx = min(len(samples) - 1,
                              max(0, int(round((len(samples) - 1) * p))))
                    return round(samples[idx], 3)
                lat = {'latency_p50_ms': pct(0.5),
                       'latency_p95_ms': pct(0.95),
                       'latency_samples': len(samples)}
            else:
                lat = {'latency_p50_ms': None, 'latency_p95_ms': None,
                       'latency_samples': 0}
            tl_stats = self._timeline.stats()
            late = int(tl_stats['late']) + int(self._inbox_due_late)
            late_samples = (int(tl_stats['late_samples'])
                            + int(self._inbox_due_late_samples))
            rejected_capacity = int(tl_stats['rejected_capacity'])
            result = {
                'events': self._events,
                'layers': self._layers,
                'dropped_events': self._dropped_events,
                'inbox_dropped': int(inbox_dropped),
                'sessions_cleared': self._sessions_cleared,
                'duck': float(self._duck),
                'synth': self.synth.status(),
                'sample_pos': int(self._clock.position),
                'timeline_pending': int(tl_stats['pending']),
                'timeline_late': late,
                'timeline_late_samples': late_samples,
                'timeline_rejected_capacity': rejected_capacity,
                'timeline_cancelled': int(self._timeline_cancelled),
                **lat,
            }
            if self._scheduler_enabled:
                result['due_scheduler'] = {
                    'inbox_due_rejected': int(self._inbox_due_rejected),
                    'timeline_rejected_capacity': rejected_capacity,
                    'late': late,
                    'late_samples': late_samples,
                    'dropped': int(self._dropped_events),
                }
            return result
