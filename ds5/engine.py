"""Runtime: one DualSense, haptics pipeline, speaker, mic."""
import fcntl
import logging
import os
import stat
import threading
import time

import numpy as np

from . import control_tasks
from . import config as cfgmod
from . import haptic_catalog, hidproto, triggers
from .audio import AudioTuning
from .audio_routing import (
    AudioModuleSinkCommands,
    AudioRouting,
    BackendSinkCommands,
    is_dualsense_sink,
    is_virtual_mic_sink,
    select_switch_default_sink,
)
from .bridge_lifecycle import BridgeLifecycle
from .btcodec import QualityHapticDownsampler
from .control_session import (
    BridgeControlAdapter,
    ControlSession,
    ObservedLink,
    UsbHidrawControlAdapter,
)
from .capabilities import (
    LINK_BT_BRIDGE_VIRTUAL_USB,
    LINK_BT_HID,
    LINK_UNKNOWN,
    LINK_USB_WIRED,
    MODEL_DUALSENSE,
    MODEL_DUALSENSE_EDGE,
    MODEL_UNKNOWN,
    build_capabilities,
)
from .compensation_controller import (
    CompensationController,
    StageMountPort,
)
from .device import HidDevice, enumerate_devices, find_device
from .device_identity import (
    BridgeIdentity,
    DeviceIdentity,
    FIRMWARE_SOURCE_USB_LIVE,
    FirmwareSnapshot,
    IdentityStore,
    IDENTITY_SOURCE_BT_MAC,
    IDENTITY_SOURCE_UNKNOWN,
    IDENTITY_SOURCE_USB_SERIAL,
)
from .latency_telemetry import LatencyTelemetry
from .monitor_session import MonitorSession
from .render_session import (
    ConfigPort,
    GenerationSnapshot,
    RenderSession,
    UNSET as _UNSET,
)
from .runtime_status import RuntimeSources, RuntimeStatus
from .sample_clock import SampleClock
from .speaker_stream import (
    BridgeStreamModeSource,
    SpeakerStreamCoordinator,
    create_speaker_cue_lane,
)
from .timebase import TimebaseAuthority
from .waveform_runtime import disabled_status, waveform_error_result

HOP = 480
log = logging.getLogger(__name__)

def _finite_float(value, default=0.0):
    if isinstance(value, bool):
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return number if np.isfinite(number) else float(default)


_AUDIO_MODES = ('FULL', 'HAPTICS', 'IDLE')


def _thread_alive(thread):
    if thread is None:
        return False
    try:
        return thread.is_alive() is True
    except Exception:
        return False


def _public_attr(obj, name, default=None):
    """Read a public attribute, isolating property/getter failures."""
    if obj is None:
        return default
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


class PadLink:
    """Owns the hidraw handle and writes output reports to the controller."""

    def __init__(self, dev: HidDevice, debug=None):
        self.dev = dev
        self.debug = debug
        self.dev.open(nonblocking=False)
        self.lock = threading.Lock()
        self.feature_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._closed = False
        self.seq = 0
        self.battery = None
        self.error = None
        self.stop = threading.Event()
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        try:
            self.reader.start()
        except Exception:
            try:
                self.dev.close()
            except Exception:
                pass
            raise

    def _debug_enabled(self):
        # The virtual USB device is fed by the bridge; the bridge backend
        # already records the physical BT input/output, so avoid double counts.
        return (self.debug is not None
                and not bool(getattr(self.dev, 'virtual', False)))

    def _read_loop(self):
        while not self.stop.is_set():
            try:
                r = self.dev.read_report(size=78 if self.dev.bus == 'bt' else 64, timeout_ms=40)
            except OSError as exc:
                if not self.error:
                    self.error = str(exc) or type(exc).__name__
                self.stop.set()
                return
            if not r:
                continue
            try:
                inp = hidproto.parse_input_bt(r) if self.dev.bus == 'bt' else hidproto.parse_input_usb(r)
            except Exception:
                if self._debug_enabled():
                    self.debug.record_input_error()
                continue
            if inp:
                if inp.get('battery'):
                    self.battery = inp['battery']
                if self._debug_enabled():
                    try:
                        self.debug.record_input(
                            r, inp, bus=self.dev.bus,
                            virtual=bool(getattr(self.dev, 'virtual', False)))
                    except Exception:
                        pass

    def _record_output(self, rep):
        if not self._debug_enabled():
            return
        try:
            self.debug.record_output(rep, source=f'pad-{self.dev.bus}')
        except Exception:
            pass

    def write(self, data):
        with self.lock:
            try:
                self.dev.write_report(data)
                self._record_output(data)
                return True
            except OSError:
                if self._debug_enabled():
                    self.debug.record_output_error()
                return False

    def send_output(self, **fields):
        with self.lock:
            if self.dev.bus == 'bt':
                self.seq = (self.seq + 1) & 0x0F
                rep = hidproto.bt_output(self.seq, **fields)
            else:
                rep = hidproto.usb_output(**fields)
            try:
                self.dev.write_report(rep)
                self._record_output(rep)
                return True
            except OSError:
                if self._debug_enabled():
                    self.debug.record_output_error()
                return False

    def get_feature(self, report_id, size=64):
        """Read a HID feature report (serialized with other feature access)."""
        with self.feature_lock:
            return self.dev.get_feature(report_id, size=size)

    def set_feature(self, report_id, data):
        """Write a HID feature report (serialized with other feature access)."""
        with self.feature_lock:
            return self.dev.set_feature(report_id, data)

    def close(self):
        self.stop.set()
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            if self.reader is not threading.current_thread():
                try:
                    self.reader.join(0.3)
                except Exception:
                    pass
            try:
                self.dev.close()
            except Exception as exc:
                if not self.error:
                    self.error = str(exc) or type(exc).__name__


