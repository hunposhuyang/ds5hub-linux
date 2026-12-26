"""Speaker stream coordination: mode view, cue wake, gate, pause fade, status.

This module deepens the speaker/Bluetooth cue boundary introduced by the
Wave4 P1-08 work (ADR-0014) and keeps the ADR-0005 Bluetooth stream policy
inside :class:`ds5.btstream.BtStreamPipeline`.

Ownership
---------

* :class:`StreamModeSource` is a read-only port for the normalized stream
  mode view (``FULL``/``HAPTICS``/``IDLE``).  The production adapter
  (:class:`BridgeStreamModeSource`) reads the active bridge through the
  read-only :class:`ds5.bridge_lifecycle.BridgeLifecycle` observation port;
  tests inject deterministic sources or publish modes with :meth:`set_mode`.
* :class:`SpeakerStreamCoordinator` owns the stream-mode view and transition
  notifications, the per-generation cue lane/wake/plan binding, the
  block-level cue authorization rule (block-start mode snapshot), cue
  scheduling/cancellation/clear semantics, lane pause/fade driving and the
  fixed 12-field ``speaker_cue_status`` snapshot.
* :class:`ds5.speaker_sync.SpeakerCueLane` stays a bounded buffer/sample
  mixer; the coordinator calls only its existing public API.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
from numbers import Integral
import threading
import time

from .timebase import (
    SPEAKER_CUE_STATUS_FIELDS,
    SpeakerSyncError,
    TimebaseAuthority,
)

STREAM_MODE_FULL = 'FULL'
STREAM_MODE_HAPTICS = 'HAPTICS'
STREAM_MODE_IDLE = 'IDLE'
STREAM_MODES = (
    STREAM_MODE_FULL,
    STREAM_MODE_HAPTICS,
    STREAM_MODE_IDLE,
)

_UNSET = object()


def normalize_stream_mode(mode):
    """Map a bridge/stream-reported mode to an uppercase mode or ``None``."""
    if mode is None:
        return None
    try:
        text = str(mode)
    except Exception:
        return None
    normalized = text.strip().upper()
    return normalized if normalized in STREAM_MODES else None


def _is_int(value):
    return isinstance(value, Integral) and not isinstance(value, bool)


def _token_value(token):
    if token is None:
        return None
    value = getattr(token, 'token', token)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return value


def lane_has_work(lane):
    """Read-only queued/playing cue work probe using only public APIs."""
    if lane is None:
        return False
    probe = getattr(lane, 'has_work', None)
    if callable(probe):
        try:
            return bool(probe())
        except Exception:
            return False
    status_fn = getattr(lane, 'status', None)
    if callable(status_fn):
        try:
            status = status_fn()
        except Exception:
            return False
        if isinstance(status, Mapping):
            return bool(status.get('queued', 0)
                        or status.get('playing', 0))
    return False


def lane_is_paused(lane):
    """Explicit lane paused check through the public ``paused`` accessor."""
    if lane is None:
        return False
    probe = getattr(lane, 'paused', None)
    if callable(probe):
        try:
            return bool(probe())
        except Exception:
            return False
    if probe is not None:
        return bool(probe)
    return False


def create_speaker_cue_lane(plan, cfg):
    """Build and configure the default per-generation cue lane."""
    from .speaker_sync import SpeakerCueLane

    lane = SpeakerCueLane()
    lane.configure(
        cue_enabled=True,
        sync_enabled=bool(cfg.get('sync_enabled', False)),
        sync_target=plan.sync_target,
        sync_side=plan.sync_side,
        sync_noop_no_cue=bool(plan.sync_noop_no_cue),
        delay_clamped=bool(plan.delay_clamped))
    return lane


# ---------------------------------------------------------------------------
# Read-only mode source port
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class StreamModeReading:
    """One read-only stream-mode observation.

    ``mode`` is normalized (``FULL``/``HAPTICS``/``IDLE``) or ``None`` when
    the source had no valid mode.  ``uses_bt_bridge``/``bridge_present`` may
    be ``None`` when a minimal test adapter only supplies a mode string; the
    coordinator then preserves the current transport binding.
    """

    mode: str | None = None
    observed: bool = False
    uses_bt_bridge: bool | None = None
    bridge_present: bool | None = None
    source: str = ''


@dataclass(frozen=True)
class StreamModeView:
    """Immutable read-only snapshot of the coordinator's mode view."""

    mode: str
    uses_bt_bridge: bool = False
    observed: bool = False
    bridge_present: bool = False
    revision: int = 0


@dataclass(frozen=True)
class StreamModeTransition:
    """Notification payload emitted on a stream-mode change."""

    previous: str
    mode: str
    uses_bt_bridge: bool
    revision: int
    source: str = ''
    timestamp: float = 0.0

    @property
    def old(self):
        return self.previous

    @property
    def new(self):
        return self.mode


@dataclass(frozen=True)
class GenerationBindingView:
    """Read-only view of the current generation cue binding."""

    token: int | None
    lane: object | None
    sync_plan: object | None
    uses_bt_bridge: bool = False
    wake: bool = False


@dataclass(frozen=True)
class CueDecision:
    """Single block-level cue authorization result.

    ``mode`` is the block-start stream-mode snapshot, ``active`` says the
    lane may render/mix cues for the whole block, and ``lane`` is the bound
    lane (``None`` for a stale decision or a generation without a lane).
    """

    token: int | None
    lane: object | None
    sync_plan: object | None
    mode: str
    uses_bt_bridge: bool
    active: bool
    wake: bool
    stale: bool = False
    reason: str = ''
    basic_playable: bool = True

    @property
    def cue_mode(self):
        return 'active' if self.active else 'paused'

    @property
    def playable(self):
        return bool(self.active)

    @property
    def paused(self):
        return (not self.active) and (not self.stale)


