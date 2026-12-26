"""Per-engine render session: generation, block rendering, and cleanup.

The render session owns the single monotonic audio-generation token ledger,
the current ``GenerationSnapshot``, the output handle, the block-render
state (stale counter, audio-thread locals, haptic-bus pause flag), and the
single deferred-cleanup ledger used by publish / invalidate / teardown / drop
paths.

Block rendering (``process_block`` / ``write_audio`` / output-stage and mixer
helpers) lives here.  The Engine supplies every external dependency through
explicit provider ports (config, clock, mixer, DSP, telemetry, status sink,
stream mode, active bus, sink mute, calibration hold, output drop); this
module never reaches back into Engine private fields.

Lock protocol (shared with the Engine):

* ``_audio_process_lock`` is always acquired before ``_audio_io_lock``.
* Draining deferred cleanup never waits for ``_audio_process_lock`` while
  holding ``_audio_io_lock``.
* The current generation snapshot and the current shared session mixer are
  never cleared by a deferred/drain path.
"""
import threading
import time

import numpy as np

from .dsp import HOP
from .speaker_stream import (
    CallableStreamModeSource,
    StaticStreamModeSource,
    STREAM_MODE_FULL,
    SpeakerStreamCoordinator,
    lane_has_work,
    lane_is_paused,
)

UNSET = object()


def _validate_waveform_resource_ownership(
        waveform_runtime, *, haptic_bus=None, waveform_player=None,
        waveform_player_attached=False, waveform_library=None,
        waveform_library_error=None, waveform_library_message=None,
        waveform_library_key=None):
    """Reject mixed runtime and legacy waveform ownership on a snapshot."""
    if waveform_runtime is None:
        return
    legacy = []
    if haptic_bus is not None:
        legacy.append('haptic_bus')
    if waveform_player is not None:
        legacy.append('waveform_player')
    if waveform_player_attached:
        legacy.append('waveform_player_attached')
    if waveform_library is not None:
        legacy.append('waveform_library')
    if waveform_library_error is not None:
        legacy.append('waveform_library_error')
    if waveform_library_message is not None:
        legacy.append('waveform_library_message')
    if waveform_library_key is not None:
        legacy.append('waveform_library_key')
    if legacy:
        raise ValueError(
            'waveform_runtime owns the generation waveform resources and '
            'cannot be combined with legacy waveform field(s): '
            + ', '.join(legacy))


class ConfigPort:
    """Read-only config view bound to a live config-object provider."""

    def __init__(self, provider):
        self._provider = provider

    def get(self, key, default=None):
        config = self._provider()
        if config is None:
            return default
        return config.get(key, default)

    def sanitize(self, key, value):
        config = self._provider()
        if config is None:
            return value
        sanitizer = getattr(config, 'sanitize', None)
        if callable(sanitizer):
            try:
                return sanitizer(key, value)
            except Exception:
                pass
        return value


class GenerationSnapshot:
    """Snapshot of one audio session generation.

    Control threads publish a fresh instance under ``_audio_io_lock``.  The
    audio thread snapshots the generation and its references once at
    ``_process_block`` entry, so a stale block can never advance objects that
    belong to a newer generation.

    Field names and construction are compatible with the former
    ``Engine._AudioGeneration`` data bag.
    """

    __slots__ = ('token', 'output_stage', 'cue_lane', 'sync_plan',
                 '_uses_bt_bridge', '_cue_wake', 'waveform_runtime',
                 '_haptic_bus', '_waveform_player',
                 '_waveform_player_attached', '_waveform_library',
                 '_waveform_library_error', '_waveform_library_message',
                 '_waveform_library_key', '_speaker_coordinator')

    def __init__(self, token, output_stage=None, cue_lane=None,
                 sync_plan=None, uses_bt_bridge=False, cue_wake=False,
                 haptic_bus=None,
                 waveform_player=None, waveform_player_attached=False,
                 waveform_library=None, waveform_library_error=None,
                 waveform_library_message=None, waveform_library_key=None,
                 waveform_runtime=None, speaker_coordinator=None):
        _validate_waveform_resource_ownership(
            waveform_runtime, haptic_bus=haptic_bus,
            waveform_player=waveform_player,
            waveform_player_attached=waveform_player_attached,
            waveform_library=waveform_library,
            waveform_library_error=waveform_library_error,
            waveform_library_message=waveform_library_message,
            waveform_library_key=waveform_library_key)
        self.token = int(token)
        self.output_stage = output_stage
        self.cue_lane = cue_lane
        self.sync_plan = sync_plan
        self._uses_bt_bridge = bool(uses_bt_bridge)
        # Set when a new cue is enqueued while a BT bridge stream is not in
        # FULL; lets the engine keep writing speaker audio long enough for
        # BtStreamPipeline to observe speaker_active and enter FULL.
        self._cue_wake = bool(cue_wake)
        self._speaker_coordinator = speaker_coordinator
        # Primary per-generation waveform owner.  The legacy haptic_bus /
        # waveform_* fields below remain as compatibility views for direct
        # RenderSession tests; when a runtime is present, the properties
        # read the runtime's single source of truth.
        self.waveform_runtime = waveform_runtime
        self._haptic_bus = haptic_bus
        self._waveform_player = waveform_player
        self._waveform_player_attached = bool(waveform_player_attached)
        self._waveform_library = waveform_library
        self._waveform_library_error = waveform_library_error
        self._waveform_library_message = waveform_library_message
        self._waveform_library_key = waveform_library_key

    def _validate_waveform_ownership(self):
        _validate_waveform_resource_ownership(
            self.waveform_runtime, haptic_bus=self._haptic_bus,
            waveform_player=self._waveform_player,
            waveform_player_attached=self._waveform_player_attached,
            waveform_library=self._waveform_library,
            waveform_library_error=self._waveform_library_error,
            waveform_library_message=self._waveform_library_message,
            waveform_library_key=self._waveform_library_key)

    def _hidden_legacy_waveform(self):
        runtime = self.waveform_runtime
        if runtime is None:
            return None, None, None
        try:
            runtime_bus = getattr(runtime, 'bus', None)
            runtime_player = getattr(runtime, 'player', None)
            runtime_library = getattr(runtime, 'library', None)
        except Exception:
            runtime_bus = runtime_player = runtime_library = None
        bus = self._haptic_bus
        player = self._waveform_player
        library = self._waveform_library
        if bus is runtime_bus:
            bus = None
        if player is runtime_player:
            player = None
        if library is runtime_library:
            library = None
        return bus, player, library

    def _clear_cue_wake_local(self):
        """Clear only this snapshot's local wake mirror."""
        self._cue_wake = False

    def _attach_speaker_coordinator(self, coordinator):
        self._speaker_coordinator = coordinator

    def _coordinator_binding_view(self):
        coordinator = self._speaker_coordinator
        if coordinator is None:
            return None
        getter = getattr(coordinator, 'binding_view', None)
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:
            return None

    @property
    def uses_bt_bridge(self):
        """Compatibility view over the coordinator's generation binding."""
        view = self._coordinator_binding_view()
        if view is not None and view.token == self.token:
            return bool(view.uses_bt_bridge)
        return bool(self._uses_bt_bridge)

    @uses_bt_bridge.setter
    def uses_bt_bridge(self, value):
        self._uses_bt_bridge = bool(value)

    @property
    def cue_wake(self):
        """Compatibility view over the coordinator's generation binding."""
        if self._speaker_coordinator is None:
            return bool(self._cue_wake)
        view = self._coordinator_binding_view()
        if view is None or view.token != self.token:
            return False
        return bool(view.wake)

    @cue_wake.setter
    def cue_wake(self, value):
        value = bool(value)
        self._cue_wake = value
        if not value and self._speaker_coordinator is not None:
            clear = getattr(
                self._speaker_coordinator, 'clear_generation_wake', None)
            if callable(clear):
                try:
                    clear(self.token)
                except Exception:
                    pass

    @property
    def haptic_bus(self):
        runtime = self.waveform_runtime
        if runtime is not None:
            return getattr(runtime, 'bus', None)
        return self._haptic_bus

    @haptic_bus.setter
    def haptic_bus(self, value):
        self._haptic_bus = value

    @property
    def waveform_player(self):
        runtime = self.waveform_runtime
        if runtime is not None:
            return getattr(runtime, 'player', None)
        return self._waveform_player

    @waveform_player.setter
    def waveform_player(self, value):
        self._waveform_player = value

    @property
    def waveform_player_attached(self):
        runtime = self.waveform_runtime
        if runtime is not None:
            try:
                return bool(runtime.attached)
            except Exception:
                return False
        return bool(self._waveform_player_attached)

    @waveform_player_attached.setter
    def waveform_player_attached(self, value):
        self._waveform_player_attached = bool(value)

    @property
    def waveform_library(self):
        runtime = self.waveform_runtime
        if runtime is not None:
            return getattr(runtime, 'library', None)
        return self._waveform_library

    @waveform_library.setter
    def waveform_library(self, value):
        self._waveform_library = value

    @property
    def waveform_library_error(self):
        runtime = self.waveform_runtime
        if runtime is not None:
            return getattr(runtime, 'library_error', None)
        return self._waveform_library_error

    @waveform_library_error.setter
    def waveform_library_error(self, value):
        self._waveform_library_error = value

    @property
    def waveform_library_message(self):
        runtime = self.waveform_runtime
        if runtime is not None:
            return getattr(runtime, 'library_message', None)
        return self._waveform_library_message

    @waveform_library_message.setter
    def waveform_library_message(self, value):
        self._waveform_library_message = value

    @property
    def waveform_library_key(self):
        runtime = self.waveform_runtime
        if runtime is not None:
            return getattr(runtime, 'library_key', None)
        return self._waveform_library_key

    @waveform_library_key.setter
    def waveform_library_key(self, value):
        self._waveform_library_key = value

    @property
    def attached(self):
        return self.waveform_player_attached

    @attached.setter
    def attached(self, value):
        self.waveform_player_attached = bool(value)

    @property
    def library(self):
        return self.waveform_library

    @library.setter
    def library(self, value):
        self.waveform_library = value

    def __repr__(self):
        return (f'<GenerationSnapshot token={self.token} '
                f'stage={self.output_stage is not None} '
                f'cue_lane={self.cue_lane is not None} '
                f'haptic_bus={self.haptic_bus is not None} '
                f'waveform_player={self.waveform_player is not None} '
                f'waveform_runtime={self.waveform_runtime is not None}>')


