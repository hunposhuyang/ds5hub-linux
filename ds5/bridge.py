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
import subprocess
import threading
import time
import weakref
from collections import deque
from collections.abc import Mapping

import numpy as np

from . import control_sink, hidproto, triggers
from .btmic import MIC_REPORT_TYPE, MicStream, mic_control_report
from .btstream import (
    STREAM_PERIOD,
    WRITE_KIND_HAPTICS_ONLY,
    WRITE_STATUS_ERROR,
    WRITE_STATUS_SHORT,
    BtStreamPipeline,
    StreamWriteResult,
    parse_iso_out_frames,
    scale_s16,
    s16_peak,
)
from .device import HidDevice, enumerate_devices, find_device
from .device_identity import (
    BridgeIdentity,
    FIRMWARE_SOURCE_BRIDGE_LIVE,
    FIRMWARE_SOURCE_BRIDGE_LOCAL,
    FIRMWARE_SOURCE_STATIC_CACHE,
    FIRMWARE_SOURCE_SYNTHETIC,
    FIRMWARE_SOURCE_UNKNOWN,
    FirmwareSnapshot,
    IdentityStore,
    IDENTITY_SOURCE_BRIDGE,
    IDENTITY_SOURCE_UNKNOWN,
    normalize_mac,
)
from .mic import MicDenoise
from .usbip import uac as _uac
from .usbip import vhci
from .usbip.server import DeviceBackend, UsbipServer
FEATURE_CACHE = pathlib.Path(__file__).parent / 'usbip' / 'feature_cache.json'
SYSFS_ROOT = pathlib.Path('/sys')
HID_DEVICES_ROOT = SYSFS_ROOT / 'bus' / 'hid' / 'devices'
HIDRAW_CLASS_ROOT = SYSFS_ROOT / 'class' / 'hidraw'
INPUT_CLASS_ROOT = SYSFS_ROOT / 'class' / 'input'
DEV_ROOT = pathlib.Path('/dev')
HID_DRIVER_HELPER = '/usr/local/libexec/ds5hub-linux-hid-driver'
HID_DRIVER_TIMEOUT = 10.0
UDEV_RULE_PATH = '/etc/udev/rules.d/60-ds5hub-linux-perms.rules'
UDEV_RULE_VERSION = 4
UDEV_RULE_VERSION_MARKER = f'# ds5hub-linux-perms-rule-version={UDEV_RULE_VERSION}'
INPUT_READY_TIMEOUT = 2.0
INPUT_READY_POLL_INTERVAL = 0.05
DRIVER_PLAYSTATION = 'playstation'
DRIVER_HID_GENERIC = 'hid-generic'
HELPER_MODE_GENERIC = 'generic'
HELPER_MODE_PLAYSTATION = 'playstation'
BT_DUALSENSE_PIDS = ('0CE6', '0DF2')
BT_DUALSENSE_HID_ID_RE = re.compile(
    r'^0005:054C:(?:0CE6|0DF2)\.[0-9A-Fa-f]+$')
EVIOCGRAB = 0x40044590
# The DualSense Bluetooth microphone is quite quiet on the wire; apply a
# modest +12 dB software boost before denoise/gate so normal speech clears the
# default gate threshold and reaches recording applications at a usable level.
MIC_INPUT_GAIN = 4.0
# Input key ranges used to recognise a gamepad/joystick event node.  Motion
# sensor and touchpad event nodes have no buttons in these ranges and are
# optional duplicate nodes.
BTN_JOYSTICK = 0x120
BTN_GAMEPAD = 0x13F
BTN_DPAD_UP = 0x220
BTN_DPAD_RIGHT = 0x223
BTN_TRIGGER_HAPPY = 0x2C0
BTN_TRIGGER_HAPPY_MAX = 0x2E7
# Re-exported UAC constants (single definition in ds5.usbip.uac).
UAC_MUTE = _uac.UAC_MUTE
UAC_VOLUME = _uac.UAC_VOLUME
UAC_PLAYBACK_UNIT = _uac.UAC_PLAYBACK_UNIT
UAC_MIC_UNIT = _uac.UAC_MIC_UNIT
UAC_AUDIO_UNITS = _uac.UAC_AUDIO_UNITS
UAC_VOLUME_RANGES = dict(_uac.UAC_VOLUME_RANGES)
UAC_SAMPLING_FREQ = _uac.UAC_SAMPLING_FREQ
DEFAULT_LOCAL_MAC = bytes((0x01, 0x00, 0x00, 0x00, 0x00, 0x00))

log = logging.getLogger(__name__)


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


def _output_text(value):
    if value is None:
        return ''
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='replace')
    return str(value)


def _safe_attr(obj, name, default=None):
    """Read an attribute with per-field exception isolation."""
    if obj is None:
        return default
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _helper_hint(msg, detail=''):
    """Append actionable hints without hiding the helper's own error."""
    detail = str(detail or '').lower()
    missing_driver = (
        'hid_generic' in detail
        or 'hid-generic' in detail
        or 'driver directory not found' in detail
        or 'driver not loaded' in detail
        or '驱动目录' in detail
        or 'modprobe hid_generic' in detail
        or 'sysfs attribute not found' in detail
    )
    if missing_driver:
        return (f'{msg}；请确认 hid_generic 已加载（sudo modprobe hid_generic）'
                '并重新运行 sudo tools/setup_root.sh')
    return (f'{msg}；请重新运行 sudo tools/setup_root.sh')


def _run_hid_driver_helper(hid_id, mode, *, helper_path=None,
                           timeout=HID_DRIVER_TIMEOUT):
    """Switch the BT DualSense HID driver through the strict root helper.

    The helper is installed by tools/setup_root.sh with a matching sudoers
    rule; no global HID sysfs attribute is ever written directly from Python.
    """
    mode = str(mode)
    if mode not in (HELPER_MODE_GENERIC, HELPER_MODE_PLAYSTATION):
        raise RuntimeError(f'无效的 HID 驱动切换模式: {mode!r}')
    if not BT_DUALSENSE_HID_ID_RE.fullmatch(str(hid_id or '')):
        raise RuntimeError(f'无效的 DualSense HID 设备 ID: {hid_id!r}')
    helper = helper_path or HID_DRIVER_HELPER
    command = ['sudo', '-n', helper, 'switch', hid_id, mode]
    try:
        proc = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise RuntimeError(_helper_hint(
            f'无法切换 HID 驱动 ({hid_id} -> {mode}): 未找到 sudo')) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(_helper_hint(
            f'切换 HID 驱动超时 ({hid_id} -> {mode})')) from exc
    except OSError as exc:
        raise RuntimeError(_helper_hint(
            f'无法执行 HID 驱动切换 helper ({helper}): {exc}')) from exc
    if proc.returncode != 0:
        output = _output_text(
            getattr(proc, 'stderr', '') or getattr(proc, 'stdout', '')).strip()
        if len(output) > 300:
            output = output[-300:]
        detail = output or f'退出码 {proc.returncode}'
        raise RuntimeError(_helper_hint(
            f'无法切换 HID 驱动 ({hid_id} -> {mode}): {detail}', detail))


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


def _input_entries_for_hid(hid_id, sysfs_root=None, dev_root=None):
    if not hid_id:
        return []
    input_root = _input_class_root(sysfs_root)
    dev_root_path = (pathlib.Path(dev_root) if dev_root is not None
                     else pathlib.Path(DEV_ROOT))
    entries = []
    for node in sorted(glob.glob(str(input_root / '*'))):
        rp = os.path.realpath(node)
        if hid_id not in rp:
            continue
        name = os.path.basename(node)
        if not name.startswith(('event', 'js', 'mouse')):
            continue
        entries.append((node, rp, name, dev_root_path / 'input' / name))
    return entries


def _read_bitmap_file(path):
    """Parse a Linux sysfs input capability bitmap (high-word-first hex)."""
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read().strip()
    except OSError:
        return None
    if not text:
        return 0
    value = 0
    try:
        for token in text.split():
            value = (value << 64) | int(token, 16)
    except ValueError:
        return None
    return value


def _input_event_is_joystick(sysfs_node):
    """Classify an event node as joystick (True), optional (False), unknown.

    Real sysfs has /sys/class/input/eventX (dir) -> .../inputN/eventX with
    eventX/device pointing at inputN.  Test fixtures may symlink to a plain
    file inside inputN; support both layouts.
    """
    real = os.path.realpath(sysfs_node)
    candidates = []
    try:
        node_is_dir = os.path.isdir(sysfs_node)
    except OSError:
        node_is_dir = False
    if node_is_dir or os.path.isdir(real):
        candidates.extend((
            os.path.join(real, 'device', 'capabilities', 'key'),
            os.path.join(sysfs_node, 'device', 'capabilities', 'key'),
            os.path.join(os.path.dirname(real), 'capabilities', 'key'),
        ))
    else:
        parent = os.path.dirname(real)
        candidates.extend((
            os.path.join(parent, 'capabilities', 'key'),
            os.path.join(parent, 'device', 'capabilities', 'key'),
        ))
    value = None
    for candidate in candidates:
        value = _read_bitmap_file(candidate)
        if value is not None:
            break
    if value is None:
        return None
    joystick_bits = (
        ((1 << (BTN_GAMEPAD - BTN_JOYSTICK + 1)) - 1) << BTN_JOYSTICK
        | ((1 << (BTN_DPAD_RIGHT - BTN_DPAD_UP + 1)) - 1) << BTN_DPAD_UP
        | ((1 << (BTN_TRIGGER_HAPPY_MAX - BTN_TRIGGER_HAPPY + 1)) - 1)
        << BTN_TRIGGER_HAPPY
    )
    return bool(value & joystick_bits)


def _udev_rule_is_current():
    try:
        with open(UDEV_RULE_PATH, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return False
    return any(line.strip() == UDEV_RULE_VERSION_MARKER
               for line in text.splitlines())


def _node_owner_ready(path):
    """Return (ready, detail) for a /dev node owned by the current user."""
    try:
        st = os.stat(path)
    except OSError as exc:
        return False, str(exc)
    if st.st_uid == os.getuid():
        return True, ''
    return False, f'属主 uid={st.st_uid}，当前 uid={os.getuid()}'


def wait_hidraw_node_ready(path, *, timeout=INPUT_READY_TIMEOUT,
                           poll_interval=INPUT_READY_POLL_INTERVAL,
                           sleep=None):
    """Wait for an existing hidraw node to become owned by the current user.

    Nonexistent paths are tolerated for test doubles that stub dev.open().
    """
    if not path or not os.path.exists(path):
        return True
    sleep = sleep or time.sleep
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        ready, detail = _node_owner_ready(path)
        if ready:
            return True
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f'hidraw 节点属主未就绪: {path}（{detail}）；'
                '请检查 udev 规则或重新运行 sudo tools/setup_root.sh')
        remaining = max(0.0, deadline - time.monotonic())
        sleep(min(max(0.01, float(poll_interval)), remaining))


