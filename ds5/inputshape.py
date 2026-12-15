"""DualSense evdev input shaping on Linux.

This module creates one virtual gamepad through ``/dev/uinput`` (via
``libevdev``'s uinput helpers loaded with ctypes), grabs the real DualSense
gamepad evdev node and forwards its events with stick deadzone shaping
applied.  It also implements touchpad suppression and an honest rumble
toggle:

* touchpad enabled: the touchpad evdev node is never touched/grabbed.
* touchpad disabled: the touchpad evdev node is grabbed and its events are
  drained/discarded.
* rumble enabled: the virtual pad is cloned with the real pad's FF bits.
* rumble disabled: the virtual pad is cloned *without* EV_FF / EV_FF_STATUS
  capabilities, so games cannot upload or play rumble effects on it.

Only the Python standard library is used; libevdev is accessed with ctypes.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import math
import os
import re
import select
import struct
import threading
from dataclasses import dataclass
from typing import Mapping, Optional


# ---------------------------------------------------------------------------
# Linux input constants
# ---------------------------------------------------------------------------
EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
EV_FF = 0x15
EV_FF_STATUS = 0x17

SYN_REPORT = 0
SYN_DROPPED = 3

ABS_X = 0x00
ABS_Y = 0x01
ABS_RX = 0x03
ABS_RY = 0x04

LIBEVDEV_GRAB = 3
LIBEVDEV_UNGRAB = 4
LIBEVDEV_READ_FLAG_SYNC = 1
LIBEVDEV_READ_FLAG_NORMAL = 2
LIBEVDEV_READ_STATUS_SUCCESS = 0
LIBEVDEV_READ_STATUS_SYNC = 1
LIBEVDEV_UINPUT_OPEN_MANAGED = -2

# _IOW('E', 0x90, int) from <linux/input.h>
EVIOCGRAB = 0x40044590

STICK_AXES = {"L": (ABS_X, ABS_Y), "R": (ABS_RX, ABS_RY)}
STICK_CODES = frozenset((ABS_X, ABS_Y, ABS_RX, ABS_RY))

BASE_DEADZONE = 0.08
VIRTUAL_DEVICE_NAME = "DualSense Virtual Controller"

# Native Linux struct input_event: struct timeval (two longs) + u16 + u16 + s32.
INPUT_EVENT_STRUCT = struct.Struct("@llHHi")
INPUT_EVENT_SIZE = INPUT_EVENT_STRUCT.size


def pack_input_event(tv_sec, tv_usec, ev_type, code, value):
    """Pack a native ``struct input_event`` for writing to /dev/uinput."""
    return INPUT_EVENT_STRUCT.pack(
        int(tv_sec), int(tv_usec), int(ev_type), int(code), int(value)
    )


class _TimeVal(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


class InputEvent(ctypes.Structure):
    _fields_ = [
        ("time", _TimeVal),
        ("type", ctypes.c_uint16),
        ("code", ctypes.c_uint16),
        ("value", ctypes.c_int32),
    ]


class InputAbsInfo(ctypes.Structure):
    _fields_ = [
        ("value", ctypes.c_int32),
        ("minimum", ctypes.c_int32),
        ("maximum", ctypes.c_int32),
        ("fuzz", ctypes.c_int32),
        ("flat", ctypes.c_int32),
        ("resolution", ctypes.c_int32),
    ]


@dataclass(frozen=True)
class AxisInfo:
    minimum: int
    maximum: int
    center: int


# ---------------------------------------------------------------------------
# Pure deadzone math
# ---------------------------------------------------------------------------
def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def deadzone_fraction_from_percent(percent):
    """Map a 0..200 percent setting to a deadzone fraction.

    100 percent is the default 0.08 radial deadzone; 0 disables the
    deadzone, 200 doubles it to 0.16.
    """
    try:
        pct = float(percent)
    except (TypeError, ValueError):
        pct = 0.0
    if not math.isfinite(pct):
        pct = 0.0
    pct = _clamp(pct, 0.0, 200.0)
    return BASE_DEADZONE * pct / 100.0


def _normalize_axis(value, center, minv, maxv):
    v = _clamp(float(value), float(minv), float(maxv))
    if v < center:
        span = center - minv
        if span <= 0:
            return 0.0
        return (v - center) / span
    if v > center:
        span = maxv - center
        if span <= 0:
            return 0.0
        return (v - center) / span
    return 0.0


def _denormalize_axis(n, center, minv, maxv):
    n = _clamp(float(n), -1.0, 1.0)
    if n < 0:
        span = center - minv
    else:
        span = maxv - center
    value = center + n * span
    # Keep endpoint values exact and clamp rounding back into the range.
    return int(_clamp(int(round(value)), minv, maxv))


def apply_to_value(value, center, minv, maxv, deadzone_fraction):
    """Apply a 1D deadzone + rescale to ``value``.

    Values inside the deadzone collapse to ``center`` (0 for a centered
    stick).  Outside it the remaining range is rescaled so the axis
    endpoints still map to ``minv``/``maxv`` (full travel).  Output is
    monotonic in the input value.
    """
    if maxv <= minv:
        return int(center)
    dz = float(deadzone_fraction)
    if not math.isfinite(dz) or dz < 0.0:
        dz = 0.0
    v = _clamp(float(value), float(minv), float(maxv))
    if dz <= 0.0:
        return int(round(v))
    if dz >= 1.0:
        return int(center)
    n = _normalize_axis(v, center, minv, maxv)
    a = abs(n)
    if a <= dz:
        return int(center)
    scaled = (a - dz) / (1.0 - dz)
    if n < 0:
        scaled = -scaled
    return _denormalize_axis(scaled, center, minv, maxv)


def apply_radial_deadzone(
    x, y,
    center_x, min_x, max_x,
    center_y, min_y, max_y,
    deadzone_fraction,
):
    """Apply a radial deadzone to a 2D stick vector.

    Normalizes each axis by its own asymmetric half-range, zeroes vectors
    inside the circle, and rescales the remainder to full travel while
    preserving direction.
    """
    dz = float(deadzone_fraction)
    if not math.isfinite(dz) or dz < 0.0:
        dz = 0.0
    if max_x <= min_x or max_y <= min_y:
        return int(center_x), int(center_y)
    nx = _normalize_axis(x, center_x, min_x, max_x)
    ny = _normalize_axis(y, center_y, min_y, max_y)
    if dz <= 0.0:
        return (
            _denormalize_axis(nx, center_x, min_x, max_x),
            _denormalize_axis(ny, center_y, min_y, max_y),
        )
    if dz >= 1.0:
        return int(center_x), int(center_y)
    mag = math.hypot(nx, ny)
    if mag <= dz:
        return int(center_x), int(center_y)
    new_mag = (mag - dz) / (1.0 - dz)
    scale = new_mag / mag
    return (
        _denormalize_axis(nx * scale, center_x, min_x, max_x),
        _denormalize_axis(ny * scale, center_y, min_y, max_y),
    )


# ---------------------------------------------------------------------------
# /proc/bus/input/devices discovery
# ---------------------------------------------------------------------------
def _handlers_event_node(text):
    match = re.search(r"(?:^|\s)(event\d+)(?:\s|$)", text)
    return "/dev/input/" + match.group(1) if match else None


def parse_input_devices(text):
    """Parse /proc/bus/input/devices text into DualSense event nodes.

    Returns a dict with keys ``pad``, ``motion``, ``touchpad`` and ``jack``;
    each value is an event node path or None when absent.  The virtual
    "DualSense Virtual Controller" node is intentionally not matched as a
    physical pad.
    """
    result = {"pad": None, "motion": None, "touchpad": None, "jack": None}

    def classify(name, node):
        if not name or node is None or "DualSense" not in name:
            return
        if "Motion Sensors" in name:
            key = "motion"
        elif name.endswith("Touchpad") or " Touchpad" in name:
            key = "touchpad"
        elif "Headset Jack" in name:
            key = "jack"
        elif "Wireless Controller" in name and "Virtual" not in name:
            key = "pad"
        else:
            return
        if result[key] is None:
            result[key] = node

    name = ""
    node = None

    def flush():
        nonlocal name, node
        classify(name, node)
        name = ""
        node = None

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            flush()
            continue
        if line.startswith("N:"):
            rest = line.split("Name=", 1)
            if len(rest) == 2:
                value = rest[1].strip()
                if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
                    value = value[1:-1]
                name = value
        elif line.startswith("H:"):
            rest = line.split("Handlers=", 1)
            if len(rest) == 2:
                node = _handlers_event_node(rest[1])
    flush()
    return result


def find_dualsense_evdevs(proc_path="/proc/bus/input/devices"):
    """Find DualSense evdev nodes by parsing /proc/bus/input/devices."""
    try:
        with open(proc_path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return {"pad": None, "motion": None, "touchpad": None, "jack": None}
    return parse_input_devices(text)


# ---------------------------------------------------------------------------
# libevdev ctypes bindings (loaded lazily so pure math tests need no hardware)
# ---------------------------------------------------------------------------
_LIB = None
_LIB_LOCK = threading.Lock()


def _load_libevdev():
    global _LIB
    if _LIB is not None:
        return _LIB
    with _LIB_LOCK:
        if _LIB is not None:
            return _LIB
        candidates = (
            "libevdev.so.2",
            "/usr/lib/libevdev.so.2",
            "/usr/lib/x86_64-linux-gnu/libevdev.so.2",
            "/usr/lib/aarch64-linux-gnu/libevdev.so.2",
        )
        lib = None
        last_error = None
        for cand in candidates:
            try:
                lib = ctypes.CDLL(cand)
                break
            except OSError as exc:
                last_error = exc
        if lib is None:
            raise OSError(f"libevdev.so.2 not found: {last_error}")

        c_void_p = ctypes.c_void_p
        lib.libevdev_new_from_fd.argtypes = [ctypes.c_int, ctypes.POINTER(c_void_p)]
        lib.libevdev_new_from_fd.restype = ctypes.c_int
        lib.libevdev_free.argtypes = [c_void_p]
        lib.libevdev_free.restype = None
        lib.libevdev_grab.argtypes = [c_void_p, ctypes.c_int]
        lib.libevdev_grab.restype = ctypes.c_int
        lib.libevdev_set_name.argtypes = [c_void_p, ctypes.c_char_p]
        lib.libevdev_set_name.restype = None
        lib.libevdev_disable_event_code.argtypes = [
            c_void_p, ctypes.c_uint, ctypes.c_uint
        ]
        lib.libevdev_disable_event_code.restype = ctypes.c_int
        lib.libevdev_disable_event_type.argtypes = [c_void_p, ctypes.c_uint]
        lib.libevdev_disable_event_type.restype = ctypes.c_int
        lib.libevdev_has_event_type.argtypes = [c_void_p, ctypes.c_uint]
        lib.libevdev_has_event_type.restype = ctypes.c_int
        lib.libevdev_has_event_code.argtypes = [
            c_void_p, ctypes.c_uint, ctypes.c_uint
        ]
        lib.libevdev_has_event_code.restype = ctypes.c_int
        lib.libevdev_get_abs_info.argtypes = [c_void_p, ctypes.c_uint]
        lib.libevdev_get_abs_info.restype = ctypes.POINTER(InputAbsInfo)
        lib.libevdev_uinput_create_from_device.argtypes = [
            c_void_p, ctypes.c_int, ctypes.POINTER(c_void_p)
        ]
        lib.libevdev_uinput_create_from_device.restype = ctypes.c_int
        lib.libevdev_uinput_destroy.argtypes = [c_void_p]
        lib.libevdev_uinput_destroy.restype = None
        lib.libevdev_uinput_get_fd.argtypes = [c_void_p]
        lib.libevdev_uinput_get_fd.restype = ctypes.c_int
        lib.libevdev_uinput_get_devnode.argtypes = [c_void_p]
        lib.libevdev_uinput_get_devnode.restype = ctypes.c_char_p
        lib.libevdev_next_event.argtypes = [
            c_void_p, ctypes.c_uint, ctypes.POINTER(InputEvent)
        ]
        lib.libevdev_next_event.restype = ctypes.c_int

        _LIB = lib
        return _LIB


# ---------------------------------------------------------------------------
# Settings helpers
# ---------------------------------------------------------------------------
def _has_setting(settings, key):
    if settings is None:
        return False
    if isinstance(settings, Mapping):
        return key in settings
    data = getattr(settings, "data", None)
    if isinstance(data, Mapping):
        return key in data
    return hasattr(settings, key)


def _read_setting(settings, key, default):
    if settings is None:
        return default
    if isinstance(settings, Mapping):
        return settings.get(key, default)
    data = getattr(settings, "data", None)
    if isinstance(data, Mapping):
        return data.get(key, default)
    getter = getattr(settings, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except TypeError:
            pass
    return getattr(settings, key, default)


# ---------------------------------------------------------------------------
# InputShaper
# ---------------------------------------------------------------------------
class InputShaper:
    """Clone, grab and shape the DualSense gamepad evdev stream.

    Construction discovers the DualSense nodes, opens the real pad evdev
    (without grabbing it) and creates one "DualSense Virtual Controller"
    uinput device cloning its capabilities.  ``start()`` grabs the real pad
    and starts forwarding; ``stop()`` ungrabs, joins workers and destroys the
    uinput device.
    """

    VIRTUAL_NAME = VIRTUAL_DEVICE_NAME

    def __init__(self, settings=None, *, pad_path=None, touchpad_path=None):
        self._lock = threading.RLock()
        self._uinput_lock = threading.RLock()

        self._running = False
        self._grabbed = False
        self._stop_event = None
        self._pad_thread = None
        self._pad_fd = None
        self._dev = None

        self._uinput = None
        self._uifd = None
        self._clone_dev = None
        self._clone_fd = None
        self.virtual_devnode = None

        self._axes = {}
        self._stick_state = {}
        self._last_stick_out = {}

        self._touch_fd = None
        self._touch_stop = None
        self._touch_thread = None

        self.stick_dz_L = 0.0
        self.stick_dz_R = 0.0
        self.touchpad_enabled = True
        self.rumble_enabled = True

        devs = find_dualsense_evdevs()
        self.devs = devs
        self.pad_path = pad_path if pad_path is not None else devs.get("pad")
        self.touchpad_path = (
            touchpad_path if touchpad_path is not None else devs.get("touchpad")
        )
        if not self.pad_path:
            raise FileNotFoundError(
                "DualSense gamepad evdev node not found in /proc/bus/input/devices"
            )

        if settings is not None:
            self._apply_settings(settings)

        try:
            self._open_pad_locked()
            self._create_uinput_locked()
        except Exception:
            self.stop()
            raise

    # -- settings ---------------------------------------------------------
    def _apply_settings(self, settings):
        if _has_setting(settings, "stick_dz_L"):
            try:
                value = float(_read_setting(settings, "stick_dz_L", 0.0) or 0.0)
            except (TypeError, ValueError):
                value = 0.0
            self.stick_dz_L = _clamp(value, 0.0, 200.0)
        if _has_setting(settings, "stick_dz_R"):
            try:
                value = float(_read_setting(settings, "stick_dz_R", 0.0) or 0.0)
            except (TypeError, ValueError):
                value = 0.0
            self.stick_dz_R = _clamp(value, 0.0, 200.0)
        if _has_setting(settings, "touchpad_enabled"):
            self.touchpad_enabled = bool(
                _read_setting(settings, "touchpad_enabled", True)
            )
        if _has_setting(settings, "rumble_enabled"):
            self.rumble_enabled = bool(
                _read_setting(settings, "rumble_enabled", True)
            )

    def update(self, settings):
        """Apply new settings live (stick_dz_L/R, touchpad/rumble toggles)."""
        with self._lock:
            old_rumble = self.rumble_enabled
            old_touch = self.touchpad_enabled
            self._apply_settings(settings)

            if self.rumble_enabled != old_rumble and self._uinput is not None:
                with self._uinput_lock:
                    self._destroy_uinput_locked()
                    self._create_uinput_locked()
                    self._last_stick_out.clear()

            if self._running and self.touchpad_enabled != old_touch:
                self._apply_touchpad_locked()

    def _deadzone_for_side(self, side):
        pct = self.stick_dz_L if side == "L" else self.stick_dz_R
        return deadzone_fraction_from_percent(pct)

    # -- physical pad -----------------------------------------------------
    def _open_pad_locked(self):
        lib = _load_libevdev()
        fd = os.open(self.pad_path, os.O_RDONLY | os.O_NONBLOCK)
        dev = ctypes.c_void_p()
        rc = lib.libevdev_new_from_fd(fd, ctypes.byref(dev))
        if rc < 0:
            os.close(fd)
            raise OSError(-rc, f"libevdev_new_from_fd({self.pad_path}): "
                              f"{os.strerror(-rc)}")
        self._pad_fd = fd
        self._dev = dev

        axes = {}
        for code in STICK_CODES:
            info_ptr = lib.libevdev_get_abs_info(dev, code)
            if info_ptr:
                info = info_ptr.contents
                minv = int(info.minimum)
                maxv = int(info.maximum)
                if maxv <= minv:
                    minv, maxv = -32768, 32767
                # Use the actual evdev range.  On hid-playstation this is
                # 0..255 with center 128 (the kernel is not scaling it to
                # -32768..32767), while other kernels/drivers may expose
                # -32768..32767 with center 0.  (min+max+1)//2 yields both.
                center = (minv + maxv + 1) // 2
                axes[code] = AxisInfo(minv, maxv, center)
            else:
                axes[code] = AxisInfo(-32768, 32767, 0)
        self._axes = axes
        self._stick_state = {code: info.center for code, info in axes.items()}
        self._last_stick_out = {}

    def _close_pad_locked(self):
        if self._dev is not None:
            try:
                _load_libevdev().libevdev_free(self._dev)
            except Exception:
                pass
            self._dev = None
        if self._pad_fd is not None:
            try:
                os.close(self._pad_fd)
            except OSError:
                pass
            self._pad_fd = None

    def _release_pad_grab_locked(self):
        if self._grabbed and self._dev is not None:
            try:
                _load_libevdev().libevdev_grab(self._dev, LIBEVDEV_UNGRAB)
            except Exception:
                pass
            self._grabbed = False

    # -- virtual uinput gamepad ------------------------------------------
    def _create_uinput_locked(self):
        lib = _load_libevdev()
        with self._uinput_lock:
            clone_fd = os.open(self.pad_path, os.O_RDONLY | os.O_NONBLOCK)
            clone_dev = ctypes.c_void_p()
            have_clone = False
            uidev = ctypes.c_void_p()
            have_uidev = False
            try:
                rc = lib.libevdev_new_from_fd(clone_fd, ctypes.byref(clone_dev))
                if rc < 0:
                    raise OSError(
                        -rc,
                        f"libevdev_new_from_fd({self.pad_path}): {os.strerror(-rc)}",
                    )
                have_clone = True
                lib.libevdev_set_name(clone_dev, self.VIRTUAL_NAME.encode("utf-8"))

                if not self.rumble_enabled:
                    # Honest rumble disable: strip all FF capabilities from the
                    # cloned device so games' EV_FF uploads cannot target it.
                    for code in range(0x80):
                        if lib.libevdev_has_event_code(clone_dev, EV_FF, code):
                            lib.libevdev_disable_event_code(clone_dev, EV_FF, code)
                    lib.libevdev_disable_event_type(clone_dev, EV_FF)
                    lib.libevdev_disable_event_type(clone_dev, EV_FF_STATUS)

                rc = lib.libevdev_uinput_create_from_device(
                    clone_dev, LIBEVDEV_UINPUT_OPEN_MANAGED, ctypes.byref(uidev)
                )
                if rc < 0:
                    raise OSError(
                        -rc,
                        f"failed to create virtual uinput device: {os.strerror(-rc)}",
                    )
                have_uidev = True
                uifd = lib.libevdev_uinput_get_fd(uidev)
                devnode_ptr = lib.libevdev_uinput_get_devnode(uidev)
                self.virtual_devnode = (
                    devnode_ptr.decode("utf-8", "replace") if devnode_ptr else None
                )
                self._uinput = uidev
                self._uifd = uifd
                # Keep the clone alive until the uinput device is destroyed.
                self._clone_dev = clone_dev
                self._clone_fd = clone_fd
            except Exception:
                if have_uidev:
                    lib.libevdev_uinput_destroy(uidev)
                if have_clone:
                    lib.libevdev_free(clone_dev)
                try:
                    os.close(clone_fd)
                except OSError:
                    pass
                raise

    def _destroy_uinput_locked(self):
        lib = None
        try:
            lib = _load_libevdev()
        except Exception:
            pass
        with self._uinput_lock:
            if self._uinput is not None:
                if lib is not None:
                    try:
                        lib.libevdev_uinput_destroy(self._uinput)
                    except Exception:
                        pass
                self._uinput = None
                self._uifd = None
                self.virtual_devnode = None
            if self._clone_dev is not None:
                if lib is not None:
                    try:
                        lib.libevdev_free(self._clone_dev)
                    except Exception:
                        pass
                self._clone_dev = None
            if self._clone_fd is not None:
                try:
                    os.close(self._clone_fd)
                except OSError:
                    pass
                self._clone_fd = None

    # -- touchpad grab/discard -------------------------------------------
    def _apply_touchpad_locked(self):
        if not self._running:
            return
        if not self.touchpad_enabled:
            if self._touch_fd is None and self.touchpad_path:
                self._grab_touchpad_locked()
        else:
            self._stop_touchpad_locked()

    def _grab_touchpad_locked(self):
        fd = os.open(self.touchpad_path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(fd, EVIOCGRAB, struct.pack("i", 1))
        except Exception:
            os.close(fd)
            raise
        stop = threading.Event()
        thread = threading.Thread(
            target=self._touch_loop,
            args=(fd, stop),
            name="ds5-inputshape-touchpad",
            daemon=True,
        )
        self._touch_fd = fd
        self._touch_stop = stop
        self._touch_thread = thread
        thread.start()

    def _stop_touchpad_locked(self):
        fd = self._touch_fd
        stop = self._touch_stop
        thread = self._touch_thread
        self._touch_fd = None
        self._touch_stop = None
        self._touch_thread = None
        if stop is not None:
            stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        if fd is not None:
            try:
                fcntl.ioctl(fd, EVIOCGRAB, struct.pack("i", 0))
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    @staticmethod
    def _touch_loop(fd, stop_event):
        while not stop_event.is_set():
            try:
                ready, _, _ = select.select([fd], [], [], 0.05)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                while True:
                    data = os.read(fd, 65536)
                    if not data:
                        break
            except BlockingIOError:
                pass
            except OSError:
                break

    # -- lifecycle --------------------------------------------------------
    def start(self):
        """Grab the real pad, start forwarding and enable touchpad shaping."""
        with self._lock:
            if self._running:
                return
            if self._dev is None:
                self._open_pad_locked()
            if self._uinput is None:
                self._create_uinput_locked()

            lib = _load_libevdev()
            rc = lib.libevdev_grab(self._dev, LIBEVDEV_GRAB)
            if rc < 0:
                raise OSError(
                    -rc,
                    f"failed to grab {self.pad_path}: {os.strerror(-rc)}",
                )
            self._grabbed = True
            self._stop_event = threading.Event()
            self._last_stick_out.clear()
            try:
                self._running = True
                self._apply_touchpad_locked()
                thread = threading.Thread(
                    target=self._pad_loop,
                    args=(self._stop_event,),
                    name="ds5-inputshape-pad",
                    daemon=True,
                )
                self._pad_thread = thread
                thread.start()
            except Exception:
                self._running = False
                self._stop_event.set()
                self._stop_touchpad_locked()
                self._release_pad_grab_locked()
                self._stop_event = None
                raise

    def stop(self):
        """Ungrab all real devices, stop workers and destroy the uinput node."""
        lock = getattr(self, "_lock", None)
        if lock is None:
            return
        with lock:
            self._running = False
            stop_event = self._stop_event
            thread = self._pad_thread
            if stop_event is not None:
                stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with lock:
            self._pad_thread = None
            self._stop_event = None
            self._stop_touchpad_locked()
            self._release_pad_grab_locked()
            self._destroy_uinput_locked()
            self._close_pad_locked()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    def __del__(self):
        try:
            self.stop()
        except Exception:
            pass

    # -- event forwarding -------------------------------------------------
    def _pad_loop(self, stop_event):
        try:
            lib = _load_libevdev()
        except Exception:
            return
        ev = InputEvent()
        fd = self._pad_fd
        dev = self._dev
        if fd is None or dev is None:
            return

        while not stop_event.is_set():
            try:
                ready, _, _ = select.select([fd], [], [], 0.05)
            except (OSError, ValueError):
                if stop_event.is_set():
                    break
                continue
            if not ready:
                continue

            while not stop_event.is_set():
                rc = lib.libevdev_next_event(
                    dev, LIBEVDEV_READ_FLAG_NORMAL, ctypes.byref(ev)
                )
                if rc == -errno.EAGAIN:
                    break
                if rc < 0:
                    stop_event.set()
                    return
                if rc == LIBEVDEV_READ_STATUS_SYNC:
                    # SYN_DROPPED: read the state delta in sync mode, forward
                    # transformed deltas, then terminate the frame.
                    while not stop_event.is_set():
                        rc2 = lib.libevdev_next_event(
                            dev, LIBEVDEV_READ_FLAG_SYNC, ctypes.byref(ev)
                        )
                        if rc2 == -errno.EAGAIN:
                            break
                        if rc2 < 0:
                            stop_event.set()
                            return
                        self._handle_event(ev)
                    self._write_event(EV_SYN, SYN_REPORT, 0)
                    continue
                self._handle_event(ev)

    def _handle_event(self, ev):
        etype = int(ev.type)
        code = int(ev.code)
        value = int(ev.value)

        if etype == EV_ABS and code in STICK_CODES:
            self._handle_stick_event(code, value)
            return
        if etype == EV_SYN and code == SYN_DROPPED:
            return
        self._write_event(etype, code, value)

    def _handle_stick_event(self, code, value):
        side = "L" if code in (ABS_X, ABS_Y) else "R"
        ax, ay = STICK_AXES[side]
        with self._lock:
            self._stick_state[code] = value
            info_x = self._axes.get(ax, AxisInfo(-32768, 32767, 0))
            info_y = self._axes.get(ay, AxisInfo(-32768, 32767, 0))
            x = self._stick_state.get(ax, info_x.center)
            y = self._stick_state.get(ay, info_y.center)
            dz = self._deadzone_for_side(side)
            out_x, out_y = apply_radial_deadzone(
                x, y,
                info_x.center, info_x.minimum, info_x.maximum,
                info_y.center, info_y.minimum, info_y.maximum,
                dz,
            )
            pending = []
            if self._last_stick_out.get(ax) != out_x:
                self._last_stick_out[ax] = out_x
                pending.append((ax, out_x))
            if self._last_stick_out.get(ay) != out_y:
                self._last_stick_out[ay] = out_y
                pending.append((ay, out_y))
        for axis_code, axis_value in pending:
            self._write_event(EV_ABS, axis_code, axis_value)

    def _write_event(self, ev_type, code, value):
        data = pack_input_event(0, 0, ev_type, code, value)
        with self._uinput_lock:
            fd = self._uifd
            if fd is None:
                return
            try:
                os.write(fd, data)
            except OSError:
                # Device may have been recreated/destroyed concurrently.
                return
