"""Engine-side output ownership and control session (ADR-0013).

This module deepens the control-arbiter boundary previously spread across
``Engine``.  It owns:

* coordinator selection and switching (Engine-owned USB hidraw coordinator or
  Bridge/BT backend coordinator through an explicit adapter port),
* the single speaker claim slot and its owning coordinator (including
  cross-coordinator migration/release),
* observe-mode app-intent recording (USB local intent and virtual-USB bridge
  notification),
* lazy ControlTaskScheduler binding, reconciliation, shutdown and the fixed
  task-status projection,
* close/replace release ordering (scheduler shutdown, USB coordinator
  ``release_all(max_attempts=2, retry_delay_ms=5)``, then a distinct Bridge
  coordinator release),
* fixed-schema control/task snapshots with their exact key order.

Frozen contracts from ADR-0013 (ControlSink / ControlCoordinator /
ControlTaskScheduler interfaces, 5-key control snapshot, task status schema,
default ``off`` mode, bounded release retries and idempotent close) are
preserved.  No schema keys, wire fields, config defaults or CLI options are
added here.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Protocol

from . import control_sink, control_tasks, hidproto, triggers

SPEAKER_CLAIM_FIELDS = (
    control_sink.HEADPHONE_VOLUME,
    control_sink.SPEAKER_VOLUME,
    control_sink.AUDIO_CONTROL,
    control_sink.AUDIO_CONTROL2,
)

CONTROL_SNAPSHOT_KEYS = (
    'mode',
    'claims',
    'foreign_write_conflicts',
    'pending_unreleased',
    'release_failures',
)

CONTROL_TASK_COUNTER_KEYS = (
    'started', 'cancelled', 'finished', 'writes', 'releases',
    'release_failures', 'stale_claims',
)

CONTROL_TASK_STATUS_KEYS = (
    'available', 'enabled', 'mode', 'active_tasks', 'pending_release',
    'errors', 'last_error_code', 'counters',
)

CONTROL_MODES = ('off', 'observe', 'enforce')

_UNSET = object()


def _normalize_mode(mode):
    if mode not in CONTROL_MODES:
        return 'off'
    return mode


def default_control_snapshot(mode='off'):
    """Return a fresh fixed-schema control ownership snapshot."""
    return {
        'mode': _normalize_mode(mode),
        'claims': [],
        'foreign_write_conflicts': {},
        'pending_unreleased': [],
        'release_failures': [],
    }


def default_control_task_status(mode='off'):
    """Return a fresh fixed-schema zero control-task status mapping."""
    mode = _normalize_mode(mode)
    return {
        'available': False,
        'enabled': False,
        'mode': mode,
        'active_tasks': [],
        'pending_release': [],
        'errors': 0,
        'last_error_code': '',
        'counters': {key: 0 for key in CONTROL_TASK_COUNTER_KEYS},
    }


def _finite_float(value, default=0.0):
    if isinstance(value, bool):
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return number if math.isfinite(number) else float(default)


def _safe_attr(obj, name, default=None):
    if obj is None:
        return default
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _resolve_provider(provider):
    if provider is None:
        return None
    if callable(provider):
        try:
            return provider()
        except Exception:
            return None
    return provider


# ---------------------------------------------------------------------------
# Explicit coordinator / bridge ports
# ---------------------------------------------------------------------------


class ControlCoordinatorPort(Protocol):
    """Structural coordinator port aligned with ControlCoordinator.

    Existing :class:`ds5.control_sink.ControlCoordinator` instances implement
    this surface directly; tests may inject deterministic fakes with only the
    subset they exercise.
    """

    mode: str

    def claim(self, fields, owner: str = 'app'): ...

    def write(self, claim, values, valid_flags=None) -> bool: ...

    def release(self, claim) -> bool: ...

    def release_all(self, max_attempts: int = 2,
                    retry_delay_ms: float = 5): ...

    def release_pending(self, max_attempts: int = 2,
                        retry_delay_ms: float = 5): ...

    def snapshot(self) -> dict: ...

    def claim_active(self, claim) -> bool: ...

    def record_foreign_write_conflict(self, field: str,
                                      count: int = 1) -> None: ...

    def record_foreign_write_conflicts(self, fields,
                                       count: int = 1) -> None: ...


class BridgeControlPort(Protocol):
    """Port for the Bridge/BT control coordinator, snapshot and intent note."""

    def coordinator(self): ...

    def snapshot(self): ...

    def note_app_control_write(self, fields, values, valid_flags): ...


class UsbHidrawControlAdapter:
    """Enforce-only USB hidraw coordinator factory adapter.

    Creates a fresh per-device-session ``ControlCoordinator`` backed by a
    ``HidrawControlSink``.  The session only invokes it for enforced,
    non-virtual USB devices.
    """

    mode = 'enforce'

    def create(self, link):
        return control_sink.ControlCoordinator(
            control_sink.HidrawControlSink(link), mode='enforce')

    def __call__(self, link):
        return self.create(link)


class BridgeControlAdapter:
    """Adapter wrapping a Bridge/BridgeBackend control surface.

    All attribute probing for ``control_coordinator``, ``control_snapshot``,
    ``control_status`` and ``note_app_control_write`` lives here so Engine and
    ControlSession never probe bridge attributes by name.
    """

    def __init__(self, bridge=None, *, bridge_provider=None):
        if bridge_provider is None:
            bridge_provider = lambda: bridge  # noqa: E731
        self._bridge_provider = bridge_provider

    def bridge(self):
        provider = self._bridge_provider
        if provider is None:
            return None
        if callable(provider):
            try:
                return provider()
            except Exception:
                return None
        return provider

    def coordinator(self):
        bridge = self.bridge()
        if bridge is None:
            return None
        try:
            return getattr(bridge, 'control_coordinator', None)
        except Exception:
            return None

    def snapshot(self):
        bridge = self.bridge()
        if bridge is None:
            return None
        for name in ('control_snapshot', 'control_status'):
            try:
                getter = getattr(bridge, name, None)
            except Exception:
                getter = None
            if not callable(getter):
                continue
            try:
                snapshot = getter()
            except Exception:
                snapshot = None
            if isinstance(snapshot, dict):
                return snapshot
        return None

    def note_app_control_write(self, fields, values, valid_flags):
        bridge = self.bridge()
        if bridge is None:
            return None
        try:
            note = getattr(bridge, 'note_app_control_write', None)
        except Exception:
            return None
        if not callable(note):
            return None
        try:
            return note(fields, values, valid_flags)
        except Exception:
            return None


def _as_bridge_port(value):
    if value is None:
        return None
    try:
        if isinstance(value, BridgeControlAdapter):
            return value
        has_coord_method = callable(getattr(value, 'coordinator', None))
        has_snap_method = callable(getattr(value, 'snapshot', None))
        if has_coord_method and has_snap_method:
            return value
        has_bridge_surface = (
            callable(getattr(value, 'control_snapshot', None))
            or callable(getattr(value, 'control_status', None))
            or hasattr(value, 'control_coordinator'))
        if has_bridge_surface:
            return BridgeControlAdapter(value)
        if has_coord_method or has_snap_method:
            return value
    except Exception:
        return None
    return BridgeControlAdapter(value)


# ---------------------------------------------------------------------------
# Observe-mode link wrapper
# ---------------------------------------------------------------------------


class ObservedLink:
    """Delegating :class:`PadLink` wrapper recording app control intent.

    Installed only for ``control_arbiter_mode='observe'``.  Every attribute
    and method is delegated to the wrapped link; ``send_output`` records the
    app's control fields/values/valid flags before forwarding the exact same
    call unchanged.  ``write`` is forwarded untouched and never interpreted
    as app control intent.  Recording failures are isolated so output bytes
    and timing are never affected.
    """

    def __init__(self, link, sink):
        object.__setattr__(self, '_link', link)
        object.__setattr__(self, '_sink', sink)

    def __getattr__(self, name):
        return getattr(self._link, name)

    def __setattr__(self, name, value):
        if name in ('_link', '_sink'):
            object.__setattr__(self, name, value)
        else:
            setattr(self._link, name, value)

    def write(self, data):
        return self._link.write(data)

    def _record_intent(self, fields):
        try:
            sink = self._sink
            if sink is None:
                return
            raw = bytes(hidproto.usb_output(**fields))
            common = raw[1:1 + hidproto.COMMON_SIZE]
            present = control_sink.valid_fields_in_common(common)
            if not present:
                return
            values = {
                field: control_sink.read_field_from_common(common, field)
                for field in present
            }
            valid_flags = {
                'valid_flag0': common[0],
                'valid_flag1': common[1],
                'valid_flag2': common[38],
            }
            dev = getattr(self._link, 'dev', None)
            virtual = bool(getattr(dev, 'virtual', False))
            handler = getattr(sink, 'on_app_intent', None)
            if callable(handler):
                handler(present, values, valid_flags, virtual=virtual)
                return
            # Legacy Engine-like sink compatibility.
            if virtual:
                bridge = None
                getter = getattr(sink, '_current_bridge', None)
                if callable(getter):
                    try:
                        bridge = getter()
                    except Exception:
                        bridge = None
                note = getattr(bridge, 'note_app_control_write', None)
                if callable(note):
                    try:
                        note(sorted(present), values, valid_flags)
                    except Exception:
                        pass
            else:
                recorder = getattr(sink, '_record_usb_observed_app', None)
                if callable(recorder):
                    recorder(present, values, valid_flags)
        except Exception:
            pass

    def send_output(self, **fields):
        self._record_intent(fields)
        return self._link.send_output(**fields)


# ---------------------------------------------------------------------------
# Close release helpers
# ---------------------------------------------------------------------------


def _release_report_failed(report):
    if report is None:
        return False
    if isinstance(report, bool):
        return not report
    try:
        return int(getattr(report, 'failed', 0)) > 0
    except Exception:
        return bool(getattr(report, 'failed', False))


def _task_start_result_dict(result):
    as_dict = getattr(result, 'as_dict', None)
    if callable(as_dict):
        try:
            data = as_dict()
        except Exception:
            data = None
        if isinstance(data, dict):
            ok = bool(data.get('ok', getattr(result, 'ok', False)))
            task_id = (data.get(
                'task_id', getattr(result, 'task_id', '')) or None)
            error = (data.get(
                'error', data.get(
                    'error_code', getattr(result, 'error_code', '')))
                or None)
            message = (data.get(
                'message', data.get(
                    'error_message',
                    getattr(result, 'error_message', ''))) or '')
            return {
                'ok': ok,
                'task_id': task_id,
                'error': error,
                'message': str(message),
            }
    ok = bool(getattr(result, 'ok', False))
    task_id = getattr(result, 'task_id', '') or None
    error = getattr(result, 'error_code', '') or None
    message = getattr(result, 'error_message', '') or ''
    return {
        'ok': ok,
        'task_id': task_id,
        'error': error,
        'message': str(message),
    }


def _default_trigger_sink(link):
    if link is None:
        return
    off = triggers.effect_off()
    link.send_output(right_effect=off, left_effect=off)


# ---------------------------------------------------------------------------
# ControlSession
# ---------------------------------------------------------------------------


class ControlSession:
    """Own Engine-side control ownership, claims, scheduler and release order."""

    def __init__(self, *, config_port=None, status_sink=None, error_sink=None,
                 clock=None, link_provider=None, bridge_port_provider=None,
                 usb_coordinator_factory=None, scheduler_factory=None,
                 trigger_sink=None):
        self._config_port = config_port
        self._status_sink = status_sink
        self._error_sink = error_sink
        self._clock = clock if callable(clock) else time.monotonic
        self._link_provider = link_provider
        self._bridge_port_provider = bridge_port_provider
        self._usb_coordinator_factory = (
            usb_coordinator_factory
            if usb_coordinator_factory is not None
            else UsbHidrawControlAdapter())
        self._scheduler_factory = scheduler_factory
        self._trigger_sink = (
            trigger_sink if trigger_sink is not None
            else _default_trigger_sink)
        self._lock = threading.RLock()
        self._usb_coordinator = None
        self._claim = None
        self._claim_coordinator = None
        self._speaker_sig = None
        self._observed_intent = {}
        self._scheduler = None
        self._scheduler_coordinator = None
        self._session_link = None
        self._session_dev = None
        self._bound_bridge_port = None

    # ---------- read-only state ----------
    @property
    def lock(self):
        return self._lock

    @property
    def usb_coordinator(self):
        with self._lock:
            return self._usb_coordinator

    @property
    def speaker_claim(self):
        with self._lock:
            return self._claim

    @property
    def speaker_claim_coordinator(self):
        with self._lock:
            return self._claim_coordinator

    @property
    def usb_speaker_claim(self):
        with self._lock:
            if (self._claim is not None
                    and self._claim_coordinator is self._usb_coordinator):
                return self._claim
            return None

    @property
    def speaker_sig(self):
        with self._lock:
            return self._speaker_sig

    @property
    def scheduler(self):
        with self._lock:
            return self._scheduler

    @property
    def scheduler_coordinator(self):
        with self._lock:
            return self._scheduler_coordinator

    @property
    def session_link(self):
        with self._lock:
            return self._session_link

    @property
    def session_dev(self):
        with self._lock:
            return self._session_dev

    # ---------- config / status helpers ----------
    def mode(self):
        """Return the sanitized current control-arbiter mode."""
        config = self._config_port
        try:
            getter = getattr(config, 'get', None)
            raw = (getter('control_arbiter_mode', 'off')
                   if callable(getter) else 'off')
            sanitizer = getattr(config, 'sanitize', None)
            if callable(sanitizer):
                mode = sanitizer('control_arbiter_mode', raw)
            else:
                mode = raw
        except Exception:
            mode = 'off'
        return _normalize_mode(mode)

    def _set_control_error(self, value):
        sink = self._status_sink
        if sink is None:
            return
        try:
            sink['control_error'] = value
        except Exception:
            pass

    def _record_error(self, message):
        sink = self._error_sink
        if not callable(sink):
            return
        try:
            sink(message)
        except Exception:
            pass

    def _link(self):
        provider = self._link_provider
        if provider is None:
            return None
        if callable(provider):
            try:
                return provider()
            except Exception:
                return None
        return provider

    def _current_bridge_port(self):
        raw = self._bound_bridge_port
        if raw is None:
            raw = _resolve_provider(self._bridge_port_provider)
        try:
            return _as_bridge_port(raw)
        except Exception:
            return None

    def _bridge_coordinator(self):
        port = self._current_bridge_port()
        if port is None:
            return None
        getter = getattr(port, 'coordinator', None)
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:
            return None

    def _current_coordinator_locked(self):
        if self._usb_coordinator is not None:
            return self._usb_coordinator
        return self._bridge_coordinator()

    def current_coordinator(self):
        with self._lock:
            return self._current_coordinator_locked()

    # ---------- session lifecycle ----------
    def install_usb_coordinator(self, coordinator):
        """Install/replace the Engine-owned USB coordinator reference."""
        with self._lock:
            self._usb_coordinator = coordinator
            return coordinator

    def _reset_state_locked(self):
        self._shutdown_scheduler_locked()
        self._usb_coordinator = None
        self._claim = None
        self._claim_coordinator = None
        self._speaker_sig = None
        self._observed_intent = {}
        self._session_link = None
        self._session_dev = None
        self._bound_bridge_port = None

    def reset(self):
        """Reset all per-session control state (no device writes)."""
        with self._lock:
            self._reset_state_locked()
            self._set_control_error(None)

    def begin_device_session(self, link, dev, bridge_port=None):
        """Start a fresh control session for one device connection."""
        mode = self.mode()
        with self._lock:
            self._reset_state_locked()
            self._set_control_error(None)
            self._session_link = link
            self._session_dev = dev
            self._bound_bridge_port = bridge_port
            if (mode == 'enforce'
                    and not bool(_safe_attr(dev, 'virtual', False))):
                try:
                    self._usb_coordinator = (
                        self._usb_coordinator_factory(link))
                except Exception:
                    self._usb_coordinator = None
            return self._usb_coordinator

    def wrap_observed_link(self, link):
        """Wrap *link* for observe mode; off/enforce keep the raw link."""
        if link is None:
            return None
        if self.mode() != 'observe':
            return link
        return ObservedLink(link, self)

    # ---------- observe intent ----------
    def record_usb_observed_intent(self, fields, values, valid_flags):
        try:
            intent = {
                'fields': sorted(fields),
                'values': dict(values),
                'valid_flags': dict(valid_flags),
            }
        except Exception:
            return
        with self._lock:
            self._observed_intent = intent

    def on_app_intent(self, fields, values, valid_flags, virtual=False):
        """Record one app output intent (isolated, no device writes)."""
        try:
            if virtual:
                port = self._current_bridge_port()
                if port is not None:
                    note = getattr(port, 'note_app_control_write', None)
                    if callable(note):
                        try:
                            note(sorted(fields), values, valid_flags)
                        except Exception:
                            pass
                return
            self.record_usb_observed_intent(fields, values, valid_flags)
        except Exception:
            pass

    def observed_intent_snapshot(self):
        """Return an independent copy of the last local observed app intent."""
        with self._lock:
            intent = self._observed_intent
            if not intent:
                return {}
            return {
                'fields': list(intent.get('fields', [])),
                'values': dict(intent.get('values', {})),
                'valid_flags': dict(intent.get('valid_flags', {})),
            }

    # ---------- speaker ownership ----------
    def speaker_fields(self):
        config_port = self._config_port

        def get(key, default=None):
            if config_port is None:
                return default
            try:
                return config_port.get(key, default)
            except Exception:
                return default

        enabled = bool(get('speaker_enabled'))
        volume = max(0.0, min(100.0, _finite_float(
            get('speaker_volume'), 70.0)))
        vol = max(0, min(0x64, int(round(volume * 0x64 / 100.0))))
        hp = max(0, min(0x7F, int(round(volume * 0x7F / 100.0))))
        if not enabled:
            vol = 0
            hp = 0
        if get('speaker_output') == '耳机':
            path = 0
        else:
            path = 3 << 4
        preamp = max(0, min(7, int(round(_finite_float(
            get('speaker_preamp'), 6.0)))))
        return dict(valid_flag0=0x10 | 0x20 | 0x80, valid_flag1=0x80,
                    headphone_volume=hp, speaker_volume=vol,
                    audio_control=path, audio_control2=preamp)

    def clear_speaker_claim(self, coordinator, claim):
        with self._lock:
            if (self._claim is claim
                    and (coordinator is None
                         or self._claim_coordinator is coordinator)):
                self._claim = None
            if claim is not None and coordinator is not None:
                try:
                    coordinator.release(claim)
                except Exception:
                    pass

    def apply_speaker(self):
        mode = self.mode()
        if mode != 'enforce':
            link = self._link()
            if link is None:
                return
            fields = self.speaker_fields()
            sig = tuple(sorted(fields.items()))
            if sig == self._speaker_sig:
                return
            try:
                sent = link.send_output(**fields)
            except Exception:
                return
            if sent is True:
                with self._lock:
                    self._speaker_sig = sig
            return
        with self._lock:
            coordinator = self._current_coordinator_locked()
            if coordinator is None:
                return
            previous_coordinator = self._claim_coordinator
            if previous_coordinator is not coordinator:
                old_claim = self._claim
                self._claim = None
                self._claim_coordinator = coordinator
                self._speaker_sig = None
                if (old_claim is not None
                        and previous_coordinator is not None
                        and previous_coordinator is not coordinator):
                    try:
                        previous_coordinator.release(old_claim)
                    except Exception:
                        pass
            fields = self.speaker_fields()
            sig = tuple(sorted(fields.items()))
            if sig == self._speaker_sig:
                return
            values = {name: fields[name] for name in SPEAKER_CLAIM_FIELDS}
            claim = self._claim
            if claim is None:
                try:
                    claim = coordinator.claim(list(SPEAKER_CLAIM_FIELDS))
                except Exception:
                    self._claim = None
                    return
                if not claim:
                    self._claim = None
                    return
                self._claim = claim
            try:
                ok = bool(coordinator.write(claim, values))
            except Exception:
                ok = False
            if not ok:
                self.clear_speaker_claim(coordinator, claim)
                return
            self._speaker_sig = sig

    # ---------- control status ----------
    def control_status(self):
        """Return the fixed-schema current control ownership snapshot.

        Prefers the Engine-owned USB coordinator, then the Bridge backend
        coordinator, then the Bridge's own snapshot fallback.  With no active
        coordinator the fixed defaults are returned with the current session
        mode (``off`` by default) in the existing ``mode`` key.
        """
        mode = self.mode()
        with self._lock:
            coordinator = self._current_coordinator_locked()
            if coordinator is not None:
                getter = getattr(coordinator, 'snapshot', None)
                if callable(getter):
                    try:
                        snapshot = getter()
                        if isinstance(snapshot, dict):
                            return snapshot
                    except Exception:
                        pass
                return default_control_snapshot(mode)
            port = self._current_bridge_port()
            if port is not None:
                getter = getattr(port, 'snapshot', None)
                if callable(getter):
                    try:
                        snapshot = getter()
                    except Exception:
                        snapshot = None
                    if isinstance(snapshot, dict):
                        return snapshot
            return default_control_snapshot(mode)

    def control_snapshot(self):
        return self.control_status()

    # ---------- control task scheduler ----------
    def _scheduler_matches_locked(self, coordinator):
        scheduler = self._scheduler
        if scheduler is None or coordinator is None:
            return False
        scheduler_coordinator = getattr(scheduler, 'coordinator', _UNSET)
        token = self._scheduler_coordinator
        if token is coordinator or token is None:
            return (scheduler_coordinator is _UNSET
                    or scheduler_coordinator is coordinator)
        return False

    def scheduler_matches(self, coordinator):
        with self._lock:
            return self._scheduler_matches_locked(coordinator)

    def _shutdown_scheduler_locked(self, errors=None):
        scheduler = self._scheduler
        self._scheduler = None
        self._scheduler_coordinator = None
        if scheduler is None:
            return None
        try:
            shutdown = getattr(scheduler, 'shutdown', None)
            if callable(shutdown):
                shutdown()
            else:
                cancel_all = getattr(scheduler, 'cancel_all', None)
                if callable(cancel_all):
                    cancel_all()
        except Exception as exc:
            if errors is not None:
                errors.append(
                    f'control tasks: {type(exc).__name__}: {exc}')
        return scheduler

    def shutdown_scheduler(self, errors=None):
        with self._lock:
            return self._shutdown_scheduler_locked(errors)

    def _create_scheduler(self, coordinator):
        clock = self._clock
        if not callable(clock):
            clock = time.monotonic
        factory = self._scheduler_factory
        if factory is None:
            factory = (
                lambda coord, clk: control_tasks.ControlTaskScheduler(
                    coord, clock=clk))
        try:
            return factory(coordinator, clock)
        except TypeError:
            pass
        except Exception:
            return None
        try:
            return factory(coordinator, clock=clock)
        except TypeError:
            pass
        except Exception:
            return None
        try:
            return factory(coordinator)
        except Exception:
            return None

    def _reconcile_scheduler_locked(self, *, create=False,
                                    coordinator=_UNSET):
        mode = self.mode()
        if coordinator is _UNSET:
            coordinator = (self._current_coordinator_locked()
                           if mode == 'enforce' else None)
        if mode != 'enforce' or coordinator is None:
            self._shutdown_scheduler_locked()
            return None
        scheduler = self._scheduler
        if scheduler is not None:
            if not self._scheduler_matches_locked(coordinator):
                self._shutdown_scheduler_locked()
                scheduler = None
        if scheduler is None and create:
            scheduler = self._create_scheduler(coordinator)
            if scheduler is None:
                return None
            self._scheduler = scheduler
            self._scheduler_coordinator = coordinator
        return scheduler

    def reconcile_scheduler(self, *, create=False, coordinator=_UNSET):
        with self._lock:
            return self._reconcile_scheduler_locked(
                create=create, coordinator=coordinator)

    @staticmethod
    def task_start_result_dict(result):
        return _task_start_result_dict(result)

    def task_start(self, spec):
        """Start a scheduled control task on the current coordinator."""
        task_id = None
        if isinstance(spec, control_tasks.ControlTaskSpec):
            task_id = spec.task_id
        with self._lock:
            mode = self.mode()
            if mode != 'enforce':
                self._shutdown_scheduler_locked()
                return {
                    'ok': False,
                    'task_id': task_id,
                    'error': 'control_mode_not_enforce',
                    'message': f'control arbiter mode is {mode!r}',
                }
            scheduler = self._reconcile_scheduler_locked(create=True)
            if scheduler is None:
                return {
                    'ok': False,
                    'task_id': task_id,
                    'error': 'control_task_unavailable',
                    'message': 'control task scheduler unavailable',
                }
            try:
                result = scheduler.start(spec)
            except Exception as exc:
                return {
                    'ok': False,
                    'task_id': task_id,
                    'error': 'control_task_start_error',
                    'message': control_sink.sanitize_error_message(
                        str(exc)),
                }
        return _task_start_result_dict(result)

    def task_cancel(self, task_id):
        """Cancel a task; its claim is released on the next host tick."""
        with self._lock:
            scheduler = self._reconcile_scheduler_locked(create=False)
            if scheduler is None:
                return False
            try:
                cancel = getattr(scheduler, 'cancel', None)
                if not callable(cancel):
                    return False
                return bool(cancel(task_id))
            except Exception:
                return False

    def task_cancel_all(self):
        """Release all scheduler-owned claims in LIFO order (idempotent)."""
        with self._lock:
            scheduler = self._reconcile_scheduler_locked(create=False)
            if scheduler is None:
                return None
            try:
                cancel_all = getattr(scheduler, 'cancel_all', None)
                if callable(cancel_all):
                    cancel_all()
                else:
                    shutdown = getattr(scheduler, 'shutdown', None)
                    if callable(shutdown):
                        shutdown()
            except Exception:
                pass
        return None

    def control_task_status(self):
        """Return the independent fixed-schema control-task status."""
        with self._lock:
            mode = self.mode()
            scheduler = self._reconcile_scheduler_locked(create=False)
            if scheduler is None:
                return default_control_task_status(mode)
            try:
                snapshot = scheduler.snapshot()
            except Exception:
                return default_control_task_status(mode)
            if not isinstance(snapshot, dict):
                return default_control_task_status(mode)
            counters = {key: 0 for key in CONTROL_TASK_COUNTER_KEYS}
            raw_counters = snapshot.get('counters')
            if isinstance(raw_counters, dict):
                for key in CONTROL_TASK_COUNTER_KEYS:
                    try:
                        counters[key] = int(
                            raw_counters.get(key, 0) or 0)
                    except Exception:
                        counters[key] = 0
            active = snapshot.get('active_tasks')
            pending = snapshot.get('pending_release')
            try:
                error_count = int(snapshot.get('errors', 0) or 0)
            except Exception:
                error_count = 0
            return {
                'available': True,
                'enabled': bool(snapshot.get('enabled', False)),
                'mode': str(snapshot.get('mode', mode)),
                'active_tasks': (list(active)
                                 if isinstance(active, (list, tuple))
                                 else []),
                'pending_release': (list(pending)
                                    if isinstance(pending, (list, tuple))
                                    else []),
                'errors': error_count,
                'last_error_code': str(
                    snapshot.get('last_error_code', '') or ''),
                'counters': counters,
            }

    task_status = control_task_status

    def tick(self):
        try:
            with self._lock:
                scheduler = self._reconcile_scheduler_locked(create=False)
                if scheduler is None:
                    return
                try:
                    scheduler.tick()
                except Exception:
                    pass
        except Exception:
            pass

    # ---------- close / release ----------
    @staticmethod
    def _release_coordinator_in_close(coordinator, label, errors):
        if coordinator is None:
            return
        try:
            report = coordinator.release_all(
                max_attempts=2, retry_delay_ms=5)
        except Exception as exc:
            errors.append(f'{label}: {type(exc).__name__}: {exc}')
            return
        if _release_report_failed(report):
            try:
                attempts = getattr(report, 'attempts', None)
                failed = getattr(report, 'failed', None)
            except Exception:
                attempts = failed = None
            detail = ''
            if failed is not None or attempts is not None:
                detail = f' (failed={failed}, attempts={attempts})'
            errors.append(f'{label}: release failed{detail}')

    def release_on_close(self):
        """Release scheduler and coordinators in the frozen close order."""
        with self._lock:
            errors = []
            self._shutdown_scheduler_locked(errors)
            usb_coordinator = self._usb_coordinator
            self._release_coordinator_in_close(
                usb_coordinator, 'usb control', errors)
            bridge_coordinator = self._bridge_coordinator()
            if (bridge_coordinator is not None
                    and bridge_coordinator is not usb_coordinator):
                self._release_coordinator_in_close(
                    bridge_coordinator, 'bridge control', errors)
            self._usb_coordinator = None
            self._claim = None
            self._claim_coordinator = None
            self._observed_intent = {}
            self._speaker_sig = None
            if errors:
                message = '; '.join(errors)
                self._set_control_error(message)
                self._record_error(f'control: {message}')

    def close_link_release(self, link=None):
        """Close-path control handling (enforce release or legacy trigger off)."""
        if link is None:
            if self.mode() == 'enforce':
                with self._lock:
                    self._shutdown_scheduler_locked()
            return
        if self.mode() == 'enforce':
            self.release_on_close()
            return
        with self._lock:
            if self._scheduler is not None:
                self._shutdown_scheduler_locked()
        sink = self._trigger_sink
        try:
            if callable(sink):
                sink(link)
            elif sink is not None:
                sender = getattr(sink, 'send_output', None)
                if callable(sender):
                    off = triggers.effect_off()
                    sender(right_effect=off, left_effect=off)
        except Exception:
            pass


__all__ = [
    'SPEAKER_CLAIM_FIELDS',
    'CONTROL_SNAPSHOT_KEYS',
    'CONTROL_TASK_COUNTER_KEYS',
    'CONTROL_TASK_STATUS_KEYS',
    'CONTROL_MODES',
    'ControlCoordinatorPort',
    'BridgeControlPort',
    'UsbHidrawControlAdapter',
    'BridgeControlAdapter',
    'ObservedLink',
    'ControlSession',
    'default_control_snapshot',
    'default_control_task_status',
]
