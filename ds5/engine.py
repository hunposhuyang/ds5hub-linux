"""Runtime: one DualSense, haptics pipeline, speaker, mic."""
import fcntl
import logging
import os
import stat
import threading
import time

import numpy as np

from . import audio_capture, control_sink, control_tasks
from . import config as cfgmod
from . import haptic_catalog, hidproto, triggers
from .audio import AudioTuning
from .audio_routing import (
    DEFAULT_SINK_RESTORE_WINDOW,
    AudioModuleSinkCommands,
    AudioRouting,
    BackendSinkCommands,
    is_dualsense_sink,
    is_virtual_mic_sink,
    select_switch_default_sink,
)
from .btcodec import QualityHapticDownsampler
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
from .device import HidDevice, enumerate_devices, find_device
from .device_identity import (
    BridgeIdentity,
    DeviceIdentity,
    FIRMWARE_SOURCE_USB_LIVE,
    FirmwareSnapshot,
    IdentityStore,
    IDENTITY_SOURCE_BT_MAC,
    IDENTITY_SOURCE_BRIDGE,
    IDENTITY_SOURCE_UNKNOWN,
    IDENTITY_SOURCE_USB_SERIAL,
)
from .latency_telemetry import LatencyTelemetry
from .runtime_status import RuntimeSources, RuntimeStatus
from .sample_clock import SampleClock

HOP = 480
_UNSET = object()
log = logging.getLogger(__name__)

_SPEAKER_CLAIM_FIELDS = (
    control_sink.HEADPHONE_VOLUME,
    control_sink.SPEAKER_VOLUME,
    control_sink.AUDIO_CONTROL,
    control_sink.AUDIO_CONTROL2,
)


def _default_control_snapshot():
    """Return a fresh fixed-schema control ownership snapshot (mode off)."""
    return {
        'mode': 'off',
        'claims': [],
        'foreign_write_conflicts': {},
        'pending_unreleased': [],
        'release_failures': [],
    }


_CONTROL_TASK_COUNTER_KEYS = (
    'started', 'cancelled', 'finished', 'writes', 'releases',
    'release_failures', 'stale_claims',
)


def _default_control_task_status(mode='off'):
    """Return a fresh fixed-schema zero control-task status mapping."""
    if mode not in ('off', 'observe', 'enforce'):
        mode = 'off'
    return {
        'available': False,
        'enabled': False,
        'mode': mode,
        'active_tasks': [],
        'pending_release': [],
        'errors': 0,
        'last_error_code': '',
        'counters': {key: 0 for key in _CONTROL_TASK_COUNTER_KEYS},
    }


def _finite_float(value, default=0.0):
    if isinstance(value, bool):
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return number if np.isfinite(number) else float(default)


_COMPENSATION_KEY_UNSET = object()
_SPEAKER_CUE_STATUS_FIELDS = (
    'cue_enabled',
    'sync_enabled',
    'sync_target',
    'sync_side',
    'sync_noop_no_cue',
    'queued',
    'playing',
    'total_frames',
    'cancelled_queued',
    'cancelled_playing',
    'late_cues',
    'delay_clamped',
)
_AUDIO_MODES = ('FULL', 'HAPTICS', 'IDLE')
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


def _empty_waveform_player_status():
    return {key: 0 for key in _WAVEFORM_PLAYER_STATUS_KEYS}


class _AudioGeneration:
    """Immutable-by-convention snapshot of one audio session generation.

    Control threads publish a fresh instance under ``_audio_io_lock``.  The
    audio thread snapshots the generation and its references once at
    ``_process_block`` entry, so a stale block can never advance objects that
    belong to a newer generation.
    """

    __slots__ = ('token', 'output_stage', 'cue_lane', 'sync_plan',
                 'uses_bt_bridge', 'cue_wake', 'haptic_bus',
                 'waveform_player',
                 'waveform_player_attached', 'waveform_library',
                 'waveform_library_error', 'waveform_library_message',
                 'waveform_library_key')

    def __init__(self, token, output_stage=None, cue_lane=None,
                 sync_plan=None, uses_bt_bridge=False, cue_wake=False,
                 haptic_bus=None,
                 waveform_player=None, waveform_player_attached=False,
                 waveform_library=None, waveform_library_error=None,
                 waveform_library_message=None, waveform_library_key=None):
        self.token = int(token)
        self.output_stage = output_stage
        self.cue_lane = cue_lane
        self.sync_plan = sync_plan
        self.uses_bt_bridge = bool(uses_bt_bridge)
        # Set when a new cue is enqueued while a BT bridge stream is not in
        # FULL; lets the engine keep writing speaker audio long enough for
        # BtStreamPipeline to observe speaker_active and enter FULL.
        self.cue_wake = bool(cue_wake)
        self.haptic_bus = haptic_bus
        self.waveform_player = waveform_player
        self.waveform_player_attached = bool(waveform_player_attached)
        self.waveform_library = waveform_library
        self.waveform_library_error = waveform_library_error
        self.waveform_library_message = waveform_library_message
        self.waveform_library_key = waveform_library_key

    def __repr__(self):
        return (f'<_AudioGeneration token={self.token} '
                f'stage={self.output_stage is not None} '
                f'cue_lane={self.cue_lane is not None} '
                f'haptic_bus={self.haptic_bus is not None} '
                f'waveform_player={self.waveform_player is not None}>')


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


def _bridge_public_error(bridge):
    if bridge is None:
        return None
    try:
        observed = _observe_public_bridge(bridge, include_metrics=False)
        if isinstance(observed, dict):
            return observed.get('error')
    except Exception:
        pass
    error = _public_attr(bridge, 'error', None)
    if not error:
        backend = _public_attr(bridge, 'backend', None)
        if backend is not None:
            error = _public_attr(backend, 'error', None)
    return error


def _observe_public_bridge(bridge, include_metrics=False):
    """Read-only bridge observation using public APIs only.

    Implementations with a public ``observe()`` method are used directly.
    Legacy test doubles without ``observe()`` fall back to public
    attributes/methods, including a public ``backend`` attribute when
    present; every fallback field is isolated with its own exception guard.
    Private bridge internals are never touched.
    """
    if bridge is None:
        return None
    observe = _public_attr(bridge, 'observe', None)
    if callable(observe):
        try:
            result = observe(include_metrics=include_metrics)
        except TypeError:
            try:
                result = observe(include_metrics)
            except TypeError:
                result = observe()
            except Exception:
                raise
        return result if isinstance(result, dict) else {}
    try:
        running = bool(_public_attr(bridge, 'running', False))
    except Exception:
        running = False
    backend = _public_attr(bridge, 'backend', None)
    error = _public_attr(bridge, 'error', None)
    if not error and backend is not None:
        try:
            error = _public_attr(backend, 'error', None)
        except Exception:
            error = None
    metrics = {}
    if include_metrics:
        getter = _public_attr(bridge, 'debug_metrics', None)
        if callable(getter):
            try:
                value = getter()
                if isinstance(value, dict):
                    metrics = value
            except Exception:
                metrics = {}
    mic = None
    mic_summary_fn = _public_attr(bridge, 'mic_summary', None)
    if not callable(mic_summary_fn) and backend is not None:
        mic_summary_fn = _public_attr(backend, 'mic_summary', None)
    if callable(mic_summary_fn):
        try:
            value = mic_summary_fn()
            if isinstance(value, dict):
                mic = dict(value)
        except Exception:
            mic = None
    driver_state = _public_attr(bridge, 'driver_state', None)
    driver_error = _public_attr(bridge, 'driver_error', None)
    try:
        cleanup_errors = list(
            _public_attr(bridge, 'cleanup_errors', None) or [])
    except Exception:
        cleanup_errors = []
    mic_fn = _public_attr(bridge, 'mic_status', None)
    backend_mic_fn = (_public_attr(backend, 'mic_status', None)
                      if backend is not None else None)
    try:
        backend_present = bool(
            backend is not None
            or callable(mic_fn)
            or callable(_public_attr(bridge, 'mic_summary', None))
            or _public_attr(bridge, 'backend_present', False))
    except Exception:
        backend_present = backend is not None
    try:
        mic_status_available = bool(
            callable(mic_fn) or callable(backend_mic_fn))
    except Exception:
        mic_status_available = False
    return {
        'running': running,
        'backend_present': backend_present,
        'mic_status_available': mic_status_available,
        'error': error,
        'driver_state': driver_state,
        'driver_error': driver_error,
        'cleanup_errors': cleanup_errors,
        'metrics': metrics,
        'mic': mic,
    }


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


class ObservedLink:
    """Delegating :class:`PadLink` wrapper recording app control intent.

    Installed only for ``control_arbiter_mode='observe'``.  Every attribute
    and method is delegated to the wrapped link; ``send_output`` records the
    app's control fields/values/valid flags before forwarding the exact same
    call unchanged.  ``write`` is forwarded untouched and never interpreted
    as app control intent.  Recording failures are isolated so output bytes
    and timing are never affected.
    """

    def __init__(self, link, engine):
        object.__setattr__(self, '_link', link)
        object.__setattr__(self, '_engine', engine)

    def __getattr__(self, name):
        return getattr(self._link, name)

    def __setattr__(self, name, value):
        if name in ('_link', '_engine'):
            object.__setattr__(self, name, value)
        else:
            setattr(self._link, name, value)

    def write(self, data):
        return self._link.write(data)

    def _record_intent(self, fields):
        try:
            engine = self._engine
            if engine is None:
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
            if virtual:
                bridge = None
                getter = getattr(engine, '_current_bridge', None)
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
                recorder = getattr(engine, '_record_usb_observed_app', None)
                if callable(recorder):
                    recorder(present, values, valid_flags)
        except Exception:
            pass

    def send_output(self, **fields):
        self._record_intent(fields)
        return self._link.send_output(**fields)


