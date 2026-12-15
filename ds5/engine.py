"""Runtime: one DualSense, haptics pipeline, triggers, speaker, mic."""
import fcntl
import os
import threading
import time

import numpy as np

from . import config as cfgmod
from . import hidproto, triggers
from .device import HidDevice, enumerate_devices, evdev_nodes_for, find_device

RATE = 48000
HOP = 480
SPEAKER_MODES = ('关闭', '全部游戏声', '特殊事件')


class PadLink:
    """Owns the hidraw handle and writes output reports to the controller."""

    def __init__(self, dev: HidDevice):
        self.dev = dev
        self.dev.open(nonblocking=False)
        self.lock = threading.Lock()
        self.seq = 0
        self.battery = None
        self.l2 = 0.0
        self.r2 = 0.0
        self.stop = threading.Event()
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()

    def _read_loop(self):
        while not self.stop.is_set():
            try:
                r = self.dev.read_report(size=78 if self.dev.bus == 'bt' else 64, timeout_ms=40)
            except OSError:
                self.stop.set()
                return
            if not r:
                continue
            try:
                inp = hidproto.parse_input_bt(r) if self.dev.bus == 'bt' else hidproto.parse_input_usb(r)
            except Exception:
                continue
            if inp:
                self.l2 = inp.get('l2', self.l2)
                self.r2 = inp.get('r2', self.r2)
                if inp.get('battery'):
                    self.battery = inp['battery']

    def write(self, data):
        with self.lock:
            try:
                self.dev.write_report(data)
                return True
            except OSError:
                return False

    def send_output(self, **fields):
        if self.dev.bus == 'bt':
            self.seq = (self.seq + 1) & 0x0F
            rep = hidproto.bt_output(self.seq, **fields)
        else:
            rep = hidproto.usb_output(**fields)
        return self.write(rep)

    def close(self):
        self.stop.set()
        try:
            self.reader.join(0.3)
        finally:
            self.dev.close()


