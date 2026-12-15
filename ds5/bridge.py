"""Bluetooth DualSense -> virtual USB DualSense bridge over USB/IP.

Unbinds hid-playstation from the real Bluetooth HID device, reads its raw
0x31 reports, and serves a full composite DualSense (UAC1 audio + HID) over
USB/IP to vhci-hcd, so the kernel binds hid-playstation + snd-usb-audio to the
virtual device.
"""
import json
import os
import pathlib
import threading
import time
from collections import deque

import numpy as np

from . import hidproto
from .btcodec import HapticDownsampler, SpeakerReservoir
from .btmic import MIC_REPORT_TYPE, MicStream, mic_control_report
from .device import HidDevice, enumerate_devices, find_device
from .usbip import vhci
from .usbip.server import DeviceBackend, UsbipServer

STREAM_PERIOD = 480 / 45000.0
FEATURE_CACHE = pathlib.Path(__file__).parent / 'usbip' / 'feature_cache.json'
UNBIND_PATH = '/sys/bus/hid/drivers/playstation/unbind'
BIND_PATH = '/sys/bus/hid/drivers/playstation/bind'
GENERIC_BIND = '/sys/bus/hid/drivers/hid-generic/bind'
GENERIC_UNBIND = '/sys/bus/hid/drivers/hid-generic/unbind'
EVIOCGRAB = 0x40044590


def _write_sysfs(path, text):
    with open(path, 'w') as f:
        f.write(text)


def hid_device_id(dev: HidDevice) -> str:
    """Sysfs hid device id (e.g. 0005:054C:0CE6.0017) for a hidraw node."""
    name = os.path.basename(dev.path)
    return os.path.basename(os.path.realpath(f'/sys/class/hidraw/{name}/device'))


def unbind_kernel_driver(dev: HidDevice):
    hid_id = hid_device_id(dev)
    if not os.path.exists(UNBIND_PATH):
        return hid_id, False, 'no playstation driver sysfs'
    bound = os.path.exists(f'/sys/bus/hid/drivers/playstation/{hid_id}')
    if not bound:
        return hid_id, False, 'already unbound'
    try:
        _write_sysfs(UNBIND_PATH, hid_id)
        return hid_id, True, 'unbound'
    except PermissionError:
        return hid_id, False, f'echo {hid_id} | sudo tee {UNBIND_PATH}'
    except OSError as exc:
        return hid_id, False, f'{exc}'


def rebind_kernel_driver(hid_id: str):
    try:
        _write_sysfs(BIND_PATH, hid_id)
        return True
    except OSError:
        return False


def bind_hid_generic(hid_id: str):
    """Bind hid-generic so the raw hidraw node exists without hid-playstation."""
    try:
        _write_sysfs(GENERIC_BIND, hid_id)
        return True, 'bound hid-generic'
    except PermissionError:
        return False, f'echo {hid_id} | sudo tee {GENERIC_BIND}'
    except OSError as exc:
        return False, f'{exc}'


def unbind_hid_generic(hid_id: str):
    try:
        _write_sysfs(GENERIC_UNBIND, hid_id)
    except OSError:
        pass