@dataclass(frozen=True)
class CueApplyResult:
    """Result of applying one block's cue decision to the lane/buffer."""

    active: bool = False
    paused: bool = False
    left: object | None = None
    right: object | None = None
    drain_ms: float | None = None
    wake: bool = False


def coerce_stream_mode_reading(value, *, default_source=''):
    """Coerce a source result (string/mapping/object/reading) to a reading."""
    if isinstance(value, StreamModeReading):
        if value.source or not default_source:
            return value
        return StreamModeReading(
            mode=value.mode, observed=value.observed,
            uses_bt_bridge=value.uses_bt_bridge,
            bridge_present=value.bridge_present,
            source=default_source)
    if isinstance(value, Mapping):
        raw_mode = value.get('mode', value.get('stream_mode'))
        mode = normalize_stream_mode(raw_mode)
        observed = value.get('observed', mode is not None)
        uses = value.get('uses_bt_bridge', value.get('uses_bt'))
        bridge = value.get('bridge_present')
        return StreamModeReading(
            mode=mode,
            observed=bool(observed),
            uses_bt_bridge=None if uses is None else bool(uses),
            bridge_present=None if bridge is None else bool(bridge),
            source=str(value.get('source', default_source) or ''))
    if isinstance(value, str) or value is None:
        mode = normalize_stream_mode(value)
        return StreamModeReading(
            mode=mode, observed=mode is not None,
            source=default_source)
    raw_mode = getattr(value, 'mode', None)
    if raw_mode is None:
        raw_mode = getattr(value, 'stream_mode', None)
    mode = normalize_stream_mode(raw_mode)
    observed = getattr(value, 'observed', mode is not None)
    uses = getattr(value, 'uses_bt_bridge', None)
    if uses is None:
        uses = getattr(value, 'uses_bt', None)
    bridge = getattr(value, 'bridge_present', None)
    return StreamModeReading(
        mode=mode,
        observed=bool(observed),
        uses_bt_bridge=None if uses is None else bool(uses),
        bridge_present=None if bridge is None else bool(bridge),
        source=str(getattr(value, 'source', default_source) or ''))


class StreamModeSource:
    """Read-only stream-mode source port."""

    def read(self):
        raise NotImplementedError

    def read_reading(self):
        return self.read()

    def mode_snapshot(self):
        return self.read()

    def current_mode(self):
        return self.read()


class StaticStreamModeSource(StreamModeSource):
    """Deterministic test adapter with an explicitly mutable reading."""

    def __init__(self, mode=STREAM_MODE_FULL, *, uses_bt_bridge=None,
                 bridge_present=None, observed=None, source='static'):
        self._lock = threading.Lock()
        normalized = normalize_stream_mode(mode)
        self._mode = normalized
        self._observed = (normalized is not None
                          if observed is None else bool(observed))
        self._uses_bt_bridge = (
            None if uses_bt_bridge is None else bool(uses_bt_bridge))
        self._bridge_present = bridge_present
        self._source = source

    def set_mode(self, mode, *, uses_bt_bridge=_UNSET, bridge_present=_UNSET,
                 observed=_UNSET):
        normalized = normalize_stream_mode(mode)
        with self._lock:
            self._mode = normalized
            if observed is _UNSET:
                self._observed = normalized is not None
            else:
                self._observed = bool(observed)
            if uses_bt_bridge is not _UNSET:
                self._uses_bt_bridge = (
                    None if uses_bt_bridge is None
                    else bool(uses_bt_bridge))
            if bridge_present is not _UNSET:
                self._bridge_present = bridge_present
        return self.read()

    def read(self):
        with self._lock:
            return StreamModeReading(
                mode=self._mode,
                observed=bool(self._observed),
                uses_bt_bridge=self._uses_bt_bridge,
                bridge_present=self._bridge_present,
                source=self._source)


class CallableStreamModeSource(StreamModeSource):
    """Test/compatibility adapter reading a callable mode provider."""

    def __init__(self, provider, *, uses_bt_bridge_provider=None,
                 source='callable'):
        if not callable(provider):
            raise TypeError('provider must be callable')
        self._provider = provider
        self._uses_bt = uses_bt_bridge_provider
        self._source = source

    def read(self):
        raw = self._provider()
        reading = coerce_stream_mode_reading(raw, default_source=self._source)
        uses = reading.uses_bt_bridge
        if uses is None and self._uses_bt is not None:
            try:
                uses = bool(self._uses_bt())
            except Exception:
                uses = None
        if uses is reading.uses_bt_bridge:
            return reading
        return StreamModeReading(
            mode=reading.mode, observed=reading.observed,
            uses_bt_bridge=uses,
            bridge_present=reading.bridge_present,
            source=reading.source or self._source)