class Engine:
    def __init__(self, config: cfgmod.Config, manage_bridge=True):
        self.config = config
        self.manage_bridge = bool(manage_bridge)
        self.link = None
        self.running = threading.Event()
        self.state_lock = threading.Lock()
        self.status = {'device': None, 'bus': None, 'virtual': False, 'battery': None, 'haptics': False,
                       'mic': False, 'audio': False, 'error': None,
                       'bridge': 'off', 'bridge_error': None}
        self._bridge = None
        self._bridge_retry_at = 0.0
        self._engine = None
        self._dsp_sig = None
        self._gate = None
        self._gate_sig = None
        self._safety = None
        self._out = None
        self._tap = None
        self._mic = None
        self._last_trigger_write = 0.0
        self._trigger_state = (None, None)
        self._sound_amp = 0.0
        self._levels = {'in_rms': 0.0, 'haptic': 0.0}
        self._event_gate = None
        self._speaker_sig = None
        self._shaper = None
        self._shaper_sig = None
        self._card = None
        self._sink = None
        self._using_pw = False
        self._default_sink = ''
        self._tap_channels = 2
        self._tap_lock = threading.Lock()
        self._sink_vol = 1.0
        self._sink_mute = False
        self._haptic_comp = 1.0
        self._vol_check_at = 0.0
        self._tap_check_at = 0.0
        self._audio_retry_at = 0.0
        self._mic_retry_at = 0.0

    # ---------- lifecycle ----------
    def start(self):
        if self.running.is_set():
            return True
        lock_dir = os.environ.get('XDG_RUNTIME_DIR') or '/tmp'
        self._lock_path = os.path.join(lock_dir, f'dualsense-linux-engine-{os.getuid()}.lock')
        try:
            self._lock_fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                os.close(self._lock_fd)
            except Exception:
                pass
            self._lock_fd = None
            self.status['error'] = '另一个 DualSense 引擎实例正在运行'
            return False
        except OSError:
            self._lock_fd = None
        self.running.set()
        threading.Thread(target=self._run, daemon=True).start()
        if self.manage_bridge:
            threading.Thread(target=self._bridge_loop, daemon=True).start()
        return True

    def _release_lock(self):
        fd = getattr(self, '_lock_fd', None)
        self._lock_fd = None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def stop(self):
        self.running.clear()
        if self._bridge is not None:
            try:
                self._bridge.stop()
            except Exception:
                pass
            self._bridge = None
            self.status['bridge'] = 'off'
        self._teardown_pipeline()
        if self.link is not None:
            try:
                self._apply_triggers(force_off=True)
            except Exception:
                pass
            self.link.close()
            self.link = None
        self._release_lock()

    def _bridge_auto_on(self):
        return self.manage_bridge and bool(self.config.get('bridge_auto'))

    def _bridge_loop(self):
        from .bridge import Bridge
        while self.running.is_set():
            want = self._bridge_auto_on()
            usb_phys = any(d.bus == 'usb' and not d.virtual for d in enumerate_devices())
            bt = find_device('bt')
            b = self._bridge
            if b is not None and b.running:
                if not want or usb_phys or bt is None:
                    b.stop()
                    self._bridge = None
                    self.status['bridge'] = 'usb' if usb_phys else 'off'
            elif want and not usb_phys and bt is not None and time.monotonic() >= self._bridge_retry_at:
                if b is None:
                    b = Bridge()
                    self._bridge = b
                if b.start():
                    self.status['bridge'] = 'running'
                    self.status['bridge_error'] = None
                else:
                    self.status['bridge'] = 'error'
                    self.status['bridge_error'] = b.error
                    self._bridge_retry_at = time.monotonic() + 5.0
            elif not want or usb_phys:
                self.status['bridge'] = 'usb' if usb_phys else 'off'
            time.sleep(1.0)

    def _pick_device(self, timeout):
        want = self.config.get('connection')
        deadline = time.monotonic() + timeout
        while self.running.is_set() and time.monotonic() < deadline:
            devs = enumerate_devices()
            usb = [d for d in devs if d.bus == 'usb']
            bt = [d for d in devs if d.bus == 'bt']
            if want == 'usb':
                pick = usb[0] if usb else None
            elif want == 'bt':
                pick = bt[0] if bt else None
            else:
                # prefer the physical USB pad, then the virtual USB bridge;
                # raw BT is only used when the bridge is disabled
                cands = sorted(usb, key=lambda d: d.virtual)
                if not cands and not self._bridge_auto_on():
                    cands = bt
                pick = cands[0] if cands else None
            if pick is not None:
                return pick
            time.sleep(0.4)
        return None

    def _run(self):
        while self.running.is_set():
            dev = self._pick_device(timeout=5)
            if dev is None:
                continue
            try:
                self.link = PadLink(dev)
            except OSError as exc:
                self.status['error'] = str(exc)
                time.sleep(1.0)
                continue
            self.status.update(device=dev.path, bus=dev.bus, virtual=dev.virtual, error=None)
            self._trigger_state = (None, None)
            self._speaker_sig = None
            try:
                self._setup_pipeline(dev)
                while self.running.is_set() and not self.link.stop.is_set():
                    self._tick()
                    time.sleep(0.02)
            except Exception as exc:
                self.status['error'] = f'{type(exc).__name__}: {exc}'
            finally:
                self._teardown_pipeline()
                if self.link is not None:
                    try:
                        self._apply_triggers(force_off=True)
                    except Exception:
                        pass
                    self.link.close()
                    self.link = None
                self.status.update(device=None, haptics=False, mic=False, audio=False)
            time.sleep(0.5)

    # ---------- pipeline ----------
    def _make_dsp(self):
        from .dsp import HapticEngine
        self._engine = HapticEngine(
            grip=self.config.get('grip_profile'),
            trigger=self.config.get('trigger_profile'),
            grip_gain=float(self.config.get('grip_gain')),
            trigger_gain=float(self.config.get('trigger_gain')),
            style=self.config.get('haptic_style'))
        self._dsp_sig = (self.config.get('grip_profile'), self.config.get('trigger_profile'),
                         self.config.get('haptic_style'))

    def _make_gate(self):
        from .gates import GameSoundGate, VoiceGate
        self._event_gate = GameSoundGate()
        if self.config.get('voice_gate'):
            try:
                self._gate = VoiceGate()
                self._gate_sig = 'voice'
            except Exception as exc:
                self._gate = None
                self.status['error'] = f'voice gate: {exc}'
        else:
            self._gate = None
            self._gate_sig = 'off'

    def _setup_pipeline(self, dev):
        from .safety import SpeakerSafety
        self._make_dsp()
        self._make_gate()
        self._safety = SpeakerSafety(headset=self.config.get('speaker_output') == '耳机',
                                     edge=dev.is_edge)
        self._apply_triggers(force=True)
        self._apply_speaker()
        self._open_audio(dev)
        self._sync_mic()
        self._sync_shaper()

    def _open_audio(self, dev):
        try:
            from .audio import (AlsaOut, PwOut, list_dualsense_cards, find_sink_for_card,
                                MonitorTap, pactl_default_sink)
            card = None
            try:
                cards = list_dualsense_cards()
                want_virtual = bool(getattr(dev, 'virtual', False))
                cands = [c for c in cards if ('vhci' in str(c.get('device_path', ''))) == want_virtual]
                if not cands:
                    cands = cards
                card = sorted(cands, key=lambda c: c['index'])[0] if cands else None
            except Exception:
                card = None
            self._card = card
            sink = None
            if card is not None:
                try:
                    sink = find_sink_for_card(card.get('id'))
                except Exception:
                    sink = None
            self._sink = sink
            self._using_pw = False
            out = None
            if sink:
                try:
                    out = PwOut(sink)
                    out.open()
                    self._using_pw = True
                except Exception:
                    out = None
            if out is None:
                out = AlsaOut(card=card['index'] if card else None)
                out.open()
                self._sink = None
            if sink:
                from .audio import _run_cmd
                _run_cmd(['pactl', 'set-sink-volume', sink, '100%'], timeout=2.0)
            self._out = out
            self.status['audio'] = True
            self._vol_check_at = 0.0
            self._tap_check_at = 0.0
            if str(self.status.get('error', '')).startswith('audio:'):
                self.status['error'] = None
            self._swap_tap(self._build_tap())
            if not any(t.name == 'ds5-audio' for t in threading.enumerate()):
                pass
            if not getattr(self, '_audio_thread', None) or not self._audio_thread.is_alive():
                self._audio_thread = threading.Thread(target=self._audio_loop, daemon=True,
                                                     name='ds5-audio')
                self._audio_thread.start()
            self.status['haptics'] = True
            self._audio_retry_at = 0.0
            return True
        except Exception as exc:
            self.status['error'] = f'audio: {exc}'
            self.status['audio'] = False
            self.status['haptics'] = False
            self._out = None
            self._audio_retry_at = time.monotonic() + 1.0
            return False

    def _build_tap(self):
        from .audio import MonitorTap, pactl_default_sink
        default = pactl_default_sink() or ''
        self._default_sink = default
        if self._sink and default == self._sink:
            tap = MonitorTap(source=default + '.monitor', channels=4)
            channels = 4
        else:
            tap = MonitorTap()
            channels = 2
        tap.start()
        self._tap_channels = channels
        return tap

    def _swap_tap(self, tap):
        with self._tap_lock:
            old = self._tap
            self._tap = tap
        if old is not None and old is not tap:
            try:
                old.close()
            except Exception:
                pass

    def _refresh_tap_if_needed(self):
        from .audio import pactl_default_sink
        default = pactl_default_sink() or ''
        want_4 = bool(self._sink and default == self._sink)
        have_4 = (self._tap_channels == 4)
        if default != self._default_sink or want_4 != have_4:
            try:
                self._swap_tap(self._build_tap())
            except Exception as exc:
                self.status['error'] = f'tap: {exc}'

    def _refresh_sink_volume(self):
        if not (self._using_pw and self._sink):
            self._haptic_comp = 1.0
            return
        try:
            from .audio import sink_volume
            self._sink_vol, self._sink_mute = sink_volume(self._sink)
            gain = max(0.05, float(self._sink_vol)) ** 3  # PulseAudio cubic volume law
            self._haptic_comp = max(1.0, min(8.0, 1.0 / gain))
        except Exception:
            self._haptic_comp = 1.0

    def _shaper_settings(self):
        return {
            'stick_dz_L': self.config.get('stick_dz_L'),
            'stick_dz_R': self.config.get('stick_dz_R'),
            'touchpad_enabled': self.config.get('touchpad_enabled'),
            'rumble_enabled': self.config.get('rumble_enabled'),
        }

    def _sync_shaper(self):
        if self.link is None:
            return
        settings = self._shaper_settings()
        sig = tuple(sorted(settings.items()))
        if self._shaper is not None:
            if sig != self._shaper_sig:
                try:
                    self._shaper.update(settings)
                    self._shaper_sig = sig
                except Exception as exc:
                    self.status['error'] = f'shaper: {exc}'
            return
        try:
            from .inputshape import InputShaper
            nodes = evdev_nodes_for(self.link.dev)
            pad = None
            touch = None
            for name, path in nodes.items():
                if 'Motion Sensors' in name or 'Headset Jack' in name:
                    continue
                if 'Touchpad' in name:
                    touch = path
                elif pad is None:
                    pad = path
            if pad is None:
                return
            self._shaper = InputShaper(settings, pad_path=pad, touchpad_path=touch)
            self._shaper.start()
            self._shaper_sig = sig
        except Exception as exc:
            self._shaper = None
            self.status['error'] = f'shaper: {exc}'

    def _teardown_pipeline(self):
        if self._shaper is not None:
            try:
                self._shaper.stop()
            except Exception:
                pass
            self._shaper = None
            self._shaper_sig = None
        with self._tap_lock:
            tap, self._tap = self._tap, None
        for closer in (tap, self._out):
            if closer is not None:
                try:
                    closer.close()
                except Exception:
                    pass
        self._out = None
        self._sink = None
        self._using_pw = False
        self._tap_channels = 2
        self._audio_thread = None
        if self._mic is not None:
            try:
                self._mic.stop()
            except Exception:
                pass
            self._mic = None

    def _sync_mic(self):
        want = bool(self.config.get('mic_denoise'))
        if self._mic is not None:
            try:
                self._mic.denoise.set_strength(float(self.config.get('mic_denoise_strength')))
                self._mic.set_threshold_db(float(self.config.get('mic_gate_threshold_db')))
                self._mic.denoise.set_enabled(want)
            except Exception:
                pass
            if not want:
                try:
                    self._mic.stop()
                except Exception:
                    pass
                self._mic = None
                self.status['mic'] = False
            return
        if not want or self.link is None:
            self.status['mic'] = False
            return
        now = time.monotonic()
        if now < getattr(self, '_mic_retry_at', 0.0):
            return
        try:
            from .mic import MicBridge
            source = None
            card = getattr(self, '_card', None)
            if card is not None:
                try:
                    from .audio import find_source_for_card
                    source = find_source_for_card(card.get('id'))
                except Exception:
                    source = None
            self._mic = MicBridge(source=source,
                                  strength=float(self.config.get('mic_denoise_strength')),
                                  threshold_db=float(self.config.get('mic_gate_threshold_db')))
            self._mic.start()
            self.status['mic'] = True
        except Exception as exc:
            self._mic = None
            self.status['mic'] = False
            self.status['error'] = f'mic: {exc}'
            self._mic_retry_at = time.monotonic() + 1.5

    def _audio_loop(self):
        while self.running.is_set():
            if self.link is None or self.link.stop.is_set():
                return
            with self._tap_lock:
                tap = self._tap
            if tap is None:
                time.sleep(0.02)
                continue
            try:
                block = tap.read(HOP, timeout=0.06)
            except Exception as exc:
                self.status['error'] = f'tap: {exc}'
                time.sleep(0.1)
                continue
            try:
                self._process_block(block)
            except Exception as exc:
                self.status['error'] = f'dsp: {exc}'
                time.sleep(0.01)

    def _process_block(self, block):
        left = block[:, 0].astype(np.float64)
        right = block[:, 1].astype(np.float64)
        n = len(left)
        rms = float(np.sqrt(np.mean(left * left + right * right) / 2.0)) if n else 0.0
        self._levels['in_rms'] = rms
        if not self.config.get('haptics_enabled'):
            wl = wr = np.zeros(HOP, np.float32)
            tl = tr = 0.0
        else:
            press = (self.link.l2, self.link.r2) if self.config.get('trigger_press_gate') else (0.0, 0.0)
            wl, wr, (tl, tr) = self._engine.process(left, right, trigger_pressed=press)
            if self._gate is not None:
                g = self._gate.gain(wl, wr, self._engine.impact)
                wl = wl * g
                wr = wr * g
        if self.config.get('swap_grips'):
            wl, wr = wr, wl
        wl = wl * float(self.config.get('grip_left_gain'))
        wr = wr * float(self.config.get('grip_right_gain'))
        if self._using_pw:
            comp = 1.0 if self._sink_mute else self._haptic_comp
        self._sound_amp = float(max(tl, tr))
        self._levels['haptic'] = float(max(np.max(np.abs(wl)), np.max(np.abs(wr)))) if len(wl) else 0.0
        speaker = None
        mode = self.config.get('speaker_mode')
        dualsense_is_output = bool(self._sink and self._default_sink == self._sink)
        if self.config.get('speaker_enabled') and mode != '关闭' and not dualsense_is_output:
            mono = ((left + right) * 0.5).astype(np.float32)
            scale = float(self.config.get('speaker_volume')) / 100.0
            if mode == '特殊事件':
                g = self._event_gate.gain(left, right) if self._event_gate is not None else 0.0
                if g > 0.0:
                    speaker = self._safety.process(mono) * scale * g
            else:
                speaker = self._safety.process(mono) * scale
        self._write_audio(wl, wr, speaker)

    def _write_audio(self, wl, wr, speaker):
        out = self._out
        if out is None:
            return
        n = len(wl)
        buf = np.zeros((n, 4), np.float32)
        if speaker is not None:
            buf[:, 0] = speaker
            buf[:, 1] = speaker
        comp = float(getattr(self, '_haptic_comp', 1.0))
        if comp > 1.0:
            buf[:, 2] = np.tanh(np.asarray(wl) * comp)
            buf[:, 3] = np.tanh(np.asarray(wr) * comp)
        else:
            buf[:, 2] = np.clip(wl, -1, 1)
            buf[:, 3] = np.clip(wr, -1, 1)
        try:
            out.write_floats(buf)
        except Exception as exc:
            self.status['error'] = f'alsa: {exc}'

    # ---------- triggers / speaker ----------
    def _apply_triggers(self, force=False, force_off=False):
        if self.link is None:
            return
        if force_off or not self.config.get('triggers_enabled'):
            left = right = triggers.effect_off()
        else:
            left, right = triggers.effects(self.config.data)
            amp_l = min(8, max(0, int(round(self._sound_amp * float(self.config.get('trigger_left_gain')) * 8))))
            amp_r = min(8, max(0, int(round(self._sound_amp * float(self.config.get('trigger_right_gain')) * 8))))
            if self.config.get('trig_preset_L') == triggers.SOUND:
                left = triggers.effect_vibration(amp_l, 27 + 3 * amp_l) if amp_l > 0 else triggers.effect_off()
            if self.config.get('trig_preset_R') == triggers.SOUND:
                right = triggers.effect_vibration(amp_r, 27 + 3 * amp_r) if amp_r > 0 else triggers.effect_off()
        if not force and (left, right) == self._trigger_state:
            return
        self._trigger_state = (left, right)
        self.link.send_output(right_effect=right, left_effect=left)

    def _speaker_fields(self):
        vol = max(0, min(0x64, int(round(self.config.get('speaker_volume') * 0x64 / 100))))
        if not self.config.get('speaker_enabled'):
            vol = 0
        hp = max(0, min(0x7F, int(round(self.config.get('speaker_volume') * 0x7F / 100))))
        if self.config.get('speaker_output') == '耳机':
            path = 0
        else:
            path = 3 << 4
        return dict(valid_flag0=0x10 | 0x20 | 0x80, valid_flag1=0x80,
                    headphone_volume=hp, speaker_volume=vol,
                    audio_control=path, audio_control2=max(0, min(7, int(self.config.get('speaker_preamp')))))

    def _apply_speaker(self):
        if self.link is None:
            return
        fields = self._speaker_fields()
        sig = tuple(sorted(fields.items()))
        if sig == self._speaker_sig:
            return
        self._speaker_sig = sig
        self.link.send_output(**fields)

    def _tick(self):
        if self.link is None:
            return
        if self._dsp_sig != (self.config.get('grip_profile'), self.config.get('trigger_profile'),
                             self.config.get('haptic_style')):
            self._make_dsp()
        self._engine.grip_gain = float(self.config.get('grip_gain'))
        self._engine.trigger_gain = float(self.config.get('trigger_gain'))
        want_gate = 'voice' if self.config.get('voice_gate') else 'off'
        if self._gate_sig != want_gate:
            self._make_gate()
        if self.link.battery:
            self.status['battery'] = self.link.battery
        self._apply_speaker()
        self._apply_triggers()
        if self._out is None and time.monotonic() >= getattr(self, '_audio_retry_at', 0.0):
            self._open_audio(self.link.dev)
        now = time.monotonic()
        if now >= self._tap_check_at:
            self._tap_check_at = now + 1.0
            self._refresh_tap_if_needed()
        if now >= self._vol_check_at:
            self._vol_check_at = now + 1.0
            self._refresh_sink_volume()
        self._sync_mic()
        self._sync_shaper()

    # ---------- control ----------
    def test_haptics(self, kind='thump'):
        """Local test pattern written straight to the grips."""
        if self._out is None:
            raise RuntimeError('音频输出不可用')
        t = np.arange(int(RATE * 0.35)) / RATE
        if kind == 'click':
            n = int(RATE * 0.05)
            one = np.sin(2 * np.pi * 150 * t[:n]) * np.exp(-t[:n] / 0.01)
            l = np.concatenate([one, np.zeros(int(RATE * 0.1)), one]).astype(np.float32)
            r = l
        elif kind == 'sweep':
            l = (np.sin(2 * np.pi * 90 * t) * np.exp(-t / 0.15)).astype(np.float32)
            r = np.zeros_like(l)
        else:
            l = (np.sin(2 * np.pi * 60 * t) * np.exp(-t / 0.12)).astype(np.float32)
            r = l
        n = len(l)
        buf = np.zeros((n, 4), np.float32)
        buf[:, 2] = l * 0.85
        buf[:, 3] = r * 0.85
        for i in range(0, n, HOP):
            self._out.write_floats(buf[i:i + HOP])
        return True

    def get_levels(self):
        return dict(self._levels)