def wait_hidraw(uniq, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for d in enumerate_devices():
            if d.bus == 'bt' and d.uniq == uniq:
                return d
        time.sleep(0.05)
    return None


def grab_duplicate_evdevs(hid_id):
    """Grab evdev nodes belonging to the BT hid device so games see only the virtual pad."""
    import glob
    import fcntl
    grabbed = []
    for node in glob.glob('/sys/class/input/event*'):
        rp = os.path.realpath(node)
        if hid_id not in rp:
            continue
        try:
            fd = os.open('/dev/input/' + os.path.basename(node), os.O_RDONLY | os.O_NONBLOCK)
            fcntl.ioctl(fd, EVIOCGRAB, 1)
            grabbed.append(fd)
        except OSError:
            pass
    return grabbed


class BridgeBackend(DeviceBackend):
    def __init__(self, bt: HidDevice):
        self.bt = bt
        self.lock = threading.Lock()
        self.ioctl_lock = threading.Lock()
        self.common47 = bytearray(47)
        self.hid_in = None
        self.opus_pending = deque()
        self.haptic_pending = deque()
        self.reservoir = SpeakerReservoir()
        self.downsampler = HapticDownsampler()
        self.stream = hidproto.StreamReport()
        self.seq = 0
        self.rx_bt = 0
        self.rx_usb_out = 0
        self.opus_count = 0
        self.haptic_count = 0
        self.feature_cache = {}
        try:
            self.feature_cache = json.loads(FEATURE_CACHE.read_text())
        except Exception:
            pass
        self.stop = threading.Event()
        self.threads = []
        self.mic = MicStream()
        self.mic_enabled = False
        self.mic_packets = 0
        self.spk_peak = 0.0
        self.hap_in_peak = 0.0
        self.iso_in_packets = 0
        self._mic_times = deque(maxlen=400)
        self._iso_times = deque(maxlen=400)

    def next_seq(self) -> int:
        with self.lock:
            seq = self.seq
            self.seq = (self.seq + 1) & 0x0F
            return seq

    # --- host (virtual USB) -> backend ---
    def on_hid_out(self, report: bytes) -> None:
        data = bytes(report)
        if not data or data[0] != hidproto.USB_OUTPUT_ID:
            return
        common = data[1:48]
        if len(common) < 47:
            return
        with self.lock:
            self.common47[:] = common
            self.rx_usb_out += 1
        seq = self.next_seq()
        rep = bytearray(78)
        rep[0] = hidproto.BT_OUTPUT_ID
        rep[1] = seq << 4
        rep[2] = 0x10
        rep[3:50] = common
        rep[74:78] = hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, rep)
        self._bt_write(rep)

    def take_hid_in(self, maxlen: int):
        with self.lock:
            data = self.hid_in
        if data is None:
            return None
        return data[:maxlen] if maxlen and maxlen < len(data) else data

    def on_iso_out(self, frames: bytes) -> None:
        arr = np.frombuffer(frames, dtype='<i2')
        n = len(arr) // 4
        if n == 0:
            return
        arr = arr[:n * 4].reshape(n, 4)
        self.spk_peak = max(self.spk_peak * 0.995, float(np.abs(arr[:, 0:2].astype(np.int32)).max()) / 32768.0)
        self.hap_in_peak = max(self.hap_in_peak * 0.995, float(np.abs(arr[:, 2:4].astype(np.int32)).max()) / 32768.0)
        try:
            opus = self.reservoir.feed(arr[:, 0], arr[:, 1])
            haptic = self.downsampler.feed(arr[:, 2], arr[:, 3])
        except Exception:
            return
        with self.lock:
            for packet in opus:
                self.opus_pending.append(packet)
            for payload in haptic:
                self.haptic_pending.append(payload)
            while len(self.opus_pending) > 8:
                self.opus_pending.popleft()
            while len(self.haptic_pending) > 8:
                self.haptic_pending.popleft()

    def fill_iso_in(self, max_bytes: int) -> bytes:
        return self._mic_fill(max_bytes)

    def fill_iso_in_packets(self, sizes):
        self.iso_in_packets += len(sizes)
        self._iso_times.append(time.monotonic())
        out = []
        for size in sizes:
            frames = min(max(1, int(size) // 4), 48)   # 48 frames per 1 ms packet
            mono = self.mic.read(frames)
            out.append(np.repeat(mono, 2).astype('<i2').tobytes())
        return out

    def _mic_fill(self, size: int) -> bytes:
        size = max(0, int(size))
        frames = size // 4
        if frames <= 0:
            return bytes(size)
        mono = self.mic.read(frames)
        stereo = np.repeat(mono, 2).astype('<i2')
        out = stereo.tobytes()
        if len(out) < size:
            out += bytes(size - len(out))
        return out[:size]

    def on_alt_setting(self, interface: int, alternate: int) -> None:
        if interface == 2:
            self.set_mic(alternate == 1)

    def set_mic(self, enable: bool) -> None:
        enable = bool(enable)
        if enable == self.mic_enabled:
            return
        seq = self.next_seq()
        self.mic_enabled = enable
        if enable:
            self.mic.reset()
        self._bt_write(mic_control_report(seq, enable))

    def on_audio_control(self, unit, selector, channel, value):
        return None

    def get_audio_control(self, unit, selector, channel):
        return None

    # --- feature reports (proxied to the BT device, cached fallback) ---
    def get_feature_report(self, report_id: int, length: int):
        length = max(1, int(length))
        if report_id == 0x09:
            cached = self.feature_cache.get('09')
            if cached:
                raw = bytearray(bytes.fromhex(cached)[:length])
                if len(raw) > 6:
                    raw[6] ^= 0x02  # virtualize the MAC so hid-playstation accepts both devices
                return bytes(raw)
        try:
            with self.ioctl_lock:
                data = self.bt.get_feature(report_id, length)
            if data and data[0] == report_id:
                return bytes(data[:length])
        except Exception:
            pass
        cached = self.feature_cache.get(f'{report_id:02x}')
        if cached:
            raw = bytes.fromhex(cached)
            if len(raw) >= length:
                return raw[:length]
            return raw + bytes(length - len(raw))
        return None

    def set_feature_report(self, report_id: int, data: bytes) -> bool:
        return False

    # --- BT transport ---
    def _bt_write(self, data):
        with self.ioctl_lock:
            try:
                self.bt.write_report(data)
                return True
            except OSError:
                return False

    def _rx_loop(self):
        while not self.stop.is_set():
            try:
                r = self.bt.read_report(78, 50)
            except OSError:
                self.stop.set()
                return
            if not r:
                continue
            if r[0] == hidproto.BT_INPUT_ID and len(r) >= 65:
                rtype = r[1] & 0x0F
                if rtype == MIC_REPORT_TYPE:
                    if len(r) >= 74:
                        self.mic.packet(r[2], bytes(r[3:74]))
                        self.mic_packets += 1
                        self._mic_times.append(time.monotonic())
                    continue
                if not (rtype & 0x01):
                    continue
                # [2..64] of BT 0x31 is the 63-byte USB 0x01 report body.
                usb_in = bytes([hidproto.USB_INPUT_ID]) + bytes(r[2:65])
                with self.lock:
                    self.hid_in = usb_in
                    self.rx_bt += 1

    def _stream_loop(self):
        next_at = time.monotonic()
        while not self.stop.is_set():
            with self.lock:
                opus = self.opus_pending.popleft() if self.opus_pending else None
                haptic = self.haptic_pending.popleft() if self.haptic_pending else None
                common = bytes(self.common47)
            if opus is None and haptic is None:
                time.sleep(0.001)
                next_at = time.monotonic()
                continue
            seq = self.next_seq()
            rep = self.stream.build(common47=common, haptics64=haptic, opus200=opus, seq=seq,
                                    mic=self.mic_enabled)
            self._bt_write(rep)
            if opus is not None:
                self.opus_count += 1
            if haptic is not None:
                self.haptic_count += 1
            next_at += STREAM_PERIOD
            delay = next_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_at = time.monotonic()

    def start(self):
        for target in (self._rx_loop, self._stream_loop):
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self.threads.append(t)

    def stop_all(self):
        self.stop.set()
        for t in self.threads:
            t.join(timeout=0.5)


class Bridge:
    """Owns the Bluetooth hidraw side, the USB/IP server and the vhci attach."""

    def __init__(self, port=3240, busid='1-1'):
        self.port = port
        self.busid = busid
        self.lock = threading.Lock()
        self.dev = None
        self.backend = None
        self.server = None
        self.attached_port = None
        self.hid_id = None
        self.grabbed = []
        self.error = None
        self.running = False

    def start(self):
        with self.lock:
            if self.running:
                return True
            self.error = None
            if any(d.bus == 'usb' and not d.virtual for d in enumerate_devices()):
                self.error = 'USB 手柄已连接，蓝牙桥接不启动'
                return False
            dev = find_device('bt')
            if dev is None:
                self.error = '未找到蓝牙 DualSense'
                return False
            hid_id = None
            grabbed = []
            backend = None
            server = None
            try:
                hid_id = hid_device_id(dev)
                grabbed = grab_duplicate_evdevs(hid_id)
                dev.open(nonblocking=False)
                backend = BridgeBackend(dev)
                backend.start()
                server = UsbipServer(backend=backend, port=self.port)
                server.start()
                attached = vhci.attach(self.busid, port=self.port)
            except Exception as exc:
                self.error = str(exc)
                if server is not None:
                    try:
                        server.stop()
                    except Exception:
                        pass
                if backend is not None:
                    try:
                        backend.stop_all()
                    except Exception:
                        pass
                try:
                    dev.close()
                except Exception:
                    pass
                for fd in grabbed:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                return False
            self.dev = dev
            self.backend = backend
            self.server = server
            self.attached_port = attached
            self.hid_id = hid_id
            self.grabbed = grabbed
            self.running = True
            return True

    def stop(self):
        with self.lock:
            if self.attached_port is not None:
                try:
                    vhci.detach(self.attached_port)
                except Exception:
                    pass
                self.attached_port = None
            if self.server is not None:
                try:
                    self.server.stop()
                except Exception:
                    pass
                self.server = None
            if self.backend is not None:
                try:
                    self.backend.stop_all()
                except Exception:
                    pass
                self.backend = None
            if self.dev is not None:
                try:
                    self.dev.close()
                except Exception:
                    pass
                self.dev = None
            for fd in self.grabbed:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.grabbed = []
            self.running = False

    def status(self):
        b = self.backend
        out = {'running': self.running, 'error': self.error, 'port': self.attached_port}
        if b is not None:
            now = time.monotonic()
            out.update({
                'bt_in': b.rx_bt,
                'usb_out': b.rx_usb_out,
                'opus': b.opus_count,
                'haptic': b.haptic_count,
                'mic': b.mic_packets,
                'mic_rate': sum(1 for t in b._mic_times if now - t < 2.0) / 2.0,
                'mic_on': b.mic_enabled,
                'mic_peak': round(b.mic.pcm_peak),
                'lost': b.mic.lost,
                'ur': b.mic.underruns,
                'spk_peak': round(b.spk_peak, 3),
                'hap_in_peak': round(b.hap_in_peak, 3),
            })
        return out

    def summary(self):
        st = self.status()
        if not st['running']:
            return 'off'
        return (f"bt_in={st['bt_in']} usb_out={st['usb_out']} opus={st['opus']} "
                f"haptic={st['haptic']} mic={st['mic']} mic_rate={st['mic_rate']:.0f}/s "
                f"mic_on={st['mic_on']} mic_peak={st['mic_peak']} lost={st['lost']} ur={st['ur']} "
                f"spk_peak={st['spk_peak']} hap_in_peak={st['hap_in_peak']}")


def run_bridge(busid='1-1', port=3240):
    usb_phys = [d for d in enumerate_devices() if d.bus == 'usb' and not d.virtual]
    if usb_phys:
        print('检测到 USB 连接的手柄，蓝牙桥接不启动；直接使用 USB 原生驱动即可')
        return 1
    if find_device('bt') is None:
        print('未找到蓝牙 DualSense；请按 PS 键让手柄通过蓝牙连接')
        return 1
    bridge = Bridge(port=port, busid=busid)
    if not bridge.start():
        print('桥接启动失败:', bridge.error)
        return 1
    print('虚拟设备已挂载到 vhci 端口', bridge.attached_port)
    try:
        while True:
            time.sleep(2.0)
            print(bridge.summary(), flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.stop()
    return 0
