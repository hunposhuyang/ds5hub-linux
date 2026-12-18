"""Bridge lifecycle tests: HID driver binding, evdev grabs, ports, health."""
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5.bridge import Bridge, BridgeBackend  # noqa: E402


class FakeBtDev:
    def __init__(self, path='/dev/hidraw-test0', uniq='d4:2f:4b:5c:48:3f'):
        self.path = path
        self.vendor = 0x054C
        self.product = 0x0CE6
        self.bus = 'bt'
        self.name = 'DualSense Wireless Controller'
        self.uniq = uniq
        self.virtual = False
        self.opened = False
        self.closed = False
        self.writes = []

    def open(self, nonblocking=False, readonly=False):
        self.opened = True
        return self

    def close(self):
        self.closed = True

    def write_report(self, data):
        self.writes.append(bytes(data))
        return len(data)

    def read_report(self, size=78, timeout_ms=50):
        time.sleep(0.002)
        return None

    def get_feature(self, report_id, size=64):
        raise OSError('no feature')


def make_sysfs(tmp, bound='playstation'):
    root = Path(tmp) / 'sys'
    devroot = Path(tmp) / 'dev'
    devroot.mkdir()
    hid_id = '0005:054C:0CE6.0001'
    bus_dev = root / 'bus/hid/devices' / hid_id
    bus_dev.mkdir(parents=True)
    (bus_dev / 'uevent').write_text(
        'HID_ID=0005:054C:0CE6\nHID_NAME=DualSense\n'
        'HID_UNIQ=d4:2f:4b:5c:48:3f\n')
    drivers = root / 'bus/hid/drivers'
    for drv in ('playstation', 'hid-generic'):
        (drivers / drv).mkdir(parents=True)
        (drivers / drv / 'unbind').write_text('')
        (drivers / drv / 'bind').write_text('')
    if bound:
        (drivers / bound / hid_id).symlink_to(bus_dev)
    hidraw = root / 'class/hidraw/hidraw0'
    hidraw.mkdir(parents=True)
    (hidraw / 'device').symlink_to(bus_dev)
    (root / 'class/input').mkdir(parents=True)
    return root, devroot, hid_id


