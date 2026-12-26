"""Pure PipeWire monitor tap session ownership.

The session is the single owner of the monitor capture state: active/error
status, actual capture mode, resolved target, channel count, legacy captured
routing default, retry throttle, tap instance and stale-tap cleanup.

The Engine supplies every external dependency through explicit provider ports
(backend, sink, routing observer, telemetry, tuning, clock, audio readiness,
status sink).  Policy resolution stays in :mod:`ds5.audio_capture`; this module
never duplicates the policy matrix.

Lock protocol (shared with the Engine):

* ``_audio_io_lock`` is always acquired before the session state lock.
* Backend/tap I/O and ``tap.close()`` never run while holding the state lock.
* ``read_block`` is called by the audio thread while it holds
  ``_audio_io_lock``; it only snapshots the tap reference under the state lock,
  then reads the stable reference outside it.
* Stale taps from ``read_block`` are queued and closed by ``close_pending``
  outside ``_audio_io_lock``; other stale/swap paths close outside all locks.
"""
from __future__ import annotations

from dataclasses import dataclass
import threading
import time
import types

from . import audio_capture

_UNSET = object()
_ANY = object()
CAPABILITY_RETRY_DELAY = 5.0
OPEN_FAILURE_RETRY_DELAY = 3.0
DEFAULT_CHANNELS = 2
_BACKEND_UNREADY = '音频后端未就绪'
_MONITOR_UNAVAILABLE = '系统音频监听不可用'


@dataclass(frozen=True)
class MonitorSnapshot:
    """Read-only state snapshot of the monitor capture session."""

    active: bool = False
    mode: str = ''
    target: str = ''
    channels: int = DEFAULT_CHANNELS
    captured_default: str = ''
    retry_at: float = 0.0
    error: str | None = None


