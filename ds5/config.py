"""Settings store: a flat JSON dict with defaults, saved under XDG config."""
import copy
import json
import math
import os
import tempfile
import threading

DEFAULTS = {
    # transport
    'connection': 'auto',            # auto | usb | bt
    'bridge_auto': True,             # manage the Bluetooth -> virtual USB bridge inside the app
    # software grip haptics: system-audio -> grip DSP and the local event
    # layer; native game vibration / native audio haptics are unaffected
    'haptics_enabled': True,
    # speaker (hardware route/volume; audio follows the system output device)
    'speaker_enabled': True,
    'speaker_volume': 70,              # percent 0..100 (not dB), maps to hardware volume
    'speaker_preamp': 6,               # hardware step 0..7 (audio_control2 bits 0-2, not %/dB)
    'speaker_output': '扬声器',        # 扬声器 | 耳机
    # mic
    'mic_denoise': True,
    'mic_rnnoise': True,               # independent RNNoise stage (librnnoise)
    'mic_denoise_strength': 0.3,       # dimensionless 0..1 (not %/dB)
    'mic_gate_threshold_db': -55.0,    # dBFS -80..-10; -80 disables the gate
    # haptic experience: default profile plus measurable macro knobs
    'haptic_preset': 'default',        # only 'default' until data-backed presets exist
    'haptic_intensity': 1.0,           # output gain 0.0..1.5
    'haptic_low_boost': 1.0,           # band-0 gain multiplier 0.0..2.0
    'haptic_detail_boost': 1.0,        # band-1/2 gain multiplier 0.0..2.0
    # ui: closing the window hides it to the tray and keeps running in background
    'minimize_to_tray': False,
}

# Opt-in settings: every default preserves the v0.3.8 behaviour.  These keys
# are kept separate from DEFAULTS so the default saved file stays unchanged.
OPT_IN_DEFAULTS = {
    'waveform_bus_enabled': False,
    'haptic_waveform_enabled': False,
    'event_scheduler_enabled': False,
    'latency_telemetry_enabled': False,
    'speaker_cue_enabled': False,
    'speaker_sync_enabled': False,
    'haptic_compensation_enabled': False,
    'haptic_compensation_allow_firmware_mismatch': False,
    'device_capabilities_enabled': False,
    'bt_haptics_downsampler': 'legacy',
    'bt_haptics_dither': 'none',
    'bt_haptics_noise_shaping': 'none',
    'control_arbiter_mode': 'off',
    'audio_capture_backend': 'legacy',
    'speaker_sync_target': 'auto',
    'haptic_compensation_profile': 'auto',
    'bt_haptic_silence_level': 255,
    'bt_stream_latency_byte': 32,
    'bt_max_pending_packets': 3,
    'bt_iso_out_queue_max': 4,
    'audio_output_latency_ms': 20,
    'audio_capture_latency_ms': 20,
    'audio_capture_process_time_ms': 10,
    'speaker_cue_delay_ms': 0,
    'haptic_asset_max_file_bytes': 16777216,
    'haptic_asset_cache_bytes': 33554432,
    'haptic_asset_max_files': 256,
    'haptic_waveform_max_voices': 8,
    'haptic_waveform_seed': 0,
    'haptic_asset_max_duration_s': 30.0,
    'haptic_compensation_max_boost_db': 6.0,
    'haptic_compensation_headroom_db': 3.0,
    'audio_capture_sink': '',
    'haptic_assets_dir': '',
}

