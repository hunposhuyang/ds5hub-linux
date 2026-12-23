"""Host haptic mixer: blend host event layers into system audio with ducking.

The audio thread feeds 480-sample stereo blocks through :meth:`HapticMixer.process`.
Pending protocol commands are drained from the inbox, applied to the haptic synth,
and the resulting event-layer output is mixed on top of the (optionally ducked)
system audio. Sustained layers pull the audio bed far down; transient events duck
it moderately and hold briefly in their release window.
"""
from __future__ import annotations

import threading
import time
from collections import deque

import numpy as np

from .event_proto import Event, Layer, Control, SessionClosed, LEASE_MS
from .event_synth import HapticSynth, HOP, RATE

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


class HapticMixer:
    """Mix synthetic haptic events into system audio (audio-thread owned)."""

    def __init__(self, inbox=None, synth=None, lease_ms=LEASE_MS):
        self.inbox = inbox
        self.synth = synth if synth is not None else HapticSynth()
        self.lease_ms = int(lease_ms)
        self._lock = threading.RLock()
        self._duck = 1.0
        self._hold = 0
        self._hold_samples = max(1, int(round(_HOLD_S * RATE)))
        self._events = 0
        self._layers = 0
        self._sessions_cleared = 0
        self._dropped_events = 0
        self._latency_ms = deque(maxlen=64)
        steps = np.arange(1, HOP + 1, dtype=np.float64)
        self._attack_decay = np.exp(-steps / (_ATTACK_S * RATE))
        self._release_decay = np.exp(-steps / (_RELEASE_S * RATE))

    @property
    def duck(self) -> float:
        with self._lock:
            return float(self._duck)

    def set_inbox(self, inbox):
        with self._lock:
            self.inbox = inbox

    # -- command handling -------------------------------------------------
    def _apply_command(self, session_id, cmd):
        if isinstance(cmd, Control):
            if getattr(cmd, 'op', None) == 'clear':
                self.synth.clear_session(session_id)
                self._sessions_cleared += 1
            return
        if isinstance(cmd, SessionClosed) or cmd is SessionClosed:
            self.synth.clear_session(session_id)
            self._sessions_cleared += 1
            return
        if isinstance(cmd, Event):
            self.synth.handle_event(session_id, cmd)
            self._events += 1
            return
        if isinstance(cmd, Layer):
            self.synth.handle_layer(session_id, cmd, lease_ms=self.lease_ms)
            self._layers += 1
            return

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

    def discard_pending(self):
        """Drop queued commands and clear synth/duck state (no stale playback)."""
        with self._lock:
            self._drop_queued()
            self.synth.clear_all()
            self._reset_duck()

    def clear(self):
        """Reset inbox, synth and duck state."""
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
            decay = np.exp(-steps / (tau * RATE))
        curve = target + (d0 - target) * decay
        d_end = float(curve[-1])
        if target >= 1.0 and 1.0 - d_end <= _SNAP_EPS:
            d_end = 1.0
        self._duck = d_end
        return curve.astype(np.float32)

    def process(self, audio_left, audio_right, enabled=True):
        left = np.asarray(audio_left, dtype=np.float32)
        right = np.asarray(audio_right, dtype=np.float32)
        n = int(left.shape[0]) if left.ndim > 0 else 0

        with self._lock:
            if not enabled:
                self._drop_queued()
                self.synth.clear_all()
                self._reset_duck()
                return (np.zeros_like(left, dtype=np.float32),
                        np.zeros_like(right, dtype=np.float32))

            # Drain and apply protocol commands before rendering this block.
            # Layers/control are applied immediately; event rendering is capped
            # per block so a burst can never overrun the 10 ms audio budget.
            batch = self._drain_batch()
            events_applied = 0
            event_t0 = None
            if batch:
                for session_id, cmd in batch:
                    if isinstance(cmd, Event):
                        if events_applied >= _EVENTS_PER_BLOCK:
                            self._dropped_events += 1
                            continue
                        events_applied += 1
                        if event_t0 is None:
                            event_t0 = time.monotonic()
                        self._apply_command(session_id, cmd)
                    else:
                        self._apply_command(session_id, cmd)

            if n <= 0:
                return (np.zeros_like(left, dtype=np.float32),
                        np.zeros_like(right, dtype=np.float32))

            voices_before = bool(self.synth.has_active_voices())
            el, er = self.synth.process(n)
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
            return {
                'events': self._events,
                'layers': self._layers,
                'dropped_events': self._dropped_events,
                'inbox_dropped': int(inbox_dropped),
                'sessions_cleared': self._sessions_cleared,
                'duck': float(self._duck),
                'synth': self.synth.status(),
                **lat,
            }
