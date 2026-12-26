"""Per-generation waveform runtime (HapticBus + WaveformPlayer + assets).

A :class:`WaveformRuntime` owns the waveform resources of one audio
generation: the optional :class:`~ds5.haptic_bus.HapticBus`, the optional
:class:`~ds5.waveform_player.WaveformPlayer` attached to it, the lazily
created :class:`~ds5.haptic_assets.HapticAssetLibrary` (plus its error/key
state), the attachment invariant, and the single pause/render state.

The frozen ADR-0014 behaviour lives behind this module:

* ``waveform_bus_enabled=False`` (the default) constructs no runtime, no
  bus/player/library and imports no waveform adapter modules;
* waveform sources take priority over the legacy mixed bed through
  ``HapticBus`` (240-frame crossfade, raw residual/single limiter/safety
  tail); this runtime never reimplements audio math;
* ``WaveformPlayer`` keeps its local cursor and ignores ``start_sample``;
* asset library requests/errors keep their exact schema and stable codes;
* pausing (hold/calibration) freezes source cursors without consuming them;
  sink mute uses ``render_waveform=False`` and also freezes cursors.

Dependencies are injected through explicit factories and ports (config,
clock, status sink, bus/player/library factories), so production uses the
real adapters lazily while tests can supply fakes without patching Engine
internals.  ``waveform_runtime`` intentionally imports only the standard
library at module import time.
"""
from __future__ import annotations

import math
import threading

_WAVEFORM_STATUS_FIELDS = (
    'enabled',
    'bus_enabled',
    'player_attached',
    'assets_dir',
    'assets_ok',
    'asset_count',
    'library_error',
    'player',
)
_WAVEFORM_PLAYER_STATUS_KEYS = (
    'voices',
    'tails',
    'queued',
    'playing',
    'started',
    'stopped',
    'dropped_waveform_starts',
    'dropped_waveforms',
    'dropped_tails',
    'queue_overflows',
    'errors',
)

_NORMALIZED_KEYS = (
    'waveform_enabled',
    'bus_enabled',
    'assets_dir',
    'max_voices',
    'seed',
    'max_file_bytes',
    'max_duration_s',
    'cache_bytes',
    'max_files',
)
_RAW_TO_NORM = {
    'waveform_enabled': 'haptic_waveform_enabled',
    'bus_enabled': 'waveform_bus_enabled',
    'assets_dir': 'haptic_assets_dir',
    'max_voices': 'haptic_waveform_max_voices',
    'seed': 'haptic_waveform_seed',
    'max_file_bytes': 'haptic_asset_max_file_bytes',
    'max_duration_s': 'haptic_asset_max_duration_s',
    'cache_bytes': 'haptic_asset_cache_bytes',
    'max_files': 'haptic_asset_max_files',
}


def _finite_float(value, default=0.0):
    if isinstance(value, bool):
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return number if math.isfinite(number) else float(default)


def _cfg_bool(value, default=False):
    return value if isinstance(value, bool) else bool(default)


def _cfg_int(value, default, lo=None, hi=None):
    if isinstance(value, bool):
        number = int(default)
    else:
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            number = int(default)
    if lo is not None:
        number = max(int(lo), number)
    if hi is not None:
        number = min(int(hi), number)
    return number


def _cfg_float(value, default, lo=None, hi=None):
    number = _finite_float(value, default)
    if lo is not None:
        number = max(float(lo), number)
    if hi is not None:
        number = min(float(hi), number)
    return number


def normalize_waveform_config(source):
    """Return the sanitized waveform config view from *source*.

    *source* may be a normalized mapping (the shape produced by Engine's
    ``_waveform_config``), a raw config mapping / Config-like object using
    the public option keys, a callable returning either, or ``None``.
    Invalid/out-of-range values are clamped exactly like the config schema.
    """
    if callable(source):
        source = source()
    normalized = False
    if isinstance(source, dict):
        normalized = any(key in source for key in _NORMALIZED_KEYS)

    def read(key, default=None):
        raw_key = _RAW_TO_NORM[key]
        if isinstance(source, dict):
            if normalized:
                if key in source:
                    return source[key]
                if raw_key in source:
                    return source[raw_key]
                return default
            return source.get(raw_key, default)
        if source is None:
            return default
        getter = getattr(source, 'get', None)
        if not callable(getter):
            return default
        try:
            value = getter(raw_key, default)
        except Exception:
            value = default
        sanitizer = getattr(source, 'sanitize', None)
        if callable(sanitizer):
            try:
                return sanitizer(raw_key, value)
            except Exception:
                pass
        return value

    return {
        'waveform_enabled': _cfg_bool(read('waveform_enabled', False), False),
        'bus_enabled': _cfg_bool(read('bus_enabled', False), False),
        'assets_dir': (lambda value: value if isinstance(value, str) else '')(read(
            'assets_dir', '')),
        'max_voices': min(_cfg_int(read('max_voices', 8), 8, 1, 8), 8),
        'seed': _cfg_int(read('seed', 0), 0, 0, 0xFFFFFFFF),
        'max_file_bytes': _cfg_int(
            read('max_file_bytes', 16777216), 16777216,
            65536, 134217728),
        'max_duration_s': _cfg_float(
            read('max_duration_s', 30.0), 30.0, 0.05, 120.0),
        'cache_bytes': _cfg_int(
            read('cache_bytes', 33554432), 33554432,
            1048576, 268435456),
        'max_files': _cfg_int(
            read('max_files', 256), 256, 1, 4096),
    }