class GenerationState:
    """Read-only bundle of the current token, generation, and output."""

    __slots__ = ('token', 'snapshot', 'out')

    def __init__(self, token, snapshot, out=None):
        self.token = int(token)
        self.snapshot = snapshot
        self.out = out

    @property
    def output_stage(self):
        return self.snapshot.output_stage

    @property
    def cue_lane(self):
        return self.snapshot.cue_lane

    @property
    def sync_plan(self):
        return self.snapshot.sync_plan

    @property
    def uses_bt_bridge(self):
        return self.snapshot.uses_bt_bridge

    @property
    def cue_wake(self):
        return self.snapshot.cue_wake

    @property
    def waveform_runtime(self):
        return self.snapshot.waveform_runtime

    @property
    def haptic_bus(self):
        return self.snapshot.haptic_bus

    @property
    def waveform_player(self):
        return self.snapshot.waveform_player

    @property
    def attached(self):
        return self.snapshot.waveform_player_attached

    @property
    def waveform_player_attached(self):
        return self.snapshot.waveform_player_attached

    @property
    def library(self):
        return self.snapshot.waveform_library

    @property
    def waveform_library(self):
        return self.snapshot.waveform_library

    @property
    def waveform_library_error(self):
        return self.snapshot.waveform_library_error

    @property
    def waveform_library_message(self):
        return self.snapshot.waveform_library_message

    @property
    def waveform_library_key(self):
        return self.snapshot.waveform_library_key

    def __repr__(self):
        return (f'<GenerationState token={self.token} '
                f'out={self.out is not None} {self.snapshot!r}>')


class TransitionResult:
    """Result of a teardown or output-drop transition."""

    __slots__ = ('acquired', 'token', 'old_generation', 'old_bus',
                 'old_mixer', 'out')

    def __init__(self, acquired, token, old_generation, old_bus=None,
                 old_mixer=None, out=None):
        self.acquired = bool(acquired)
        self.token = int(token)
        self.old_generation = old_generation
        self.old_bus = old_bus
        self.old_mixer = old_mixer
        self.out = out

    def __repr__(self):
        return (f'<TransitionResult acquired={self.acquired} '
                f'token={self.token} out={self.out is not None} '
                f'old_gen={self.old_generation is not None}>')


class _CleanupEntry:
    """One entry in the single deferred-cleanup ledger."""

    __slots__ = ('kind', 'token', 'payload')

    def __init__(self, kind, token, payload):
        self.kind = kind
        self.token = int(token)
        self.payload = payload


