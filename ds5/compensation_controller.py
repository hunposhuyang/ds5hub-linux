"""Actuator compensation lifecycle controller (ADR-0018).

The controller owns the optional actuator-compensation feature end to end:

* config parsing/limits for the ``haptic_compensation_*`` keys;
* profile-store resolution/loading and ``select_profile`` calls;
* compensator construction and installation onto the current output stage
  through an explicit :class:`StageMountPort`;
* the fixed 8-field ``actuator_compensation_status`` schema, provenance
  merging (``research_pending``/load errors) and inactive marking.

It never reaches into Engine private state.  Device identity/firmware
snapshots, config, the render-session mount point, the profile store and the
profile/compensation module functions are all injected explicitly so tests
can substitute fakes without monkeypatching module globals.

This module imports only the standard library at import time.  NumPy is
imported lazily by :class:`ds5.actuator_compensation.ActuatorCompensator` in
its constructor, preserving the ADR-0018 stdlib-only import boundary.
"""
from __future__ import annotations

import math
import threading

from . import actuator_limits

STATUS_FIELDS = (
    'enabled',
    'active',
    'profile_id',
    'reason',
    'research_pending',
    'delay_samples',
    'errors',
    'error',
)
# Backwards-compatible descriptive alias used by tests/docs.
COMPENSATION_STATUS_FIELDS = STATUS_FIELDS

KEY_UNSET = object()


def empty_status():
    """Return a fresh fixed-schema compensation status mapping."""
    return {
        'enabled': False,
        'active': False,
        'profile_id': None,
        'reason': 'disabled',
        'research_pending': False,
        'delay_samples': 0,
        'errors': 0,
        'error': None,
    }


def _fixed_status(status):
    fixed = empty_status()
    if isinstance(status, dict):
        for key in STATUS_FIELDS:
            if key in status:
                fixed[key] = status[key]
    return fixed


def _finite_float(value, default=0.0):
    if isinstance(value, bool):
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return number if math.isfinite(number) else float(default)


def snap_attr(obj, names, default=None):
    """Read a snapshot attribute/mapping key with the legacy precedence."""
    if obj is None:
        return default
    for name in names:
        try:
            if isinstance(obj, dict):
                if name in obj:
                    return obj[name]
            elif hasattr(obj, name):
                value = getattr(obj, name)
                if not callable(value):
                    return value
        except Exception:
            continue
    getter = getattr(obj, 'get', None)
    if callable(getter) and not isinstance(obj, dict):
        for name in names:
            try:
                value = getter(name, None)
            except Exception:
                value = None
            if value is not None:
                return value
    return default


def meta_from_comp(comp, reason, profile_id, research_pending=False, error=None):
    """Build the fixed 8-field status mapping from a compensator instance."""
    delay = 0
    errors = 0
    active = comp is not None
    if comp is not None:
        try:
            status = comp.status()
            if isinstance(status, dict):
                delay = int(status.get('delay_samples', 0) or 0)
                errors = int(status.get('errors', status.get(
                    'compensation_errors', 0)) or 0)
                active = bool(status.get('active', True))
        except Exception:
            pass
    return {
        'enabled': True,
        'active': bool(comp is not None and active),
        'profile_id': profile_id if comp is not None else None,
        'reason': reason,
        'research_pending': bool(research_pending),
        'delay_samples': delay if comp is not None else 0,
        'errors': errors if comp is not None else 0,
        'error': error,
    }