class DriverBindingTests(unittest.TestCase):
    def test_start_unbinds_playstation_binds_generic_and_stop_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach') as detach:
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    self.assertTrue(dev.opened)
                    drivers = root / 'bus/hid/drivers'
                    self.assertEqual(
                        (drivers / 'playstation/unbind').read_text().strip(),
                        hid_id)
                    self.assertEqual(
                        (drivers / 'hid-generic/bind').read_text().strip(),
                        hid_id)
                    self.assertEqual(b.driver_state, 'detached')
                    b.stop()
                    b.stop()  # repeated stop is safe
                    self.assertEqual(
                        (drivers / 'hid-generic/unbind').read_text().strip(),
                        hid_id)
                    self.assertEqual(
                        (drivers / 'playstation/bind').read_text().strip(),
                        hid_id)
                    self.assertTrue(dev.closed)
                    self.assertEqual(b.driver_state, 'restored')
                    detach.assert_called_once_with('1-1')
                finally:
                    b.stop()

    def test_start_failure_restores_driver_binding_after_switching(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach',
                               side_effect=RuntimeError('vhci missing')):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertFalse(b.start())
                self.assertIn('vhci missing', b.error)
                drivers = root / 'bus/hid/drivers'
                self.assertEqual(
                    (drivers / 'playstation/unbind').read_text().strip(),
                    hid_id)
                self.assertEqual(
                    (drivers / 'hid-generic/bind').read_text().strip(),
                    hid_id)
                self.assertEqual(
                    (drivers / 'hid-generic/unbind').read_text().strip(),
                    hid_id)
                self.assertEqual(
                    (drivers / 'playstation/bind').read_text().strip(),
                    hid_id)
                self.assertTrue(dev.closed)
                self.assertFalse(b.running)
                self.assertEqual(b.driver_state, 'restored')

    def test_unbind_permission_failure_is_reported_and_aborts_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()
            unbind = root / 'bus/hid/drivers/playstation/unbind'

            def fake_write(path, text):
                p = Path(path)
                if p == unbind:
                    raise PermissionError('denied')
                p.write_text(text)

            with mock.patch('ds5.bridge._write_sysfs',
                            side_effect=fake_write), \
                    mock.patch('ds5.bridge.find_device', return_value=dev):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertFalse(b.start())
                self.assertIn('playstation', b.error)
                self.assertIn('setup_root', b.error)
                self.assertFalse(dev.opened)
                self.assertFalse(b.running)
                drivers = root / 'bus/hid/drivers'
                self.assertEqual(
                    (drivers / 'hid-generic/bind').read_text(), '')

    def test_generic_bind_failure_rolls_back_playstation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()
            bind = root / 'bus/hid/drivers/hid-generic/bind'

            def fake_write(path, text):
                p = Path(path)
                if p == bind:
                    raise PermissionError('denied')
                p.write_text(text)

            with mock.patch('ds5.bridge._write_sysfs',
                            side_effect=fake_write), \
                    mock.patch('ds5.bridge.find_device', return_value=dev):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertFalse(b.start())
                self.assertIn('hid-generic', b.error)
                self.assertIn('setup_root', b.error)
                self.assertFalse(dev.opened)
                drivers = root / 'bus/hid/drivers'
                self.assertEqual(
                    (drivers / 'playstation/bind').read_text().strip(),
                    hid_id)

    def test_grab_failure_is_reported_and_aborts_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            evdir = root / 'devices' / hid_id / 'input/input0'
            evdir.mkdir(parents=True)
            (evdir / 'event0').write_text('')
            (root / 'class/input/event0').symlink_to(evdir / 'event0')
            (devroot / 'input').mkdir()
            (devroot / 'input/event0').write_text('')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertFalse(b.start())
                self.assertTrue(b.error)
                self.assertIn('event0', b.error)
                self.assertFalse(dev.opened)
                drivers = root / 'bus/hid/drivers'
                self.assertEqual(
                    (drivers / 'playstation/unbind').read_text().strip(),
                    hid_id)
                self.assertEqual(
                    (drivers / 'hid-generic/unbind').read_text().strip(),
                    hid_id)
                self.assertEqual(
                    (drivers / 'playstation/bind').read_text().strip(),
                    hid_id)

    def test_permission_denied_evdev_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            evdir = root / 'devices' / hid_id / 'input/input0'
            evdir.mkdir(parents=True)
            (evdir / 'event0').write_text('')
            (root / 'class/input/event0').symlink_to(evdir / 'event0')
            (devroot / 'input').mkdir()
            (devroot / 'input/event0').write_text('')
            dev = FakeBtDev()
            real_open = os.open

            def fake_open(path, flags, *args, **kwargs):
                if str(path).endswith('event0'):
                    raise PermissionError(13, 'denied', str(path))
                return real_open(path, flags, *args, **kwargs)

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.bridge.os.open', side_effect=fake_open):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    self.assertTrue(dev.opened)
                    self.assertEqual(b.grabbed, [])
                finally:
                    b.stop()

    def test_start_hides_physical_nodes_and_stop_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            evdir = root / 'devices' / hid_id / 'input/input0'
            evdir.mkdir(parents=True)
            (evdir / 'event0').write_text('')
            (root / 'class/input/event0').symlink_to(evdir / 'event0')
            (root / 'class/input/js0').symlink_to(evdir / 'event0')
            (devroot / 'input').mkdir()
            evfile = devroot / 'input/event0'
            evfile.write_text('')
            os.chmod(evfile, 0o644)
            jsfile = devroot / 'input/js0'
            jsfile.write_text('')
            os.chmod(jsfile, 0o644)
            hidraw_file = devroot / 'hidraw0'
            hidraw_file.write_text('')
            os.chmod(hidraw_file, 0o600)
            dev = FakeBtDev(path=str(hidraw_file))
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.bridge.fcntl.ioctl', return_value=0):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    self.assertEqual(os.stat(hidraw_file).st_mode & 0o777, 0)
                    self.assertEqual(os.stat(evfile).st_mode & 0o777, 0)
                    self.assertEqual(os.stat(jsfile).st_mode & 0o777, 0)
                    self.assertEqual(len(b.grabbed), 1)
                finally:
                    b.stop()
                self.assertEqual(os.stat(hidraw_file).st_mode & 0o777, 0o600)
                self.assertEqual(os.stat(evfile).st_mode & 0o777, 0o644)
                self.assertEqual(os.stat(jsfile).st_mode & 0o777, 0o644)
                self.assertEqual(b.grabbed, [])

    def test_stale_hidden_node_is_restored_before_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            evdir = root / 'devices' / hid_id / 'input/input0'
            evdir.mkdir(parents=True)
            (evdir / 'event0').write_text('')
            (root / 'class/input/event0').symlink_to(evdir / 'event0')
            (devroot / 'input').mkdir()
            evfile = devroot / 'input/event0'
            evfile.write_text('')
            os.chmod(evfile, 0)
            hidraw_file = devroot / 'hidraw0'
            hidraw_file.write_text('')
            os.chmod(hidraw_file, 0)
            dev = FakeBtDev(path=str(hidraw_file))
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.bridge.fcntl.ioctl', return_value=0):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    self.assertEqual(len(b.grabbed), 1)
                finally:
                    b.stop()
                self.assertEqual(os.stat(hidraw_file).st_mode & 0o777, 0o600)
                self.assertEqual(os.stat(evfile).st_mode & 0o777, 0o600)

    def test_hid_generic_residue_is_adopted_and_restored_to_playstation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='hid-generic')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    drivers = root / 'bus/hid/drivers'
                    self.assertEqual(
                        (drivers / 'playstation/unbind').read_text(), '')
                    self.assertEqual(
                        (drivers / 'hid-generic/bind').read_text(), '')
                    self.assertEqual(b.driver_state, 'detached')
                    b.stop()
                    self.assertEqual(
                        (drivers / 'hid-generic/unbind').read_text().strip(),
                        hid_id)
                    self.assertEqual(
                        (drivers / 'playstation/bind').read_text().strip(),
                        hid_id)
                    self.assertEqual(b.driver_state, 'restored')
                finally:
                    b.stop()

    def test_stop_detaches_when_three_field_attach_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = make_sysfs(tmp, bound='hid-generic')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach') as detach:
                b = Bridge(port=0, busid='1-1', sysfs_root=str(root), dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    b.stop()
                    detach.assert_called_once_with('1-1')
                finally:
                    b.stop()

    def test_stop_detaches_attached_port_and_records_detach_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = make_sysfs(tmp, bound='hid-generic')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=4), \
                    mock.patch('ds5.bridge.vhci.detach',
                               side_effect=RuntimeError('detach failed')) as detach:
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    self.assertEqual(b.attached_port, 4)
                    b.stop()
                    self.assertEqual(detach.call_count, 2)
                    detach.assert_any_call(4)
                    self.assertIn('detach failed', b.error or '')
                    self.assertIn('detach failed', b.detach_error or '')
                    self.assertEqual(b.detach_error, b.cleanup_errors[0])
                finally:
                    b.stop()

    def test_stop_retries_detach_and_clears_error_on_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = make_sysfs(tmp, bound='hid-generic')
            dev = FakeBtDev()
            calls = []

            def flaky_detach(target):
                calls.append(target)
                if len(calls) == 1:
                    raise RuntimeError('detach busy')

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=4), \
                    mock.patch('ds5.bridge.vhci.detach',
                               side_effect=flaky_detach):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    b.stop()
                    self.assertEqual(calls, [4, 4])
                    self.assertIsNone(b.detach_error)
                    self.assertFalse(b.cleanup_errors)
                    self.assertIsNone(b.error)
                finally:
                    b.stop()

    def test_stop_cleanup_is_complete_when_backend_stop_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = make_sysfs(tmp, bound='hid-generic')
            dev = FakeBtDev()
            evdir = root / 'devices' / '0005:054C:0CE6.0001' / 'input/input0'
            evdir.mkdir(parents=True)
            (evdir / 'event0').write_text('')
            (root / 'class/input/event0').symlink_to(evdir / 'event0')
            (devroot / 'input').mkdir()
            evfile = devroot / 'input/event0'
            evfile.write_text('')
            os.chmod(evfile, 0o644)
            hidraw_file = devroot / 'hidraw0'
            hidraw_file.write_text('')
            os.chmod(hidraw_file, 0o600)
            dev.path = str(hidraw_file)
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.bridge.fcntl.ioctl', return_value=0):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertTrue(b.start(), b.error)
                orig_stop_all = b.backend.stop_all

                def stop_boom():
                    orig_stop_all()
                    raise RuntimeError('backend stop boom')

                b.backend.stop_all = stop_boom
                b.stop()
                self.assertTrue(dev.closed)
                self.assertEqual(b.grabbed, [])
                self.assertEqual(os.stat(evfile).st_mode & 0o777, 0o644)
                self.assertEqual(os.stat(hidraw_file).st_mode & 0o777, 0o600)
                self.assertEqual(b.hidden_modes, {})
                self.assertIn('backend stop boom', ' '.join(b.cleanup_errors))
                self.assertEqual(b.driver_state, 'restored')
                self.assertFalse(b.running)

    def test_hidden_node_restore_failure_is_reported_not_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = make_sysfs(tmp, bound='hid-generic')
            dev = FakeBtDev()
            node = devroot / 'input'
            node.mkdir()
            evfile = node / 'event0'
            evfile.write_text('')
            os.chmod(evfile, 0o644)
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertTrue(b.start(), b.error)
                os.chmod(evfile, 0)
                b.hidden_modes = {str(evfile): 0o644}
                with mock.patch('ds5.bridge.os.chmod',
                                side_effect=PermissionError(13, 'denied')):
                    b.stop()
                self.assertIn(str(evfile), b.hidden_modes)
                self.assertTrue(any('恢复原始蓝牙输入节点权限失败' in e
                                    for e in b.cleanup_errors))
                self.assertIn('恢复原始蓝牙输入节点权限失败', b.error or '')
                self.assertEqual(b.driver_state, 'restored')

    def test_driver_restore_failure_is_reported_and_cleanup_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()
            playstation_bind = root / 'bus/hid/drivers/playstation/bind'
            real_write = __import__('ds5.bridge', fromlist=['_write_sysfs'])._write_sysfs
            failing = {'enabled': False}

            def fake_write(path, text):
                if failing['enabled'] and Path(path) == playstation_bind:
                    raise PermissionError('denied')
                real_write(path, text)

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.bridge._write_sysfs', side_effect=fake_write):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertTrue(b.start(), b.error)
                failing['enabled'] = True
                b.stop()
                self.assertTrue(dev.closed)
                self.assertEqual(b.driver_state, 'restore_failed')
                self.assertIn('playstation', b.driver_error or '')
                self.assertIn('setup_root', b.driver_error or '')
                self.assertIn('setup_root', b.error or '')
                self.assertTrue(any('playstation' in e
                                    for e in b.cleanup_errors))
                self.assertFalse(b.running)


