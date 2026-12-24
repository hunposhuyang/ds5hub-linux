"""Read-only runtime status projections.

This module is intentionally standard-library only: it must never import GTK,
numpy/scipy, the engine, bridge, audio, mic or calibration modules.  Callers
build a lightweight :class:`RuntimeStatus` from raw leaf providers (see
:class:`RuntimeSources`) and call one of the view methods:

``overview()``, ``haptics()``, ``debug()``, ``live()``, ``input()`` and
``calibration()``.

Design rules
------------
* **Raw leaves only.**  Real ``Engine`` sources expose attribute snapshots and
  public observation methods (``Bridge.observe()``, ``DebugState.snapshot()``
  etc.).  They never call the legacy ``Engine.haptic_status()`` /
  ``debug_snapshot()`` / ``debug_input()`` / ``calibration_availability()``
  methods; those methods are thin delegates into this module.
* **No locking or caching.**  Every call produces a fresh best-effort snapshot.
  Views are not atomic across providers; concurrent state changes may be
  observed between sections.
* **Safe isolation.**  Provider failures degrade to documented defaults and
  every returned container is a deep copy of ordinary Python containers
  (tuples stay tuples, bytes stay bytes).  Caller mutations never reach the
  producer.
* **Legacy Python types.**  ``debug()`` preserves the historical snapshot
  shape and types (for example ``gyro``/``accel`` tuples); use
  ``json.dumps(debug())`` to serialize.
"""
from __future__ import annotations

import math
import time
from collections.abc import Mapping

SCHEMA_VERSION = 1
TELEMETRY_SCHEMA_VERSION = 1

_UNSET = object()

_CAPTURE_DEFAULT = {
    'available': False,
    'recording': False,
    'count': 0,
    'bytes': 0,
    'dropped': 0,
    'duration': 0.0,
    'elapsed': 0.0,
    'remaining': 0.0,
    'truncated': False,
}
_COUNTERS_DEFAULT = {
    'in_packets': 0,
    'in_bytes': 0,
    'in_errors': 0,
    'out_packets': 0,
    'out_bytes': 0,
    'out_errors': 0,
}
_RATES_DEFAULT = {
    'in_packets_per_s': 0,
    'in_bytes_per_s': 0,
    'out_packets_per_s': 0,
    'out_bytes_per_s': 0,
}
_BRIDGE_FALLBACK = {
    'stream_mode': None,
    'packets_full': 0,
    'packets_haptics_only': 0,
    'fallbacks': 0,
    'stream_errors': 0,
}
_DEFAULT_PROFILE = ['default', 1.0, 1.0, 1.0]
_DEVICE_DEFAULTS = {
    'connected': False,
    'name': None,
    'path': None,
    'bus': None,
    'virtual': False,
    'is_edge': False,
    'battery': None,
    'bridge': 'off',
    'bridge_error': None,
    'error': None,
}
_AUDIO_DEFAULTS = {
    'backend': None,
    'monitor': False,
    'monitor_error': None,
    'haptics': False,
    'mic': False,
    'mic_level': 0.0,
    'mic_input_rms': 0.0,
    'mic_output_rms': 0.0,
    'default_sink': '',
    'default_sink_is_dualsense': False,
    'sink_volume': 1.0,
    'sink_muted': False,
}
_EVENTS_DEFAULTS = {
    'port': None,
    'error': None,
    'sample_pos': 0,
    'stale_blocks': 0,
}
_HAPTICS_DEFAULTS = {
    'enabled': True,
    'pipeline': False,
    'profile': list(_DEFAULT_PROFILE),
}
_CALIBRATION_DEFAULTS = {
    'available': False,
    'reason': 'no_device',
    'message': '未连接手柄',
    'session_active': False,
}
_CONTROL_DEFAULTS = {
    'mode': 'off',
    'claims': [],
    'foreign_write_conflicts': {},
    'pending_unreleased': [],
    'release_failures': [],
}
_TELEMETRY_DEFAULTS = {
    'schema': TELEMETRY_SCHEMA_VERSION,
    'enabled': False,
    'blocks': 0,
    'sample_pos': 0,
    'block_deadline_late': {'count': 0, 'max_ms': 0.0},
    'block_process_ms': {'last': None, 'p50': None, 'p95': None},
    'mixer_process_ms': {'last': None, 'p50': None, 'p95': None},
    'write_ms': None,
    'cue_drain_ms': None,
    'due_events_late': 0,
    'due_latency_samples': {'last': None, 'p50': None, 'p95': None},
    'monitor_underrun_blocks': 0,
    'monitor_short_samples': 0,
    'iso_queue_len': 0,
    'iso_queue_age_ms': {'p50': None, 'p95': None, 'max': None},
    'iso_queue_age_available': True,
    'bt_pending_max': 0,
    'bt_stream_mode': '',
    'host_sample_clock_ppm_60s': None,
    'stale_blocks': 0,
    'dropped_events': 0,
    'inbox_due_rejected': 0,
    'control': _CONTROL_DEFAULTS,
}
_TELEMETRY_NESTED_KEYS = (
    'block_deadline_late', 'block_process_ms', 'mixer_process_ms',
    'due_latency_samples', 'iso_queue_age_ms',
)