def waveform_library_key(cfg):
    """Return the canonical asset-library cache key for *cfg*."""
    return (
        cfg['assets_dir'],
        int(cfg['max_file_bytes']),
        float(cfg['max_duration_s']),
        int(cfg['cache_bytes']),
        int(cfg['max_files']),
        int(cfg['seed']),
    )


def empty_waveform_player_status():
    return {key: 0 for key in _WAVEFORM_PLAYER_STATUS_KEYS}


def waveform_error_result(code, message='', *, play_id=None):
    code = str(code or 'waveform_error')
    return {
        'ok': False,
        'play_id': play_id,
        'error': code,
        'message': str(message or code),
    }


def disabled_status(cfg):
    """Build the fixed-shape status snapshot with no runtime resources."""
    cfg = normalize_waveform_config(cfg)
    enabled = bool(cfg['waveform_enabled'] and cfg['bus_enabled'])
    result = {
        'enabled': enabled,
        'bus_enabled': bool(cfg['bus_enabled']),
        'player_attached': False,
        'assets_dir': cfg['assets_dir'],
        'assets_ok': False,
        'asset_count': 0,
        'library_error': None,
        'player': empty_waveform_player_status(),
    }
    return {key: result[key] for key in _WAVEFORM_STATUS_FIELDS}