class MonitorSession:
    """Own the monitor tap lifecycle, policy open/refresh and stale cleanup."""

    def __init__(self, *, audio_io_lock=None, backend_provider=None,
                 sink_provider=None, routing_default_observer=None,
                 current_default_provider=None, telemetry=None,
                 tuning_provider=None, clock=None,
                 audio_running_predicate=None, status_sink=None):
        self._audio_io_lock = (
            audio_io_lock if audio_io_lock is not None
            else threading.RLock())
        self._lock = threading.RLock()
        self._backend_provider = backend_provider or (lambda: None)
        self._sink_provider = sink_provider or (lambda: None)
        self._routing_default_observer = routing_default_observer
        self._current_default_provider = current_default_provider
        self._telemetry = telemetry
        self._tuning_provider = tuning_provider or (lambda: None)
        self._clock = clock or time.monotonic
        self._audio_running_predicate = audio_running_predicate
        self._status_sink = status_sink
        self._tap = None
        self._active = False
        self._mode = ''
        self._target = ''
        self._channels = DEFAULT_CHANNELS
        self._captured_default = ''
        self._retry_at = 0.0
        self._error = None
        self._pending_close = []

    # ---------- read-only state ----------
    @property
    def audio_io_lock(self):
        return self._audio_io_lock

    def status(self):
        """Return an immutable snapshot of the owned monitor state."""
        with self._lock:
            return MonitorSnapshot(
                active=self._active,
                mode=self._mode,
                target=self._target,
                channels=self._channels,
                captured_default=self._captured_default,
                retry_at=self._retry_at,
                error=self._error,
            )

    def tap_snapshot(self):
        """Return the current stable tap reference (or None)."""
        with self._lock:
            return self._tap

    # ---------- dependency ports ----------
    def _backend(self):
        provider = self._backend_provider
        try:
            return provider() if callable(provider) else provider
        except Exception:
            return None

    def _sink(self):
        provider = self._sink_provider
        try:
            return provider() if callable(provider) else provider
        except Exception:
            return None

    def _tuning(self):
        provider = self._tuning_provider
        try:
            return provider() if callable(provider) else provider
        except Exception:
            return None

    def _resolve_telemetry(self):
        telemetry = self._telemetry
        if isinstance(telemetry, (
                types.FunctionType, types.MethodType,
                types.BuiltinFunctionType)):
            try:
                return telemetry()
            except Exception:
                return None
        return telemetry

    def _audio_ready(self):
        predicate = self._audio_running_predicate
        if predicate is None:
            return True
        if callable(predicate):
            try:
                return bool(predicate())
            except Exception:
                return False
        is_set = getattr(predicate, 'is_set', None)
        if callable(is_set):
            try:
                return bool(is_set())
            except Exception:
                return False
        return bool(predicate)

    def _status_map(self):
        sink = self._status_sink
        if sink is None:
            return None
        if callable(sink):
            try:
                return sink()
            except Exception:
                return None
        return sink

    def _publish_status(self, *, active=_UNSET, error=_UNSET):
        status = self._status_map()
        if status is None:
            return
        try:
            if active is not _UNSET:
                status['monitor'] = bool(active)
            if error is not _UNSET:
                status['monitor_error'] = error
        except Exception:
            pass

    def _clear_tap_error_status(self):
        status = self._status_map()
        if status is None:
            return
        try:
            if str(status.get('error', '')).startswith('tap:'):
                status['error'] = None
        except Exception:
            pass

    def _call_routing_observer(self, backend, *, wait):
        observer = self._routing_default_observer
        if observer is None:
            return None
        try:
            return observer(backend, wait=wait)
        except TypeError:
            try:
                return observer(backend, wait)
            except TypeError:
                try:
                    return observer(backend)
                except TypeError:
                    return observer()

    @staticmethod
    def _extract_default(snapshot):
        if snapshot is None:
            return ''
        if isinstance(snapshot, str):
            return snapshot
        try:
            value = getattr(snapshot, 'default_sink', '')
        except Exception:
            value = ''
        if value is None:
            return ''
        return value if isinstance(value, str) else str(value)

    @staticmethod
    def _snapshot_is_fresh(snapshot):
        if snapshot is None:
            return False
        if isinstance(snapshot, str):
            return True
        try:
            return bool(getattr(snapshot, 'fresh', False))
        except Exception:
            return False

    def _current_routing_default(self, backend):
        provider = self._current_default_provider
        if provider is not None:
            try:
                return self._extract_default(provider(backend))
            except Exception:
                return ''
        try:
            snapshot = self._call_routing_observer(backend, wait=False)
            return self._extract_default(snapshot)
        except Exception:
            return ''

    # ---------- tap / stale helpers ----------
    @staticmethod
    def _is_tap_alive(tap):
        if tap is None:
            return False
        try:
            return bool(getattr(tap, 'active', True))
        except Exception:
            return False

    @staticmethod
    def _safe_close(tap):
        if tap is None:
            return
        try:
            tap.close()
        except Exception:
            pass

    def _attach_telemetry(self, tap):
        setter = getattr(tap, 'set_telemetry', None)
        if not callable(setter):
            return
        try:
            setter(self._resolve_telemetry())
        except Exception:
            pass

    def _detach_tap_rule_locked(self, *, expected=_ANY, require_dead=True):
        with self._lock:
            current = self._tap
            if expected is not _ANY and current is not expected:
                return None, False
            if current is None:
                return None, False
            alive = self._is_tap_alive(current)
            if require_dead and alive:
                return None, True
            self._tap = None
            return current, alive

    def _detach_stale_tap(self, *, expected=_ANY, require_dead=True):
        """Single stale/expected tap removal rule.

        Returns ``(removed_tap, alive)``.  With *expected* set, only that
        exact current tap is considered; with *require_dead* false an explicit
        expected tap is detached regardless of its ``active`` flag.
        """
        with self._audio_io_lock:
            return self._detach_tap_rule_locked(
                expected=expected, require_dead=require_dead)

    def _current_tap_state(self):
        with self._lock:
            tap = self._tap
        return tap, self._is_tap_alive(tap)

    def _swap_tap(self, tap):
        with self._audio_io_lock:
            with self._lock:
                old = self._tap
                self._tap = tap
        if old is not None and old is not tap:
            self._safe_close(old)
        return old

    def swap_tap(self, tap):
        """Install *tap* (closing the previous one outside all locks)."""
        return self._swap_tap(tap)

    def close_pending(self):
        """Close stale taps detached by :meth:`read_block` outside locks."""
        if not self._pending_close:
            return
        with self._lock:
            pending = self._pending_close
            self._pending_close = []
        for tap in pending:
            self._safe_close(tap)

    # ---------- open / failure ----------
    def _fail_capability(self, reason, now):
        self._swap_tap(None)
        error = str(reason) if reason else _MONITOR_UNAVAILABLE
        with self._lock:
            self._active = False
            self._mode = ''
            self._target = ''
            self._channels = DEFAULT_CHANNELS
            self._captured_default = ''
            self._error = error
            self._retry_at = now + CAPABILITY_RETRY_DELAY
        self._publish_status(active=False, error=error)
        return False

    def _handle_open_failure(self, exc, now):
        stale, alive = self._detach_stale_tap(require_dead=True)
        if stale is not None:
            self._safe_close(stale)
        error = str(exc)
        with self._lock:
            if not alive:
                self._active = False
                self._mode = ''
                self._target = ''
                self._channels = DEFAULT_CHANNELS
                self._captured_default = ''
            self._error = error
            self._retry_at = now + OPEN_FAILURE_RETRY_DELAY
        if not alive:
            self._publish_status(active=False, error=error)
        else:
            self._publish_status(error=error)
        return False

    def _mark_success(self, *, mode, target, channels, captured_default):
        with self._lock:
            self._active = True
            self._mode = mode
            self._target = target
            self._channels = channels
            self._captured_default = captured_default
            self._error = None
            self._retry_at = 0.0
        self._publish_status(active=True, error=None)
        self._clear_tap_error_status()

    def _ensure_legacy(self, backend, tuning, now):
        cap = backend.capability('monitor')
        if not getattr(cap, 'ok', False):
            return self._fail_capability(
                getattr(cap, 'reason', None) or _MONITOR_UNAVAILABLE, now)
        try:
            tap = backend.open_monitor(self._sink())
        except Exception as exc:
            return self._handle_open_failure(exc, now)
        default = self._current_routing_default(backend)
        self._attach_telemetry(tap)
        self._swap_tap(tap)
        channels = int(getattr(tap, 'channels', DEFAULT_CHANNELS))
        self._mark_success(
            mode='legacy', target=default, channels=channels,
            captured_default=default)
        return True

    def _ensure_policy(self, backend, tuning, policy, now):
        cap = backend.monitor_policy_capability(policy)
        if not getattr(cap, 'ok', False):
            return self._fail_capability(
                getattr(cap, 'reason', None) or _MONITOR_UNAVAILABLE, now)
        routing_default = ''
        if policy in ('pulse', 'auto'):
            try:
                snapshot = self._call_routing_observer(backend, wait=True)
                routing_default = self._extract_default(snapshot)
            except Exception:
                routing_default = ''
        try:
            tap = backend.open_monitor_policy(
                self._sink(), policy=policy, tuning=tuning,
                default_sink=routing_default)
        except Exception as exc:
            return self._handle_open_failure(exc, now)
        self._attach_telemetry(tap)
        self._swap_tap(tap)
        raw_mode = getattr(tap, 'capture_mode', 'legacy')
        mode = raw_mode if isinstance(raw_mode, str) else ''
        raw_target = getattr(tap, 'target', '')
        target = str(raw_target) if raw_target else ''
        channels = int(getattr(tap, 'channels', DEFAULT_CHANNELS))
        self._mark_success(
            mode=mode, target=target, channels=channels,
            captured_default='')
        return True

    def ensure(self, force=False):
        """Open the monitor tap if needed (replaces ``_try_open_monitor``)."""
        backend = self._backend()
        if backend is None:
            error = _BACKEND_UNREADY
            with self._lock:
                self._active = False
                self._error = error
            self._publish_status(active=False, error=error)
            return False
        now = self._clock()
        with self._lock:
            retry_at = self._retry_at
        if not force and now < retry_at:
            return False
        tuning = self._tuning()
        policy = (getattr(tuning, 'capture_policy', 'legacy')
                  if tuning is not None else 'legacy')
        has_policy = (
            callable(getattr(backend, 'monitor_policy_capability', None))
            and callable(getattr(backend, 'open_monitor_policy', None)))
        if policy == 'legacy' or not has_policy:
            return self._ensure_legacy(backend, tuning, now)
        return self._ensure_policy(backend, tuning, policy, now)

    # ---------- refresh ----------
    def _refresh_legacy(self, backend, tuning):
        snapshot = self._call_routing_observer(backend, wait=False)
        if not self._snapshot_is_fresh(snapshot):
            return
        default = self._extract_default(snapshot)
        cap = backend.capability('monitor')
        if not getattr(cap, 'ok', False):
            with self._lock:
                has_state = self._active or self._tap is not None
            if has_state:
                self.ensure(force=True)
            return
        tap, alive = self._current_tap_state()
        from . import audio as audio_mod
        try:
            plan = audio_mod.resolve_monitor_plan(
                self._sink(), default, backend.sink_channels)
            want_channels = plan.channels
        except Exception:
            want_channels = 0
        with self._lock:
            captured_default = self._captured_default
            channels = self._channels
        if (alive and default == captured_default
                and want_channels == channels):
            return
        if tap is not None and not alive:
            stale, _ = self._detach_stale_tap(expected=tap)
            if stale is not None:
                self._safe_close(stale)
            with self._lock:
                self._active = False
            self._publish_status(active=False)
        self.ensure()

    def _refresh_policy(self, backend, tuning, policy):
        with self._lock:
            mode = self._mode or ''
        if mode not in ('pulse', 'pipewire'):
            if policy in ('pulse', 'pipewire'):
                mode = policy
            else:
                self.ensure()
                return
        from . import audio as audio_mod
        if mode == 'pulse':
            routing_default = ''
            try:
                snapshot = self._call_routing_observer(backend, wait=False)
                routing_default = self._extract_default(snapshot)
            except Exception:
                routing_default = ''
            target = audio_capture.resolve_monitor_target(
                'pulse', tuning, engine_sink=self._sink(),
                routing_default=routing_default)
            try:
                plan = audio_capture.resolve_capture_monitor_plan(
                    target,
                    sink_channels_fn=audio_mod.pulse_sink_channels)
                want_channels = plan.channels
            except Exception:
                want_channels = 0
        else:
            try:
                pw_default = audio_mod.pw_default_sink()
            except Exception:
                pw_default = None
            target = audio_capture.resolve_monitor_target(
                'pipewire', tuning, engine_sink=self._sink(),
                pw_default=pw_default)
            try:
                plan = audio_capture.monitor_plan_for_mode(
                    'pipewire', target)
                want_channels = plan.channels
            except Exception:
                want_channels = None
        tap, alive = self._current_tap_state()
        with self._lock:
            current_target = self._target
            current_channels = self._channels
        if (alive and target == current_target
                and want_channels == current_channels):
            return
        if tap is not None and not alive:
            stale, _ = self._detach_stale_tap(expected=tap)
            if stale is not None:
                self._safe_close(stale)
            with self._lock:
                self._active = False
            self._publish_status(active=False)
        self.ensure()

    def refresh(self):
        """Reopen on target/channels change or stale tap (replaces refresh)."""
        backend = self._backend()
        if backend is None:
            return
        if not self._audio_ready():
            return
        tuning = self._tuning()
        policy = (getattr(tuning, 'capture_policy', 'legacy')
                  if tuning is not None else 'legacy')
        has_policy = (
            callable(getattr(backend, 'monitor_policy_capability', None))
            and callable(getattr(backend, 'open_monitor_policy', None)))
        if policy == 'legacy' or not has_policy:
            self._refresh_legacy(backend, tuning)
        else:
            self._refresh_policy(backend, tuning, policy)

    # ---------- audio-thread read / lifecycle ----------
    def read_block(self, frames, timeout=0.012):
        """Read one block from the stable tap reference.

        Called by the audio thread while it holds ``audio_io_lock``.  On a
        read exception the current tap is detached, the monitor error/status
        is updated, and the stale tap is queued for :meth:`close_pending`
        (which the caller runs after releasing ``audio_io_lock``).
        """
        with self._lock:
            tap = self._tap
        if tap is None:
            return None
        try:
            return tap.read(frames, timeout=timeout)
        except Exception as exc:
            # The audio thread already holds audio_io_lock (the Engine lock
            # ordering guarantees serialization with swap/detach); only the
            # session state lock is needed to detach this exact tap.
            stale, _ = self._detach_tap_rule_locked(
                expected=tap, require_dead=False)
            if stale is None:
                return None
            error = str(exc)
            with self._lock:
                self._active = False
                self._error = error
                self._pending_close.append(stale)
            self._publish_status(active=False, error=error)
            return None

    def detach(self):
        """Detach and return the current tap for the Engine to close."""
        with self._audio_io_lock:
            with self._lock:
                tap = self._tap
                self._tap = None
                self._active = False
        self._publish_status(active=False)
        return tap

    def reset(self):
        """Clear all owned state (caller detaches/closes taps separately)."""
        with self._audio_io_lock:
            with self._lock:
                self._tap = None
                self._active = False
                self._mode = ''
                self._target = ''
                self._channels = DEFAULT_CHANNELS
                self._captured_default = ''
                self._retry_at = 0.0
                self._error = None
        self._publish_status(active=False, error=None)

    def reset_retry(self):
        """Clear the open-failure retry throttle."""
        with self._lock:
            self._retry_at = 0.0


__all__ = [
    'CAPABILITY_RETRY_DELAY',
    'OPEN_FAILURE_RETRY_DELAY',
    'MonitorSnapshot',
    'MonitorSession',
]
