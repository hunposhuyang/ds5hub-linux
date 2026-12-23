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

    def get(self, key, default=None):
        with self.lock:
            return self.data.get(key, DEFAULTS.get(key, default))

    def set(self, key, value, save=True):
        with self.lock:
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
            previous = self.data.copy()
            self.data.update(values)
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
