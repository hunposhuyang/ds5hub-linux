"""DualSense hidraw access: discovery, raw reports, bus type."""
import glob
import os
import struct
import sys
import time

from . import PIDS, PID_DUALSENSE, PID_EDGE, VID


class HidDevice:
    def __init__(self, path, vendor, product, bus, name='', uniq='', virtual=False):
        self.path = path
        self.vendor = vendor
        self.product = product
        self.bus = bus          # 'usb' | 'bt'
        self.name = name
        self.uniq = uniq
        self.virtual = virtual  # True when this node is the vhci-hcd virtual USB device

    @property
    def is_edge(self):
        return self.product == PID_EDGE

    def open(self, nonblocking=False, readonly=False):
        flags = os.O_RDWR if not readonly else os.O_RDONLY
        if nonblocking:
            flags |= os.O_NONBLOCK
        self.fd = os.open(self.path, flags)
        return self

    def close(self):
        fd = getattr(self, 'fd', None)
        if fd is not None:
            try:
                os.close(fd)
            finally:
                self.fd = None

    def write_report(self, data):
        if not isinstance(data, (bytes, bytearray)):
            data = bytes(data)
        n = os.write(self.fd, data)
        if n != len(data):
            raise OSError(f'short hidraw write {n}/{len(data)}')
        return n

    def read_report(self, size=64, timeout_ms=20):
        import select
        r, _, _ = select.select([self.fd], [], [], timeout_ms / 1000.0)
        if not r:
            return None
        data = os.read(self.fd, size)
        return data or None

    def get_feature(self, report_id, size=64):
        import fcntl
        # HIDIOCGFEATURE(len) = _IOC(_IOC_WRITE|_IOC_READ, 'H', 0x07, len)
        buf = bytearray(size)
        buf[0] = report_id
        HIDIOCGFEATURE = (3 << 30) | (size << 16) | (ord('H') << 8) | 0x07
        fcntl.ioctl(self.fd, HIDIOCGFEATURE, buf, True)
        return bytes(buf)

    def __repr__(self):
        return f'<HidDevice {self.bus} {self.vendor:04x}:{self.product:04x} {self.path} {self.uniq}>'


def _read_uevent(path):
    out = {}
    try:
        with open(os.path.join(path, 'uevent')) as f:
            for line in f:
                k, _, v = line.strip().partition('=')
                out[k] = v
    except OSError:
        pass
    return out


def enumerate_devices(include_virtual=True):
    """All DualSense hidraw devices on the system."""
    found = []
    for node in sorted(glob.glob('/sys/class/hidraw/hidraw*')):
        uevent = _read_uevent(node + '/device')
        hid_id = uevent.get('HID_ID', '')
        if not hid_id:
            continue
        parts = hid_id.split(':')
        if len(parts) != 3:
            continue
        bus_num, vendor, product = (int(x, 16) for x in parts)
        if vendor != VID or product not in PIDS:
            continue
        name = uevent.get('HID_NAME', '')
        uniq = uevent.get('HID_UNIQ', '')
        if not include_virtual and 'vhci' in os.path.realpath(node):
            continue
        bus = 'usb' if bus_num == 3 else 'bt' if bus_num == 5 else f'bus{bus_num}'
        virtual = 'vhci' in os.path.realpath(node)
        found.append(HidDevice('/dev/' + os.path.basename(node), vendor, product, bus, name, uniq, virtual))
    return found


def find_device(bus=None):
    devs = enumerate_devices()
    if bus:
        devs = [d for d in devs if d.bus == bus]
    return devs[0] if devs else None


def evdev_nodes_for(dev):
    """{input device name: /dev/input/eventN} for every evdev of a hidraw device."""
    import glob as _glob
    name = os.path.basename(dev.path)
    base = os.path.realpath(f'/sys/class/hidraw/{name}/device')
    result = {}
    for inp in _glob.glob(base + '/input/input*'):
        try:
            nm = open(inp + '/name').read().strip()
        except OSError:
            continue
        evs = _glob.glob(inp + '/event*')
        if evs:
            result[nm] = '/dev/input/' + os.path.basename(evs[0])
    return result


def wait_device(bus=None, timeout=30.0, poll=0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        dev = find_device(bus)
        if dev:
            return dev
        time.sleep(poll)
    return None


if __name__ == '__main__':
    for d in enumerate_devices():
        print(d)
