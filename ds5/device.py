"""DualSense hidraw access: discovery, raw reports, bus type."""
import glob
import os

from . import PIDS, PID_EDGE, VID

SYSFS_ROOT = '/sys'
DEV_ROOT = '/dev'


class HidDevice:
    def __init__(self, path, vendor, product, bus, name='', uniq='', virtual=False,
                 hid_id=''):
        self.path = path
        self.vendor = vendor
        self.product = product
        self.bus = bus          # 'usb' | 'bt'
        self.name = name
        self.uniq = uniq
        self.virtual = virtual  # True when this node is the vhci-hcd virtual USB device
        self.hid_id = hid_id    # sysfs HID device id (e.g. 0005:054C:0CE6.0017)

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

    def set_feature(self, report_id, data):
        import fcntl
        buf = bytearray(data)
        if not buf or buf[0] != report_id:
            buf = bytearray([report_id]) + buf
        # HIDIOCSFEATURE(len) = _IOC(_IOC_WRITE|_IOC_READ, 'H', 0x06, len)
        HIDIOCSFEATURE = (3 << 30) | (len(buf) << 16) | (ord('H') << 8) | 0x06
        fcntl.ioctl(self.fd, HIDIOCSFEATURE, buf, True)
        return True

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


def enumerate_devices(include_virtual=True, sysfs_root=None, dev_root=None):
    """All DualSense hidraw devices on the system."""
    sys_root = sysfs_root or SYSFS_ROOT
    dev_root_path = dev_root or DEV_ROOT
    found = []
    pattern = os.path.join(sys_root, 'class', 'hidraw', 'hidraw*')
    for node in sorted(glob.glob(pattern)):
        device_path = os.path.join(node, 'device')
        uevent = _read_uevent(device_path)
        hid_id_text = uevent.get('HID_ID', '')
        if not hid_id_text:
            continue
        parts = hid_id_text.split(':')
        if len(parts) != 3:
            continue
        try:
            bus_num, vendor, product = (int(x, 16) for x in parts)
        except ValueError:
            continue
        if vendor != VID or product not in PIDS:
            continue
        name = uevent.get('HID_NAME', '')
        uniq = uevent.get('HID_UNIQ', '')
        resolved = os.path.realpath(node)
        virtual = 'vhci' in resolved
        if not include_virtual and virtual:
            continue
        bus = 'usb' if bus_num == 3 else 'bt' if bus_num == 5 else f'bus{bus_num}'
        hid_id = os.path.basename(os.path.realpath(device_path))
        path = os.path.join(dev_root_path, os.path.basename(node))
        found.append(HidDevice(path, vendor, product, bus, name, uniq, virtual, hid_id))
    return found


def find_device(bus=None, include_virtual=True, sysfs_root=None, dev_root=None):
    devs = enumerate_devices(include_virtual=include_virtual,
                             sysfs_root=sysfs_root, dev_root=dev_root)
    if bus:
        devs = [d for d in devs if d.bus == bus]
    return devs[0] if devs else None


if __name__ == '__main__':
    for d in enumerate_devices():
        print(d)