def _copy_value(value):
    """Copy ordinary containers while preserving tuple/bytes legacy types."""
    if isinstance(value, dict):
        return {key: _copy_value(item) for key, item in value.items()}
    if isinstance(value, Mapping):
        return {key: _copy_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_copy_value(item) for item in value)
    if isinstance(value, set):
        return {_copy_value(item) for item in value}
    if isinstance(value, bytearray):
        return bytearray(value)
    if isinstance(value, bytes):
        return value
    return value


def _mapping_or_none(value):
    if isinstance(value, Mapping):
        return _copy_value(dict(value))
    return None


def _to_int(value, default=0):
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _attr(obj, name, default=None):
    if obj is None:
        return default
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _merge_known(defaults, raw, *, normalize=None):
    out = _copy_value(defaults)
    if isinstance(raw, Mapping):
        for key in defaults:
            if key in raw:
                value = _copy_value(raw[key])
                if normalize is not None:
                    value = normalize(key, value)
                out[key] = value
    return out


class RuntimeSources:
    """Raw leaf providers consumed by :class:`RuntimeStatus`.

    Every field is optional.  Providers are callables that dynamically read
    the current leaf value; ``RuntimeStatus`` invokes each provider at most
    once per view request.  Exceptions are caught and treated as missing.
    """

    __slots__ = (
        'status', 'link', 'device', 'config_get', 'profile', 'clock',
        'bridge_observe', 'bridge_mic_status', 'bridge_running',
        'event_server_status', 'mixer_status',
        'input_snapshot', 'live_snapshot', 'state_snapshot',
        'sample_pos', 'stale_blocks', 'calibration_session',
        'legacy_haptic_status', 'legacy_debug_snapshot',
        'legacy_debug_input', 'legacy_calibration_availability',
        'telemetry', 'capabilities',
    )

    def __init__(
        self,
        *,
        status=None,
        link=None,
        device=None,
        config_get=None,
        profile=None,
        clock=None,
        bridge_observe=None,
        bridge_mic_status=None,
        bridge_running=None,
        event_server_status=None,
        mixer_status=None,
        input_snapshot=None,
        live_snapshot=None,
        state_snapshot=None,
        sample_pos=None,
        stale_blocks=None,
        calibration_session=None,
        legacy_haptic_status=None,
        legacy_debug_snapshot=None,
        legacy_debug_input=None,
        legacy_calibration_availability=None,
        telemetry=None,
        capabilities=None,
    ):
        self.status = status
        self.link = link
        self.device = device
        self.config_get = config_get
        self.profile = profile
        self.clock = clock
        self.bridge_observe = bridge_observe
        self.bridge_mic_status = bridge_mic_status
        self.bridge_running = bridge_running
        self.event_server_status = event_server_status
        self.mixer_status = mixer_status
        self.input_snapshot = input_snapshot
        self.live_snapshot = live_snapshot
        self.state_snapshot = state_snapshot
        self.sample_pos = sample_pos
        self.stale_blocks = stale_blocks
        self.calibration_session = calibration_session
        self.legacy_haptic_status = legacy_haptic_status
        self.legacy_debug_snapshot = legacy_debug_snapshot
        self.legacy_debug_input = legacy_debug_input
        self.legacy_calibration_availability = (
            legacy_calibration_availability)
        self.telemetry = telemetry
        self.capabilities = capabilities