class Engine:
    def __init__(self, config: cfgmod.Config, manage_bridge=True, clock=None,
                 identity_store=None, compensation_dependencies=None):
        self.config = config
        self._telemetry = LatencyTelemetry(
            enabled=bool(self.config.get('latency_telemetry_enabled', False)))
        self.manage_bridge = bool(manage_bridge)
        self._identity_store = identity_store
        self._device_identity = None
        self._firmware_snapshot = None
        self._capabilities = None
        self.link = None
        self.running = threading.Event()
        self._lifecycle_lock = threading.RLock()
        self._lifecycle_cond = threading.Condition(self._lifecycle_lock)
        self._stopping = False
        self._stopping_thread = None
        self._generation = 0
        self._deferred_cleanup = False
        self.status = {'device': None, 'bus': None, 'virtual': False, 'battery': None, 'haptics': False,
                       'mic': False, 'audio': False, 'monitor': False,
                       'monitor_error': None, 'audio_backend': None, 'error': None,
                       'bridge': 'off', 'bridge_error': None,
                       'bridge_driver_state': None,
                       'bridge_driver_error': None,
                       'bridge_cleanup_errors': [],
                       'stale_blocks': 0,
                       'event_port': None, 'event_error': None,
                       'mic_level': 0.0, 'mic_input_rms': 0.0, 'mic_output_rms': 0.0,
                       'mic_error': None, 'mic_denoise': False, 'mic_gate': False,
                       'mic_rnnoise': False, 'mic_rnnoise_available': False,
                       'mic_gate_threshold_db': _finite_float(
                           config.get('mic_gate_threshold_db'), -55.0),
                       'mic_strength': _finite_float(
                           config.get('mic_denoise_strength'), 0.3),
                       'sink_volume': 1.0, 'sink_muted': False,
                       'default_sink': '', 'default_sink_is_dualsense': False,
                       'default_sink_warning': None,
                       'default_sink_restored': False,
                       'can_switch_default_sink': False,
                       'control_error': None}
        self._bridge_lifecycle = BridgeLifecycle(
            status=self.status,
            find_device=lambda bus=None: find_device(bus),
            enumerate_devices=lambda: enumerate_devices(),
            auto_enabled=self._bridge_auto_on,
            running_predicate=self.running.is_set,
            generation_provider=lambda: self._generation,
            factory_kwargs_provider=self._bridge_lifecycle_factory_kwargs,
            configure_bridge=self._configure_managed_bridge,
            on_bridge_attached=self._bridge_did_attach,
            on_bridge_detached=self._bridge_did_detach,
            on_bridge_running=self._bridge_became_running,
        )
        self._lock_fd = None
        self._lock_extra_fds = []
        self._run_thread = None
        self._bridge_thread = None
        self._engine = None
        self._backend = None
        self._mic = None
        self._card = None
        self._sink = None
        self._using_pw = False
        self._audio_io_lock = threading.RLock()
        self._audio_process_lock = threading.RLock()
        self._waveform_lock = threading.RLock()
        self._sample_clock = SampleClock(48000)
        self._retiring_audio_threads = []
        self._audio_stop = threading.Event()
        self._sink_vol = 1.0
        self._sink_mute = False
        # Kept at 1.0: the user's sink volume is respected as-is (no
        # inverse-cubic boost / saturation).
        self._haptic_comp = 1.0
        self._timebase_authority = TimebaseAuthority()
        self._config_port = ConfigPort(lambda: self.config)
        self._clock = clock or time.monotonic
        self._bridge_control_port = BridgeControlAdapter(
            bridge_provider=lambda: self._current_bridge())
        self._control_session = ControlSession(
            config_port=self._config_port,
            status_sink=self.status,
            error_sink=self._record_status_error,
            clock=self._clock,
            link_provider=lambda: self.link,
            bridge_port_provider=lambda: self._bridge_control_port,
            usb_coordinator_factory=UsbHidrawControlAdapter(),
            scheduler_factory=lambda coordinator, clk:
                control_tasks.ControlTaskScheduler(
                    coordinator, clock=clk),
            trigger_sink=self._apply_triggers_off,
        )
        # The coordinator starts in FULL until an actual active bridge /
        # virtual USB device is observed.  A bare connection='bt'
        # configuration can fall back to a raw BT hidraw link with no bridge,
        # which must remain playable.
        self._speaker_stream = SpeakerStreamCoordinator(
            io_lock=self._audio_io_lock,
            config_port=self._config_port,
            timebase=self._timebase_authority,
            clock=self._clock,
            mode_source=BridgeStreamModeSource(
                self._bridge_lifecycle,
                uses_bt_bridge_provider=lambda: self._uses_bt_bridge_for(None)),
            lane_factory=create_speaker_cue_lane,
            transport_provider=lambda dev=None: self._speaker_transport(dev),
        )
        self._routing = AudioRouting(clock=self._clock)
        self._mic_default_sink_check_at = 0.0
        self._vol_check_at = 0.0
        self._tap_check_at = 0.0
        self._audio_retry_at = 0.0
        self._mic_retry_at = 0.0
        self._event_inbox = None
        self._event_server = None
        self._haptic_mixer = None
        self._prepared_synth = None
        from .debug import DebugState
        from . import haptic_profiles
        self._debug = DebugState()
        self._profile_signature = haptic_profiles.config_signature(config)
        self._calibration_hold = False
        self._calibration_lock = threading.RLock()
        self._calibration_session = None
        self._history = None
        self._render_session = RenderSession(
            audio_io_lock=self._audio_io_lock,
            audio_process_lock=self._audio_process_lock,
            clock_provider=lambda: self._sample_clock,
            mixer_provider=lambda: self._haptic_mixer,
            config_port=self._config_port,
            dsp_provider=lambda: self._engine,
            dsp_refresh_provider=lambda: self._maybe_refresh_dsp_profile(),
            telemetry_provider=lambda: self._telemetry,
            status_provider=lambda: self.status,
            speaker_coordinator=self._speaker_stream,
            active_bus_provider=lambda: self._haptic_bus,
            sink_mute_provider=lambda: self._sink_mute,
            calibration_hold_provider=lambda: self._calibration_hold,
            output_drop_provider=lambda **kw: self._drop_audio_output(**kw),
        )
        compensation_deps = dict(compensation_dependencies or {})
        controller_kwargs = {
            'config_port': self._config_port,
            'identity_provider': lambda: self._device_identity,
            'firmware_provider': lambda: self._firmware_snapshot,
            'mount_port': StageMountPort(
                session=self._render_session,
                audio_io_lock=self._audio_io_lock,
                stage_factory=compensation_deps.get('stage_factory')),
        }
        controller_kwargs.update(compensation_deps)
        self._compensation_controller = CompensationController(
            **controller_kwargs)
        self._render_session.initialize(self._initial_audio_generation())
        self._monitor_session = MonitorSession(
            audio_io_lock=self._audio_io_lock,
            backend_provider=lambda: getattr(self, '_backend', None),
            sink_provider=lambda: getattr(self, '_sink', None),
            routing_default_observer=self._monitor_observe_routing_default,
            current_default_provider=self._monitor_current_routing_default,
            telemetry=self._telemetry,
            tuning_provider=self._audio_tuning,
            clock=self._clock,
            audio_running_predicate=self._monitor_audio_ready,
            status_sink=self.status,
        )

    # ---------- MonitorSession wiring hooks ----------
    def _monitor_audio_ready(self):
        if getattr(self, '_out', None) is None:
            return False
        audio_thread = getattr(self, '_audio_thread', None)
        return audio_thread is None or _thread_alive(audio_thread)

    def _monitor_observe_routing_default(self, backend, wait=False):
        return self._observe_default_snapshot(backend=backend, wait=wait)

    def _monitor_current_routing_default(self, backend):
        return self._routing.current_default(BackendSinkCommands(backend))

    def _refresh_tap_if_needed(self):
        """Thin compatibility delegate to MonitorSession.refresh()."""
        self._monitor_session.refresh()

    # ---------- CompensationController compatibility proxies ----------
    @property
    def compensation_controller(self):
        """Return the Engine's owned CompensationController (read-only)."""
        return self._compensation_controller

    @property
    def _actuator_profile_store(self):
        return self._compensation_controller.store

    @_actuator_profile_store.setter
    def _actuator_profile_store(self, store):
        self._compensation_controller.set_store(store)

    # ---------- RenderSession compatibility proxies ----------
    @property
    def _audio_generation(self):
        return self._render_session.current_token()

    @_audio_generation.setter
    def _audio_generation(self, value):
        self._render_session.set_token(value)

    @property
    def _audio_generation_state(self):
        return self._render_session.stored_snapshot()

    @property
    def _retired_audio_generations(self):
        return self._render_session.pending_cleanup_snapshot()[
            'retired_generations']

    @property
    def _deferred_mixer_cleanup(self):
        return self._render_session.pending_cleanup_snapshot()[
            'deferred_mixer_cleanup']

    @property
    def _pending_waveform_cleanup(self):
        return self._render_session.pending_cleanup_snapshot()[
            'pending_waveform_cleanup']

    @property
    def _out(self):
        return self._render_session.out

    @_out.setter
    def _out(self, value):
        self._render_session.out = value

    @property
    def _stale_blocks(self):
        return self._render_session.stale_blocks

    @_stale_blocks.setter
    def _stale_blocks(self, value):
        self._render_session.stale_blocks = value

    @property
    def _audio_local(self):
        return self._render_session.audio_local

    @_audio_local.setter
    def _audio_local(self, value):
        self._render_session.audio_local = value

    def _current_waveform_runtime(self):
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            return getattr(gen, 'waveform_runtime', None)

    @property
    def waveform_runtime(self):
        """Return the current generation's WaveformRuntime (or None)."""
        return self._current_waveform_runtime()

    @property
    def _haptic_bus(self):
        """Read-only compatibility view of the current runtime bus."""
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            runtime = getattr(gen, 'waveform_runtime', None)
            if runtime is not None:
                return runtime.bus
            return getattr(gen, 'haptic_bus', None)

    @property
    def _waveform_player(self):
        """Read-only compatibility view of the current runtime player."""
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            runtime = getattr(gen, 'waveform_runtime', None)
            if runtime is not None:
                return runtime.player
            return getattr(gen, 'waveform_player', None)

    @property
    def _haptic_bus_paused(self):
        runtime = self._current_waveform_runtime()
        if runtime is not None:
            return bool(runtime.paused)
        return self._render_session.haptic_bus_paused

    @_haptic_bus_paused.setter
    def _haptic_bus_paused(self, value):
        runtime = self._current_waveform_runtime()
        if runtime is not None:
            if value:
                runtime.pause()
            else:
                runtime.resume()
        else:
            self._render_session.haptic_bus_paused = bool(value)

    # ---------- SpeakerStreamCoordinator compatibility proxies ----------
    @property
    def speaker_stream_coordinator(self):
        return self._speaker_stream

    @property
    def _speaker_stream_coordinator(self):
        return self._speaker_stream

    @property
    def _bt_stream_mode(self):
        return self._speaker_stream.mode

    @_bt_stream_mode.setter
    def _bt_stream_mode(self, value):
        self._speaker_stream.set_mode(value)

    @property
    def _timebase_snapshot(self):
        return self._speaker_stream.timebase_snapshot

    @property
    def _speaker_sync_plan(self):
        return self._speaker_stream.binding_view().sync_plan

    # ---------- BridgeLifecycle compatibility proxies ----------
    @property
    def _bridge(self):
        return self._bridge_lifecycle.current()

    @_bridge.setter
    def _bridge(self, value):
        self._bridge_lifecycle.set_current(value)

    @property
    def _bridge_lock(self):
        return self._bridge_lifecycle.lock

    @property
    def _bridge_cond(self):
        return self._bridge_lifecycle.cond

    @property
    def _bridge_busy(self):
        return self._bridge_lifecycle.busy

    @property
    def _bridge_retry_at(self):
        return self._bridge_lifecycle.retry_at

    @property
    def _bridge_cleanup_retry(self):
        return self._bridge_lifecycle.cleanup_retry

    @property
    def _bridge_cleanup_retry_at(self):
        return self._bridge_lifecycle.cleanup_retry_at

    @property
    def _bridge_cleanup_retry_delay(self):
        return self._bridge_lifecycle.cleanup_retry_delay

    # ---------- BridgeLifecycle Engine ports ----------
    def _bridge_lifecycle_factory_kwargs(self):
        kwargs = {
            'backend_options': self._bridge_backend_options,
            'control_arbiter_mode': self._control_arbiter_mode(),
        }
        if self._identity_store is not None:
            kwargs['identity_store'] = self._identity_store
        return kwargs

    def _configure_managed_bridge(self, bridge):
        bridge.debug_state = self._debug
        if hasattr(bridge, 'set_mic_controls'):
            bridge.set_mic_controls(*self._mic_controls())

    def _bridge_did_attach(self, bridge):
        self._speaker_stream.set_mode('IDLE')

    def _bridge_did_detach(self, bridge):
        if not self._has_bt_bridge_for_mode():
            self._speaker_stream.set_mode('FULL')

    def _bridge_became_running(self, bridge):
        try:
            self._refresh_virtual_capabilities()
        except Exception:
            pass

    # ---------- Wave4 output stage / speaker sync helpers ----------
    def _config_opt_value(self, key, default):
        try:
            value = self.config.get(key, default)
        except Exception:
            value = default
        try:
            sanitize = getattr(self.config, 'sanitize', None)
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

    def _config_int(self, key, default, lo=None, hi=None):
        value = self._config_opt_value(key, default)
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            number = int(default)
        if lo is not None:
            number = max(int(lo), number)
        if hi is not None:
            number = min(int(hi), number)
        return number

    def _config_float(self, key, default, lo=None, hi=None):
        value = self._config_opt_value(key, default)
        number = _finite_float(value, default)
        if lo is not None:
            number = max(float(lo), number)
        if hi is not None:
            number = min(float(hi), number)
        return number

    def _config_str(self, key, default=''):
        value = self._config_opt_value(key, default)
        return value if isinstance(value, str) else default

    def _waveform_config(self):
        """Return the sanitized opt-in waveform/asset configuration view."""
        return {
            'waveform_enabled': self._config_bool(
                'haptic_waveform_enabled', False),
            'bus_enabled': self._config_bool(
                'waveform_bus_enabled', False),
            'assets_dir': self._config_str('haptic_assets_dir', ''),
            'max_voices': min(
                self._config_int(
                    'haptic_waveform_max_voices', 8, 1, 8), 8),
            'seed': self._config_int(
                'haptic_waveform_seed', 0, 0, 0xFFFFFFFF),
            'max_file_bytes': self._config_int(
                'haptic_asset_max_file_bytes', 16777216,
                65536, 134217728),
            'max_duration_s': self._config_float(
                'haptic_asset_max_duration_s', 30.0, 0.05, 120.0),
            'cache_bytes': self._config_int(
                'haptic_asset_cache_bytes', 33554432,
                1048576, 268435456),
            'max_files': self._config_int(
                'haptic_asset_max_files', 256, 1, 4096),
        }

    def _speaker_config(self):
        return self._speaker_stream.speaker_config()

    def _current_generation_locked(self):
        return self._render_session.current_locked()

    def _reconcile_actuator_compensation(self):
        return self._compensation_controller.reconcile()

    def actuator_compensation_status(self):
        """Return an independent fixed-schema compensation status dict."""
        return self._compensation_controller.status()

    def _bridge_is_active(self, bridge=None):
        """Compatibility delegate to the lifecycle's read-only observation."""
        if bridge is None:
            return self._bridge_lifecycle.running()
        return self._bridge_lifecycle.running(bridge)

    @staticmethod
    def _device_transport(device):
        """Classify a concrete hidraw device as ('usb'|'bt'|None, virtual)."""
        if device is None:
            return None, False
        virtual = bool(_public_attr(device, 'virtual', False))
        if virtual:
            return 'bt', True
        bus = str(_public_attr(device, 'bus', '') or '').strip().lower()
        if bus in ('bt', 'bluetooth'):
            return 'bt', False
        if bus:
            return 'usb', False
        return None, False

    def _device_wants_bt_bridge(self, device):
        """Unified bridge decision for a concrete (or implicit) device.

        Physical USB always wins over a residual Bridge object.  A raw BT
        hidraw (bus='bt', virtual=False) is only a bridge stream when an
        actual live Bridge owns it; otherwise it falls back to a normal
        non-bridge FULL path.  Virtual USB is always the Bridge's device.
        """
        transport, virtual = self._device_transport(device)
        if virtual:
            return True
        if transport == 'usb':
            return False
        if transport == 'bt':
            return self._bridge_is_active()
        # No device metadata: only a live Bridge can establish bridge mode.
        return self._bridge_is_active()

    def _speaker_transport(self, dev=None):
        transport, _virtual = self._device_transport(dev)
        if transport is not None:
            return transport
        link = getattr(self, 'link', None)
        transport, _virtual = self._device_transport(
            getattr(link, 'dev', None) if link is not None else None)
        if transport is not None:
            return transport
        if self._bridge_is_active():
            return 'bt'
        try:
            connection = self.config.get('connection', 'auto')
        except Exception:
            connection = 'auto'
        return 'bt' if connection == 'bt' else 'usb'

    def _uses_bt_bridge_for(self, dev=None):
        device = dev
        if device is None:
            link = getattr(self, 'link', None)
            device = getattr(link, 'dev', None) if link is not None else None
        return self._device_wants_bt_bridge(device)

    def _has_bt_bridge_for_mode(self):
        link = getattr(self, 'link', None)
        device = getattr(link, 'dev', None) if link is not None else None
        return self._device_wants_bt_bridge(device)

    def _resolve_speaker_sync_plan(self, dev=None):
        return self._speaker_stream.resolve_sync_plan(dev)

    @staticmethod
    def _new_cue_lane(plan, cfg):
        return create_speaker_cue_lane(plan, cfg)

    def _build_waveform_runtime(self, token):
        """Build a fresh per-generation WaveformRuntime (None when disabled).

        Disabled bus configuration performs no adapter imports and creates
        no runtime/bus/player/library objects or I/O.
        """
        if not self._config_bool('waveform_bus_enabled', False):
            return None
        cfg = self._waveform_config()
        if not cfg['bus_enabled']:
            return None
        from .waveform_runtime import WaveformRuntime
        return WaveformRuntime.create(
            token, self._waveform_config,
            clock=self._clock,
            status_sink=lambda: self.status)

    def _drain_pending_waveform_cleanup(self):
        return self._render_session.drain_pending_waveform_cleanup()

    def _build_generation_resources(self, dev=None, token=0):
        cfg = self._speaker_config()
        plan = None
        lane = None
        ring = None
        if cfg['cue_enabled'] or cfg['sync_enabled']:
            plan, cfg = self._resolve_speaker_sync_plan(dev)
        if plan is not None:
            need_ring = (
                plan.sync_side == 'haptic'
                and int(plan.haptic_delay_frames) > 0)
            if need_ring:
                from .speaker_sync import HapticDelayRing
                ring = HapticDelayRing()
            if cfg['cue_enabled']:
                lane = self._new_cue_lane(plan, cfg)
        stage, _meta = self._compensation_controller.build_generation(
            delay_ring=ring)
        uses_bt = self._uses_bt_bridge_for(dev)
        runtime = self._build_waveform_runtime(token)
        return stage, lane, plan, uses_bt, runtime

    def _initial_audio_generation(self):
        stage, lane, plan, uses_bt, runtime = (
            self._build_generation_resources(None, token=0))
        return GenerationSnapshot(
            0, output_stage=stage, cue_lane=lane, sync_plan=plan,
            uses_bt_bridge=uses_bt, waveform_runtime=runtime)

    def _acquire_process_cleanup(self, timeout=0.05):
        return self._render_session.acquire_process_cleanup(timeout)

    def _release_process_lock_once(self, acquired):
        return self._render_session.release_process_lock_once(acquired)

    def _enqueue_retired_generation_locked(self, gen):
        return self._render_session.retire_generation_locked(gen)

    def _enqueue_deferred_mixer_locked(self, mixer):
        return self._render_session.defer_mixer_locked(mixer)

    def _publish_audio_generation(self, stage, lane, plan, uses_bt, out,
                                  haptic_bus=None, waveform_player=None,
                                  waveform_attached=False, *,
                                  waveform_runtime=None):
        return self._render_session.publish(
            stage, lane, plan, uses_bt, out,
            haptic_bus=haptic_bus, waveform_player=waveform_player,
            waveform_attached=waveform_attached,
            waveform_runtime=waveform_runtime)

    def _invalidate_audio_generation(self, clear_objects=True):
        old_gen = self._render_session.invalidate(
            clear_objects=clear_objects)
        if clear_objects:
            self._mark_compensation_inactive()
        return old_gen

    def _mark_compensation_inactive(self):
        self._compensation_controller.mark_inactive()

    def _speaker_delay_frames(self, plan):
        return self._speaker_stream.delay_frames(plan)

    def _resolve_cue_gate_locked(self, gen, lane, basic_playable,
                                 uses_bt_bridge, bt_mode='FULL'):
        return self._render_session.resolve_cue_gate_locked(
            gen, lane, basic_playable, uses_bt_bridge, bt_mode)

    def schedule_speaker_cue(self, left, right, *, start_sample=None,
                             gain=1.0):
        """Queue a speaker cue on the current audio generation (control thread)."""
        return self._speaker_stream.schedule_cue(
            left, right, start_sample=start_sample, gain=gain)

    def cancel_speaker_cue(self, token):
        """Cancel a queued/playing cue by token; False when disabled/unknown."""
        return self._speaker_stream.cancel_cue(token)

    def clear_speaker_cues(self):
        """Immediately clear all speaker cues on the current generation."""
        return self._speaker_stream.clear_cues()

    def speaker_cue_status(self):
        """Return the fixed 12-field speaker cue status snapshot."""
        return self._speaker_stream.status()

    def _refresh_bt_stream_mode(self):
        return self._speaker_stream.refresh_mode()

    # ---------- device identity / capabilities (ADR-0012) ----------
    def _capabilities_switch_on(self):
        try:
            return bool(self.config.get('device_capabilities_enabled', False))
        except Exception:
            return False

    def _identity_collection_needed(self):
        if self._capabilities_switch_on():
            return True
        try:
            return bool(self.config.get('haptic_compensation_enabled', False))
        except Exception:
            return False

    def _clear_device_snapshots(self):
        self._device_identity = None
        self._firmware_snapshot = None
        self._capabilities = None

    def device_capabilities(self):
        """Return the published immutable capability snapshot, or ``None``."""
        if not self._capabilities_switch_on():
            return None
        return self._capabilities

    def capabilities_snapshot(self):
        return self.device_capabilities()

    def device_identity(self):
        """Return the last collected hashed device identity (or ``None``)."""
        return self._device_identity

    def identity_snapshot(self):
        return self._device_identity

    def _identity_store_instance(self):
        if self._identity_store is None:
            self._identity_store = IdentityStore()
        elif isinstance(self._identity_store, (str, bytes, os.PathLike)):
            self._identity_store = IdentityStore(
                os.fspath(self._identity_store))
        return self._identity_store

    @staticmethod
    def _device_model_info(dev):
        product = _public_attr(dev, 'product', None)
        if product is None:
            product = _public_attr(dev, 'product_id', None)
        if isinstance(product, bool):
            product = None
        if product is not None:
            try:
                product = int(product)
            except (TypeError, ValueError, OverflowError):
                product = None
        vendor = _public_attr(dev, 'vendor', None)
        if vendor is None:
            vendor = _public_attr(dev, 'vendor_id', None)
        if isinstance(vendor, bool):
            vendor = None
        if vendor is not None:
            try:
                vendor = int(vendor)
            except (TypeError, ValueError, OverflowError):
                vendor = None
        is_edge_attr = bool(_public_attr(dev, 'is_edge', False))
        if product == 0x0CE6:
            model = MODEL_DUALSENSE
            is_edge = False
        elif product == 0x0DF2:
            model = MODEL_DUALSENSE_EDGE
            is_edge = True
        elif is_edge_attr:
            model = MODEL_DUALSENSE_EDGE
            is_edge = True
        else:
            model = MODEL_UNKNOWN
            is_edge = False
        bus = str(_public_attr(dev, 'bus', '') or '').strip().lower()
        virtual = bool(_public_attr(dev, 'virtual', False))
        if virtual:
            link_kind = LINK_BT_BRIDGE_VIRTUAL_USB
            transport = 'bt_bridge_virtual_usb'
        elif bus == 'usb':
            link_kind = LINK_USB_WIRED
            transport = 'usb'
        elif bus in ('bt', 'bluetooth'):
            link_kind = LINK_BT_HID
            transport = 'bt'
        else:
            link_kind = LINK_UNKNOWN
            transport = ''
        return {
            'model': model,
            'product': product,
            'vendor': vendor,
            'bus': bus,
            'virtual': virtual,
            'link_kind': link_kind,
            'transport': transport,
            'is_edge': is_edge,
        }

    def _identity_from_hid_device(self, dev, meta):
        bus = meta['bus']
        serial = _public_attr(dev, 'serial', '')
        uniq = _public_attr(dev, 'uniq', '')
        key = ''
        source = IDENTITY_SOURCE_UNKNOWN
        if bus == 'usb' and not meta['virtual']:
            candidates = []
            for value in (serial, uniq):
                if value and value not in candidates:
                    candidates.append(value)
            for value in candidates:
                try:
                    store = self._identity_store_instance()
                    candidate_key = store.device_key(
                        IDENTITY_SOURCE_USB_SERIAL, value)
                except Exception:
                    candidate_key = ''
                if candidate_key:
                    key = candidate_key
                    source = IDENTITY_SOURCE_USB_SERIAL
                    break
        elif bus in ('bt', 'bluetooth'):
            value = uniq or serial
            if value:
                try:
                    store = self._identity_store_instance()
                    key = store.device_key(IDENTITY_SOURCE_BT_MAC, value)
                except Exception:
                    key = ''
                if key:
                    source = IDENTITY_SOURCE_BT_MAC
        if key:
            return DeviceIdentity(
                device_key=key,
                source=source,
                model=meta['model'],
                transport=meta['transport'],
                link_kind=meta['link_kind'],
            )
        return DeviceIdentity.unknown(
            model=meta['model'],
            transport=meta['transport'],
            link_kind=meta['link_kind'],
        )

    def _bridge_identity_for_device(self, bridge, meta):
        if bridge is None:
            return None
        getter = getattr(bridge, 'identity_snapshot', None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception:
            return None
        if not isinstance(value, BridgeIdentity):
            return None
        key = str(value.device_key or '')
        source = str(value.source or IDENTITY_SOURCE_UNKNOWN)
        if not key or source == IDENTITY_SOURCE_UNKNOWN:
            return DeviceIdentity.unknown(
                model=meta['model'],
                transport=meta['transport'],
                link_kind=meta['link_kind'],
            )
        return DeviceIdentity(
            device_key=key,
            source=source,
            model=(value.model if value.model
                   and value.model != MODEL_UNKNOWN else meta['model']),
            transport=value.transport or meta['transport'],
            link_kind=(value.link_kind if value.link_kind
                       and value.link_kind != LINK_UNKNOWN
                       else meta['link_kind']),
        )

    @staticmethod
    def _bridge_firmware_for_device(bridge):
        if bridge is None:
            return FirmwareSnapshot.unknown_snapshot()
        getter = getattr(bridge, 'firmware_snapshot', None)
        if not callable(getter):
            return FirmwareSnapshot.unknown_snapshot()
        try:
            value = getter()
        except Exception:
            return FirmwareSnapshot.unknown_snapshot()
        if isinstance(value, FirmwareSnapshot):
            return value
        return FirmwareSnapshot.unknown_snapshot()

    def _current_bridge(self):
        try:
            return self._bridge_lifecycle.current()
        except Exception:
            return None

    def _virtual_metadata(self, meta):
        bridge = self._current_bridge()
        identity = None
        if bridge is not None:
            identity = self._bridge_identity_for_device(bridge, meta)
            firmware = self._bridge_firmware_for_device(bridge)
        else:
            firmware = FirmwareSnapshot.unknown_snapshot()
        if identity is None:
            identity = DeviceIdentity.unknown(
                model=meta['model'],
                transport=meta['transport'],
                link_kind=meta['link_kind'],
            )
        return identity, firmware

    @staticmethod
    def _usb_firmware_from_link(link, is_edge):
        if link is None:
            return FirmwareSnapshot.unknown_snapshot()
        getter = getattr(link, 'get_feature', None)
        if not callable(getter):
            return FirmwareSnapshot.unknown_snapshot()
        try:
            raw = getter(0x20, 64)
        except Exception:
            return FirmwareSnapshot.unknown_snapshot()
        return FirmwareSnapshot.from_raw(
            raw, FIRMWARE_SOURCE_USB_LIVE, is_edge=bool(is_edge))

    def _apply_device_capabilities(self, meta, identity, firmware):
        capabilities = build_capabilities(
            device={
                'product': meta['product'],
                'vendor': meta['vendor'],
                'bus': meta['bus'],
                'virtual': meta['virtual'],
            },
            model=meta['model'],
            link_kind=meta['link_kind'],
            product_id=meta['product'],
            vendor_id=meta['vendor'],
            identity=identity,
            firmware=firmware,
        )
        self._device_identity = identity
        self._firmware_snapshot = firmware
        if self._capabilities_switch_on():
            self._capabilities = capabilities
        else:
            self._capabilities = None

    def _collect_device_snapshots(self, dev, link=None):
        """Collect identity/firmware/capabilities in the control thread."""
        if dev is None or not self._identity_collection_needed():
            self._clear_device_snapshots()
            return
        meta = self._device_model_info(dev)
        if meta['virtual']:
            # Virtual USB is fed by the bridge: never issue 0x20 reads on the
            # virtual hidraw node; use the active Bridge's cached snapshots.
            identity, firmware = self._virtual_metadata(meta)
        else:
            identity = self._identity_from_hid_device(dev, meta)
            if meta['link_kind'] == LINK_USB_WIRED:
                firmware = self._usb_firmware_from_link(
                    link, meta['is_edge'])
            else:
                firmware = FirmwareSnapshot.unknown_snapshot()
        self._apply_device_capabilities(meta, identity, firmware)

    def _refresh_virtual_capabilities(self, dev=None):
        """Lightweight bridge snapshot refresh (pure memory, control thread)."""
        if not self._identity_collection_needed():
            return
        if dev is None:
            link = self.link
            dev = getattr(link, 'dev', None) if link is not None else None
        if dev is None or not bool(_public_attr(dev, 'virtual', False)):
            return
        try:
            meta = self._device_model_info(dev)
            identity, firmware = self._virtual_metadata(meta)
            if (identity == getattr(self, '_device_identity', None)
                    and firmware == getattr(self, '_firmware_snapshot', None)
                    and (not self._capabilities_switch_on()
                         or getattr(self, '_capabilities', None) is not None)):
                return
            self._apply_device_capabilities(meta, identity, firmware)
        except Exception:
            # Read-only projection must degrade quietly, never disturb audio.
            pass

    # ---------- latency tuning / bridge options (ADR-0015) ----------
    def _audio_tuning(self):
        config = self.config
        output_latency_ms = config.sanitize(
            'audio_output_latency_ms',
            config.get('audio_output_latency_ms', 20))
        capture_latency_ms = config.sanitize(
            'audio_capture_latency_ms',
            config.get('audio_capture_latency_ms', 20))
        capture_process_time_ms = config.sanitize(
            'audio_capture_process_time_ms',
            config.get('audio_capture_process_time_ms', 10))
        capture_policy = config.sanitize(
            'audio_capture_backend',
            config.get('audio_capture_backend', 'legacy'))
        capture_sink = config.sanitize(
            'audio_capture_sink', config.get('audio_capture_sink', ''))
        try:
            capture_latency_ms = int(capture_latency_ms)
        except (TypeError, ValueError, OverflowError):
            capture_latency_ms = 20
        try:
            capture_process_time_ms = int(capture_process_time_ms)
        except (TypeError, ValueError, OverflowError):
            capture_process_time_ms = 10
        try:
            output_latency_ms = int(output_latency_ms)
        except (TypeError, ValueError, OverflowError):
            output_latency_ms = 20
        capture_process_time_ms = max(
            1, min(capture_process_time_ms, capture_latency_ms))
        return AudioTuning(
            output_latency_ms=output_latency_ms,
            capture_latency_ms=capture_latency_ms,
            capture_process_time_ms=capture_process_time_ms,
            capture_sink=capture_sink,
            capture_policy=capture_policy)

    @property
    def control_session(self):
        return self._control_session

    # ---------- ControlSession compatibility proxies ----------
    @property
    def _usb_control_coordinator(self):
        return self._control_session.usb_coordinator

    @property
    def _speaker_claim(self):
        return self._control_session.speaker_claim

    @property
    def _speaker_sig(self):
        return self._control_session.speaker_sig

    @property
    def _usb_observed_app(self):
        return self._control_session.observed_intent_snapshot()

    @property
    def _control_task_scheduler(self):
        return self._control_session.scheduler

    @property
    def _control_task_lock(self):
        return self._control_session.lock

    def _control_arbiter_mode(self):
        return self._control_session.mode()

    def _record_usb_observed_app(self, fields, values, valid_flags):
        try:
            self._control_session.record_usb_observed_intent(
                fields, values, valid_flags)
        except Exception:
            pass

    def on_app_intent(self, fields, values, valid_flags, virtual=False):
        try:
            self._control_session.on_app_intent(
                fields, values, valid_flags, virtual=virtual)
        except Exception:
            pass

    def control_status(self):
        return self._control_session.control_status()

    def control_snapshot(self):
        return self._control_session.control_snapshot()

    # ---------- P2-09 control task scheduler integration ----------
    def control_task_start(self, spec):
        return self._control_session.task_start(spec)

    def control_task_cancel(self, task_id):
        return self._control_session.task_cancel(task_id)

    def control_task_cancel_all(self):
        return self._control_session.task_cancel_all()

    def control_task_status(self):
        return self._control_session.control_task_status()

    def sync_waveform_runtime(self, *, force=False):
        """Reconcile the current generation runtime with live config.

        The heavy branch logic (disable detach, force rebuild, player
        attach/repair/remove) lives in :class:`WaveformRuntime`; the Engine
        only coordinates locks and retired-resource disposal.  Lock order is
        ``_waveform_lock`` -> ``_audio_process_lock`` -> ``_audio_io_lock``
        -> runtime lock, matching the existing protocol.
        """
        with self._waveform_lock:
            cfg = self._waveform_config()
            if not cfg['bus_enabled']:
                self._reconcile_waveform_disabled_locked(cfg, force=force)
                return None
            self._reconcile_waveform_enabled_locked(cfg, force=force)
            return None

    def _dispose_reconciled_resources(self, old, acquired):
        if old is None or not any(item is not None for item in old):
            return
        if acquired:
            RenderSession.release_waveform_resources(*old)
            self._drain_pending_waveform_cleanup()
        else:
            with self._audio_io_lock:
                self._render_session.defer_waveform_cleanup_locked(*old)

    @staticmethod
    def _detach_legacy_waveform_locked(gen):
        """Detach legacy generation waveform fields; caller holds io lock.

        Only used while the generation has no ``waveform_runtime``: the
        compatibility properties then expose the legacy fields directly.
        Returns the detached ``(bus, player, library)`` tuple when any legacy
        resource was present, else ``None``.
        """
        if gen is None or getattr(gen, 'waveform_runtime', None) is not None:
            return None
        bus = getattr(gen, 'haptic_bus', None)
        player = getattr(gen, 'waveform_player', None)
        library = getattr(gen, 'waveform_library', None)
        for name, value in (
                ('haptic_bus', None),
                ('waveform_player', None),
                ('waveform_library', None),
                ('waveform_player_attached', False),
                ('waveform_library_error', None),
                ('waveform_library_message', None),
                ('waveform_library_key', None)):
            try:
                setattr(gen, name, value)
            except Exception:
                pass
        if bus is None and player is None and library is None:
            return None
        return (bus, player, library)

    def _reconcile_waveform_disabled_locked(self, cfg, *, force):
        if not force:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                runtime = getattr(gen, 'waveform_runtime', None)
                if runtime is None:
                    legacy = self._detach_legacy_waveform_locked(gen)
                    if legacy is not None:
                        self._render_session.defer_waveform_cleanup_locked(
                            *legacy)
            if runtime is None:
                return
            # Runtime.reconcile may need the runtime control lock (which
            # serializes control-thread library/asset I/O).  Do not hold the
            # Engine _audio_io_lock while waiting for it, otherwise a slow
            # control thread could stall the audio block's io-lock snapshot.
            old = runtime.reconcile(cfg, force=False)
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                if getattr(gen, 'waveform_runtime', None) is runtime:
                    gen.waveform_runtime = None
                if old is not None and any(
                        item is not None for item in old):
                    self._render_session.defer_waveform_cleanup_locked(*old)
            return
        acquired = self._acquire_process_cleanup(0.05)
        old = None
        try:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                runtime = getattr(gen, 'waveform_runtime', None)
                if runtime is not None:
                    old = runtime.reconcile(cfg, force=True)
                    gen.waveform_runtime = None
                else:
                    old = self._detach_legacy_waveform_locked(gen)
        finally:
            self._release_process_lock_once(acquired)
        self._dispose_reconciled_resources(old, acquired)

    def _reconcile_waveform_enabled_locked(self, cfg, *, force):
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            runtime = getattr(gen, 'waveform_runtime', None)
            token = gen.token
        if force:
            if runtime is not None:
                acquired = self._acquire_process_cleanup(0.05)
                try:
                    old = runtime.reconcile(cfg, force=True)
                finally:
                    self._release_process_lock_once(acquired)
                self._dispose_reconciled_resources(old, acquired)
                return
            new_runtime = self._build_waveform_runtime(token)
            if new_runtime is None:
                return
            old = None
            acquired = self._acquire_process_cleanup(0.05)
            consumed = False
            try:
                try:
                    with self._audio_io_lock:
                        gen = self._current_generation_locked()
                        existing = getattr(gen, 'waveform_runtime', None)
                        if existing is None:
                            legacy = self._detach_legacy_waveform_locked(gen)
                            gen.waveform_runtime = new_runtime
                            consumed = True
                            old = legacy
                        else:
                            old = existing.reconcile(cfg, force=True)
                finally:
                    if not consumed:
                        new_runtime.release()
            finally:
                self._release_process_lock_once(acquired)
            self._dispose_reconciled_resources(old, acquired)
            return
        if runtime is None:
            new_runtime = self._build_waveform_runtime(token)
            if new_runtime is None:
                return
            assigned = False
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                if getattr(gen, 'waveform_runtime', None) is None:
                    legacy = self._detach_legacy_waveform_locked(gen)
                    gen.waveform_runtime = new_runtime
                    assigned = True
                    if legacy is not None:
                        self._render_session.defer_waveform_cleanup_locked(
                            *legacy)
            if not assigned:
                new_runtime.release()
            return
        runtime.reconcile(cfg, force=False)

    @staticmethod
    def _waveform_error_result(code, message='', *, play_id=None):
        return waveform_error_result(code, message, play_id=play_id)

    def _disabled_waveform_status(self):
        return disabled_status(self._waveform_config())

    def waveform_status(self):
        """Return the fixed-shape waveform/asset status snapshot."""
        with self._waveform_lock:
            runtime = self._current_waveform_runtime()
            if runtime is None:
                return self._disabled_waveform_status()
            return runtime.status()

    def _waveform_disabled_play_result(self):
        cfg = self._waveform_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return self._waveform_error_result(
                'asset_disabled', 'waveform playback is disabled')
        return self._waveform_error_result(
            'asset_disabled', 'waveform player is not available')

    def waveform_play(self, request_or_asset_id, **kwargs):
        """Resolve/decode an asset on the control thread and enqueue playback."""
        with self._waveform_lock:
            runtime = self._current_waveform_runtime()
            if runtime is None:
                return self._waveform_disabled_play_result()
            return runtime.play(request_or_asset_id, **kwargs)

    def waveform_stop(self, play_id):
        """Enqueue stop for one play_id owned by the current generation."""
        with self._waveform_lock:
            runtime = self._current_waveform_runtime()
            if runtime is None:
                cfg = self._waveform_config()
                if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
                    return self._waveform_error_result(
                        'asset_disabled', 'waveform playback is disabled')
                return self._waveform_error_result(
                    'asset_disabled', 'waveform player is not available')
            return runtime.stop(play_id)

    def waveform_stop_all(self):
        """Enqueue stop-all on the current generation's waveform player."""
        with self._waveform_lock:
            runtime = self._current_waveform_runtime()
            if runtime is None:
                cfg = self._waveform_config()
                if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
                    return self._waveform_error_result(
                        'asset_disabled', 'waveform playback is disabled')
                return self._waveform_error_result(
                    'asset_disabled', 'waveform player is not available')
            return runtime.stop_all()

    def waveform_reload_assets(self):
        """Re-read and validate the asset manifest/library."""
        with self._waveform_lock:
            runtime = self._current_waveform_runtime()
            if runtime is None:
                return {
                    'ok': False, 'error': 'asset_disabled',
                    'asset_count': 0}
            return runtime.reload_assets()

    def waveform_list_assets(self):
        """List manifest asset descriptions without reading/decoding WAVs."""
        with self._waveform_lock:
            runtime = self._current_waveform_runtime()
            if runtime is None:
                return {
                    'ok': False, 'assets': [],
                    'error': 'asset_disabled'}
            return runtime.list_assets()

    def _bridge_backend_options(self):
        config = self.config
        downsampler = config.sanitize(
            'bt_haptics_downsampler',
            config.get('bt_haptics_downsampler', 'legacy'))
        dither = config.sanitize(
            'bt_haptics_dither', config.get('bt_haptics_dither', 'none'))
        noise_shaping = config.sanitize(
            'bt_haptics_noise_shaping',
            config.get('bt_haptics_noise_shaping', 'none'))
        silence_level = config.sanitize(
            'bt_haptic_silence_level',
            config.get('bt_haptic_silence_level', 255))
        max_pending = config.sanitize(
            'bt_max_pending_packets',
            config.get('bt_max_pending_packets', 3))
        latency_byte = config.sanitize(
            'bt_stream_latency_byte',
            config.get('bt_stream_latency_byte', 32))
        iso_queue_max = config.sanitize(
            'bt_iso_out_queue_max',
            config.get('bt_iso_out_queue_max', 4))
        downsampler_obj = None
        if downsampler == 'quality':
            downsampler_obj = QualityHapticDownsampler(
                dither=dither, noise_shaping=noise_shaping)
        return {
            'downsampler': downsampler_obj,
            'haptic_silence_level': int(silence_level),
            'max_pending_packets': int(max_pending),
            'latency_byte': int(latency_byte),
            'iso_out_queue_max': int(iso_queue_max),
            'telemetry': self._telemetry,
        }

    # ---------- event server ----------
    def _prewarm_haptics(self):
        """Best-effort preparation of the event synth outside the audio thread."""
        try:
            from . import event_synth, synth_preparation
            prepared = synth_preparation.prepare(event_synth.RATE)
            if not prepared:
                self._prepared_synth = None
                return False
            self._prepared_synth = prepared
            return True
        except Exception:
            self._prepared_synth = None
            return False

    def _start_event_server(self):
        if self._event_server is not None:
            return
        try:
            from .event_server import EventInbox, EventServer
            from .haptic_mixer import HapticMixer
            config = self.config
            scheduler_enabled = bool(config.sanitize(
                'event_scheduler_enabled',
                config.get('event_scheduler_enabled', False)))
            inbox = EventInbox()
            prepared = getattr(self, '_prepared_synth', None)
            if isinstance(prepared, bool):
                prepared = None
            mixer = HapticMixer(inbox, clock=self._sample_clock,
                                scheduler_enabled=scheduler_enabled,
                                telemetry=self._telemetry,
                                prepared=prepared)
            server = EventServer(inbox, scheduler_enabled=scheduler_enabled)
            ok = server.start()
            st = server.status()
            self.status['event_port'] = st.get('port') if ok else None
            self.status['event_error'] = None if ok else (st.get('error') or '事件服务启动失败')
            if ok:
                with self._audio_io_lock:
                    # Never leave a deferred entry pointing at the object about
                    # to be installed as the current session mixer: purge it
                    # before installing, so a later drain can neither clear it
                    # (it is the current object) nor keep a stale entry.
                    self._render_session.forget_deferred_mixer_locked(mixer)
                    self._haptic_mixer = mixer
                self._event_inbox = inbox
                self._event_server = server
            else:
                try:
                    server.stop()
                except Exception:
                    pass
        except Exception as exc:
            self.status['event_error'] = f'{type(exc).__name__}: {exc}'

    def _discard_pending_events(self):
        mixer = self._haptic_mixer
        if mixer is not None:
            try:
                mixer.discard_pending()
            except Exception:
                pass

    def _stop_event_server(self):
        server, self._event_server = self._event_server, None
        self._event_inbox = None
        # Detach and clear-or-defer the session mixer.  Lock order is still
        # _audio_process_lock -> _audio_io_lock: acquire the process lock
        # first (non-blocking); holding it proves no audio block is in flight,
        # so an immediate clear can never race a block that still holds (or
        # could later reach) the mixer.  When a block is in flight, detach the
        # mixer under _audio_io_lock and register it in the deferred list,
        # bound to the current generation token; the process-lock-guarded
        # deferred drain clears it once no block can still use it.
        acquired = self._acquire_process_cleanup(0.0)
        mixer = None
        try:
            with self._audio_io_lock:
                mixer, self._haptic_mixer = self._haptic_mixer, None
                if mixer is not None and not acquired:
                    self._enqueue_deferred_mixer_locked(mixer)
            if mixer is not None and acquired:
                try:
                    mixer.clear()
                except Exception:
                    pass
        finally:
            self._release_process_lock_once(acquired)
        if server is not None:
            try:
                server.stop()
            except Exception:
                pass
        self.status['event_port'] = None

    # ---------- haptic studio (local preview) ----------
    STUDIO_SESSION_ID = 0

    def studio_event(self, event, variant='default', intensity=1.0, pan=0.0):
        """Queue a local event on the reserved studio session (session 0)."""
        inbox = self._event_inbox
        if inbox is None:
            return False
        try:
            cmd = haptic_catalog.build_studio_event(
                event, variant=variant, intensity=intensity, pan=pan)
            inbox.put(self.STUDIO_SESSION_ID, cmd)
            return True
        except (TypeError, ValueError):
            return False

    def studio_layer(self, ident, event=None, variant='default',
                     intensity=1.0, pan=0.0, on=True):
        """Create/refresh/stop a local sustaining layer on session 0."""
        inbox = self._event_inbox
        if inbox is None:
            return False
        try:
            cmd = haptic_catalog.build_studio_layer(
                ident, event=event, variant=variant, intensity=intensity,
                pan=pan, on=on)
            inbox.put(self.STUDIO_SESSION_ID, cmd)
            return True
        except (TypeError, ValueError):
            return False

    def studio_clear(self):
        inbox = self._event_inbox
        if inbox is None:
            return False
        from .event_proto import Control
        inbox.put(self.STUDIO_SESSION_ID, Control('clear'))
        return True

    def runtime_status(self):
        """Return a fresh read-only RuntimeStatus bound to raw leaf sources."""
        def status_provider():
            return self.status

        def link_provider():
            return self.link

        def device_provider():
            link = self.link
            if link is None:
                return None
            return getattr(link, 'dev', None)

        def config_get(key, default=None):
            return self.config.get(key, default)

        def profile_provider():
            from . import haptic_profiles
            return haptic_profiles.config_signature(self.config)

        def bridge_observe(include_metrics=True):
            return self._bridge_lifecycle.observe(
                include_metrics=include_metrics)

        def bridge_mic_status():
            try:
                return self._bridge_lifecycle.mic_status()
            except Exception:
                return None

        def bridge_running():
            return self._bridge_lifecycle.running()

        def event_server_status():
            server = self._event_server
            if server is None:
                return None
            return server.status()

        def mixer_status():
            mixer = self._haptic_mixer
            if mixer is None:
                return None
            return mixer.status()

        def input_snapshot():
            return self._debug.input_snapshot()

        def live_snapshot():
            return self._debug.live_snapshot()

        def state_snapshot():
            return self._debug.snapshot()

        def capabilities_provider():
            if not bool(self.config.get(
                    'device_capabilities_enabled', False)):
                return None
            return self._capabilities

        sources = RuntimeSources(
            status=status_provider,
            link=link_provider,
            device=device_provider,
            config_get=config_get,
            profile=profile_provider,
            bridge_observe=bridge_observe,
            bridge_mic_status=bridge_mic_status,
            bridge_running=bridge_running,
            event_server_status=event_server_status,
            mixer_status=mixer_status,
            input_snapshot=input_snapshot,
            live_snapshot=live_snapshot,
            state_snapshot=state_snapshot,
            sample_pos=lambda: self._sample_clock.position,
            stale_blocks=lambda: self._stale_blocks,
            calibration_session=lambda: self._calibration_session,
            telemetry=lambda: {**self._telemetry.snapshot(),
                               'control': self.control_status()},
            capabilities=capabilities_provider,
        )
        return RuntimeStatus(sources)

    def telemetry_snapshot(self):
        """Return the independent schema-1 latency telemetry snapshot."""
        return self._telemetry.snapshot()

    def haptic_status(self):
        view = self.runtime_status().haptics()
        return {
            'port': view['port'],
            'error': view['error'],
            'sample_pos': view['sample_pos'],
            'stale_blocks': view['stale_blocks'],
            'server': view['server'],
            'mixer': view['mixer'],
        }

    # ---------- debug / telemetry ----------
    def debug_snapshot(self):
        return self.runtime_status().debug()

    def debug_input(self):
        """Lightweight input snapshot for 20 Hz live UIs (calibration window)."""
        return self.runtime_status().input()

    def start_capture(self, duration=10.0):
        return self._debug.start_capture(duration)

    def stop_capture(self):
        return self._debug.stop_capture()

    def clear_capture(self):
        self._debug.clear_capture()

    def capture_status(self):
        return self._debug.capture_status()

    def capture_payload(self):
        return self._debug.capture_payload()

    def reset_debug_stats(self):
        self._debug.reset_stats()

    def export_diagnostics_bundle(self, path, include_reports=False):
        from .debug import export_bundle
        return export_bundle(path, self, include_reports=include_reports)

    # ---------- calibration session ----------
    def calibration_availability(self):
        return self.runtime_status().calibration()

    def create_calibration_session(self):
        from . import calibrate
        with self._calibration_lock:
            if self._calibration_session is not None:
                raise calibrate.CalibrationError(
                    'session-active', '校准会话已打开')
            avail = self.calibration_availability()
            if not avail['available']:
                raise calibrate.CalibrationError(
                    avail['reason'] or 'unavailable', avail['message'])
            link = self.link
            dev = link.dev
            if self._history is None:
                try:
                    self._history = calibrate.CalibrationHistory()
                except Exception:
                    self._history = None

            def battery_provider():
                inp = self._debug.snapshot().get('input')
                if not inp:
                    return None
                return {'percent': inp.get('battery'),
                        'raw': inp.get('battery_raw')}

            transport = calibrate.HidTransport(link)
            session = calibrate.CalibrationSession(
                transport,
                is_edge=bool(getattr(dev, 'is_edge', False)),
                bus=getattr(dev, 'bus', ''),
                virtual=bool(getattr(dev, 'virtual', False)),
                product_id=getattr(dev, 'product', None),
                serial_hint=getattr(dev, 'uniq', '') or '',
                battery_provider=battery_provider,
                history=self._history,
            )
            self._calibration_session = session
            self._calibration_hold = True
            return session

    def release_calibration_session(self, session=None):
        with self._calibration_lock:
            current = self._calibration_session
            if current is None:
                self._calibration_hold = False
                return
            if session is not None and session is not current:
                return
            try:
                current.close()
            except Exception:
                pass
            self._calibration_session = None
            self._calibration_hold = False

    # ---------- lifecycle ----------
    def _record_status_error(self, message):
        message = str(message or '').strip()
        if not message:
            return
        current = str(self.status.get('error') or '').strip()
        if not current:
            self.status['error'] = message
        elif message not in current:
            self.status['error'] = f'{current}; {message}'

    def _abort_start_failure(self, exc):
        self.running.clear()
        run_thread = getattr(self, '_run_thread', None)
        if run_thread is not None and run_thread is not threading.current_thread():
            try:
                if run_thread.ident is not None:
                    run_thread.join(timeout=1.0)
            except Exception:
                pass
        run_alive = _thread_alive(run_thread)
        if not run_alive and getattr(self, '_run_thread', None) is run_thread:
            self._run_thread = None
        bridge_thread = getattr(self, '_bridge_thread', None)
        if bridge_thread is not None and bridge_thread is not threading.current_thread():
            try:
                if bridge_thread.ident is not None:
                    bridge_thread.join(timeout=1.0)
            except Exception:
                pass
        bridge_alive = _thread_alive(bridge_thread)
        if not bridge_alive and getattr(self, '_bridge_thread', None) is bridge_thread:
            self._bridge_thread = None
        if not run_alive:
            try:
                self._teardown_pipeline()
            except Exception:
                pass
            self._deferred_cleanup = False
        else:
            # The still-live run thread owns the pipeline and link; it will
            # tear them down when it observes running cleared.
            self._deferred_cleanup = True
        if self._bridge_lifecycle.current() is not None:
            self._bridge_lifecycle.stop()
        self._stop_event_server()
        if not run_alive:
            self._release_lock()
        self.status['error'] = f'引擎启动失败: {exc}'

    @staticmethod
    def _legacy_lock_dirs():
        """Candidate lock dirs used by the old dualsense-linux releases."""
        home = os.environ.get('HOME') or ''
        if not home:
            try:
                expanded = os.path.expanduser('~')
            except Exception:
                expanded = ''
            if expanded and expanded != '~' and os.path.isabs(expanded):
                home = expanded
        if not home or not os.path.isabs(home) or home == os.sep:
            return []
        dirs = []
        uid = os.getuid()
        candidates = []
        state_home = os.environ.get('XDG_STATE_HOME') or ''
        if state_home and os.path.isabs(state_home):
            candidates.append(os.path.join(state_home, 'dualsense-linux'))
        candidates.append(
            os.path.join(home, '.local', 'state', 'dualsense-linux'))
        cache_home = os.environ.get('XDG_CACHE_HOME') or ''
        if cache_home and os.path.isabs(cache_home):
            candidates.append(os.path.join(cache_home, 'dualsense-linux'))
        candidates.append(os.path.join(home, '.cache', 'dualsense-linux'))
        seen = set()
        for path in candidates:
            if path in seen:
                continue
            seen.add(path)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            if st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o700:
                continue
            dirs.append(path)
        return dirs

    def _acquire_legacy_locks(self, lock_dir):
        """Hold the old lock names too so an old release cannot run alongside."""
        uid = os.getuid()
        name = f'dualsense-linux-engine-{uid}.lock'
        base_flags = (os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
                      | getattr(os, 'O_CLOEXEC', 0))
        targets = [os.path.join(lock_dir, name)]
        if not (os.environ.get('XDG_RUNTIME_DIR') or '').strip():
            for directory in self._legacy_lock_dirs():
                targets.append(os.path.join(directory, name))
        fds = []
        try:
            for path in targets:
                flags = base_flags | os.O_CREAT
                try:
                    fd = os.open(path, flags, 0o600)
                except OSError:
                    continue
                try:
                    st = os.fstat(fd)
                    if (not stat.S_ISREG(st.st_mode) or st.st_uid != uid):
                        os.close(fd)
                        continue
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    raise
                except OSError:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    continue
                fds.append(fd)
            return fds
        except BaseException:
            for fd in fds:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise

    @staticmethod
    def _unlock_and_close(fd):
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    @staticmethod
    def _prepare_private_lock_dir(path):
        try:
            os.makedirs(path, mode=0o700, exist_ok=True)
            st = os.lstat(path)
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            return False
        if st.st_uid != os.getuid():
            return False
        if stat.S_IMODE(st.st_mode) != 0o700:
            return False
        return True

    def _select_private_lock_dir(self):
        home = os.environ.get('HOME') or ''
        if not home:
            try:
                expanded = os.path.expanduser('~')
            except Exception:
                expanded = ''
            if expanded and expanded != '~' and os.path.isabs(expanded):
                home = expanded
        if home and os.path.isabs(home) and home != os.sep:
            candidates = []
            state_home = os.environ.get('XDG_STATE_HOME') or ''
            if state_home and os.path.isabs(state_home):
                candidates.append(os.path.join(state_home, 'ds5hub-linux'))
            candidates.append(
                os.path.join(home, '.local', 'state', 'ds5hub-linux'))
            cache_home = os.environ.get('XDG_CACHE_HOME') or ''
            if cache_home and os.path.isabs(cache_home):
                candidates.append(os.path.join(cache_home, 'ds5hub-linux'))
            candidates.append(os.path.join(home, '.cache', 'ds5hub-linux'))
            seen = set()
            for path in candidates:
                if path in seen:
                    continue
                seen.add(path)
                if self._prepare_private_lock_dir(path):
                    return path, None
            return None, f'无法创建用户私有锁目录: {candidates[0]}'
        return '/tmp', None

    def start(self):
        with self._lifecycle_cond:
            while self._stopping:
                self._lifecycle_cond.wait()
            if self.running.is_set():
                return True
            old_run = getattr(self, '_run_thread', None)
            if _thread_alive(old_run):
                self.status['error'] = '上一个引擎线程仍在退出'
                return False
            if getattr(self, '_deferred_cleanup', False):
                # A previous stop deferred cleanup because the run thread was
                # still alive; it has now exited, so leftovers can be reclaimed
                # safely before starting a new generation.
                try:
                    self._teardown_pipeline()
                except Exception:
                    pass
                try:
                    self._close_link()
                except Exception:
                    pass
                self._deferred_cleanup = False
            if getattr(self, '_lock_fd', None) is not None:
                self._release_lock()
                self._run_thread = None
            runtime_dir = os.environ.get('XDG_RUNTIME_DIR')
            if runtime_dir:
                lock_dir, lock_dir_error = runtime_dir, None
            else:
                lock_dir, lock_dir_error = self._select_private_lock_dir()
            if not lock_dir:
                self._lock_fd = None
                self._lock_path = None
                self.status['error'] = f'无法获取引擎锁: {lock_dir_error}'
                return False
            self._lock_path = os.path.join(
                lock_dir, f'ds5hub-linux-engine-{os.getuid()}.lock')
            flags = os.O_CREAT | os.O_RDWR
            flags |= getattr(os, 'O_NOFOLLOW', 0)
            flags |= getattr(os, 'O_CLOEXEC', 0)
            fd = None
            try:
                fd = os.open(self._lock_path, flags, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(f'引擎锁路径不是普通文件: {self._lock_path}')
                if st.st_uid != os.getuid():
                    raise OSError(f'引擎锁文件属主不是当前用户: {self._lock_path}')
                self._lock_fd = fd
                self._lock_extra_fds = self._acquire_legacy_locks(lock_dir)
            except BlockingIOError:
                self._unlock_and_close(fd)
                self._lock_fd = None
                self._lock_extra_fds = []
                self.status['error'] = '另一个 DualSense 引擎实例正在运行'
                return False
            except OSError as exc:
                self._unlock_and_close(fd)
                self._lock_fd = None
                self._lock_extra_fds = []
                self.status['error'] = f'无法获取引擎锁: {exc}'
                return False
            self._generation += 1
            generation = self._generation
            self.running.set()
            try:
                self._sample_clock = SampleClock(48000)
                self.sync_waveform_runtime(force=True)
                self._capture_default_sink_baseline()
                self._prewarm_haptics()
                self._start_event_server()
                self._run_thread = threading.Thread(
                    target=self._run, daemon=True, name='ds5-engine')
                self._run_thread.start()
                if self.manage_bridge:
                    self._bridge_thread = threading.Thread(
                        target=self._bridge_loop, args=(generation,),
                        daemon=True, name='ds5-bridge')
                    self._bridge_thread.start()
            except BaseException as exc:
                self._abort_start_failure(exc)
                if not isinstance(exc, Exception):
                    raise
                return False
            return True

    def _release_lock(self):
        fds = []
        fd = getattr(self, '_lock_fd', None)
        self._lock_fd = None
        if fd is not None:
            fds.append(fd)
        extra = getattr(self, '_lock_extra_fds', None) or []
        self._lock_extra_fds = []
        fds.extend(extra)
        for item in fds:
            self._unlock_and_close(item)

    @staticmethod
    def _join_thread(thread, timeout):
        if thread is None or thread is threading.current_thread():
            return
        try:
            thread.join(timeout=timeout)
        except Exception:
            pass

    def _merge_bridge_error(self, err):
        """Compatibility delegate to the lifecycle error merge."""
        self._bridge_lifecycle.merge_error(err)

    def _stop_bridge_locked(self):
        """Compatibility delegate to the lifecycle stop/lease protocol."""
        self._bridge_lifecycle.stop()

    def stop(self):
        current = threading.current_thread()
        with self._lifecycle_cond:
            if self._stopping and self._stopping_thread is current:
                return
            while self._stopping:
                self._lifecycle_cond.wait()
            self._stopping = True
            self._stopping_thread = current
            self.running.clear()
        try:
            self._stop_impl()
        finally:
            with self._lifecycle_cond:
                self._stopping = False
                self._stopping_thread = None
                self._lifecycle_cond.notify_all()

    def _stop_impl(self):
        run_thread = getattr(self, '_run_thread', None)
        self._join_thread(run_thread, 2.0)
        run_alive = _thread_alive(run_thread)
        if (getattr(self, '_run_thread', None) is run_thread
                and not run_alive):
            self._run_thread = None
        if not run_alive:
            audio_thread = getattr(self, '_audio_thread', None)
            self._join_thread(audio_thread, 1.5)
            self._reap_retiring_audio_threads(0.05)
            try:
                self._teardown_pipeline()
            except Exception:
                pass
            try:
                self._close_link()
            except Exception:
                pass
            self._deferred_cleanup = False
        else:
            # The run thread still owns the pipeline and link; its finally
            # block tears them down once it observes running cleared.  Do not
            # touch them (or join the audio thread) concurrently.
            self._deferred_cleanup = True
        # Wait for an in-flight bridge step and tear down the bridge without
        # holding _lifecycle_lock across blocking Bridge calls.
        self._bridge_lifecycle.stop()
        bridge_thread = getattr(self, '_bridge_thread', None)
        self._join_thread(bridge_thread, 2.0)
        if (getattr(self, '_bridge_thread', None) is bridge_thread
                and not _thread_alive(bridge_thread)):
            self._bridge_thread = None
        if self._bridge_lifecycle.current() is not None:
            self._bridge_lifecycle.stop()
        try:
            self._bridge_lifecycle.retry_cleanup_now()
        except Exception as exc:
            self._bridge_lifecycle.merge_error(
                f'{type(exc).__name__}: {exc}')
        try:
            self.release_calibration_session()
        except Exception:
            pass
        try:
            self._stop_event_server()
        except Exception:
            pass
        if _thread_alive(run_thread):
            self._record_status_error('引擎线程退出超时，保留引擎锁')
            return
        if self._deferred_cleanup:
            # The run thread exited while stop() was waiting on the bridge;
            # it may have been a run thread that did not finish its own
            # pipeline cleanup, so reclaim leftovers now that it is gone.
            try:
                self._teardown_pipeline()
            except Exception:
                pass
            try:
                self._close_link()
            except Exception:
                pass
            self._deferred_cleanup = False
        if getattr(self, '_run_thread', None) is run_thread:
            self._run_thread = None
        self._release_lock()

    def _bridge_auto_on(self):
        return self.manage_bridge and bool(self.config.get('bridge_auto'))

    def _bridge_running(self):
        """Compatibility delegate to the lifecycle read-only observation."""
        return self._bridge_lifecycle.running()

    def _mic_controls(self):
        return (
            bool(self.config.get('mic_denoise')),
            _finite_float(self.config.get('mic_denoise_strength'), 0.3),
            _finite_float(self.config.get('mic_gate_threshold_db'), -55.0),
            bool(self.config.get('mic_rnnoise')),
        )

    def _bridge_step(self, generation=None):
        """Compatibility delegate to the lifecycle tick."""
        self._bridge_lifecycle.tick(generation)

    def _bridge_loop(self, generation=None):
        if generation is None:
            generation = self._generation
        while (self.running.is_set()
               and generation == self._generation):
            try:
                self._bridge_lifecycle.tick(generation)
            except Exception as exc:
                if generation != self._generation:
                    break
                self._bridge_lifecycle.merge_error(
                    f'{type(exc).__name__}: {exc}')
            time.sleep(1.0)

    def _pick_device(self, timeout):
        want = self.config.get('connection')
        deadline = time.monotonic() + timeout
        while self.running.is_set() and time.monotonic() < deadline:
            devs = enumerate_devices()
            snapshot = self._bridge_lifecycle.snapshot()
            # While a bridge operation (blocking start/stop/cleanup) is in
            # flight the bridge may be temporarily unset; treat that as
            # present so the run loop never races it on the raw BT hidraw.
            bridge_present = snapshot['present']
            bridge_running = snapshot['running']
            usb = [d for d in devs if d.bus == 'usb']
            usb_phys = [d for d in usb if not d.virtual]
            usb_virt = [d for d in usb if d.virtual] if bridge_running else []
            bt = [d for d in devs if d.bus == 'bt']
            if want == 'usb':
                cands = usb_phys + usb_virt
                pick = cands[0] if cands else None
            elif want == 'bt':
                if bridge_running:
                    pick = usb_virt[0] if usb_virt else None
                elif not bridge_present:
                    pick = bt[0] if bt else None
                else:
                    # The bridge exists but is not running (starting or
                    # cleaning up); never race it on the raw BT hidraw.
                    pick = None
            else:
                # prefer the physical USB pad, then the live virtual USB
                # bridge; raw BT is only used when no bridge object exists
                if usb_phys:
                    pick = usb_phys[0]
                elif usb_virt:
                    pick = usb_virt[0]
                elif not bridge_present:
                    pick = bt[0] if bt else None
                else:
                    pick = None
            if pick is not None:
                return pick
            time.sleep(0.4)
        return None

    def _should_switch_to_virtual(self, dev):
        if dev.bus != 'bt' or getattr(dev, 'virtual', False):
            return False
        if not self._bridge_lifecycle.running():
            return False
        if self.config.get('connection') not in ('auto', 'bt'):
            return False
        return any(d.bus == 'usb' and d.virtual for d in enumerate_devices())

    def _run(self):
        generation = self._generation
        while self.running.is_set() and generation == self._generation:
            dev = self._pick_device(timeout=5)
            if dev is None:
                self._discard_pending_events()
                continue
            # Events that arrived while no device was available are stale.
            self._discard_pending_events()
            try:
                link = PadLink(dev, debug=self._debug)
            except Exception as exc:
                self.status['error'] = str(exc)
                time.sleep(1.0)
                continue
            self._control_session.begin_device_session(
                link, dev, self._bridge_control_port)
            self.link = self._control_session.wrap_observed_link(link)
            if (not self.running.is_set()
                    or generation != self._generation):
                link = self.link
                if link is not None:
                    self._close_link(link)
                return
            self.status.update(device=dev.path, bus=dev.bus, virtual=dev.virtual, error=None)
            try:
                self._collect_device_snapshots(dev, self.link)
            except Exception:
                self._clear_device_snapshots()
            try:
                self._setup_pipeline(dev)
                while (self.running.is_set()
                       and generation == self._generation
                       and not self.link.stop.is_set()):
                    if self._should_switch_to_virtual(dev):
                        break
                    self._tick()
                    time.sleep(0.02)
            except Exception as exc:
                self.status['error'] = f'{type(exc).__name__}: {exc}'
            finally:
                if generation == self._generation:
                    link = self.link
                    try:
                        self._teardown_pipeline()
                    except Exception:
                        pass
                    if link is not None:
                        self._close_link(link)
                    self.status.update(device=None, bus=None, virtual=False,
                                       battery=None, haptics=False, mic=False,
                                       audio=False, monitor=False,
                                       monitor_error=None, audio_backend=None)
                    self._deferred_cleanup = False
            time.sleep(0.5)

    # ---------- pipeline ----------
    def _make_dsp(self):
        from .dsp import HapticEngine
        from . import haptic_profiles
        try:
            profile, sig = haptic_profiles.resolve_from_config_snapshot(
                self.config)
            new_engine = HapticEngine(profile)
        except Exception as exc:
            log.warning('无法创建触觉 DSP，保留现有引擎: %s', exc)
            return
        self._engine = new_engine
        self._profile_signature = sig

    def _maybe_refresh_dsp_profile(self):
        from .dsp import HapticEngine
        from . import haptic_profiles
        if self._engine is None:
            self._make_dsp()
            return
        sig = haptic_profiles.config_signature(self.config)
        if sig == self._profile_signature:
            return
        try:
            profile, sig2 = haptic_profiles.resolve_from_config_snapshot(
                self.config)
        except Exception as exc:
            log.warning('无法读取触觉配置快照: %s', exc)
            return
        if sig2 == self._profile_signature:
            return
        reconfigure = getattr(self._engine, 'reconfigure', None)
        if callable(reconfigure):
            try:
                applied = reconfigure(profile)
            except ValueError as exc:
                self._profile_signature = sig2
                log.warning('触觉配置 profile 无效，保留旧 DSP: %s', exc)
                return
            if applied:
                self._profile_signature = sig2
                return
        try:
            new_engine = HapticEngine(profile)
        except Exception as exc:
            log.warning('无法重建触觉 DSP，保留现有引擎: %s', exc)
            return
        self._engine = new_engine
        self._profile_signature = sig2

    def _setup_pipeline(self, dev):
        if not self.running.is_set():
            return
        self._discard_pending_events()
        self._make_dsp()
        if not self.running.is_set():
            return
        self._apply_speaker()
        if not self.running.is_set():
            return
        self._open_audio(dev)
        if not self.running.is_set():
            return
        self._sync_mic()

    # ---------- default sink isolation ----------
    def _virtual_names(self):
        mic = getattr(self, '_mic', None)
        sink_name = getattr(mic, 'sink_name', None) if mic is not None else None
        return (str(sink_name),) if sink_name else ()

    def _is_virtual_mic_sink(self, name):
        return is_virtual_mic_sink(
            name, active_names=self._routing.active_claim_names(),
            virtual_names=self._virtual_names())

    def _default_sink_is_dualsense(self, name):
        return is_dualsense_sink(
            name, output_sink=self._sink,
            active_names=self._routing.active_claim_names(),
            virtual_names=self._virtual_names())

    def _capture_default_sink_baseline(self):
        backend = getattr(self, '_backend', None)
        commands = (BackendSinkCommands(backend) if backend is not None
                    else AudioModuleSinkCommands())
        snapshot = self._routing.capture_baseline(
            commands, virtual_names=self._virtual_names(), wait=True,
            output_sink=self._sink)
        if snapshot.default_sink:
            self.status['default_sink'] = snapshot.default_sink

    def _list_available_sinks(self, backend):
        try:
            names = BackendSinkCommands(backend).list_sinks() or []
        except Exception:
            return []
        out = []
        for name in names:
            name = str(name or '').strip()
            if name and name not in out:
                out.append(name)
        return out

    @staticmethod
    def _set_backend_default_sink(backend, name):
        if not name:
            return False
        try:
            return bool(BackendSinkCommands(backend).set_default_sink(name))
        except Exception:
            return False

    def _pick_switch_default_sink(self, backend, allow_dualsense=False):
        names = self._list_available_sinks(backend)
        baseline = self._routing.snapshot().baseline
        return select_switch_default_sink(
            names, prior=baseline, allow_dualsense=allow_dualsense,
            output_sink=self._sink,
            active_names=self._routing.active_claim_names(),
            virtual_names=self._virtual_names())

    def _arm_default_sink_restore(self, dev):
        key = (getattr(dev, 'path', None), getattr(dev, 'bus', None),
               bool(getattr(dev, 'virtual', False)))
        self._routing.activate_output(key, output_sink=self._sink)

    def _handle_virtual_mic_default(self, current, backend):
        """Compatibility delegate; routing owns the virtual-sink policy."""
        backend = backend or getattr(self, '_backend', None)
        if backend is None:
            return current
        snapshot = self._observe_default_snapshot(backend=backend, wait=True)
        return snapshot.default_sink or current

    def _observe_default_snapshot(self, backend=None, *, wait=False):
        backend = backend or getattr(self, '_backend', None)
        if backend is None:
            return self._routing.snapshot()
        snapshot = self._routing.observe(
            BackendSinkCommands(backend), output_sink=self._sink,
            virtual_names=self._virtual_names(), wait=wait)
        if snapshot.fresh:
            # Best-effort five-key publication; the next successful observe
            # converges any concurrent drop/deactivate reset.
            self.status.update(snapshot.status_fields())
        return snapshot

    def _observe_default_sink(self, allow_restore=False, backend=None):
        backend = backend or getattr(self, '_backend', None)
        if backend is None:
            return ''
        snapshot = self._observe_default_snapshot(
            backend=backend, wait=True)
        return snapshot.default_sink

    def switch_default_sink(self):
        """User action: switch default output away from the DualSense sink."""
        backend = getattr(self, '_backend', None)
        if backend is None:
            return None
        outcome = self._routing.switch_default(
            BackendSinkCommands(backend), output_sink=self._sink,
            virtual_names=self._virtual_names())
        if outcome.committed:
            self.status.update(outcome.snapshot.status_fields())
        return outcome.target

    def _reset_default_sink_state(self):
        snapshot = self._routing.reset_status_fields()
        self.status.update(snapshot.status_fields())

    def _open_audio(self, dev):
        telemetry = getattr(self, '_telemetry', None)
        if telemetry is not None:
            telemetry.enabled = bool(
                self.config.get('latency_telemetry_enabled', False))
        if not self.running.is_set():
            return False
        self.sync_waveform_runtime(force=False)
        self._retire_audio_thread()
        built_stage = None
        built_lane = None
        built_runtime = None
        published = False
        try:
            if (self._identity_collection_needed()
                    and self._device_identity is None
                    and dev is not None):
                try:
                    self._collect_device_snapshots(
                        dev, getattr(self, 'link', None))
                except Exception:
                    self._clear_device_snapshots()
            from .audio import list_dualsense_cards
            from .audio_backend import select_backend
            tuning = self._audio_tuning()
            if tuning == AudioTuning():
                backend = select_backend()
            else:
                try:
                    backend = select_backend(tuning=tuning)
                except TypeError as exc:
                    if 'tuning' not in str(exc):
                        raise
                    backend = select_backend()
            if telemetry is not None:
                telemetry.reset_clock_window()
            self._backend = backend
            self.status['audio_backend'] = backend.name
            card = None
            try:
                cards = list_dualsense_cards()
                want_virtual = bool(getattr(dev, 'virtual', False))
                cands = [c for c in cards
                         if ('vhci' in str(c.get('device_path', ''))) == want_virtual]
                if not cands:
                    cands = cards
                card = sorted(cands, key=lambda c: c['index'])[0] if cands else None
            except Exception:
                card = None
            self._card = card
            sink = None
            if card is not None:
                try:
                    sink = backend.find_sink(card)
                except Exception:
                    sink = None
            out = backend.open_output(card, sink)
            next_token = self._render_session.current_token() + 1
            built_stage, built_lane, plan, uses_bt, built_runtime = (
                self._build_generation_resources(dev, token=next_token))
            # Switching outputs publishes a fresh generation before the new
            # stream starts: any in-flight block from the old audio thread
            # observes a stale token and is discarded.  Known tradeoff: that
            # old block still finishes state advancement under
            # _audio_process_lock (clock/cursor stay in sync and advance
            # once), so at most one block of events may be dropped across an
            # audio reopen; events are never consumed twice.
            token, _old_gen, clock, mixer = (
                self._publish_audio_generation(
                    built_stage, built_lane, plan, uses_bt, out,
                    waveform_runtime=built_runtime))
            published = True
            self._speaker_stream.set_mode(
                'IDLE' if uses_bt else 'FULL',
                uses_bt_bridge=uses_bt)
            if not self.running.is_set():
                raise RuntimeError('engine stopped while opening audio')
            self._sink = getattr(out, 'sink', None)
            self._using_pw = bool(self._sink)
            self._refresh_sink_volume()
            self._arm_default_sink_restore(dev)
            self._observe_default_snapshot(backend=backend, wait=True)
            self.status['audio'] = True
            self._audio_retry_at = 0.0
            self._vol_check_at = 0.0
            self._tap_check_at = 0.0
            self._monitor_session.reset_retry()
            if str(self.status.get('error', '')).startswith(('audio:', 'alsa:')):
                self.status['error'] = None
            audio_stop = threading.Event()
            self._audio_stop = audio_stop
            audio_thread = threading.Thread(
                target=self._audio_loop, daemon=True, name='ds5-audio',
                kwargs={'stop_event': audio_stop, 'token': token,
                        'clock': clock, 'mixer': mixer})
            self._audio_thread = audio_thread
            try:
                audio_thread.start()
            except Exception:
                if self._audio_thread is audio_thread:
                    self._audio_thread = None
                raise
            self.status['haptics'] = True
            self._discard_pending_events()
            self._monitor_session.ensure(force=True)
            if bool(getattr(dev, 'virtual', False)):
                try:
                    self._refresh_virtual_capabilities(dev)
                except Exception:
                    pass
            if not self.running.is_set():
                self._drop_audio_output()
                return False
            return True
        except Exception as exc:
            if not published:
                for obj in (built_lane, built_stage):
                    if obj is None:
                        continue
                    clear = getattr(obj, 'clear_now', None)
                    if callable(clear):
                        try:
                            clear()
                        except Exception:
                            pass
                if built_runtime is not None:
                    built_runtime.release()
            self.status['error'] = f'audio: {exc}'
            self.status['audio'] = False
            self.status['haptics'] = False
            self.status['audio_backend'] = None
            self._backend = None
            self._drop_audio_output()
            self._audio_retry_at = time.monotonic() + 1.0
            return False

    def _refresh_sink_volume(self):
        backend = getattr(self, '_backend', None)
        if not (self._using_pw and self._sink and backend is not None):
            self._sink_vol = 1.0
            self._sink_mute = False
            self._haptic_comp = 1.0
            self._expose_sink_status()
            return
        try:
            vol, muted = backend.sink_volume(self._sink)
            vol = float(vol)
            if not np.isfinite(vol) or vol < 0.0:
                vol = 1.0
            self._sink_vol = vol
            self._sink_mute = bool(muted)
        except Exception:
            self._sink_vol = 1.0
            self._sink_mute = False
        # Respect the user's sink volume: no inverse-cubic boost or
        # saturation, and mute never triggers automatic unmute.
        self._haptic_comp = 1.0
        self._expose_sink_status()

    def _expose_sink_status(self):
        self.status['sink_volume'] = float(self._sink_vol)
        self.status['sink_muted'] = bool(self._sink_mute)

    def _track_retiring_audio_thread(self, thread):
        if thread is None or thread is threading.current_thread():
            return
        moving = getattr(self, '_retiring_audio_threads', None)
        if moving is None:
            moving = []
            self._retiring_audio_threads = moving
        if not any(item is thread for item in moving):
            moving.append(thread)

    def _reap_retiring_audio_threads(self, timeout=0.05):
        moving = list(getattr(self, '_retiring_audio_threads', []) or [])
        remaining = []
        for thread in moving:
            if thread is None:
                continue
            if thread is not threading.current_thread():
                try:
                    if _thread_alive(thread):
                        thread.join(timeout=timeout)
                except Exception:
                    pass
            if _thread_alive(thread):
                remaining.append(thread)
        self._retiring_audio_threads = remaining

    def _retire_audio_thread(self, timeout=0.3):
        old_thread = getattr(self, '_audio_thread', None)
        old_stop = getattr(self, '_audio_stop', None)
        if old_thread is not None and old_stop is not None:
            old_stop.set()
        if old_thread is not None and old_thread is not threading.current_thread():
            try:
                if _thread_alive(old_thread):
                    old_thread.join(timeout=timeout)
            except Exception:
                pass
            if _thread_alive(old_thread):
                self._track_retiring_audio_thread(old_thread)
        if getattr(self, '_audio_thread', None) is old_thread:
            self._audio_thread = None
        self._reap_retiring_audio_threads(timeout=0.05)

    def _teardown_pipeline(self):
        audio_thread = getattr(self, '_audio_thread', None)
        stop_event = getattr(self, '_audio_stop', None)
        if stop_event is not None:
            stop_event.set()
        if audio_thread is not None and audio_thread is not threading.current_thread():
            try:
                audio_thread.join(timeout=1.0)
            except Exception:
                pass
        self._reap_retiring_audio_threads(timeout=0.05)
        # Detach only after the audio thread has been asked to stop.  Cleanup
        # follows the strict _audio_process_lock -> _audio_io_lock order; if
        # an old audio thread is still stuck after the join timeout we never
        # hold _audio_io_lock while waiting for the process lock (which could
        # deadlock a thread waiting in _write_audio).
        detached = {'tap': None}

        def _detach_locked(_token):
            detached['tap'] = self._monitor_session.detach()

        transition = self._render_session.teardown(on_locked=_detach_locked)
        tap = detached['tap']
        out = transition.out
        acquired = transition.acquired
        self._mark_compensation_inactive()
        self._speaker_stream.set_mode(
            'IDLE' if self._has_bt_bridge_for_mode() else 'FULL')
        for closer in (tap, out):
            if closer is not None:
                try:
                    closer.close()
                except Exception:
                    pass
        self._sink = None
        self._using_pw = False
        self._sink_vol = 1.0
        self._sink_mute = False
        self._haptic_comp = 1.0
        self._expose_sink_status()
        snapshot = self._routing.deactivate_output()
        self.status.update(snapshot.status_fields())
        self._backend = None
        self._monitor_session.reset()
        self.status['audio'] = False
        self.status['haptics'] = False
        self.status['audio_backend'] = None
        # The session mixer itself was already detached/deferred above (bound
        # to the retired generation): if the process lock was acquirable it
        # was cleared while no block was in flight; otherwise it is in
        # _deferred_mixer_cleanup and the process-lock-guarded drain clears it
        # only once it is no longer the current mixer.  ``_stop_event_server``
        # detaches it from the live session (and re-defers or clears it).
        if audio_thread is not None and _thread_alive(audio_thread):
            self._track_retiring_audio_thread(audio_thread)
        if getattr(self, '_audio_thread', None) is audio_thread:
            self._audio_thread = None
        mic = self._mic
        self._mic = None
        if mic is not None:
            try:
                mic.stop()
            except Exception:
                pass
        self._set_mic_inactive(None)

    def _set_mic_inactive(self, error=None):
        self.status.update(
            mic=False, mic_level=0.0, mic_input_rms=0.0,
            mic_output_rms=0.0, mic_denoise=False, mic_gate=False,
            mic_rnnoise=False, mic_rnnoise_available=False,
            mic_error=str(error) if error else None)

    @staticmethod
    def _apply_mic_controls(bridge, denoise_on, strength, threshold,
                            rnnoise_on=None):
        denoise = getattr(bridge, 'denoise', None)
        if denoise is not None:
            if hasattr(denoise, 'set_strength'):
                denoise.set_strength(strength)
            if hasattr(denoise, 'set_enabled'):
                denoise.set_enabled(denoise_on)
        elif hasattr(bridge, 'set_strength'):
            bridge.set_strength(strength)
            if hasattr(bridge, 'set_denoise_enabled'):
                bridge.set_denoise_enabled(denoise_on)
        if hasattr(bridge, 'set_threshold_db'):
            bridge.set_threshold_db(threshold)
        elif denoise is not None and hasattr(denoise, 'set_threshold_db'):
            denoise.set_threshold_db(threshold)
        if rnnoise_on is not None:
            if denoise is not None and hasattr(denoise, 'set_rnnoise_enabled'):
                denoise.set_rnnoise_enabled(rnnoise_on)
            elif hasattr(bridge, 'set_rnnoise_enabled'):
                bridge.set_rnnoise_enabled(rnnoise_on)

    def _expose_mic_status(self, mic_status, denoise_on, strength, threshold,
                           rnnoise_on=None):
        active = bool(mic_status.get('active', False))
        bridge = self._mic
        denoise = getattr(bridge, 'denoise', None)
        if rnnoise_on is None:
            rnnoise_on = bool(self.config.get('mic_rnnoise'))
        denoise_enabled = mic_status.get('denoise_enabled')
        if denoise_enabled is None:
            if denoise is not None and hasattr(denoise, 'enabled'):
                try:
                    denoise_enabled = denoise.enabled
                except Exception:
                    denoise_enabled = denoise_on
            else:
                denoise_enabled = denoise_on
        gate_enabled = mic_status.get('gate_enabled')
        if gate_enabled is None:
            if denoise is not None and hasattr(denoise, 'gate_enabled'):
                try:
                    gate_enabled = denoise.gate_enabled
                except Exception:
                    gate_enabled = threshold > -80.0
            else:
                gate_enabled = threshold > -80.0
        rnnoise_enabled = mic_status.get('rnnoise_enabled')
        if rnnoise_enabled is None:
            if denoise is not None and hasattr(denoise, 'rnnoise_enabled'):
                try:
                    rnnoise_enabled = denoise.rnnoise_enabled
                except Exception:
                    rnnoise_enabled = rnnoise_on
            else:
                rnnoise_enabled = rnnoise_on
        rnnoise_available = mic_status.get('rnnoise_available')
        if rnnoise_available is None:
            if denoise is not None and hasattr(denoise, 'rnnoise_available'):
                try:
                    rnnoise_available = denoise.rnnoise_available
                except Exception:
                    rnnoise_available = False
            else:
                rnnoise_available = False
        self.status['mic'] = active
        self.status['mic_level'] = (
            _finite_float(mic_status.get('level'), 0.0) if active else 0.0)
        self.status['mic_input_rms'] = (
            _finite_float(mic_status.get('input_rms'), 0.0) if active else 0.0)
        self.status['mic_output_rms'] = (
            _finite_float(mic_status.get('output_rms'), 0.0) if active else 0.0)
        self.status['mic_denoise'] = bool(denoise_enabled) if active else False
        self.status['mic_gate'] = bool(gate_enabled) if active else False
        self.status['mic_rnnoise'] = bool(rnnoise_enabled) if active else False
        self.status['mic_rnnoise_available'] = (
            bool(rnnoise_available) if active else False)
        self.status['mic_gate_threshold_db'] = _finite_float(
            mic_status.get('threshold_db'), threshold)
        self.status['mic_strength'] = _finite_float(
            mic_status.get('strength'), strength)
        err = mic_status.get('error')
        self.status['mic_error'] = str(err) if err else None

    def _sync_virtual_mic(self, denoise_on, strength, threshold, rnnoise_on,
                          apply_error=None):
        bridge = self._bridge_lifecycle.current()
        if bridge is None:
            self._set_mic_inactive(None)
            return
        try:
            observation = self._bridge_lifecycle.observe(
                bridge, include_metrics=False)
            if not isinstance(observation, dict):
                observation = {}
        except Exception:
            observation = {}
        if not observation.get('running', False):
            self._set_mic_inactive(None)
            return
        if (not observation.get('backend_present', False)
                or not observation.get('mic_status_available', False)):
            self._set_mic_inactive(None)
            return
        try:
            mic_status = self._bridge_lifecycle.mic_status(bridge)
        except Exception as exc:
            mic_status = {'active': False, 'error': f'status failed: {exc}'}
        if not isinstance(mic_status, dict):
            mic_status = {'active': False, 'error': 'invalid mic status'}
        if not mic_status.get('active', False):
            self._set_mic_inactive(mic_status.get('error'))
            return
        if 'denoise_enabled' not in mic_status:
            mic_status.update(
                denoise_enabled=denoise_on, strength=strength,
                gate_enabled=threshold > -80.0, threshold_db=threshold,
                rnnoise_enabled=rnnoise_on, rnnoise_available=False)
        self._expose_mic_status(mic_status, denoise_on, strength, threshold,
                                rnnoise_on)
        if apply_error and not self.status.get('mic_error'):
            self.status['mic_error'] = apply_error
        if str(self.status.get('error', '')).startswith('mic:'):
            self.status['error'] = None

    def _sync_mic(self):
        if not self.running.is_set():
            return
        denoise_on, strength, threshold, rnnoise_on = self._mic_controls()
        self.status['mic_gate_threshold_db'] = threshold
        self.status['mic_strength'] = strength
        now = time.monotonic()
        active_mic = self._mic
        if active_mic is not None:
            ensure = getattr(active_mic, 'ensure_default_sink', None)
            if (callable(ensure)
                    and now >= getattr(self, '_mic_default_sink_check_at', 0.0)):
                self._mic_default_sink_check_at = now + 2.0
                try:
                    ensure(force=True)
                except Exception:
                    pass
        link = self.link
        link_stop = getattr(link, 'stop', None) if link is not None else None
        link_ready = (link is not None and
                      not (link_stop is not None and link_stop.is_set()))
        link_dev = getattr(link, 'dev', None) if link is not None else None
        virtual = bool(getattr(link_dev, 'virtual', False))
        bridge_apply_error = None
        bridge = self._bridge_lifecycle.current()
        bridge_running = False
        if bridge is not None:
            try:
                bridge_running = self._bridge_lifecycle.running(bridge)
            except Exception:
                bridge_running = False
        if (bridge is not None and bridge_running
                and hasattr(bridge, 'set_mic_controls')):
            controls = (denoise_on, strength, threshold, rnnoise_on)
            applied = getattr(self, '_applied_bridge_mic', None)
            if (applied is None or applied[0] is not bridge
                    or applied[1] != controls):
                try:
                    bridge.set_mic_controls(*controls)
                    self._applied_bridge_mic = (bridge, controls)
                except Exception as exc:
                    bridge_apply_error = f'参数应用失败: {exc}'
        elif getattr(self, '_applied_bridge_mic', None) is not None:
            self._applied_bridge_mic = None

        if link_ready and virtual:
            # Bluetooth bridge mode: the virtual USB microphone itself runs
            # the denoise/RNNoise/gate chain inside BridgeBackend, so the
            # extra MicBridge capture into ds5-mic-dn is unnecessary.
            if self._mic is not None:
                mic = self._mic
                self._mic = None
                try:
                    mic.stop()
                except Exception:
                    pass
            self._sync_virtual_mic(denoise_on, strength, threshold, rnnoise_on,
                                   bridge_apply_error)
            return

        if self._mic is not None:
            try:
                mic_status = self._mic.status()
            except Exception as exc:
                mic_status = {'active': False,
                              'error': f'status failed: {exc}'}
            if not isinstance(mic_status, dict):
                mic_status = {'active': False, 'error': 'invalid mic status'}
            if not mic_status.get('active', False):
                err = mic_status.get('error')
                mic = self._mic
                self._mic = None
                try:
                    mic.stop()
                except Exception:
                    pass
                self._set_mic_inactive(err)
                self._mic_retry_at = now + 1.5
                return
            if not link_ready:
                mic = self._mic
                self._mic = None
                try:
                    mic.stop()
                except Exception:
                    pass
                self._set_mic_inactive(None)
                return
            apply_error = None
            try:
                self._apply_mic_controls(self._mic, denoise_on,
                                         strength, threshold, rnnoise_on)
            except Exception as exc:
                apply_error = f'参数应用失败: {exc}'
            try:
                mic_status = self._mic.status()
            except Exception as exc:
                mic_status = {'active': False,
                              'error': f'status failed: {exc}'}
            if not isinstance(mic_status, dict) or not mic_status.get('active', False):
                err = mic_status.get('error') if isinstance(mic_status, dict) else None
                mic = self._mic
                self._mic = None
                try:
                    mic.stop()
                except Exception:
                    pass
                self._set_mic_inactive(err)
                self._mic_retry_at = time.monotonic() + 1.5
                return
            self._expose_mic_status(mic_status, denoise_on, strength,
                                    threshold, rnnoise_on)
            if apply_error and not self.status.get('mic_error'):
                self.status['mic_error'] = apply_error
            if str(self.status.get('error', '')).startswith('mic:'):
                self.status['error'] = None
            return

        if not link_ready:
            self._set_mic_inactive(None)
            return
        if now < getattr(self, '_mic_retry_at', 0.0):
            self.status['mic'] = False
            return

        backend = getattr(self, '_backend', None)
        if backend is None:
            self._set_mic_inactive('音频后端未就绪')
            self._mic_retry_at = now + 1.5
            return
        cap = backend.capability('virtual_mic')
        if not cap.ok:
            self._set_mic_inactive(cap.reason or '虚拟麦克风不可用')
            self._mic_retry_at = now + 5.0
            return
        card = getattr(self, '_card', None)
        if card is None:
            self._set_mic_inactive('手柄麦克风源未就绪（等待音频卡）')
            self._mic_retry_at = now + 1.5
            return
        card_id = card.get('id') if hasattr(card, 'get') else card
        has_index = isinstance(card, dict) and card.get('index') is not None
        if not card_id and not has_index:
            self._set_mic_inactive('手柄麦克风源未就绪（缺少音频卡 ID）')
            self._mic_retry_at = now + 1.5
            return
        tuning = self._audio_tuning()
        policy = tuning.capture_policy
        if policy not in ('pulse', 'pipewire', 'auto'):
            policy = 'legacy'
        pulse_source = None
        pw_source = None
        lookup_err = None
        if policy == 'legacy':
            try:
                source = backend.find_source(card)
                lookup_err = None
            except Exception as exc:
                source = None
                lookup_err = f'{type(exc).__name__}: {exc}'
        elif policy == 'pulse':
            from . import audio as audio_mod
            try:
                source = audio_mod.find_pulse_source_for_card(card)
                lookup_err = None
            except Exception as exc:
                source = None
                lookup_err = f'{type(exc).__name__}: {exc}'
        elif policy == 'pipewire':
            from . import audio as audio_mod
            try:
                source = audio_mod.find_source_for_card(card)
                lookup_err = None
            except Exception as exc:
                source = None
                lookup_err = f'{type(exc).__name__}: {exc}'
        else:
            from . import audio as audio_mod
            errors = []
            try:
                pulse_source = audio_mod.find_pulse_source_for_card(card)
            except Exception as exc:
                pulse_source = None
                errors.append(f'{type(exc).__name__}: {exc}')
            try:
                pw_source = audio_mod.find_source_for_card(card)
            except Exception as exc:
                pw_source = None
                errors.append(f'{type(exc).__name__}: {exc}')
            source = pulse_source or pw_source
            lookup_err = '; '.join(errors) if errors else None
        if not source:
            msg = lookup_err or f'手柄麦克风源未就绪（card={card_id or "?"}）'
            self._set_mic_inactive(msg)
            self._mic_retry_at = now + 1.5
            return
        if not self.running.is_set():
            self._set_mic_inactive(None)
            return
        try:
            from .mic import MicBridge
            mic_kwargs = dict(
                source=source, strength=strength,
                threshold_db=threshold, rnnoise=rnnoise_on,
                backend=backend, routing=self._routing)
            if policy == 'pulse':
                mic_kwargs['capture_policy'] = 'pulse'
                mic_kwargs['capture_backend'] = 'parec'
            elif policy == 'pipewire':
                mic_kwargs['capture_policy'] = 'pipewire'
                mic_kwargs['capture_backend'] = 'pwcat'
            elif policy == 'auto':
                mic_kwargs['capture_policy'] = 'auto'
                mic_kwargs['capture_backend'] = 'auto'
                mic_kwargs['source_pipewire'] = pw_source
            if (tuning.capture_latency_ms != 20
                    or tuning.capture_process_time_ms != 10):
                mic_kwargs['capture_latency_ms'] = tuning.capture_latency_ms
                mic_kwargs['capture_process_time_ms'] = (
                    tuning.capture_process_time_ms)
            mic = MicBridge(**mic_kwargs)
            self._mic = mic
            self._apply_mic_controls(mic, denoise_on, strength, threshold,
                                     rnnoise_on)
            mic.start()
            if not self.running.is_set() or self._mic is not mic:
                try:
                    mic.stop()
                except Exception:
                    pass
                if self._mic is mic:
                    self._mic = None
                return
            try:
                mic_status = mic.status()
            except Exception as exc:
                mic_status = {'active': True, 'error': None}
            if not isinstance(mic_status, dict):
                mic_status = {'active': True}
            if not mic_status.get('active', False):
                err = mic_status.get('error') or 'mic bridge not active'
                raise RuntimeError(err)
            self._expose_mic_status(mic_status, denoise_on, strength,
                                    threshold, rnnoise_on)
            self._mic_retry_at = 0.0
            if str(self.status.get('error', '')).startswith('mic:'):
                self.status['error'] = None
        except Exception as exc:
            mic = self._mic
            self._mic = None
            if mic is not None:
                try:
                    mic.stop()
                except Exception:
                    pass
            self._set_mic_inactive(str(exc))
            self.status['error'] = f'mic: {exc}'
            self._mic_retry_at = time.monotonic() + 1.5

    def _audio_loop(self, stop_event=None, token=_UNSET, clock=_UNSET,
                    mixer=_UNSET):
        if stop_event is None:
            stop_event = getattr(self, '_audio_stop', None)
        # Direct tests may launch _audio_loop with only stop_event; default
        # token/clock/mixer to the engine's current generation/instances.
        # Production _open_audio always passes captured values explicitly.
        if token is _UNSET:
            with self._audio_io_lock:
                token = int(self._render_session.current_token_locked())
        if clock is _UNSET:
            clock = self._sample_clock
        if mixer is _UNSET:
            mixer = getattr(self, '_haptic_mixer', None)
        local = getattr(self, '_audio_local', None)
        if local is None:
            local = threading.local()
            self._audio_local = local
        local.stop_event = stop_event
        period = HOP / 48000.0
        next_deadline = time.monotonic()
        telemetry_expected_start = None
        while (self.running.is_set()
               and (stop_event is None or not stop_event.is_set())):
            link = self.link
            if link is None or link.stop.is_set():
                return
            block = None
            with self._audio_io_lock:
                if stop_event is not None and stop_event.is_set():
                    return
                block = self._monitor_session.read_block(
                    HOP, timeout=0.012)
            self._monitor_session.close_pending()
            if (not isinstance(block, np.ndarray) or block.ndim != 2
                    or block.shape[1] < 2):
                block = np.zeros((HOP, 2), dtype=np.float32)
            elif block.shape[0] < HOP:
                pad = np.zeros((HOP - block.shape[0], block.shape[1]),
                               dtype=np.float32)
                block = np.concatenate((block, pad), axis=0)
            elif block.shape[0] > HOP:
                block = block[:HOP]
            if stop_event is not None and stop_event.is_set():
                return
            if not self.running.is_set():
                return
            telemetry = getattr(self, '_telemetry', None)
            late_ms = None
            if (telemetry is not None
                    and getattr(telemetry, 'enabled', False)):
                actual_start = time.monotonic()
                if telemetry_expected_start is None:
                    late_ms = 0.0
                    telemetry_expected_start = actual_start + period
                else:
                    late_ms = max(
                        0.0,
                        (actual_start - telemetry_expected_start) * 1000.0)
                    telemetry_expected_start = max(
                        telemetry_expected_start, actual_start) + period
                local.deadline_late_ms = late_ms
            else:
                telemetry_expected_start = None
            try:
                self._process_block(block, token=token, clock=clock,
                                    mixer=mixer)
            except Exception as exc:
                self.status['error'] = f'dsp: {exc}'
                time.sleep(0.005)
            finally:
                if late_ms is not None:
                    local.deadline_late_ms = None
            next_deadline += period
            now = time.monotonic()
            if now < next_deadline:
                wait = min(next_deadline - now, 0.02)
                if stop_event is not None:
                    if stop_event.wait(wait):
                        return
                else:
                    time.sleep(wait)
            elif now - next_deadline > period * 5:
                next_deadline = now

    def _safe_mixer_cleanup(self, mixer):
        return self._render_session.safe_mixer_cleanup(mixer)

    def _apply_mixer(self, mixer, wl, wr, enabled):
        return self._render_session.apply_mixer(mixer, wl, wr, enabled)

    def _pause_output_stage(self, stage, frames):
        return self._render_session.pause_output_stage(stage, frames)

    def _apply_output_stage(self, stage, wl, wr, start_sample, plan,
                            bt_mode):
        return self._render_session.apply_output_stage(
            stage, wl, wr, start_sample, plan, bt_mode)

    def _record_stale_block(self, telemetry=None, tel_enabled=False):
        return self._render_session.record_stale_block(
            telemetry, tel_enabled)

    def _generation_is_current(self, explicit_token):
        return self._render_session.generation_is_current(explicit_token)

    def _process_block(self, block, token=_UNSET, clock=_UNSET, mixer=_UNSET):
        return self._render_session.process_block(
            block, token=token, clock=clock, mixer=mixer)

    def _record_block_telemetry(self, telemetry, t0, clock_obj, mixer_ms):
        return self._render_session.record_block_telemetry(
            telemetry, t0, clock_obj, mixer_ms)

    def _write_audio(self, wl, wr, token=None, *, start_sample=None,
                     cue_mode=None, cue_gate=None, cue_decision=None):
        if cue_decision is None:
            return self._render_session.write_audio(
                wl, wr, token=token, start_sample=start_sample,
                cue_mode=cue_mode, cue_gate=cue_gate)
        return self._render_session.write_audio(
            wl, wr, token=token, start_sample=start_sample,
            cue_mode=cue_mode, cue_gate=cue_gate,
            cue_decision=cue_decision)

    # ---------- speaker / trigger cleanup ----------
    def _apply_triggers_off(self, link=None):
        if link is None:
            link = self.link
        if link is None:
            return
        off = triggers.effect_off()
        link.send_output(right_effect=off, left_effect=off)

    def _close_link(self, link=None):
        if link is None:
            link = self.link
        if link is None:
            self._control_session.close_link_release(None)
            self._clear_device_snapshots()
            if self._has_bt_bridge_for_mode():
                self._speaker_stream.set_mode('IDLE')
            try:
                self._reconcile_actuator_compensation()
            except Exception:
                pass
            return
        # Cancel any in-progress calibration while the hidraw link is still
        # open so the controller can be reset out of calibration mode.
        if self._calibration_session is not None:
            try:
                self.release_calibration_session()
            except Exception:
                self._calibration_hold = False
        self._control_session.close_link_release(link)
        close_error = None
        try:
            link.close()
        except Exception as exc:
            close_error = f'{type(exc).__name__}: {exc}'
        if self.link is link:
            self.link = None
            self._clear_device_snapshots()
            mode = ('IDLE' if self._has_bt_bridge_for_mode() else 'FULL')
            self._speaker_stream.set_mode(mode)
            try:
                self._reconcile_actuator_compensation()
            except Exception:
                pass
        try:
            self._debug.clear_input()
        except Exception:
            pass
        link_error = getattr(link, 'error', None) or close_error
        if link_error:
            self._record_status_error(f'link: {link_error}')

    def _speaker_fields(self):
        return self._control_session.speaker_fields()

    def _apply_speaker(self):
        return self._control_session.apply_speaker()

    def _drop_audio_output(self, expected=None, error=None):
        if expected is None:
            stop_event = getattr(self, '_audio_stop', None)
            if (stop_event is not None
                    and getattr(self, '_audio_thread', None) is not None):
                stop_event.set()
        detached = {'tap': None}

        def _detach_locked(_token):
            if error is not None:
                self.status['error'] = str(error)
            if expected is not None:
                stop_event = getattr(self, '_audio_stop', None)
                if (stop_event is not None
                        and getattr(self, '_audio_thread', None) is not None):
                    stop_event.set()
            detached['tap'] = self._monitor_session.detach()
            self._monitor_session.reset()
            self._sink = None
            self._using_pw = False
            self._sink_vol = 1.0
            self._sink_mute = False
            self._haptic_comp = 1.0
            self._expose_sink_status()
            self._audio_retry_at = time.monotonic() + 1.0
            self.status['audio'] = False
            self.status['haptics'] = False

        transition = self._render_session.drop_output(
            expected=expected, on_locked=_detach_locked)
        if transition is None:
            return False
        tap = detached['tap']
        out = transition.out
        self._mark_compensation_inactive()
        mode = ('IDLE' if self._has_bt_bridge_for_mode() else 'FULL')
        self._speaker_stream.set_mode(mode)
        # Reset shared routing state outside _audio_io_lock; the epoch bump
        # cancels any in-flight observe from overwriting these cleared five
        # keys (best-effort; the next observe converges).
        self._reset_default_sink_state()
        for closer in (tap, out):
            if closer is not None:
                try:
                    closer.close()
                except Exception:
                    pass
        return True

    def _ensure_audio_target(self):
        failure = None
        ensure = None
        with self._audio_io_lock:
            out = self._out
            if out is None:
                return False
            try:
                is_open = getattr(out, 'is_open', True)
                if callable(is_open):
                    is_open = is_open()
                if not is_open:
                    raise RuntimeError('音频输出流已关闭')
                ensure = getattr(out, 'ensure_target', None)
            except Exception as exc:
                failure = exc
        if failure is not None:
            self._drop_audio_output(expected=out, error=f'audio: {failure}')
            return False
        if ensure is not None:
            try:
                result = ensure()
                if result is False and hasattr(out, 'is_open'):
                    is_open = out.is_open
                    if callable(is_open):
                        is_open = is_open()
                    if not is_open:
                        raise RuntimeError('音频输出流已关闭')
            except Exception as exc:
                self._drop_audio_output(expected=out, error=f'audio: {exc}')
                return False
        with self._audio_io_lock:
            return self._out is out

    def _tick_control_tasks(self):
        try:
            self._control_session.tick()
        except Exception:
            pass

    def _tick(self):
        telemetry = getattr(self, '_telemetry', None)
        if telemetry is not None:
            telemetry.enabled = bool(
                self.config.get('latency_telemetry_enabled', False))
        if not self.running.is_set():
            return
        if self.link is None:
            try:
                self._control_session.reconcile_scheduler(create=False)
            except Exception:
                pass
            mode = ('IDLE' if self._has_bt_bridge_for_mode() else 'FULL')
            self._speaker_stream.set_mode(mode)
            try:
                self._reconcile_actuator_compensation()
            except Exception:
                pass
            return
        self._speaker_stream.refresh_mode()
        if self._out is None:
            self._discard_pending_events()
        if self.link.battery:
            self.status['battery'] = self.link.battery
        self._apply_speaker()
        if self._out is None and time.monotonic() >= getattr(self, '_audio_retry_at', 0.0):
            self._open_audio(self.link.dev)
        now = time.monotonic()
        if now >= self._tap_check_at:
            self._tap_check_at = now + 1.0
            self._refresh_tap_if_needed()
            self._ensure_audio_target()
        if now >= self._vol_check_at:
            self._vol_check_at = now + 2.0
            self._refresh_sink_volume()
        self._sync_mic()
        try:
            dev = getattr(self.link, 'dev', None)
            if dev is not None and bool(getattr(dev, 'virtual', False)):
                self._refresh_virtual_capabilities(dev)
        except Exception:
            pass
        try:
            self._reconcile_actuator_compensation()
        except Exception:
            pass
        self._tick_control_tasks()