class StageMountPort:
    """Explicit mount-point port adapted to a RenderSession-like object.

    ``current_stage``/``current_token`` read the current generation under the
    audio I/O lock.  ``install``/``replace`` atomically replace the stage's
    compensator (or attach a fresh ``HapticOutputStage`` when the current
    generation has none) and return the previous compensator; the caller owns
    resetting it.  ``uninstall`` replaces the compensator with ``None`` and
    returns the previous one.  Delay-ring state on an existing stage is never
    touched here.
    """

    def __init__(self, *, session=None, audio_io_lock=None,
                 current_generation_provider=None,
                 current_token_provider=None, stage_factory=None):
        self._session = session
        if session is not None:
            self._lock = (
                audio_io_lock
                or getattr(session, 'audio_io_lock', None)
                or threading.RLock())
            current = getattr(session, 'current_locked', None)
            if not callable(current):
                current = current_generation_provider
            token = getattr(session, 'current_token_locked', None)
            if not callable(token):
                token = current_token_provider
            self._current_provider = current
            self._token_provider = token
        else:
            self._lock = audio_io_lock or threading.RLock()
            self._current_provider = current_generation_provider
            self._token_provider = current_token_provider
        self._stage_factory = stage_factory

    @property
    def audio_io_lock(self):
        return self._lock

    def _current_locked(self):
        provider = self._current_provider
        if not callable(provider):
            return None
        return provider()

    def current_generation(self):
        with self._lock:
            return self._current_locked()

    def current_token(self):
        with self._lock:
            if callable(self._token_provider):
                return self._token_provider()
            generation = self._current_locked()
            if generation is None:
                return None
            return getattr(generation, 'token', None)

    def current_stage(self):
        with self._lock:
            generation = self._current_locked()
            if generation is None:
                return None
            return getattr(generation, 'output_stage', None)

    def _create_stage(self, compensator):
        factory = self._stage_factory
        if factory is None:
            from .haptic_output_stage import HapticOutputStage as factory
        return factory(compensator=compensator)

    def install(self, compensator):
        """Install/replace a compensator; return the previous one (if any)."""
        with self._lock:
            generation = self._current_locked()
            if generation is None:
                return None
            stage = getattr(generation, 'output_stage', None)
            if stage is not None:
                try:
                    previous = stage.compensator
                except Exception:
                    previous = None
                stage.replace_compensator(compensator)
                return previous
            if compensator is not None:
                generation.output_stage = self._create_stage(compensator)
            return None

    def replace(self, compensator):
        return self.install(compensator)

    def uninstall(self):
        return self.install(None)


# Descriptive alias for callers/tests naming the adapter after RenderSession.
RenderSessionStageMountPort = StageMountPort