class BridgeStreamModeSource(StreamModeSource):
    """Production adapter over BridgeLifecycle read-only observation."""

    def __init__(self, lifecycle, *, uses_bt_bridge_provider=None,
                 bridge_provider=None, source='bridge'):
        self._lifecycle = lifecycle
        self._uses_bt_provider = uses_bt_bridge_provider
        self._bridge_provider = bridge_provider
        self._source = source

    def _current_bridge(self):
        if self._bridge_provider is not None:
            try:
                return self._bridge_provider()
            except Exception:
                return None
        try:
            return self._lifecycle.current()
        except Exception:
            return None

    def _resolve_uses_bt(self):
        provider = self._uses_bt_provider
        if provider is None:
            return None
        try:
            return bool(provider() if callable(provider) else provider)
        except Exception:
            return False

    def read(self):
        bridge = self._current_bridge()
        uses_bt = self._resolve_uses_bt()
        if uses_bt is None:
            uses_bt = bridge is not None
        bridge_present = bridge is not None
        observed = False
        mode = None
        if uses_bt and bridge is not None:
            try:
                observation = self._lifecycle.observe(
                    bridge, include_metrics=True)
            except Exception:
                observation = None
            if isinstance(observation, Mapping):
                observed = True
                metrics = observation.get('metrics')
                raw_mode = None
                if isinstance(metrics, Mapping):
                    raw_mode = metrics.get('stream_mode')
                if raw_mode is None:
                    raw_mode = observation.get('stream_mode')
                mode = normalize_stream_mode(raw_mode)
        return StreamModeReading(
            mode=mode,
            observed=observed,
            uses_bt_bridge=bool(uses_bt),
            bridge_present=bool(bridge_present),
            source=self._source)


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------

class _GenerationBinding:
    __slots__ = ('token', 'lane', 'sync_plan', 'uses_bt_bridge', 'wake')

    def __init__(self, token, lane, sync_plan, uses_bt_bridge, wake=False):
        self.token = token
        self.lane = lane
        self.sync_plan = sync_plan
        self.uses_bt_bridge = bool(uses_bt_bridge)
        self.wake = bool(wake)


