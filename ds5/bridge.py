"""Bluetooth DualSense -> virtual USB DualSense bridge over USB/IP.

Temporarily detaches the real Bluetooth HID device from hid-playstation (using
hid-generic for the raw hidraw transport), reads raw 0x31 reports, hides and
grabs its duplicate input nodes, and serves a full composite DualSense (UAC1
audio + HID) over USB/IP to vhci-hcd, so the kernel binds hid-playstation +
snd-usb-audio to the virtual device.  On stop/failure the physical device is
restored to hid-playstation.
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
from .mic import MicDenoise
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
BT_DUALSENSE_PIDS = ('0CE6', '0DF2')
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


def _is_bt_dualsense_hid_id(hid_id) -> bool:
    """Only physical Bluetooth DualSense/Edge (bus 0005, 054C:0CE6/0DF2)."""
    if not hid_id:
        return False
    head = os.path.basename(str(hid_id)).upper().split('.', 1)[0]
    parts = head.split(':')
    return (len(parts) == 3 and parts[0] == '0005'
            and parts[1] == '054C' and parts[2] in BT_DUALSENSE_PIDS)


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


def _ensure_node_owner_access(path):
    """Restore owner rw if a previous crash left a node hidden; ignore nodes we do not own."""
    try:
        st = os.stat(path)
        if (st.st_mode & 0o600) != 0o600 and st.st_uid == os.getuid():
            os.chmod(path, 0o600)
    except OSError:
        pass


def grab_duplicate_evdevs(hid_id, *, sysfs_root=None, dev_root=None, errors=None,
                          paths=None):
    """Grab evdev nodes belonging to the BT hid device so games see only the virtual pad.

    All /dev/input nodes of the physical BT device are also recorded in
    ``paths`` (legacy js/mouse nodes included; Chromium's Gamepad API opens
    /dev/input/js* directly), so the bridge can hide them while active.
    """
    if not hid_id:
        return []
    grabbed = []
    input_root = _input_class_root(sysfs_root)
    dev_root_path = pathlib.Path(dev_root) if dev_root is not None else pathlib.Path(DEV_ROOT)
    for node in sorted(glob.glob(str(input_root / '*'))):
        rp = os.path.realpath(node)
        if hid_id not in rp:
            continue
        name = os.path.basename(node)
        devnode = dev_root_path / 'input' / name
        if not name.startswith('event'):
            if paths is not None and devnode.exists():
                _ensure_node_owner_access(devnode)
                paths.append(str(devnode))
            continue
        _ensure_node_owner_access(devnode)
        try:
            fd = os.open(str(devnode), os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError as exc:
            # Only joystick event nodes get a uaccess ACL by default; the
            # motion-sensor/touchpad nodes are optional duplicates.
            log.warning('skip %s (permission denied: %s)', devnode, exc)
            continue
        except OSError as exc:
            if errors is not None:
                errors.append(f'无法打开 {devnode}: {exc}')
            continue
        try:
            fcntl.ioctl(fd, EVIOCGRAB, 1)
            grabbed.append(fd)
            if paths is not None:
                paths.append(str(devnode))
        except PermissionError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            log.warning('skip %s (permission denied: %s)', devnode, exc)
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
    # Audio queue depths stay conservative; lower them only if real-device
    # drop statistics (iso_out_drops / opus_drops / haptic_drops) justify it.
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
        self.mic_denoise = None
        self._mic_control_lock = threading.Lock()
        self._mic_toggle_lock = threading.Lock()
        self.mic_level = 0.0
        self._mic_in_sumsq = 0.0
        self._mic_out_sumsq = 0.0
        self._mic_in_count = 0
        self._mic_out_count = 0
        self.spk_peak = 0.0
        self.hap_in_peak = 0.0
        self.iso_in_packets = 0
        self._mic_times = deque(maxlen=400)
        self._iso_times = deque(maxlen=400)

    def set_mic_controls(self, denoise=True, strength=0.5,
                         threshold_db=-38.0, rnnoise=False):
        """Configure the live denoise/RNNoise/gate chain for the virtual mic."""
        with self._mic_control_lock:
            d = self.mic_denoise
            if d is None:
                d = MicDenoise(strength=strength, enabled=denoise,
                               threshold_db=threshold_db, rnnoise=rnnoise)
                self.mic_denoise = d
            else:
                d.set_strength(strength)
                d.set_enabled(denoise)
                d.set_rnnoise_enabled(rnnoise)
                d.set_threshold_db(threshold_db)
        return self

    def mic_status(self):
        d = self.mic_denoise
        if d is None:
            return {
                'active': not self.stop.is_set(),
                'level': float(self.mic_level),
                'input_rms': 0.0,
                'output_rms': 0.0,
                'error': self.error,
            }
        in_rms = (float(np.sqrt(self._mic_in_sumsq / self._mic_in_count))
                  if self._mic_in_count else 0.0)
        out_rms = (float(np.sqrt(self._mic_out_sumsq / self._mic_out_count))
                   if self._mic_out_count else 0.0)
        return {
            'active': not self.stop.is_set(),
            'level': float(self.mic_level),
            'input_rms': in_rms,
            'output_rms': out_rms,
            'denoise_enabled': bool(d.enabled),
            'strength': float(d.strength),
            'gate_enabled': bool(d.gate_enabled),
            'threshold_db': float(d.threshold_db),
            'rnnoise_enabled': bool(d.rnnoise_enabled),
            'rnnoise_available': bool(d.rnnoise_available),
            'error': self.error,
        }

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
        proc = self.mic_denoise
        if proc is not None and mono.size:
            x = mono.astype(np.float32) * (1.0 / 32768.0)
            y = proc.process(x)
            if y.size:
                x64 = x.astype(np.float64)
                y64 = y.astype(np.float64)
                self._mic_in_sumsq += float(np.sum(x64 * x64))
                self._mic_out_sumsq += float(np.sum(y64 * y64))
                self._mic_in_count += int(x.size)
                self._mic_out_count += int(y.size)
                rms = float(np.sqrt(np.mean(y64 * y64)))
                self.mic_level = 0.8 * self.mic_level + 0.2 * rms
                mono = np.clip(np.rint(y * 32768.0),
                               -32768, 32767).astype(np.int16)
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
        with self._mic_toggle_lock:
            if enable == self.mic_enabled:
                return
            seq = self.next_seq()
            self.mic_enabled = enable
            self.mic.reset()
            self._bt_write(mic_control_report(seq, enable))
            if enable:
                # Enabling the stream can leave the controller's hardware mute
                # latched (e.g. after the host switched away and back), so send
                # the unmute LED report again in the same ordered sequence.
                self._send_unmute_mic_report()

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

    def _send_unmute_mic_report(self):
        rep = hidproto.bt_output(
            self.next_seq(),
            valid_flag1=(hidproto.VALID_FLAG1_MIC_MUTE_LED
                         | hidproto.VALID_FLAG1_POWER_SAVE_CONTROL),
            mute_button_led=0,
            power_save_control=0)
        return self._bt_write(rep)

    def start(self):
        # The controller may boot or reconnect in a persisted muted state;
        # sync the hardware mic mute with the host-side default (unmuted) so
        # Opus microphone packets carry audio instead of silence.
        try:
            self._send_unmute_mic_report()
        except Exception as exc:
            log.warning('初始化麦克风解除静音失败: %s', exc)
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
        with self._mic_toggle_lock:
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
        self.hidden_modes = {}
        self._error = None
        self._running = False
        self._mic_controls = None
        self.driver_state = 'bound'
        self.driver_error = None
        self.detach_error = None
        self.cleanup_errors = []
        self.unbound_drivers = []
        self._original_drivers = []
        self._generic_bound_by_us = False
        self._driver_prepared = False
        self._needs_generic_unbind = False
        self._needs_playstation_bind = False

    def set_mic_controls(self, denoise=True, strength=0.5,
                         threshold_db=-38.0, rnnoise=False):
        controls = (bool(denoise), float(strength), float(threshold_db),
                    bool(rnnoise))
        self._mic_controls = controls
        backend = getattr(self, 'backend', None)
        if backend is not None and hasattr(backend, 'set_mic_controls'):
            backend.set_mic_controls(*controls)
        return self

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

    def _record_cleanup_error(self, msg):
        log.warning('%s', msg)
        self.cleanup_errors.append(msg)
        if self._error is None:
            self._error = msg

    def _prepare_driver_binding(self, hid_id):
        """Detach playstation and bind hid-generic for raw BT transport.

        Only the physical Bluetooth DualSense/Edge HID device is switched; a
        device left on hid-generic by a previous crash is adopted and still
        restored to playstation on stop.
        """
        if not _is_bt_dualsense_hid_id(hid_id):
            return
        sysfs_root = self.sysfs_root
        originals = [d for d in (DRIVER_PLAYSTATION, DRIVER_HID_GENERIC)
                     if _driver_bound(d, hid_id, sysfs_root)]
        self._original_drivers = originals
        self._driver_prepared = True
        self._needs_generic_unbind = False
        self._needs_playstation_bind = False
        self._generic_bound_by_us = False
        self.unbound_drivers = []
        ps_bound = DRIVER_PLAYSTATION in originals
        generic_bound = DRIVER_HID_GENERIC in originals
        if ps_bound:
            path = _driver_file(DRIVER_PLAYSTATION, 'unbind', sysfs_root)
            try:
                _write_sysfs(path, hid_id)
            except (PermissionError, OSError) as exc:
                self._driver_prepared = False
                self._original_drivers = []
                raise RuntimeError(_driver_error(
                    '解绑', DRIVER_PLAYSTATION, hid_id, path, exc)) from exc
            self.unbound_drivers.append(DRIVER_PLAYSTATION)
            self.driver_state = 'detached'
            if generic_bound:
                self._needs_generic_unbind = True
                self._needs_playstation_bind = True
            else:
                path = _driver_file(DRIVER_HID_GENERIC, 'bind', sysfs_root)
                try:
                    _write_sysfs(path, hid_id)
                except (PermissionError, OSError) as exc:
                    # Roll back the successful playstation unbind.
                    self._needs_playstation_bind = True
                    self._needs_generic_unbind = False
                    rollback_ok = self._restore_driver_binding()
                    msg = _driver_error(
                        '绑定', DRIVER_HID_GENERIC, hid_id, path, exc)
                    if not rollback_ok and self.driver_error:
                        msg = f'{msg}; 回滚失败: {self.driver_error}'
                        self._error = msg
                    raise RuntimeError(msg) from exc
                self._generic_bound_by_us = True
                self._needs_generic_unbind = True
                self._needs_playstation_bind = True
        elif generic_bound:
            # Crash residue: bridge via hid-generic, then restore playstation.
            self.driver_state = 'detached'
            self._needs_generic_unbind = True
            self._needs_playstation_bind = True
        else:
            path = _driver_file(DRIVER_HID_GENERIC, 'bind', sysfs_root)
            try:
                _write_sysfs(path, hid_id)
            except (PermissionError, OSError) as exc:
                self._driver_prepared = False
                self._original_drivers = []
                raise RuntimeError(_driver_error(
                    '绑定', DRIVER_HID_GENERIC, hid_id, path, exc)) from exc
            self._generic_bound_by_us = True
            self._needs_generic_unbind = True
            self._needs_playstation_bind = True
            self.driver_state = 'detached'

    def _restore_driver_binding(self):
        if not self._driver_prepared:
            return True
        hid_id = self.hid_id or ''
        sysfs_root = self.sysfs_root
        errors = []
        if hid_id and os.path.lexists(_devices_root(sysfs_root) / hid_id):
            generic_unbound = True
            if self._needs_generic_unbind:
                path = _driver_file(DRIVER_HID_GENERIC, 'unbind', sysfs_root)
                try:
                    _write_sysfs(path, hid_id)
                except (PermissionError, OSError) as exc:
                    errors.append(_driver_error(
                        '解绑', DRIVER_HID_GENERIC, hid_id, path, exc))
                    generic_unbound = False
            if self._needs_playstation_bind and generic_unbound:
                path = _driver_file(DRIVER_PLAYSTATION, 'bind', sysfs_root)
                try:
                    _write_sysfs(path, hid_id)
                except (PermissionError, OSError) as exc:
                    errors.append(_driver_error(
                        '绑定', DRIVER_PLAYSTATION, hid_id, path, exc))
        self._needs_generic_unbind = False
        self._needs_playstation_bind = False
        self._driver_prepared = False
        self.unbound_drivers = []
        self._original_drivers = []
        self._generic_bound_by_us = False
        if errors:
            self.driver_error = '; '.join(errors)
            self.driver_state = 'restore_failed'
            self._record_cleanup_error(self.driver_error)
            return False
        self.driver_state = 'restored'
        return True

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

    def _hide_node(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return
        if st.st_uid != os.getuid():
            log.warning('无法隐藏原始蓝牙输入节点 %s: 节点不归当前用户所有（请重新运行 sudo tools/setup_root.sh）', path)
            return
        mode = st.st_mode & 0o777
        if mode == 0:
            mode = 0o600
        try:
            os.chmod(path, 0)
        except OSError as exc:
            log.warning('无法隐藏原始蓝牙输入节点 %s: %s', path, exc)
            return
        self.hidden_modes[path] = mode

    def _restore_hidden_nodes(self):
        failures = []
        remaining = {}
        for path, mode in list(self.hidden_modes.items()):
            try:
                os.chmod(path, mode)
            except FileNotFoundError:
                continue
            except OSError as exc:
                msg = f'恢复原始蓝牙输入节点权限失败 ({path}): {exc}'
                failures.append(msg)
                remaining[path] = mode
                self._record_cleanup_error(msg)
        self.hidden_modes = remaining
        return failures

    def start(self):
        with self.lock:
            if self.running:
                return True
            self.error = None
            self.driver_error = None
            self.detach_error = None
            self.cleanup_errors = []
            self.driver_state = 'bound'
            self._driver_prepared = False
            self._needs_generic_unbind = False
            self._needs_playstation_bind = False
            self._generic_bound_by_us = False
            self._original_drivers = []
            self.unbound_drivers = []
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
                    hid_id = (getattr(dev, 'hid_id', '') or
                              hid_device_id(dev, self.sysfs_root)
                              if self.sysfs_root is not None else
                              (getattr(dev, 'hid_id', '') or hid_device_id(dev)))
                    if not _is_bt_dualsense_hid_id(hid_id):
                        resolved = wait_hidraw(
                            getattr(dev, 'uniq', '') or None, timeout=1.5,
                            sysfs_root=self.sysfs_root,
                            dev_root=self.dev_root)
                        if resolved is not None:
                            dev.path = resolved.path
                            hid_id = (getattr(resolved, 'hid_id', '') or
                                      hid_device_id(resolved, self.sysfs_root))
                    self.hid_id = hid_id
                    self._prepare_driver_binding(hid_id)
                    newdev = wait_hidraw(
                        getattr(dev, 'uniq', '') or None, timeout=1.5,
                        hid_id=hid_id, sysfs_root=self.sysfs_root,
                        dev_root=self.dev_root)
                    if newdev is None:
                        raise RuntimeError('切换 hid-generic 后未能发现蓝牙 hidraw 节点')
                    if newdev.path != dev.path:
                        dev.path = newdev.path
                    if getattr(newdev, 'hid_id', ''):
                        dev.hid_id = newdev.hid_id
                grab_errors = []
                grabbed_paths = []
                grab_hid_id = getattr(dev, 'hid_id', '') or hid_id or ''
                grabbed = grab_duplicate_evdevs(
                    grab_hid_id, sysfs_root=self.sysfs_root,
                    dev_root=self.dev_root, errors=grab_errors,
                    paths=grabbed_paths)
                if grab_errors:
                    raise RuntimeError('无法独占重复输入设备: ' + '; '.join(grab_errors))
                _ensure_node_owner_access(dev.path)
                dev.open(nonblocking=False)
                opened = True
                # Hide the physical BT nodes from other userspace (Steam/SDL/
                # browser) while we keep the already-open fds.  The udev rule
                # makes them owned by the desktop user so chmod is permitted.
                self.hidden_modes = {}
                for path in [dev.path] + grabbed_paths:
                    self._hide_node(path)
                backend = BridgeBackend(dev)
                if self._mic_controls is not None:
                    backend.set_mic_controls(*self._mic_controls)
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
                try:
                    if server is not None:
                        try:
                            server.stop()
                        except Exception as cleanup_exc:
                            self._record_cleanup_error(
                                f'停止 USB/IP 服务失败: {cleanup_exc}')
                    if backend is not None:
                        try:
                            backend.stop_all()
                        except Exception as cleanup_exc:
                            self._record_cleanup_error(
                                f'停止桥接后端失败: {cleanup_exc}')
                finally:
                    try:
                        if opened:
                            try:
                                dev.close()
                            except Exception as cleanup_exc:
                                self._record_cleanup_error(
                                    f'关闭蓝牙设备失败: {cleanup_exc}')
                    finally:
                        try:
                            for fd in grabbed:
                                try:
                                    os.close(fd)
                                except OSError as cleanup_exc:
                                    self._record_cleanup_error(
                                        f'关闭输入抓取失败: {cleanup_exc}')
                        finally:
                            try:
                                self._restore_hidden_nodes()
                            finally:
                                try:
                                    self._restore_driver_binding()
                                finally:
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

    def _detach_vhci(self, attempts=2):
        if not self._attached and self.attached_port is None:
            return True
        target = (self.attached_port if self.attached_port is not None
                  else self.busid)
        last_exc = None
        for attempt in range(max(1, int(attempts))):
            try:
                if self.vhci_root is not None:
                    vhci.detach(target, vhci_root=self.vhci_root)
                else:
                    vhci.detach(target)
            except Exception as exc:
                last_exc = exc
                log.warning('vhci detach failed (%s) attempt %d/%d: %s',
                            target, attempt + 1, attempts, exc)
                continue
            self._attached = False
            self.attached_port = None
            self.detach_error = None
            return True
        msg = f'vhci detach failed ({target}): {last_exc}'
        self.detach_error = msg
        self._record_cleanup_error(msg)
        return False

    def stop(self):
        with self.lock:
            try:
                try:
                    detached = self._detach_vhci()
                except Exception as exc:
                    self.detach_error = f'vhci detach failed: {exc}'
                    self._record_cleanup_error(self.detach_error)
                else:
                    if not detached and not self.detach_error:
                        self.detach_error = 'vhci detach failed'
                        self._record_cleanup_error(self.detach_error)
                server, self.server = self.server, None
                if server is not None:
                    try:
                        server.stop()
                    except Exception as exc:
                        self._record_cleanup_error(
                            f'停止 USB/IP 服务失败: {exc}')
                backend, self.backend = self.backend, None
                if backend is not None:
                    try:
                        backend.stop_all()
                    except Exception as exc:
                        self._record_cleanup_error(
                            f'停止桥接后端失败: {exc}')
            finally:
                dev, self.dev = self.dev, None
                if dev is not None:
                    try:
                        dev.close()
                    except Exception as exc:
                        self._record_cleanup_error(
                            f'关闭蓝牙设备失败: {exc}')
                grabbed, self.grabbed = self.grabbed, []
                for fd in grabbed:
                    try:
                        os.close(fd)
                    except OSError as exc:
                        self._record_cleanup_error(
                            f'关闭输入抓取失败: {exc}')
                try:
                    self._restore_hidden_nodes()
                except Exception as exc:
                    self._record_cleanup_error(
                        f'恢复输入节点权限失败: {exc}')
                try:
                    self._restore_driver_binding()
                except Exception as exc:
                    self._record_cleanup_error(
                        f'恢复 HID 驱动绑定失败: {exc}')
                self._running = False