class BridgePortTests(unittest.TestCase):
    def test_port_conflict_falls_back_to_ephemeral_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = make_sysfs(tmp, bound='hid-generic')
            dev = FakeBtDev()
            holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            holder.bind(('127.0.0.1', 0))
            holder.listen(1)
            busy_port = holder.getsockname()[1]
            try:
                with mock.patch('ds5.bridge.find_device', return_value=dev), \
                        mock.patch('ds5.bridge.vhci.attach', return_value=None) as attach, \
                        mock.patch('ds5.bridge.vhci.detach'):
                    b = Bridge(port=busy_port, sysfs_root=str(root), dev_root=str(devroot))
                    try:
                        self.assertTrue(b.start(), b.error)
                        self.assertNotEqual(b.port, busy_port)
                        self.assertEqual(attach.call_args.kwargs.get('port'), b.port)
                        self.assertTrue(b.running)
                    finally:
                        b.stop()
            finally:
                holder.close()


class BridgeHealthTests(unittest.TestCase):
    def test_running_reflects_dead_backend_and_error(self):
        b = Bridge()
        backend = type('Backend', (), {
            'stop': threading.Event(),
            'error': 'bt link lost',
        })()
        backend.stop.set()
        b.running = True
        b.backend = backend
        self.assertFalse(b.running)
        self.assertIn('bt link lost', b.error or '')

    def test_backend_read_error_sets_error_stop(self):
        class BadBt(FakeBtDev):
            def read_report(self, size=78, timeout_ms=50):
                raise OSError('bt link lost')

        backend = BridgeBackend(BadBt())
        backend.start()
        deadline = time.time() + 2
        while time.time() < deadline and not backend.stop.is_set():
            time.sleep(0.01)
        self.assertTrue(backend.stop.is_set())
        self.assertIn('bt link lost', backend.error or '')
        backend.stop_all()


if __name__ == '__main__':
    unittest.main()