class SpeakerStreamCoordinator:
    """Deep module owning speaker stream mode view, cue wake and status."""

    def __init__(self, *, io_lock=None, config_port=None, timebase=None,
                 clock=None, mode_source=None, lane_factory=None,
                 status_sink=None, transport_provider=None,
                 on_mode_change=None, on_lane_created=None,
                 token_provider=None):
        self._io_lock = (
            io_lock if io_lock is not None else threading.RLock())
        self._config_port = config_port
        self._timebase = (
            timebase if timebase is not None else TimebaseAuthority())
        self._clock = clock if callable(clock) else time.monotonic
        self._mode_source = (
            mode_source if mode_source is not None
            else StaticStreamModeSource())
        self._lane_factory = lane_factory or create_speaker_cue_lane
        self._status_sink = status_sink
        self._transport_provider = transport_provider
        self._on_mode_change = on_mode_change
        self._on_lane_created = on_lane_created
        self._token_provider = (
            token_provider if callable(token_provider) else None)
        self._listeners = []
        self._lane_sink = None
        self._mode = STREAM_MODE_FULL
        self._observed = False
        self._bridge_present = False
        self._revision = 0
        self._last_transition = None
        self._last_uses_bt = False
        self._binding = None
        self._timebase_snapshot = None

    # ---------- dependency seams --------------------------------
    def set_lane_sink(self, callback):
        """Register an optional ``(token, lane, plan)`` attachment hook."""
        with self._io_lock:
            self._lane_sink = callback if callable(callback) else None

    def set_token_provider(self, provider):
        """Register an optional provider for the live generation token."""
        with self._io_lock:
            self._token_provider = provider if callable(provider) else None

    def add_mode_listener(self, callback):
        if callable(callback):
            with self._io_lock:
                self._listeners.append(callback)

    def remove_mode_listener(self, callback):
        with self._io_lock:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

    @property
    def timebase(self):
        return self._timebase

    @property
    def timebase_snapshot(self):
        with self._io_lock:
            return self._timebase_snapshot

    @property
    def status_sink(self):
        return self._status_sink

    # ---------- config / timebase helpers ------------------------
    def _config_value(self, key, default):
        port = self._config_port
        if port is None:
            return default
        getter = getattr(port, 'get', None)
        if callable(getter):
            try:
                value = getter(key, default)
            except Exception:
                value = default
        elif callable(port):
            try:
                value = port(key, default)
            except Exception:
                value = default
        else:
            value = default
        sanitize = getattr(port, 'sanitize', None)
        if callable(sanitize):
            try:
                return sanitize(key, value)
            except Exception:
                pass
        return value

    def _config_bool(self, key, default=False):
        value = self._config_value(key, default)
        return value if isinstance(value, bool) else bool(default)

    def _config_enum(self, key, values, default):
        value = self._config_value(key, default)
        return value if isinstance(value, str) and value in values else default

    def _config_int(self, key, default, lo=None, hi=None):
        value = self._config_value(key, default)
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            number = int(default)
        if lo is not None:
            number = max(int(lo), number)
        if hi is not None:
            number = min(int(hi), number)
        return number

    def speaker_config(self):
        """Return the sanitized speaker cue/sync configuration mapping."""
        return {
            'cue_enabled': self._config_bool(
                'speaker_cue_enabled', False),
            'sync_enabled': self._config_bool(
                'speaker_sync_enabled', False),
            'target': self._config_enum(
                'speaker_sync_target',
                ('auto', 'speaker', 'haptic'), 'auto'),
            'delay_ms': self._config_int(
                'speaker_cue_delay_ms', 0, 0, 200),
            'downsampler': self._config_enum(
                'bt_haptics_downsampler',
                ('legacy', 'quality'), 'legacy'),
        }

    def _speaker_transport_for(self, dev=None):
        provider = self._transport_provider
        if provider is None:
            return 'usb'
        try:
            if callable(provider):
                try:
                    transport = provider(dev)
                except TypeError:
                    transport = provider()
            else:
                transport = provider
        except Exception:
            return 'usb'
        return transport if transport in ('usb', 'bt') else 'usb'

    def resolve_sync_plan(self, dev=None, *, transport=None):
        """Resolve the speaker plan/snapshot (frozen truth table)."""
        cfg = self.speaker_config()
        authority = self._timebase
        if transport is None:
            transport = self._speaker_transport_for(dev)
        if not cfg['cue_enabled'] and not cfg['sync_enabled']:
            try:
                snapshot = authority.status_snapshot(
                    cue_enabled=False, sync_enabled=False,
                    target=cfg['target'], delay_ms=cfg['delay_ms'],
                    transport=transport, downsampler=cfg['downsampler'],
                    plan=None)
            except Exception:
                snapshot = None
            with self._io_lock:
                self._timebase_snapshot = snapshot
            return None, cfg
        try:
            snapshot = authority.status_snapshot(
                cue_enabled=cfg['cue_enabled'],
                sync_enabled=cfg['sync_enabled'],
                target=cfg['target'], delay_ms=cfg['delay_ms'],
                transport=transport, downsampler=cfg['downsampler'])
        except Exception as exc:
            snapshot = authority.failure_snapshot(
                exc, cue_enabled=cfg['cue_enabled'],
                sync_enabled=cfg['sync_enabled'],
                target=cfg['target'], delay_ms=cfg['delay_ms'],
                transport='usb', downsampler=cfg['downsampler'])
        with self._io_lock:
            self._timebase_snapshot = snapshot
        plan = snapshot.sync_plan
        if plan is None:
            plan = authority.fallback_plan()
        return plan, cfg

    def new_lane(self, plan, cfg):
        factory = self._lane_factory
        try:
            return factory(plan, cfg)
        except TypeError:
            try:
                return factory(plan)
            except TypeError:
                return factory()

    @staticmethod
    def delay_frames(plan):
        return TimebaseAuthority.delay_frames(plan)

    # ---------- mode view / transitions --------------------------
    def _clock_now(self):
        try:
            return float(self._clock())
        except Exception:
            return 0.0

    def _view_uses_bt_locked(self):
        if self._binding is not None:
            return bool(self._binding.uses_bt_bridge)
        return bool(self._last_uses_bt)

    def _apply_mode_locked(self, mode, *, source, clear_wake):
        normalized = normalize_stream_mode(mode)
        if normalized is None:
            return None
        old = self._mode
        self._mode = normalized
        binding = self._binding
        if clear_wake and binding is not None:
            binding.wake = False
        transition = None
        if normalized != old:
            self._revision += 1
            transition = StreamModeTransition(
                previous=old, mode=normalized,
                uses_bt_bridge=self._view_uses_bt_locked(),
                revision=self._revision, source=source,
                timestamp=self._clock_now())
            self._last_transition = transition
        return transition

    def _notify_transition(self, transition):
        if transition is None:
            return
        callbacks = []
        handler = self._on_mode_change
        if callable(handler):
            callbacks.append(handler)
        with self._io_lock:
            callbacks.extend(self._listeners)
        for callback in callbacks:
            try:
                callback(transition)
            except Exception:
                pass

    def _status_report_locked(self):
        binding = self._binding
        return {
            'mode': self._mode,
            'uses_bt_bridge': self._view_uses_bt_locked(),
            'observed': bool(self._observed),
            'bridge_present': bool(self._bridge_present),
            'revision': int(self._revision),
            'generation_token': (
                binding.token if binding is not None else None),
            'cue_wake': bool(binding.wake) if binding is not None else False,
        }

    def _emit_status(self):
        sink = self._status_sink
        if sink is None:
            return
        with self._io_lock:
            report = self._status_report_locked()
        try:
            if callable(sink):
                sink(dict(report))
            else:
                update = getattr(sink, 'update', None)
                if callable(update):
                    update(dict(report))
        except Exception:
            pass

    def _read_mode_source(self):
        source = self._mode_source
        raw = _UNSET
        names = (
            'read_reading', 'read', 'read_mode', 'mode_snapshot',
            'current_mode',
        )
        if callable(source):
            try:
                raw = source()
            except Exception:
                return StreamModeReading(mode=None, observed=False)
        else:
            for name in names:
                method = getattr(source, name, None)
                if not callable(method):
                    continue
                try:
                    raw = method()
                except NotImplementedError:
                    continue
                except Exception:
                    return StreamModeReading(
                        mode=None, observed=False)
                break
            if raw is _UNSET:
                raw = getattr(source, 'mode', None)
        return coerce_stream_mode_reading(raw, default_source='source')

    def mode_view(self):
        """Return an immutable snapshot of the current mode/transport view."""
        with self._io_lock:
            return StreamModeView(
                mode=self._mode,
                uses_bt_bridge=self._view_uses_bt_locked(),
                observed=bool(self._observed),
                bridge_present=bool(self._bridge_present),
                revision=int(self._revision))

    @property
    def mode(self):
        with self._io_lock:
            return self._mode

    @property
    def uses_bt_bridge(self):
        with self._io_lock:
            return self._view_uses_bt_locked()

    @property
    def last_transition(self):
        with self._io_lock:
            return self._last_transition

    def set_mode(self, mode, *, uses_bt_bridge=_UNSET, source='set'):
        """Publish an explicit stream mode (attach/detach/reopen paths)."""
        normalized = normalize_stream_mode(mode)
        if normalized is None:
            return self.mode_view()
        with self._io_lock:
            if uses_bt_bridge is not _UNSET:
                uses_bt = bool(uses_bt_bridge)
                self._last_uses_bt = uses_bt
                if self._binding is not None:
                    self._binding.uses_bt_bridge = uses_bt
            transition = self._apply_mode_locked(
                normalized, source=source,
                clear_wake=(normalized == STREAM_MODE_FULL))
        self._notify_transition(transition)
        self._emit_status()
        return self.mode_view()

    def refresh_mode(self):
        """Refresh the cached mode view from the read-only mode source.

        Bridge observation runs outside ``io_lock``; the resulting reading is
        applied atomically under the lock with the historical rules: raw/USB
        is always ``FULL``; an active bridge with a valid observation updates
        the mode; missing/invalid/error observations retain the last valid
        mode; entering ``FULL`` clears pending wake.
        """
        reading = self._read_mode_source()
        mode_reading = normalize_stream_mode(reading.mode)
        observed = bool(reading.observed)
        with self._io_lock:
            if reading.uses_bt_bridge is None:
                uses_bt = self._view_uses_bt_locked()
            else:
                uses_bt = bool(reading.uses_bt_bridge)
            bridge_present = reading.bridge_present
            if bridge_present is None:
                bridge_present = uses_bt
            self._observed = observed
            self._bridge_present = bool(bridge_present)
            binding = self._binding
            if binding is not None:
                binding.uses_bt_bridge = uses_bt
            self._last_uses_bt = uses_bt
            transition = None
            if not uses_bt:
                if binding is not None:
                    binding.wake = False
                transition = self._apply_mode_locked(
                    STREAM_MODE_FULL, source=reading.source or 'refresh',
                    clear_wake=True)
            elif not bridge_present:
                if self._mode not in STREAM_MODES:
                    transition = self._apply_mode_locked(
                        STREAM_MODE_IDLE,
                        source=reading.source or 'refresh',
                        clear_wake=False)
            elif observed and mode_reading is not None:
                transition = self._apply_mode_locked(
                    mode_reading, source=reading.source or 'refresh',
                    clear_wake=(mode_reading == STREAM_MODE_FULL))
        self._notify_transition(transition)
        self._emit_status()
        return self.mode_view()

    # ---------- generation binding -------------------------------
    def bind_generation(self, token, *, lane=None, plan=_UNSET,
                        sync_plan=_UNSET, uses_bt_bridge=None, wake=False):
        """Bind cue lane/wake/plan snapshot to a monotonic generation token."""
        if plan is not _UNSET and sync_plan is not _UNSET:
            raise TypeError('pass either plan or sync_plan, not both')
        if plan is _UNSET:
            plan = None if sync_plan is _UNSET else sync_plan
        token_value = _token_value(token)
        with self._io_lock:
            if uses_bt_bridge is None:
                uses_bt = bool(self._last_uses_bt)
            else:
                uses_bt = bool(uses_bt_bridge)
            self._binding = _GenerationBinding(
                token_value, lane, plan, uses_bt, wake=wake)
            self._last_uses_bt = uses_bt
        self._emit_status()
        return self.binding_view()

    def clear_generation_wake(self, token=None):
        """Clear a pending wake flag without dropping the binding."""
        token_value = _token_value(token)
        changed = False
        with self._io_lock:
            binding = self._binding
            if binding is not None and (
                    token is None or binding.token == token_value):
                if binding.wake:
                    binding.wake = False
                    changed = True
        if changed:
            self._emit_status()

    def retire_generation(self, token=None):
        """Drop the binding (and wake) for *token* or the current binding."""
        token_value = _token_value(token)
        with self._io_lock:
            binding = self._binding
            if binding is not None and (
                    token is None or binding.token == token_value):
                self._binding = None
                self._last_uses_bt = False
        self._emit_status()

    def reset(self, *, mode=STREAM_MODE_FULL):
        """Clear bindings/view state; intended for teardown and tests."""
        normalized = normalize_stream_mode(mode) or STREAM_MODE_FULL
        with self._io_lock:
            self._binding = None
            self._last_uses_bt = False
            self._mode = normalized
            self._observed = False
            self._bridge_present = False
            self._revision = 0
            self._last_transition = None
            self._timebase_snapshot = None
        self._emit_status()
        return self.mode_view()

    def binding_view(self):
        with self._io_lock:
            binding = self._binding
            if binding is None:
                return GenerationBindingView(
                    token=None, lane=None, sync_plan=None,
                    uses_bt_bridge=bool(self._last_uses_bt), wake=False)
            return GenerationBindingView(
                token=binding.token, lane=binding.lane,
                sync_plan=binding.sync_plan,
                uses_bt_bridge=bool(binding.uses_bt_bridge),
                wake=bool(binding.wake))

    @property
    def cue_wake(self):
        with self._io_lock:
            return bool(self._binding.wake) if self._binding else False

    @property
    def current_token(self):
        with self._io_lock:
            return self._binding.token if self._binding else None

    def current_lane(self):
        with self._io_lock:
            binding = self._binding
            if binding is None:
                return None, None
            return binding.lane, binding.sync_plan

    def current_lane_state(self):
        with self._io_lock:
            binding = self._binding
            if binding is None:
                return None, None, None
            return binding.token, binding.lane, binding.sync_plan

    def set_generation_lane(self, token, lane, plan):
        """Attach a lazily created lane to a still-current binding."""
        token_value = _token_value(token)
        with self._io_lock:
            binding = self._binding
            if binding is None or binding.token != token_value:
                return False
            if binding.lane is None:
                binding.lane = lane
            if binding.sync_plan is None and plan is not None:
                binding.sync_plan = plan
            return binding.lane is lane

    def _attach_lane(self, token, lane, plan):
        sink = self._lane_sink
        hook = self._on_lane_created
        if callable(sink):
            try:
                sink(token, lane, plan)
            except Exception:
                pass
        if callable(hook):
            try:
                hook(token, lane, plan)
            except Exception:
                pass

    # ---------- lane / wake helpers ------------------------------
    def _token_hint_locked(self):
        provider = self._token_provider
        if provider is None:
            return _UNSET
        try:
            value = provider()
        except Exception:
            return _UNSET
        if value is None:
            return _UNSET
        token = _token_value(value)
        return token if _is_int(token) else _UNSET

    def ensure_lane_state(self):
        """Return ``(token, lane, plan)``, lazily creating a lane if needed."""
        token, lane, plan = self.current_lane_state()
        if lane is not None:
            return token, lane, plan
        if not self._config_bool('speaker_cue_enabled', False):
            raise SpeakerSyncError('speaker_cue_disabled')
        resolved_hint = _UNSET
        with self._io_lock:
            if self._binding is None:
                resolved_hint = self._token_hint_locked()
                if resolved_hint is _UNSET:
                    # Never fabricate token 0 when no generation binding is
                    # live; rejecting beats scheduling onto a phantom token.
                    raise SpeakerSyncError('speaker_cue_stale_generation')
        if plan is None:
            plan, cfg = self.resolve_sync_plan(None)
        else:
            cfg = self.speaker_config()
        if plan is None:
            raise SpeakerSyncError('speaker_cue_disabled')
        new_lane = self.new_lane(plan, cfg)
        attached = False
        with self._io_lock:
            binding = self._binding
            if binding is None:
                if resolved_hint is _UNSET:
                    resolved_hint = self._token_hint_locked()
                if resolved_hint is _UNSET:
                    raise SpeakerSyncError('speaker_cue_stale_generation')
                binding = _GenerationBinding(
                    resolved_hint, None, None,
                    bool(self._last_uses_bt), wake=False)
                self._binding = binding
            if binding.lane is not None:
                lane = binding.lane
            else:
                binding.lane = new_lane
                lane = new_lane
                attached = True
            if binding.sync_plan is None:
                binding.sync_plan = plan
            plan = binding.sync_plan
            token = binding.token
        if attached:
            self._attach_lane(token, lane, plan)
        self._emit_status()
        return token, lane, plan

    def ensure_lane(self):
        _token, lane, plan = self.ensure_lane_state()
        return lane, plan

    def _arm_wake_locked(self, lane):
        binding = self._binding
        if binding is None or binding.lane is not lane \
                or not binding.uses_bt_bridge:
            return False
        mode = normalize_stream_mode(self._mode)
        if mode == STREAM_MODE_FULL:
            return False
        binding.wake = True
        return True

    def arm_wake(self, lane):
        with self._io_lock:
            armed = self._arm_wake_locked(lane)
        if armed:
            self._emit_status()
        return armed

    # ---------- block authorization / cue application ------------
    def authorize_block(self, token=None, *, lane=_UNSET,
                        basic_playable=True, uses_bt_bridge=None):
        """Resolve one block's cue authorization from the mode snapshot."""
        token_value = _token_value(token)
        with self._io_lock:
            binding = self._binding
            stale = False
            if token_value is not None:
                if binding is None or binding.token != token_value:
                    stale = True
            if stale:
                uses_bt = (bool(uses_bt_bridge)
                           if uses_bt_bridge is not None
                           else bool(self._last_uses_bt))
                mode_now = self._mode if uses_bt else STREAM_MODE_FULL
                return CueDecision(
                    token=token_value, lane=None, sync_plan=None,
                    mode=mode_now, uses_bt_bridge=uses_bt,
                    active=False, wake=False, stale=True,
                    reason='stale_generation',
                    basic_playable=bool(basic_playable))
            if binding is None:
                effective_lane = None if lane is _UNSET else lane
                uses_bt = (
                    bool(uses_bt_bridge) if uses_bt_bridge is not None
                    else bool(self._last_uses_bt))
                mode_now = self._mode if uses_bt else STREAM_MODE_FULL
                playable = bool(
                    basic_playable and mode_now == STREAM_MODE_FULL)
                return CueDecision(
                    token=token_value, lane=effective_lane,
                    sync_plan=None, mode=mode_now,
                    uses_bt_bridge=uses_bt, active=playable, wake=False,
                    basic_playable=bool(basic_playable))
            effective_lane = (
                binding.lane if lane is _UNSET else lane)
            uses_bt = (
                bool(binding.uses_bt_bridge)
                if uses_bt_bridge is None else bool(uses_bt_bridge))
            mode_now = self._mode if uses_bt else STREAM_MODE_FULL
            wake = False
            if (effective_lane is not None and uses_bt
                    and mode_now != STREAM_MODE_FULL):
                has_work = lane_has_work(effective_lane)
                wake = bool(binding.wake)
                if not (basic_playable and has_work):
                    wake = False
            if not wake:
                binding.wake = False
            playable = bool(
                basic_playable
                and (mode_now == STREAM_MODE_FULL or wake))
            return CueDecision(
                token=binding.token, lane=effective_lane,
                sync_plan=binding.sync_plan, mode=mode_now,
                uses_bt_bridge=uses_bt, active=playable, wake=wake,
                basic_playable=bool(basic_playable))

    def resolve_cue_gate(self, token=None, *, lane=_UNSET,
                         basic_playable=True, uses_bt_bridge=False,
                         mode='FULL', reconcile_live=True):
        """Compatibility gate resolver using an explicit block-start mode.

        With ``reconcile_live`` (default) the resolver also consults the
        coordinator's live mode so a mid-block transition stays consistent
        with wake and playability:
        * block-start FULL but live non-FULL: keep block-start FULL
          playability for this block, and never clear a wake newly armed
          after the transition;
        * block-start non-FULL but live FULL: evaluate playability as FULL
          even though entering FULL cleared the pending wake.
        Passing ``reconcile_live=False`` keeps the historical explicit-mode
        truth table for direct legacy ``cue_gate`` compatibility calls.
        """
        token_value = _token_value(token)
        with self._io_lock:
            binding = self._binding
            if token_value is not None and (
                    binding is None or binding.token != token_value):
                binding_for_wake = None
            else:
                binding_for_wake = binding
            if lane is _UNSET:
                effective_lane = (
                    binding.lane if binding is not None else None)
            else:
                effective_lane = lane
            block_mode = mode if uses_bt_bridge else STREAM_MODE_FULL
            play_mode = block_mode
            live_mode = block_mode
            preserve_wake = False
            if reconcile_live and uses_bt_bridge:
                current_mode = normalize_stream_mode(self._mode)
                if current_mode is not None:
                    live_mode = current_mode
                if (block_mode == STREAM_MODE_FULL
                        and live_mode != STREAM_MODE_FULL):
                    # A wake armed after the mid-block mode switch must
                    # survive this stale FULL decision.  The block still
                    # uses its FULL playability snapshot.
                    preserve_wake = True
                elif (block_mode != STREAM_MODE_FULL
                        and live_mode == STREAM_MODE_FULL):
                    # refresh_mode(FULL) cleared wake, but the live mode is
                    # now FULL and playable without wake.
                    play_mode = STREAM_MODE_FULL
            wake = False
            if (effective_lane is not None and uses_bt_bridge
                    and (play_mode != STREAM_MODE_FULL or preserve_wake)):
                has_work = lane_has_work(effective_lane)
                wake = (
                    bool(binding_for_wake.wake)
                    if binding_for_wake is not None else False)
                if not (basic_playable and has_work):
                    wake = False
            if not wake and binding_for_wake is not None:
                # ``preserve_wake`` only protects a wake that could not be
                # evaluated (no effective lane).  Once a lane was evaluated
                # and the wake was rejected (no playable work), clear it so a
                # later block cannot revive the rejected cue.
                if (effective_lane is not None
                        or not (preserve_wake
                                and live_mode != STREAM_MODE_FULL)):
                    binding_for_wake.wake = False
            playable = bool(
                basic_playable
                and (play_mode == STREAM_MODE_FULL or wake))
            return CueDecision(
                token=(binding.token if binding is not None
                       else token_value),
                lane=effective_lane,
                sync_plan=(binding.sync_plan if binding is not None
                           else None),
                mode=block_mode,
                uses_bt_bridge=bool(uses_bt_bridge),
                active=playable,
                wake=wake,
                basic_playable=bool(basic_playable))

    def legacy_decision(self, token=None, cue_mode=None, *, lane=_UNSET):
        """Build a decision for the direct legacy ``write_audio`` cue_mode."""
        token_value = _token_value(token)
        with self._io_lock:
            binding = self._binding
            stale = False
            if token_value is not None and (
                    binding is None or binding.token != token_value):
                stale = True
            if stale:
                return CueDecision(
                    token=token_value, lane=None, sync_plan=None,
                    mode=STREAM_MODE_FULL, uses_bt_bridge=False,
                    active=False, wake=False, stale=True,
                    reason='stale_generation')
            if lane is _UNSET:
                effective_lane = (
                    binding.lane if binding is not None else None)
            else:
                effective_lane = lane
            uses_bt = (
                bool(binding.uses_bt_bridge)
                if binding is not None else bool(self._last_uses_bt))
            mode_now = self._mode if uses_bt else STREAM_MODE_FULL
            return CueDecision(
                token=(binding.token if binding is not None
                       else token_value),
                lane=effective_lane,
                sync_plan=(binding.sync_plan if binding is not None
                           else None),
                mode=mode_now, uses_bt_bridge=uses_bt,
                active=(cue_mode == 'active'), wake=False,
                # Explicit legacy cue_mode is authoritative; never let a
                # paused direct call be upgraded by a pending wake flag.
                basic_playable=(cue_mode == 'active'))

    @staticmethod
    def _drain_ms(lane, started_at):
        try:
            value = getattr(lane, 'last_drain_ns')
        except Exception:
            value = None
        if (isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)):
            return max(0.0, float(value) / 1e6)
        if started_at is not None:
            return max(0.0, (time.perf_counter() - started_at) * 1000.0)
        return None

    def _refresh_paused_decision_locked(self, decision, lane):
        """Upgrade a paused snapshot when a new wake cue was just committed.

        Caller holds ``_io_lock``.  A control thread may call
        :meth:`schedule_cue` after the block decision was authorized but
        before :meth:`apply_cue` runs; the freshly armed wake and queued work
        must win over the stale paused decision so the cue is never wiped.
        """
        if (not decision.basic_playable or not decision.uses_bt_bridge
                or decision.mode == STREAM_MODE_FULL):
            return decision
        binding = self._binding
        if binding is None or binding.token != decision.token:
            return decision
        if lane is None:
            effective_lane = binding.lane
        elif binding.lane is lane:
            effective_lane = lane
        else:
            return decision
        if effective_lane is None or not binding.wake:
            return decision
        if not lane_has_work(effective_lane):
            return decision
        return CueDecision(
            token=binding.token, lane=effective_lane,
            sync_plan=binding.sync_plan, mode=decision.mode,
            uses_bt_bridge=True, active=True, wake=True,
            stale=False, reason='', basic_playable=True)

    def apply_cue(self, decision, start_sample, n, *,
                  measure_drain=False):
        """Apply a block decision to the bound lane and return cue samples."""
        if decision is None or decision.stale:
            return CueApplyResult()
        lane = decision.lane
        n_int = int(n) if _is_int(n) else 0
        if not decision.active:
            paused_result = None
            with self._io_lock:
                decision = self._refresh_paused_decision_locked(
                    decision, lane)
                lane = decision.lane
                if not decision.active:
                    if lane is None:
                        return CueApplyResult(paused=True)
                    pause_clear = getattr(lane, 'pause_clear', None)
                    if callable(pause_clear):
                        pause_clear()
                    advance = getattr(lane, 'advance_pause', None)
                    if callable(advance) and n_int > 0:
                        paused_start = (
                            int(start_sample) if _is_int(start_sample) else 0)
                        try:
                            advance(paused_start, n_int)
                        except Exception:
                            pass
                    paused_result = CueApplyResult(
                        paused=True,
                        drain_ms=0.0 if measure_drain else None)
            if paused_result is not None:
                self._emit_status()
                return paused_result
        if decision.active:
            valid_start = _is_int(start_sample)
            if not valid_start:
                raise SpeakerSyncError('speaker_cue_invalid_render')
            if lane is None:
                return CueApplyResult(
                    active=True, wake=decision.wake,
                    drain_ms=0.0 if measure_drain else None)
            start_int = int(start_sample)
            if lane_is_paused(lane):
                setter = getattr(lane, 'set_enabled', None)
                if callable(setter):
                    try:
                        setter(True)
                    except Exception:
                        pass
            cue_l = cue_r = None
            drain_ms = None
            if n_int > 0:
                render = getattr(lane, 'render_at', None)
                drain_t0 = time.perf_counter() if measure_drain else None
                if callable(render):
                    cue_l, cue_r = render(start_int, n_int)
                if measure_drain:
                    drain_ms = self._drain_ms(lane, drain_t0)
            wake = bool(decision.wake)
            if decision.wake and lane is not None:
                if not lane_has_work(lane):
                    with self._io_lock:
                        binding = self._binding
                        if (binding is not None
                                and binding.token == decision.token):
                            binding.wake = False
                            wake = False
            self._emit_status()
            return CueApplyResult(
                active=True, left=cue_l, right=cue_r,
                drain_ms=drain_ms, wake=wake)
        self._emit_status()
        return CueApplyResult(
            paused=True,
            drain_ms=0.0 if measure_drain else None)

    # ---------- control-plane cue API ----------------------------
    def schedule_cue(self, left, right, *, start_sample=None, gain=1.0):
        """Prepare outside locks, then commit/wake on the bound generation."""
        if not self._config_bool('speaker_cue_enabled', False):
            raise SpeakerSyncError('speaker_cue_disabled')
        generation_token, lane, plan = self.ensure_lane_state()
        delay_frames = self.delay_frames(plan)
        prepared = lane.prepare_enqueue(
            left, right, start_sample=start_sample, gain=gain,
            delay_frames=delay_frames)
        with self._io_lock:
            binding = self._binding
            if (binding is None
                    or binding.token != generation_token
                    or binding.lane is not lane):
                raise SpeakerSyncError('speaker_cue_stale_generation')
            mode = (
                self._mode if binding.uses_bt_bridge
                else STREAM_MODE_FULL)
            if (binding.uses_bt_bridge and mode != STREAM_MODE_FULL
                    and not binding.wake and lane_has_work(lane)):
                lane.clear_now()
            token = lane.enqueue_prepared(prepared)
            self._arm_wake_locked(lane)
        self._emit_status()
        return token

    def cancel_cue(self, token):
        if not self._config_bool('speaker_cue_enabled', False):
            return False
        with self._io_lock:
            binding = self._binding
            lane = binding.lane if binding is not None else None
        if lane is None:
            return False
        return bool(lane.cancel(token))

    def clear_cues(self):
        with self._io_lock:
            binding = self._binding
            if binding is not None:
                if binding.lane is not None:
                    binding.lane.clear_now()
                binding.wake = False
        self._emit_status()

    # ---------- 12-field status snapshot -------------------------
    def status_snapshot(self, cfg, plan, lane=None):
        authority = self._timebase
        lane_status = None
        if lane is not None:
            lane_status = lane.status()
        try:
            transport = self._speaker_transport_for(None)
        except Exception:
            transport = 'usb'
        snapshot = authority.status_snapshot(
            cue_enabled=bool(cfg['cue_enabled']),
            sync_enabled=bool(cfg['sync_enabled']),
            target=cfg.get('target', 'auto'),
            delay_ms=cfg.get('delay_ms', 0),
            transport=transport,
            downsampler=cfg.get('downsampler', 'legacy'),
            plan=plan,
            lane_status=lane_status)
        with self._io_lock:
            self._timebase_snapshot = snapshot
        return snapshot

    def status(self):
        """Return the fixed 12-field speaker cue status snapshot."""
        with self._io_lock:
            binding = self._binding
            lane = binding.lane if binding is not None else None
            plan = binding.sync_plan if binding is not None else None
        cfg = self.speaker_config()
        if plan is None and (cfg['cue_enabled'] or cfg['sync_enabled']):
            plan, cfg = self.resolve_sync_plan(None)
        snapshot = self.status_snapshot(cfg, plan, lane)
        status = snapshot.status
        return {key: status.get(key) for key in SPEAKER_CUE_STATUS_FIELDS}


__all__ = [
    'STREAM_MODE_FULL',
    'STREAM_MODE_HAPTICS',
    'STREAM_MODE_IDLE',
    'STREAM_MODES',
    'normalize_stream_mode',
    'lane_has_work',
    'lane_is_paused',
    'create_speaker_cue_lane',
    'StreamModeSource',
    'StaticStreamModeSource',
    'CallableStreamModeSource',
    'BridgeStreamModeSource',
    'StreamModeReading',
    'StreamModeView',
    'StreamModeTransition',
    'GenerationBindingView',
    'CueDecision',
    'CueApplyResult',
    'coerce_stream_mode_reading',
    'SpeakerStreamCoordinator',
]
