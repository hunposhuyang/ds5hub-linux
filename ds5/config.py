"""Settings store: a flat JSON dict with defaults, saved under XDG config."""
import copy
import json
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
    'speaker_preamp': 4,               # hardware step 0..7 (audio_control2 bits 0-2, not %/dB)
    'speaker_output': '扬声器',        # 扬声器 | 耳机
    # mic
    'mic_denoise': True,
    'mic_rnnoise': True,               # independent RNNoise stage (librnnoise)
    'mic_denoise_strength': 0.6,       # dimensionless 0..1 (not %/dB)
    'mic_gate_threshold_db': -38.0,    # dBFS -80..-10; -80 disables the gate
    # ui: closing the window hides it to the tray and keeps running in background
    'minimize_to_tray': False,
}

CONFIG_DIR = os.path.join(os.environ.get('XDG_CONFIG_HOME', os.path.expanduser('~/.config')), 'dualsense-linux')
CONFIG_PATH = os.path.join(CONFIG_DIR, 'config.json')


class Config:
    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self.lock = threading.RLock()
        self.data = copy.deepcopy(DEFAULTS)
        self.load()

    def load(self):
        try:
            with open(self.path, encoding='utf-8') as f:
                stored = json.load(f)
            if isinstance(stored, dict):
                for k, v in stored.items():
                    if k in DEFAULTS:
                        self.data[k] = v
        except (OSError, ValueError):
            pass

    def save(self):
        target = os.path.abspath(self.path)
        directory = os.path.dirname(target)
        os.makedirs(directory, exist_ok=True)
        with self.lock:
            fd, tmp = tempfile.mkstemp(
                prefix='.dualsense-config-', suffix='.tmp', dir=directory)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(self.data, f, ensure_ascii=False, indent=2)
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
            self.data[key] = value
        if save:
            self.save()

    def update(self, values, save=True):
        with self.lock:
            self.data.update(values)
        if save:
            self.save()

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