def wait_input_nodes_ready(hid_id, *, sysfs_root=None, dev_root=None,
                           timeout=INPUT_READY_TIMEOUT,
                           poll_interval=INPUT_READY_POLL_INTERVAL,
                           sleep=None):
    """Wait for the target hid device's input nodes to be udev-ready.

    Gamepad event nodes are required: if their devnode never becomes owned
    by the current user within the timeout, raise RuntimeError so the bridge
    aborts instead of silently leaking duplicate input.  Optional duplicate
    event/js nodes only produce a warning after the timeout.  When no input
    nodes exist at all (e.g. minimal test sysfs), return immediately.
    """
    if not hid_id:
        return True
    sleep = sleep or time.sleep
    deadline = time.monotonic() + max(0.0, float(timeout))
    pending_required = []
    pending_optional = []
    while True:
        entries = _input_entries_for_hid(hid_id, sysfs_root, dev_root)
        if not entries:
            return True
        pending_required = []
        pending_optional = []
        for sysfs_node, _rp, name, devnode in entries:
            ready, detail = _node_owner_ready(devnode)
            if ready:
                continue
            if name.startswith('event'):
                required = _input_event_is_joystick(sysfs_node) is not False
            else:
                required = False
            item = (devnode, name, detail)
            if required:
                pending_required.append(item)
            else:
                pending_optional.append(item)
        if not pending_required and not pending_optional:
            return True
        if time.monotonic() >= deadline:
            break
        remaining = max(0.0, deadline - time.monotonic())
        sleep(min(max(0.01, float(poll_interval)), remaining))
    if pending_required:
        nodes = '、'.join(str(devnode) for devnode, _name, _detail in
                         pending_required)
        details = '; '.join(f'{devnode}: {detail}' for devnode, _name, detail
                            in pending_required)
        raise RuntimeError(
            f'必需的 joystick 输入节点未就绪: {nodes}（{details}）；'
            '请检查 udev 规则或重新运行 sudo tools/setup_root.sh')
    for devnode, _name, detail in pending_optional:
        log.warning('可选输入节点未就绪，跳过: %s (%s)', devnode, detail)
    return True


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
    for sysfs_node, _rp, name, devnode in _input_entries_for_hid(
            hid_id, sysfs_root, dev_root):
        if not name.startswith('event'):
            if devnode.exists():
                _ensure_node_owner_access(devnode)
                if paths is not None:
                    paths.append(str(devnode))
            continue
        required = _input_event_is_joystick(sysfs_node) is not False
        _ensure_node_owner_access(devnode)
        try:
            fd = os.open(str(devnode), os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError as exc:
            # Only joystick event nodes are required; motion-sensor/touchpad
            # nodes are optional duplicates.  A required node denied here
            # must abort start instead of silently leaking input.
            if required and errors is not None:
                errors.append(f'无法打开必需输入节点 {devnode}: {exc}')
            if required:
                log.warning('无法打开必需输入节点 %s (permission denied: %s)',
                            devnode, exc)
            else:
                log.warning('skip 可选输入节点 %s (permission denied: %s)',
                            devnode, exc)
            continue
        except OSError as exc:
            if required:
                if errors is not None:
                    errors.append(f'无法打开 {devnode}: {exc}')
            else:
                log.warning('skip 可选输入节点 %s: %s', devnode, exc)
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
            if required and errors is not None:
                errors.append(f'无法独占必需输入节点 {devnode}: {exc}')
            if required:
                log.warning('无法独占必需输入节点 %s (permission denied: %s)',
                            devnode, exc)
            else:
                log.warning('skip 可选输入节点 %s (permission denied: %s)',
                            devnode, exc)
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            if required:
                if errors is not None:
                    errors.append(f'无法独占 {devnode}: {exc}')
            else:
                log.warning('skip 可选输入节点 %s: %s', devnode, exc)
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
    REAPER_POLL_INTERVAL = 0.05

    def __init__(self, bt: HidDevice, clock=None, sleep=None, *,
                 pipeline=None, reservoir=None, downsampler=None,
                 haptic_silence_level=None, max_pending_packets=None,
                 latency_byte=None, iso_out_queue_max=None, telemetry=None,
                 identity_store=None, busid=None, virtual_busid=None,
                 virtual_serial_present=False, control_arbiter_mode='off'):
        super().__init__()
        self.bt = bt
        self.debug = None
        self._identity_store = identity_store
        self._identity_key = None
        self._identity_source = IDENTITY_SOURCE_UNKNOWN
        self._identity_key_done = False
        self.virtual_busid = str(virtual_busid or busid or '')
        self.busid = self.virtual_busid
        self.virtual_serial_present = bool(virtual_serial_present)
        self._clock = clock
        self._sleep_fn = sleep
        self.lock = threading.Lock()
        self.ioctl_lock = threading.Lock()
        self._feature_lock = threading.Lock()
        self._observe_lock = threading.Lock()
        self._iso_out_cv = threading.Condition(self.lock)
        self.common47 = bytearray(47)
        self._control_mode = 'off'
        self.control_mode = 'off'
        self.control_arbiter_mode = 'off'
        self._control_overlay = {}
        self._control_overlay_valid_flags = {
            key: 0 for key in control_sink.VALID_FLAG_KEYS}
        self._control_base_seen = {
            field: False for field in control_sink.RESTORABLE_FIELDS}
        self._app_control_intent = {}
        self._app_control_intent_flags = {}
        self.control_coordinator = None
        self._control_coordinator = None
        self._last_control_release_report = None
        self.hid_in = None
        self.hid_in_queue = deque()
        self.iso_out_queue = deque()
        self._iso_out_meta = deque()
        self.telemetry = telemetry
        if iso_out_queue_max is None:
            self.ISO_OUT_QUEUE_MAX = type(self).ISO_OUT_QUEUE_MAX
        else:
            if isinstance(iso_out_queue_max, bool):
                raise ValueError('iso_out_queue_max must be a positive int')
            try:
                limit = int(iso_out_queue_max)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(
                    'iso_out_queue_max must be a positive int') from None
            if not 1 <= limit <= 16:
                raise ValueError(
                    'iso_out_queue_max must be in 1..16, got '
                    f'{iso_out_queue_max!r}')
            self.ISO_OUT_QUEUE_MAX = limit
        if pipeline is not None:
            if reservoir is not None or downsampler is not None:
                raise ValueError(
                    'pipeline cannot be combined with reservoir/downsampler')
            if (haptic_silence_level is not None
                    or max_pending_packets is not None
                    or latency_byte is not None):
                raise ValueError(
                    'pipeline cannot be combined with pipeline options')
            self.pipeline = pipeline
        else:
            self.pipeline = BtStreamPipeline(
                reservoir=reservoir, downsampler=downsampler,
                haptic_silence_level=haptic_silence_level,
                max_pending_packets=max_pending_packets,
                latency_byte=latency_byte)
        self.seq = 0
        self.rx_bt = 0
        self.rx_usb_out = 0
        self.hid_in_drops = 0
        self.rx_errors = 0
        self.bt_write_error = None
        self._resources_closed = False
        self.feature_cache = {}
        try:
            self.feature_cache = json.loads(FEATURE_CACHE.read_text())
        except Exception:
            pass
        self._local_features = {}
        self._firmware_snapshot = FirmwareSnapshot.unknown_snapshot()
        self.error = None
        self.feature_error = None
        self.stop = threading.Event()
        self.threads = []
        self._cleanup_done = False
        self._lifecycle_lock = threading.Lock()
        self._reaper = None
        self._exit_callback = None
        self._exit_callback_fired = False
        self._finish_close_done = False
        self.mic = MicStream()
        self.mic_enabled = False
        self.mic_packets = 0
        self.mic_denoise = None
        self._mic_control_lock = threading.RLock()
        self._mic_toggle_lock = threading.Lock()
        self.mic_level = 0.0
        self._mic_in_sumsq = 0.0
        self._mic_out_sumsq = 0.0
        self._mic_in_count = 0
        self._mic_out_count = 0
        self.iso_in_packets = 0
        self._mic_times = deque(maxlen=400)
        self._iso_times = deque(maxlen=400)
        self.configure_control_arbiter(control_arbiter_mode)

    def _guard_denoise_lifecycle(self, denoise):
        """Block lazy RNNoise recreation once the denoiser/backend is closed."""
        if denoise is None:
            return denoise
        if (getattr(denoise, '_bridge_lifecycle_guard', False)
                or getattr(denoise, '_bridge_closed', False)):
            return denoise
        backend_ref = weakref.ref(self)
        denoise_ref = weakref.ref(denoise)
        setter = getattr(denoise, 'set_rnnoise_enabled', None)
        if callable(setter):
            def guarded_set_rnnoise(enabled, *args, **kwargs):
                backend = backend_ref()
                target = denoise_ref()
                if backend is None or target is None:
                    return denoise
                with backend._mic_control_lock:
                    if (backend._resources_closed
                            or backend.stop.is_set()
                            or getattr(target, '_bridge_closed', False)):
                        return target
                    return setter(enabled, *args, **kwargs)
            try:
                denoise.set_rnnoise_enabled = guarded_set_rnnoise
            except Exception:
                pass
        closer = getattr(denoise, 'close', None)
        if callable(closer):
            def guarded_close(*args, **kwargs):
                target = denoise_ref()
                if target is not None:
                    try:
                        target._bridge_closed = True
                    except Exception:
                        pass
                return closer(*args, **kwargs)
            try:
                denoise.close = guarded_close
            except Exception:
                pass
        try:
            denoise._bridge_lifecycle_guard = True
        except Exception:
            pass
        return denoise

    def set_mic_controls(self, denoise=True, strength=0.5,
                         threshold_db=-38.0, rnnoise=False):
        """Configure the live denoise/RNNoise/gate chain for the virtual mic.

        Once the backend has been stopped or its native resources closed this
        is a safe no-op: a closed backend must never lazily recreate RNNoise
        or other native state that its one-shot ``close()`` would not release.
        """
        with self._mic_control_lock:
            if self._resources_closed or self.stop.is_set():
                return self
            d = self.mic_denoise
            if d is None:
                d = self._guard_denoise_lifecycle(MicDenoise(
                    strength=strength, enabled=denoise,
                    threshold_db=threshold_db, rnnoise=rnnoise))
                self.mic_denoise = d
            else:
                self._guard_denoise_lifecycle(d)
                d.set_strength(strength)
                d.set_enabled(denoise)
                d.set_rnnoise_enabled(rnnoise)
                d.set_threshold_db(threshold_db)
        return self

    def mic_summary(self):
        """Lightweight scalar microphone summary (no locks, no mic_status)."""
        alive = not self.stop.is_set()
        enabled = bool(self.mic_enabled)
        return {
            'packets': int(self.mic_packets),
            'enabled': enabled,
            'stream_active': bool(alive and enabled),
        }

    def mic_status(self):
        """Return microphone status for the virtual USB device.

        ``active`` keeps its historical meaning: the backend streaming loops
        are alive (``not self.stop.is_set()``).  It does not mean the host has
        enabled the microphone stream.  ``mic_enabled`` reports the host-side
        alt-setting stream request and ``stream_active`` is True only when the
        microphone is enabled on a live backend, matching ``MicBridge.status``
        semantics for the actual stream state.
        """
        d = self.mic_denoise
        alive = not self.stop.is_set()
        mic_enabled = bool(self.mic_enabled)
        stream_active = bool(alive and mic_enabled)
        if d is None:
            return {
                'active': alive,
                'mic_enabled': mic_enabled,
                'stream_active': stream_active,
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
            'active': alive,
            'mic_enabled': mic_enabled,
            'stream_active': stream_active,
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

    def _next_seq_locked(self) -> int:
        # Caller holds self.lock (and normally self.ioctl_lock so sequence
        # allocation order matches wire write order).
        seq = self.seq
        self.seq = (self.seq + 1) & 0x0F
        return seq

    def next_seq(self) -> int:
        with self.lock:
            return self._next_seq_locked()

    def _now(self) -> float:
        if self._clock is None:
            return time.monotonic()
        return self._clock()

    def _sleep(self, delay: float) -> None:
        if self._sleep_fn is None:
            time.sleep(delay)
        else:
            self._sleep_fn(delay)

    def _record_bt_write_error(self, exc):
        self.pipeline.record_bt_write_error()
        msg = f'BT write failed: {type(exc).__name__}: {exc}'
        self.bt_write_error = msg
        if self.error is None:
            self.error = msg
        log.warning('%s', msg)

    def _write_bt_locked(self, data) -> bool:
        # Caller holds self.ioctl_lock.
        try:
            self.bt.write_report(data)
            if self.debug is not None:
                try:
                    self.debug.record_output(data, source='bridge-bt')
                except Exception:
                    pass
            return True
        except (OSError, AttributeError, TypeError, ValueError) as exc:
            if self.debug is not None:
                try:
                    self.debug.record_output_error()
                except Exception:
                    pass
            self._record_bt_write_error(exc)
            return False

    def _send_bt_report(self, builder) -> bool:
        """Allocate the next output seq, build and write under ioctl_lock.

        Holding the same mutex across sequence allocation, report construction
        and the device write guarantees the 4-bit sequence order always
        matches the order reports reach the controller.
        """
        with self.ioctl_lock:
            with self.lock:
                seq = self._next_seq_locked()
            report = builder(seq)
            return self._write_bt_locked(report)

    # --- control ownership / observe+enforce (ADR-0013) ---
    @staticmethod
    def _normalize_control_mode(mode):
        if not isinstance(mode, str) or mode not in ('off', 'observe',
                                                      'enforce'):
            raise ValueError(f'invalid control_arbiter_mode: {mode!r}')
        return mode

    def configure_control_arbiter(self, mode='off'):
        """Select off / observe / enforce; off keeps the legacy byte paths."""
        mode = self._normalize_control_mode(mode)
        with self.ioctl_lock:
            with self.lock:
                self._control_overlay.clear()
                self._control_overlay_valid_flags = {
                    key: 0 for key in control_sink.VALID_FLAG_KEYS}
                self._control_mode = mode
                self.control_mode = mode
                self.control_arbiter_mode = mode
        with self._observe_lock:
            self._app_control_intent.clear()
            self._app_control_intent_flags.clear()
        coordinator = None
        if mode != 'off':
            sink = control_sink.BtControlSink(self)
            coordinator = control_sink.ControlCoordinator(
                sink, mode=mode, clock=self._now, sleep=self._sleep)
        self.control_coordinator = coordinator
        self._control_coordinator = coordinator
        return self

    def _refresh_control_overlay_flags_locked(self):
        overlay = self._control_overlay
        if overlay:
            self._control_overlay_valid_flags = (
                control_sink.derive_valid_flags(overlay.keys()))
        else:
            self._control_overlay_valid_flags = {
                key: 0 for key in control_sink.VALID_FLAG_KEYS}

    def _effective_common47_locked(self):
        """Return base common47 with only owned overlay fields/flags applied."""
        base = bytes(self.common47)
        overlay = self._control_overlay
        if not overlay:
            return base
        buf = bytearray(base)
        for field, value in overlay.items():
            control_sink.write_field_to_common(buf, field, value)
        flags = self._control_overlay_valid_flags
        if not any(flags.values()):
            flags = control_sink.derive_valid_flags(overlay.keys())
        buf[0] |= int(flags.get('valid_flag0', 0)) & 0xFF
        buf[1] |= int(flags.get('valid_flag1', 0)) & 0xFF
        buf[38] |= int(flags.get('valid_flag2', 0)) & 0xFF
        return bytes(buf)

    def _effective_common47(self):
        """Effective controller-facing common47 (base when no overlay)."""
        with self.lock:
            return self._effective_common47_locked()

    def clear_control_overlay(self, fields=None):
        """Remove owned overlay fields (all when fields is None)."""
        if fields is None:
            names = None
        elif isinstance(fields, str):
            names = [fields]
        else:
            names = list(fields)
            for field in names:
                if field not in control_sink.CONTROL_FIELDS:
                    raise ValueError(f'unknown control field: {field!r}')
        with self.ioctl_lock:
            with self.lock:
                if names is None:
                    self._control_overlay.clear()
                else:
                    for field in names:
                        self._control_overlay.pop(field, None)
                self._refresh_control_overlay_flags_locked()

    def control_base_value(self, field):
        """Return (base_seen, base_value) for a restorable control field."""
        if field not in control_sink.CONTROL_FIELDS:
            raise ValueError(f'unknown control field: {field!r}')
        if field not in control_sink.RESTORABLE_FIELDS:
            return False, None
        with self.lock:
            seen = bool(self._control_base_seen.get(field, False))
            if not seen:
                return False, None
            value = int(self.common47[hidproto.COMMON_OFFSETS[field]])
            return True, value

    def control_write(self, claim, values, valid_flags=None) -> bool:
        """Write only claimed fields through the BT bridge (ADR-0013).

        Runs under ioctl_lock so 4-bit sequence allocation matches wire order,
        records debug/error counters through the existing BT write path and
        updates only ``_control_overlay`` (never ``common47`` base).  Allowed
        while ``stop`` is set (for release reports) until resources close.
        """
        if not isinstance(claim, control_sink.ControlClaim):
            raise ValueError('control claim is required')
        raw_values = values
        if isinstance(raw_values, control_sink.LightState):
            raw_values = raw_values.as_dict()
        release_leds = False
        if isinstance(raw_values, Mapping) and not raw_values:
            supplied = (None if valid_flags is None
                        else control_sink.normalize_valid_flags(valid_flags))
            if (supplied == control_sink.RELEASE_LEDS_FLAGS
                    and bool(set(claim.fields) & control_sink.LED_FIELDS)):
                normalized = {}
                flags = dict(supplied)
                release_leds = True
            else:
                raise ValueError('control values must not be empty')
        else:
            normalized = control_sink.normalize_write_values(
                raw_values, allowed_fields=claim.fields)
            derived = control_sink.derive_valid_flags(normalized.keys())
            if valid_flags is None:
                flags = derived
            else:
                supplied = control_sink.normalize_valid_flags(valid_flags)
                if supplied != derived:
                    raise ValueError(
                        'valid_flags do not match written fields')
                flags = derived
        kwargs = control_sink.fields_to_hid_kwargs(normalized, flags)
        with self.ioctl_lock:
            if self._resources_closed:
                return False
            with self.lock:
                seq = self._next_seq_locked()
            report = hidproto.bt_output(seq, **kwargs)
            ok = self._write_bt_locked(report)
            if ok and normalized:
                with self.lock:
                    self._control_overlay.update(normalized)
                    self._refresh_control_overlay_flags_locked()
            return ok

    def note_app_control_write(self, fields=None, values=None,
                               valid_flags=None):
        """Record application control intent for observe-mode comparison.

        Only in-memory bookkeeping under _observe_lock; no device write and no
        lock on ioctl_lock/self.lock.  Legacy non-arbiter fields (mic LED,
        power save, etc.) are ignored because they are not claimable here.
        """
        if values is None:
            if isinstance(fields, control_sink.LightState):
                values = fields.as_dict()
                field_names = list(values)
            elif isinstance(fields, Mapping):
                values = fields
                field_names = list(values)
            else:
                raise ValueError('control intent values are required')
        else:
            if isinstance(values, control_sink.LightState):
                values = values.as_dict()
            if fields is None:
                if isinstance(values, Mapping):
                    field_names = list(values)
                else:
                    raise ValueError('control intent fields are required')
            elif isinstance(fields, str):
                field_names = [fields]
            elif isinstance(fields, Mapping):
                field_names = list(fields)
            else:
                field_names = list(fields)
        if not isinstance(values, Mapping):
            raise ValueError('control intent values must be a mapping')
        flags = (None if valid_flags is None
                 else control_sink.normalize_valid_flags(valid_flags))
        normalized = {}
        flag_presence = {}
        for field in field_names:
            if field not in control_sink.CONTROL_FIELDS:
                continue
            if field not in values:
                continue
            normalized[field] = control_sink.normalize_field_value(
                field, values[field])
            if flags is None:
                flag_presence[field] = True
            else:
                key, mask = control_sink.field_flag(field)
                flag_presence[field] = bool(flags[key] & mask)
        if normalized:
            with self._observe_lock:
                self._app_control_intent.update(normalized)
                self._app_control_intent_flags.update(flag_presence)
        return None

    def clear_app_control_intent(self):
        with self._observe_lock:
            self._app_control_intent.clear()
            self._app_control_intent_flags.clear()

    def _observe_conflicts_locked(self, common, host_valid):
        # Caller holds _observe_lock.
        conflicts = []
        for field, intent_value in self._app_control_intent.items():
            if field not in host_valid:
                continue
            host_value = control_sink.read_field_from_common(common, field)
            if (host_value != intent_value
                    or not self._app_control_intent_flags.get(field, True)):
                conflicts.append(field)
        return conflicts

    def control_snapshot(self):
        coordinator = getattr(self, 'control_coordinator', None)
        if coordinator is not None:
            try:
                return coordinator.snapshot()
            except Exception:
                pass
        mode = getattr(self, 'control_arbiter_mode', 'off') or 'off'
        return {
            'mode': mode,
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        }

    def control_status(self):
        return self.control_snapshot()

    # --- host (virtual USB) -> backend ---
    def on_hid_out(self, report: bytes) -> None:
        try:
            data = bytes(report)
        except (TypeError, ValueError):
            return
        if not data or data[0] != hidproto.USB_OUTPUT_ID:
            return
        common = data[1:48]
        if len(common) < 47:
            return
        mode = self._control_mode
        host_valid = control_sink.valid_fields_in_common(common)
        conflict_enforce = []
        conflict_observe = []
        with self.ioctl_lock:
            with self.lock:
                self.common47[:] = common
                self.rx_usb_out += 1
                for field in control_sink.RESTORABLE_FIELDS:
                    if field in host_valid:
                        self._control_base_seen[field] = True
                if mode == 'enforce':
                    effective = self._effective_common47_locked()
                    for field, app_value in self._control_overlay.items():
                        if field not in host_valid:
                            continue
                        host_value = control_sink.read_field_from_common(
                            common, field)
                        if host_value != app_value:
                            conflict_enforce.append(field)
                else:
                    effective = common
                if mode == 'observe':
                    with self._observe_lock:
                        conflict_observe = self._observe_conflicts_locked(
                            common, host_valid)
                seq = self._next_seq_locked()
            rep = bytearray(78)
            rep[0] = hidproto.BT_OUTPUT_ID
            rep[1] = seq << 4
            rep[2] = 0x10
            rep[3:50] = effective
            rep[74:78] = hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, rep)
            if not self._write_bt_locked(rep) and not self.stop.is_set():
                self.stop.set()
        coordinator = self.control_coordinator
        if coordinator is not None:
            conflicts = (conflict_enforce if mode == 'enforce'
                         else conflict_observe)
            if conflicts:
                try:
                    coordinator.record_foreign_write_conflicts(conflicts)
                except Exception:
                    pass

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
            telemetry = self.telemetry
            tel_enabled = bool(
                telemetry is not None
                and getattr(telemetry, 'enabled', False))
            queue = self.iso_out_queue
            meta = self._iso_out_meta
            consistent = True
            if tel_enabled:
                consistent = len(meta) == len(queue)
                if not consistent:
                    meta.clear()
            if len(queue) >= self.ISO_OUT_QUEUE_MAX:
                queue.popleft()
                if tel_enabled and consistent and meta:
                    meta.popleft()
                self.pipeline.record_iso_out_drop()
            queue.append(data)
            if tel_enabled:
                if len(meta) == len(queue) - 1:
                    meta.append((self._now(), len(data)))
                telemetry.record_iso_queue(
                    len(queue), age_ms=None,
                    available=(len(meta) == len(queue)))
            self._iso_out_cv.notify()

    def refresh_telemetry(self):
        """Refresh ISO queue telemetry after external queue mutation."""
        telemetry = getattr(self, 'telemetry', None)
        if telemetry is None or not getattr(telemetry, 'enabled', False):
            return
        with self._iso_out_cv:
            queue_len = len(self.iso_out_queue)
            available = len(self._iso_out_meta) == queue_len
        telemetry.record_iso_queue(
            queue_len, age_ms=None, available=available)

    def _record_bt_telemetry(self):
        telemetry = getattr(self, 'telemetry', None)
        if telemetry is None or not getattr(telemetry, 'enabled', False):
            return
        try:
            pending_len = sum(self.pipeline.pending_lengths())
            mode = self.pipeline.metrics()['mode']
        except Exception:
            return
        telemetry.record_bt(pending_len, mode)

    def _speaker_gain(self):
        state = self.uac_state
        mute, volume = state.read_mute_volume(UAC_PLAYBACK_UNIT, 0)
        return _uac.speaker_gain(mute, volume)

    def _mic_gain(self):
        state = self.uac_state
        mute, volume = state.read_mute_volume(UAC_MIC_UNIT, 0)
        return _uac.mic_gain(mute, volume)

    def speaker_gain(self):
        """Public reverse delegation to the patched _speaker_gain seam."""
        return self._speaker_gain()

    def mic_gain(self):
        """Public reverse delegation to the patched _mic_gain seam."""
        return self._mic_gain()

    def gain(self, unit=UAC_PLAYBACK_UNIT):
        """Public gain helper (playback by default, microphone for FU5)."""
        if unit == UAC_MIC_UNIT:
            return self.mic_gain()
        return self.speaker_gain()

    @staticmethod
    def _scale_s16(samples, gain):
        return scale_s16(samples, gain)

    @staticmethod
    def _s16_peak(samples):
        return s16_peak(samples)

    def _record_loop_error(self, kind, exc, counter):
        if counter == 'stream_errors':
            self.pipeline.record_stream_error()
        elif counter == 'iso_out_errors':
            self.pipeline.record_iso_out_error()
        elif counter == 'bt_write_errors':
            self.pipeline.record_bt_write_error()
        else:
            setattr(self, counter, getattr(self, counter) + 1)
        msg = f'{kind}: {type(exc).__name__}: {exc}'
        if self.error is None:
            self.error = msg
        self.stop.set()
        log.warning('%s', msg)

    def on_iso_out(self, frames: bytes) -> None:
        try:
            # Preserve the legacy empty/partial-frame and decode-error
            # ordering: parse once and validate frame count before taking
            # the per-block speaker gain snapshot, then hand the parsed block
            # to the pipeline for silence gating/queueing.
            arr = parse_iso_out_frames(frames)
            if arr is None:
                return
            gain = self._speaker_gain()
            self.pipeline.observe_parsed_block(arr, gain, self._now())
        except Exception as exc:
            self._record_loop_error('iso out', exc, 'iso_out_errors')
            return

    def fill_iso_in(self, max_bytes: int) -> bytes:
        return self._mic_fill(max_bytes)

    def _mic_read_stereo(self, frames, gain):
        mono = self._scale_s16(self.mic.read(frames), gain)
        proc = self.mic_denoise
        if proc is not None and mono.size:
            boost = MIC_INPUT_GAIN if getattr(proc, 'enabled', True) else 1.0
            x = mono.astype(np.float32) * (boost / 32768.0)
            np.clip(x, -1.0, 1.0, out=x)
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
        self._iso_times.append(self._now())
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

    @staticmethod
    def _unmute_mic_report(seq):
        return hidproto.bt_output(
            seq,
            valid_flag1=(hidproto.VALID_FLAG1_MIC_MUTE_LED
                         | hidproto.VALID_FLAG1_POWER_SAVE_CONTROL),
            mute_button_led=0,
            power_save_control=0)

    def set_mic(self, enable: bool) -> None:
        enable = bool(enable)
        with self._mic_toggle_lock:
            if enable == self.mic_enabled:
                return
            with self.ioctl_lock:
                # Update the stream flag and allocate the report sequence in
                # the same critical section as the write so stream loops can
                # never emit a packet with the new/old flag out of order with
                # this control report.
                with self.lock:
                    self.mic_enabled = enable
                    seq = self._next_seq_locked()
                self.mic.reset()
                ok = self._write_bt_locked(mic_control_report(seq, enable))
                if enable:
                    # Enabling the stream can leave the controller's hardware
                    # mute latched (e.g. after the host switched away and
                    # back), so send the unmute LED report again in the same
                    # ordered sequence.
                    with self.lock:
                        unmute_seq = self._next_seq_locked()
                    self._write_bt_locked(self._unmute_mic_report(unmute_seq))
            if not ok and not self.stop.is_set():
                self.stop.set()

    def on_audio_control(self, unit, selector, channel, value):
        self.uac_state.set(
            (int(unit), int(selector), int(channel)), int(value)
        )
        return None

    def get_audio_control(self, unit, selector, channel):
        return self.uac_state.get_optional(
            (int(unit), int(selector), int(channel))
        )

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

    # --- firmware snapshot / identity (ADR-0012) --------------------------
    def _set_firmware_snapshot(self, snapshot, *, allow_usable=True):
        if not isinstance(snapshot, FirmwareSnapshot):
            snapshot = FirmwareSnapshot.unknown_snapshot()
        current = getattr(self, '_firmware_snapshot', None)
        if (not allow_usable and isinstance(current, FirmwareSnapshot)
                and current.usable_for_profile):
            # A valid live/local snapshot is never masked by static/synthetic
            # fallbacks.
            return
        self._firmware_snapshot = snapshot

    def _clear_firmware_state(self):
        self._firmware_snapshot = FirmwareSnapshot.unknown_snapshot()
        local = getattr(self, '_local_features', None)
        if isinstance(local, dict):
            local.clear()

    def firmware_snapshot(self):
        """Read-only cached 0x20 firmware snapshot (never performs I/O)."""
        snapshot = getattr(self, '_firmware_snapshot', None)
        if isinstance(snapshot, FirmwareSnapshot):
            return snapshot
        return FirmwareSnapshot.unknown_snapshot()

    @staticmethod
    def _bridge_model_name(bt):
        product = getattr(bt, 'product', None)
        if isinstance(product, bool):
            product = None
        if product == 0x0CE6:
            return 'DualSense'
        if product == 0x0DF2:
            return 'DualSense Edge'
        name = str(getattr(bt, 'name', '') or '').lower()
        if 'dualsense' in name and 'edge' in name:
            return 'DualSense Edge'
        if 'dualsense' in name:
            return 'DualSense'
        return 'unknown'

    def _ensure_identity_key(self):
        if self._identity_key_done:
            return
        raw_uniq = normalize_mac(getattr(self.bt, 'uniq', ''))
        key = ''
        source = IDENTITY_SOURCE_UNKNOWN
        if raw_uniq:
            store = self._identity_store
            if store is None:
                store = IdentityStore()
                self._identity_store = store
            elif isinstance(store, (str, bytes, os.PathLike)):
                store = IdentityStore(os.fspath(store))
                self._identity_store = store
            key = store.device_key(IDENTITY_SOURCE_BRIDGE, raw_uniq)
            if key:
                source = IDENTITY_SOURCE_BRIDGE
        self._identity_key = key
        self._identity_source = source
        self._identity_key_done = True

    def identity_snapshot(self):
        """Return the immutable bridge identity (salted key only, no raw MAC)."""
        self._ensure_identity_key()
        firmware = self.firmware_snapshot()
        fingerprint = ''
        if firmware.usable_for_profile:
            fingerprint = firmware.fingerprint
        virtual_busid = str(
            getattr(self, 'virtual_busid', None)
            or getattr(self, 'busid', '') or '')
        return BridgeIdentity(
            device_key=self._identity_key or '',
            source=self._identity_source,
            model=self._bridge_model_name(self.bt),
            transport='bt_bridge_virtual_usb',
            link_kind='bt_bridge_virtual_usb',
            virtual_busid=virtual_busid,
            virtual_serial_present=bool(
                getattr(self, 'virtual_serial_present', False)),
            firmware_fingerprint=fingerprint,
        )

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
                    raw = bytes.fromhex(cached)
                    self._set_firmware_snapshot(
                        FirmwareSnapshot(source=FIRMWARE_SOURCE_STATIC_CACHE),
                        allow_usable=False)
                    return self._fit_length(raw, length)
                except ValueError:
                    pass
            self._set_firmware_snapshot(
                FirmwareSnapshot(source=FIRMWARE_SOURCE_SYNTHETIC),
                allow_usable=False)
            raw = bytearray(max(64, length))
            raw[0] = 0x20
            return bytes(raw[:length])
        return None

    def get_feature_report(self, report_id: int, length: int):
        length = max(1, int(length))
        live_data_seen = False
        live_bad = False
        try:
            with self._feature_lock:
                data = self.bt.get_feature(report_id, length)
            if data:
                live_data_seen = True
                if data[0] == report_id:
                    raw = bytes(data)
                    with self._feature_lock:
                        self._local_features[report_id] = raw
                    if report_id == 0x20:
                        snapshot = FirmwareSnapshot.from_raw(
                            raw, FIRMWARE_SOURCE_BRIDGE_LIVE)
                        if (snapshot.usable_for_profile
                                and snapshot.source
                                == FIRMWARE_SOURCE_BRIDGE_LIVE):
                            self._set_firmware_snapshot(snapshot)
                        else:
                            live_bad = True
                            self._set_firmware_snapshot(
                                FirmwareSnapshot.unknown_snapshot())
                            # Keep local cache raw for later local hits, but
                            # the current snapshot stays unknown/unusable.
                    return self._virtualize_feature(report_id, raw)[:length]
                live_bad = True
        except Exception:
            pass
        with self._feature_lock:
            local = self._local_features.get(report_id)
        if local is not None:
            raw = self._virtualize_feature(report_id, local)
            if report_id == 0x20:
                current = self.firmware_snapshot()
                if (current.usable_for_profile
                        and current.source in (
                            FIRMWARE_SOURCE_BRIDGE_LIVE,
                            FIRMWARE_SOURCE_BRIDGE_LOCAL)):
                    if current.source != FIRMWARE_SOURCE_BRIDGE_LOCAL:
                        self._set_firmware_snapshot(
                            current.with_source(
                                FIRMWARE_SOURCE_BRIDGE_LOCAL))
                else:
                    snapshot = FirmwareSnapshot.from_raw(
                        local, FIRMWARE_SOURCE_BRIDGE_LOCAL)
                    if snapshot.usable_for_profile:
                        self._set_firmware_snapshot(snapshot)
                    else:
                        self._set_firmware_snapshot(
                            FirmwareSnapshot.unknown_snapshot())
            return self._fit_length(raw, length)
        if report_id not in (0x05, 0x09):
            cached = self.feature_cache.get(f'{report_id:02x}')
            if cached:
                try:
                    raw = bytes.fromhex(cached)
                    if report_id == 0x09 and len(raw) > 6:
                        raw = self._virtualize_feature(report_id, raw)
                    if report_id == 0x20:
                        if live_bad:
                            self._set_firmware_snapshot(
                                FirmwareSnapshot(
                                    source=FIRMWARE_SOURCE_UNKNOWN),
                                allow_usable=True)
                        else:
                            self._set_firmware_snapshot(
                                FirmwareSnapshot(
                                    source=FIRMWARE_SOURCE_STATIC_CACHE),
                                allow_usable=False)
                    return self._fit_length(raw, length)
                except ValueError:
                    pass
        if report_id == 0x20 and live_bad:
            # A live response with the wrong report id or invalid payload is
            # unknown/unusable; do not fabricate a fingerprint from fallback.
            self._set_firmware_snapshot(
                FirmwareSnapshot(source=FIRMWARE_SOURCE_UNKNOWN),
                allow_usable=True)
            result = self._synthetic_feature(report_id, length)
            # Do not let the fallback helper overwrite the unknown state.
            self._set_firmware_snapshot(
                FirmwareSnapshot(source=FIRMWARE_SOURCE_UNKNOWN),
                allow_usable=True)
            return result
        result = self._synthetic_feature(report_id, length)
        if report_id == 0x20 and not live_data_seen:
            # No live data at all and no cache: zero synthetic fallback.
            self._set_firmware_snapshot(
                FirmwareSnapshot(source=FIRMWARE_SOURCE_SYNTHETIC),
                allow_usable=False)
        return result

    def set_feature_report(self, report_id: int, data: bytes) -> bool:
        setter = getattr(self.bt, 'set_feature', None)
        if setter is None:
            msg = f'BT device does not support feature SET 0x{report_id:02x}'
            self.feature_error = msg
            if self.error is None:
                self.error = msg
            return False
        try:
            with self._feature_lock:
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
            return self._write_bt_locked(data)

    def debug_metrics(self):
        """Read-only snapshot of bridge stream counters for the debug page."""
        with self.lock:
            pm = self.pipeline.metrics()
            return {
                'stream_mode': pm['mode'],
                'packets_full': int(pm['stream_packets_full']),
                'packets_haptics_only': int(
                    pm['stream_packets_haptics_only']),
                'fallbacks': int(pm['haptics_only_write_errors']),
                'stream_idle_transitions': int(
                    pm['stream_idle_transitions']),
                'stream_errors': int(pm['stream_errors']),
                'write_errors': int(pm['bt_write_errors']),
                'rx_bt': int(self.rx_bt),
                'rx_usb_out': int(self.rx_usb_out),
                'rx_errors': int(self.rx_errors),
                'hid_in_drops': int(self.hid_in_drops),
                'iso_in_packets': int(self.iso_in_packets),
                'mic_packets': int(self.mic_packets),
                'opus_discarded': int(pm['opus_discarded']),
                'haptics_only_available': bool(
                    pm['haptics_only_available']),
                'haptics_only_backoff': float(pm['haptics_only_backoff']),
                'haptics_only_retry_at': float(pm['haptics_only_retry_at']),
                'haptics_only_last_failure_at': float(
                    pm['haptics_only_last_failure_at']),
                'haptics_only_recovered_at': float(
                    pm['haptics_only_recovered_at']),
                'haptics_only_last_error': str(
                    pm['haptics_only_last_error']),
                'haptics_only_recoveries': int(
                    pm['haptics_only_recoveries']),
                'haptics_only_retries': int(pm['haptics_only_retries']),
                'feature_error': self.feature_error,
                'bt_write_error': self.bt_write_error,
            }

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
                            self._mic_times.append(self._now())
                        continue
                    if not (rtype & 0x01):
                        continue
                    # [2..64] of BT 0x31 is the 63-byte USB 0x01 report body.
                    usb_in = bytes([hidproto.USB_INPUT_ID]) + bytes(r[2:65])
                    if self.debug is not None:
                        try:
                            parsed = hidproto.parse_input_bt(bytes(r))
                            self.debug.record_input(
                                bytes(r), parsed=parsed, bus='bt')
                        except Exception:
                            pass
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
                queue_before = len(self.iso_out_queue)
                frames = self.iso_out_queue.popleft()
                telemetry = self.telemetry
                if (telemetry is not None
                        and getattr(telemetry, 'enabled', False)):
                    meta = self._iso_out_meta
                    if len(meta) == queue_before:
                        if meta:
                            enqueued, _byte_len = meta.popleft()
                            age_ms = (self._now() - enqueued) * 1000.0
                        else:
                            age_ms = None
                        telemetry.record_iso_queue(
                            len(self.iso_out_queue), age_ms=age_ms,
                            available=True)
                    else:
                        meta.clear()
                        telemetry.record_iso_queue(
                            len(self.iso_out_queue), age_ms=None,
                            available=False)
            try:
                self.on_iso_out(frames)
            except Exception as exc:
                self._record_loop_error('iso out', exc, 'iso_out_errors')
                return

    def stream_step(self, next_at):
        """Run one iteration of the stream send loop.

        Returns ``(next_at, keep_running)``.  Extracted so deterministic tests
        and offline tools can drive timing and writes via injected clock/sleep
        hooks without starting worker threads; ``_stream_loop`` is a thin
        wrapper preserving the original thread behavior.

        ``ioctl_lock`` spans the whole write transaction: refresh first
        common/mic + mode/generation snapshot, allocate 4-bit seq and 8-bit
        audio_seq, write 0x32 (with its failure fallback) or 0x36.  Both
        writes share the first common/mic snapshot and the 0x32 fallback
        reuses the attempted seq/audio_seq.  A stale failure whose plan no
        longer matches the stored generation/mode is dropped without writing
        a fallback or overriding the newer mode.
        """
        try:
            ticket = self.pipeline.reserve()
            if ticket is None:
                self._sleep(0.001)
                next_at = self._now()
                self._record_bt_telemetry()
                return next_at, True
            delay = next_at - self._now()
            if delay > 0:
                self._sleep(delay)
            idle = False
            with self.ioctl_lock:
                if self.stop.is_set():
                    return next_at, False
                # Refresh state at the serialized write point so a control
                # report written while we slept can never be reordered
                # behind a stream packet carrying the old mic flag.
                with self.lock:
                    common = self._effective_common47_locked()
                    mic = self.mic_enabled
                    plan = self.pipeline.prepare_write(
                        ticket, common47=common, mic=mic)
                    if plan is None:
                        idle = True
                    else:
                        seq = self._next_seq_locked()
                sent_plan = None
                if not idle:
                    first_kind = plan.kind
                    report, plan = self.pipeline.render(plan, seq=seq)
                    sent_plan = plan
                    if first_kind == WRITE_KIND_HAPTICS_ONLY:
                        short_write = False
                        try:
                            written = self.bt.write_report(report)
                            if (written is not None
                                    and written != len(report)):
                                short_write = True
                                raise OSError(
                                    f'short hidraw write '
                                    f'{written}/{len(report)}')
                            ok = True
                            if self.debug is not None:
                                try:
                                    self.debug.record_output(
                                        report, source='bridge-bt')
                                except Exception:
                                    pass
                        except (OSError, AttributeError,
                                TypeError, ValueError) as exc:
                            if self.debug is not None:
                                try:
                                    self.debug.record_output_error()
                                except Exception:
                                    pass
                            result = StreamWriteResult(
                                status=(WRITE_STATUS_SHORT if short_write
                                        else WRITE_STATUS_ERROR),
                                detail=str(exc))
                            # Firmware/link rejected 0x32 haptics-only:
                            # degrade 0x32 with backoff and fall back to 0x36
                            # using the same seq/audio_seq.  If the mode/
                            # generation changed during the blocked write,
                            # drop the stale plan and release its sequences.
                            with self.lock:
                                fallback_plan = (
                                    self.pipeline.on_write_failure(
                                        plan, result, now=self._now()))
                                if fallback_plan is None:
                                    self.seq = seq
                            if fallback_plan is None:
                                sent_plan = None
                                ok = True
                            else:
                                # Once the failure decision is made, a mode
                                # switch during this fallback write has the
                                # same inherent race as a normal 0x36 write.
                                report, plan = self.pipeline.render(
                                    fallback_plan, seq=seq)
                                ok = self._write_bt_locked(report)
                                sent_plan = plan
                    else:
                        ok = self._write_bt_locked(report)
            self._record_bt_telemetry()
            if idle:
                return next_at, True
            if not ok:
                self.pipeline.record_stream_error()
                self.stop.set()
                return next_at, False
            now = self._now()
            if sent_plan is not None:
                self.pipeline.record_send(sent_plan, now=now)
            next_at += STREAM_PERIOD
            if next_at < now:
                next_at = now + STREAM_PERIOD
            return next_at, True
        except Exception as exc:
            self._record_loop_error('stream', exc, 'stream_errors')
            return next_at, False

    def _stream_loop(self):
        next_at = self._now()
        while not self.stop.is_set():
            next_at, keep_running = self.stream_step(next_at)
            if not keep_running:
                return

    def _send_unmute_mic_report(self):
        return self._send_bt_report(self._unmute_mic_report)

    def start(self):
        # The controller may boot or reconnect in a persisted muted state;
        # sync the hardware mic mute with the host-side default (unmuted) so
        # Opus microphone packets carry audio instead of silence.
        try:
            if not self._send_unmute_mic_report():
                log.warning('初始化麦克风解除静音失败: %s',
                            self.bt_write_error or 'BT write failed')
        except Exception as exc:
            log.warning('初始化麦克风解除静音失败: %s', exc)
        with self._lifecycle_lock:
            for target in (self._rx_loop, self._iso_out_loop,
                           self._stream_loop):
                t = threading.Thread(target=target, daemon=True)
                t.start()
                self.threads.append(t)

    def close(self):
        """Explicitly release native codec/denoise resources (idempotent)."""
        self._clear_firmware_state()
        with self._mic_control_lock:
            if self._resources_closed:
                return
            self._resources_closed = True
            mic = getattr(self, 'mic', None)
            if mic is not None:
                close_fn = getattr(mic, 'close', None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
                else:
                    # Defensive fallback for legacy/plain mic test doubles
                    # that do not expose close().
                    decoder = getattr(mic, '_decoder', None)
                    if decoder is not None:
                        dec_close = getattr(decoder, 'close', None)
                        if callable(dec_close):
                            try:
                                dec_close()
                            except Exception:
                                pass
            pipeline = getattr(self, 'pipeline', None)
            if pipeline is not None:
                try:
                    pipeline.close()
                except Exception:
                    pass
            obj = getattr(self, 'mic_denoise', None)
            if obj is not None:
                close_fn = getattr(obj, 'close', None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
                else:
                    # MicDenoise has no close() in this tree; release its
                    # owned RNNoise state explicitly so __del__ is only a
                    # fallback.
                    rnnoise = getattr(obj, '_rnnoise', None)
                    if rnnoise is not None:
                        rn_close = getattr(rnnoise, 'close', None)
                        if callable(rn_close):
                            try:
                                rn_close()
                            except Exception:
                                pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    THREAD_JOIN_TIMEOUT = 0.5

    def _finish_close(self, *, reset_mic=False):
        """Reset/close resources once all worker threads have exited."""
        self._clear_firmware_state()
        with self._mic_control_lock:
            if self._finish_close_done:
                return
            self._finish_close_done = True
            if self._resources_closed:
                return
            if reset_mic:
                mic = getattr(self, 'mic', None)
                reset_fn = getattr(mic, 'reset', None)
                if callable(reset_fn):
                    try:
                        reset_fn()
                    except Exception:
                        pass
            self.close()

    def _deferred_reaper(self):
        """Wait for stuck worker threads, then finish deferred cleanup."""
        current = threading.current_thread()
        try:
            poll_interval = float(self.REAPER_POLL_INTERVAL)
        except (TypeError, ValueError):
            poll_interval = 0.05
        poll_interval = max(0.01, poll_interval)
        while True:
            with self._lifecycle_lock:
                alive = [t for t in self.threads
                         if t is not current and t.is_alive()]
                self.threads = alive
                if not alive:
                    break
            for t in alive:
                if t is current:
                    continue
                try:
                    t.join(timeout=poll_interval)
                except Exception:
                    pass
        try:
            try:
                self._finish_close(reset_mic=True)
            finally:
                self._fire_exit_callback()
        finally:
            with self._lifecycle_lock:
                if self._reaper is current:
                    self._reaper = None

    def _fire_exit_callback(self):
        with self._lifecycle_lock:
            callback = self._exit_callback
            if callback is None or self._exit_callback_fired:
                return
            if any(t.is_alive() for t in self.threads):
                return
            self._exit_callback = None
            self._exit_callback_fired = True
        try:
            callback()
        except Exception as exc:
            log.warning('deferred backend cleanup failed: %s', exc)

    def set_exit_callback(self, callback):
        """Run *callback* once all backend worker threads have exited."""
        if callback is None:
            return
        with self._lifecycle_lock:
            self._exit_callback = callback
            self._exit_callback_fired = False
            alive = [t for t in self.threads if t.is_alive()]
        if alive:
            self._schedule_reaper(alive)
        self._fire_exit_callback()

    def _schedule_reaper(self, alive):
        if not alive:
            return
        with self._lifecycle_lock:
            reaper = self._reaper
            if reaper is not None and reaper.is_alive():
                return
            reaper = threading.Thread(
                target=self._deferred_reaper,
                name='ds5-bridge-reaper',
                daemon=True)
            self._reaper = reaper
            reaper.start()

    def stop_all(self):
        self.stop.set()
        self._clear_firmware_state()
        with self._iso_out_cv:
            self._iso_out_cv.notify_all()
        current = threading.current_thread()
        try:
            timeout = float(self.THREAD_JOIN_TIMEOUT)
        except (TypeError, ValueError):
            timeout = 0.5
        with self._lifecycle_lock:
            pending = list(self.threads)
        for t in pending:
            if t is not current and t.is_alive():
                t.join(timeout=max(0.0, timeout))
        with self._lifecycle_lock:
            alive = [t for t in self.threads
                     if t is not current and t.is_alive()]
            self.threads = alive
            run_cleanup = not self._cleanup_done
            if run_cleanup:
                self._cleanup_done = True
        control_mode = self._control_mode
        if run_cleanup and control_mode == 'enforce':
            coordinator = self.control_coordinator
            if coordinator is not None:
                try:
                    self._last_control_release_report = (
                        coordinator.release_all(
                            max_attempts=2, retry_delay_ms=5))
                except Exception as exc:
                    log.warning('control release_all failed: %s', exc)
        mic_reset = False
        try:
            if run_cleanup:
                with self._mic_toggle_lock:
                    with self.ioctl_lock:
                        with self.lock:
                            self.mic_enabled = False
                            self.iso_out_queue.clear()
                            self._iso_out_meta.clear()
                            self.pipeline.clear()
                            self.hid_in = None
                            self.hid_in_queue.clear()
                            seq = self._next_seq_locked()
                        # Closing/resetting the decoder while a worker may
                        # still be inside packet()/on_iso_out() is unsafe for
                        # the surrounding native resources. Defer all native
                        # resource release until the threads have exited.
                        if not alive:
                            try:
                                self.mic.reset()
                                mic_reset = True
                            except Exception:
                                pass
                        self._write_bt_locked(mic_control_report(seq, False))
                if control_mode != 'enforce':
                    try:
                        off = triggers.effect_off()
                        self._send_bt_report(
                            lambda seq: hidproto.bt_output(
                                seq, right_effect=off, left_effect=off))
                    except Exception:
                        pass
        finally:
            if not alive:
                self._finish_close(reset_mic=not mic_reset)
                self._fire_exit_callback()
            else:
                # Do not block Bridge.stop() on a stuck worker, but ensure the
                # native resources are still released once it exits.
                self._schedule_reaper(alive)


class Bridge:
    """Owns the Bluetooth hidraw side, the USB/IP server and the vhci attach."""

    def __init__(self, port=3240, busid='1-1', *, sysfs_root=None, dev_root=None,
                 vhci_root=None, helper_runner=None, sleep=None,
                 input_timeout=None, poll_interval=None,
                 backend_options=None, identity_store=None,
                 virtual_serial_present=False, control_arbiter_mode='off'):
        mode = BridgeBackend._normalize_control_mode(control_arbiter_mode)
        self._requested_port = int(port)
        self.backend_options = backend_options
        self.identity_store = identity_store
        self.virtual_serial_present = bool(virtual_serial_present)
        self.control_arbiter_mode = mode
        self.port = int(port)
        self.busid = busid
        self.sysfs_root = sysfs_root
        self.dev_root = dev_root
        self.vhci_root = vhci_root
        self.helper_runner = helper_runner
        self._sleep = sleep
        self.input_timeout = (INPUT_READY_TIMEOUT if input_timeout is None
                              else float(input_timeout))
        self.poll_interval = (INPUT_READY_POLL_INTERVAL
                              if poll_interval is None
                              else float(poll_interval))
        self.lock = threading.RLock()
        self.dev = None
        self.backend = None
        self.server = None
        self.debug_state = None
        self.attached_port = None
        self._attached = False
        self.hid_id = None
        self.grabbed = []
        self.hidden_modes = {}
        self._error = None
        self._backend_errors = []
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
        self._driver_cleanup_msgs = []

    @staticmethod
    def _backend_accepts_mic_controls(backend):
        try:
            if getattr(backend, '_resources_closed', False):
                return False
        except Exception:
            pass
        stop_ev = getattr(backend, 'stop', None)
        is_set = getattr(stop_ev, 'is_set', None)
        if callable(is_set):
            try:
                if is_set():
                    return False
            except Exception:
                pass
        return True

    def set_mic_controls(self, denoise=True, strength=0.5,
                         threshold_db=-38.0, rnnoise=False):
        controls = (bool(denoise), float(strength), float(threshold_db),
                    bool(rnnoise))
        # Snapshot the backend under the bridge lock without calling into the
        # backend while holding it: stop() holds this lock across blocking
        # teardown work.  The backend's own closed/stop guard makes a stale
        # reference a safe no-op.
        with self.lock:
            self._mic_controls = controls
            backend = getattr(self, 'backend', None)
        if (backend is not None
                and hasattr(backend, 'set_mic_controls')
                and self._backend_accepts_mic_controls(backend)):
            backend.set_mic_controls(*controls)
        return self

    def debug_metrics(self):
        """Bridge backend telemetry (empty while no backend is running)."""
        backend = self.backend
        if backend is None or not hasattr(backend, 'debug_metrics'):
            return {}
        try:
            return backend.debug_metrics()
        except Exception:
            return {}

    def control_snapshot(self):
        """Delegate the fixed-schema control ownership snapshot to backend."""
        backend = _safe_attr(self, 'backend', None)
        getter = getattr(backend, 'control_snapshot', None)
        if callable(getter):
            try:
                result = getter()
                if isinstance(result, dict):
                    return result
            except Exception:
                pass
        mode = str(getattr(self, 'control_arbiter_mode', 'off') or 'off')
        return {
            'mode': mode,
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        }

    def control_status(self):
        """Alias for control_snapshot() (Engine/RuntimeStatus integration)."""
        return self.control_snapshot()

    def note_app_control_write(self, fields=None, values=None,
                               valid_flags=None):
        """Forward observe-mode app intent notes to the backend."""
        backend = _safe_attr(self, 'backend', None)
        note = getattr(backend, 'note_app_control_write', None)
        if not callable(note):
            return None
        try:
            return note(fields, values, valid_flags)
        except Exception:
            return None

    @property
    def control_coordinator(self):
        backend = _safe_attr(self, 'backend', None)
        return getattr(backend, 'control_coordinator', None)

    def mic_summary(self):
        """Lightweight bridge microphone summary (packets/enabled/stream)."""
        backend = getattr(self, 'backend', None)
        if backend is None:
            return None
        getter = getattr(backend, 'mic_summary', None)
        if not callable(getter):
            return None
        try:
            result = getter()
        except Exception:
            return None
        if not isinstance(result, dict):
            return None
        return dict(result)

    def mic_status(self):
        """Pass-through to the backend microphone status.

        Returns ``None`` when no backend (or no ``mic_status`` method) is
        available; otherwise the backend's raw result is returned unchanged
        and exceptions propagate to the caller.  Callers that need to
        distinguish "no backend" from a backend returning ``None`` must use
        :meth:`observe`'s ``backend_present``/``mic_status_available`` fields.
        """
        backend = getattr(self, 'backend', None)
        if backend is None:
            return None
        getter = getattr(backend, 'mic_status', None)
        if not callable(getter):
            return None
        return getter()

    def firmware_snapshot(self):
        """Delegate to the backend's cached firmware snapshot.

        Returns an immutable unknown snapshot when no backend/method exists or
        the backend fails; never performs HID I/O itself.
        """
        backend = _safe_attr(self, 'backend', None)
        if backend is None:
            return FirmwareSnapshot.unknown_snapshot()
        getter = getattr(backend, 'firmware_snapshot', None)
        if not callable(getter):
            return FirmwareSnapshot.unknown_snapshot()
        try:
            snapshot = getter()
        except Exception:
            return FirmwareSnapshot.unknown_snapshot()
        if isinstance(snapshot, FirmwareSnapshot):
            return snapshot
        return FirmwareSnapshot.unknown_snapshot()

    def identity_snapshot(self):
        """Delegate to the backend's immutable bridge identity."""
        backend = _safe_attr(self, 'backend', None)
        if backend is None:
            return BridgeIdentity.unknown()
        getter = getattr(backend, 'identity_snapshot', None)
        if not callable(getter):
            return BridgeIdentity.unknown()
        try:
            identity = getter()
        except Exception:
            return BridgeIdentity.unknown()
        if isinstance(identity, BridgeIdentity):
            return identity
        if isinstance(identity, dict):
            try:
                return BridgeIdentity(
                    device_key=str(identity.get('device_key', '') or ''),
                    source=str(identity.get('source', 'unknown')
                               or 'unknown'),
                    model=str(identity.get('model', 'unknown')
                              or 'unknown'),
                    transport=str(identity.get('transport', '') or ''),
                    link_kind=str(identity.get('link_kind', 'unknown')
                                  or 'unknown'),
                    virtual_busid=str(identity.get('virtual_busid', '')
                                      or ''),
                    virtual_serial_present=bool(
                        identity.get('virtual_serial_present', False)),
                    firmware_fingerprint=str(
                        identity.get('firmware_fingerprint', '') or ''),
                )
            except Exception:
                return BridgeIdentity.unknown()
        return BridgeIdentity.unknown()

    def _merged_error(self):
        parts = []

        def add(value):
            if value is None:
                return
            try:
                text = str(value).strip()
            except Exception:
                return
            if not text or text in parts:
                return
            if any(text in existing for existing in parts):
                return
            parts.append(text)

        add(_safe_attr(self, '_error', None))
        b = _safe_attr(self, 'backend', None)
        if b is not None:
            add(_safe_attr(b, 'error', None))
            add(_safe_attr(b, 'feature_error', None))
            add(_safe_attr(b, 'bt_write_error', None))
        try:
            backend_errors = list(
                _safe_attr(self, '_backend_errors', None) or [])
        except Exception:
            backend_errors = []
        for msg in backend_errors:
            add(msg)
        add(_safe_attr(self, 'driver_error', None))
        add(_safe_attr(self, 'detach_error', None))
        try:
            cleanup_errors = list(
                _safe_attr(self, 'cleanup_errors', None) or [])
        except Exception:
            cleanup_errors = []
        for msg in cleanup_errors:
            add(msg)
        return '; '.join(parts) if parts else None

    def observe(self, include_metrics=True):
        """Best-effort read-only observation without Bridge.lock or writes.

        This never starts threads, performs ioctls, mutates streams or calls
        the :attr:`running` property (which may record ``_error``).  Fields
        may be read across concurrent state changes and are therefore not an
        atomic snapshot.  ``metrics`` is only populated when
        ``include_metrics`` is true; metric and microphone reads are isolated
        so either failure does not affect the other fields.

        ``error`` uses the same deduplicated merge as the public
        :attr:`error` property (stored ``_error``, backend
        error/feature/write errors, captured backend errors and
        driver/detach/cleanup errors) but is computed read-only, so it never
        writes a lazy backend error into ``_error``.
        """
        backend = _safe_attr(self, 'backend', None)
        backend_present = backend is not None
        try:
            mic_status_available = bool(
                backend_present
                and callable(_safe_attr(backend, 'mic_status', None)))
        except Exception:
            mic_status_available = False
        running = False
        try:
            should_run = bool(_safe_attr(self, '_running', False))
        except Exception:
            should_run = False
        if should_run and backend_present:
            stop_ev = _safe_attr(backend, 'stop', None)
            try:
                stopped = bool(stop_ev is not None and stop_ev.is_set())
            except Exception:
                stopped = False
            running = not stopped
        try:
            error = self._merged_error()
        except Exception:
            error = None
        driver_state = _safe_attr(self, 'driver_state', None)
        driver_error = _safe_attr(self, 'driver_error', None)
        try:
            cleanup_errors = list(
                _safe_attr(self, 'cleanup_errors', None) or [])
        except Exception:
            cleanup_errors = []
        metrics = {}
        if include_metrics:
            try:
                result = self.debug_metrics()
                metrics = dict(result) if isinstance(result, dict) else {}
            except Exception:
                metrics = {}
        try:
            mic = self.mic_summary()
            if isinstance(mic, dict):
                mic = dict(mic)
        except Exception:
            mic = None
        return {
            'running': bool(running),
            'backend_present': backend_present,
            'mic_status_available': mic_status_available,
            'error': error,
            'driver_state': driver_state,
            'driver_error': driver_error,
            'cleanup_errors': cleanup_errors,
            'metrics': metrics,
            'mic': mic,
        }

    @property
    def error(self):
        return self._merged_error()

    @error.setter
    def error(self, value):
        self._error = value

    @property
    def running(self):
        if not _safe_attr(self, '_running', False):
            return False
        b = _safe_attr(self, 'backend', None)
        if b is not None:
            stop_ev = _safe_attr(b, 'stop', None)
            try:
                stopped = bool(
                    stop_ev is not None and stop_ev.is_set())
            except Exception:
                stopped = False
            if stopped:
                err = _safe_attr(b, 'error', None)
                if err and not _safe_attr(self, '_error', None):
                    self._error = err
                return False
        return True

    @running.setter
    def running(self, value):
        self._running = bool(value)

    def _record_cleanup_error(self, msg):
        log.warning('%s', msg)
        if msg not in self.cleanup_errors:
            self.cleanup_errors.append(msg)

    def _discard_cleanup_errors(self, needle):
        self.cleanup_errors = [msg for msg in self.cleanup_errors
                               if needle not in str(msg)]

    def _capture_backend_errors(self, backend):
        if backend is None:
            return
        for attr in ('error', 'feature_error', 'bt_write_error'):
            value = getattr(backend, attr, None)
            if value is None:
                continue
            text = str(value).strip()
            if text and text not in self._backend_errors:
                self._backend_errors.append(text)

    def _pending_cleanup_reasons(self):
        reasons = []
        if self._attached or self.attached_port is not None:
            reasons.append(self.detach_error or 'vhci 连接尚未 detach')
        if self.hidden_modes:
            reasons.append('原始蓝牙输入节点权限尚未恢复')
        if (self._driver_prepared or self._needs_generic_unbind
                or self._needs_playstation_bind
                or self.driver_state == 'restore_failed'):
            reasons.append(self.driver_error or 'HID 驱动绑定尚未恢复')
        if (self.dev is not None or self.backend is not None
                or self.server is not None or self.grabbed):
            reasons.append('桥接资源尚未释放')
        return reasons

    @property
    def retryable_cleanup(self):
        """True only when cleanup still has retryable pending state.

        One-shot diagnostics retained in ``cleanup_errors`` (for example a
        failing ``server.stop()`` whose resource reference was already
        released) do not make this true.
        """
        return bool(self._pending_cleanup_reasons())

    def _run_driver_helper(self, hid_id, mode):
        mode = str(mode)
        if mode not in (HELPER_MODE_GENERIC, HELPER_MODE_PLAYSTATION):
            raise RuntimeError(f'无效的 HID 驱动切换模式: {mode!r}')
        if not BT_DUALSENSE_HID_ID_RE.fullmatch(str(hid_id or '')):
            raise RuntimeError(f'无效的 DualSense HID 设备 ID: {hid_id!r}')
        if self.helper_runner is not None:
            try:
                result = self.helper_runner(hid_id, mode)
            except RuntimeError:
                raise
            except Exception as exc:
                raise RuntimeError(_helper_hint(
                    f'无法切换 HID 驱动 ({hid_id} -> {mode}): {exc}',
                    str(exc))) from exc
            rc = getattr(result, 'returncode', result)
            if isinstance(rc, int) and rc != 0:
                raise RuntimeError(_helper_hint(
                    f'无法切换 HID 驱动 ({hid_id} -> {mode}): 退出码 {rc}',
                    f'退出码 {rc}'))
            return
        _run_hid_driver_helper(hid_id, mode)

    def _prepare_driver_binding(self, hid_id):
        """Switch the physical BT DualSense to hid-generic via the root helper.

        The helper validates the device and handles ``ignore_special_drivers``
        internally (setting and restoring it around the bind).  A device left
        on hid-generic by a previous crash is adopted idempotently and is still
        restored to playstation on stop.
        """
        raw_hid_id = str(hid_id or '')
        if not _is_bt_dualsense_hid_id(hid_id):
            if raw_hid_id.upper().startswith(
                    ('0005:054C:0CE6', '0005:054C:0DF2')):
                raise RuntimeError(
                    f'无效的 DualSense HID 设备 ID: {hid_id!r}')
            return
        if not BT_DUALSENSE_HID_ID_RE.fullmatch(raw_hid_id):
            raise RuntimeError(f'无效的 DualSense HID 设备 ID: {hid_id!r}')
        self.hid_id = hid_id
        try:
            self._run_driver_helper(hid_id, HELPER_MODE_GENERIC)
        except RuntimeError as exc:
            # The root helper performs its own rollback (and restores
            # ignore_special_drivers).  Do not mark a restore as pending when
            # the switch itself failed before changing anything; otherwise a
            # missing setup_root would make Engine retry the helper forever.
            self._original_drivers = []
            self._driver_prepared = False
            self._needs_generic_unbind = False
            self._needs_playstation_bind = False
            self._generic_bound_by_us = False
            self.unbound_drivers = []
            self.driver_state = 'bound'
            raise RuntimeError(
                f'切换到 {DRIVER_HID_GENERIC} 驱动失败: {exc}') from exc
        self._original_drivers = [DRIVER_PLAYSTATION, DRIVER_HID_GENERIC]
        self._driver_prepared = True
        self._needs_generic_unbind = True
        self._needs_playstation_bind = True
        self._generic_bound_by_us = True
        self.unbound_drivers = []
        self.driver_state = 'detached'

    def _restore_driver_binding(self):
        if not self._driver_prepared:
            return True
        hid_id = self.hid_id or ''
        errors = []
        if hid_id and os.path.lexists(_devices_root(self.sysfs_root) / hid_id):
            try:
                self._run_driver_helper(hid_id, HELPER_MODE_PLAYSTATION)
            except RuntimeError as exc:
                errors.append(f'恢复 {DRIVER_PLAYSTATION} 驱动失败: {exc}')
        if errors:
            # Keep the pending restore state so a later stop() can retry and
            # the device is never silently left on hid-generic/unbound.
            self.driver_error = '; '.join(errors)
            self.driver_state = 'restore_failed'
            self._needs_generic_unbind = True
            self._needs_playstation_bind = True
            self._driver_prepared = True
            self._record_cleanup_error(self.driver_error)
            if self.driver_error not in self._driver_cleanup_msgs:
                self._driver_cleanup_msgs.append(self.driver_error)
            return False
        self._needs_generic_unbind = False
        self._needs_playstation_bind = False
        self._driver_prepared = False
        self.unbound_drivers = []
        self._original_drivers = []
        self._generic_bound_by_us = False
        for msg in getattr(self, '_driver_cleanup_msgs', []):
            self._discard_cleanup_errors(msg)
        self._driver_cleanup_msgs = []
        self.driver_error = None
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
            return True
        if st.st_uid != os.getuid():
            if _udev_rule_is_current():
                log.warning(
                    '无法隐藏原始蓝牙输入节点 %s: 节点属主 uid=%s 不是当前用户'
                    '（udev 尚未完成属主设置；如持续出现请重新运行 '
                    'sudo tools/setup_root.sh）',
                    path, st.st_uid)
            else:
                log.warning(
                    '无法隐藏原始蓝牙输入节点 %s: 节点不归当前用户所有'
                    '（未配置或未更新 udev 规则；请重新运行 '
                    'sudo tools/setup_root.sh）',
                    path)
            return False
        mode = st.st_mode & 0o777
        if mode == 0:
            mode = 0o600
        try:
            os.chmod(path, 0)
        except OSError as exc:
            log.warning('无法隐藏原始蓝牙输入节点 %s: %s', path, exc)
            return False
        self.hidden_modes[path] = mode
        return True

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
        if not failures:
            self._discard_cleanup_errors('恢复原始蓝牙输入节点权限失败')
        return failures

    def start(self):
        with self.lock:
            if self.running:
                return True
            # Reusing an incompletely stopped Bridge must not silently drop
            # pending vhci detach, hidden-node permission restore or HID
            # driver restore state.  Retry cleanup first and refuse to start
            # (preserving all state/errors) if anything is still pending.
            if self._pending_cleanup_reasons():
                try:
                    self.stop()
                except Exception as exc:
                    self._record_cleanup_error(f'启动前清理失败: {exc}')
                pending = self._pending_cleanup_reasons()
                if pending:
                    msg = '启动前清理未完成: ' + '; '.join(
                        str(reason) for reason in pending)
                    if not self._error:
                        self._error = msg
                    return False
            self.error = None
            self._backend_errors = []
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
            self._driver_cleanup_msgs = []
            self._attached = False
            self.attached_port = None
            if any(d.bus == 'usb' and not d.virtual for d in self._enumerate_all()):
                self.error = 'USB 手柄已连接，蓝牙桥接不启动'
                return False
            dev = find_device('bt', sysfs_root=self.sysfs_root,
                              dev_root=self.dev_root)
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
                    grab_hid_id = getattr(dev, 'hid_id', '') or hid_id or ''
                    # The driver switch rebinds the HID device; udev applies
                    # OWNER/MODE asynchronously to the freshly created nodes.
                    # Wait for ownership before grabbing/hiding so the
                    # physical controller cannot leak as duplicate input.
                    if grab_hid_id:
                        wait_hidraw_node_ready(
                            dev.path, timeout=self.input_timeout,
                            poll_interval=self.poll_interval,
                            sleep=self._sleep)
                        wait_input_nodes_ready(
                            grab_hid_id, sysfs_root=self.sysfs_root,
                            dev_root=self.dev_root,
                            timeout=self.input_timeout,
                            poll_interval=self.poll_interval,
                            sleep=self._sleep)
                else:
                    grab_hid_id = getattr(dev, 'hid_id', '') or hid_id or ''
                grab_errors = []
                grabbed_paths = []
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
                hide_errors = []
                for path in [dev.path] + grabbed_paths:
                    if self._hide_node(path):
                        continue
                    basename = os.path.basename(str(path))
                    if str(path) == str(dev.path):
                        hide_errors.append(f'无法隐藏蓝牙 hidraw 节点 {path}')
                        continue
                    if basename.startswith('event'):
                        sysfs_node = (_input_class_root(self.sysfs_root)
                                      / basename)
                        if _input_event_is_joystick(sysfs_node) is not False:
                            hide_errors.append(
                                f'无法隐藏必需的 joystick 输入节点 {path}')
                if hide_errors:
                    raise RuntimeError('; '.join(hide_errors))
                options = getattr(self, 'backend_options', None)
                if callable(options):
                    options = options()
                merged_options = dict(options or {})
                mode = getattr(self, 'control_arbiter_mode', 'off') or 'off'
                if ('control_arbiter_mode' not in merged_options
                        and mode != 'off'):
                    merged_options['control_arbiter_mode'] = mode
                backend = BridgeBackend(dev, **merged_options)
                # Configure identity/bus metadata after construction so the
                # historical backend_options forwarding stays exact.
                try:
                    store = getattr(self, 'identity_store', None)
                    if store is not None:
                        backend._identity_store = store
                        backend._identity_key = None
                        backend._identity_source = 'unknown'
                        backend._identity_key_done = False
                except Exception:
                    pass
                try:
                    backend.virtual_busid = str(self.busid or '')
                    backend.busid = backend.virtual_busid
                    backend.virtual_serial_present = bool(
                        getattr(self, 'virtual_serial_present', False))
                except Exception:
                    pass
                backend.debug = getattr(self, 'debug_state', None)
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
                        self._capture_backend_errors(backend)
                        try:
                            backend.stop_all()
                        except Exception as cleanup_exc:
                            self._record_cleanup_error(
                                f'停止桥接后端失败: {cleanup_exc}')
                        self._capture_backend_errors(backend)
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

    def _resolve_vhci_detach_target(self):
        if self.attached_port is not None:
            return self.attached_port
        resolver = getattr(vhci, 'resolve_attached_port', None)
        if not callable(resolver):
            return None
        try:
            if self.vhci_root is not None:
                return resolver(self.busid, vhci_root=self.vhci_root)
            return resolver(self.busid)
        except Exception as exc:
            log.warning('vhci detach target resolution failed: %s', exc)
            return None

    def _detach_vhci(self, attempts=2):
        if not self._attached and self.attached_port is None:
            # Nothing pending. Drop a stale detach error left behind by an
            # unrecoverable resolution failure whose attachment state was
            # already cleared, so callers stop retrying cleanup.
            if self.detach_error:
                self.detach_error = None
            return True
        target = self.attached_port
        unresolved = False
        if target is None:
            resolved = self._resolve_vhci_detach_target()
            if resolved is not None:
                target = resolved
                # Remember the resolved port so a later retry does not need
                # to re-read sysfs (and does not fall back to the remote busid).
                self.attached_port = resolved
            else:
                unresolved = True
                target = self.busid
        last_exc = None
        unrecoverable = False
        for attempt in range(max(1, int(attempts))):
            try:
                if self.vhci_root is not None:
                    vhci.detach(target, vhci_root=self.vhci_root)
                else:
                    vhci.detach(target)
            except vhci.DetachError as exc:
                last_exc = exc
                log.warning('vhci detach target %r cannot be resolved: %s',
                            target, exc)
                unrecoverable = True
                break
            except Exception as exc:
                last_exc = exc
                log.warning('vhci detach failed (%s) attempt %d/%d: %s',
                            target, attempt + 1, attempts, exc)
                continue
            self._attached = False
            self.attached_port = None
            self.detach_error = None
            self._discard_cleanup_errors('vhci detach failed')
            return True
        if unresolved:
            msg = (f'vhci detach failed: cannot resolve attached vhci port '
                   f'for busid {self.busid!r}: {last_exc}')
        else:
            msg = f'vhci detach failed ({target}): {last_exc}'
        self.detach_error = msg
        self._record_cleanup_error(msg)
        if unrecoverable or unresolved:
            # No valid target exists, so retrying the same detach write can
            # never succeed. Clear the pending attachment state to unblock
            # Bridge.start(); the error remains visible for diagnostics.
            self._attached = False
            self.attached_port = None
        return False

    def _close_deferred_device(self, dev):
        try:
            dev.close()
        except Exception as exc:
            self._record_cleanup_error(
                f'关闭蓝牙设备失败: {exc}')

    def stop(self):
        with self.lock:
            backend = None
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
                    self._capture_backend_errors(backend)
                    try:
                        backend.stop_all()
                    except Exception as exc:
                        self._record_cleanup_error(
                            f'停止桥接后端失败: {exc}')
                    self._capture_backend_errors(backend)
            finally:
                dev, self.dev = self.dev, None
                if dev is not None:
                    attach = getattr(backend, 'set_exit_callback', None)
                    if callable(attach):
                        attach(lambda d=dev: self._close_deferred_device(d))
                    else:
                        self._close_deferred_device(dev)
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