class Engine:
    def __init__(self, config: cfgmod.Config, manage_bridge=True, clock=None,
                 identity_store=None):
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
        self._bridge = None
        self._bridge_lock = threading.RLock()
        self._bridge_cond = threading.Condition(self._bridge_lock)
        self._bridge_busy = False
        self._bridge_retry_at = 0.0
        self._lock_fd = None
        self._lock_extra_fds = []
        self._run_thread = None
        self._bridge_thread = None
        self._engine = None
        self._backend = None
        self._out = None
        self._tap = None
        self._mic = None
        self._speaker_sig = None
        self._card = None
        self._sink = None
        self._using_pw = False
        self._default_sink = ''
        self._tap_channels = 2
        self._capture_mode = ''
        self._monitor_target = ''
        self._tap_lock = threading.Lock()
        self._audio_io_lock = threading.RLock()
        self._audio_process_lock = threading.RLock()
        self._waveform_lock = threading.RLock()
        self._audio_generation = 0
        self._audio_generation_state = None
        self._stale_blocks = 0
        self._sample_clock = SampleClock(48000)
        self._audio_local = threading.local()
        self._retiring_audio_threads = []
        self._audio_stop = threading.Event()
        self._sink_vol = 1.0
        self._sink_mute = False
        # Kept at 1.0: the user's sink volume is respected as-is (no
        # inverse-cubic boost / saturation).
        self._haptic_comp = 1.0
        self._usb_control_coordinator = None
        self._usb_control_claim = None
        self._control_task_lock = threading.RLock()
        self._control_task_scheduler = None
        self._control_task_scheduler_coordinator = None
        self._speaker_claim = None
        self._speaker_claim_coordinator = None
        self._usb_observed_app = {}
        self._haptic_bus = None
        self._haptic_bus_paused = False
        self._waveform_player = None
        self._pending_waveform_cleanup = []
        self._retired_audio_generations = []
        # Deferred clears of mixers that belonged to a retired session, bound
        # to the generation token current at registration: ``(token, mixer)``
        # pairs.  A drain may clear an entry only while holding
        # _audio_process_lock (no block in flight) and only when the entry's
        # mixer is not the current ``self._haptic_mixer`` (shared session
        # state must never be cleared by a deferred/drain path).
        self._deferred_mixer_cleanup = []
        # Start in FULL until an actual active bridge / virtual USB device is
        # observed.  A bare connection='bt' configuration can fall back to a
        # raw BT hidraw link with no bridge, which must remain playable.
        self._bt_stream_mode = 'FULL'
        self._actuator_profile_store = None
        self._compensation_status_lock = threading.Lock()
        self._compensation_status = self._empty_compensation_status()
        self._compensation_key = _COMPENSATION_KEY_UNSET
        self._speaker_sync_plan = None
        self._routing = AudioRouting(clock=clock or time.monotonic)
        self._bridge_cleanup_retry = None
        self._bridge_cleanup_retry_at = 0.0
        self._bridge_cleanup_retry_delay = 5.0
        self._mic_default_sink_check_at = 0.0
        self._vol_check_at = 0.0
        self._tap_check_at = 0.0
        self._monitor_retry_at = 0.0
        self._audio_retry_at = 0.0
        self._mic_retry_at = 0.0
        self._event_inbox = None
        self._event_server = None
        self._haptic_mixer = None
        from .debug import DebugState
        from . import haptic_profiles
        self._debug = DebugState()
        self._profile_signature = haptic_profiles.config_signature(config)
        self._calibration_hold = False
        self._calibration_lock = threading.RLock()
        self._calibration_session = None
        self._history = None
        self._audio_generation_state = self._initial_audio_generation()

    # ---------- Wave4 output stage / speaker sync helpers ----------
    @staticmethod
    def _empty_compensation_status():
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

    @staticmethod
    def _waveform_library_key(cfg):
        return (
            cfg['assets_dir'],
            int(cfg['max_file_bytes']),
            float(cfg['max_duration_s']),
            int(cfg['cache_bytes']),
            int(cfg['max_files']),
            int(cfg['seed']),
        )

    @staticmethod
    def _bus_has_source(bus, source):
        if bus is None or source is None:
            return False
        sources = getattr(bus, '_sources', None)
        if isinstance(sources, (list, tuple)):
            for entry in sources:
                if entry is source:
                    return True
                if (isinstance(entry, (tuple, list)) and len(entry) >= 2
                        and entry[1] is source):
                    return True
            return False
        snapshot = getattr(bus, 'snapshot', None)
        if callable(snapshot):
            try:
                snap = snapshot()
            except Exception:
                snap = None
            if isinstance(snap, dict):
                return int(snap.get('sources', 0) or 0) > 0
        return True

    def _compensation_config(self):
        return {
            'enabled': self._config_bool(
                'haptic_compensation_enabled', False),
            'profile': self._config_enum(
                'haptic_compensation_profile', ('auto', 'none'), 'auto'),
            'allow_firmware_mismatch': self._config_bool(
                'haptic_compensation_allow_firmware_mismatch', False),
            'max_boost_db': self._config_float(
                'haptic_compensation_max_boost_db', 6.0, 0.0, 12.0),
            'headroom_db': self._config_float(
                'haptic_compensation_headroom_db', 3.0, 0.0, 12.0),
        }

    def _speaker_config(self):
        return {
            'cue_enabled': self._config_bool('speaker_cue_enabled', False),
            'sync_enabled': self._config_bool('speaker_sync_enabled', False),
            'target': self._config_enum(
                'speaker_sync_target', ('auto', 'speaker', 'haptic'), 'auto'),
            'delay_ms': self._config_int('speaker_cue_delay_ms', 0, 0, 200),
            'downsampler': self._config_enum(
                'bt_haptics_downsampler', ('legacy', 'quality'), 'legacy'),
        }

    @staticmethod
    def _snap_attr(obj, names, default=None):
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

    def _compensation_snapshot_key(self, cfg):
        identity = self._device_identity
        firmware = self._firmware_snapshot
        identity_part = (
            self._snap_attr(identity, ('device_key', 'key'), ''),
            self._snap_attr(identity, ('model',), ''),
            self._snap_attr(identity, ('transport',), ''),
            self._snap_attr(identity, ('source',), ''),
        )
        firmware_part = (
            self._snap_attr(firmware, ('source',), 'unknown'),
            self._snap_attr(firmware, ('fingerprint',), ''),
            bool(self._snap_attr(
                firmware, ('usable_for_profile',), False)),
        )
        return (cfg['enabled'], cfg['profile'],
                cfg['allow_firmware_mismatch'],
                float(cfg['max_boost_db']), float(cfg['headroom_db']),
                identity_part, firmware_part)

    def _compute_compensation_key(self, cfg=None):
        if cfg is None:
            cfg = self._compensation_config()
        return self._compensation_snapshot_key(cfg)

    def _store_compensation_status(self, status):
        fixed = self._empty_compensation_status()
        if isinstance(status, dict):
            for key in fixed:
                if key in status:
                    fixed[key] = status[key]
        with self._compensation_status_lock:
            self._compensation_status = fixed

    @staticmethod
    def _compensation_meta_from_comp(comp, reason, profile_id,
                                     research_pending=False, error=None):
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

    def _evaluate_actuator_compensation(self, cfg):
        if not cfg['enabled']:
            return None, {
                'enabled': False,
                'active': False,
                'profile_id': None,
                'reason': 'disabled',
                'research_pending': False,
                'delay_samples': 0,
                'errors': 0,
                'error': None,
            }
        try:
            from . import actuator_profiles as ap
        except Exception as exc:
            return None, self._compensation_meta_from_comp(
                None, 'error', None, error=type(exc).__name__)
        identity = self._device_identity
        firmware = self._firmware_snapshot
        mode = cfg['profile']
        allow = bool(cfg['allow_firmware_mismatch'])
        max_boost = float(cfg['max_boost_db'])
        headroom = float(cfg['headroom_db'])
        if mode == 'none':
            try:
                selection = ap.select_profile(
                    None, identity, firmware, mode='none',
                    allow_firmware_mismatch=allow,
                    max_boost_db=max_boost, headroom_db=headroom)
                return None, self._compensation_meta_from_comp(
                    None, selection.reason or 'profile_disabled', None,
                    research_pending=selection.research_pending)
            except Exception as exc:
                return None, self._compensation_meta_from_comp(
                    None, 'error', None, error=type(exc).__name__)
        device_key = self._snap_attr(identity, ('device_key', 'key'), '')
        if not isinstance(device_key, str) or not device_key:
            return None, self._compensation_meta_from_comp(
                None, 'identity_unavailable', None)
        store = getattr(self, '_actuator_profile_store', None)
        load_error = ''
        try:
            if store is None:
                profiles_dir = ap.default_profiles_dir()
                try:
                    store = ap.ProfileStore(
                        profiles_dir, max_boost_db=max_boost,
                        headroom_db=headroom)
                except TypeError:
                    store = ap.ProfileStore(profiles_dir)
            load_result = store.load(device_key)
            load_error = getattr(load_result, 'error', '') or ''
            selection = ap.select_profile(
                load_result, identity, firmware, mode='auto',
                allow_firmware_mismatch=allow,
                max_boost_db=max_boost, headroom_db=headroom)
        except Exception as exc:
            return None, self._compensation_meta_from_comp(
                None, 'error', None, error=type(exc).__name__)
        if not selection.ok:
            reason = selection.reason or 'no_matching_profile'
            error = None
            if reason not in ('no_matching_profile', 'profile_disabled') \
                    and load_error:
                error = load_error
            return None, self._compensation_meta_from_comp(
                None, reason, None,
                research_pending=selection.research_pending, error=error)
        try:
            from .actuator_compensation import ActuatorCompensator
            comp = ActuatorCompensator(selection.profile)
        except Exception as exc:
            return None, self._compensation_meta_from_comp(
                None, 'compensator_error', None,
                research_pending=selection.research_pending,
                error=type(exc).__name__)
        meta = self._compensation_meta_from_comp(
            comp, 'selected', selection.profile_id,
            research_pending=selection.research_pending)
        return comp, meta

    def _current_generation_locked(self):
        token = int(getattr(self, '_audio_generation', 0))
        gen = getattr(self, '_audio_generation_state', None)
        if gen is None or gen.token != token:
            return _AudioGeneration(token)
        return gen

    def _install_compensator_current(self, comp):
        old_comp = None
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            stage = gen.output_stage
            if stage is not None:
                if comp is None:
                    old_comp = getattr(stage, 'compensator', None)
                    stage.replace_compensator(None)
                else:
                    stage.replace_compensator(comp)
            elif comp is not None:
                from .haptic_output_stage import HapticOutputStage
                gen.output_stage = HapticOutputStage(compensator=comp)
        if comp is None and old_comp is not None:
            reset = getattr(old_comp, 'reset', None)
            if callable(reset):
                try:
                    reset()
                except Exception:
                    pass

    def _reconcile_actuator_compensation(self):
        cfg = self._compensation_config()
        key = self._compensation_snapshot_key(cfg)
        if getattr(self, '_compensation_key', _COMPENSATION_KEY_UNSET) == key:
            return False
        if not cfg['enabled']:
            self._install_compensator_current(None)
            self._store_compensation_status(
                self._evaluate_actuator_compensation(cfg)[1])
            self._compensation_key = key
            return True
        comp, meta = self._evaluate_actuator_compensation(cfg)
        self._install_compensator_current(comp)
        self._store_compensation_status(meta)
        self._compensation_key = key
        return True

    def actuator_compensation_status(self):
        """Return an independent fixed-schema compensation status dict."""
        with self._compensation_status_lock:
            base = dict(self._compensation_status)
        fixed = self._empty_compensation_status()
        for key in fixed:
            if key in base:
                fixed[key] = base[key]
        stage = None
        try:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                stage = gen.output_stage
        except Exception:
            stage = None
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
        return {key: fixed[key] for key in fixed}

    def _bridge_is_active(self, bridge=None):
        """Return True only for a live Bridge (test doubles via observe)."""
        if bridge is None:
            bridge = self._current_bridge()
        if bridge is None:
            return False
        running = _public_attr(bridge, 'running', None)
        if running is not None:
            return bool(running)
        try:
            observation = _observe_public_bridge(
                bridge, include_metrics=False)
        except Exception:
            return False
        return (isinstance(observation, dict)
                and bool(observation.get('running', False)))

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
        cfg = self._speaker_config()
        if not cfg['cue_enabled'] and not cfg['sync_enabled']:
            return None, cfg
        try:
            from .speaker_sync import SyncPlan, resolve_sync_plan
            plan = resolve_sync_plan(
                cfg['cue_enabled'], cfg['sync_enabled'], cfg['target'],
                cfg['delay_ms'],
                transport=self._speaker_transport(dev),
                downsampler=cfg['downsampler'],
                opus_lookahead_ms=0.0, libopus_available=False)
        except Exception:
            try:
                from .speaker_sync import SyncPlan
            except Exception:
                return None, cfg
            plan = SyncPlan(
                sync_target='none', sync_side='none',
                sync_noop_no_cue=False, haptic_delay_frames=0,
                speaker_delay_frames=0, delay_clamped=False, warnings=[])
        return plan, cfg

    @staticmethod
    def _new_cue_lane(plan, cfg):
        from .speaker_sync import SpeakerCueLane
        lane = SpeakerCueLane()
        lane.configure(
            cue_enabled=True,
            sync_enabled=bool(cfg['sync_enabled']),
            sync_target=plan.sync_target,
            sync_side=plan.sync_side,
            sync_noop_no_cue=bool(plan.sync_noop_no_cue),
            delay_clamped=bool(plan.delay_clamped))
        return lane

    def _build_waveform_generation_resources(self):
        """Build a fresh per-generation HapticBus/WaveformPlayer pair.

        Disabled bus/waveform configuration performs no imports and creates
        no objects or I/O.  The caller owns the returned resources and must
        either publish them into an ``_AudioGeneration`` or release them via
        :meth:`_release_waveform_resources`.
        """
        cfg = self._waveform_config()
        if not cfg['bus_enabled']:
            return None, None, False
        from .haptic_bus import HapticBus
        bus = HapticBus()
        player = None
        attached = False
        if cfg['waveform_enabled']:
            from .waveform_player import WaveformPlayer
            max_voices = min(int(cfg['max_voices']), 8)
            player = WaveformPlayer(max_voices=max_voices, rate=48000)
            add_source = getattr(bus, 'add_source', None)
            if callable(add_source):
                try:
                    add_source(player)
                    attached = True
                except Exception:
                    try:
                        player.reset()
                    except Exception:
                        pass
                    player = None
                    attached = False
        return bus, player, attached

    def _drain_pending_waveform_cleanup(self):
        with self._audio_io_lock:
            pending = getattr(self, '_pending_waveform_cleanup', None) or []
            self._pending_waveform_cleanup = []
        for pbus, pplayer, plibrary in pending:
            self._release_waveform_resources(pbus, pplayer, plibrary)

    @staticmethod
    def _release_waveform_resources(bus, player, library=None):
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

    def _build_generation_resources(self, dev=None):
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
        comp_cfg = self._compensation_config()
        if comp_cfg['enabled']:
            comp, meta = self._evaluate_actuator_compensation(comp_cfg)
        else:
            comp, meta = None, self._evaluate_actuator_compensation(comp_cfg)
        stage = None
        if comp is not None or ring is not None:
            from .haptic_output_stage import HapticOutputStage
            stage = HapticOutputStage(compensator=comp, delay_ring=ring)
        self._store_compensation_status(meta)
        self._compensation_key = self._compensation_snapshot_key(comp_cfg)
        self._speaker_sync_plan = plan
        uses_bt = self._uses_bt_bridge_for(dev)
        bus, player, attached = self._build_waveform_generation_resources()
        return stage, lane, plan, uses_bt, bus, player, attached

    def _initial_audio_generation(self):
        stage, lane, plan, uses_bt, bus, player, attached = (
            self._build_generation_resources(None))
        self._haptic_bus = bus
        self._haptic_bus_paused = False
        self._waveform_player = player
        return _AudioGeneration(
            0, output_stage=stage, cue_lane=lane, sync_plan=plan,
            uses_bt_bridge=uses_bt, haptic_bus=bus,
            waveform_player=player, waveform_player_attached=attached)

    @staticmethod
    def _token_value(token):
        if isinstance(token, _AudioGeneration):
            return token.token
        return token

    def _acquire_process_cleanup(self, timeout=0.05):
        try:
            return bool(self._audio_process_lock.acquire(timeout=timeout))
        except Exception:
            return False

    def _release_process_lock_once(self, acquired):
        if acquired:
            try:
                self._audio_process_lock.release()
            except Exception:
                pass

    def _clear_generation_objects(self, gen):
        if gen is None:
            return
        gen.cue_wake = False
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
        bus = getattr(gen, 'haptic_bus', None)
        player = getattr(gen, 'waveform_player', None)
        library = getattr(gen, 'waveform_library', None)
        if bus is not None or player is not None or library is not None:
            self._release_waveform_resources(bus, player, library)
        self._drain_pending_waveform_cleanup()

    def _enqueue_retired_generation_locked(self, gen):
        if gen is None:
            return
        # A retired generation must never keep a pending BT cue wake.
        gen.cue_wake = False
        retired = getattr(self, '_retired_audio_generations', None)
        if retired is None:
            retired = []
            self._retired_audio_generations = retired
        if all(existing is not gen for existing in retired):
            retired.append(gen)

    def _clear_retired_generation_objects_locked(self):
        """Clear retired generations; caller must hold _audio_process_lock.

        Holding the process lock guarantees no audio block can still be using
        any retired generation object: a block keeps that lock for its whole
        lifetime, and an unstarted block checks its generation token before
        touching state.
        """
        with self._audio_io_lock:
            retired = getattr(self, '_retired_audio_generations', None) or []
            self._retired_audio_generations = []
        for gen in retired:
            self._clear_generation_objects(gen)

    def _enqueue_deferred_mixer_locked(self, mixer):
        """Register a retired session mixer for a deferred clear.

        Caller must hold ``_audio_io_lock``.  The entry binds the mixer object
        to the generation token current at registration.  A deferred drain
        only ever clears a mixer while holding ``_audio_process_lock`` (no
        block in flight) and only when that mixer is not the current
        ``self._haptic_mixer``, so a reinstall/reuse of the same object as the
        current session mixer can never be cleared by this path.
        """
        if mixer is None:
            return
        entries = getattr(self, '_deferred_mixer_cleanup', None)
        if entries is None:
            entries = []
            self._deferred_mixer_cleanup = entries
        if all(existing_mixer is not mixer for _, existing_mixer in entries):
            entries.append((self._audio_generation, mixer))

    def _clear_deferred_mixers_locked(self):
        """Clear deferred old mixers; caller must hold _audio_process_lock.

        Holding the process lock guarantees no audio block is still using any
        deferred mixer: a block holds that lock for its whole lifetime and
        snapshots the mixer under its generation-token check.  The current
        session mixer is never touched: an entry whose mixer is exactly
        ``self._haptic_mixer`` means the old object was reinstalled as the
        current one (shared state), so it is skipped and the entry dropped.
        """
        with self._audio_io_lock:
            entries = getattr(self, '_deferred_mixer_cleanup', None) or []
            self._deferred_mixer_cleanup = []
            current = self._haptic_mixer
        for _, mixer in entries:
            if mixer is None or mixer is current:
                continue
            try:
                mixer.clear()
            except Exception:
                pass

    def _has_deferred_cleanup(self):
        return bool(
            getattr(self, '_retired_audio_generations', None)
            or getattr(self, '_pending_waveform_cleanup', None)
            or getattr(self, '_deferred_mixer_cleanup', None))

    def _drain_deferred_generation_cleanup(self, timeout=0.0):
        """Drain deferred cleanup only when the process lock can be acquired."""
        if not self._has_deferred_cleanup():
            return True
        acquired = self._acquire_process_cleanup(timeout)
        if not acquired:
            return False
        try:
            self._clear_retired_generation_objects_locked()
            self._drain_pending_waveform_cleanup()
            self._clear_deferred_mixers_locked()
        finally:
            self._release_process_lock_once(True)
        return True

    def _publish_audio_generation(self, stage, lane, plan, uses_bt, out,
                                  haptic_bus=None, waveform_player=None,
                                  waveform_attached=False):
        acquired = self._acquire_process_cleanup()
        try:
            with self._audio_io_lock:
                self._audio_generation += 1
                token = self._audio_generation
                old_gen = getattr(self, '_audio_generation_state', None)
                self._audio_generation_state = _AudioGeneration(
                    token, output_stage=stage, cue_lane=lane,
                    sync_plan=plan, uses_bt_bridge=uses_bt,
                    haptic_bus=haptic_bus, waveform_player=waveform_player,
                    waveform_player_attached=waveform_attached)
                self._out = out
                self._haptic_bus = haptic_bus
                self._waveform_player = waveform_player
                self._haptic_bus_paused = False
                clock = self._sample_clock
                mixer = self._haptic_mixer
                if old_gen is not None:
                    self._enqueue_retired_generation_locked(old_gen)
            if acquired:
                self._clear_retired_generation_objects_locked()
                self._drain_pending_waveform_cleanup()
                self._clear_deferred_mixers_locked()
        finally:
            self._release_process_lock_once(acquired)
        return token, old_gen, clock, mixer

    def _invalidate_audio_generation(self, clear_objects=True):
        acquired = self._acquire_process_cleanup()
        try:
            with self._audio_io_lock:
                self._audio_generation += 1
                old_gen = getattr(self, '_audio_generation_state', None)
                if old_gen is not None:
                    old_gen.cue_wake = False
                self._audio_generation_state = _AudioGeneration(
                    self._audio_generation)
                self._waveform_player = None
                if clear_objects and old_gen is not None:
                    self._enqueue_retired_generation_locked(old_gen)
            if clear_objects:
                if acquired:
                    self._clear_retired_generation_objects_locked()
                    self._drain_pending_waveform_cleanup()
                    self._clear_deferred_mixers_locked()
                self._mark_compensation_inactive()
        finally:
            self._release_process_lock_once(acquired)
        return old_gen

    def _mark_compensation_inactive(self):
        with self._compensation_status_lock:
            status = dict(self._compensation_status)
        status['active'] = False
        status['profile_id'] = None
        status['delay_samples'] = 0
        status['errors'] = 0
        with self._compensation_status_lock:
            self._compensation_status = status

    def _current_cue_lane(self):
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            return gen.cue_lane, gen.sync_plan

    def _current_cue_lane_state(self):
        """Return ``(generation_token, lane, plan)`` atomically."""
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            return gen.token, gen.cue_lane, gen.sync_plan

    def _ensure_cue_lane_state(self):
        token, lane, plan = self._current_cue_lane_state()
        if lane is not None:
            return token, lane, plan
        if not self._config_bool('speaker_cue_enabled', False):
            raise self._speaker_sync_error('speaker_cue_disabled')
        if plan is None:
            plan, cfg = self._resolve_speaker_sync_plan(None)
        else:
            cfg = self._speaker_config()
        if plan is None:
            raise self._speaker_sync_error('speaker_cue_disabled')
        new_lane = self._new_cue_lane(plan, cfg)
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            if gen.cue_lane is not None:
                lane = gen.cue_lane
            else:
                gen.cue_lane = new_lane
                lane = new_lane
            if gen.sync_plan is None:
                gen.sync_plan = plan
            plan = gen.sync_plan
            token = gen.token
        return token, lane, plan

    def _ensure_cue_lane(self):
        _token, lane, plan = self._ensure_cue_lane_state()
        return lane, plan

    @staticmethod
    def _speaker_sync_error(code):
        try:
            from .speaker_sync import SpeakerSyncError
            return SpeakerSyncError(code)
        except Exception:
            return ValueError(code)

    def _speaker_delay_frames(self, plan):
        if plan is None:
            return 0
        if plan.sync_side != 'speaker':
            return 0
        try:
            frames = int(plan.speaker_delay_frames)
        except (TypeError, ValueError, OverflowError):
            return 0
        if frames <= 0:
            return 0
        try:
            from .speaker_sync import MAX_DELAY_FRAMES
            return min(frames, int(MAX_DELAY_FRAMES))
        except Exception:
            return min(frames, 9600)

    @staticmethod
    def _cue_lane_has_work(lane):
        """Read-only check for queued/playing cue work on *lane*."""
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
            if isinstance(status, dict):
                return bool(status.get('queued', 0)
                            or status.get('playing', 0))
        return False

    def _arm_cue_wake_locked(self, lane):
        """Arm BT cue wake after a cue was accepted on a non-FULL stream.

        Caller must hold ``_audio_io_lock``.  Arming only after enqueue means
        the audio thread can never observe wake without queued work and
        pause-clear the fresh cue.
        """
        gen = self._current_generation_locked()
        if gen.cue_lane is not lane or not gen.uses_bt_bridge:
            return False
        mode = self._normalize_bt_stream_mode(self._bt_stream_mode)
        if mode == 'FULL':
            return False
        gen.cue_wake = True
        return True

    def _resolve_cue_gate_locked(self, gen, lane, basic_playable,
                                 uses_bt_bridge, bt_mode='FULL'):
        """Resolve active/paused cue gating for one block.

        Caller must hold ``_audio_io_lock`` (via ``_write_audio``).  ``bt_mode``
        is the block-start stream-mode snapshot, so stage and cue decisions
        for one block can never disagree if control updates the mode mid-block.
        A cue newly enqueued while a BT bridge stream is IDLE/HAPTICS sets
        ``cue_wake``; that wake keeps the lane active until the stream enters
        FULL or the lane has no work left, while a FULL-active cue that never
        set wake still pauses/clears on FULL->HAPTICS/IDLE.
        """
        mode_now = bt_mode if uses_bt_bridge else 'FULL'
        wake = False
        if (lane is not None and uses_bt_bridge
                and mode_now != 'FULL'):
            has_work = self._cue_lane_has_work(lane)
            wake = bool(getattr(gen, 'cue_wake', False))
            if not (basic_playable and has_work):
                wake = False
        if not wake and gen is not None:
            gen.cue_wake = False
        playable = basic_playable and (mode_now == 'FULL' or wake)
        return ('active' if playable else 'paused'), wake

    def schedule_speaker_cue(self, left, right, *, start_sample=None,
                             gain=1.0):
        """Queue a speaker cue on the current audio generation (control thread)."""
        if not self._config_bool('speaker_cue_enabled', False):
            raise self._speaker_sync_error('speaker_cue_disabled')
        generation_token, lane, plan = self._ensure_cue_lane_state()
        delay_frames = self._speaker_delay_frames(plan)
        # Validation/copy/gain scaling stays outside both engine and lane
        # locks so large cues never block the audio thread.  SpeakerSyncError
        # propagates directly without holding _audio_io_lock.
        prepared = lane.prepare_enqueue(
            left, right, start_sample=start_sample, gain=gain,
            delay_frames=delay_frames)
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            if gen.token != generation_token or gen.cue_lane is not lane:
                raise self._speaker_sync_error(
                    'speaker_cue_stale_generation')
            mode = (self._normalize_bt_stream_mode(self._bt_stream_mode)
                    if gen.uses_bt_bridge else 'FULL')
            # A FULL-active cue that never woke the stream must not be
            # resurrected by a new cue scheduled after a FULL->HAPTICS/IDLE
            # switch but before the next block's pause-clear.  Only clear when
            # there is no active wake work already authorized on this window.
            if (gen.uses_bt_bridge and mode != 'FULL'
                    and not gen.cue_wake
                    and self._cue_lane_has_work(lane)):
                lane.clear_now()
            token = lane.enqueue_prepared(prepared)
            self._arm_cue_wake_locked(lane)
            return token

    def cancel_speaker_cue(self, token):
        """Cancel a queued/playing cue by token; False when disabled/unknown."""
        if not self._config_bool('speaker_cue_enabled', False):
            return False
        lane, _plan = self._current_cue_lane()
        if lane is None:
            return False
        return bool(lane.cancel(token))

    def clear_speaker_cues(self):
        """Immediately clear all speaker cues on the current generation."""
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            lane = gen.cue_lane
            if lane is not None:
                lane.clear_now()
            gen.cue_wake = False

    def speaker_cue_status(self):
        """Return the fixed 12-field speaker cue status snapshot."""
        lane, plan = self._current_cue_lane()
        if lane is not None:
            status = lane.status()
            return {key: status.get(key) for key in _SPEAKER_CUE_STATUS_FIELDS}
        cue_cfg = self._config_bool('speaker_cue_enabled', False)
        sync_cfg = self._config_bool('speaker_sync_enabled', False)
        if plan is None:
            if cue_cfg or sync_cfg:
                plan, cfg = self._resolve_speaker_sync_plan(None)
                if plan is not None:
                    self._speaker_sync_plan = plan
            else:
                cfg = {'cue_enabled': cue_cfg, 'sync_enabled': sync_cfg}
        else:
            cfg = self._speaker_config()
        if plan is not None:
            sync_target = plan.sync_target if sync_cfg else 'none'
            sync_side = plan.sync_side if sync_cfg else 'none'
            sync_noop = bool(plan.sync_noop_no_cue) if sync_cfg else False
            delay_clamped = bool(plan.delay_clamped) if sync_cfg else False
        else:
            sync_target = 'none'
            sync_side = 'none'
            sync_noop = False
            delay_clamped = False
        status = {
            'cue_enabled': bool(cfg['cue_enabled']),
            'sync_enabled': bool(cfg['sync_enabled']),
            'sync_target': sync_target,
            'sync_side': sync_side,
            'sync_noop_no_cue': sync_noop,
            'queued': 0,
            'playing': 0,
            'total_frames': 0,
            'cancelled_queued': 0,
            'cancelled_playing': 0,
            'late_cues': 0,
            'delay_clamped': delay_clamped,
        }
        return {key: status[key] for key in _SPEAKER_CUE_STATUS_FIELDS}

    @staticmethod
    def _normalize_bt_stream_mode(mode):
        """Map a bridge-reported mode to an internal uppercase mode or None."""
        if mode is None:
            return None
        try:
            text = str(mode)
        except Exception:
            return None
        normalized = text.strip().upper()
        return normalized if normalized in _AUDIO_MODES else None

    def _publish_bt_stream_mode_locked(self, mode):
        """Publish ``_bt_stream_mode`` while holding ``_audio_io_lock``.

        Entering FULL clears any pending BT cue wake on the current
        generation; other mode transitions leave wake state alone so a cue
        wake armed in IDLE/HAPTICS remains valid until FULL is observed or
        the lane drains.
        """
        self._bt_stream_mode = mode
        if mode == 'FULL':
            self._current_generation_locked().cue_wake = False

    def _refresh_bt_stream_mode(self):
        bridge = self._current_bridge()
        uses_bt = self._uses_bt_bridge_for(None)
        normalized = None
        observed = False
        if uses_bt and bridge is not None:
            try:
                observation = _observe_public_bridge(
                    bridge, include_metrics=True)
            except Exception:
                observation = None
            if isinstance(observation, dict):
                observed = True
                metrics = observation.get('metrics')
                mode = None
                if isinstance(metrics, dict):
                    mode = metrics.get('stream_mode')
                if mode is None:
                    mode = observation.get('stream_mode')
                normalized = self._normalize_bt_stream_mode(mode)
        try:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                gen.uses_bt_bridge = bool(uses_bt)
                if not uses_bt:
                    # Raw BT fallback / physical USB: never inherit bridge
                    # stream modes (especially IDLE) from configuration alone.
                    gen.cue_wake = False
                    self._bt_stream_mode = 'FULL'
                elif bridge is None:
                    if self._bt_stream_mode not in _AUDIO_MODES:
                        self._bt_stream_mode = 'IDLE'
                elif observed and normalized is not None:
                    self._bt_stream_mode = normalized
                    if normalized == 'FULL':
                        gen.cue_wake = False
        except Exception:
            pass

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
            with self._bridge_cond:
                return self._bridge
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

    def _control_arbiter_mode(self):
        config = self.config
        try:
            mode = config.sanitize(
                'control_arbiter_mode',
                config.get('control_arbiter_mode', 'off'))
        except Exception:
            mode = 'off'
        if mode not in ('off', 'observe', 'enforce'):
            mode = 'off'
        return mode

    def _current_control_coordinator(self):
        coordinator = getattr(self, '_usb_control_coordinator', None)
        if coordinator is not None:
            return coordinator
        bridge = self._current_bridge()
        if bridge is None:
            return None
        try:
            coordinator = getattr(bridge, 'control_coordinator', None)
        except Exception:
            coordinator = None
        return coordinator

    def _speaker_control_coordinator(self):
        return self._current_control_coordinator()

    def _record_usb_observed_app(self, fields, values, valid_flags):
        try:
            self._usb_observed_app = {
                'fields': sorted(fields),
                'values': dict(values),
                'valid_flags': dict(valid_flags),
            }
        except Exception:
            pass

    def _set_speaker_claim(self, coordinator, claim):
        if (coordinator is not None
                and coordinator is getattr(
                    self, '_usb_control_coordinator', None)):
            self._usb_control_claim = claim
        else:
            self._speaker_claim = claim

    def _clear_speaker_claim_refs(self):
        self._usb_control_claim = None
        self._speaker_claim = None
        self._speaker_claim_coordinator = None

    def control_status(self):
        """Return the fixed-schema current control ownership snapshot.

        Prefers the Engine-owned USB coordinator, then the Bridge backend
        coordinator, then the Bridge's own snapshot fallback.  With no
        active coordinator the fixed ``mode='off'`` defaults are returned.
        """
        coordinator = self._current_control_coordinator()
        if coordinator is not None:
            getter = getattr(coordinator, 'snapshot', None)
            if callable(getter):
                try:
                    snapshot = getter()
                    if isinstance(snapshot, dict):
                        return snapshot
                except Exception:
                    pass
            return _default_control_snapshot()
        bridge = self._current_bridge()
        if bridge is not None:
            for name in ('control_snapshot', 'control_status'):
                getter = getattr(bridge, name, None)
                if not callable(getter):
                    continue
                try:
                    snapshot = getter()
                except Exception:
                    snapshot = None
                if isinstance(snapshot, dict):
                    return snapshot
        return _default_control_snapshot()

    def control_snapshot(self):
        return self.control_status()

    # ---------- P2-09 control task scheduler integration ----------
    def _control_task_scheduler_matches(self, coordinator):
        scheduler = self._control_task_scheduler
        if scheduler is None or coordinator is None:
            return False
        scheduler_coordinator = getattr(scheduler, 'coordinator', _UNSET)
        token = self._control_task_scheduler_coordinator
        if token is coordinator or token is None:
            return (scheduler_coordinator is _UNSET
                    or scheduler_coordinator is coordinator)
        return False

    def _shutdown_control_task_scheduler_locked(self, errors=None):
        scheduler = self._control_task_scheduler
        self._control_task_scheduler = None
        self._control_task_scheduler_coordinator = None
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

    def _reconcile_control_task_scheduler_locked(
            self, *, create=False, coordinator=_UNSET):
        mode = self._control_arbiter_mode()
        if coordinator is _UNSET:
            coordinator = (self._current_control_coordinator()
                           if mode == 'enforce' else None)
        if mode != 'enforce' or coordinator is None:
            self._shutdown_control_task_scheduler_locked()
            return None
        scheduler = self._control_task_scheduler
        if scheduler is not None:
            if not self._control_task_scheduler_matches(coordinator):
                self._shutdown_control_task_scheduler_locked()
                scheduler = None
        if scheduler is None and create:
            try:
                clock = getattr(self._routing, 'clock', None)
                if not callable(clock):
                    clock = time.monotonic
                scheduler = control_tasks.ControlTaskScheduler(
                    coordinator, clock=clock)
            except Exception:
                return None
            self._control_task_scheduler = scheduler
            self._control_task_scheduler_coordinator = coordinator
        return scheduler

    @staticmethod
    def _control_task_start_result_dict(result):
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

    def control_task_start(self, spec):
        """Start a scheduled control task on the current coordinator."""
        task_id = None
        if isinstance(spec, control_tasks.ControlTaskSpec):
            task_id = spec.task_id
        with self._control_task_lock:
            mode = self._control_arbiter_mode()
            if mode != 'enforce':
                self._shutdown_control_task_scheduler_locked()
                return {
                    'ok': False,
                    'task_id': task_id,
                    'error': 'control_mode_not_enforce',
                    'message': f'control arbiter mode is {mode!r}',
                }
            scheduler = self._reconcile_control_task_scheduler_locked(
                create=True)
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
        return self._control_task_start_result_dict(result)

    def control_task_cancel(self, task_id):
        """Cancel a task; its claim is released on the next host tick."""
        with self._control_task_lock:
            scheduler = self._reconcile_control_task_scheduler_locked(
                create=False)
            if scheduler is None:
                return False
            try:
                cancel = getattr(scheduler, 'cancel', None)
                if not callable(cancel):
                    return False
                return bool(cancel(task_id))
            except Exception:
                return False

    def control_task_cancel_all(self):
        """Release all scheduler-owned claims in LIFO order (idempotent)."""
        with self._control_task_lock:
            scheduler = self._reconcile_control_task_scheduler_locked(
                create=False)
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
        with self._control_task_lock:
            mode = self._control_arbiter_mode()
            scheduler = self._reconcile_control_task_scheduler_locked(
                create=False)
            if scheduler is None:
                return _default_control_task_status(mode)
            try:
                snapshot = scheduler.snapshot()
            except Exception:
                return _default_control_task_status(mode)
            if not isinstance(snapshot, dict):
                return _default_control_task_status(mode)
            counters = {key: 0 for key in _CONTROL_TASK_COUNTER_KEYS}
            raw_counters = snapshot.get('counters')
            if isinstance(raw_counters, dict):
                for key in _CONTROL_TASK_COUNTER_KEYS:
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

    def _sync_haptic_bus(self, *, force=False):
        cfg = self._waveform_config()
        if not cfg['bus_enabled']:
            if not force:
                # Preserve the Wave3/startup sync contract: disabling the
                # bus detaches the active generation references without
                # touching resources that a retiring audio thread may still
                # be draining.  The subsequent generation publish/teardown
                # resets them once the old thread is retired.
                with self._audio_io_lock:
                    gen = self._current_generation_locked()
                    old_bus = gen.haptic_bus
                    old_player = gen.waveform_player
                    old_library = gen.waveform_library
                    if (old_bus is not None or old_player is not None
                            or old_library is not None):
                        self._pending_waveform_cleanup.append(
                            (old_bus, old_player, old_library))
                    gen.haptic_bus = None
                    gen.waveform_player = None
                    gen.waveform_player_attached = False
                    gen.waveform_library = None
                    gen.waveform_library_error = None
                    gen.waveform_library_message = None
                    gen.waveform_library_key = None
                    self._haptic_bus = None
                    self._waveform_player = None
                    self._haptic_bus_paused = False
                return
            old_bus = old_player = old_library = None
            acquired = self._acquire_process_cleanup(0.05)
            try:
                with self._audio_io_lock:
                    gen = self._current_generation_locked()
                    old_bus = gen.haptic_bus
                    old_player = gen.waveform_player
                    old_library = gen.waveform_library
                    gen.haptic_bus = None
                    gen.waveform_player = None
                    gen.waveform_player_attached = False
                    gen.waveform_library = None
                    gen.waveform_library_error = None
                    gen.waveform_library_message = None
                    gen.waveform_library_key = None
                    self._haptic_bus = None
                    self._waveform_player = None
                    self._haptic_bus_paused = False
            finally:
                self._release_process_lock_once(acquired)
            if acquired:
                self._release_waveform_resources(
                    old_bus, old_player, old_library)
                self._drain_pending_waveform_cleanup()
            else:
                with self._audio_io_lock:
                    self._pending_waveform_cleanup.append(
                        (old_bus, old_player, old_library))
            return

        with self._waveform_lock:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                gen_bus = gen.haptic_bus
                gen_player = gen.waveform_player
                gen_attached = gen.waveform_player_attached
                active_bus = getattr(self, '_haptic_bus', None)

            if force:
                new_bus, new_player, new_attached = (
                    self._build_waveform_generation_resources())
                old_bus = old_player = old_library = None
                acquired = self._acquire_process_cleanup(0.05)
                try:
                    with self._audio_io_lock:
                        gen = self._current_generation_locked()
                        old_bus = gen.haptic_bus
                        old_player = gen.waveform_player
                        old_library = gen.waveform_library
                        gen.haptic_bus = new_bus
                        gen.waveform_player = new_player
                        gen.waveform_player_attached = new_attached
                        gen.waveform_library = None
                        gen.waveform_library_error = None
                        gen.waveform_library_message = None
                        gen.waveform_library_key = None
                        self._haptic_bus = new_bus
                        self._waveform_player = new_player
                        self._haptic_bus_paused = False
                finally:
                    self._release_process_lock_once(acquired)
                if acquired:
                    self._release_waveform_resources(
                        old_bus, old_player, old_library)
                    self._drain_pending_waveform_cleanup()
                else:
                    with self._audio_io_lock:
                        self._pending_waveform_cleanup.append(
                            (old_bus, old_player, old_library))
                return

            if gen_bus is None:
                new_bus, new_player, new_attached = (
                    self._build_waveform_generation_resources())
                assigned = False
                with self._audio_io_lock:
                    gen = self._current_generation_locked()
                    if gen.haptic_bus is None:
                        gen.haptic_bus = new_bus
                        gen.waveform_player = new_player
                        gen.waveform_player_attached = new_attached
                        self._haptic_bus = new_bus
                        self._waveform_player = new_player
                        self._haptic_bus_paused = False
                        assigned = True
                if not assigned:
                    self._release_waveform_resources(new_bus, new_player)
                return

            with self._audio_io_lock:
                gen = self._current_generation_locked()
                if gen.haptic_bus is not None:
                    self._haptic_bus = gen.haptic_bus
                if gen.waveform_player is not None:
                    self._waveform_player = gen.waveform_player
                if gen.waveform_player_attached:
                    self._haptic_bus_paused = False

            if cfg['waveform_enabled']:
                if gen_player is None:
                    from .waveform_player import WaveformPlayer
                    max_voices = min(int(cfg['max_voices']), 8)
                    new_player = WaveformPlayer(
                        max_voices=max_voices, rate=48000)
                    assigned = False
                    with self._audio_io_lock:
                        gen = self._current_generation_locked()
                        bus = gen.haptic_bus
                        if bus is not None and gen.waveform_player is None:
                            if not self._bus_has_source(bus, new_player):
                                add_source = getattr(
                                    bus, 'add_source', None)
                                if callable(add_source):
                                    try:
                                        add_source(new_player)
                                    except Exception:
                                        pass
                            gen.waveform_player = new_player
                            gen.waveform_player_attached = (
                                self._bus_has_source(bus, new_player)
                                if bus is not None else False)
                            self._waveform_player = new_player
                            assigned = True
                    if not assigned:
                        reset = getattr(new_player, 'reset', None)
                        if callable(reset):
                            try:
                                reset()
                            except Exception:
                                pass
                elif not gen_attached and gen_bus is not None:
                    # Player exists on this generation but is not attached
                    # (idempotent repair path).
                    add_source = getattr(gen_bus, 'add_source', None)
                    if callable(add_source) and not self._bus_has_source(
                            gen_bus, gen_player):
                        try:
                            add_source(gen_player)
                        except Exception:
                            pass
                    with self._audio_io_lock:
                        gen = self._current_generation_locked()
                        if gen.waveform_player is gen_player:
                            gen.waveform_player_attached = (
                                self._bus_has_source(gen_bus, gen_player))
            else:
                if gen_player is not None:
                    old_player = None
                    with self._audio_io_lock:
                        gen = self._current_generation_locked()
                        if gen.waveform_player is not None:
                            old_player = gen.waveform_player
                            bus = gen.haptic_bus
                            if bus is not None:
                                remove_source = getattr(
                                    bus, 'remove_source', None)
                                if callable(remove_source):
                                    try:
                                        remove_source(old_player)
                                    except Exception:
                                        pass
                            gen.waveform_player = None
                            gen.waveform_player_attached = False
                            self._waveform_player = None
                    if old_player is not None:
                        reset = getattr(old_player, 'reset', None)
                        if callable(reset):
                            try:
                                reset()
                            except Exception:
                                pass
                elif gen_attached:
                    with self._audio_io_lock:
                        gen = self._current_generation_locked()
                        gen.waveform_player_attached = False

    # ---------- Wave4 waveform assets / player (control thread) --------
    def _ensure_waveform_library_locked(self, cfg, *, force=False):
        """Lazily construct/refresh the current generation asset library.

        Must be called with ``_waveform_lock`` held.  File I/O and NumPy
        decoding happen only here on the control thread; the audio thread
        only ever sees immutable assets via the player queue.
        """
        from .haptic_assets import AssetError, HapticAssetLibrary
        key = self._waveform_library_key(cfg)
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            lib = gen.waveform_library
            lib_key = gen.waveform_library_key
            lib_err = gen.waveform_library_error
            lib_msg = gen.waveform_library_message
        if not force and lib_key == key and (lib is not None or lib_err):
            return lib, lib_err, lib_msg
        old_lib = lib
        if old_lib is not None:
            try:
                old_lib.close()
            except Exception:
                pass
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            if gen.waveform_library is old_lib:
                gen.waveform_library = None
                gen.waveform_library_error = None
                gen.waveform_library_message = None
                gen.waveform_library_key = None
        new_lib = None
        err = None
        msg = None
        assets_dir = cfg['assets_dir']
        if not assets_dir:
            err = 'asset_dir_missing'
            msg = 'haptic_assets_dir is not configured'
        else:
            try:
                new_lib = HapticAssetLibrary(
                    assets_dir,
                    max_file_bytes=cfg['max_file_bytes'],
                    max_duration_s=cfg['max_duration_s'],
                    cache_bytes=cfg['cache_bytes'],
                    max_files=cfg['max_files'],
                    default_seed=cfg['seed'])
            except AssetError as exc:
                err = exc.code
                msg = exc.message
            except ValueError as exc:
                err = 'asset_dir_invalid'
                msg = str(exc) or err
            except Exception as exc:
                err = 'asset_io_error'
                msg = str(exc) or err
        with self._audio_io_lock:
            gen = self._current_generation_locked()
            old_now = gen.waveform_library
            gen.waveform_library = new_lib
            gen.waveform_library_error = err
            gen.waveform_library_message = msg if err else None
            gen.waveform_library_key = key
        if old_now is not None and old_now is not new_lib:
            try:
                old_now.close()
            except Exception:
                pass
        return new_lib, err, (msg if err else None)

    @staticmethod
    def _waveform_error_result(code, message='', *, play_id=None):
        code = str(code or 'waveform_error')
        return {
            'ok': False,
            'play_id': play_id,
            'error': code,
            'message': str(message or code),
        }

    def waveform_status(self):
        """Return the fixed-shape waveform/asset status snapshot."""
        cfg = self._waveform_config()
        enabled = bool(cfg['waveform_enabled'] and cfg['bus_enabled'])
        with self._waveform_lock:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                bus = gen.haptic_bus
                player = gen.waveform_player
                attached_flag = gen.waveform_player_attached
            player_attached = bool(
                player is not None and bus is not None
                and (attached_flag or self._bus_has_source(bus, player)))
            assets_ok = False
            asset_count = 0
            library_error = None
            if enabled:
                lib, lib_err, _lib_msg = (
                    self._ensure_waveform_library_locked(cfg))
                if lib is not None and lib_err is None:
                    try:
                        assets = lib.list_assets()
                        asset_count = len(assets)
                        assets_ok = True
                    except Exception:
                        library_error = 'asset_io_error'
                else:
                    library_error = str(lib_err or 'asset_dir_missing')
            player_status = _empty_waveform_player_status()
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

    def waveform_play(self, request_or_asset_id, **kwargs):
        """Resolve/decode an asset on the control thread and enqueue playback."""
        cfg = self._waveform_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return self._waveform_error_result(
                'asset_disabled', 'waveform playback is disabled')
        try:
            from .haptic_assets import AssetError
            from .waveform_player import WaveformError, WaveformRequest
        except Exception as exc:
            return self._waveform_error_result('asset_disabled', str(exc))
        try:
            if isinstance(request_or_asset_id, WaveformRequest):
                if kwargs:
                    return self._waveform_error_result(
                        'waveform_invalid_request',
                        'keyword arguments are not accepted with WaveformRequest')
                request = request_or_asset_id
            else:
                allowed = (
                    'variant', 'loop', 'loop_start_frame', 'loop_end_frame',
                    'intensity', 'pan', 'priority', 'fade_in_ms',
                    'fade_out_ms', 'seed')
                unexpected = [key for key in kwargs if key not in allowed]
                if unexpected:
                    return self._waveform_error_result(
                        'waveform_invalid_request',
                        f'unexpected keyword argument(s): {unexpected}')
                request = WaveformRequest(
                    asset_id=request_or_asset_id, **kwargs)
        except WaveformError as exc:
            return self._waveform_error_result(exc.code, exc.message)
        except (TypeError, ValueError) as exc:
            return self._waveform_error_result(
                'waveform_invalid_request', str(exc))

        with self._waveform_lock:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                player = gen.waveform_player
                bus = gen.haptic_bus
                attached = gen.waveform_player_attached
            if player is None or bus is None:
                return self._waveform_error_result(
                    'asset_disabled', 'waveform player is not available')
            if not (attached or self._bus_has_source(bus, player)):
                return self._waveform_error_result(
                    'asset_disabled', 'waveform player is not attached')
            lib, lib_err, lib_msg = (
                self._ensure_waveform_library_locked(cfg))
            if lib is None or lib_err is not None:
                return self._waveform_error_result(
                    lib_err or 'asset_dir_missing',
                    lib_msg or lib_err or 'asset directory unavailable')
            try:
                asset = lib.resolve(
                    request.asset_id, variant=request.variant,
                    seed=request.seed)
            except AssetError as exc:
                return self._waveform_error_result(exc.code, exc.message)
            except Exception as exc:
                return self._waveform_error_result(
                    'asset_decode_failed', str(exc))
            with self._audio_io_lock:
                gen_now = self._current_generation_locked()
                player_now = gen_now.waveform_player
                bus_now = gen_now.haptic_bus
                attached_now = gen_now.waveform_player_attached
            if player_now is None or bus_now is None:
                return self._waveform_error_result(
                    'asset_disabled', 'waveform player is not available')
            if not (attached_now or self._bus_has_source(bus_now, player_now)):
                return self._waveform_error_result(
                    'asset_disabled', 'waveform player is not attached')
            try:
                play_id = player_now.enqueue_start(asset, request)
            except WaveformError as exc:
                return self._waveform_error_result(exc.code, exc.message)
            except Exception as exc:
                return self._waveform_error_result(
                    'waveform_invalid_request', str(exc))
            return {
                'ok': True,
                'play_id': int(play_id),
                'error': None,
                'message': '',
            }

    def waveform_stop(self, play_id):
        """Enqueue stop for one play_id owned by the current generation."""
        cfg = self._waveform_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return self._waveform_error_result(
                'asset_disabled', 'waveform playback is disabled')
        try:
            from .waveform_player import WaveformError
        except Exception as exc:
            return self._waveform_error_result('asset_disabled', str(exc))
        with self._waveform_lock:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                player = gen.waveform_player
                bus = gen.haptic_bus
                attached = gen.waveform_player_attached
            if player is None or bus is None or not (
                    attached or self._bus_has_source(bus, player)):
                return self._waveform_error_result(
                    'asset_disabled', 'waveform player is not available')
            try:
                player.enqueue_stop(play_id)
            except WaveformError as exc:
                return self._waveform_error_result(exc.code, exc.message)
            except Exception as exc:
                return self._waveform_error_result(
                    'waveform_invalid_request', str(exc))
            return {
                'ok': True,
                'play_id': play_id,
                'error': None,
                'message': '',
            }

    def waveform_stop_all(self):
        """Enqueue stop-all on the current generation's waveform player."""
        cfg = self._waveform_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return self._waveform_error_result(
                'asset_disabled', 'waveform playback is disabled')
        try:
            from .waveform_player import WaveformError
        except Exception as exc:
            return self._waveform_error_result('asset_disabled', str(exc))
        with self._waveform_lock:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                player = gen.waveform_player
                bus = gen.haptic_bus
                attached = gen.waveform_player_attached
            if player is None or bus is None or not (
                    attached or self._bus_has_source(bus, player)):
                return self._waveform_error_result(
                    'asset_disabled', 'waveform player is not available')
            try:
                player.enqueue_stop_all()
            except WaveformError as exc:
                return self._waveform_error_result(exc.code, exc.message)
            except Exception as exc:
                return self._waveform_error_result(
                    'waveform_invalid_request', str(exc))
            return {
                'ok': True,
                'play_id': None,
                'error': None,
                'message': '',
            }

    def waveform_reload_assets(self):
        """Re-read and validate the asset manifest/library."""
        cfg = self._waveform_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return {'ok': False, 'error': 'asset_disabled', 'asset_count': 0}
        with self._waveform_lock:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                player = gen.waveform_player
                bus = gen.haptic_bus
            if player is None or bus is None:
                return {
                    'ok': False, 'error': 'asset_disabled', 'asset_count': 0}
            key = self._waveform_library_key(cfg)
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                lib = gen.waveform_library
                lib_key = gen.waveform_library_key
            if lib is not None and lib_key == key:
                try:
                    lib.refresh()
                except Exception as exc:
                    code = (getattr(exc, 'code', None)
                            or 'asset_manifest_invalid')
                    msg = (getattr(exc, 'message', None)
                           or str(exc) or code)
                    with self._audio_io_lock:
                        gen = self._current_generation_locked()
                        if gen.waveform_library is lib:
                            gen.waveform_library_error = str(code)
                            gen.waveform_library_message = str(msg)
                    return {
                        'ok': False,
                        'error': str(code),
                        'asset_count': 0,
                    }
                with self._audio_io_lock:
                    gen = self._current_generation_locked()
                    if gen.waveform_library is lib:
                        gen.waveform_library_error = None
                        gen.waveform_library_message = None
                        gen.waveform_library_key = key
                try:
                    count = len(lib.list_assets())
                except Exception:
                    return {
                        'ok': False,
                        'error': 'asset_io_error',
                        'asset_count': 0,
                    }
                return {'ok': True, 'error': None, 'asset_count': count}
            lib, err, _msg = self._ensure_waveform_library_locked(
                cfg, force=True)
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

    def waveform_list_assets(self):
        """List manifest asset descriptions without reading/decoding WAVs."""
        cfg = self._waveform_config()
        if not (cfg['waveform_enabled'] and cfg['bus_enabled']):
            return {
                'ok': False, 'assets': [], 'error': 'asset_disabled'}
        with self._waveform_lock:
            with self._audio_io_lock:
                gen = self._current_generation_locked()
                player = gen.waveform_player
                bus = gen.haptic_bus
            if player is None or bus is None:
                return {
                    'ok': False, 'assets': [], 'error': 'asset_disabled'}
            lib, err, _msg = self._ensure_waveform_library_locked(cfg)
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
        """Best-effort warm-up of the event synth outside the audio thread."""
        try:
            from . import event_synth
            return bool(event_synth.prewarm())
        except Exception:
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
            mixer = HapticMixer(inbox, clock=self._sample_clock,
                                scheduler_enabled=scheduler_enabled,
                                telemetry=self._telemetry)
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
                    entries = getattr(self, '_deferred_mixer_cleanup', None)
                    if entries:
                        self._deferred_mixer_cleanup = [
                            (entry_token, entry_mixer)
                            for (entry_token, entry_mixer) in entries
                            if entry_mixer is not mixer]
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

        def bridge_ref():
            with self._bridge_cond:
                return self._bridge

        def bridge_observe(include_metrics=True):
            bridge = bridge_ref()
            if bridge is None:
                return None
            return _observe_public_bridge(
                bridge, include_metrics=include_metrics)

        def bridge_mic_status():
            bridge = bridge_ref()
            if bridge is None:
                return None
            getter = getattr(bridge, 'mic_status', None)
            if not callable(getter):
                return None
            return getter()

        def bridge_running():
            bridge = bridge_ref()
            if bridge is None:
                return False
            observation = _observe_public_bridge(
                bridge, include_metrics=False)
            if isinstance(observation, dict):
                return bool(observation.get('running', False))
            return False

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
        with self._bridge_cond:
            has_bridge = self._bridge is not None
        if has_bridge:
            self._stop_bridge_locked()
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
                self._sync_haptic_bus(force=True)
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
        if not err:
            return
        err = str(err).strip()
        if not err:
            return
        current = self.status.get('bridge_error')
        if not current:
            self.status['bridge_error'] = err
        elif err not in current:
            self.status['bridge_error'] = f'{current}; {err}'

    def _capture_bridge_diagnostics(self, bridge):
        if bridge is None:
            return
        self.status['bridge_driver_state'] = getattr(
            bridge, 'driver_state', None)
        self.status['bridge_driver_error'] = getattr(
            bridge, 'driver_error', None)
        cleanup = getattr(bridge, 'cleanup_errors', None)
        try:
            self.status['bridge_cleanup_errors'] = [
                str(msg) for msg in (cleanup or [])]
        except Exception:
            self.status['bridge_cleanup_errors'] = []

    def _bridge_cleanup_needs_retry(self, bridge):
        if bridge is None:
            return False
        if getattr(bridge, 'driver_state', None) == 'restore_failed':
            return True
        if getattr(bridge, 'driver_error', None):
            return True
        if getattr(bridge, 'detach_error', None):
            return True
        if getattr(bridge, 'hidden_modes', None):
            return True
        if getattr(bridge, '_attached', False):
            return True
        if getattr(bridge, 'attached_port', None) is not None:
            return True
        return False

    def _retain_bridge_for_cleanup_locked(self, bridge):
        if bridge is None:
            return
        self._capture_bridge_diagnostics(bridge)
        self._merge_bridge_error(getattr(bridge, 'error', None))
        self._merge_bridge_error(getattr(bridge, 'detach_error', None))
        self._merge_bridge_error(getattr(bridge, 'driver_error', None))
        try:
            for msg in (getattr(bridge, 'cleanup_errors', None) or []):
                self._merge_bridge_error(msg)
        except Exception:
            pass
        if self._bridge_cleanup_needs_retry(bridge):
            if self._bridge_cleanup_retry is not bridge:
                self._bridge_cleanup_retry = bridge
                self._bridge_cleanup_retry_at = time.monotonic() + 5.0
                self._bridge_cleanup_retry_delay = 5.0
        elif self._bridge_cleanup_retry is bridge:
            self._bridge_cleanup_retry = None
            self._bridge_cleanup_retry_at = 0.0
            self._bridge_cleanup_retry_delay = 5.0

    def _acquire_bridge_lease(self, *, wait, require_running):
        with self._bridge_cond:
            if wait:
                while self._bridge_busy:
                    self._bridge_cond.wait()
            elif self._bridge_busy:
                return False
            if require_running and not self.running.is_set():
                return False
            self._bridge_busy = True
            return True

    def _release_bridge_lease(self):
        with self._bridge_cond:
            self._bridge_busy = False
            self._bridge_cond.notify_all()

    def _retry_bridge_cleanup_owned(self):
        with self._bridge_cond:
            b = self._bridge_cleanup_retry
            if b is None:
                return
            now = time.monotonic()
            if now < self._bridge_cleanup_retry_at:
                return
        stop_err = None
        try:
            b.stop()
        except Exception as exc:
            stop_err = f'{type(exc).__name__}: {exc}'
        with self._bridge_cond:
            if stop_err:
                self._merge_bridge_error(stop_err)
            self._retain_bridge_for_cleanup_locked(b)
            if self._bridge_cleanup_retry is b:
                delay = min(60.0, max(
                    5.0, self._bridge_cleanup_retry_delay * 2.0))
                self._bridge_cleanup_retry_delay = delay
                self._bridge_cleanup_retry_at = time.monotonic() + delay

    def _retry_bridge_cleanup_locked(self):
        if not self._acquire_bridge_lease(
                wait=True, require_running=False):
            return
        try:
            self._retry_bridge_cleanup_owned()
        finally:
            self._release_bridge_lease()

    def _stop_bridge_owned(self, b):
        stop_err = None
        if b is not None:
            try:
                b.stop()
            except Exception as exc:
                stop_err = f'{type(exc).__name__}: {exc}'
        with self._bridge_cond:
            if stop_err:
                self._merge_bridge_error(stop_err)
            if b is not None:
                if self._bridge is b:
                    self._bridge = None
                    if not self._has_bt_bridge_for_mode():
                        with self._audio_io_lock:
                            self._publish_bt_stream_mode_locked('FULL')
                self._retain_bridge_for_cleanup_locked(b)
            self.status['bridge'] = 'off'

    def _stop_bridge_locked(self):
        if not self._acquire_bridge_lease(
                wait=True, require_running=False):
            return
        try:
            with self._bridge_cond:
                b = self._bridge
            self._stop_bridge_owned(b)
        finally:
            self._release_bridge_lease()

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
        self._stop_bridge_locked()
        bridge_thread = getattr(self, '_bridge_thread', None)
        self._join_thread(bridge_thread, 2.0)
        if (getattr(self, '_bridge_thread', None) is bridge_thread
                and not _thread_alive(bridge_thread)):
            self._bridge_thread = None
        with self._bridge_cond:
            has_bridge = self._bridge is not None
        if has_bridge:
            self._stop_bridge_locked()
        with self._bridge_cond:
            self._bridge_cleanup_retry_at = 0.0
        try:
            self._retry_bridge_cleanup_locked()
        except Exception as exc:
            self._merge_bridge_error(f'{type(exc).__name__}: {exc}')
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
        with self._bridge_cond:
            b = self._bridge
            return bool(b is not None and getattr(b, 'running', False))

    def _mic_controls(self):
        return (
            bool(self.config.get('mic_denoise')),
            _finite_float(self.config.get('mic_denoise_strength'), 0.3),
            _finite_float(self.config.get('mic_gate_threshold_db'), -55.0),
            bool(self.config.get('mic_rnnoise')),
        )

    def _bridge_step(self, generation=None):
        from .bridge import Bridge
        if generation is not None and generation != self._generation:
            return
        if not self._acquire_bridge_lease(
                wait=False, require_running=True):
            return
        try:
            if generation is not None and generation != self._generation:
                return
            self._bridge_step_owned(Bridge)
        finally:
            self._release_bridge_lease()

    def _bridge_step_owned(self, Bridge):
        # Run pending cleanup retries outside the state lock.
        self._retry_bridge_cleanup_owned()
        if not self.running.is_set():
            return
        want = self._bridge_auto_on()
        usb_phys = any(d.bus == 'usb' and not d.virtual
                       for d in enumerate_devices())
        with self._bridge_cond:
            b = self._bridge
        observation = {}
        if b is not None:
            try:
                observed = _observe_public_bridge(
                    b, include_metrics=False)
                if isinstance(observed, dict):
                    observation = observed
            except Exception:
                observation = {}
        bridge_running = bool(observation.get('running', False))
        if bridge_running:
            if not want or usb_phys:
                self._stop_bridge_owned(b)
                with self._bridge_cond:
                    self.status['bridge'] = 'usb' if usb_phys else 'off'
            else:
                try:
                    self._refresh_virtual_capabilities()
                except Exception:
                    pass
            return
        if b is not None:
            err = observation.get('error', None)
            stop_err = None
            try:
                b.stop()
            except Exception as exc:
                stop_err = f'{type(exc).__name__}: {exc}'
            after_err = None
            try:
                after_observation = _observe_public_bridge(
                    b, include_metrics=False)
                if isinstance(after_observation, dict):
                    after_err = after_observation.get('error', None)
            except Exception:
                after_err = getattr(b, 'error', None)
            with self._bridge_cond:
                if stop_err:
                    self._merge_bridge_error(stop_err)
                self._retain_bridge_for_cleanup_locked(b)
                if self._bridge is b:
                    self._bridge = None
                if want and not usb_phys:
                    self.status['bridge'] = 'error'
                    self._merge_bridge_error(after_err or err)
                    self._bridge_retry_at = 0.0
        if not self.running.is_set():
            return
        with self._bridge_cond:
            eligible = (
                want and not usb_phys
                and self._bridge is None
                and self._bridge_cleanup_retry is None
                and time.monotonic() >= self._bridge_retry_at)
        if eligible:
            bt = find_device('bt')
            if bt is not None and not self.running.is_set():
                return
            if bt is not None:
                bridge_kwargs = {
                    'backend_options': self._bridge_backend_options,
                    'control_arbiter_mode': self._control_arbiter_mode(),
                }
                if self._identity_store is not None:
                    bridge_kwargs['identity_store'] = self._identity_store
                while True:
                    try:
                        b = Bridge(**bridge_kwargs)
                        break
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
                            b = Bridge()
                            break
                        raise
                b.debug_state = self._debug
                if hasattr(b, 'set_mic_controls'):
                    b.set_mic_controls(*self._mic_controls())
                with self._bridge_cond:
                    if (not self.running.is_set()
                            or self._bridge is not None
                            or self._bridge_cleanup_retry is not None
                            or time.monotonic() < self._bridge_retry_at):
                        return
                    self._bridge = b
                    with self._audio_io_lock:
                        self._publish_bt_stream_mode_locked('IDLE')
                started = b.start()
                if started and self.running.is_set():
                    with self._bridge_cond:
                        self.status['bridge'] = 'running'
                        self.status['bridge_error'] = None
                        self._capture_bridge_diagnostics(b)
                    try:
                        self._refresh_virtual_capabilities()
                    except Exception:
                        pass
                    return
                if started:
                    # stop() cleared running while start() was in flight;
                    # tear the just-started bridge down before returning.
                    stop_err = None
                    try:
                        b.stop()
                    except Exception as exc:
                        stop_err = f'{type(exc).__name__}: {exc}'
                    # Read public bridge state outside _bridge_cond so an
                    # observe()/error property can never block or re-enter
                    # the state lock.
                    err = _bridge_public_error(b)
                    with self._bridge_cond:
                        if stop_err:
                            self._merge_bridge_error(stop_err)
                        if self._bridge is b:
                            self._bridge = None
                        self._merge_bridge_error(err)
                        self._retain_bridge_for_cleanup_locked(b)
                        self.status['bridge'] = 'off'
                    return
                err = _bridge_public_error(b)
                stop_err = None
                try:
                    b.stop()
                except Exception as exc:
                    stop_err = f'{type(exc).__name__}: {exc}'
                after_err = _bridge_public_error(b)
                with self._bridge_cond:
                    if self._bridge is b:
                        self._bridge = None
                    self._retain_bridge_for_cleanup_locked(b)
                    self.status['bridge'] = 'error'
                    self.status['bridge_error'] = None
                    self._merge_bridge_error(after_err or err)
                    self._merge_bridge_error(stop_err)
                    self._bridge_retry_at = time.monotonic() + 5.0
            return
        if not want or usb_phys:
            with self._bridge_cond:
                self.status['bridge'] = 'usb' if usb_phys else 'off'

    def _bridge_loop(self, generation=None):
        if generation is None:
            generation = self._generation
        while (self.running.is_set()
               and generation == self._generation):
            try:
                self._bridge_step(generation)
            except Exception as exc:
                if generation != self._generation:
                    break
                self._merge_bridge_error(f'{type(exc).__name__}: {exc}')
            time.sleep(1.0)

    def _pick_device(self, timeout):
        want = self.config.get('connection')
        deadline = time.monotonic() + timeout
        while self.running.is_set() and time.monotonic() < deadline:
            devs = enumerate_devices()
            with self._bridge_lock:
                # While a bridge operation (blocking start/stop/cleanup) is
                # in flight the bridge may be temporarily unset; treat that as
                # present so the run loop never races it on the raw BT hidraw.
                bridge_present = (self._bridge is not None
                                  or self._bridge_busy)
                bridge_running = self._bridge_running()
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
        if not self._bridge_running():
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
            mode = self._control_arbiter_mode()
            with self._control_task_lock:
                self._shutdown_control_task_scheduler_locked()
            self._usb_control_coordinator = None
            self._usb_control_claim = None
            self._speaker_claim = None
            self._speaker_claim_coordinator = None
            self._usb_observed_app = {}
            self.status['control_error'] = None
            if (mode == 'enforce'
                    and not bool(getattr(dev, 'virtual', False))):
                try:
                    self._usb_control_coordinator = (
                        control_sink.ControlCoordinator(
                            control_sink.HidrawControlSink(link),
                            mode='enforce'))
                except Exception:
                    self._usb_control_coordinator = None
            if mode == 'observe':
                self.link = ObservedLink(link, self)
            else:
                self.link = link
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
            self._speaker_sig = None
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
        self._sync_haptic_bus(force=False)
        self._retire_audio_thread()
        built_stage = None
        built_lane = None
        built_bus = None
        built_player = None
        built_attached = False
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
            built_stage, built_lane, plan, uses_bt, built_bus, built_player, \
                built_attached = self._build_generation_resources(dev)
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
                    built_bus, built_player, built_attached))
            published = True
            with self._audio_io_lock:
                self._publish_bt_stream_mode_locked(
                    'IDLE' if uses_bt else 'FULL')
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
            self._monitor_retry_at = 0.0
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
            self._try_open_monitor(force=True)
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
                if built_bus is not None or built_player is not None:
                    self._release_waveform_resources(
                        built_bus, built_player)
            self.status['error'] = f'audio: {exc}'
            self.status['audio'] = False
            self.status['haptics'] = False
            self.status['monitor'] = False
            self.status['monitor_error'] = None
            self.status['audio_backend'] = None
            self._swap_tap(None)
            self._backend = None
            self._drop_audio_output()
            self._audio_retry_at = time.monotonic() + 1.0
            return False

    def _try_open_monitor(self, force=False):
        backend = getattr(self, '_backend', None)
        if backend is None:
            self.status['monitor'] = False
            self.status['monitor_error'] = '音频后端未就绪'
            return False
        now = time.monotonic()
        if not force and now < getattr(self, '_monitor_retry_at', 0.0):
            return False
        tuning = self._audio_tuning()
        policy = tuning.capture_policy
        has_policy = (
            callable(getattr(backend, 'monitor_policy_capability', None))
            and callable(getattr(backend, 'open_monitor_policy', None)))
        if policy == 'legacy' or not has_policy:
            cap = backend.capability('monitor')
            if not cap.ok:
                self._swap_tap(None)
                self._default_sink = ''
                self._tap_channels = 2
                self.status['monitor'] = False
                self.status['monitor_error'] = cap.reason or '系统音频监听不可用'
                self._monitor_retry_at = now + 5.0
                return False
            try:
                tap = backend.open_monitor(self._sink)
            except Exception as exc:
                stale_tap = None
                with self._audio_io_lock:
                    with self._tap_lock:
                        current = self._tap
                        alive = (current is not None
                                 and bool(getattr(current, 'active', True)))
                        if not alive:
                            self._tap = None
                            stale_tap = current
                if stale_tap is not None:
                    try:
                        stale_tap.close()
                    except Exception:
                        pass
                if not alive:
                    self._default_sink = ''
                    self._tap_channels = 2
                    self.status['monitor'] = False
                self.status['monitor_error'] = str(exc)
                self._monitor_retry_at = now + 3.0
                return False
            default = self._routing.current_default(
                BackendSinkCommands(backend))
            setter = getattr(tap, 'set_telemetry', None)
            if callable(setter):
                try:
                    setter(self._telemetry)
                except Exception:
                    pass
            self._swap_tap(tap)
            self._default_sink = default
            self._tap_channels = int(getattr(tap, 'channels', 2))
            self.status['monitor'] = True
            self.status['monitor_error'] = None
            self._monitor_retry_at = 0.0
            if str(self.status.get('error', '')).startswith('tap:'):
                self.status['error'] = None
            return True
        cap = backend.monitor_policy_capability(policy)
        if not cap.ok:
            self._swap_tap(None)
            self._default_sink = ''
            self._monitor_target = ''
            self._tap_channels = 2
            self.status['monitor'] = False
            self.status['monitor_error'] = cap.reason or '系统音频监听不可用'
            self._monitor_retry_at = now + 5.0
            return False
        routing_default = ''
        if policy in ('pulse', 'auto'):
            try:
                routing_default = self._observe_default_snapshot(
                    backend, wait=True).default_sink
            except Exception:
                routing_default = ''
        try:
            tap = backend.open_monitor_policy(
                self._sink, policy=policy, tuning=tuning,
                default_sink=routing_default)
        except Exception as exc:
            stale_tap = None
            with self._audio_io_lock:
                with self._tap_lock:
                    current = self._tap
                    alive = (current is not None
                             and bool(getattr(current, 'active', True)))
                    if not alive:
                        self._tap = None
                        stale_tap = current
            if stale_tap is not None:
                try:
                    stale_tap.close()
                except Exception:
                    pass
            if not alive:
                self._default_sink = ''
                self._monitor_target = ''
                self._tap_channels = 2
                self.status['monitor'] = False
            self.status['monitor_error'] = str(exc)
            self._monitor_retry_at = now + 3.0
            return False
        setter = getattr(tap, 'set_telemetry', None)
        if callable(setter):
            try:
                setter(self._telemetry)
            except Exception:
                pass
        self._swap_tap(tap)
        self._capture_mode = getattr(tap, 'capture_mode', 'legacy')
        self._monitor_target = getattr(tap, 'target', '') or ''
        self._default_sink = self._monitor_target
        self._tap_channels = int(tap.channels)
        self.status['monitor'] = True
        self.status['monitor_error'] = None
        self._monitor_retry_at = 0.0
        if str(self.status.get('error', '')).startswith('tap:'):
            self.status['error'] = None
        return True

    def _swap_tap(self, tap):
        with self._audio_io_lock:
            with self._tap_lock:
                old = self._tap
                self._tap = tap
        if old is not None and old is not tap:
            try:
                old.close()
            except Exception:
                pass

    def _refresh_tap_if_needed(self):
        backend = getattr(self, '_backend', None)
        if backend is None or self._out is None:
            return
        audio_thread = getattr(self, '_audio_thread', None)
        if audio_thread is not None and not _thread_alive(audio_thread):
            return
        tuning = self._audio_tuning()
        policy = tuning.capture_policy
        has_policy = (
            callable(getattr(backend, 'monitor_policy_capability', None))
            and callable(getattr(backend, 'open_monitor_policy', None)))
        if policy == 'legacy' or not has_policy:
            snapshot = self._observe_default_snapshot(
                backend=backend, wait=False)
            if not snapshot.fresh:
                return
            default = snapshot.default_sink
            cap = backend.capability('monitor')
            if not cap.ok:
                if self.status.get('monitor') or self._tap is not None:
                    self._try_open_monitor(force=True)
                return
            with self._tap_lock:
                tap = self._tap
            tap_alive = (tap is not None
                         and bool(getattr(tap, 'active', True)))
            try:
                from . import audio as audio_mod
                plan = audio_mod.resolve_monitor_plan(
                    self._sink, default, backend.sink_channels)
                want_channels = plan.channels
            except Exception:
                want_channels = 0
            if (tap_alive and default == self._default_sink
                    and want_channels == self._tap_channels):
                return
            if tap is not None and not tap_alive:
                stale_tap = None
                with self._audio_io_lock:
                    with self._tap_lock:
                        if self._tap is tap:
                            self._tap = None
                            stale_tap = tap
                if stale_tap is not None:
                    try:
                        stale_tap.close()
                    except Exception:
                        pass
                self.status['monitor'] = False
            self._try_open_monitor()
            return
        from . import audio as audio_mod
        mode = getattr(self, '_capture_mode', '') or ''
        if mode not in ('pulse', 'pipewire'):
            if policy in ('pulse', 'pipewire'):
                mode = policy
            else:
                self._try_open_monitor()
                return
        if mode == 'pulse':
            routing_default = ''
            try:
                routing_default = self._observe_default_snapshot(
                    backend=backend, wait=False).default_sink
            except Exception:
                routing_default = ''
            target = audio_capture.resolve_monitor_target(
                'pulse', tuning, engine_sink=self._sink,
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
                'pipewire', tuning, engine_sink=self._sink,
                pw_default=pw_default)
            try:
                plan = audio_capture.monitor_plan_for_mode(
                    'pipewire', target)
                want_channels = plan.channels
            except Exception:
                want_channels = None
        with self._tap_lock:
            tap = self._tap
        tap_alive = (tap is not None
                     and bool(getattr(tap, 'active', True)))
        if (tap_alive
                and target == getattr(self, '_monitor_target', '')
                and want_channels == self._tap_channels):
            return
        if tap is not None and not tap_alive:
            stale_tap = None
            with self._audio_io_lock:
                with self._tap_lock:
                    if self._tap is tap:
                        self._tap = None
                        stale_tap = tap
            if stale_tap is not None:
                try:
                    stale_tap.close()
                except Exception:
                    pass
            self.status['monitor'] = False
        self._try_open_monitor()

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
        acquired = self._acquire_process_cleanup(0.05)
        tap = out = None
        old_bus = None
        try:
            with self._audio_io_lock:
                self._audio_generation += 1
                old_gen = getattr(self, '_audio_generation_state', None)
                old_bus = getattr(old_gen, 'haptic_bus', None)
                self._audio_generation_state = _AudioGeneration(
                    self._audio_generation)
                self._waveform_player = None
                with self._tap_lock:
                    tap, self._tap = self._tap, None
                out, self._out = self._out, None
                if old_gen is not None:
                    self._enqueue_retired_generation_locked(old_gen)
                old_mixer = getattr(self, '_haptic_mixer', None)
                if old_mixer is not None and not acquired:
                    # Timeout path: an in-flight block may still hold the
                    # shared mixer.  Register the deferred clear inside this
                    # _audio_io_lock critical section, bound to the now
                    # retired generation; the process-lock-guarded drain only
                    # clears it once it is no longer the current (shared)
                    # mixer and no block can still use it.
                    self._enqueue_deferred_mixer_locked(old_mixer)
            if acquired:
                self._clear_retired_generation_objects_locked()
                self._drain_pending_waveform_cleanup()
                self._clear_deferred_mixers_locked()
                if old_mixer is not None:
                    # Process lock held: no audio block is in flight, so the
                    # retired mixer can no longer be reached by any block.
                    try:
                        old_mixer.clear()
                    except Exception:
                        pass
            self._mark_compensation_inactive()
            old_gen = None
        finally:
            self._release_process_lock_once(acquired)
        if self._has_bt_bridge_for_mode():
            with self._audio_io_lock:
                self._publish_bt_stream_mode_locked('IDLE')
        else:
            with self._audio_io_lock:
                self._publish_bt_stream_mode_locked('FULL')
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
        self._default_sink = ''
        self._capture_mode = ''
        self._monitor_target = ''
        self._tap_channels = 2
        bus = getattr(self, '_haptic_bus', None)
        if bus is not None and bus is not old_bus:
            if acquired:
                try:
                    bus.reset(clear_sources=True)
                except Exception:
                    pass
            else:
                with self._audio_io_lock:
                    self._pending_waveform_cleanup.append(
                        (bus, None, None))
        self._haptic_bus_paused = False
        self.status['audio'] = False
        self.status['haptics'] = False
        self.status['monitor'] = False
        self.status['monitor_error'] = None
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
        with self._bridge_cond:
            bridge = self._bridge
        if bridge is None:
            self._set_mic_inactive(None)
            return
        try:
            observation = _observe_public_bridge(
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
            mic_getter = _public_attr(bridge, 'mic_status', None)
            if not callable(mic_getter):
                # Legacy test doubles without observe() may expose the status
                # method only through their public backend attribute.  Real
                # Bridge instances always provide mic_status() directly.
                if not callable(_public_attr(bridge, 'observe', None)):
                    backend = _public_attr(bridge, 'backend', None)
                    mic_getter = _public_attr(backend, 'mic_status', None)
            if not callable(mic_getter):
                raise AttributeError('mic_status unavailable')
            mic_status = mic_getter()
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
        with self._bridge_cond:
            bridge = self._bridge
        bridge_running = False
        if bridge is not None:
            try:
                observation = _observe_public_bridge(
                    bridge, include_metrics=False)
                if isinstance(observation, dict):
                    bridge_running = bool(observation.get('running', False))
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
                token = int(self._audio_generation)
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
            bad_tap = None
            bad_tap_exc = None
            with self._audio_io_lock:
                if stop_event is not None and stop_event.is_set():
                    return
                tap = self._tap
                if tap is not None:
                    try:
                        block = tap.read(HOP, timeout=0.012)
                    except Exception as exc:
                        with self._tap_lock:
                            is_current = self._tap is tap
                            if is_current:
                                self._tap = None
                                bad_tap = tap
                                bad_tap_exc = exc
                        block = None
            if bad_tap is not None:
                try:
                    bad_tap.close()
                except Exception:
                    pass
                self.status['monitor_error'] = str(bad_tap_exc)
                self.status['monitor'] = False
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

    def _apply_mixer(self, mixer, wl, wr, enabled):
        if mixer is None:
            return wl, wr
        try:
            out_l, out_r = mixer.process(wl, wr, enabled=enabled)
            return out_l, out_r
        except Exception as exc:
            # Preserve the legacy behavior: report the error, fall back to the
            # DSP (or silent) audio path and still write/advance this block.
            self.status['event_error'] = f'{type(exc).__name__}: {exc}'
            self._safe_mixer_cleanup(mixer)
            return wl, wr

    def _pause_output_stage(self, stage, frames):
        """Pause/clear an active stage while skipping stage.process."""
        if stage is None:
            return
        pause = getattr(stage, 'pause_modes', None)
        if callable(pause):
            try:
                pause()
            except Exception:
                pass
        ring = getattr(stage, 'delay_ring', None)
        if ring is None:
            return
        try:
            frames = int(frames)
        except (TypeError, ValueError, OverflowError):
            return
        if frames <= 0:
            return
        module = getattr(type(ring), '__module__', '') or ''
        if not module.endswith('speaker_sync'):
            return
        try:
            zeros = np.zeros(frames, dtype=np.float32)
            ring.process(zeros, zeros, 0)
        except Exception:
            pass

    def _apply_output_stage(self, stage, wl, wr, start_sample, plan,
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

    def _record_stale_block(self, telemetry=None, tel_enabled=False):
        self._stale_blocks += 1
        self.status['stale_blocks'] = self._stale_blocks
        if tel_enabled and telemetry is not None:
            clock_stale = getattr(self, '_sample_clock', None)
            sample_pos = (clock_stale.position
                          if clock_stale is not None else 0)
            telemetry.record_block(sample_pos, 0.0, stale=1)

    def _generation_is_current(self, explicit_token):
        if explicit_token is None:
            return True
        with self._audio_io_lock:
            return explicit_token == self._audio_generation

    def _process_block(self, block, token=_UNSET, clock=_UNSET, mixer=_UNSET):
        telemetry = getattr(self, '_telemetry', None)
        tel_enabled = bool(
            telemetry is not None and getattr(telemetry, 'enabled', False))
        t0 = time.perf_counter() if tel_enabled else None
        try:
            with self._audio_process_lock:
                explicit_token = (None if token is _UNSET
                                  else self._token_value(token))
                with self._audio_io_lock:
                    if explicit_token is not None:
                        current_token = self._audio_generation
                        if explicit_token != current_token:
                            # Stale audio generation: no state/clock/output
                            # changes and no new-generation references
                            # touched.
                            self._record_stale_block(telemetry, tel_enabled)
                            return
                    generation = self._current_generation_locked()
                    stage = generation.output_stage
                    cue_lane = generation.cue_lane
                    sync_plan = generation.sync_plan
                    uses_bt_bridge = bool(generation.uses_bt_bridge)
                    # Snapshot the stream mode together with the generation so
                    # stage and cue gating for this whole block agree even if
                    # a control thread refreshes the bridge mode mid-block.
                    bt_mode = (self._bt_stream_mode
                               if uses_bt_bridge else 'FULL')
                    generation_bus = generation.haptic_bus
                clock_obj = (getattr(self, '_sample_clock', None)
                             if clock is _UNSET else clock)
                mixer_obj = (getattr(self, '_haptic_mixer', None)
                             if mixer is _UNSET else mixer)
                active_bus = getattr(self, '_haptic_bus', None)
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
                    local = getattr(self, '_audio_local', None)
                    if local is not None:
                        local.write_stale = False
                        local.cue_drain_ms = None
                try:
                    left = block[:, 0].astype(np.float64)
                    right = block[:, 1].astype(np.float64)
                    hold_disabled = (
                        getattr(self, '_calibration_hold', False)
                        or not self.config.get('haptics_enabled'))
                    # A generation publish may have raced the state snapshot:
                    # discard before touching shared bus/stage/mixer/cue state.
                    if not self._generation_is_current(explicit_token):
                        self._record_stale_block(
                            telemetry, tel_enabled)
                        return
                    if hold_disabled:
                        # Disabled/calibration hold: always emit silent HOP
                        # zeros.  The mixer is still invoked with enabled=False
                        # for its cleanup side effects, but its returned audio
                        # must never pollute the silent output or the planned
                        # sample advance.
                        if bus is not None:
                            bus.pause()
                            self._haptic_bus_paused = True
                        self._pause_output_stage(stage, HOP)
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
                                    != self._audio_generation):
                                self._record_stale_block(
                                    telemetry, tel_enabled)
                                return
                            if tel_enabled:
                                m0 = time.perf_counter()
                                try:
                                    self._apply_mixer(
                                        mixer_obj, silent, silent.copy(),
                                        False)
                                finally:
                                    mixer_ms = (
                                        (time.perf_counter() - m0) * 1000.0)
                            else:
                                self._apply_mixer(
                                    mixer_obj, silent, silent.copy(), False)
                        if not self._generation_is_current(explicit_token):
                            self._record_stale_block(
                                telemetry, tel_enabled)
                            return
                        wl = np.zeros(HOP, np.float32)
                        wr = np.zeros(HOP, np.float32)
                        advance_len = HOP
                    else:
                        self._maybe_refresh_dsp_profile()
                        wl, wr = self._engine.process(left, right)
                        # Final stale check after DSP and before any shared
                        # mixer/player/stage/cue/clock advancement.
                        if not self._generation_is_current(explicit_token):
                            self._record_stale_block(
                                telemetry, tel_enabled)
                            return
                        # Output length follows the actual DSP output samples
                        # (HOP in production), never the arbitrary input block
                        # length.
                        advance_len = len(wl)
                        if tel_enabled:
                            m0 = time.perf_counter()
                            try:
                                wl, wr = self._apply_mixer(
                                    mixer_obj, wl, wr, True)
                            finally:
                                mixer_ms = (
                                    (time.perf_counter() - m0) * 1000.0)
                        else:
                            wl, wr = self._apply_mixer(
                                mixer_obj, wl, wr, True)
                        if not self._generation_is_current(explicit_token):
                            self._record_stale_block(
                                telemetry, tel_enabled)
                            return
                        if bus is not None:
                            if (getattr(self, '_haptic_bus_paused', False)
                                    or getattr(bus, 'paused', False) is True):
                                bus.resume()
                                self._haptic_bus_paused = False
                            render_waveform = not self._sink_mute
                            wl, wr = bus.render(
                                wl, wr, block_start,
                                render_waveform=render_waveform)
                        advance_len = len(wl)
                        if stage is not None:
                            if self._sink_mute or bt_mode == 'IDLE':
                                self._pause_output_stage(stage, advance_len)
                            else:
                                wl, wr = self._apply_output_stage(
                                    stage, wl, wr, block_start, sync_plan,
                                    bt_mode)
                            advance_len = len(wl)
                    if advance_len < 0:
                        advance_len = 0
                    if cue_lane is not None:
                        speaker_on = bool(self.config.get('speaker_enabled'))
                        cue_on = bool(self.config.get('speaker_cue_enabled'))
                        basic_playable = (
                            not hold_disabled
                            and not self._sink_mute
                            and speaker_on
                            and cue_on)
                        self._write_audio(
                            wl, wr, token=explicit_token,
                            start_sample=block_start,
                            cue_gate=(basic_playable, uses_bt_bridge,
                                      bt_mode))
                    else:
                        self._write_audio(wl, wr, token=explicit_token)
                except BaseException:
                    # A stale old block must not clear the shared mixer or
                    # advance the new generation's clock when its DSP fails.
                    if not self._generation_is_current(explicit_token):
                        self._record_stale_block(telemetry, tel_enabled)
                        return
                    # DSP/other failure cannot produce audio: clean up
                    # tolerantly, advance exactly once by the planned output
                    # length, re-raise.
                    self._safe_mixer_cleanup(mixer_obj)
                    try:
                        if clock_obj is not None and advance_len > 0:
                            clock_obj.advance(int(advance_len))
                    except Exception:
                        pass
                    if tel_enabled:
                        self._record_block_telemetry(
                            telemetry, t0, clock_obj, mixer_ms)
                    raise
                if clock_obj is not None and advance_len > 0:
                    if explicit_token is None:
                        clock_obj.advance(int(advance_len))
                    else:
                        # Keep token validation and clock advancement atomic
                        # with respect to generation publication.
                        with self._audio_io_lock:
                            if explicit_token == self._audio_generation:
                                clock_obj.advance(int(advance_len))
                if tel_enabled:
                    self._record_block_telemetry(
                        telemetry, t0, clock_obj, mixer_ms)
        finally:
            try:
                self._drain_deferred_generation_cleanup(timeout=0.0)
            except Exception:
                pass

    def _record_block_telemetry(self, telemetry, t0, clock_obj, mixer_ms):
        total_ms = (time.perf_counter() - t0) * 1000.0
        local = getattr(self, '_audio_local', None)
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

    def _write_audio(self, wl, wr, token=None, *, start_sample=None,
                     cue_mode=None, cue_gate=None):
        local = getattr(self, '_audio_local', None)
        telemetry = getattr(self, '_telemetry', None)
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
                               else self._token_value(token))
                if (token_value is not None
                        and token_value != self._audio_generation):
                    self._stale_blocks += 1
                    self.status['stale_blocks'] = self._stale_blocks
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
                if not self._sink_mute:
                    buf[:, 2] = np.clip(wl, -1, 1)
                    buf[:, 3] = np.clip(wr, -1, 1)
                if cue_mode is not None or cue_gate is not None:
                    valid_start = (
                        isinstance(start_sample, (int, np.integer))
                        and not isinstance(start_sample, (bool, np.bool_)))
                    gen = self._current_generation_locked()
                    lane = gen.cue_lane
                    wake = False
                    if cue_gate is not None:
                        gate_playable, gate_uses_bt, gate_bt_mode = cue_gate
                        cue_mode, wake = self._resolve_cue_gate_locked(
                            gen, lane, bool(gate_playable),
                            bool(gate_uses_bt), gate_bt_mode)
                    if cue_mode == 'active' and not valid_start:
                        raise self._speaker_sync_error(
                            'speaker_cue_invalid_render')
                    if cue_mode == 'active':
                        if lane is not None:
                            start_int = int(start_sample)
                            if (bool(getattr(lane, '_paused', False))
                                    or bool(getattr(lane, 'paused', False))):
                                setter = getattr(lane, 'set_enabled', None)
                                if callable(setter):
                                    try:
                                        setter(True)
                                    except Exception:
                                        pass
                            if n > 0:
                                render = getattr(lane, 'render_at', None)
                                cue_l = cue_r = None
                                drain_t0 = (time.perf_counter()
                                            if tel_enabled else None)
                                if callable(render):
                                    cue_l, cue_r = render(start_int, n)
                                if tel_enabled and local is not None:
                                    drain_ns = None
                                    try:
                                        drain_ns = lane.last_drain_ns
                                    except Exception:
                                        drain_ns = None
                                    if (isinstance(drain_ns, (int, float))
                                            and not isinstance(drain_ns, bool)
                                            and np.isfinite(drain_ns)):
                                        local.cue_drain_ms = max(
                                            0.0, float(drain_ns) / 1e6)
                                    elif drain_t0 is not None:
                                        local.cue_drain_ms = max(
                                            0.0,
                                            (time.perf_counter() - drain_t0)
                                            * 1000.0)
                                if cue_l is not None and cue_r is not None:
                                    cl = np.asarray(cue_l, dtype=np.float32)
                                    cr = np.asarray(cue_r, dtype=np.float32)
                                    if cl.shape[0] == n and cr.shape[0] == n:
                                        buf[:, 0] += cl
                                        buf[:, 1] += cr
                                        np.clip(buf[:, 0], -1, 1,
                                                out=buf[:, 0])
                                        np.clip(buf[:, 1], -1, 1,
                                                out=buf[:, 1])
                    elif cue_mode == 'paused':
                        if lane is not None:
                            lane.pause_clear()
                            if tel_enabled and local is not None:
                                local.cue_drain_ms = 0.0
                            module = getattr(
                                type(lane), '__module__', '') or ''
                            if module.endswith('speaker_sync') and n > 0:
                                paused_start = (
                                    int(start_sample)
                                    if valid_start else 0)
                                try:
                                    lane.render_at(paused_start, n)
                                except Exception:
                                    pass
                    if wake and lane is not None:
                        if not self._cue_lane_has_work(lane):
                            gen.cue_wake = False
                try:
                    out.write_floats(buf)
                except Exception as exc:
                    write_error = exc
            if write_error is not None:
                self._drop_audio_output(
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

    # ---------- speaker / trigger cleanup ----------
    def _apply_triggers_off(self, link=None):
        if link is None:
            link = self.link
        if link is None:
            return
        off = triggers.effect_off()
        link.send_output(right_effect=off, left_effect=off)

    @staticmethod
    def _release_report_failed(report):
        if report is None:
            return False
        if isinstance(report, bool):
            return not report
        try:
            return int(getattr(report, 'failed', 0)) > 0
        except Exception:
            return bool(getattr(report, 'failed', False))

    def _release_coordinator_in_close(self, coordinator, label, errors):
        if coordinator is None:
            return
        try:
            report = coordinator.release_all(
                max_attempts=2, retry_delay_ms=5)
        except Exception as exc:
            errors.append(f'{label}: {type(exc).__name__}: {exc}')
            return
        if self._release_report_failed(report):
            try:
                attempts = getattr(report, 'attempts', None)
                failed = getattr(report, 'failed', None)
            except Exception:
                attempts = failed = None
            detail = ''
            if failed is not None or attempts is not None:
                detail = f' (failed={failed}, attempts={attempts})'
            errors.append(f'{label}: release failed{detail}')

    def _release_control_on_close(self):
        with self._control_task_lock:
            errors = []
            self._shutdown_control_task_scheduler_locked(errors)
            usb_coordinator = getattr(self, '_usb_control_coordinator', None)
            self._release_coordinator_in_close(
                usb_coordinator, 'usb control', errors)
            bridge = self._current_bridge()
            bridge_coordinator = None
            if bridge is not None:
                try:
                    bridge_coordinator = getattr(
                        bridge, 'control_coordinator', None)
                except Exception:
                    bridge_coordinator = None
            if (bridge_coordinator is not None
                    and bridge_coordinator is not usb_coordinator):
                self._release_coordinator_in_close(
                    bridge_coordinator, 'bridge control', errors)
            self._usb_control_coordinator = None
            self._usb_control_claim = None
            self._speaker_claim = None
            self._speaker_claim_coordinator = None
            self._usb_observed_app = {}
            self._speaker_sig = None
            if errors:
                message = '; '.join(errors)
                self.status['control_error'] = message
                self._record_status_error(f'control: {message}')

    def _close_link(self, link=None):
        if link is None:
            link = self.link
        if link is None:
            if self._control_arbiter_mode() == 'enforce':
                with self._control_task_lock:
                    self._shutdown_control_task_scheduler_locked()
            self._clear_device_snapshots()
            if self._has_bt_bridge_for_mode():
                with self._audio_io_lock:
                    self._publish_bt_stream_mode_locked('IDLE')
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
        if self._control_arbiter_mode() == 'enforce':
            self._release_control_on_close()
        else:
            with self._control_task_lock:
                if self._control_task_scheduler is not None:
                    self._shutdown_control_task_scheduler_locked()
            try:
                self._apply_triggers_off(link)
            except Exception:
                pass
        close_error = None
        try:
            link.close()
        except Exception as exc:
            close_error = f'{type(exc).__name__}: {exc}'
        if self.link is link:
            self.link = None
            self._clear_device_snapshots()
            mode = ('IDLE' if self._has_bt_bridge_for_mode() else 'FULL')
            with self._audio_io_lock:
                self._publish_bt_stream_mode_locked(mode)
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
        enabled = bool(self.config.get('speaker_enabled'))
        volume = max(0.0, min(100.0, _finite_float(
            self.config.get('speaker_volume'), 70.0)))
        vol = max(0, min(0x64, int(round(volume * 0x64 / 100.0))))
        hp = max(0, min(0x7F, int(round(volume * 0x7F / 100.0))))
        if not enabled:
            vol = 0
            hp = 0
        if self.config.get('speaker_output') == '耳机':
            path = 0
        else:
            path = 3 << 4
        preamp = max(0, min(7, int(round(_finite_float(
            self.config.get('speaker_preamp'), 6.0)))))
        return dict(valid_flag0=0x10 | 0x20 | 0x80, valid_flag1=0x80,
                    headphone_volume=hp, speaker_volume=vol,
                    audio_control=path, audio_control2=preamp)

    def _apply_speaker(self):
        mode = self._control_arbiter_mode()
        if mode != 'enforce':
            if self.link is None:
                return
            fields = self._speaker_fields()
            sig = tuple(sorted(fields.items()))
            if sig == self._speaker_sig:
                return
            try:
                sent = self.link.send_output(**fields)
            except Exception:
                return
            if sent is True:
                self._speaker_sig = sig
            return
        coordinator = self._speaker_control_coordinator()
        if coordinator is None:
            return
        usb_coordinator = getattr(self, '_usb_control_coordinator', None)
        previous_coordinator = getattr(
            self, '_speaker_claim_coordinator', None)
        if previous_coordinator is not coordinator:
            old_claim = (self._usb_control_claim
                         or self._speaker_claim)
            self._usb_control_claim = None
            self._speaker_claim = None
            self._speaker_claim_coordinator = coordinator
            self._speaker_sig = None
            if (old_claim is not None
                    and previous_coordinator is not None
                    and previous_coordinator is not coordinator):
                try:
                    previous_coordinator.release(old_claim)
                except Exception:
                    pass
        fields = self._speaker_fields()
        sig = tuple(sorted(fields.items()))
        if sig == self._speaker_sig:
            return
        values = {name: fields[name] for name in _SPEAKER_CLAIM_FIELDS}
        if (usb_coordinator is not None
                and coordinator is usb_coordinator):
            claim = self._usb_control_claim
        else:
            claim = self._speaker_claim
        if claim is None:
            try:
                claim = coordinator.claim(list(_SPEAKER_CLAIM_FIELDS))
            except Exception:
                self._set_speaker_claim(coordinator, None)
                return
            if not claim:
                self._set_speaker_claim(coordinator, None)
                return
            self._set_speaker_claim(coordinator, claim)
        try:
            ok = bool(coordinator.write(claim, values))
        except Exception:
            ok = False
        if not ok:
            self._clear_speaker_claim(coordinator, claim)
            return
        self._speaker_sig = sig

    def _clear_speaker_claim(self, coordinator, claim):
        if (coordinator is not None
                and coordinator is getattr(
                    self, '_usb_control_coordinator', None)):
            if self._usb_control_claim is claim:
                self._usb_control_claim = None
        else:
            if self._speaker_claim is claim:
                self._speaker_claim = None
        if claim is not None and coordinator is not None:
            try:
                coordinator.release(claim)
            except Exception:
                pass

    def _drop_audio_output(self, expected=None, error=None):
        if expected is None:
            stop_event = getattr(self, '_audio_stop', None)
            if (stop_event is not None
                    and getattr(self, '_audio_thread', None) is not None):
                stop_event.set()
        acquired = self._acquire_process_cleanup(0.05)
        try:
            with self._audio_io_lock:
                if expected is not None and self._out is not expected:
                    return False
                if error is not None:
                    self.status['error'] = str(error)
                if expected is not None:
                    stop_event = getattr(self, '_audio_stop', None)
                    if (stop_event is not None
                            and getattr(self, '_audio_thread', None) is not None):
                        stop_event.set()
                self._audio_generation += 1
                old_gen = getattr(self, '_audio_generation_state', None)
                self._audio_generation_state = _AudioGeneration(
                    self._audio_generation)
                self._waveform_player = None
                if old_gen is not None:
                    self._enqueue_retired_generation_locked(old_gen)
                out, self._out = self._out, None
                with self._tap_lock:
                    tap, self._tap = self._tap, None
                self._sink = None
                self._using_pw = False
                self._sink_vol = 1.0
                self._sink_mute = False
                self._haptic_comp = 1.0
                self._expose_sink_status()
                reset_needed = True
                self._tap_channels = 2
                self._default_sink = ''
                self._capture_mode = ''
                self._monitor_target = ''
                self._audio_retry_at = time.monotonic() + 1.0
                self.status['audio'] = False
                self.status['haptics'] = False
                self.status['monitor'] = False
                self.status['monitor_error'] = None
            if acquired:
                self._clear_retired_generation_objects_locked()
                self._drain_pending_waveform_cleanup()
                self._clear_deferred_mixers_locked()
            self._mark_compensation_inactive()
        finally:
            self._release_process_lock_once(acquired)
        mode = ('IDLE' if self._has_bt_bridge_for_mode() else 'FULL')
        with self._audio_io_lock:
            self._publish_bt_stream_mode_locked(mode)
        if reset_needed:
            # Reset shared routing state outside _audio_io_lock; the epoch
            # bump cancels any in-flight observe from overwriting these
            # cleared five keys (best-effort; the next observe converges).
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
            with self._control_task_lock:
                scheduler = self._reconcile_control_task_scheduler_locked(
                    create=False)
                if scheduler is None:
                    return
                try:
                    scheduler.tick()
                except Exception:
                    pass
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
                with self._control_task_lock:
                    self._reconcile_control_task_scheduler_locked(
                        create=False)
            except Exception:
                pass
            mode = ('IDLE' if self._has_bt_bridge_for_mode() else 'FULL')
            with self._audio_io_lock:
                self._publish_bt_stream_mode_locked(mode)
            try:
                self._reconcile_actuator_compensation()
            except Exception:
                pass
            return
        self._refresh_bt_stream_mode()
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
