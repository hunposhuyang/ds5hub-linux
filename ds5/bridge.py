"""Bluetooth DualSense -> virtual USB DualSense bridge over USB/IP.

Detaches the real Bluetooth HID device from hid-playstation (using hid-generic
for the raw hidraw transport), reads raw 0x31 reports, and serves a full
composite DualSense (UAC1 audio + HID) over USB/IP to vhci-hcd, so the kernel
binds hid-playstation + snd-usb-audio to the virtual device.
"""
import errno
import fcntl
import glob
import json
import logging
import os
import pathlib
import re
import threading
import time
from collections import deque

import numpy as np

from . import hidproto, triggers
from .btcodec import HapticDownsampler, SpeakerReservoir
from .btmic import MIC_REPORT_TYPE, MicStream, mic_control_report
from .device import HidDevice, enumerate_devices, find_device
from .usbip import vhci
from .usbip.server import DeviceBackend, UsbipServer

STREAM_PERIOD = 480 / 45000.0
FEATURE_CACHE = pathlib.Path(__file__).parent / 'usbip' / 'feature_cache.json'
SYSFS_ROOT = pathlib.Path('/sys')
HID_DRIVERS_ROOT = SYSFS_ROOT / 'bus' / 'hid' / 'drivers'
HID_DEVICES_ROOT = SYSFS_ROOT / 'bus' / 'hid' / 'devices'
HIDRAW_CLASS_ROOT = SYSFS_ROOT / 'class' / 'hidraw'
INPUT_CLASS_ROOT = SYSFS_ROOT / 'class' / 'input'
DEV_ROOT = pathlib.Path('/dev')
UNBIND_PATH = HID_DRIVERS_ROOT / 'playstation' / 'unbind'
BIND_PATH = HID_DRIVERS_ROOT / 'playstation' / 'bind'
GENERIC_BIND = HID_DRIVERS_ROOT / 'hid-generic' / 'bind'
GENERIC_UNBIND = HID_DRIVERS_ROOT / 'hid-generic' / 'unbind'
DRIVER_PLAYSTATION = 'playstation'
DRIVER_HID_GENERIC = 'hid-generic'
EVIOCGRAB = 0x40044590
UAC_MUTE = 0x01
UAC_VOLUME = 0x02
UAC_PLAYBACK_UNIT = 2
UAC_MIC_UNIT = 5
DEFAULT_LOCAL_MAC = bytes((0x01, 0x00, 0x00, 0x00, 0x00, 0x00))

log = logging.getLogger(__name__)


def _write_sysfs(path, text):
    with open(path, 'w') as f:
        f.write(text)


def _driver_file(driver, action, sysfs_root=None):
    if sysfs_root is None:
        if driver == DRIVER_PLAYSTATION:
            return pathlib.Path(UNBIND_PATH if action == 'unbind' else BIND_PATH)
        return pathlib.Path(GENERIC_UNBIND if action == 'unbind' else GENERIC_BIND)
    return (pathlib.Path(sysfs_root) / 'bus' / 'hid' / 'drivers'
            / driver / action)


def _devices_root(sysfs_root=None):
    if sysfs_root is None:
        return pathlib.Path(HID_DEVICES_ROOT)
    return pathlib.Path(sysfs_root) / 'bus' / 'hid' / 'devices'


def _hidraw_class_root(sysfs_root=None):
    if sysfs_root is None:
        return pathlib.Path(HIDRAW_CLASS_ROOT)
    return pathlib.Path(sysfs_root) / 'class' / 'hidraw'


def _input_class_root(sysfs_root=None):
    if sysfs_root is None:
        return pathlib.Path(INPUT_CLASS_ROOT)
    return pathlib.Path(sysfs_root) / 'class' / 'input'


def _hidraw_device_link(dev: HidDevice, sysfs_root=None):
    name = os.path.basename(dev.path)
    return _hidraw_class_root(sysfs_root) / name / 'device'


