"""Bluetooth bridge lifecycle and read-only observation.

The lifecycle owns bridge discovery/construction, the single busy lease,
start-failure retry backoff, delayed cleanup-retry leases, bridge error
merging, diagnostics capture, and the current bridge plus its read-only
observation result.  The Engine keeps the bridge thread, device selection,
non-bridge status publication orchestration, and supplies provider callbacks
for mode publication, capability refresh, construction options and mic
controls.

Lock protocol
-------------
* ``lock`` / ``cond`` protect only the current bridge pointer, busy lease,
  retry timestamps and cleanup-retry bookkeeping.
* Every Bridge public call (``observe()``, ``start()``, ``stop()``) runs
  outside ``cond``.  In particular observations never run under the state
  lock, so a hostile/concurrent ``observe()`` cannot deadlock or re-enter
  bridge state.
* Observations are strictly read-only: the production adapter uses
  ``Bridge.observe()`` and never reads the side-effecting ``Bridge.running``
  property (ADR-0006).  Legacy/fake test doubles without ``observe()`` are
  handled by one compatibility adapter, isolated from the production path.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

OBSERVATION_KEYS = (
    'running',
    'backend_present',
    'mic_status_available',
    'error',
    'driver_state',
    'driver_error',
    'cleanup_errors',
    'metrics',
    'mic',
)

BRIDGE_RETRY_DELAY = 5.0
BRIDGE_RETRY_MAX_DELAY = 60.0
_UNSET = object()


def _safe_attr(obj, name, default=None):
    if obj is None:
        return default
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _empty_observation():
    return {
        'running': False,
        'backend_present': False,
        'mic_status_available': False,
        'error': None,
        'driver_state': None,
        'driver_error': None,
        'cleanup_errors': [],
        'metrics': {},
        'mic': None,
    }


def _normalize_observation(raw):
    """Return the fixed 9-key read-only observation mapping."""
    if not isinstance(raw, dict):
        return _empty_observation()
    try:
        cleanup_errors = list(raw.get('cleanup_errors') or [])
    except Exception:
        cleanup_errors = []
    metrics = raw.get('metrics')
    mic = raw.get('mic')
    return {
        'running': bool(raw.get('running', False)),
        'backend_present': bool(raw.get('backend_present', False)),
        'mic_status_available': bool(
            raw.get('mic_status_available', False)),
        'error': raw.get('error'),
        'driver_state': raw.get('driver_state'),
        'driver_error': raw.get('driver_error'),
        'cleanup_errors': cleanup_errors,
        'metrics': metrics if isinstance(metrics, dict) else {},
        'mic': mic if isinstance(mic, dict) else None,
    }


def _call_observe(observe, include_metrics):
    try:
        result = observe(include_metrics=include_metrics)
    except TypeError:
        try:
            result = observe(include_metrics)
        except TypeError:
            result = observe()
    return result if isinstance(result, dict) else {}


class BridgeObservationPort:
    """Read-only bridge observation port (fixed 9-key observation result)."""

    def observe(self, bridge, include_metrics=True):
        raise NotImplementedError

    def mic_status(self, bridge):
        raise NotImplementedError


class ProductionBridgeObservationPort(BridgeObservationPort):
    """Production adapter over ``Bridge.observe()`` / ``mic_status()``.

    It never reads public fallback attributes and never calls the
    side-effecting ``Bridge.running`` property.
    """

    def observe(self, bridge, include_metrics=True):
        if bridge is None:
            return None
        observe = _safe_attr(bridge, 'observe', None)
        if not callable(observe):
            return _empty_observation()
        return _normalize_observation(_call_observe(observe, include_metrics))

    def mic_status(self, bridge):
        if bridge is None:
            return None
        getter = _safe_attr(bridge, 'mic_status', None)
        if not callable(getter):
            raise AttributeError('mic_status unavailable')
        return getter()


class LegacyBridgeObservationAdapter(BridgeObservationPort):
    """Compatibility adapter for legacy/fake bridges without ``observe()``.

    Implementations exposing a callable ``observe()`` always go through the
    production port.  Only test doubles without ``observe()`` fall back to
    public attributes/methods (including a public ``backend`` attribute);
    every fallback field is isolated with its own exception guard and private
    bridge internals are never touched.
    """

    def __init__(self, production_port=None):
        self._production = production_port or ProductionBridgeObservationPort()

    def observe(self, bridge, include_metrics=True):
        if bridge is None:
            return None
        observe = _safe_attr(bridge, 'observe', None)
        if callable(observe):
            return self._production.observe(
                bridge, include_metrics=include_metrics)
        return self._observe_legacy(bridge, include_metrics)

    def mic_status(self, bridge):
        if bridge is None:
            return None
        mic_getter = _safe_attr(bridge, 'mic_status', None)
        if not callable(mic_getter):
            # Legacy test doubles without observe() may expose the status
            # method only through their public backend attribute.  Real
            # Bridge instances always provide mic_status() directly.
            if not callable(_safe_attr(bridge, 'observe', None)):
                backend = _safe_attr(bridge, 'backend', None)
                mic_getter = _safe_attr(backend, 'mic_status', None)
        if not callable(mic_getter):
            raise AttributeError('mic_status unavailable')
        return mic_getter()

    def _observe_legacy(self, bridge, include_metrics):
        try:
            running = bool(_safe_attr(bridge, 'running', False))
        except Exception:
            running = False
        backend = _safe_attr(bridge, 'backend', None)
        error = _safe_attr(bridge, 'error', None)
        if not error and backend is not None:
            try:
                error = _safe_attr(backend, 'error', None)
            except Exception:
                error = None
        metrics = {}
        if include_metrics:
            getter = _safe_attr(bridge, 'debug_metrics', None)
            if callable(getter):
                try:
                    value = getter()
                    if isinstance(value, dict):
                        metrics = value
                except Exception:
                    metrics = {}
        mic = None
        mic_summary_fn = _safe_attr(bridge, 'mic_summary', None)
        if not callable(mic_summary_fn) and backend is not None:
            mic_summary_fn = _safe_attr(backend, 'mic_summary', None)
        if callable(mic_summary_fn):
            try:
                value = mic_summary_fn()
                if isinstance(value, dict):
                    mic = dict(value)
            except Exception:
                mic = None
        driver_state = _safe_attr(bridge, 'driver_state', None)
        driver_error = _safe_attr(bridge, 'driver_error', None)
        try:
            cleanup_errors = list(
                _safe_attr(bridge, 'cleanup_errors', None) or [])
        except Exception:
            cleanup_errors = []
        mic_fn = _safe_attr(bridge, 'mic_status', None)
        backend_mic_fn = (
            _safe_attr(backend, 'mic_status', None)
            if backend is not None else None)
        try:
            backend_present = bool(
                backend is not None
                or callable(mic_fn)
                or callable(_safe_attr(bridge, 'mic_summary', None))
                or _safe_attr(bridge, 'backend_present', False))
        except Exception:
            backend_present = backend is not None
        try:
            mic_status_available = bool(
                callable(mic_fn) or callable(backend_mic_fn))
        except Exception:
            mic_status_available = False
        return _normalize_observation({
            'running': running,
            'backend_present': backend_present,
            'mic_status_available': mic_status_available,
            'error': error,
            'driver_state': driver_state,
            'driver_error': driver_error,
            'cleanup_errors': cleanup_errors,
            'metrics': metrics,
            'mic': mic,
        })


def default_observation_port():
    """Return the default read-only observation adapter."""
    return LegacyBridgeObservationAdapter(ProductionBridgeObservationPort())


def _default_factory(**kwargs):
    # Resolve Bridge lazily so production keeps the module's public class and
    # tests can patch ``ds5.bridge.Bridge`` at call time.
    from .bridge import Bridge
    return Bridge(**kwargs)


def _default_find_device(bus=None):
    from .device import find_device
    return find_device(bus)


def _default_enumerate_devices():
    from .device import enumerate_devices
    return enumerate_devices()


class BridgeLifecycle:
    """Deep module owning the Bluetooth bridge lifecycle and observation."""

    def __init__(self, *, status=None, observation_port=None, factory=None,
                 find_device=None, enumerate_devices=None,
                 auto_enabled=None, running_predicate=None,
                 generation_provider=None, factory_kwargs_provider=None,
                 configure_bridge=None, on_bridge_attached=None,
                 on_bridge_detached=None, on_bridge_running=None,
                 clock=None, retry_delay=BRIDGE_RETRY_DELAY,
                 retry_max_delay=BRIDGE_RETRY_MAX_DELAY):
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self._status = status if status is not None else {
            'bridge': 'off',
            'bridge_error': None,
            'bridge_driver_state': None,
            'bridge_driver_error': None,
            'bridge_cleanup_errors': [],
        }
        self._port = observation_port or default_observation_port()
        self._factory = factory or _default_factory
        self._find_device = find_device or _default_find_device
        self._enumerate_devices = (
            enumerate_devices or _default_enumerate_devices)
        self._auto_enabled = auto_enabled or (lambda: False)
        self._running_predicate = running_predicate
        self._generation_provider = generation_provider or (lambda: None)
        self._factory_kwargs_provider = (
            factory_kwargs_provider or (lambda: {}))
        self._configure_bridge = configure_bridge
        self._on_attached = on_bridge_attached or (lambda bridge: None)
        self._on_detached = on_bridge_detached or (lambda bridge: None)
        self._on_running = on_bridge_running or (lambda bridge: None)
        self._clock = clock or time.monotonic
        self._retry_delay = float(retry_delay)
        self._retry_max_delay = float(retry_max_delay)
        self._bridge = None
        self._busy = False
        self._retry_at = 0.0
        self._cleanup_retry = None
        self._cleanup_retry_at = 0.0
        self._cleanup_retry_delay = self._retry_delay

    # ---------- injectable hooks / read-only state ----------
    @property
    def factory(self):
        return self._factory

    @factory.setter
    def factory(self, value):
        self._factory = value or _default_factory

    @property
    def observation_port(self):
        return self._port

    @observation_port.setter
    def observation_port(self, value):
        self._port = value or default_observation_port()

    @property
    def busy(self):
        with self.cond:
            return self._busy

    @property
    def retry_at(self):
        with self.cond:
            return self._retry_at

    @property
    def cleanup_retry(self):
        with self.cond:
            return self._cleanup_retry

    @property
    def cleanup_retry_at(self):
        with self.cond:
            return self._cleanup_retry_at

    @property
    def cleanup_retry_delay(self):
        with self.cond:
            return self._cleanup_retry_delay

    @property
    def status(self):
        return self._status

    # ---------- current bridge ----------
    def current(self):
        with self.cond:
            return self._bridge

    def set_current(self, bridge):
        with self.cond:
            self._bridge = bridge

    def present(self):
        with self.cond:
            return self._bridge is not None or self._busy

    # ---------- read-only observation ----------
    def observe(self, bridge=_UNSET, include_metrics=False):
        if bridge is _UNSET:
            bridge = self.current()
        if bridge is None:
            return None
        return _normalize_observation(
            self._port.observe(bridge, include_metrics=include_metrics))

    def public_error(self, bridge=_UNSET):
        if bridge is _UNSET:
            bridge = self.current()
        if bridge is None:
            return None
        try:
            observed = self.observe(bridge, include_metrics=False)
            if isinstance(observed, dict):
                return observed.get('error')
        except Exception:
            pass
        error = _safe_attr(bridge, 'error', None)
        if not error:
            backend = _safe_attr(bridge, 'backend', None)
            if backend is not None:
                error = _safe_attr(backend, 'error', None)
        return error

    def running(self, bridge=_UNSET):
        if bridge is _UNSET:
            bridge = self.current()
        if bridge is None:
            return False
        try:
            observation = self.observe(bridge, include_metrics=False)
        except Exception:
            return False
        return bool(
            isinstance(observation, dict)
            and observation.get('running', False))

    def mic_status(self, bridge=_UNSET):
        if bridge is _UNSET:
            bridge = self.current()
        if bridge is None:
            return None
        return self._port.mic_status(bridge)

    def snapshot(self, include_metrics=False):
        """Return current state and a read-only observation outside the lock."""
        with self.cond:
            bridge = self._bridge
            busy = self._busy
            retry_at = self._retry_at
            cleanup_retry = self._cleanup_retry
            cleanup_retry_at = self._cleanup_retry_at
            cleanup_retry_delay = self._cleanup_retry_delay
        observation = None
        if bridge is not None:
            try:
                observation = self.observe(
                    bridge, include_metrics=include_metrics)
            except Exception:
                observation = None
        running = bool(
            isinstance(observation, dict)
            and observation.get('running', False))
        return {
            'current': bridge,
            'present': bridge is not None or busy,
            'busy': busy,
            'running': running,
            'observation': observation,
            'retry_at': retry_at,
            'cleanup_retry': cleanup_retry,
            'cleanup_pending': cleanup_retry is not None,
            'cleanup_retry_at': cleanup_retry_at,
            'cleanup_retry_delay': cleanup_retry_delay,
        }

    # ---------- lease protocol ----------
    def _is_running(self):
        predicate = self._running_predicate
        if predicate is None:
            return True
        if callable(predicate):
            try:
                return bool(predicate())
            except Exception:
                return False
        is_set = _safe_attr(predicate, 'is_set', None)
        if callable(is_set):
            try:
                return bool(is_set())
            except Exception:
                return False
        return bool(predicate)

    def acquire_lease(self, *, wait=False, require_running=False):
        with self.cond:
            if wait:
                while self._busy:
                    self.cond.wait()
            elif self._busy:
                return False
            if require_running and not self._is_running():
                return False
            self._busy = True
            return True

    def release_lease(self):
        with self.cond:
            self._busy = False
            self.cond.notify_all()

    @contextmanager
    def lease(self, *, wait=False, require_running=False):
        acquired = self.acquire_lease(
            wait=wait, require_running=require_running)
        try:
            yield acquired
        finally:
            if acquired:
                self.release_lease()

    # ---------- cleaning retry bookkeeping ----------
    @staticmethod
    def cleanup_needs_retry(bridge):
        if bridge is None:
            return False
        if _safe_attr(bridge, 'driver_state', None) == 'restore_failed':
            return True
        if _safe_attr(bridge, 'driver_error', None):
            return True
        if _safe_attr(bridge, 'detach_error', None):
            return True
        if _safe_attr(bridge, 'hidden_modes', None):
            return True
        if _safe_attr(bridge, '_attached', False):
            return True
        if _safe_attr(bridge, 'attached_port', None) is not None:
            return True
        return False

    def merge_error(self, err):
        if not err:
            return
        err = str(err).strip()
        if not err:
            return
        current = self._status.get('bridge_error')
        if not current:
            self._status['bridge_error'] = err
        elif err not in current:
            self._status['bridge_error'] = f'{current}; {err}'

    def capture_diagnostics(self, bridge):
        if bridge is None:
            return
        self._status['bridge_driver_state'] = _safe_attr(
            bridge, 'driver_state', None)
        self._status['bridge_driver_error'] = _safe_attr(
            bridge, 'driver_error', None)
        cleanup = _safe_attr(bridge, 'cleanup_errors', None)
        try:
            self._status['bridge_cleanup_errors'] = [
                str(msg) for msg in (cleanup or [])]
        except Exception:
            self._status['bridge_cleanup_errors'] = []

    def _retain_for_cleanup_locked(self, bridge):
        if bridge is None:
            return
        self.capture_diagnostics(bridge)
        self.merge_error(_safe_attr(bridge, 'error', None))
        self.merge_error(_safe_attr(bridge, 'detach_error', None))
        self.merge_error(_safe_attr(bridge, 'driver_error', None))
        cleanup = _safe_attr(bridge, 'cleanup_errors', None)
        try:
            for msg in (cleanup or []):
                self.merge_error(msg)
        except Exception:
            pass
        if self.cleanup_needs_retry(bridge):
            if self._cleanup_retry is not bridge:
                self._cleanup_retry = bridge
                self._cleanup_retry_at = self._clock() + self._retry_delay
                self._cleanup_retry_delay = self._retry_delay
        elif self._cleanup_retry is bridge:
            self._cleanup_retry = None
            self._cleanup_retry_at = 0.0
            self._cleanup_retry_delay = self._retry_delay

    def _retry_cleanup_owned(self):
        with self.cond:
            bridge = self._cleanup_retry
            if bridge is None:
                return
            if self._clock() < self._cleanup_retry_at:
                return
        stop_err = None
        try:
            bridge.stop()
        except Exception as exc:
            stop_err = f'{type(exc).__name__}: {exc}'
        with self.cond:
            if stop_err:
                self.merge_error(stop_err)
            self._retain_for_cleanup_locked(bridge)
            if self._cleanup_retry is bridge:
                delay = min(
                    self._retry_max_delay,
                    max(self._retry_delay,
                        self._cleanup_retry_delay * 2.0))
                self._cleanup_retry_delay = delay
                self._cleanup_retry_at = self._clock() + delay

    def retry_cleanup_now(self):
        """Run a pending cleanup retry immediately, ignoring backoff."""
        with self.cond:
            self._cleanup_retry_at = 0.0
        with self.lease(wait=True, require_running=False) as acquired:
            if not acquired:
                return
            self._retry_cleanup_owned()

    # ---------- stop / tick ----------
    def _stop_bridge_owned(self, bridge):
        stop_err = None
        if bridge is not None:
            try:
                bridge.stop()
            except Exception as exc:
                stop_err = f'{type(exc).__name__}: {exc}'
        with self.cond:
            if stop_err:
                self.merge_error(stop_err)
            if bridge is not None:
                if self._bridge is bridge:
                    self._bridge = None
                    self._on_detached(bridge)
                self._retain_for_cleanup_locked(bridge)
            self._status['bridge'] = 'off'

    def stop(self):
        with self.lease(wait=True, require_running=False) as acquired:
            if not acquired:
                return None
            with self.cond:
                bridge = self._bridge
            self._stop_bridge_owned(bridge)
            return bridge

    def _construct_bridge(self):
        bridge_kwargs = dict(self._factory_kwargs_provider() or {})
        while True:
            try:
                return self._factory(**bridge_kwargs)
            except TypeError as exc:
                message = str(exc)
                if ('identity_store' in message
                        and 'identity_store' in bridge_kwargs):
                    bridge_kwargs.pop('identity_store', None)
                    continue
                if ('control_arbiter_mode' in message
                        and 'control_arbiter_mode' in bridge_kwargs):
                    bridge_kwargs.pop('control_arbiter_mode', None)
                    continue
                if ('backend_options' in message
                        and 'backend_options' in bridge_kwargs):
                    # Legacy/zero-argument Bridge test doubles.
                    return self._factory()
                raise

    def _observe_quiet(self, bridge):
        if bridge is None:
            return _empty_observation()
        try:
            observation = self.observe(bridge, include_metrics=False)
        except Exception:
            return _empty_observation()
        if isinstance(observation, dict):
            return observation
        return _empty_observation()

    def tick(self, generation=None):
        if (generation is not None
                and generation != self._generation_provider()):
            return
        with self.lease(wait=False, require_running=True) as acquired:
            if not acquired:
                return
            if (generation is not None
                    and generation != self._generation_provider()):
                return
            self._tick_owned()

    def _tick_owned(self):
        # Run pending cleanup retries outside the state lock.
        self._retry_cleanup_owned()
        if not self._is_running():
            return
        want = bool(self._auto_enabled())
        usb_phys = any(
            _safe_attr(dev, 'bus', None) == 'usb'
            and not _safe_attr(dev, 'virtual', False)
            for dev in (self._enumerate_devices() or []))
        with self.cond:
            bridge = self._bridge
        observation = self._observe_quiet(bridge) if bridge is not None \
            else _empty_observation()
        bridge_running = bool(observation.get('running', False))
        if bridge_running:
            if not want or usb_phys:
                self._stop_bridge_owned(bridge)
                with self.cond:
                    self._status['bridge'] = 'usb' if usb_phys else 'off'
            else:
                try:
                    self._on_running(bridge)
                except Exception:
                    pass
            return
        if bridge is not None:
            err = observation.get('error', None)
            stop_err = None
            try:
                bridge.stop()
            except Exception as exc:
                stop_err = f'{type(exc).__name__}: {exc}'
            after_err = None
            try:
                after_observation = self.observe(
                    bridge, include_metrics=False)
                if isinstance(after_observation, dict):
                    after_err = after_observation.get('error', None)
            except Exception:
                after_err = _safe_attr(bridge, 'error', None)
            with self.cond:
                if stop_err:
                    self.merge_error(stop_err)
                self._retain_for_cleanup_locked(bridge)
                if self._bridge is bridge:
                    self._bridge = None
                if want and not usb_phys:
                    self._status['bridge'] = 'error'
                    self.merge_error(after_err or err)
                    self._retry_at = 0.0
        if not self._is_running():
            return
        with self.cond:
            eligible = (
                want and not usb_phys
                and self._bridge is None
                and self._cleanup_retry is None
                and self._clock() >= self._retry_at)
        if eligible:
            bt = self._find_device('bt')
            if bt is not None and not self._is_running():
                return
            if bt is not None:
                bridge = self._construct_bridge()
                if self._configure_bridge is not None:
                    self._configure_bridge(bridge)
                with self.cond:
                    if (not self._is_running()
                            or self._bridge is not None
                            or self._cleanup_retry is not None
                            or self._clock() < self._retry_at):
                        return
                    self._bridge = bridge
                    self._on_attached(bridge)
                started = bridge.start()
                if started and self._is_running():
                    with self.cond:
                        self._status['bridge'] = 'running'
                        self._status['bridge_error'] = None
                        self.capture_diagnostics(bridge)
                    try:
                        self._on_running(bridge)
                    except Exception:
                        pass
                    return
                if started:
                    # stop() cleared running while start() was in flight;
                    # tear the just-started bridge down before returning.
                    stop_err = None
                    try:
                        bridge.stop()
                    except Exception as exc:
                        stop_err = f'{type(exc).__name__}: {exc}'
                    # Read public bridge state outside cond so an
                    # observe()/error property can never block or re-enter
                    # the state lock.
                    err = self.public_error(bridge)
                    with self.cond:
                        if stop_err:
                            self.merge_error(stop_err)
                        if self._bridge is bridge:
                            self._bridge = None
                        self.merge_error(err)
                        self._retain_for_cleanup_locked(bridge)
                        self._status['bridge'] = 'off'
                    return
                err = self.public_error(bridge)
                stop_err = None
                try:
                    bridge.stop()
                except Exception as exc:
                    stop_err = f'{type(exc).__name__}: {exc}'
                after_err = self.public_error(bridge)
                with self.cond:
                    if self._bridge is bridge:
                        self._bridge = None
                    self._retain_for_cleanup_locked(bridge)
                    self._status['bridge'] = 'error'
                    self._status['bridge_error'] = None
                    self.merge_error(after_err or err)
                    self.merge_error(stop_err)
                    self._retry_at = self._clock() + self._retry_delay
            return
        if not want or usb_phys:
            with self.cond:
                self._status['bridge'] = 'usb' if usb_phys else 'off'