def release_resources(bus, player=None, library=None):
    """Best-effort release of one waveform resource tuple.

    Mirrors the historical cleanup order: close the library first, then
    reset the bus with ``clear_sources=True`` (which resets the player), and
    fall back to resetting the player alone when the bus cannot reset.
    """
    if library is not None:
        close = getattr(library, 'close', None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    bus_reset = False
    if bus is not None:
        reset = getattr(bus, 'reset', None)
        if callable(reset):
            try:
                reset(clear_sources=True)
                bus_reset = True
            except TypeError:
                try:
                    reset()
                    bus_reset = True
                except Exception:
                    pass
            except Exception:
                pass
    if player is not None and not bus_reset:
        reset = getattr(player, 'reset', None)
        if callable(reset):
            try:
                reset()
            except Exception:
                pass


class WaveformRuntime:
    """Own the waveform resources and control API of one audio generation."""

    def __init__(self, token, config, *, clock=None, status_sink=None,
                 bus_factory=None, player_factory=None, library_factory=None,
                 _initial_config=None):
        self._token = int(token)
        self._config_source = config
        self._clock = clock
        self._status_sink = status_sink
        self._bus_factory = bus_factory or self._default_bus_factory
        self._player_factory = player_factory or self._default_player_factory
        self._library_factory = (library_factory
                                 or self._default_library_factory)
        # Two locks with distinct responsibilities:
        # * ``_control_lock`` serializes control-thread I/O/lifecycle work
        #   (asset library construction/refresh/resolve/list, resource
        #   reconcile/release).  It is never acquired on the audio path.
        # * ``_state_lock`` is a short hot-path lock protecting only shared
        #   reference/status fields and the pause target state.  The audio
        #   thread holds it only for the field snapshot at render entry, never
        #   across bus rendering, decoding or file I/O.
        # Lock order is always ``_control_lock`` -> ``_state_lock``.
        self._control_lock = threading.RLock()
        self._state_lock = threading.RLock()
        # Back-compat alias: the old single lock was only ever a state lock
        # from the audio thread's point of view.
        self._lock = self._state_lock
        self._bus = None
        self._player = None
        self._attached = False
        self._paused = False
        # Audio-thread-owned bookkeeping for applying pause/resume to the bus.
        # ``_paused`` is the desired target set by control/request callers;
        # ``_bus_paused_applied`` is what the audio thread last applied and
        # ``_pause_dirty`` records transient pause/resume pairs that happened
        # between two audio blocks and still require a mix-state reset.
        self._bus_paused_applied = False
        self._pause_dirty = False
        self._library = None
        self._library_error = None
        self._library_message = None
        self._library_key = None
        self._released = False
        cfg = (_initial_config if _initial_config is not None
               else self._read_config())
        if cfg['bus_enabled']:
            bus, player, attached = self._build_resources(cfg)
            self._bus = bus
            self._player = player
            self._attached = attached

    # -- construction / factories ---------------------------------------
    @classmethod
    def create(cls, token, config, *, clock=None, status_sink=None,
               bus_factory=None, player_factory=None, library_factory=None):
        """Return a runtime, or ``None`` when the bus is disabled.

        The disabled path performs no factory calls and no adapter imports.
        """
        cfg = normalize_waveform_config(config)
        if not cfg['bus_enabled']:
            return None
        return cls(
            token, config, clock=clock, status_sink=status_sink,
            bus_factory=bus_factory, player_factory=player_factory,
            library_factory=library_factory, _initial_config=cfg)

    @staticmethod
    def _default_bus_factory():
        from .haptic_bus import HapticBus
        return HapticBus()

    @staticmethod
    def _default_player_factory(*, max_voices, rate):
        from .waveform_player import WaveformPlayer
        return WaveformPlayer(max_voices=max_voices, rate=rate)

    @staticmethod
    def _default_library_factory(assets_dir, **kwargs):
        from .haptic_assets import HapticAssetLibrary
        return HapticAssetLibrary(assets_dir, **kwargs)

    # -- config / properties --------------------------------------------
    def _read_config(self):
        return normalize_waveform_config(self._config_source)

    @property
    def token(self):
        return self._token

    @property
    def generation_token(self):
        return self._token

    @property
    def config(self):
        return self._read_config()

    @property
    def bus(self):
        with self._state_lock:
            return self._bus

    @property
    def player(self):
        with self._state_lock:
            return self._player

    @property
    def library(self):
        with self._state_lock:
            return self._library

    @property
    def library_error(self):
        with self._state_lock:
            return self._library_error

    @property
    def library_message(self):
        with self._state_lock:
            return self._library_message

    @property
    def library_key(self):
        with self._state_lock:
            return self._library_key

    @property
    def attached(self):
        """Attachment invariant: player exists and is registered on bus."""
        return self.player_attached

    @property
    def player_attached(self):
        with self._state_lock:
            if self._released:
                return False
            bus = self._bus
            player = self._player
            fallback = self._attached
        return self._player_attached_for(bus, player, fallback)

    @property
    def paused(self):
        with self._state_lock:
            return bool(self._paused)

    @property
    def released(self):
        with self._state_lock:
            return bool(self._released)

    @property
    def clock(self):
        return self._clock

    @property
    def status_sink(self):
        return self._status_sink

    # -- resource construction / attachment invariant -------------------
    def _build_player(self, cfg):
        max_voices = min(int(cfg['max_voices']), 8)
        return self._player_factory(max_voices=max_voices, rate=48000)

    def _build_resources(self, cfg):
        """Construct ``(bus, player, attached)`` for one config snapshot."""
        if not cfg['bus_enabled']:
            return None, None, False
        bus = self._bus_factory()
        player = None
        attached = False
        if cfg['waveform_enabled']:
            player = self._build_player(cfg)
            add_source = getattr(bus, 'add_source', None)
            if callable(add_source):
                try:
                    add_source(player)
                    attached = self._probe_attached(
                        bus, player, fallback=True)
                except Exception:
                    reset = getattr(player, 'reset', None)
                    if callable(reset):
                        try:
                            reset()
                        except Exception:
                            pass
                    player = None
                    attached = False
        return bus, player, attached

    @staticmethod
    def _probe_attached(bus, player, *, fallback=True):
        """Probe the attachment invariant without touching bus privates."""
        if bus is None or player is None:
            return False
        has_source = getattr(bus, 'has_source', None)
        if callable(has_source):
            try:
                return bool(has_source(player))
            except Exception:
                pass
        snapshot = getattr(bus, 'snapshot', None)
        if callable(snapshot):
            try:
                snap = snapshot()
                if isinstance(snap, dict):
                    return int(snap.get('sources', 0) or 0) > 0
            except Exception:
                pass
        return bool(fallback)

    def _player_attached_for(self, bus, player, fallback=False):
        """Probe attachment for an explicit resource snapshot (no I/O)."""
        if bus is None or player is None:
            return False
        has_source = getattr(bus, 'has_source', None)
        if callable(has_source):
            try:
                return bool(has_source(player))
            except Exception:
                pass
        if fallback:
            return True
        return self._probe_attached(bus, player, fallback=False)

    def _player_attached_locked(self):
        # Caller holds ``_state_lock`` (or is still single-threaded init).
        if self._released:
            return False
        return self._player_attached_for(
            self._bus, self._player, self._attached)

    def _attach_player_to_bus(self, bus, player):
        """Attach *player* to *bus* without touching runtime state fields."""
        if bus is None or player is None:
            return False
        if not self._probe_attached(bus, player, fallback=False):
            add_source = getattr(bus, 'add_source', None)
            if callable(add_source):
                try:
                    add_source(player)
                except Exception:
                    pass
        return self._probe_attached(bus, player, fallback=True)

    def _attach_player_locked(self, player):
        """Attach *player* to the current bus and refresh the invariant."""
        bus = self._bus
        if bus is None or player is None:
            self._attached = False
            return False
        self._attached = self._attach_player_to_bus(bus, player)
        return bool(self._attached)

    def repair_attachment(self):
        """Repair a missing player->bus attachment; returns attached state."""
        with self._control_lock:
            with self._state_lock:
                if self._released:
                    return False
                bus = self._bus
                player = self._player
                fallback = self._attached
            if bus is None or player is None:
                with self._state_lock:
                    if self._bus is bus and self._player is player:
                        self._attached = False
                return False
            if self._player_attached_for(bus, player, fallback):
                with self._state_lock:
                    if self._bus is bus and self._player is player:
                        self._attached = True
                return True
            attached = self._attach_player_to_bus(bus, player)
            with self._state_lock:
                if self._bus is bus and self._player is player:
                    self._attached = bool(attached)
                    return bool(attached)
            return False

    def _capture_resources_locked(self):
        old = (self._bus, self._player, self._library)
        self._bus = None
        self._player = None
        self._attached = False
        self._paused = False
        self._bus_paused_applied = False
        self._pause_dirty = False
        self._library = None
        self._library_error = None
        self._library_message = None
        self._library_key = None
        return old

    def _set_resource_state_locked(self, bus, player, attached):
        """Install one resource tuple and reset audio pause bookkeeping."""
        self._bus = bus
        self._player = player
        self._attached = bool(attached)
        self._paused = False
        self._bus_paused_applied = False
        self._pause_dirty = False

    @staticmethod
    def _has_any(resources):
        return (resources is not None
                and any(item is not None for item in resources))

    # -- configuration reconciliation -----------------------------------
    def reconcile(self, config=None, *, force=False):
        """Reconcile owned resources with *config*.

        Handles disabling (detach/drop resources), forced rebuild, lazy
        player creation/attachment, attachment repair and player removal.
        Returns the old ``(bus, player, library)`` tuple when resources were
        replaced/dropped (caller owns release/deferral), else ``None``.

        Control-plane work runs under ``_control_lock``; ``_state_lock`` is
        only held for atomic field snapshots/updates.  Factory/teardown calls
        happen outside the short state lock so audio-thread ``render()`` entry
        can never wait for them.
        """
        with self._state_lock:
            if self._released:
                return None
        cfg = (normalize_waveform_config(config)
               if config is not None else self._read_config())

        with self._control_lock:
            with self._state_lock:
                if self._released:
                    return None

            if force or not cfg['bus_enabled']:
                built = None
                if force and cfg['bus_enabled']:
                    # Build before mutating so a factory error leaves the
                    # current resources untouched.  The state lock is not held
                    # while factories run.
                    built = self._build_resources(cfg)
                built_to_release = None
                old = None
                with self._state_lock:
                    if self._released:
                        built_to_release = built
                    else:
                        old = self._capture_resources_locked()
                        if built is not None:
                            self._set_resource_state_locked(*built)
                if built_to_release is not None:
                    release_resources(
                        built_to_release[0], built_to_release[1])
                    return None
                return old if self._has_any(old) else None

            # Bus-enabled, non-force reconciliation.
            with self._state_lock:
                bus = self._bus
                released = self._released
            if released:
                return None
            if bus is None:
                built = self._build_resources(cfg)
                built_to_release = None
                with self._state_lock:
                    if self._released:
                        built_to_release = built
                    elif self._bus is None:
                        self._set_resource_state_locked(*built)
                        built = None
                    else:
                        built_to_release = built
                if built_to_release is not None:
                    release_resources(
                        built_to_release[0], built_to_release[1])
                    return None
                if built is not None:
                    # A concurrent install won; discard our build.
                    release_resources(built[0], built[1])
                return None

            if cfg['waveform_enabled']:
                with self._state_lock:
                    player = self._player
                    bus = self._bus
                    fallback_attached = self._attached
                attached = self._player_attached_for(
                    bus, player, fallback_attached) if player is not None else False
                if player is None:
                    new_player = self._build_player(cfg)
                    attach_to = None
                    reset_new = False
                    with self._state_lock:
                        if self._released:
                            reset_new = True
                        elif self._bus is not None and self._player is None:
                            attach_to = self._bus
                        else:
                            reset_new = True
                    if attach_to is not None:
                        attached_new = self._attach_player_to_bus(
                            attach_to, new_player)
                        with self._state_lock:
                            if (not self._released
                                    and self._bus is attach_to
                                    and self._player is None):
                                self._player = new_player
                                self._attached = bool(attached_new)
                            else:
                                reset_new = True
                    if reset_new:
                        reset = getattr(new_player, 'reset', None)
                        if callable(reset):
                            try:
                                reset()
                            except Exception:
                                pass
                    return None
                if bus is not None and not attached:
                    still_attached = self._player_attached_for(
                        bus, player, fallback_attached)
                    if not still_attached:
                        attached_new = self._attach_player_to_bus(
                            bus, player)
                        with self._state_lock:
                            if (not self._released
                                    and self._player is player
                                    and self._bus is bus):
                                self._attached = bool(attached_new)
                    return None
                if attached:
                    with self._state_lock:
                        can_resume = (
                            not self._released
                            and self._player is player
                            and self._bus is bus
                            and self._paused)
                    if (can_resume
                            and self._player_attached_for(
                                bus, player, fallback_attached)):
                        # Match the historical sync contract: resetting the
                        # pause flag on an attached generation lets the next
                        # active block resume from a fresh crossfade.  The bus
                        # itself is only mutated on the audio thread when that
                        # block applies the target state.
                        self.resume()
                return None

            # waveform_enabled=False while the bus stays enabled: remove and
            # immediately reset the player (the bus itself remains active).
            with self._state_lock:
                old_player = self._player
                bus = self._bus
                self._player = None
                self._attached = False
            if old_player is not None:
                if bus is not None:
                    remove_source = getattr(bus, 'remove_source', None)
                    if callable(remove_source):
                        try:
                            remove_source(old_player)
                        except Exception:
                            pass
                reset = getattr(old_player, 'reset', None)
                if callable(reset):
                    try:
                        reset()
                    except Exception:
                        pass
            return None

    # -- pause / render -------------------------------------------------
    def _consume_pause_action_locked(self):
        """Return the next bus pause/resume action; caller holds state lock.

        The desired paused target is recorded by control/request callers
        without touching the audio-thread-owned bus.  This consumes the
        pending transition for the audio thread:
        * desired differs from the last applied state -> pause/resume once;
        * a transient pause->resume pair happened between two blocks while
          the bus was never actually paused -> resume once to clear stale
          mix/crossfade state (matching the historical pause+resume effect);
        * otherwise no call, so repeated requests are idempotent.
        """
        desired = bool(self._paused)
        applied = bool(self._bus_paused_applied)
        dirty = bool(self._pause_dirty)
        if desired != applied:
            self._bus_paused_applied = desired
            self._pause_dirty = False
            return 'pause' if desired else 'resume'
        if dirty:
            self._pause_dirty = False
            if not desired:
                return 'resume'
        return None

    @staticmethod
    def _apply_bus_pause_action(bus, action):
        if bus is None or not action:
            return
        method = getattr(bus, action, None)
        if callable(method):
            method()

    def apply_pause_state(self):
        """Apply a pending pause/resume target to the bus (audio thread).

        Called from the audio-thread block entry points (``render`` and
        ``RenderSession.process_block``).  Idempotent: the bus is only called
        when the desired state actually changed since the last application.
        Returns the applied action name (``'pause'``/``'resume'``) or None.
        """
        with self._state_lock:
            if self._released:
                self._paused = False
                self._bus_paused_applied = False
                self._pause_dirty = False
                return None
            bus = self._bus
            action = (self._consume_pause_action_locked()
                      if bus is not None else None)
            if bus is None:
                self._bus_paused_applied = bool(self._paused)
                self._pause_dirty = False
        self._apply_bus_pause_action(bus, action)
        return action

    def pause(self):
        """Request paused waveform rendering without touching the bus.

        Only the runtime pause target flag is updated under the short state
        lock; the audio thread applies ``bus.pause()`` at its next
        ``render()``/``process_block()`` entry.  Source cursors stay frozen
        because the bus/player are not rendered while paused.
        """
        with self._state_lock:
            if self._released or self._bus is None:
                return
            if self._paused:
                return
            self._paused = True
            self._pause_dirty = True

    def resume(self):
        """Request resumed waveform rendering from a fresh crossfade.

        Idempotent: an unpaused runtime does not change any state (the audio
        thread must not call ``bus.resume()`` every block, which would reset
        the bus crossfade).  The bus mutation is deferred to the audio thread.
        """
        with self._state_lock:
            if self._released or not self._paused:
                return False
            self._paused = False
            if self._bus is not None:
                self._pause_dirty = True
            return True

    def render(self, bed_l, bed_r, start_sample, *, render_waveform=True):
        """Render one block over the legacy bed.

        Returns the bed objects unchanged when there is no bus or the runtime
        is paused/released; otherwise delegates to ``HapticBus.render`` with
        the frozen ``render_waveform`` contract.  The hot-path state lock is
        held only at entry for the resource/pause snapshot; bus pause/resume
        application and rendering execute outside it without any I/O or
        decoding.
        """
        with self._state_lock:
            if self._released:
                return bed_l, bed_r
            bus = self._bus
            paused = bool(self._paused)
            action = (self._consume_pause_action_locked()
                      if bus is not None else None)
        if bus is None:
            return bed_l, bed_r
        self._apply_bus_pause_action(bus, action)
        if paused:
            return bed_l, bed_r
        render = getattr(bus, 'render', None)
        if not callable(render):
            return bed_l, bed_r
        return render(
            bed_l, bed_r, start_sample, render_waveform=render_waveform)

    # -- asset library --------------------------------------------------
    def _ensure_library_locked(self, cfg, *, force=False):
        """Lazily construct/refresh the owned asset library.

        File I/O and NumPy decoding happen only here on the control thread;
        the audio thread only sees immutable assets via the player queue.
        Caller may hold ``_control_lock`` (RLock); all I/O executes under it
        and never while holding ``_state_lock``.
        """
        key = waveform_library_key(cfg)
        with self._control_lock:
            with self._state_lock:
                if (not force and self._library_key == key
                        and (self._library is not None
                             or self._library_error)):
                    return (self._library, self._library_error,
                            self._library_message)
                old_lib = self._library
                self._library = None
                self._library_error = None
                self._library_message = None
                self._library_key = None
            if old_lib is not None:
                try:
                    old_lib.close()
                except Exception:
                    pass

            new_lib = None
            err = None
            msg = None
            assets_dir = cfg['assets_dir']
            if not assets_dir:
                err = 'asset_dir_missing'
                msg = 'haptic_assets_dir is not configured'
            else:
                try:
                    new_lib = self._library_factory(
                        assets_dir,
                        max_file_bytes=cfg['max_file_bytes'],
                        max_duration_s=cfg['max_duration_s'],
                        cache_bytes=cfg['cache_bytes'],
                        max_files=cfg['max_files'],
                        default_seed=cfg['seed'])
                except Exception as exc:
                    try:
                        from .haptic_assets import AssetError
                    except Exception:
                        AssetError = None
                    if AssetError is not None and isinstance(exc, AssetError):
                        err = exc.code
                        msg = exc.message
                    elif isinstance(exc, ValueError):
                        err = 'asset_dir_invalid'
                        msg = str(exc) or err
                    elif (isinstance(getattr(exc, 'code', None), str)
                          and getattr(exc, 'code', '')):
                        err = exc.code
                        msg = str(getattr(exc, 'message', None)
                                  or exc or err)
                    else:
                        err = 'asset_io_error'
                        msg = str(exc) or err
            with self._state_lock:
                old_now = self._library
                self._library = new_lib
                self._library_error = err
                self._library_message = msg if err else None
                self._library_key = key
            if old_now is not None and old_now is not new_lib:
                try:
                    old_now.close()
                except Exception:
                    pass
            return new_lib, err, (msg if err else None)

    # -- control API ----------------------------------------------------
    def status(self):
        """Return the fixed-shape waveform/asset status snapshot."""
        cfg = self._read_config()
        with self._control_lock:
            with self._state_lock:
                if self._released:
                    released = True
                    enabled = False
                    bus = None
                    player = None
                    fallback_attached = False
                else:
                    released = False
                    enabled = bool(
                        cfg['waveform_enabled'] and cfg['bus_enabled'])
                    bus = self._bus
                    player = self._player
                    fallback_attached = self._attached
            if released:
                return disabled_status(cfg)
            player_attached = bool(
                player is not None and bus is not None
                and self._player_attached_for(
                    bus, player, fallback_attached))
            assets_ok = False
            asset_count = 0
            library_error = None
            if enabled:
                lib, lib_err, _lib_msg = self._ensure_library_locked(cfg)
                if lib is not None and lib_err is None:
                    try:
                        assets = lib.list_assets()
                        asset_count = len(assets)
                        assets_ok = True
                    except Exception:
                        library_error = 'asset_io_error'
                else:
                    library_error = str(lib_err or 'asset_dir_missing')
            player_status = empty_waveform_player_status()
            if enabled and player is not None:
                try:
                    raw_status = player.status()
                    if isinstance(raw_status, dict):
                        for key in _WAVEFORM_PLAYER_STATUS_KEYS:
                            if key in raw_status:
                                player_status[key] = raw_status[key]
                except Exception:
                    pass
            result = {
                'enabled': enabled,
                'bus_enabled': bool(cfg['bus_enabled']),
                'player_attached': player_attached,
                'assets_dir': cfg['assets_dir'],
                'assets_ok': assets_ok,
                'asset_count': int(asset_count),
                'library_error': library_error,
                'player': player_status,
            }
            return {key: result[key] for key in _WAVEFORM_STATUS_FIELDS}

    def play(self, request_or_asset_id, **kwargs):
        """Resolve/decode an asset on the control thread and enqueue it."""
        cfg = self._read_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return waveform_error_result(
                'asset_disabled', 'waveform playback is disabled')
        try:
            from .haptic_assets import AssetError
            from .waveform_player import WaveformError, WaveformRequest
        except Exception as exc:
            return waveform_error_result('asset_disabled', str(exc))
        try:
            if isinstance(request_or_asset_id, WaveformRequest):
                if kwargs:
                    return waveform_error_result(
                        'waveform_invalid_request',
                        'keyword arguments are not accepted with '
                        'WaveformRequest')
                request = request_or_asset_id
            else:
                allowed = (
                    'variant', 'loop', 'loop_start_frame', 'loop_end_frame',
                    'intensity', 'pan', 'priority', 'fade_in_ms',
                    'fade_out_ms', 'seed')
                unexpected = [key for key in kwargs if key not in allowed]
                if unexpected:
                    return waveform_error_result(
                        'waveform_invalid_request',
                        f'unexpected keyword argument(s): {unexpected}')
                request = WaveformRequest(
                    asset_id=request_or_asset_id, **kwargs)
        except WaveformError as exc:
            return waveform_error_result(exc.code, exc.message)
        except (TypeError, ValueError) as exc:
            return waveform_error_result(
                'waveform_invalid_request', str(exc))

        with self._control_lock:
            with self._state_lock:
                if self._released:
                    return waveform_error_result(
                        'asset_disabled',
                        'waveform player is not available')
                player = self._player
                bus = self._bus
                fallback_attached = self._attached
            if player is None or bus is None:
                return waveform_error_result(
                    'asset_disabled', 'waveform player is not available')
            if not self._player_attached_for(
                    bus, player, fallback_attached):
                return waveform_error_result(
                    'asset_disabled', 'waveform player is not attached')
            lib, lib_err, lib_msg = self._ensure_library_locked(cfg)
            if lib is None or lib_err is not None:
                return waveform_error_result(
                    lib_err or 'asset_dir_missing',
                    lib_msg or lib_err or 'asset directory unavailable')
            try:
                asset = lib.resolve(
                    request.asset_id, variant=request.variant,
                    seed=request.seed)
            except AssetError as exc:
                return waveform_error_result(exc.code, exc.message)
            except Exception as exc:
                return waveform_error_result(
                    'asset_decode_failed', str(exc))
            with self._state_lock:
                player_now = self._player
                bus_now = self._bus
                fallback_now = self._attached
            if player_now is None or bus_now is None:
                return waveform_error_result(
                    'asset_disabled', 'waveform player is not available')
            if not self._player_attached_for(
                    bus_now, player_now, fallback_now):
                return waveform_error_result(
                    'asset_disabled', 'waveform player is not attached')
            try:
                play_id = player_now.enqueue_start(asset, request)
            except WaveformError as exc:
                return waveform_error_result(exc.code, exc.message)
            except Exception as exc:
                return waveform_error_result(
                    'waveform_invalid_request', str(exc))
            return {
                'ok': True,
                'play_id': int(play_id),
                'error': None,
                'message': '',
            }

    def stop(self, play_id):
        """Enqueue stop for one play_id owned by this runtime's player."""
        cfg = self._read_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return waveform_error_result(
                'asset_disabled', 'waveform playback is disabled')
        try:
            from .waveform_player import WaveformError
        except Exception as exc:
            return waveform_error_result('asset_disabled', str(exc))
        with self._control_lock:
            with self._state_lock:
                if self._released:
                    return waveform_error_result(
                        'asset_disabled',
                        'waveform player is not available')
                player = self._player
                bus = self._bus
                fallback_attached = self._attached
            if (player is None or bus is None
                    or not self._player_attached_for(
                        bus, player, fallback_attached)):
                return waveform_error_result(
                    'asset_disabled', 'waveform player is not available')
            try:
                player.enqueue_stop(play_id)
            except WaveformError as exc:
                return waveform_error_result(exc.code, exc.message)
            except Exception as exc:
                return waveform_error_result(
                    'waveform_invalid_request', str(exc))
            return {
                'ok': True,
                'play_id': play_id,
                'error': None,
                'message': '',
            }

    def stop_all(self):
        """Enqueue stop-all on this runtime's waveform player."""
        cfg = self._read_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return waveform_error_result(
                'asset_disabled', 'waveform playback is disabled')
        try:
            from .waveform_player import WaveformError
        except Exception as exc:
            return waveform_error_result('asset_disabled', str(exc))
        with self._control_lock:
            with self._state_lock:
                if self._released:
                    return waveform_error_result(
                        'asset_disabled',
                        'waveform player is not available')
                player = self._player
                bus = self._bus
                fallback_attached = self._attached
            if (player is None or bus is None
                    or not self._player_attached_for(
                        bus, player, fallback_attached)):
                return waveform_error_result(
                    'asset_disabled', 'waveform player is not available')
            try:
                player.enqueue_stop_all()
            except WaveformError as exc:
                return waveform_error_result(exc.code, exc.message)
            except Exception as exc:
                return waveform_error_result(
                    'waveform_invalid_request', str(exc))
            return {
                'ok': True,
                'play_id': None,
                'error': None,
                'message': '',
            }

    def reload_assets(self):
        """Re-read and validate the asset manifest/library."""
        cfg = self._read_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return {'ok': False, 'error': 'asset_disabled',
                    'asset_count': 0}
        with self._control_lock:
            with self._state_lock:
                if self._released:
                    return {'ok': False, 'error': 'asset_disabled',
                            'asset_count': 0}
                player = self._player
                bus = self._bus
                lib = self._library
                lib_key = self._library_key
            if player is None or bus is None:
                return {'ok': False, 'error': 'asset_disabled',
                        'asset_count': 0}
            key = waveform_library_key(cfg)
            if lib is not None and lib_key == key:
                try:
                    lib.refresh()
                except Exception as exc:
                    code = (getattr(exc, 'code', None)
                            or 'asset_manifest_invalid')
                    msg = (getattr(exc, 'message', None)
                           or str(exc) or code)
                    with self._state_lock:
                        self._library_error = str(code)
                        self._library_message = str(msg)
                    return {
                        'ok': False,
                        'error': str(code),
                        'asset_count': 0,
                    }
                with self._state_lock:
                    self._library_error = None
                    self._library_message = None
                    self._library_key = key
                try:
                    count = len(lib.list_assets())
                except Exception:
                    return {
                        'ok': False,
                        'error': 'asset_io_error',
                        'asset_count': 0,
                    }
                return {'ok': True, 'error': None, 'asset_count': count}
            lib, err, _msg = self._ensure_library_locked(cfg, force=True)
            if lib is None or err is not None:
                return {
                    'ok': False,
                    'error': str(err or 'asset_dir_missing'),
                    'asset_count': 0,
                }
            try:
                count = len(lib.list_assets())
            except Exception:
                return {
                    'ok': False,
                    'error': 'asset_io_error',
                    'asset_count': 0,
                }
            return {'ok': True, 'error': None, 'asset_count': count}

    def list_assets(self):
        """List manifest asset descriptions without reading WAV files."""
        cfg = self._read_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return {'ok': False, 'assets': [], 'error': 'asset_disabled'}
        with self._control_lock:
            with self._state_lock:
                if self._released:
                    return {'ok': False, 'assets': [],
                            'error': 'asset_disabled'}
                player = self._player
                bus = self._bus
            if player is None or bus is None:
                return {'ok': False, 'assets': [],
                        'error': 'asset_disabled'}
            lib, err, _msg = self._ensure_library_locked(cfg)
            if lib is None or err is not None:
                return {
                    'ok': False,
                    'assets': [],
                    'error': str(err or 'asset_dir_missing'),
                }
            try:
                assets = lib.list_assets()
            except Exception:
                return {
                    'ok': False, 'assets': [], 'error': 'asset_io_error'}
            return {'ok': True, 'assets': assets, 'error': None}

    # -- lifecycle ------------------------------------------------------
    def release(self):
        """Release owned resources once (idempotent).

        References are kept for post-teardown inspection/back-compat, but
        the bus/player/library are reset/closed exactly once.  Teardown is
        serialized with control-thread library operations through the
        control lock and never holds the audio hot-path state lock while
        releasing resources.
        """
        with self._control_lock:
            with self._state_lock:
                if self._released:
                    return False
                self._released = True
                bus = self._bus
                player = self._player
                library = self._library
                self._attached = False
                self._paused = False
                self._bus_paused_applied = False
                self._pause_dirty = False
            release_resources(bus, player, library)
            return True

    def __repr__(self):
        with self._state_lock:
            bus = self._bus is not None
            player = self._player is not None
            released = self._released
            attached = bool(self._attached and not released)
            paused = self._paused
        return (f'<WaveformRuntime token={self._token} '
                f'bus={bus} player={player} attached={attached} '
                f'paused={paused} released={released}>')


__all__ = [
    'WaveformRuntime',
    'disabled_status',
    'empty_waveform_player_status',
    'normalize_waveform_config',
    'release_resources',
    'waveform_error_result',
    'waveform_library_key',
]