class RuntimeStatus:
    """Read-only status projection bound to a set of raw leaf providers."""

    __slots__ = ('_sources', '__weakref__')

    def __init__(self, sources=None):
        self._sources = sources if isinstance(sources, RuntimeSources) \
            else RuntimeSources()

    # ---------- source helpers -------------------------------------------
    def _call(self, provider, default=None, *args, **kwargs):
        if provider is None:
            return default
        try:
            return provider(*args, **kwargs)
        except TypeError:
            if args or kwargs:
                try:
                    return provider()
                except Exception:
                    return default
            return default
        except Exception:
            return default

    def _read_status(self):
        raw = self._call(self._sources.status, None)
        if not isinstance(raw, Mapping):
            return {}
        try:
            snapshot = raw.copy() if isinstance(raw, dict) else dict(raw)
        except Exception:
            return {}
        for key, value in list(snapshot.items()):
            if isinstance(value, (dict, Mapping, list, tuple, set,
                                  bytearray, bytes)):
                snapshot[key] = _copy_value(value)
        return snapshot

    def _read_link(self):
        return self._call(self._sources.link, None)

    def _read_device(self, link):
        if self._sources.device is not None:
            return self._call(self._sources.device, None)
        if link is None:
            return None
        return _attr(link, 'dev', None)

    def _config_get(self, key, default=None):
        provider = self._sources.config_get
        if provider is None:
            return default
        try:
            return provider(key, default)
        except TypeError:
            try:
                return provider(key)
            except Exception:
                return default
        except Exception:
            return default

    def _config_enabled(self, default=True):
        return bool(self._config_get('haptics_enabled', default))

    def _profile_list(self):
        raw = self._call(self._sources.profile, None)
        if isinstance(raw, (list, tuple)):
            return [_copy_value(item) for item in raw]
        return list(_DEFAULT_PROFILE)

    def _clock_value(self):
        provider = self._sources.clock
        if provider is None:
            try:
                return time.monotonic()
            except Exception:
                return 0.0
        try:
            value = provider()
        except Exception:
            return 0.0
        if isinstance(value, bool) or value is None:
            return 0.0
        return _copy_value(value)

    def _read_sample_pos(self):
        return _to_int(self._call(self._sources.sample_pos, 0), 0)

    def _read_stale_blocks(self):
        return _to_int(self._call(self._sources.stale_blocks, 0), 0)

    def _read_session(self):
        return self._call(self._sources.calibration_session, None)

    # ---------- shared normalization -------------------------------------
    @staticmethod
    def _normalize_state_snapshot(raw):
        state = {
            'input': None,
            'output': None,
            'counters': _copy_value(_COUNTERS_DEFAULT),
            'rates': _copy_value(_RATES_DEFAULT),
            'capture': _copy_value(_CAPTURE_DEFAULT),
            'time': 0.0,
        }
        if not isinstance(raw, Mapping):
            return state
        if 'input' in raw:
            state['input'] = _copy_value(raw['input'])
        if 'output' in raw:
            state['output'] = _copy_value(raw['output'])
        state['counters'] = _merge_known(_COUNTERS_DEFAULT,
                                         raw.get('counters'))
        state['rates'] = _merge_known(_RATES_DEFAULT, raw.get('rates'))
        state['capture'] = _merge_known(_CAPTURE_DEFAULT,
                                        raw.get('capture'))
        if 'time' in raw:
            state['time'] = _copy_value(raw['time'])
        return state

    @staticmethod
    def _normalize_debug_snapshot(raw):
        state = RuntimeStatus._normalize_state_snapshot(raw)
        device = _merge_known(_DEVICE_DEFAULTS, raw.get('device'))
        bridge_raw = raw.get('bridge')
        if isinstance(bridge_raw, Mapping) and bridge_raw:
            bridge = _copy_value(dict(bridge_raw))
        else:
            bridge = _copy_value(_BRIDGE_FALLBACK)
        audio = _merge_known(_AUDIO_DEFAULTS, raw.get('audio'))
        # Legacy debug_snapshot() output may include conditional event keys
        # (server/mixer) and flattened mixer fields in addition to the four
        # base keys.  Preserve the raw events mapping verbatim (deep copied)
        # and only fill missing base defaults.
        events = _copy_value(_EVENTS_DEFAULTS)
        events_raw = raw.get('events')
        if isinstance(events_raw, Mapping):
            for key, value in events_raw.items():
                events[key] = _copy_value(value)
        haptics_raw = raw.get('haptics')
        haptics = _merge_known(_HAPTICS_DEFAULTS, haptics_raw)
        if isinstance(haptics_raw, Mapping) and 'profile' in haptics_raw:
            profile = haptics_raw.get('profile')
            if isinstance(profile, (list, tuple)):
                haptics['profile'] = [_copy_value(item) for item in profile]
            else:
                haptics['profile'] = list(_DEFAULT_PROFILE)
        calibration = _merge_known(_CALIBRATION_DEFAULTS,
                                   raw.get('calibration'))
        return {
            'input': state['input'],
            'output': state['output'],
            'counters': state['counters'],
            'rates': state['rates'],
            'capture': state['capture'],
            'time': state['time'],
            'device': device,
            'bridge': bridge,
            'audio': audio,
            'events': events,
            'haptics': haptics,
            'calibration': calibration,
        }

    @staticmethod
    def _calibration_result(link, dev, get_bridge_running, get_session):
        if link is None:
            return {
                'available': False,
                'reason': 'no_device',
                'message': '未连接手柄',
                'session_active': False,
            }
        bus = _attr(dev, 'bus', None) if dev is not None else None
        if bus != 'usb':
            return {
                'available': False,
                'reason': 'bluetooth',
                'message': '仅支持 USB 有线连接校准',
                'session_active': bool(get_session() is not None),
            }
        if bool(_attr(dev, 'virtual', False)):
            return {
                'available': False,
                'reason': 'virtual',
                'message': '当前是蓝牙桥接的虚拟 USB 设备，请用 USB 数据线直连手柄',
                'session_active': bool(get_session() is not None),
            }
        if bool(get_bridge_running()):
            return {
                'available': False,
                'reason': 'bridge',
                'message': '蓝牙桥接运行中，请先改用 USB 直连',
                'session_active': bool(get_session() is not None),
            }
        return {
            'available': True,
            'reason': None,
            'message': 'USB 直连',
            'session_active': bool(get_session() is not None),
        }

    @staticmethod
    def _normalize_calibration(raw):
        out = _copy_value(_CALIBRATION_DEFAULTS)
        if isinstance(raw, Mapping):
            for key in out:
                if key in raw:
                    out[key] = _copy_value(raw[key])
        return out

    @staticmethod
    def _normalize_telemetry(raw):
        """Merge a provider telemetry snapshot into stable schema-1 keys."""
        out = _copy_value(_TELEMETRY_DEFAULTS)
        if not isinstance(raw, Mapping):
            return out
        for key in _TELEMETRY_DEFAULTS:
            if key not in raw:
                continue
            value = raw[key]
            if key == 'control':
                if isinstance(value, Mapping):
                    try:
                        merged = _copy_value(_CONTROL_DEFAULTS)
                        merged.update(_copy_value(dict(value)))
                        out[key] = merged
                    except Exception:
                        out[key] = _copy_value(_CONTROL_DEFAULTS)
                continue
            if key in _TELEMETRY_NESTED_KEYS:
                if isinstance(value, Mapping):
                    nested_defaults = _TELEMETRY_DEFAULTS[key]
                    nested = out[key]
                    for nested_key in nested_defaults:
                        if nested_key in value:
                            nested[nested_key] = _copy_value(
                                value[nested_key])
                continue
            if key == 'schema':
                # The projection contract is schema 1 independent of the
                # legacy six-view SCHEMA_VERSION.
                candidate = value
                if not isinstance(candidate, bool) and candidate == 1:
                    out[key] = TELEMETRY_SCHEMA_VERSION
                continue
            out[key] = _copy_value(value)
        out['schema'] = TELEMETRY_SCHEMA_VERSION
        return out

    def _read_telemetry_raw(self):
        provider = self._sources.telemetry
        if provider is None:
            return None
        if callable(provider):
            return self._call(provider, None)
        try:
            snapshot = getattr(provider, 'snapshot', None)
        except Exception:
            return None
        if callable(snapshot):
            try:
                return snapshot()
            except Exception:
                return None
        return None

    def _haptics_components(self, status):
        legacy = None
        if self._sources.legacy_haptic_status is not None:
            raw = self._call(self._sources.legacy_haptic_status, None)
            if isinstance(raw, Mapping):
                legacy = raw
        if legacy is not None:
            port = legacy['port'] if 'port' in legacy \
                else status.get('event_port')
            error = legacy['error'] if 'error' in legacy \
                else status.get('event_error')
            sample_pos = legacy.get('sample_pos', 0)
            stale_blocks = legacy.get('stale_blocks', 0)
            server_raw = legacy.get('server')
            mixer_raw = legacy.get('mixer')
        else:
            port = status.get('event_port')
            error = status.get('event_error')
            sample_pos = self._read_sample_pos()
            stale_blocks = self._read_stale_blocks()
            server_raw = self._call(self._sources.event_server_status, None)
            mixer_raw = self._call(self._sources.mixer_status, None)
        return {
            'port': _copy_value(port),
            'error': _copy_value(error),
            'sample_pos': _to_int(sample_pos, 0),
            'stale_blocks': _to_int(stale_blocks, 0),
            'server': _mapping_or_none(server_raw),
            'mixer': _mapping_or_none(mixer_raw),
        }

    @staticmethod
    def _path_kind(status):
        if bool(status.get('virtual')):
            return 'virtual_usb'
        bus = status.get('bus')
        if bus is None or bus == '':
            return None
        return str(bus)

    def _capabilities_value(self):
        """Read the optional immutable capability snapshot provider.

        Returns a fresh copy of the fixed-key dictionary or ``None``.  Provider
        errors and malformed results degrade to ``None`` so legacy views stay
        byte-for-byte unchanged.
        """
        provider = self._sources.capabilities
        if provider is None:
            return None
        try:
            raw = provider()
        except Exception:
            return None
        if raw is None:
            return None
        if hasattr(raw, 'as_dict') and callable(raw.as_dict):
            try:
                raw = raw.as_dict()
            except Exception:
                return None
        if not isinstance(raw, Mapping):
            return None
        try:
            return _copy_value(dict(raw))
        except Exception:
            return None

    # ---------- views -----------------------------------------------------
    def overview(self):
        status = self._read_status()
        link = self._read_link()
        dev = self._read_device(link)

        connected = link is not None
        bus = _attr(dev, 'bus', None) if dev is not None \
            else status.get('bus')
        virtual = bool(_attr(dev, 'virtual', False)) \
            if dev is not None else bool(status.get('virtual'))
        is_edge = bool(_attr(dev, 'is_edge', False)) \
            if dev is not None else False
        product = _attr(dev, 'product', None) if dev is not None else None
        name = _attr(dev, 'name', None) if dev is not None else None
        path = _attr(dev, 'path', None) if dev is not None else None
        if virtual:
            kind = 'virtual_usb'
        elif bus is not None and bus != '':
            kind = str(bus)
        else:
            kind = None
        device = {
            'connected': connected,
            'name': _copy_value(name),
            'path': _copy_value(path),
            'bus': _copy_value(bus),
            'virtual': virtual,
            'is_edge': is_edge,
            'product': _copy_value(product),
            'battery': _copy_value(status.get('battery')),
            'kind': kind,
        }

        error = status.get('error')
        audio_available = bool(status.get('audio', False))
        haptics_running = bool(status.get('haptics', False))
        if error:
            health = 'error'
        elif not connected:
            health = 'disconnected'
        elif audio_available and haptics_running:
            health = 'ready'
        elif audio_available:
            health = 'audio_only'
        else:
            health = 'initializing'

        audio = {
            'available': audio_available,
            'backend': _copy_value(status.get('audio_backend')),
            'monitor': bool(status.get('monitor', False)),
            'monitor_error': _copy_value(status.get('monitor_error')),
            'haptics': haptics_running,
        }
        mic = {
            'active': bool(status.get('mic', False)),
            'level': _copy_value(status.get('mic_level', 0.0)),
            'input_rms': _copy_value(status.get('mic_input_rms', 0.0)),
            'output_rms': _copy_value(status.get('mic_output_rms', 0.0)),
            'denoise': bool(status.get('mic_denoise', False)),
            'gate': bool(status.get('mic_gate', False)),
            'gate_threshold_db': _copy_value(
                status.get('mic_gate_threshold_db', -80.0)),
            'strength': _copy_value(status.get('mic_strength', 0.3)),
            'rnnoise': bool(status.get('mic_rnnoise', False)),
            'rnnoise_available': bool(
                status.get('mic_rnnoise_available', False)),
            'error': _copy_value(status.get('mic_error')),
        }
        sink = {
            'default_sink': _copy_value(
                status.get('default_sink', '') or ''),
            'is_dualsense': bool(
                status.get('default_sink_is_dualsense', False)),
            'warning': _copy_value(status.get('default_sink_warning')),
            'restored': bool(status.get('default_sink_restored', False)),
            'can_switch': bool(
                status.get('can_switch_default_sink', False)),
        }

        bridge_state = status.get('bridge', 'off')
        driver_error = status.get('bridge_driver_error')
        cleanup_errors = status.get('bridge_cleanup_errors') or []
        bridge_error = status.get('bridge_error')
        if driver_error:
            warning_kind = 'driver'
            warning_detail = driver_error
        elif cleanup_errors:
            warning_kind = 'cleanup'
            try:
                warning_detail = cleanup_errors[-1]
            except Exception:
                warning_detail = cleanup_errors
        elif bridge_error:
            warning_kind = 'error'
            warning_detail = bridge_error
        else:
            warning_kind = None
            warning_detail = None

        obs = self._call(self._sources.bridge_observe, None,
                         include_metrics=False)
        bridge_mic = None
        if isinstance(obs, Mapping):
            raw_mic = obs.get('mic')
            if isinstance(raw_mic, Mapping):
                bridge_mic = _copy_value(dict(raw_mic))
        bridge = {
            'state': _copy_value(bridge_state),
            'warning_kind': warning_kind,
            'detail': _copy_value(warning_detail),
            'mic': bridge_mic,
        }
        events = {
            'port': _copy_value(status.get('event_port')),
            'error': _copy_value(status.get('event_error')),
        }
        out = {
            'device': device,
            'health': health,
            'error': _copy_value(error),
            'audio': audio,
            'mic': mic,
            'sink': sink,
            'bridge': bridge,
            'events': events,
        }
        capabilities = self._capabilities_value()
        if capabilities is not None:
            out['capabilities'] = capabilities
        return out

    def haptics(self):
        status = self._read_status()
        link = self._read_link()
        enabled = self._config_enabled(True)
        components = self._haptics_components(status)
        running = bool(status.get('haptics', False))
        if not enabled:
            state = 'disabled'
        elif running:
            state = 'running'
        else:
            state = 'stopped'
        return {
            'enabled': enabled,
            'connected': link is not None,
            'path_kind': self._path_kind(status),
            'state': state,
            'port': components['port'],
            'error': components['error'],
            'sample_pos': components['sample_pos'],
            'stale_blocks': components['stale_blocks'],
            'server': components['server'],
            'mixer': components['mixer'],
        }

    def debug(self):
        if self._sources.legacy_debug_snapshot is not None:
            raw = self._call(self._sources.legacy_debug_snapshot, None)
            if isinstance(raw, Mapping):
                normalized = self._normalize_debug_snapshot(raw)
                capabilities = self._capabilities_value()
                if capabilities is not None:
                    normalized['capabilities'] = capabilities
                return normalized

        status = self._read_status()
        link = self._read_link()
        dev = self._read_device(link)
        state = self._normalize_state_snapshot(
            self._call(self._sources.state_snapshot, None))
        components = self._haptics_components(status)

        obs = self._call(self._sources.bridge_observe, None,
                         include_metrics=True)
        metrics = obs.get('metrics') if isinstance(obs, Mapping) else None
        if not metrics:
            bridge = _copy_value(_BRIDGE_FALLBACK)
        else:
            bridge = _copy_value(metrics)

        session_cache = [_UNSET]

        def get_session():
            if session_cache[0] is _UNSET:
                session_cache[0] = self._read_session()
            return session_cache[0]

        running_cache = [_UNSET]

        def get_bridge_running():
            if (isinstance(obs, Mapping) and 'running' in obs):
                return bool(obs.get('running'))
            if running_cache[0] is _UNSET:
                running_cache[0] = bool(
                    self._call(self._sources.bridge_running, False))
            return running_cache[0]

        calibration = self._calibration_result(
            link, dev, get_bridge_running, get_session)

        device = {
            'connected': link is not None,
            'name': _copy_value(_attr(dev, 'name', None)),
            'path': _copy_value(_attr(dev, 'path', None)),
            'bus': _copy_value(
                _attr(dev, 'bus', None) if dev is not None
                else status.get('bus')),
            'virtual': bool(_attr(dev, 'virtual', False))
            if dev is not None else bool(status.get('virtual')),
            'is_edge': bool(_attr(dev, 'is_edge', False))
            if dev is not None else False,
            'battery': _copy_value(status.get('battery')),
            'bridge': _copy_value(status.get('bridge', 'off')),
            'bridge_error': _copy_value(status.get('bridge_error')),
            'error': _copy_value(status.get('error')),
        }
        audio = {
            'backend': _copy_value(
                status.get('audio_backend', None)),
            'monitor': _copy_value(status.get('monitor', False)),
            'monitor_error': _copy_value(status.get('monitor_error')),
            'haptics': _copy_value(status.get('haptics', False)),
            'mic': _copy_value(status.get('mic', False)),
            'mic_level': _copy_value(status.get('mic_level', 0.0)),
            'mic_input_rms': _copy_value(
                status.get('mic_input_rms', 0.0)),
            'mic_output_rms': _copy_value(
                status.get('mic_output_rms', 0.0)),
            'default_sink': _copy_value(
                status.get('default_sink', '')),
            'default_sink_is_dualsense': _copy_value(
                status.get('default_sink_is_dualsense', False)),
            'sink_volume': _copy_value(status.get('sink_volume', 1.0)),
            'sink_muted': _copy_value(status.get('sink_muted', False)),
        }
        events = {
            'port': components['port'],
            'error': components['error'],
            'sample_pos': components['sample_pos'],
            'stale_blocks': components['stale_blocks'],
        }
        if components['server'] is not None:
            events['server'] = components['server']
        if components['mixer'] is not None:
            mixer = components['mixer']
            events['mixer'] = mixer
            events.update({
                'events': mixer.get('events', 0),
                'layers': mixer.get('layers', 0),
                'dropped': mixer.get('dropped_events', 0),
                'duck': mixer.get('duck', 1.0),
                'latency_p50_ms': mixer.get('latency_p50_ms'),
                'latency_p95_ms': mixer.get('latency_p95_ms'),
            })
        haptics_section = {
            'enabled': self._config_enabled(True),
            'pipeline': bool(status.get('haptics', False)),
            'profile': self._profile_list(),
        }
        out = {
            'input': state['input'],
            'output': state['output'],
            'counters': state['counters'],
            'rates': state['rates'],
            'capture': state['capture'],
            'time': state['time'],
            'device': device,
            'bridge': bridge,
            'audio': audio,
            'events': events,
            'haptics': haptics_section,
            'calibration': calibration,
        }
        capabilities = self._capabilities_value()
        if capabilities is not None:
            out['capabilities'] = capabilities
        return out

    def live(self):
        raw = self._call(self._sources.live_snapshot, None)
        state = self._normalize_state_snapshot(raw) \
            if isinstance(raw, Mapping) else \
            self._normalize_state_snapshot(None)
        status = self._read_status()
        link = self._read_link()
        return {
            'input': state['input'],
            'counters': state['counters'],
            'rates': state['rates'],
            'capture': state['capture'],
            'time': state['time'],
            'device': {
                'connected': link is not None,
                'battery': _copy_value(status.get('battery')),
            },
        }

    def input(self):
        if self._sources.legacy_debug_input is not None:
            raw = self._call(self._sources.legacy_debug_input, None)
            if isinstance(raw, Mapping):
                dev_raw = raw.get('device')
                connected = False
                if isinstance(dev_raw, Mapping):
                    connected = bool(dev_raw.get('connected', False))
                return {
                    'input': _copy_value(raw.get('input')),
                    'device': {'connected': connected},
                    'time': _copy_value(raw.get('time', 0.0)),
                }
        raw_input = self._call(self._sources.input_snapshot, None)
        link = self._read_link()
        return {
            'input': _copy_value(raw_input),
            'device': {'connected': link is not None},
            'time': self._clock_value(),
        }

    def calibration(self):
        if self._sources.legacy_calibration_availability is not None:
            raw = self._call(
                self._sources.legacy_calibration_availability, None)
            if isinstance(raw, Mapping):
                return self._normalize_calibration(raw)
        link = self._read_link()
        if link is None:
            return self._calibration_result(
                None, None, lambda: False, lambda: None)
        dev = self._read_device(link)
        session_cache = [_UNSET]
        running_cache = [_UNSET]

        def get_session():
            if session_cache[0] is _UNSET:
                session_cache[0] = self._read_session()
            return session_cache[0]

        def get_running():
            if running_cache[0] is _UNSET:
                running_cache[0] = bool(
                    self._call(self._sources.bridge_running, False))
            return running_cache[0]

        return self._calibration_result(
            link, dev, get_running, get_session)

    def telemetry(self):
        """Return the independent schema-1 latency telemetry snapshot.

        This view is separate from the six legacy views and from
        ``SCHEMA_VERSION``; it reads the optional ``telemetry`` provider at
        most once, tolerates provider errors and returns a fresh deep copy
        with every schema-1 key present.
        """
        raw = self._read_telemetry_raw()
        return self._normalize_telemetry(raw)

    # ---------- compatibility adapter for UI fakes -----------------------
    @classmethod
    def from_engine_like(cls, engine):
        """Build a projection for UI fakes/external engine-like objects.

        This adapter only reads public attributes/methods and never touches
        private ``_bridge`` state.  The real ``Engine`` must use its own
        :meth:`Engine.runtime_status` binding instead.
        """
        def read_status():
            return getattr(engine, 'status', {})

        def read_link():
            return getattr(engine, 'link', None)

        def read_device():
            link = getattr(engine, 'link', None)
            if link is None:
                return None
            return _attr(link, 'dev', None)

        def config_get(key, default=None):
            config = getattr(engine, 'config', None)
            getter = getattr(config, 'get', None)
            if not callable(getter):
                return default
            try:
                return getter(key, default)
            except TypeError:
                try:
                    return getter(key)
                except Exception:
                    return default
            except Exception:
                return default

        def profile():
            config = getattr(engine, 'config', None)
            if config is None:
                return None

            def get_value(key, default):
                getter = getattr(config, 'get', None)
                if not callable(getter):
                    return default
                try:
                    return getter(key, default)
                except TypeError:
                    try:
                        return getter(key)
                    except Exception:
                        return default
                except Exception:
                    return default

            def number(key, default):
                value = get_value(key, default)
                if isinstance(value, bool):
                    return default
                try:
                    result = float(value)
                except (TypeError, ValueError, OverflowError):
                    return default
                return result if math.isfinite(result) else default

            preset = get_value('haptic_preset', 'default')
            if preset not in ('default',):
                preset = 'default'
            return (
                preset,
                number('haptic_intensity', 1.0),
                number('haptic_low_boost', 1.0),
                number('haptic_detail_boost', 1.0),
            )

        def public_bridge():
            return getattr(engine, 'bridge', None)

        def bridge_observe(include_metrics=True):
            fn = getattr(engine, 'observe_bridge', None)
            if callable(fn):
                try:
                    return fn(include_metrics=include_metrics)
                except TypeError:
                    return fn()
            bridge = public_bridge()
            if bridge is not None:
                observe = getattr(bridge, 'observe', None)
                if callable(observe):
                    return observe(include_metrics=include_metrics)
            return None

        def bridge_running():
            value = getattr(engine, 'bridge_running', None)
            if isinstance(value, bool):
                return value
            if callable(value):
                try:
                    return bool(value())
                except Exception:
                    return False
            bridge = public_bridge()
            if bridge is not None:
                observe = getattr(bridge, 'observe', None)
                if callable(observe):
                    try:
                        obs = observe(include_metrics=False)
                    except Exception:
                        obs = None
                    if isinstance(obs, Mapping):
                        return bool(obs.get('running', False))
                return bool(getattr(bridge, 'running', False))
            return False

        def live_snapshot():
            fn = getattr(engine, 'live_snapshot', None)
            if callable(fn):
                return fn()
            debug_input = getattr(engine, 'debug_input', None)
            if callable(debug_input):
                raw = debug_input()
                if isinstance(raw, Mapping):
                    return {
                        'input': raw.get('input'),
                        'time': raw.get('time', 0.0),
                    }
            return None

        def legacy_method(name):
            def provider():
                fn = getattr(engine, name, None)
                if not callable(fn):
                    return None
                return fn()
            return provider

        def telemetry_snapshot():
            for name in ('telemetry_snapshot', 'latency_telemetry_snapshot'):
                fn = getattr(engine, name, None)
                if callable(fn):
                    return fn()
            value = getattr(engine, 'telemetry', None)
            if callable(value):
                return value()
            if isinstance(value, Mapping):
                return value
            if value is not None:
                snapshot = getattr(value, 'snapshot', None)
                if callable(snapshot):
                    return snapshot()
            telemetry = getattr(engine, 'latency_telemetry', None)
            if isinstance(telemetry, Mapping):
                return telemetry
            if telemetry is not None:
                snapshot = getattr(telemetry, 'snapshot', None)
                if callable(snapshot):
                    return snapshot()
            return None

        def capabilities_snapshot():
            for name in ('device_capabilities', 'capabilities_snapshot'):
                value = getattr(engine, name, None)
                if callable(value):
                    try:
                        return value()
                    except Exception:
                        return None
                if value is not None:
                    return value
            value = getattr(engine, 'capabilities', None)
            if callable(value):
                try:
                    return value()
                except Exception:
                    return None
            if value is not None:
                return value
            return None

        sources = RuntimeSources(
            status=read_status,
            link=read_link,
            device=read_device,
            config_get=config_get,
            profile=profile,
            bridge_observe=bridge_observe,
            bridge_running=bridge_running,
            live_snapshot=live_snapshot,
            calibration_session=lambda: getattr(
                engine, 'calibration_session', None),
            legacy_haptic_status=legacy_method('haptic_status'),
            legacy_debug_snapshot=legacy_method('debug_snapshot'),
            legacy_debug_input=legacy_method('debug_input'),
            legacy_calibration_availability=legacy_method(
                'calibration_availability'),
            telemetry=telemetry_snapshot,
            capabilities=capabilities_snapshot,
        )
        return cls(sources)