# Descriptor per opt-in key.  The key set matches OPT_IN_DEFAULTS exactly.
CONFIG_SCHEMA = {
    'waveform_bus_enabled': {'type': 'bool', 'default': False},
    'haptic_waveform_enabled': {'type': 'bool', 'default': False},
    'event_scheduler_enabled': {'type': 'bool', 'default': False},
    'latency_telemetry_enabled': {'type': 'bool', 'default': False},
    'speaker_cue_enabled': {'type': 'bool', 'default': False},
    'speaker_sync_enabled': {'type': 'bool', 'default': False},
    'haptic_compensation_enabled': {'type': 'bool', 'default': False},
    'haptic_compensation_allow_firmware_mismatch': {
        'type': 'bool', 'default': False},
    'device_capabilities_enabled': {'type': 'bool', 'default': False},
    'bt_haptics_downsampler': {
        'type': 'enum', 'default': 'legacy', 'values': ('legacy', 'quality')},
    'bt_haptics_dither': {
        'type': 'enum', 'default': 'none', 'values': ('none', 'tpdf')},
    'bt_haptics_noise_shaping': {
        'type': 'enum', 'default': 'none', 'values': ('none', 'first_order')},
    'control_arbiter_mode': {
        'type': 'enum', 'default': 'off',
        'values': ('off', 'observe', 'enforce')},
    'audio_capture_backend': {
        'type': 'enum', 'default': 'legacy',
        'values': ('legacy', 'auto', 'pulse', 'pipewire')},
    'speaker_sync_target': {
        'type': 'enum', 'default': 'auto',
        'values': ('auto', 'speaker', 'haptic')},
    'haptic_compensation_profile': {
        'type': 'enum', 'default': 'auto', 'values': ('auto', 'none')},
    'bt_haptic_silence_level': {
        'type': 'int', 'default': 255, 'min': 0, 'max': 32767},
    'bt_stream_latency_byte': {
        'type': 'int', 'default': 32, 'values': (16, 32, 64)},
    'bt_max_pending_packets': {
        'type': 'int', 'default': 3, 'min': 1, 'max': 8},
    'bt_iso_out_queue_max': {
        'type': 'int', 'default': 4, 'min': 1, 'max': 16},
    'audio_output_latency_ms': {
        'type': 'int', 'default': 20, 'min': 2, 'max': 1000},
    'audio_capture_latency_ms': {
        'type': 'int', 'default': 20, 'min': 2, 'max': 1000},
    'audio_capture_process_time_ms': {
        'type': 'int', 'default': 10, 'min': 1, 'max': 100},
    'speaker_cue_delay_ms': {
        'type': 'int', 'default': 0, 'min': 0, 'max': 200},
    'haptic_asset_max_file_bytes': {
        'type': 'int', 'default': 16777216,
        'min': 65536, 'max': 134217728},
    'haptic_asset_cache_bytes': {
        'type': 'int', 'default': 33554432,
        'min': 1048576, 'max': 268435456},
    'haptic_asset_max_files': {
        'type': 'int', 'default': 256, 'min': 1, 'max': 4096},
    'haptic_waveform_max_voices': {
        'type': 'int', 'default': 8, 'min': 1, 'max': 8},
    'haptic_waveform_seed': {
        'type': 'int', 'default': 0, 'min': 0, 'max': 4294967295},
    'haptic_asset_max_duration_s': {
        'type': 'float', 'default': 30.0, 'min': 0.05, 'max': 120.0},
    'haptic_compensation_max_boost_db': {
        'type': 'float', 'default': 6.0, 'min': 0.0, 'max': 12.0},
    'haptic_compensation_headroom_db': {
        'type': 'float', 'default': 3.0, 'min': 0.0, 'max': 12.0},
    'audio_capture_sink': {
        'type': 'str', 'default': '', 'kind': 'node_name', 'max_length': 256},
    'haptic_assets_dir': {
        'type': 'str', 'default': '', 'kind': 'path', 'max_length': 4096},
}

APP_DIR_NAME = 'ds5hub-linux'
LEGACY_DIR_NAME = 'dualsense-linux'


def _config_base():
    raw = os.environ.get('XDG_CONFIG_HOME')
    if raw and isinstance(raw, str) and os.path.isabs(raw) and '..' not in raw:
        if not any(ord(ch) < 0x20 or 0x7f <= ord(ch) <= 0x9f for ch in raw):
            return raw
    return os.path.expanduser('~/.config')


def _config_dir():
    return os.path.join(_config_base(), APP_DIR_NAME)


def _legacy_config_dir():
    return os.path.join(_config_base(), LEGACY_DIR_NAME)


CONFIG_DIR = _config_dir()
CONFIG_PATH = os.path.join(CONFIG_DIR, 'config.json')
LEGACY_CONFIG_PATH = os.path.join(_legacy_config_dir(), 'config.json')


def _reject_json_constant(value):
    raise ValueError(f'unsupported JSON constant: {value}')


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _sanitize_value(key, value):
    default = DEFAULTS[key]
    if key == 'connection':
        return value if value in ('auto', 'usb', 'bt') else default
    if key in ('bridge_auto', 'haptics_enabled', 'speaker_enabled',
               'mic_denoise', 'mic_rnnoise', 'minimize_to_tray'):
        return value if isinstance(value, bool) else default
    if key == 'haptic_preset':
        return value if value in ('default',) else default
    if key in ('haptic_intensity', 'haptic_low_boost', 'haptic_detail_boost'):
        number = _finite_number(value)
        if number is None:
            return default
        hi = 1.5 if key == 'haptic_intensity' else 2.0
        return max(0.0, min(hi, number))
    if key == 'speaker_volume':
        number = _finite_number(value)
        if number is None:
            return default
        return max(0, min(100, int(round(number))))
    if key == 'speaker_preamp':
        number = _finite_number(value)
        if number is None:
            return default
        return max(0, min(7, int(round(number))))
    if key == 'speaker_output':
        return value if value in ('扬声器', '耳机') else default
    if key == 'mic_denoise_strength':
        number = _finite_number(value)
        if number is None:
            return default
        return max(0.0, min(1.0, number))
    if key == 'mic_gate_threshold_db':
        number = _finite_number(value)
        if number is None:
            return default
        return max(-80.0, min(-10.0, number))
    return default


def _has_control_char(text):
    # Control characters plus Unicode surrogate code points: lone surrogates
    # cannot be encoded when saving the JSON file.
    return any(ord(ch) < 0x20 or 0x7f <= ord(ch) <= 0x9f
               or 0xd800 <= ord(ch) <= 0xdfff for ch in text)