class CompensationController:
    """Own config, profile selection, installation and status for compensation."""

    def __init__(self, *, config_port, identity_provider=None,
                 firmware_provider=None, mount_port=None, store=None,
                 profiles=None, compensation=None,
                 profile_store_factory=None, compensator_factory=None,
                 select_profile_fn=None, profiles_dir_provider=None,
                 stage_factory=None):
        self._config_port = config_port
        self._identity_provider = identity_provider or (lambda: None)
        self._firmware_provider = firmware_provider or (lambda: None)
        self._mount = mount_port if mount_port is not None else StageMountPort()
        self._store = store
        self._profiles = profiles
        self._compensation = compensation
        self._profile_store_factory = profile_store_factory
        self._compensator_factory = compensator_factory
        self._select_profile_fn = select_profile_fn
        self._profiles_dir_provider = profiles_dir_provider
        self._stage_factory = stage_factory
        self._state_lock = threading.RLock()
        self._reconcile_lock = threading.RLock()
        self._status = empty_status()
        self._key = KEY_UNSET
        self._auto_store = None
        self._auto_store_signature = None

    # ---------- store lifecycle ----------
    @property
    def store(self):
        with self._state_lock:
            return self._store

    def set_store(self, store):
        """Replace the injected profile store and invalidate the snapshot key.

        Invalidating the key makes the next :meth:`reconcile` re-evaluate
        against the new store even when config/identity/firmware are
        unchanged.
        """
        with self._state_lock:
            previous = self._store
            self._store = store
            self._auto_store = None
            self._auto_store_signature = None
            self._key = KEY_UNSET
        return previous

    @property
    def current_key(self):
        with self._state_lock:
            return None if self._key is KEY_UNSET else self._key

    @property
    def status_fields(self):
        return STATUS_FIELDS

    # ---------- config parsing / limits ----------
    def _config_opt_value(self, key, default):
        port = self._config_port
        try:
            getter = getattr(port, 'get', None)
            if callable(getter):
                value = getter(key, default)
            elif callable(port):
                value = port(key, default)
            else:
                value = default
        except Exception:
            value = default
        try:
            sanitize = getattr(port, 'sanitize', None)
            if callable(sanitize):
                return sanitize(key, value)
        except Exception:
            pass
        return value

    def _config_bool(self, key, default=False):
        value = self._config_opt_value(key, default)
        return value if isinstance(value, bool) else bool(default)

    def _config_enum(self, key, values, default):
        value = self._config_opt_value(key, default)
        return value if isinstance(value, str) and value in values else default

    def _config_float(self, key, default, lo=None, hi=None):
        value = self._config_opt_value(key, default)
        number = _finite_float(value, default)
        if lo is not None:
            number = max(float(lo), number)
        if hi is not None:
            number = min(float(hi), number)
        return number

    def config(self):
        """Return the sanitized haptic-compensation configuration view."""
        return {
            'enabled': self._config_bool(
                'haptic_compensation_enabled', False),
            'profile': self._config_enum(
                'haptic_compensation_profile', ('auto', 'none'), 'auto'),
            'allow_firmware_mismatch': self._config_bool(
                'haptic_compensation_allow_firmware_mismatch', False),
            'max_boost_db': self._config_float(
                'haptic_compensation_max_boost_db',
                actuator_limits.DEFAULT_CONFIG_MAX_BOOST_DB,
                0.0, actuator_limits.MAX_CONFIG_BOOST_DB),
            'headroom_db': self._config_float(
                'haptic_compensation_headroom_db',
                actuator_limits.DEFAULT_HEADROOM_DB,
                0.0, actuator_limits.MAX_CONFIG_HEADROOM_DB),
        }

    # ---------- snapshot key ----------
    def snapshot_key(self, cfg=None):
        """Return the reconcile key covering config, identity and firmware."""
        if cfg is None:
            cfg = self.config()
        identity = self._identity_provider()
        firmware = self._firmware_provider()
        identity_part = (
            snap_attr(identity, ('device_key', 'key'), ''),
            snap_attr(identity, ('model',), ''),
            snap_attr(identity, ('transport',), ''),
            snap_attr(identity, ('source',), ''),
        )
        firmware_part = (
            snap_attr(firmware, ('source',), 'unknown'),
            snap_attr(firmware, ('fingerprint',), ''),
            bool(snap_attr(firmware, ('usable_for_profile',), False)),
        )
        return (cfg['enabled'], cfg['profile'],
                cfg['allow_firmware_mismatch'],
                float(cfg['max_boost_db']), float(cfg['headroom_db']),
                identity_part, firmware_part)

    def compute_key(self, cfg=None):
        return self.snapshot_key(cfg)

    # ---------- module/factory resolution ----------
    def _profiles_module(self):
        if self._profiles is not None:
            return self._profiles
        from . import actuator_profiles
        return actuator_profiles

    def _compensation_module(self):
        if self._compensation is not None:
            return self._compensation
        from . import actuator_compensation
        return actuator_compensation

    def _select_profile(self, profiles, document, identity, firmware, **kwargs):
        select = self._select_profile_fn
        if select is None:
            select = profiles.select_profile
        return select(document, identity, firmware, **kwargs)

    def _resolve_store(self, profiles, max_boost, headroom):
        with self._state_lock:
            injected = self._store
        if injected is not None:
            return injected
        provider = self._profiles_dir_provider
        if provider is not None:
            directory = provider()
        else:
            directory = profiles.default_profiles_dir()
        signature = (directory, float(max_boost), float(headroom))
        with self._state_lock:
            if (self._auto_store is not None
                    and self._auto_store_signature == signature):
                return self._auto_store
        factory = self._profile_store_factory
        if factory is None:
            factory = profiles.ProfileStore
        try:
            created = factory(
                directory, max_boost_db=max_boost, headroom_db=headroom)
        except TypeError:
            created = factory(directory)
        with self._state_lock:
            self._auto_store = created
            self._auto_store_signature = signature
        return created

    # ---------- evaluation ----------
    def evaluate(self, cfg=None):
        """Return ``(compensator_or_none, status_meta)`` for *cfg*."""
        if cfg is None:
            cfg = self.config()
        if not cfg['enabled']:
            return None, empty_status()
        try:
            profiles = self._profiles_module()
        except Exception as exc:
            return None, meta_from_comp(
                None, 'error', None, error=type(exc).__name__)
        identity = self._identity_provider()
        firmware = self._firmware_provider()
        mode = cfg['profile']
        allow = bool(cfg['allow_firmware_mismatch'])
        max_boost = float(cfg['max_boost_db'])
        headroom = float(cfg['headroom_db'])
        if mode == 'none':
            try:
                selection = self._select_profile(
                    profiles, None, identity, firmware, mode='none',
                    allow_firmware_mismatch=allow,
                    max_boost_db=max_boost, headroom_db=headroom)
                return None, meta_from_comp(
                    None, selection.reason or 'profile_disabled', None,
                    research_pending=selection.research_pending)
            except Exception as exc:
                return None, meta_from_comp(
                    None, 'error', None, error=type(exc).__name__)
        device_key = snap_attr(identity, ('device_key', 'key'), '')
        if not isinstance(device_key, str) or not device_key:
            return None, meta_from_comp(
                None, 'identity_unavailable', None)
        load_error = ''
        try:
            store = self._resolve_store(profiles, max_boost, headroom)
            load_result = store.load(device_key)
            load_error = getattr(load_result, 'error', '') or ''
            selection = self._select_profile(
                profiles, load_result, identity, firmware, mode='auto',
                allow_firmware_mismatch=allow,
                max_boost_db=max_boost, headroom_db=headroom)
        except Exception as exc:
            return None, meta_from_comp(
                None, 'error', None, error=type(exc).__name__)
        if not selection.ok:
            reason = selection.reason or 'no_matching_profile'
            error = None
            if reason not in ('no_matching_profile', 'profile_disabled') \
                    and load_error:
                error = load_error
            return None, meta_from_comp(
                None, reason, None,
                research_pending=selection.research_pending, error=error)
        try:
            compensation = self._compensation_module()
            factory = self._compensator_factory
            if factory is None:
                factory = compensation.ActuatorCompensator
            comp = factory(selection.profile)
        except Exception as exc:
            return None, meta_from_comp(
                None, 'compensator_error', None,
                research_pending=selection.research_pending,
                error=type(exc).__name__)
        meta = meta_from_comp(
            comp, 'selected', selection.profile_id,
            research_pending=selection.research_pending)
        return comp, meta

    # ---------- generation build / reconcile ----------
    def _create_stage(self, compensator, delay_ring):
        factory = self._stage_factory
        if factory is None:
            from .haptic_output_stage import HapticOutputStage as factory
        return factory(compensator=compensator, delay_ring=delay_ring)

    def build_generation(self, delay_ring=None, cfg=None):
        """Build/record compensation resources for a fresh generation.

        Returns ``(stage_or_none, status_meta)`` and updates the stored status
        and reconcile key.  With compensation disabled/no match, a stage is
        only created when *delay_ring* is present (matching legacy behavior).
        """
        with self._reconcile_lock:
            if cfg is None:
                cfg = self.config()
            comp, meta = self.evaluate(cfg)
            stage = None
            if comp is not None or delay_ring is not None:
                stage = self._create_stage(comp, delay_ring)
            self.store_status(meta)
            key = self.snapshot_key(cfg)
            with self._state_lock:
                self._key = key
            return stage, meta

    def store_status(self, status):
        fixed = _fixed_status(status)
        with self._state_lock:
            self._status = fixed
        return fixed

    def reconcile(self):
        """Install/uninstall the compensator when the reconcile key changes."""
        with self._reconcile_lock:
            cfg = self.config()
            key = self.snapshot_key(cfg)
            with self._state_lock:
                if self._key == key:
                    return False
            if not cfg['enabled']:
                self.install(None)
                _comp, meta = self.evaluate(cfg)
                self.store_status(meta)
            else:
                comp, meta = self.evaluate(cfg)
                self.install(comp)
                self.store_status(meta)
            with self._state_lock:
                self._key = key
            return True

    # ---------- mount operations ----------
    @staticmethod
    def _reset_old(old, new):
        if old is None or old is new:
            return
        reset = getattr(old, 'reset', None)
        if callable(reset):
            try:
                reset()
            except Exception:
                pass

    def install(self, comp):
        """Install/replace *comp* (or uninstall when None); reset old comp."""
        if comp is None:
            return self.uninstall()
        old = None
        if self._mount is not None:
            old = self._mount.install(comp)
        self._reset_old(old, comp)
        return old

    def replace(self, comp):
        """Replace the current compensator through the port; reset old."""
        if comp is None:
            return self.uninstall()
        old = None
        if self._mount is not None:
            replacer = getattr(self._mount, 'replace', None)
            if callable(replacer):
                old = replacer(comp)
            else:
                old = self._mount.install(comp)
        self._reset_old(old, comp)
        return old

    def uninstall(self):
        old = None
        if self._mount is not None:
            remover = getattr(self._mount, 'uninstall', None)
            if callable(remover):
                old = remover()
            else:
                old = self._mount.install(None)
        self._reset_old(old, None)
        return old

    def current_stage(self):
        if self._mount is None:
            return None
        try:
            return self._mount.current_stage()
        except Exception:
            return None

    def current_token(self):
        if self._mount is None:
            return None
        try:
            return self._mount.current_token()
        except Exception:
            return None

    # ---------- inactive / status ----------
    def mark_inactive(self):
        with self._state_lock:
            fixed = _fixed_status(self._status)
            fixed['active'] = False
            fixed['profile_id'] = None
            fixed['delay_samples'] = 0
            fixed['errors'] = 0
            self._status = fixed

    def status(self):
        """Return an independent fixed-schema compensation status dict."""
        with self._state_lock:
            base = dict(self._status)
        fixed = _fixed_status(base)
        stage = self.current_stage()
        if stage is not None:
            comp = None
            try:
                comp = stage.compensator
            except Exception:
                comp = None
            if comp is not None:
                try:
                    stage_status = stage.status()
                    if isinstance(stage_status, dict):
                        fixed['active'] = bool(
                            stage_status.get('compensation_active', True))
                        profile_id = stage_status.get('profile_id')
                        if profile_id is not None:
                            fixed['profile_id'] = profile_id
                        errors = stage_status.get(
                            'compensation_errors',
                            stage_status.get('errors', None))
                        if errors is not None:
                            fixed['errors'] = int(errors)
                except Exception:
                    pass
                try:
                    comp_status = comp.status()
                    if isinstance(comp_status, dict):
                        fixed['delay_samples'] = int(
                            comp_status.get('delay_samples', 0) or 0)
                        errors = comp_status.get(
                            'errors', comp_status.get('compensation_errors'))
                        if errors is not None:
                            fixed['errors'] = int(errors)
                except Exception:
                    pass
                if fixed.get('profile_id') is None:
                    try:
                        fixed['profile_id'] = getattr(
                            comp, 'profile_id', None)
                    except Exception:
                        pass
            else:
                fixed['active'] = False
                fixed['profile_id'] = None
                fixed['delay_samples'] = 0
                fixed['errors'] = 0
        return {key: fixed[key] for key in STATUS_FIELDS}


__all__ = [
    'STATUS_FIELDS',
    'COMPENSATION_STATUS_FIELDS',
    'KEY_UNSET',
    'CompensationController',
    'StageMountPort',
    'RenderSessionStageMountPort',
    'empty_status',
    'meta_from_comp',
    'snap_attr',
]
