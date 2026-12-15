"""Settings store: a flat JSON dict with defaults, saved under XDG config."""
import copy
import json
import os
import threading

DEFAULTS = {
    # transport
    'connection': 'auto',            # auto | usb | bt | bt-virtual
    'bridge_auto': True,             # manage the Bluetooth -> virtual USB bridge inside the app
    # haptics
    'haptics_enabled': True,
    'haptic_style': '标准',           # 标准 | 电影 | 音乐
    'grip_profile': '均衡',           # 均衡 | 细节丰富 | 干净 | 细腻
    'trigger_profile': '均衡冲击',     # 均衡冲击 | 载具摩擦
    'grip_gain': 1.0,
    'trigger_gain': 1.0,
    'grip_left_gain': 1.0,
    'grip_right_gain': 1.0,
    'trigger_left_gain': 1.0,
    'trigger_right_gain': 1.0,
    'swap_grips': False,
    'voice_gate': True,
    'trigger_press_gate': True,
    'haptic_source': '系统混音',       # 系统混音 | 手柄扬声器
    # adaptive triggers
    'triggers_enabled': True,
    'trig_preset_L': '声音震动',
    'trig_preset_R': '声音震动',
    'trig_start_L': 0, 'trig_start_R': 0,
    'trig_strength_L': 5, 'trig_strength_R': 5,
    'trig_end_L': 60, 'trig_end_R': 60,
    'trig_freq_L': 20, 'trig_freq_R': 20,
    # speaker (hardware route/volume; audio follows the system output device)
    'speaker_enabled': True,
    'speaker_volume': 70,              # 0..100
    'speaker_preamp': 4,               # 0..7
    'speaker_output': '扬声器',        # 扬声器 | 耳机
    # mic
    'mic_denoise': True,
    'mic_denoise_strength': 0.6,       # 0..1
    'mic_gate_threshold_db': -38.0,    # dBFS, -80 disables the gate
    'mic_gain': 1.0,
    # input shaping
    'stick_dz_L': 0, 'stick_dz_R': 0,  # percent 0..200 (100 = default kernel deadzone)
    'touchpad_enabled': True,
    'rumble_enabled': True,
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
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + '.tmp'
        with self.lock:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)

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

    def subscribe(self, fn):
        self._subs = getattr(self, '_subs', [])
        self._subs.append(fn)

    def notify(self):
        for fn in getattr(self, '_subs', []):
            try:
                fn(self.data)
            except Exception:
                pass