def _sanitize_opt_in_str(spec, value):
    if not isinstance(value, str):
        return spec.get('default', '')
    if _has_control_char(value):
        return spec.get('default', '')
    if spec.get('kind') == 'node_name':
        name = value.strip()
        limit = spec.get('max_length', 256)
        if not name or len(name) > limit or name.startswith('-'):
            return spec.get('default', '')
        return name
    if spec.get('kind') == 'path':
        limit = spec.get('max_length', 4096)
        if not value or len(value) > limit:
            return spec.get('default', '')
        if not (value == '~' or value.startswith('~/')
                or os.path.isabs(value)):
            return spec.get('default', '')
        return value
    return spec.get('default', '')


def _sanitize_opt_in_value(key, value):
    """Sanitize an opt-in schema key; unknown keys fall back to None."""
    spec = CONFIG_SCHEMA.get(key)
    if spec is None:
        return OPT_IN_DEFAULTS.get(key)
    default = spec.get('default', OPT_IN_DEFAULTS.get(key))
    kind = spec.get('type')
    if kind == 'bool':
        return value if isinstance(value, bool) else default
    if kind == 'enum':
        return (value if isinstance(value, str)
                and value in spec.get('values', ()) else default)
    if kind == 'int':
        number = _finite_number(value)
        if number is None:
            return default
        rounded = int(round(number))
        if 'values' in spec:
            return rounded if rounded in spec['values'] else default
        return max(spec['min'], min(spec['max'], rounded))
    if kind == 'float':
        number = _finite_number(value)
        if number is None:
            return default
        return max(spec['min'], min(spec['max'], number))
    if kind == 'str':
        return _sanitize_opt_in_str(spec, value)
    return default


class Config:
    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self.lock = threading.RLock()
        self.data = copy.deepcopy(DEFAULTS)
        self.load()

    def _uses_default_path(self):
        try:
            return (os.path.abspath(self.path)
                    == os.path.abspath(CONFIG_PATH))
        except (OSError, TypeError, ValueError):
            return False

    def load(self):
        candidates = [self.path]
        if not os.path.exists(self.path) and self._uses_default_path():
            # Seamless upgrade from the old dualsense-linux config directory.
            candidates.append(LEGACY_CONFIG_PATH)
        for index, path in enumerate(candidates):
            try:
                with open(path, encoding='utf-8') as f:
                    stored = json.load(f, parse_constant=_reject_json_constant)
            except (OSError, ValueError, RecursionError):
                continue
            if isinstance(stored, dict):
                with self.lock:
                    for k, v in stored.items():
                        if k in DEFAULTS:
                            self.data[k] = _sanitize_value(k, v)
                        elif k in OPT_IN_DEFAULTS:
                            self.data[k] = _sanitize_opt_in_value(k, v)
                if index > 0:
                    # Copy the legacy settings into the new location; keep the
                    # old file as a read-only rollback backup.
                    try:
                        self.save()
                    except OSError:
                        pass
            return

    def save(self):
        target = os.path.abspath(self.path)
        directory = os.path.dirname(target)
        os.makedirs(directory, exist_ok=True)
        with self.lock:
            fd, tmp = tempfile.mkstemp(
                prefix='.ds5hub-config-', suffix='.tmp', dir=directory)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(self.data, f, ensure_ascii=False, indent=2,
                              allow_nan=False)
                os.replace(tmp, target)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    def sanitize(self, key, value):
        if key in DEFAULTS:
            return _sanitize_value(key, value)
        if key in OPT_IN_DEFAULTS:
            return _sanitize_opt_in_value(key, value)
        return value

    def get(self, key, default=None):
        with self.lock:
            if key in self.data:
                return self.data[key]
            if key in DEFAULTS:
                return DEFAULTS[key]
            if key in OPT_IN_DEFAULTS:
                return OPT_IN_DEFAULTS[key]
            return default

    def set(self, key, value, save=True):
        with self.lock:
            if key in OPT_IN_DEFAULTS:
                value = _sanitize_opt_in_value(key, value)
            missing = object()
            old = self.data.get(key, missing)
            self.data[key] = value
            if save:
                try:
                    self.save()
                except BaseException:
                    if old is missing:
                        self.data.pop(key, None)
                    else:
                        self.data[key] = old
                    raise

    def update(self, values, save=True):
        with self.lock:
            prepared = {}
            for k, v in dict(values).items():
                if k in OPT_IN_DEFAULTS:
                    v = _sanitize_opt_in_value(k, v)
                prepared[k] = v
            previous = self.data.copy()
            self.data.update(prepared)
            if save:
                try:
                    self.save()
                except BaseException:
                    self.data.clear()
                    self.data.update(previous)
                    raise

    def reset(self):
        """Restore all defaults and persist them atomically."""
        with self.lock:
            previous = copy.deepcopy(self.data)
            self.data.clear()
            self.data.update(copy.deepcopy(DEFAULTS))
            try:
                self.save()
            except BaseException:
                self.data.clear()
                self.data.update(previous)
                raise

    def subscribe(self, fn):
        self._subs = getattr(self, '_subs', [])
        self._subs.append(fn)

    def notify(self):
        for fn in getattr(self, '_subs', []):
            try:
                fn(self.data)
            except Exception:
                pass