def hid_device_id(dev: HidDevice, sysfs_root=None) -> str:
    """Sysfs hid device id (e.g. 0005:054C:0CE6.0017) for a hidraw node."""
    link = _hidraw_device_link(dev, sysfs_root)
    return os.path.basename(os.path.realpath(link))


def _driver_bound(driver, hid_id, sysfs_root=None) -> bool:
    driver_dir = _driver_file(driver, 'unbind', sysfs_root).parent
    if os.path.lexists(driver_dir / hid_id):
        return True
    dev_link = _devices_root(sysfs_root) / hid_id / 'driver'
    if os.path.lexists(dev_link):
        try:
            return os.path.basename(os.path.realpath(dev_link)) == driver
        except OSError:
            return False
    return False


def _driver_error(action, driver, hid_id, path, exc):
    if isinstance(exc, PermissionError):
        return (f'无法{action} {driver} 驱动 ({path}): 权限不足；'
                f'请运行 sudo tools/setup_root.sh '
                f'(或 echo {hid_id} | sudo tee {path})')
    return f'无法{action} {driver} 驱动 ({path}): {exc}'


def wait_hidraw(uniq, timeout=3.0, *, hid_id=None, sysfs_root=None, dev_root=None):
    deadline = time.monotonic() + timeout
    while True:
        if sysfs_root is None and dev_root is None:
            devs = enumerate_devices(include_virtual=False)
        else:
            devs = enumerate_devices(include_virtual=False, sysfs_root=sysfs_root,
                                     dev_root=dev_root)
        for d in devs:
            if d.bus != 'bt':
                continue
            if hid_id and getattr(d, 'hid_id', '') == hid_id:
                return d
            if uniq and d.uniq == uniq:
                return d
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def grab_duplicate_evdevs(hid_id, *, sysfs_root=None, dev_root=None, errors=None):
    """Grab evdev nodes belonging to the BT hid device so games see only the virtual pad."""
    if not hid_id:
        return []
    grabbed = []
    input_root = _input_class_root(sysfs_root)
    dev_root_path = pathlib.Path(dev_root) if dev_root is not None else pathlib.Path(DEV_ROOT)
    for node in glob.glob(str(input_root / 'event*')):
        rp = os.path.realpath(node)
        if hid_id not in rp:
            continue
        devnode = dev_root_path / 'input' / os.path.basename(node)
        try:
            fd = os.open(str(devnode), os.O_RDONLY | os.O_NONBLOCK)
        except OSError as exc:
            if errors is not None:
                errors.append(f'无法打开 {devnode}: {exc}')
            continue
        try:
            fcntl.ioctl(fd, EVIOCGRAB, 1)
            grabbed.append(fd)
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            if errors is not None:
                errors.append(f'无法独占 {devnode}: {exc}')
    return grabbed


def _parse_local_mac_bytes(uniq):
    text = str(uniq or '').strip()
    if not text:
        return None
    pair_matches = re.findall(r'([0-9A-Fa-f]{2})', text)
    if len(pair_matches) == 6:
        return bytes(int(p, 16) for p in pair_matches)[::-1]
    hexonly = re.sub(r'[^0-9A-Fa-f]', '', text)
    if len(hexonly) == 12:
        try:
            return bytes.fromhex(hexonly)[::-1]
        except ValueError:
            return None
    return None


