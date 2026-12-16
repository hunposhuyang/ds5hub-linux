"""Device discovery and hidraw feature ioctl tests (no hardware)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import PID_EDGE, VID  # noqa: E402
from ds5.device import HidDevice, enumerate_devices, find_device  # noqa: E402


class DeviceEnumerationTests(unittest.TestCase):
    def test_enumerate_with_injected_sysfs_and_dev_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'sys'
            devroot = Path(tmp) / 'dev'
            devroot.mkdir()
            hid_id = '0005:054C:0CE6.0001'
            bus_dev = root / 'bus/hid/devices' / hid_id
            bus_dev.mkdir(parents=True)
            (bus_dev / 'uevent').write_text(
                'HID_ID=0005:054C:0CE6\nHID_NAME=DualSense\n'
                'HID_UNIQ=d4:2f:4b:5c:48:3f\n')
            hidraw = root / 'class/hidraw/hidraw0'
            hidraw.mkdir(parents=True)
            (hidraw / 'device').symlink_to(bus_dev)
            devs = enumerate_devices(sysfs_root=str(root), dev_root=str(devroot))
            self.assertEqual(len(devs), 1)
            d = devs[0]
            self.assertEqual(d.bus, 'bt')
            self.assertEqual(d.product, 0x0CE6)
            self.assertEqual(d.uniq, 'd4:2f:4b:5c:48:3f')
            self.assertEqual(d.path, str(devroot / 'hidraw0'))
            self.assertEqual(d.hid_id, hid_id)
            self.assertFalse(d.virtual)
            self.assertFalse(d.is_edge)
            found = find_device('bt', sysfs_root=str(root), dev_root=str(devroot))
            self.assertIsNotNone(found)
            self.assertEqual(found.path, d.path)
            self.assertEqual(found.hid_id, d.hid_id)
            self.assertEqual(found.bus, 'bt')


class EdgeDeviceEnumerationTests(unittest.TestCase):
    def test_enumerate_usb_dualsense_edge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'sys'
            devroot = Path(tmp) / 'dev'
            devroot.mkdir()
            hid_id = '0003:054C:0DF2.0002'
            bus_dev = root / 'bus/hid/devices' / hid_id
            bus_dev.mkdir(parents=True)
            (bus_dev / 'uevent').write_text(
                'HID_ID=0003:054C:0DF2\nHID_NAME=DualSense Edge\n'
                'HID_UNIQ=\n')
            hidraw = root / 'class/hidraw/hidraw1'
            hidraw.mkdir(parents=True)
            (hidraw / 'device').symlink_to(bus_dev)
            devs = enumerate_devices(sysfs_root=str(root), dev_root=str(devroot))
            self.assertEqual(len(devs), 1)
            d = devs[0]
            self.assertEqual(d.bus, 'usb')
            self.assertEqual(d.vendor, VID)
            self.assertEqual(d.product, PID_EDGE)
            self.assertEqual(d.product, 0x0DF2)
            self.assertTrue(d.is_edge)
            self.assertFalse(d.virtual)
            self.assertEqual(d.path, str(devroot / 'hidraw1'))

    def test_standard_dualsense_is_not_edge(self):
        d = HidDevice('/dev/hidraw0', VID, 0x0CE6, 'usb')
        self.assertFalse(d.is_edge)
        edge = HidDevice('/dev/hidraw1', VID, 0x0DF2, 'usb')
        self.assertTrue(edge.is_edge)
        with self.assertRaises(AttributeError):
            edge.is_edge = False


class HidFeatureIoctlTests(unittest.TestCase):
    def test_set_feature_uses_hidraw_feature_ioctl(self):
        dev = HidDevice('/dev/hidraw9', VID, 0x0CE6, 'bt')
        dev.fd = 99
        data = bytes([0x05]) + bytes(40)
        with mock.patch('fcntl.ioctl') as ioctl:
            self.assertTrue(dev.set_feature(0x05, data))
        args = ioctl.call_args.args
        self.assertEqual(args[0], 99)
        code = args[1]
        self.assertEqual((code >> 8) & 0xFF, ord('H'))
        self.assertEqual(code & 0xFF, 0x06)
        self.assertEqual(len(args[2]), 41)
        self.assertEqual(bytes(args[2])[:1], b'\x05')

    def test_set_feature_prepends_report_id_when_missing(self):
        dev = HidDevice('/dev/hidraw9', VID, 0x0CE6, 'bt')
        dev.fd = 99
        with mock.patch('fcntl.ioctl') as ioctl:
            self.assertTrue(dev.set_feature(0x09, bytes(19)))
        buf = ioctl.call_args.args[2]
        self.assertEqual(len(buf), 20)
        self.assertEqual(buf[0], 0x09)


if __name__ == '__main__':
    unittest.main()
