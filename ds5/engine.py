"""Runtime: one DualSense, haptics pipeline, speaker, mic."""
import fcntl
import os
import threading
import time

import numpy as np

from . import config as cfgmod
from . import hidproto, triggers
from .device import HidDevice, enumerate_devices, find_device

HOP = 480


def _finite_float(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    return number if np.isfinite(number) else float(default)


class PadLink:
    """Owns the hidraw handle and writes output reports to the controller."""

    def __init__(self, dev: HidDevice):
        self.dev = dev
        self.dev.open(nonblocking=False)
        self.lock = threading.Lock()
        self.seq = 0
        self.battery = None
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
        self.status = {'device': None, 'bus': None, 'virtual': False, 'battery': None, 'haptics': False,
                       'mic': False, 'audio': False, 'error': None,
                       'bridge': 'off', 'bridge_error': None,
                       'event_port': None, 'event_error': None,
                       'mic_level': 0.0, 'mic_input_rms': 0.0, 'mic_output_rms': 0.0,
                       'mic_error': None, 'mic_denoise': False, 'mic_gate': False,
                       'mic_rnnoise': False, 'mic_rnnoise_available': False,
                       'mic_gate_threshold_db': _finite_float(
                           config.get('mic_gate_threshold_db'), -38.0),
                       'mic_strength': _finite_float(
                           config.get('mic_denoise_strength'), 0.6)}
        self._bridge = None
        self._bridge_retry_at = 0.0
        self._lock_fd = None
        self._run_thread = None
        self._bridge_thread = None
        self._engine = None
        self._out = None
        self._tap = None
        self._mic = None
        self._speaker_sig = None
        self._card = None
        self._sink = None
        self._using_pw = False
        self._default_sink = ''
        self._tap_channels = 2
        self._tap_lock = threading.Lock()
        self._sink_vol = 1.0
        self._haptic_comp = 1.0
        self._vol_check_at = 0.0
        self._tap_check_at = 0.0
        self._audio_retry_at = 0.0
        self._mic_retry_at = 0.0
        self._event_inbox = None
        self._event_server = None
        self._haptic_mixer = None

    # ---------- event server ----------
    def _start_event_server(self):
        if self._event_server is not None:
            return
        try:
            from .event_server import EventInbox, EventServer
            from .haptic_mixer import HapticMixer
            inbox = EventInbox()
            mixer = HapticMixer(inbox)
            server = EventServer(inbox)
            ok = server.start()
            st = server.status()
            self.status['event_port'] = st.get('port') if ok else None
            self.status['event_error'] = None if ok else (st.get('error') or '事件服务启动失败')
            if ok:
                self._event_inbox = inbox
                self._haptic_mixer = mixer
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
        self._haptic_mixer = None
        if server is not None:
            try:
                server.stop()
            except Exception:
                pass
        self.status['event_port'] = None

    # ---------- lifecycle ----------
    def start(self):
        if self.running.is_set():
            return True
        lock_dir = os.environ.get('XDG_RUNTIME_DIR') or '/tmp'
        self._lock_path = os.path.join(lock_dir, f'dualsense-linux-engine-{os.getuid()}.lock')
        self._lock_fd = None
        try:
            fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            self._lock_fd = fd
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fd = self._lock_fd
            self._lock_fd = None
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.status['error'] = '另一个 DualSense 引擎实例正在运行'
            return False
        except OSError as exc:
            fd = self._lock_fd
            self._lock_fd = None
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.status['error'] = f'无法获取引擎锁: {exc}'
            return False
        self.running.set()
        self._start_event_server()
        self._run_thread = threading.Thread(target=self._run, daemon=True,
                                            name='ds5-engine')
        self._run_thread.start()
        if self.manage_bridge:
            self._bridge_thread = threading.Thread(target=self._bridge_loop, daemon=True,
                                                   name='ds5-bridge')
            self._bridge_thread.start()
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

    @staticmethod
    def _join_thread(thread, timeout):
        if thread is None or thread is threading.current_thread():
            return
        try:
            thread.join(timeout=timeout)
        except Exception:
            pass

    def stop(self):
        self.running.clear()
        run_thread = getattr(self, '_run_thread', None)
        self._join_thread(run_thread, 2.0)
        if (getattr(self, '_run_thread', None) is run_thread
                and (run_thread is None or not run_thread.is_alive())):
            self._run_thread = None
        audio_thread = getattr(self, '_audio_thread', None)
        self._join_thread(audio_thread, 1.5)
        self._teardown_pipeline()
        link = self.link
        if link is not None:
            try:
                self._apply_triggers_off()
            except Exception:
                pass
            try:
                link.close()
            except Exception:
                pass
            if self.link is link:
                self.link = None
        if self._bridge is not None:
            try:
                self._bridge.stop()
            except Exception:
                pass
            self._bridge = None
            self.status['bridge'] = 'off'
        bridge_thread = getattr(self, '_bridge_thread', None)
        self._join_thread(bridge_thread, 2.0)
        if (getattr(self, '_bridge_thread', None) is bridge_thread
                and (bridge_thread is None or not bridge_thread.is_alive())):
            self._bridge_thread = None
        if self._bridge is not None:
            try:
                self._bridge.stop()
            except Exception:
                pass
            self._bridge = None
            self.status['bridge'] = 'off'
        self._stop_event_server()
        self._release_lock()

    def _bridge_auto_on(self):
        return self.manage_bridge and bool(self.config.get('bridge_auto'))

    def _bridge_running(self):
        b = self._bridge
        return bool(b is not None and getattr(b, 'running', False))

    def _mic_controls(self):
        return (
            bool(self.config.get('mic_denoise')),
            _finite_float(self.config.get('mic_denoise_strength'), 0.6),
            _finite_float(self.config.get('mic_gate_threshold_db'), -38.0),
            bool(self.config.get('mic_rnnoise')),
        )

    def _bridge_step(self):
        from .bridge import Bridge
        if not self.running.is_set():
            return
        want = self._bridge_auto_on()
        usb_phys = any(d.bus == 'usb' and not d.virtual for d in enumerate_devices())
        b = self._bridge
        if b is not None and b.running:
            if not want or usb_phys:
                try:
                    b.stop()
                except Exception:
                    pass
                self._bridge = None
                self.status['bridge'] = 'usb' if usb_phys else 'off'
            return
        if b is not None and not b.running:
            err = getattr(b, 'error', None)
            if not err:
                err = getattr(getattr(b, 'backend', None), 'error', None)
            try:
                b.stop()
            except Exception:
                pass
            self._bridge = None
            b = None
            if want and not usb_phys:
                self.status['bridge'] = 'error'
                if err:
                    self.status['bridge_error'] = err
                self._bridge_retry_at = 0.0
        if want and not usb_phys and self._bridge is None \
                and time.monotonic() >= self._bridge_retry_at:
            bt = find_device('bt')
            if bt is not None:
                b = Bridge()
                if hasattr(b, 'set_mic_controls'):
                    b.set_mic_controls(*self._mic_controls())
                self._bridge = b
                if b.start():
                    self.status['bridge'] = 'running'
                    self.status['bridge_error'] = None
                else:
                    err = b.error
                    try:
                        b.stop()
                    except Exception:
                        pass
                    self._bridge = None
                    self.status['bridge'] = 'error'
                    self.status['bridge_error'] = err
                    self._bridge_retry_at = time.monotonic() + 5.0
        elif not want or usb_phys:
            self.status['bridge'] = 'usb' if usb_phys else 'off'

    def _bridge_loop(self):
        while self.running.is_set():
            try:
                self._bridge_step()
            except Exception as exc:
                self.status['bridge_error'] = f'{type(exc).__name__}: {exc}'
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
                if self._bridge_running():
                    virt = [d for d in usb if d.virtual]
                    pick = virt[0] if virt else None
                else:
                    pick = bt[0] if bt else None
            else:
                # prefer the physical USB pad, then the virtual USB bridge;
                # raw BT is only used when the bridge is not running
                cands = sorted(usb, key=lambda d: d.virtual)
                if not cands and not self._bridge_running():
                    cands = bt
                pick = cands[0] if cands else None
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
        while self.running.is_set():
            dev = self._pick_device(timeout=5)
            if dev is None:
                self._discard_pending_events()
                continue
            # Events that arrived while no device was available are stale.
            self._discard_pending_events()
            try:
                self.link = PadLink(dev)
            except OSError as exc:
                self.status['error'] = str(exc)
                time.sleep(1.0)
                continue
            if not self.running.is_set():
                try:
                    self._apply_triggers_off()
                except Exception:
                    pass
                try:
                    self.link.close()
                except Exception:
                    pass
                self.link = None
                return
            self.status.update(device=dev.path, bus=dev.bus, virtual=dev.virtual, error=None)
            self._speaker_sig = None
            try:
                self._setup_pipeline(dev)
                while self.running.is_set() and not self.link.stop.is_set():
                    if self._should_switch_to_virtual(dev):
                        break
                    self._tick()
                    time.sleep(0.02)
            except Exception as exc:
                self.status['error'] = f'{type(exc).__name__}: {exc}'
            finally:
                self._teardown_pipeline()
                if self.link is not None:
                    try:
                        self._apply_triggers_off()
                    except Exception:
                        pass
                    self.link.close()
                    self.link = None
                self.status.update(device=None, haptics=False, mic=False, audio=False)
            time.sleep(0.5)

    # ---------- pipeline ----------
    def _make_dsp(self):
        from .dsp import HapticEngine
        self._engine = HapticEngine()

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

    def _open_audio(self, dev):
        if not self.running.is_set():
            return False
        out = None
        tap = None
        try:
            from .audio import AlsaOut, PwOut, list_dualsense_cards, find_sink_for_card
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
                    sink = find_sink_for_card(card)
                except Exception:
                    sink = None
            self._sink = sink
            self._using_pw = False
            candidate = None
            if sink:
                try:
                    candidate = PwOut(sink)
                    candidate.open()
                except Exception:
                    if candidate is not None:
                        try:
                            candidate.close()
                        except Exception:
                            pass
                    candidate = None
            if candidate is not None:
                out = candidate
                self._using_pw = True
            else:
                out = AlsaOut(card=card['index'] if card else None)
                out.open()
                self._sink = None

            def abort_audio(tap=None):
                for closer in (tap, out):
                    if closer is not None:
                        try:
                            closer.close()
                        except Exception:
                            pass
                self._out = None
                self._sink = None
                self._using_pw = False
                self._tap_channels = 2
                self._audio_retry_at = time.monotonic() + 1.0
                return False
            if not self.running.is_set():
                return abort_audio()
            if sink:
                from .audio import _run_cmd
                _run_cmd(['pactl', 'set-sink-volume', sink, '100%'], timeout=2.0)
            if not self.running.is_set():
                return abort_audio()
            self._out = out
            self.status['audio'] = True
            self._vol_check_at = 0.0
            self._tap_check_at = 0.0
            if str(self.status.get('error', '')).startswith('audio:'):
                self.status['error'] = None
            tap = self._build_tap()
            if not self.running.is_set():
                return abort_audio(tap)
            self._swap_tap(tap)
            if not self.running.is_set():
                with self._tap_lock:
                    current, self._tap = self._tap, None
                return abort_audio(current)
            self._discard_pending_events()
            if not getattr(self, '_audio_thread', None) or not self._audio_thread.is_alive():
                self._audio_thread = threading.Thread(target=self._audio_loop, daemon=True,
                                                     name='ds5-audio')
                self._audio_thread.start()
            if not self.running.is_set():
                with self._tap_lock:
                    current, self._tap = self._tap, None
                return abort_audio(current)
            self.status['haptics'] = True
            self._audio_retry_at = 0.0
            return True
        except Exception as exc:
            self.status['error'] = f'audio: {exc}'
            self.status['audio'] = False
            self.status['haptics'] = False
            if tap is not None:
                with self._tap_lock:
                    if self._tap is tap:
                        self._tap = None
            closers = []
            seen = set()
            for obj in (tap, out, self._out):
                if obj is not None and id(obj) not in seen:
                    seen.add(id(obj))
                    closers.append(obj)
            for obj in closers:
                try:
                    closer = getattr(obj, 'close', None)
                    if closer is not None:
                        closer()
                except Exception:
                    pass
            self._out = None
            self._sink = None
            self._using_pw = False
            self._tap_channels = 2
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
        try:
            tap.start()
        except Exception:
            try:
                tap.close()
            except Exception:
                pass
            raise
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
            self._sink_vol, _ = sink_volume(self._sink)
            gain = max(0.05, float(self._sink_vol)) ** 3  # PulseAudio cubic volume law
            self._haptic_comp = max(1.0, min(8.0, 1.0 / gain))
        except Exception:
            self._haptic_comp = 1.0

    def _teardown_pipeline(self):
        audio_thread = getattr(self, '_audio_thread', None)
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
        if audio_thread is not None and audio_thread is not threading.current_thread():
            try:
                audio_thread.join(timeout=1.0)
            except Exception:
                pass
        if self._haptic_mixer is not None:
            try:
                self._haptic_mixer.clear()
            except Exception:
                pass
        if (getattr(self, '_audio_thread', None) is audio_thread
                and (audio_thread is None or not audio_thread.is_alive())):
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
        bridge = self._bridge
        if bridge is None or not getattr(bridge, 'running', False):
            self._set_mic_inactive(None)
            return
        backend = getattr(bridge, 'backend', None)
        if backend is None or not hasattr(backend, 'mic_status'):
            self._set_mic_inactive(None)
            return
        try:
            mic_status = backend.mic_status()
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
        link = self.link
        link_stop = getattr(link, 'stop', None) if link is not None else None
        link_ready = (link is not None and
                      not (link_stop is not None and link_stop.is_set()))
        link_dev = getattr(link, 'dev', None) if link is not None else None
        virtual = bool(getattr(link_dev, 'virtual', False))
        bridge_apply_error = None
        bridge = self._bridge
        if (bridge is not None and getattr(bridge, 'running', False)
                and hasattr(bridge, 'set_mic_controls')):
            try:
                bridge.set_mic_controls(denoise_on, strength, threshold,
                                        rnnoise_on)
            except Exception as exc:
                bridge_apply_error = f'参数应用失败: {exc}'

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
        try:
            from .audio import find_source_for_card
            source = find_source_for_card(card)
            lookup_err = None
        except Exception as exc:
            source = None
            lookup_err = f'{type(exc).__name__}: {exc}'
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
            mic = MicBridge(source=source, strength=strength,
                            threshold_db=threshold, rnnoise=rnnoise_on)
            self._mic = mic
            self._apply_mic_controls(mic, denoise_on, strength, threshold,
                                     rnnoise_on)
            mic.start()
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

    def _audio_loop(self):
        while self.running.is_set():
            if self.link is None or self.link.stop.is_set():
                return
            with self._tap_lock:
                tap = self._tap
            if tap is None:
                return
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
        mixer = getattr(self, '_haptic_mixer', None)
        if not self.config.get('haptics_enabled'):
            wl = wr = np.zeros(HOP, np.float32)
            if mixer is not None:
                try:
                    mixer.process(wl, wr, enabled=False)
                except Exception as exc:
                    self.status['event_error'] = f'{type(exc).__name__}: {exc}'
        else:
            wl, wr = self._engine.process(left, right)
            if mixer is not None:
                try:
                    wl, wr = mixer.process(wl, wr, enabled=True)
                except Exception as exc:
                    self.status['event_error'] = f'{type(exc).__name__}: {exc}'
        self._write_audio(wl, wr)

    def _write_audio(self, wl, wr):
        out = self._out
        if out is None:
            return
        n = len(wl)
        # Speaker channels stay silent here: the pad speaker is fed only by
        # the system output stream when the user selects the DualSense sink.
        buf = np.zeros((n, 4), np.float32)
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
            self._drop_audio_output()

    # ---------- speaker / trigger cleanup ----------
    def _apply_triggers_off(self):
        if self.link is None:
            return
        off = triggers.effect_off()
        self.link.send_output(right_effect=off, left_effect=off)

    def _speaker_fields(self):
        enabled = bool(self.config.get('speaker_enabled'))
        vol = max(0, min(0x64, int(round(self.config.get('speaker_volume') * 0x64 / 100))))
        hp = max(0, min(0x7F, int(round(self.config.get('speaker_volume') * 0x7F / 100))))
        if not enabled:
            vol = 0
            hp = 0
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

    def _drop_audio_output(self):
        out, self._out = self._out, None
        self._sink = None
        self._using_pw = False
        self._tap_channels = 2
        self._audio_retry_at = time.monotonic() + 1.0
        if out is not None:
            try:
                closer = getattr(out, 'close', None)
                if closer is not None:
                    closer()
            except Exception:
                pass

    def _ensure_audio_target(self):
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
            if ensure is not None:
                if ensure() is False and hasattr(out, 'is_open'):
                    if not out.is_open:
                        raise RuntimeError('音频输出流已关闭')
            return True
        except Exception as exc:
            self.status['error'] = f'audio: {exc}'
            self._drop_audio_output()
            return False

    def _tick(self):
        if not self.running.is_set() or self.link is None:
            return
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
            self._vol_check_at = now + 1.0
            self._refresh_sink_volume()
        self._sync_mic()