class RenderSession:
    """Own render-generation state and the unified deferred-cleanup ledger."""

    _RETIRED = 'retired'
    _WAVEFORM = 'waveform'
    _MIXER = 'mixer'

    def __init__(self, *, audio_io_lock=None, audio_process_lock=None,
                 clock_provider=None, mixer_provider=None,
                 config_port=None, dsp_provider=None,
                 dsp_refresh_provider=None, telemetry_provider=None,
                 status_provider=None, stream_mode_provider=None,
                 active_bus_provider=None, sink_mute_provider=None,
                 calibration_hold_provider=None,
                 output_drop_provider=None, initial_snapshot=None,
                 speaker_coordinator=None):
        self._audio_io_lock = (audio_io_lock
                               if audio_io_lock is not None
                               else threading.RLock())
        self._audio_process_lock = (audio_process_lock
                                    if audio_process_lock is not None
                                    else threading.RLock())
        self._clock_provider = clock_provider or (lambda: None)
        self._mixer_provider = mixer_provider or (lambda: None)
        self._config_port = config_port
        self._dsp_provider = dsp_provider or (lambda: None)
        self._dsp_refresh_provider = dsp_refresh_provider
        self._telemetry_provider = telemetry_provider or (lambda: None)
        self._status_provider = status_provider or (lambda: None)
        self._stream_mode_provider = (
            stream_mode_provider if stream_mode_provider is not None
            else (lambda: STREAM_MODE_FULL))
        self._refresh_mode_each_block = False
        if speaker_coordinator is None:
            if stream_mode_provider is not None:
                mode_source = CallableStreamModeSource(
                    stream_mode_provider)
                self._refresh_mode_each_block = True
            else:
                mode_source = StaticStreamModeSource(STREAM_MODE_FULL)
            speaker_coordinator = SpeakerStreamCoordinator(
                io_lock=self._audio_io_lock,
                config_port=config_port,
                clock=time.monotonic,
                mode_source=mode_source)
        self._speaker_coordinator = speaker_coordinator
        self._speaker_coordinator.set_lane_sink(
            self.attach_generation_lane)
        self._active_bus_provider = active_bus_provider or (lambda: None)
        self._sink_mute_provider = sink_mute_provider or (lambda: False)
        self._calibration_hold_provider = (
            calibration_hold_provider or (lambda: False))
        self._output_drop_provider = (output_drop_provider
                                      or self._default_output_drop)
        self._token = 0
        self._current_snapshot = None
        self._out = None
        # Block-render state owned here (single source; Engine proxies).
        self._stale_blocks = 0
        self._audio_local = threading.local()
        self._haptic_bus_paused = False
        # Single cleanup ledger guarded by ``_audio_io_lock``.  Entries keep
        # their registration order within each kind; drains always process
        # retired generations, then pending waveform resources, then deferred
        # mixers (the historical cleanup order).
        self._cleanup_ledger = []
        set_token_provider = getattr(
            self._speaker_coordinator, 'set_token_provider', None)
        if callable(set_token_provider):
            set_token_provider(self.current_token_locked)
        if initial_snapshot is not None:
            self.initialize(initial_snapshot)

    # ---------- shared locks / helpers ----------
    @property
    def audio_io_lock(self):
        return self._audio_io_lock

    @property
    def audio_process_lock(self):
        return self._audio_process_lock

    # ---------- block-render state (single source) ----------
    @property
    def stale_blocks(self):
        return int(self._stale_blocks)

    @stale_blocks.setter
    def stale_blocks(self, value):
        self._stale_blocks = int(value)

    @property
    def audio_local(self):
        return self._audio_local

    @audio_local.setter
    def audio_local(self, value):
        self._audio_local = value

    @property
    def haptic_bus_paused(self):
        return bool(self._haptic_bus_paused)

    @haptic_bus_paused.setter
    def haptic_bus_paused(self, value):
        self._haptic_bus_paused = bool(value)

    def acquire_process_cleanup(self, timeout=0.05):
        try:
            return bool(self._audio_process_lock.acquire(timeout=timeout))
        except Exception:
            return False

    def release_process_lock_once(self, acquired):
        if acquired:
            try:
                self._audio_process_lock.release()
            except Exception:
                pass

    @staticmethod
    def token_value(token):
        if isinstance(token, GenerationSnapshot):
            return token.token
        return token

    # ---------- current generation / output ----------
    def initialize(self, snapshot):
        """Install the initial generation snapshot (token 0 by convention)."""
        validate = getattr(snapshot, '_validate_waveform_ownership', None)
        if callable(validate):
            validate()
        uses_bt = snapshot.uses_bt_bridge
        with self._audio_io_lock:
            self._token = int(snapshot.token)
            snapshot._attach_speaker_coordinator(self._speaker_coordinator)
            self._current_snapshot = snapshot
            self._haptic_bus_paused = False
            self._speaker_coordinator.bind_generation(
                self._token, lane=snapshot.cue_lane,
                plan=snapshot.sync_plan,
                uses_bt_bridge=uses_bt)

    @property
    def speaker_coordinator(self):
        return self._speaker_coordinator

    def attach_generation_lane(self, token, lane, plan):
        """Attach a lazily created cue lane to a current generation."""
        try:
            token_value = int(self.token_value(token))
        except (TypeError, ValueError, OverflowError):
            return False
        with self._audio_io_lock:
            snapshot = self._current_snapshot
            if snapshot is None or snapshot.token != token_value:
                return False
            if snapshot.cue_lane is None:
                snapshot.cue_lane = lane
            if snapshot.sync_plan is None and plan is not None:
                snapshot.sync_plan = plan
            return snapshot.cue_lane is lane

    def current_token_locked(self):
        """Return the current token; caller must hold ``_audio_io_lock``."""
        return int(self._token)

    def current_token(self):
        with self._audio_io_lock:
            return int(self._token)

    def set_token(self, token):
        """Directly assign the token ledger value (legacy/test override).

        Normal transitions must use :meth:`publish`, :meth:`invalidate`,
        :meth:`teardown`, or :meth:`drop_output`, which bump monotonically.
        """
        with self._audio_io_lock:
            self._token = int(token)

    def stored_snapshot_locked(self):
        return self._current_snapshot

    def stored_snapshot(self):
        """Return the stored snapshot without token-mismatch fallback."""
        with self._audio_io_lock:
            return self._current_snapshot

    def current_locked(self):
        """Return the current generation; caller holds ``_audio_io_lock``."""
        token = int(self._token)
        gen = self._current_snapshot
        if gen is None or gen.token != token:
            return GenerationSnapshot(token)
        return gen

    def current(self):
        """Return the current generation snapshot (token-safe view)."""
        with self._audio_io_lock:
            return self.current_locked()

    def current_state(self):
        """Return an atomic ``GenerationState`` view."""
        with self._audio_io_lock:
            return GenerationState(
                self._token, self.current_locked(), self._out)

    def is_current(self, token):
        if token is None:
            return True
        value = self.token_value(token)
        with self._audio_io_lock:
            return value == self._token

    @property
    def out(self):
        return self._out

    @out.setter
    def out(self, value):
        self._out = value

    # ---------- cleanup ledger ----------
    def _extract_kind_locked(self, kind):
        keep = []
        taken = []
        for entry in self._cleanup_ledger:
            if entry.kind == kind:
                taken.append(entry)
            else:
                keep.append(entry)
        self._cleanup_ledger = keep
        return taken

    def has_deferred_cleanup(self):
        # The audio thread calls this on every block exit; keep the empty
        # fast path lock-free like the historical three-list check.
        return bool(self._cleanup_ledger)

    def retire_generation_locked(self, gen):
        """Queue a retired generation; caller holds ``_audio_io_lock``."""
        if gen is None:
            return
        if gen is self._current_snapshot:
            # The current generation is never retired/cleared by deferred
            # cleanup, even if a caller passes it explicitly.
            return
        gen_token = self.token_value(gen)
        current_snapshot = self._current_snapshot
        current_token = (
            self.token_value(current_snapshot)
            if current_snapshot is not None else int(self._token))
        # A retired generation must never keep a pending BT cue wake; only
        # drop a genuinely old binding, never the live current-token one.
        if gen_token != current_token:
            self._speaker_coordinator.retire_generation(gen.token)
        for entry in self._cleanup_ledger:
            if entry.kind == self._RETIRED and entry.payload is gen:
                return
        self._cleanup_ledger.append(_CleanupEntry(
            self._RETIRED, gen_token, gen))

    def retire_generation(self, gen):
        with self._audio_io_lock:
            self.retire_generation_locked(gen)

    def defer_mixer_locked(self, mixer):
        """Register a retired session mixer for deferred clear.

        Caller must hold ``_audio_io_lock``.  The entry binds the mixer
        object to the generation token current at registration.  A drain only
        clears a mixer while holding ``_audio_process_lock`` (no block in
        flight) and only when that mixer is not the current session mixer.
        """
        if mixer is None:
            return
        for entry in self._cleanup_ledger:
            if entry.kind == self._MIXER and entry.payload is mixer:
                return
        self._cleanup_ledger.append(_CleanupEntry(
            self._MIXER, int(self._token), mixer))

    def defer_mixer(self, mixer):
        with self._audio_io_lock:
            self.defer_mixer_locked(mixer)

    def forget_deferred_mixer_locked(self, mixer):
        """Drop deferred entries targeting *mixer*; caller holds io lock."""
        self._cleanup_ledger = [
            entry for entry in self._cleanup_ledger
            if not (entry.kind == self._MIXER and entry.payload is mixer)
        ]

    def forget_deferred_mixer(self, mixer):
        with self._audio_io_lock:
            self.forget_deferred_mixer_locked(mixer)

    def defer_waveform_cleanup_locked(self, bus, player=None, library=None):
        """Queue waveform resources for deferred release (io lock held)."""
        self._cleanup_ledger.append(_CleanupEntry(
            self._WAVEFORM, int(self._token), (bus, player, library)))

    def defer_waveform_cleanup(self, bus, player=None, library=None):
        with self._audio_io_lock:
            self.defer_waveform_cleanup_locked(bus, player, library)

    def defer_waveform_runtime_locked(self, runtime):
        """Queue a retired runtime for deferred ``release()`` (io lock held)."""
        if runtime is None:
            return
        self._cleanup_ledger.append(_CleanupEntry(
            self._WAVEFORM, int(self._token), runtime))

    def defer_waveform_runtime(self, runtime):
        with self._audio_io_lock:
            self.defer_waveform_runtime_locked(runtime)

    @staticmethod
    def release_waveform_resources(bus, player, library=None):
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

    def clear_generation_objects(self, gen):
        if gen is None:
            return
        with self._audio_io_lock:
            is_current = gen is self._current_snapshot
        if is_current:
            try:
                gen.cue_wake = False
            except Exception:
                pass
        else:
            # A retired snapshot (including a retro snapshot sharing the
            # current token) must only clear its own local mirror and never
            # clear the active generation binding's wake through the token.
            local_clear = getattr(gen, '_clear_cue_wake_local', None)
            try:
                if callable(local_clear):
                    local_clear()
                elif hasattr(gen, '_cue_wake'):
                    gen._cue_wake = False
            except Exception:
                pass
        lane = getattr(gen, 'cue_lane', None)
        if lane is not None:
            clear_now = getattr(lane, 'clear_now', None)
            if callable(clear_now):
                try:
                    clear_now()
                except Exception:
                    pass
        stage = getattr(gen, 'output_stage', None)
        if stage is not None:
            clear_now = getattr(stage, 'clear_now', None)
            if not callable(clear_now):
                clear_now = getattr(stage, 'reset', None)
            if callable(clear_now):
                try:
                    clear_now()
                except Exception:
                    pass
        runtime = getattr(gen, 'waveform_runtime', None)
        if runtime is not None:
            release = getattr(runtime, 'release', None)
            if callable(release):
                try:
                    release()
                except Exception:
                    pass
            hidden = getattr(gen, '_hidden_legacy_waveform', None)
            if callable(hidden):
                try:
                    hidden_bus, hidden_player, hidden_library = hidden()
                except Exception:
                    hidden_bus = hidden_player = hidden_library = None
                if (hidden_bus is not None or hidden_player is not None
                        or hidden_library is not None):
                    self.release_waveform_resources(
                        hidden_bus, hidden_player, hidden_library)
        else:
            bus = getattr(gen, 'haptic_bus', None)
            player = getattr(gen, 'waveform_player', None)
            library = getattr(gen, 'waveform_library', None)
            if bus is not None or player is not None or library is not None:
                self.release_waveform_resources(bus, player, library)
        self.drain_pending_waveform_cleanup()

    def drain_pending_waveform_cleanup(self):
        with self._audio_io_lock:
            entries = self._extract_kind_locked(self._WAVEFORM)
            current = self._current_snapshot
        current_runtime = (getattr(current, 'waveform_runtime', None)
                           if current is not None else None)
        current_bus = (getattr(current, 'haptic_bus', None)
                       if current is not None else None)
        current_player = (getattr(current, 'waveform_player', None)
                          if current is not None else None)
        current_library = (getattr(current, 'waveform_library', None)
                           if current is not None else None)
        for entry in entries:
            payload = entry.payload
            if (isinstance(payload, (tuple, list))
                    and len(payload) == 3):
                bus, player, library = payload
                if ((bus is not None and bus is current_bus)
                        or (player is not None
                            and player is current_player)
                        or (library is not None
                            and library is current_library)):
                    # Never release resources still owned by the current
                    # generation through the deferred path.
                    continue
                self.release_waveform_resources(bus, player, library)
                continue
            runtime = payload
            if runtime is None or runtime is current_runtime:
                continue
            r_bus = getattr(runtime, 'bus', None)
            r_player = getattr(runtime, 'player', None)
            r_library = getattr(runtime, 'library', None)
            if ((r_bus is not None and r_bus is current_bus)
                    or (r_player is not None
                        and r_player is current_player)
                    or (r_library is not None
                        and r_library is current_library)):
                continue
            release = getattr(runtime, 'release', None)
            if callable(release):
                try:
                    release()
                except Exception:
                    pass

    def clear_retired_generation_objects_locked(self):
        """Clear retired generations; caller must hold ``_audio_process_lock``.

        Holding the process lock guarantees no audio block can still be using
        any retired generation object: a block keeps that lock for its whole
        lifetime, and an unstarted block checks its generation token before
        touching state.
        """
        with self._audio_io_lock:
            entries = self._extract_kind_locked(self._RETIRED)
            current = self._current_snapshot
        for entry in entries:
            gen = entry.payload
            if gen is None or gen is current:
                continue
            self.clear_generation_objects(gen)

    def clear_deferred_mixers_locked(self):
        """Clear deferred old mixers; caller must hold ``_audio_process_lock``.

        Holding the process lock guarantees no audio block is still using any
        deferred mixer: a block holds that lock for its whole lifetime and
        snapshots the mixer under its generation-token check.  The current
        session mixer is never touched: an entry whose mixer is exactly the
        current session mixer means the old object was reinstalled as the
        current one (shared state), so it is skipped and the entry dropped.
        """
        with self._audio_io_lock:
            entries = self._extract_kind_locked(self._MIXER)
            current = self._mixer_provider()
        for entry in entries:
            mixer = entry.payload
            if mixer is None or mixer is current:
                continue
            try:
                mixer.clear()
            except Exception:
                pass

    def drain_deferred(self, timeout=0.0):
        """Drain deferred cleanup only when the process lock can be acquired."""
        if not self.has_deferred_cleanup():
            return True
        acquired = self.acquire_process_cleanup(timeout)
        if not acquired:
            return False
        try:
            self.clear_retired_generation_objects_locked()
            self.drain_pending_waveform_cleanup()
            self.clear_deferred_mixers_locked()
        finally:
            self.release_process_lock_once(True)
        return True

    def pending_cleanup_snapshot(self):
        """Return an independent snapshot of the unified cleanup ledger."""
        with self._audio_io_lock:
            retired = []
            waveform = []
            mixers = []
            for entry in self._cleanup_ledger:
                if entry.kind == self._RETIRED:
                    retired.append(entry.payload)
                elif entry.kind == self._WAVEFORM:
                    waveform.append(entry.payload)
                elif entry.kind == self._MIXER:
                    mixers.append((entry.token, entry.payload))
        return {
            'retired_generations': retired,
            'pending_waveform_cleanup': waveform,
            'deferred_mixer_cleanup': mixers,
            'has_pending': bool(retired or waveform or mixers),
            'total': len(retired) + len(waveform) + len(mixers),
        }

    # ---------- block rendering (moved from Engine) ----------
    @staticmethod
    def speaker_sync_error(code):
        try:
            from .speaker_sync import SpeakerSyncError
            return SpeakerSyncError(code)
        except Exception:
            return ValueError(code)

    @staticmethod
    def cue_lane_has_work(lane):
        """Compatibility delegate to the coordinator's public lane probe."""
        return lane_has_work(lane)

    @staticmethod
    def lane_is_paused(lane):
        """Compatibility delegate to the public lane paused probe."""
        return lane_is_paused(lane)

    def _config_get(self, key, default=None):
        port = self._config_port
        if port is None:
            return default
        getter = getattr(port, 'get', None)
        if callable(getter):
            return getter(key, default)
        return port(key, default)

    def _status_sink(self):
        return self._status_provider()

    def _default_output_drop(self, expected=None, error=None):
        if expected is not None and self._out is expected:
            self.drop_output(expected=expected)

    def safe_mixer_cleanup(self, mixer):
        """Best-effort cleanup after a mixer failure; never raises."""
        if mixer is None:
            return
        for name in ('discard_pending', 'clear'):
            fn = getattr(mixer, name, None)
            if not callable(fn):
                continue
            try:
                fn()
                return
            except Exception:
                continue

    def apply_mixer(self, mixer, wl, wr, enabled):
        if mixer is None:
            return wl, wr
        try:
            out_l, out_r = mixer.process(wl, wr, enabled=enabled)
            return out_l, out_r
        except Exception as exc:
            # Preserve the legacy behavior: report the error, fall back to the
            # DSP (or silent) audio path and still write/advance this block.
            status = self._status_sink()
            if status is not None:
                status['event_error'] = f'{type(exc).__name__}: {exc}'
            self.safe_mixer_cleanup(mixer)
            return wl, wr

    def pause_output_stage(self, stage, frames):
        """Pause/clear an active stage while skipping stage.process.

        Uses only explicit stage capabilities: ``pause_modes()`` pauses
        modes/compensator, and ``advance_pause(frames)`` advances the speaker
        delay-ring zero-fill fade (only rings advertising ``advance_pause``).
        Each call is exception-isolated independently.
        """
        if stage is None:
            return
        pause = getattr(stage, 'pause_modes', None)
        if callable(pause):
            try:
                pause()
            except Exception:
                pass
        advance = getattr(stage, 'advance_pause', None)
        if callable(advance):
            try:
                frames = int(frames)
            except (TypeError, ValueError, OverflowError):
                return
            if frames <= 0:
                return
            try:
                advance(frames)
            except Exception:
                pass

    def apply_output_stage(self, stage, wl, wr, start_sample, plan,
                           bt_mode):
        if stage is None:
            return wl, wr
        try:
            enabled = bool(stage.enabled)
        except Exception:
            enabled = True
        if not enabled:
            return wl, wr
        delay_frames = 0
        delay_enabled = False
        if plan is not None:
            try:
                delay_frames = int(plan.haptic_delay_frames)
            except (TypeError, ValueError, OverflowError):
                delay_frames = 0
            delay_enabled = bool(
                plan.sync_side == 'haptic'
                and delay_frames > 0
                and bt_mode in ('FULL', 'HAPTICS'))
        processor = getattr(stage, 'process', None)
        if not callable(processor):
            return wl, wr
        try:
            result = processor(
                wl, wr, int(start_sample),
                delay_frames=delay_frames,
                delay_enabled=delay_enabled)
        except Exception:
            return wl, wr
        if isinstance(result, (tuple, list)) and len(result) == 2:
            return result[0], result[1]
        return wl, wr

    def record_stale_block(self, telemetry=None, tel_enabled=False):
        self._stale_blocks += 1
        status = self._status_sink()
        if status is not None:
            status['stale_blocks'] = self._stale_blocks
        if tel_enabled and telemetry is not None:
            clock_stale = self._clock_provider()
            sample_pos = (clock_stale.position
                          if clock_stale is not None else 0)
            telemetry.record_block(sample_pos, 0.0, stale=1)

    def generation_is_current(self, explicit_token):
        return self.is_current(explicit_token)

    def _resolve_cue_decision_locked(self, gen, lane, basic_playable,
                                     uses_bt_bridge, bt_mode='FULL',
                                     *, reconcile_live=False):
        token = None
        if gen is not None:
            token = getattr(gen, 'token', gen)
        return self._speaker_coordinator.resolve_cue_gate(
            token, lane=lane, basic_playable=basic_playable,
            uses_bt_bridge=uses_bt_bridge, mode=bt_mode,
            reconcile_live=reconcile_live)

    def resolve_cue_gate_locked(self, gen, lane, basic_playable,
                                uses_bt_bridge, bt_mode='FULL'):
        """Compatibility delegate to the coordinator's explicit gate rule."""
        decision = self._resolve_cue_decision_locked(
            gen, lane, basic_playable, uses_bt_bridge, bt_mode)
        return ('active' if decision.active else 'paused'), decision.wake

    def record_block_telemetry(self, telemetry, t0, clock_obj, mixer_ms):
        total_ms = (time.perf_counter() - t0) * 1000.0
        local = self._audio_local
        late = (getattr(local, 'deadline_late_ms', None)
                if local is not None else None)
        deadline_late_ms = 0.0 if late is None else float(late)
        write_ms = (getattr(local, 'write_ms', None)
                    if local is not None else None)
        cue_drain_ms = (getattr(local, 'cue_drain_ms', None)
                        if local is not None else None)
        write_stale = (bool(getattr(local, 'write_stale', False))
                       if local is not None else False)
        if local is not None:
            local.write_stale = False
        sample_pos = clock_obj.position if clock_obj is not None else 0
        telemetry.record_block(
            sample_pos=sample_pos, process_ms=total_ms,
            deadline_late_ms=deadline_late_ms,
            mixer_ms=mixer_ms, write_ms=write_ms,
            cue_drain_ms=cue_drain_ms,
            stale=1 if write_stale else 0,
            dropped_events=0, inbox_due_rejected=0)

    def process_block(self, block, token=UNSET, clock=UNSET, mixer=UNSET):
        telemetry = self._telemetry_provider()
        tel_enabled = bool(
            telemetry is not None and getattr(telemetry, 'enabled', False))
        t0 = time.perf_counter() if tel_enabled else None
        try:
            with self._audio_process_lock:
                explicit_token = (None if token is UNSET
                                  else self.token_value(token))
                with self._audio_io_lock:
                    if explicit_token is not None:
                        current_token = self.current_token_locked()
                        if explicit_token != current_token:
                            # Stale audio generation: no state/clock/output
                            # changes and no new-generation references
                            # touched.
                            self.record_stale_block(telemetry, tel_enabled)
                            return
                    generation = self.current_locked()
                    stage = generation.output_stage
                    sync_plan = generation.sync_plan
                    generation_runtime = generation.waveform_runtime
                    generation_bus = (generation.haptic_bus
                                      if generation_runtime is None
                                      else None)
                    hold_disabled = (
                        bool(self._calibration_hold_provider())
                        or not self._config_get('haptics_enabled'))
                    basic_playable = (
                        not hold_disabled
                        and not bool(self._sink_mute_provider())
                        and bool(self._config_get('speaker_enabled'))
                        and bool(self._config_get('speaker_cue_enabled')))
                    if self._refresh_mode_each_block:
                        self._speaker_coordinator.refresh_mode()
                    # One block-start decision provides both the stream-mode
                    # snapshot and cue authorization used for the whole block.
                    cue_decision = self._speaker_coordinator.authorize_block(
                        generation.token,
                        basic_playable=basic_playable)
                    bt_mode = cue_decision.mode
                clock_obj = (self._clock_provider()
                             if clock is UNSET else clock)
                mixer_obj = (self._mixer_provider()
                             if mixer is UNSET else mixer)
                if generation_runtime is not None:
                    runtime = generation_runtime
                    bus = None
                else:
                    runtime = None
                    active_bus = self._active_bus_provider()
                    if generation_bus is not None:
                        bus = (generation_bus
                               if active_bus is generation_bus else None)
                    else:
                        bus = active_bus
                advance_len = HOP
                wl = wr = None
                mixer_ms = None
                block_start = (int(clock_obj.position)
                               if clock_obj is not None else 0)
                if tel_enabled:
                    local = self._audio_local
                    if local is not None:
                        local.write_stale = False
                        local.cue_drain_ms = None
                try:
                    left = block[:, 0].astype(np.float64)
                    right = block[:, 1].astype(np.float64)
                    # A generation publish may have raced the state snapshot:
                    # discard before touching shared bus/stage/mixer/cue state.
                    if not self.generation_is_current(explicit_token):
                        self.record_stale_block(telemetry, tel_enabled)
                        return
                    if runtime is not None:
                        # Audio-thread entry: apply any pause/resume target
                        # recorded by control threads before branching into
                        # the hold or active paths.
                        apply_pause = getattr(
                            runtime, 'apply_pause_state', None)
                        if callable(apply_pause):
                            apply_pause()
                    if hold_disabled:
                        # Disabled/calibration hold: always emit silent HOP
                        # zeros.  The mixer is still invoked with enabled=False
                        # for its cleanup side effects, but its returned audio
                        # must never pollute the silent output or the planned
                        # sample advance.
                        if runtime is not None:
                            runtime.pause()
                            apply_pause = getattr(
                                runtime, 'apply_pause_state', None)
                            if callable(apply_pause):
                                apply_pause()
                        elif bus is not None:
                            bus.pause()
                            self.haptic_bus_paused = True
                        self.pause_output_stage(stage, HOP)
                        silent = np.zeros(HOP, np.float32)
                        # A generation publish can race this hold branch after
                        # the earlier stale check: enabled=False drops the
                        # queue and clears synth/timeline/duck of the shared
                        # (session-wide) mixer, so a stale block must never
                        # reach that call.  Re-validate under _audio_io_lock so
                        # the check and the enabled=False call are atomic with
                        # respect to generation publication; the post-call
                        # check below is retained as a second line of defense.
                        with self._audio_io_lock:
                            if (explicit_token is not None
                                    and explicit_token
                                    != self.current_token_locked()):
                                self.record_stale_block(
                                    telemetry, tel_enabled)
                                return
                            if tel_enabled:
                                m0 = time.perf_counter()
                                try:
                                    self.apply_mixer(
                                        mixer_obj, silent, silent.copy(),
                                        False)
                                finally:
                                    mixer_ms = (
                                        (time.perf_counter() - m0) * 1000.0)
                            else:
                                self.apply_mixer(
                                    mixer_obj, silent, silent.copy(), False)
                        if not self.generation_is_current(explicit_token):
                            self.record_stale_block(
                                telemetry, tel_enabled)
                            return
                        wl = np.zeros(HOP, np.float32)
                        wr = np.zeros(HOP, np.float32)
                        advance_len = HOP
                    else:
                        if self._dsp_refresh_provider is not None:
                            self._dsp_refresh_provider()
                        dsp = self._dsp_provider()
                        wl, wr = dsp.process(left, right)
                        # Final stale check after DSP and before any shared
                        # mixer/player/stage/cue/clock advancement.
                        if not self.generation_is_current(explicit_token):
                            self.record_stale_block(
                                telemetry, tel_enabled)
                            return
                        # Output length follows the actual DSP output samples
                        # (HOP in production), never the arbitrary input block
                        # length.
                        advance_len = len(wl)
                        if tel_enabled:
                            m0 = time.perf_counter()
                            try:
                                wl, wr = self.apply_mixer(
                                    mixer_obj, wl, wr, True)
                            finally:
                                mixer_ms = (
                                    (time.perf_counter() - m0) * 1000.0)
                        else:
                            wl, wr = self.apply_mixer(
                                mixer_obj, wl, wr, True)
                        if not self.generation_is_current(explicit_token):
                            self.record_stale_block(
                                telemetry, tel_enabled)
                            return
                        if runtime is not None:
                            runtime.resume()
                            render_waveform = not bool(
                                self._sink_mute_provider())
                            wl, wr = runtime.render(
                                wl, wr, block_start,
                                render_waveform=render_waveform)
                        elif bus is not None:
                            if (self.haptic_bus_paused
                                    or getattr(bus, 'paused', False) is True):
                                bus.resume()
                                self.haptic_bus_paused = False
                            render_waveform = not bool(
                                self._sink_mute_provider())
                            wl, wr = bus.render(
                                wl, wr, block_start,
                                render_waveform=render_waveform)
                        advance_len = len(wl)
                        if stage is not None:
                            sink_mute = bool(self._sink_mute_provider())
                            if sink_mute or bt_mode == 'IDLE':
                                self.pause_output_stage(stage, advance_len)
                            else:
                                wl, wr = self.apply_output_stage(
                                    stage, wl, wr, block_start, sync_plan,
                                    bt_mode)
                            advance_len = len(wl)
                    if advance_len < 0:
                        advance_len = 0
                    self.write_audio(
                        wl, wr, token=explicit_token,
                        start_sample=block_start,
                        cue_decision=cue_decision)
                except BaseException:
                    # A stale old block must not clear the shared mixer or
                    # advance the new generation's clock when its DSP fails.
                    if not self.generation_is_current(explicit_token):
                        self.record_stale_block(telemetry, tel_enabled)
                        return
                    # DSP/other failure cannot produce audio: clean up
                    # tolerantly, advance exactly once by the planned output
                    # length, re-raise.
                    self.safe_mixer_cleanup(mixer_obj)
                    try:
                        if clock_obj is not None and advance_len > 0:
                            clock_obj.advance(int(advance_len))
                    except Exception:
                        pass
                    if tel_enabled:
                        self.record_block_telemetry(
                            telemetry, t0, clock_obj, mixer_ms)
                    raise
                if clock_obj is not None and advance_len > 0:
                    if explicit_token is None:
                        clock_obj.advance(int(advance_len))
                    else:
                        # Keep token validation and clock advancement atomic
                        # with respect to generation publication.
                        with self._audio_io_lock:
                            if explicit_token == self.current_token_locked():
                                clock_obj.advance(int(advance_len))
                if tel_enabled:
                    self.record_block_telemetry(
                        telemetry, t0, clock_obj, mixer_ms)
        finally:
            try:
                self.drain_deferred(timeout=0.0)
            except Exception:
                pass

    def write_audio(self, wl, wr, token=None, *, start_sample=None,
                    cue_mode=None, cue_gate=None, cue_decision=None):
        local = self._audio_local
        telemetry = self._telemetry_provider()
        tel_enabled = bool(
            telemetry is not None and getattr(telemetry, 'enabled', False))
        if tel_enabled and local is None:
            local = threading.local()
            self._audio_local = local
        if local is not None:
            local.cue_drain_ms = None
        t0 = time.perf_counter() if tel_enabled else None
        try:
            stop_event = getattr(local, 'stop_event', None)
            write_error = None
            out = None
            with self._audio_io_lock:
                token_value = (None if token is None
                               else self.token_value(token))
                if (token_value is not None
                        and token_value != self.current_token_locked()):
                    self._stale_blocks += 1
                    status = self._status_sink()
                    if status is not None:
                        status['stale_blocks'] = self._stale_blocks
                    if local is not None:
                        local.write_stale = True
                    return
                if stop_event is not None and stop_event.is_set():
                    return
                out = self._out
                if out is None:
                    return
                n = len(wl)
                buf = np.zeros((n, 4), np.float32)
                if not bool(self._sink_mute_provider()):
                    buf[:, 2] = np.clip(wl, -1, 1)
                    buf[:, 3] = np.clip(wr, -1, 1)
                has_cue = (
                    cue_decision is not None
                    or cue_mode is not None or cue_gate is not None)
                if has_cue:
                    if cue_decision is None:
                        gen = self.current_locked()
                        lane = gen.cue_lane
                        if cue_gate is not None:
                            gate_playable, gate_uses_bt, gate_bt_mode = (
                                cue_gate)
                            cue_decision = (
                                self._speaker_coordinator.resolve_cue_gate(
                                    token_value, lane=lane,
                                    basic_playable=bool(gate_playable),
                                    uses_bt_bridge=bool(gate_uses_bt),
                                    mode=gate_bt_mode,
                                    reconcile_live=False))
                        else:
                            cue_decision = (
                                self._speaker_coordinator.legacy_decision(
                                    token_value, cue_mode, lane=lane))
                    elif not cue_decision.stale:
                        # Block-start mode snapshot stays fixed for staging
                        # and delay, but final wake/basic_playable/lane-work
                        # authorization is re-resolved atomically under
                        # _audio_io_lock.  The resolver reconciles that
                        # block-start snapshot with the coordinator's live
                        # mode so a mid-block transition stays consistent
                        # with wake and playability:
                        # * FULL -> HAPTICS/IDLE must not clear a newly armed
                        #   wake (otherwise the next non-FULL block pauses
                        #   and pause-clears the cue), while the current
                        #   block keeps its block-start FULL semantics;
                        # * IDLE/HAPTICS -> FULL must evaluate playability in
                        #   FULL even though refresh_mode cleared wake
                        #   (otherwise a stale non-FULL decision pause-clears
                        #   the playing/queued cue);
                        # * an old non-wake FULL cue is never resurrected in
                        #   a later non-FULL block.
                        gen = self.current_locked()
                        lane = gen.cue_lane
                        if cue_gate is not None:
                            gate_playable, gate_uses_bt, gate_bt_mode = (
                                cue_gate)
                        else:
                            gate_playable = cue_decision.basic_playable
                            gate_uses_bt = cue_decision.uses_bt_bridge
                            gate_bt_mode = cue_decision.mode
                        cue_decision = self._resolve_cue_decision_locked(
                            gen, lane, bool(gate_playable),
                            bool(gate_uses_bt), gate_bt_mode,
                            reconcile_live=(cue_gate is None))
                    result = self._speaker_coordinator.apply_cue(
                        cue_decision, start_sample, n,
                        measure_drain=tel_enabled)
                    if (tel_enabled and local is not None
                            and result.drain_ms is not None):
                        local.cue_drain_ms = result.drain_ms
                    if result.left is not None and result.right is not None:
                        cl = np.asarray(result.left, dtype=np.float32)
                        cr = np.asarray(result.right, dtype=np.float32)
                        if cl.shape[0] == n and cr.shape[0] == n:
                            buf[:, 0] += cl
                            buf[:, 1] += cr
                            np.clip(buf[:, 0], -1, 1, out=buf[:, 0])
                            np.clip(buf[:, 1], -1, 1, out=buf[:, 1])
                try:
                    out.write_floats(buf)
                except Exception as exc:
                    write_error = exc
            if write_error is not None:
                self._output_drop_provider(
                    expected=out, error=f'alsa: {write_error}')
        finally:
            if tel_enabled:
                elapsed = (time.perf_counter() - t0) * 1000.0
                if local is not None:
                    local.write_ms = elapsed
                    cue_value = getattr(local, 'cue_drain_ms', None)
                    if cue_value is None:
                        local.cue_drain_ms = 0.0
                    else:
                        try:
                            cue_value = float(cue_value)
                            if not np.isfinite(cue_value) or cue_value < 0.0:
                                cue_value = 0.0
                            if cue_value > elapsed:
                                cue_value = elapsed
                            local.cue_drain_ms = cue_value
                        except (TypeError, ValueError, OverflowError):
                            local.cue_drain_ms = 0.0

    # ---------- generation transitions ----------
    def publish(self, stage, lane, plan, uses_bt, out, haptic_bus=None,
                waveform_player=None, waveform_attached=False, *,
                waveform_runtime=None, on_locked=None):
        """Publish a fresh generation; retire the previous one."""
        _validate_waveform_resource_ownership(
            waveform_runtime, haptic_bus=haptic_bus,
            waveform_player=waveform_player,
            waveform_player_attached=waveform_attached)
        acquired = self.acquire_process_cleanup()
        try:
            with self._audio_io_lock:
                self._token += 1
                token = self._token
                old_gen = self._current_snapshot
                self._current_snapshot = GenerationSnapshot(
                    token, output_stage=stage, cue_lane=lane,
                    sync_plan=plan, uses_bt_bridge=uses_bt,
                    haptic_bus=haptic_bus, waveform_player=waveform_player,
                    waveform_player_attached=waveform_attached,
                    waveform_runtime=waveform_runtime,
                    speaker_coordinator=self._speaker_coordinator)
                self._haptic_bus_paused = False
                self._speaker_coordinator.bind_generation(
                    token, lane=lane, plan=plan,
                    uses_bt_bridge=uses_bt)
                self._out = out
                if on_locked is not None:
                    on_locked(token)
                clock = self._clock_provider()
                mixer = self._mixer_provider()
                if old_gen is not None:
                    self.retire_generation_locked(old_gen)
            if acquired:
                self.clear_retired_generation_objects_locked()
                self.drain_pending_waveform_cleanup()
                self.clear_deferred_mixers_locked()
        finally:
            self.release_process_lock_once(acquired)
        return token, old_gen, clock, mixer

    def invalidate(self, clear_objects=True, *, on_locked=None):
        """Invalidate the current generation and install a blank snapshot."""
        acquired = self.acquire_process_cleanup()
        try:
            with self._audio_io_lock:
                self._token += 1
                old_gen = self._current_snapshot
                self._current_snapshot = GenerationSnapshot(
                    self._token,
                    speaker_coordinator=self._speaker_coordinator)
                self._haptic_bus_paused = False
                self._speaker_coordinator.bind_generation(
                    self._token, lane=None, plan=None,
                    uses_bt_bridge=False)
                if on_locked is not None:
                    on_locked(self._token)
                if clear_objects and old_gen is not None:
                    self.retire_generation_locked(old_gen)
            if clear_objects:
                if acquired:
                    self.clear_retired_generation_objects_locked()
                    self.drain_pending_waveform_cleanup()
                    self.clear_deferred_mixers_locked()
        finally:
            self.release_process_lock_once(acquired)
        return old_gen

    def teardown(self, *, on_locked=None):
        """Retire the current output generation, detach output, clear/defer."""
        acquired = self.acquire_process_cleanup(0.05)
        old_gen = None
        old_bus = None
        old_mixer = None
        out = None
        token = self._token
        try:
            with self._audio_io_lock:
                self._token += 1
                token = self._token
                old_gen = self._current_snapshot
                if old_gen is not None:
                    old_bus = getattr(old_gen, 'haptic_bus', None)
                self._current_snapshot = GenerationSnapshot(
                    token, speaker_coordinator=self._speaker_coordinator)
                self._haptic_bus_paused = False
                self._speaker_coordinator.bind_generation(
                    token, lane=None, plan=None, uses_bt_bridge=False)
                if old_gen is not None:
                    self.retire_generation_locked(old_gen)
                out, self._out = self._out, None
                old_mixer = self._mixer_provider()
                if old_mixer is not None and not acquired:
                    # Timeout path: an in-flight block may still hold the
                    # shared mixer.  Register the deferred clear inside this
                    # _audio_io_lock critical section, bound to the now
                    # retired generation; the process-lock-guarded drain only
                    # clears it once it is no longer the current (shared)
                    # mixer and no block can still use it.
                    self.defer_mixer_locked(old_mixer)
                if on_locked is not None:
                    on_locked(token)
            if acquired:
                self.clear_retired_generation_objects_locked()
                self.drain_pending_waveform_cleanup()
                self.clear_deferred_mixers_locked()
                if old_mixer is not None:
                    # Process lock held: no audio block is in flight, so the
                    # retired mixer can no longer be reached by any block.
                    try:
                        old_mixer.clear()
                    except Exception:
                        pass
        finally:
            self.release_process_lock_once(acquired)
        return TransitionResult(
            acquired, token, old_gen, old_bus=old_bus,
            old_mixer=old_mixer, out=out)

    def drop_output(self, expected=None, *, on_locked=None):
        """Invalidate the current generation and detach the output handle.

        Returns ``None`` when *expected* is provided and does not match the
        currently owned output (the historical ``_drop_audio_output`` False
        path).  Otherwise returns a :class:`TransitionResult`.
        """
        acquired = self.acquire_process_cleanup(0.05)
        token = self._token
        old_gen = None
        out = None
        try:
            with self._audio_io_lock:
                if expected is not None and self._out is not expected:
                    return None
                self._token += 1
                token = self._token
                old_gen = self._current_snapshot
                self._current_snapshot = GenerationSnapshot(
                    token, speaker_coordinator=self._speaker_coordinator)
                self._haptic_bus_paused = False
                self._speaker_coordinator.bind_generation(
                    token, lane=None, plan=None, uses_bt_bridge=False)
                if old_gen is not None:
                    self.retire_generation_locked(old_gen)
                out, self._out = self._out, None
                if on_locked is not None:
                    on_locked(token)
            if acquired:
                self.clear_retired_generation_objects_locked()
                self.drain_pending_waveform_cleanup()
                self.clear_deferred_mixers_locked()
        finally:
            self.release_process_lock_once(acquired)
        return TransitionResult(
            acquired, token, old_gen, old_mixer=None, out=out)