class BridgeBackend(DeviceBackend):
    ISO_OUT_QUEUE_MAX = 4
    HID_IN_QUEUE_MAX = 4
    MAX_PENDING_PACKETS = 3

    def __init__(self, bt: HidDevice):
        self.bt = bt
        self.lock = threading.Lock()
        self.ioctl_lock = threading.Lock()
        self.audio_lock = threading.Lock()
        self._iso_out_cv = threading.Condition(self.lock)
        self.common47 = bytearray(47)
        self.hid_in = None
        self.hid_in_queue = deque()
        self.iso_out_queue = deque()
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
        self.iso_out_drops = 0
        self.hid_in_drops = 0
        self.opus_drops = 0
        self.haptic_drops = 0
        self.iso_out_errors = 0
        self.stream_errors = 0
        self.rx_errors = 0
        self.feature_cache = {}
        try:
            self.feature_cache = json.loads(FEATURE_CACHE.read_text())
        except Exception:
            pass
        self._local_features = {}
        self.error = None
        self.feature_error = None
        self.audio_values = {}
        self.stop = threading.Event()
        self.threads = []
        self._cleanup_done = False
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
            if not self.hid_in_queue:
                return None
            data = self.hid_in_queue.popleft()
        return data[:maxlen] if maxlen and maxlen < len(data) else data

    def submit_iso_out(self, frames: bytes) -> None:
        data = bytes(frames)
        if not data:
            return
        with self._iso_out_cv:
            if len(self.iso_out_queue) >= self.ISO_OUT_QUEUE_MAX:
                self.iso_out_queue.popleft()
                self.iso_out_drops += 1
            self.iso_out_queue.append(data)
            self._iso_out_cv.notify()

    def _audio_value(self, unit, selector, channel=0, default=0):
        with self.audio_lock:
            return self.audio_values.get((int(unit), int(selector), int(channel)), default)

    def _speaker_gain(self):
        if self._audio_value(UAC_PLAYBACK_UNIT, UAC_MUTE, 0, 0):
            return 0.0
        volume = self._audio_value(UAC_PLAYBACK_UNIT, UAC_VOLUME, 0, 0)
        db = max(-100.0, min(0.0, float(volume) / 256.0))
        return 10.0 ** (db / 20.0)

    def _mic_gain(self):
        if self._audio_value(UAC_MIC_UNIT, UAC_MUTE, 0, 0):
            return 0.0
        volume = self._audio_value(UAC_MIC_UNIT, UAC_VOLUME, 0, 0)
        db = max(0.0, min(48.0, float(volume) / 256.0))
        return 10.0 ** (db / 20.0)

    @staticmethod
    def _scale_s16(samples, gain):
        if gain == 1.0:
            return samples
        if gain <= 0.0:
            return np.zeros_like(samples, dtype=np.int16)
        scaled = np.rint(samples.astype(np.float32) * float(gain))
        return np.clip(scaled, -32768, 32767).astype(np.int16)

    def _record_loop_error(self, kind, exc, counter):
        setattr(self, counter, getattr(self, counter) + 1)
        msg = f'{kind}: {type(exc).__name__}: {exc}'
        if self.error is None:
            self.error = msg
        self.stop.set()
        log.warning('%s', msg)

    def on_iso_out(self, frames: bytes) -> None:
        try:
            arr = np.frombuffer(frames, dtype='<i2')
            n = len(arr) // 4
            if n == 0:
                return
            arr = arr[:n * 4].reshape(n, 4)
            gain = self._speaker_gain()
            left = self._scale_s16(arr[:, 0], gain)
            right = self._scale_s16(arr[:, 1], gain)
            self.spk_peak = max(self.spk_peak * 0.995, float(
                max(np.abs(left.astype(np.int32)).max(),
                    np.abs(right.astype(np.int32)).max())
            ) / 32768.0)
            self.hap_in_peak = max(self.hap_in_peak * 0.995, float(
                np.abs(arr[:, 2:4].astype(np.int32)).max()) / 32768.0)
            opus = self.reservoir.feed(left, right)
            haptic = self.downsampler.feed(arr[:, 2], arr[:, 3])
        except Exception as exc:
            self._record_loop_error('iso out', exc, 'iso_out_errors')
            return
        with self.lock:
            for packet in opus:
                if len(self.opus_pending) >= self.MAX_PENDING_PACKETS:
                    self.opus_pending.popleft()
                    self.opus_drops += 1
                self.opus_pending.append(packet)
            for payload in haptic:
                if len(self.haptic_pending) >= self.MAX_PENDING_PACKETS:
                    self.haptic_pending.popleft()
                    self.haptic_drops += 1
                self.haptic_pending.append(payload)

    def fill_iso_in(self, max_bytes: int) -> bytes:
        return self._mic_fill(max_bytes)

    def _mic_read_stereo(self, frames, gain):
        mono = self._scale_s16(self.mic.read(frames), gain)
        return np.repeat(mono, 2).astype('<i2').tobytes()

    def fill_iso_in_packets(self, sizes):
        self.iso_in_packets += len(sizes)
        self._iso_times.append(time.monotonic())
        gain = self._mic_gain()
        out = []
        for size in sizes:
            frames = min(max(1, int(size) // 4), 48)   # 48 frames per 1 ms packet
            out.append(self._mic_read_stereo(frames, gain))
        return out

    def _mic_fill(self, size: int) -> bytes:
        size = max(0, int(size))
        frames = size // 4
        if frames <= 0:
            return bytes(size)
        out = self._mic_read_stereo(frames, self._mic_gain())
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
        self.mic.reset()
        self._bt_write(mic_control_report(seq, enable))

    def on_audio_control(self, unit, selector, channel, value):
        with self.audio_lock:
            self.audio_values[(int(unit), int(selector), int(channel))] = int(value)
        return None

    def get_audio_control(self, unit, selector, channel):
        with self.audio_lock:
            return self.audio_values.get((int(unit), int(selector), int(channel)))

    # --- feature reports (proxied to the BT device, local stable fallback) ---
    def _local_mac_bytes(self):
        return _parse_local_mac_bytes(getattr(self.bt, 'uniq', '')) or DEFAULT_LOCAL_MAC

    @staticmethod
    def _virtualize_feature(report_id, raw):
        data = bytearray(raw)
        if report_id == 0x09 and len(data) > 6:
            data[6] ^= 0x02  # virtualize the MAC so hid-playstation accepts both devices
        return bytes(data)

    @staticmethod
    def _fit_length(raw, length):
        if len(raw) >= length:
            return bytes(raw[:length])
        return bytes(raw) + bytes(length - len(raw))

    def _synthetic_feature(self, report_id, length):
        if report_id == 0x05:
            raw = bytearray(max(41, length))
            raw[0] = 0x05
            return bytes(raw[:length])
        if report_id == 0x09:
            raw = bytearray(max(20, length))
            raw[0] = 0x09
            raw[1:7] = self._local_mac_bytes()
            return self._virtualize_feature(0x09, raw)[:length]
        if report_id == 0x20:
            cached = self.feature_cache.get('20')
            if cached:
                try:
                    return self._fit_length(bytes.fromhex(cached), length)
                except ValueError:
                    pass
            raw = bytearray(max(64, length))
            raw[0] = 0x20
            return bytes(raw[:length])
        return None

    def get_feature_report(self, report_id: int, length: int):
        length = max(1, int(length))
        try:
            with self.ioctl_lock:
                data = self.bt.get_feature(report_id, length)
            if data and data[0] == report_id:
                raw = bytes(data)
                self._local_features[report_id] = raw
                return self._virtualize_feature(report_id, raw)[:length]
        except Exception:
            pass
        local = self._local_features.get(report_id)
        if local is not None:
            raw = self._virtualize_feature(report_id, local)
            return self._fit_length(raw, length)
        if report_id not in (0x05, 0x09):
            cached = self.feature_cache.get(f'{report_id:02x}')
            if cached:
                try:
                    raw = bytes.fromhex(cached)
                    if report_id == 0x09 and len(raw) > 6:
                        raw = self._virtualize_feature(report_id, raw)
                    return self._fit_length(raw, length)
                except ValueError:
                    pass
        return self._synthetic_feature(report_id, length)

    def set_feature_report(self, report_id: int, data: bytes) -> bool:
        setter = getattr(self.bt, 'set_feature', None)
        if setter is None:
            msg = f'BT device does not support feature SET 0x{report_id:02x}'
            self.feature_error = msg
            if self.error is None:
                self.error = msg
            return False
        try:
            with self.ioctl_lock:
                result = setter(report_id, bytes(data))
            return True if result is None else bool(result)
        except Exception as exc:
            msg = f'feature SET 0x{report_id:02x} failed: {exc}'
            self.feature_error = msg
            if self.error is None:
                self.error = msg
            return False

    # --- BT transport ---
    def _bt_write(self, data):
        with self.ioctl_lock:
            try:
                self.bt.write_report(data)
                return True
            except (OSError, AttributeError):
                return False

    def _rx_loop(self):
        while not self.stop.is_set():
            try:
                r = self.bt.read_report(78, 50)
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
                        if len(self.hid_in_queue) >= self.HID_IN_QUEUE_MAX:
                            self.hid_in_queue.popleft()
                            self.hid_in_drops += 1
                        self.hid_in_queue.append(usb_in)
                        self.rx_bt += 1
            except OSError as exc:
                self.rx_errors += 1
                self.error = str(exc) or 'BT read error'
                self.stop.set()
                log.warning('rx loop stopped: %s', self.error)
                return
            except Exception as exc:
                self._record_loop_error('rx', exc, 'rx_errors')
                return

    def _iso_out_loop(self):
        while True:
            with self._iso_out_cv:
                while not self.stop.is_set() and not self.iso_out_queue:
                    self._iso_out_cv.wait(0.05)
                if self.stop.is_set():
                    return
                frames = self.iso_out_queue.popleft()
            try:
                self.on_iso_out(frames)
            except Exception as exc:
                self._record_loop_error('iso out', exc, 'iso_out_errors')
                return

    def _stream_loop(self):
        next_at = time.monotonic()
        while not self.stop.is_set():
            try:
                with self.lock:
                    opus = self.opus_pending.popleft() if self.opus_pending else None
                    haptic = self.haptic_pending.popleft() if self.haptic_pending else None
                    common = bytes(self.common47)
                    mic = self.mic_enabled
                if opus is None and haptic is None and not mic:
                    time.sleep(0.001)
                    next_at = time.monotonic()
                    continue
                delay = next_at - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                seq = self.next_seq()
                rep = self.stream.build(common47=common, haptics64=haptic,
                                        opus200=opus, seq=seq, mic=mic)
                self._bt_write(rep)
                if opus is not None:
                    self.opus_count += 1
                if haptic is not None:
                    self.haptic_count += 1
                now = time.monotonic()
                next_at += STREAM_PERIOD
                if next_at < now:
                    next_at = now + STREAM_PERIOD
            except Exception as exc:
                self._record_loop_error('stream', exc, 'stream_errors')
                return

    def start(self):
        for target in (self._rx_loop, self._iso_out_loop, self._stream_loop):
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self.threads.append(t)

    def stop_all(self):
        self.stop.set()
        with self._iso_out_cv:
            self._iso_out_cv.notify_all()
        for t in list(self.threads):
            if t is not threading.current_thread():
                t.join(timeout=0.5)
        self.threads = []
        if self._cleanup_done:
            return
        self._cleanup_done = True
        seq = self.next_seq()
        with self.lock:
            self.mic_enabled = False
            self.iso_out_queue.clear()
            self.opus_pending.clear()
            self.haptic_pending.clear()
            self.hid_in = None
            self.hid_in_queue.clear()
        try:
            self.mic.reset()
        except Exception:
            pass
        self._bt_write(mic_control_report(seq, False))
        try:
            off = triggers.effect_off()
            rep = hidproto.bt_output(self.next_seq(), right_effect=off, left_effect=off)
            self._bt_write(rep)
        except Exception:
            pass


class Bridge:
    """Owns the Bluetooth hidraw side, the USB/IP server and the vhci attach."""

    def __init__(self, port=3240, busid='1-1', *, sysfs_root=None, dev_root=None,
                 vhci_root=None):
        self._requested_port = int(port)
        self.port = int(port)
        self.busid = busid
        self.sysfs_root = sysfs_root
        self.dev_root = dev_root
        self.vhci_root = vhci_root
        self.lock = threading.Lock()
        self.dev = None
        self.backend = None
        self.server = None
        self.attached_port = None
        self._attached = False
        self.hid_id = None
        self.grabbed = []
        self._error = None
        self._running = False
        self.driver_state = 'bound'
        self.driver_error = None
        self.unbound_drivers = []
        self._original_drivers = []
        self._generic_bound_by_us = False
        self._driver_prepared = False

    @property
    def error(self):
        if self._error is None:
            b = getattr(self, 'backend', None)
            if b is not None:
                stop_ev = getattr(b, 'stop', None)
                if stop_ev is not None and stop_ev.is_set():
                    return getattr(b, 'error', None)
        return self._error

    @error.setter
    def error(self, value):
        self._error = value

    @property
    def running(self):
        if not self._running:
            return False
        b = self.backend
        if b is not None:
            stop_ev = getattr(b, 'stop', None)
            if stop_ev is not None and stop_ev.is_set():
                err = getattr(b, 'error', None)
                if err and not self._error:
                    self._error = err
                return False
        return True

    @running.setter
    def running(self, value):
        self._running = bool(value)

    def _prepare_driver_binding(self, hid_id):
        self._driver_prepared = True
        originals = [d for d in (DRIVER_PLAYSTATION, DRIVER_HID_GENERIC)
                     if _driver_bound(d, hid_id, self.sysfs_root)]
        self._original_drivers = originals
        if DRIVER_PLAYSTATION in originals:
            path = _driver_file(DRIVER_PLAYSTATION, 'unbind', self.sysfs_root)
            try:
                _write_sysfs(path, hid_id)
            except (PermissionError, OSError) as exc:
                raise RuntimeError(_driver_error('解绑', DRIVER_PLAYSTATION, hid_id, path, exc))
            if DRIVER_PLAYSTATION not in self.unbound_drivers:
                self.unbound_drivers.append(DRIVER_PLAYSTATION)
            self.driver_state = 'detached'
            if DRIVER_HID_GENERIC not in originals:
                path = _driver_file(DRIVER_HID_GENERIC, 'bind', self.sysfs_root)
                try:
                    _write_sysfs(path, hid_id)
                except (PermissionError, OSError) as exc:
                    raise RuntimeError(_driver_error('绑定', DRIVER_HID_GENERIC, hid_id, path, exc))
                self._generic_bound_by_us = True
        elif DRIVER_HID_GENERIC in originals:
            # hid-generic already provides the raw hidraw node.
            pass

    def _restore_driver_binding(self):
        if not self._driver_prepared:
            return
        hid_id = self.hid_id
        sysfs_root = self.sysfs_root
        if self._generic_bound_by_us:
            path = _driver_file(DRIVER_HID_GENERIC, 'unbind', sysfs_root)
            try:
                _write_sysfs(path, hid_id)
            except (PermissionError, OSError) as exc:
                self.driver_error = _driver_error('解绑', DRIVER_HID_GENERIC, hid_id, path, exc)
                if not self.error:
                    self.error = self.driver_error
            self._generic_bound_by_us = False
        for drv in self._original_drivers:
            if drv == DRIVER_PLAYSTATION and drv in self.unbound_drivers:
                path = _driver_file(drv, 'bind', sysfs_root)
                try:
                    _write_sysfs(path, hid_id)
                except (PermissionError, OSError) as exc:
                    self.driver_error = _driver_error('绑定', drv, hid_id, path, exc)
                    if not self.error:
                        self.error = self.driver_error
        self.unbound_drivers = []
        self._original_drivers = []
        self._driver_prepared = False
        self.driver_state = 'restored'

    def _start_server(self, backend):
        requested = self._requested_port
        attempts = [requested]
        if requested != 0:
            attempts.append(0)
        last_exc = None
        for port in attempts:
            server = UsbipServer(backend=backend, port=port)
            try:
                server.start()
                self.port = server.port
                return server
            except OSError as exc:
                last_exc = exc
                try:
                    server.stop()
                except Exception:
                    pass
                if port != 0 and exc.errno == errno.EADDRINUSE:
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise OSError('failed to start USB/IP server')

    def _enumerate_all(self):
        if self.sysfs_root is not None or self.dev_root is not None:
            return enumerate_devices(sysfs_root=self.sysfs_root, dev_root=self.dev_root)
        return enumerate_devices()

    def start(self):
        with self.lock:
            if self.running:
                return True
            self.error = None
            self.driver_error = None
            self._attached = False
            self.attached_port = None
            if any(d.bus == 'usb' and not d.virtual for d in self._enumerate_all()):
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
            attached = None
            opened = False
            try:
                link = _hidraw_device_link(dev, self.sysfs_root)
                sysfs_available = (self.sysfs_root is not None
                                   or os.path.exists(link) or os.path.islink(link))
                if sysfs_available:
                    hid_id = (hid_device_id(dev, self.sysfs_root)
                              if self.sysfs_root is not None else hid_device_id(dev))
                    self.hid_id = hid_id
                    self._prepare_driver_binding(hid_id)
                    newdev = wait_hidraw(
                        getattr(dev, 'uniq', '') or None, timeout=1.5,
                        hid_id=hid_id, sysfs_root=self.sysfs_root,
                        dev_root=self.dev_root)
                    if newdev is not None and newdev.path != dev.path:
                        dev.path = newdev.path
                grab_errors = []
                grabbed = grab_duplicate_evdevs(
                    hid_id or '', sysfs_root=self.sysfs_root,
                    dev_root=self.dev_root, errors=grab_errors)
                if grab_errors:
                    raise RuntimeError('无法独占重复输入设备: ' + '; '.join(grab_errors))
                dev.open(nonblocking=False)
                opened = True
                backend = BridgeBackend(dev)
                backend.start()
                server = self._start_server(backend)
                if self.vhci_root is not None:
                    attached = vhci.attach(self.busid, port=self.port,
                                           vhci_root=self.vhci_root)
                else:
                    attached = vhci.attach(self.busid, port=self.port)
            except Exception as exc:
                if not self.error:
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
                if opened:
                    try:
                        dev.close()
                    except Exception:
                        pass
                for fd in grabbed:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    self._restore_driver_binding()
                except Exception as exc2:
                    self.driver_error = str(exc2)
                    if not self.error:
                        self.error = self.driver_error
                self._running = False
                return False
            self.dev = dev
            self.backend = backend
            self.server = server
            self.attached_port = attached
            self._attached = True
            self.grabbed = grabbed
            self._running = True
            return True

    def _detach_vhci(self):
        if not self._attached and self.attached_port is None:
            return True
        target = (self.attached_port if self.attached_port is not None
                  else self.busid)
        try:
            if self.vhci_root is not None:
                vhci.detach(target, vhci_root=self.vhci_root)
            else:
                vhci.detach(target)
        except Exception as exc:
            msg = f'vhci detach failed ({target}): {exc}'
            log.warning('%s', msg)
            if not self.error:
                self.error = msg
            return False
        self._attached = False
        self.attached_port = None
        return True

    def stop(self):
        with self.lock:
            self._detach_vhci()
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
            try:
                self._restore_driver_binding()
            except Exception as exc:
                self.driver_error = str(exc)
                if not self.error:
                    self.error = self.driver_error
            self._running = False
