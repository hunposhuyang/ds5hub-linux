"""Bridge lifecycle tests: HID driver binding, evdev grabs, ports, health."""
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import bridge as bridge_module  # noqa: E402
from ds5.bridge import Bridge, BridgeBackend  # noqa: E402
from ds5.btcodec import SpeakerReservoir  # noqa: E402
from ds5.usbip import vhci as vhci_module  # noqa: E402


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
        'HID_ID=0005:0000054C:00000CE6\nHID_NAME=DualSense\n'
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
    param_dir = root / 'module/hid/parameters'
    param_dir.mkdir(parents=True)
    (param_dir / 'ignore_special_drivers').write_text('0\n')
    return root, devroot, hid_id


def write_key_caps(evdir, bits=()):
    """Write a sysfs-style high-word-first key bitmap."""
    value = 0
    maxbit = 0
    for bit in bits:
        value |= 1 << int(bit)
        maxbit = max(maxbit, int(bit))
    words = max(1, (maxbit // 64) + 1)
    tokens = [f'{(value >> (64 * i)) & ((1 << 64) - 1):x}'
              for i in reversed(range(words))]
    caps = Path(evdir) / 'capabilities'
    caps.mkdir(parents=True, exist_ok=True)
    (caps / 'key').write_text(' '.join(tokens) + '\n')


def add_input_node(root, devroot, hid_id, name='event0', *, joystick=False):
    evdir = Path(root) / 'devices' / hid_id / 'input/input0'
    evdir.mkdir(parents=True, exist_ok=True)
    (evdir / name).write_text('')
    class_root = Path(root) / 'class/input'
    class_root.mkdir(parents=True, exist_ok=True)
    link = class_root / name
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(evdir / name)
    dev_input = Path(devroot) / 'input'
    dev_input.mkdir(exist_ok=True)
    evfile = dev_input / name
    evfile.write_text('')
    os.chmod(evfile, 0o644)
    # BTN_SOUTH (0x130) is in the gamepad range; all-zero keys = optional.
    write_key_caps(evdir, (0x130,) if joystick else ())
    return evfile, evdir


class DriverBindingTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch(
            'ds5.bridge._run_hid_driver_helper', return_value=None)
        self.helper = patcher.start()
        self.addCleanup(patcher.stop)

    def _helper_calls(self):
        return [call.args for call in self.helper.call_args_list]

    def test_start_switches_generic_and_stop_restores_playstation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.resolve_attached_port',
                               return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach') as detach:
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    self.assertTrue(dev.opened)
                    self.assertEqual(
                        self._helper_calls(), [(hid_id, 'generic')])
                    self.assertEqual(b.driver_state, 'detached')
                    param = (root / 'module/hid/parameters/'
                             'ignore_special_drivers')
                    self.assertEqual(param.read_text().strip(), '0')
                    b.stop()
                    b.stop()  # repeated stop is safe
                    self.assertEqual(
                        self._helper_calls(),
                        [(hid_id, 'generic'), (hid_id, 'playstation')])
                    # The bridge never writes global HID sysfs files itself.
                    drivers = root / 'bus/hid/drivers'
                    for rel in ('playstation/unbind', 'playstation/bind',
                                'hid-generic/unbind', 'hid-generic/bind'):
                        self.assertEqual((drivers / rel).read_text(), '')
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
                self.assertEqual(
                    self._helper_calls(),
                    [(hid_id, 'generic'), (hid_id, 'playstation')])
                self.assertTrue(dev.closed)
                self.assertFalse(b.running)
                self.assertEqual(b.driver_state, 'restored')

    def test_helper_permission_failure_aborts_start_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()
            self.helper.side_effect = [
                RuntimeError(
                    '无法切换 HID 驱动 (hid -> hid-generic): 权限不足；'
                    '请重新运行 sudo tools/setup_root.sh'),
                None,
            ]
            with mock.patch('ds5.bridge.find_device', return_value=dev):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertFalse(b.start())
                self.assertIn('hid-generic', b.error)
                self.assertIn('setup_root', b.error)
                self.assertFalse(dev.opened)
                self.assertFalse(b.running)
                # The helper rolled back internally; Bridge must not schedule
                # an extra playstation restore on a failed switch.
                self.assertEqual(
                    self._helper_calls(), [(hid_id, 'generic')])
                self.assertEqual(b.driver_state, 'bound')
                self.assertFalse(b._driver_prepared)

    def test_generic_bind_failure_aborts_without_double_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()
            self.helper.side_effect = [
                RuntimeError('hid-generic bind failed'),
                None,
            ]
            with mock.patch('ds5.bridge.find_device', return_value=dev):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertFalse(b.start())
                self.assertIn('hid-generic', b.error)
                self.assertIn('hid-generic bind failed', b.error)
                self.assertFalse(dev.opened)
                self.assertEqual(
                    self._helper_calls(), [(hid_id, 'generic')])
                self.assertEqual(b.driver_state, 'bound')
                self.assertFalse(b._driver_prepared)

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
                self.assertEqual(
                    self._helper_calls(),
                    [(hid_id, 'generic'), (hid_id, 'playstation')])
                self.assertEqual(b.driver_state, 'restored')

    def test_permission_denied_evdev_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            evdir = root / 'devices' / hid_id / 'input/input0'
            evdir.mkdir(parents=True)
            (evdir / 'event0').write_text('')
            write_key_caps(evdir, ())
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
                    self.assertEqual(
                        self._helper_calls(), [(hid_id, 'generic')])
                    self.assertEqual(b.driver_state, 'detached')
                    param = (root / 'module/hid/parameters/'
                             'ignore_special_drivers')
                    self.assertEqual(param.read_text().strip(), '0')
                    b.stop()
                    self.assertEqual(
                        self._helper_calls(),
                        [(hid_id, 'generic'), (hid_id, 'playstation')])
                    self.assertEqual(b.driver_state, 'restored')
                finally:
                    b.stop()

    def test_stop_detaches_when_three_field_attach_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = make_sysfs(tmp, bound='hid-generic')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.resolve_attached_port',
                               return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach') as detach:
                b = Bridge(port=0, busid='1-1', sysfs_root=str(root), dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    b.stop()
                    detach.assert_called_once_with('1-1')
                finally:
                    b.stop()

    def test_three_field_attach_and_stop_detach_resolves_status_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = make_sysfs(tmp, bound='hid-generic')
            vhci_root = Path(tmp) / 'vhci'
            vhci_root.mkdir()
            (vhci_root / 'attach').write_text('')
            (vhci_root / 'detach').write_text('')
            (vhci_root / 'status').write_text(
                'hub port sta spd dev      sockfd local_busid\n'
                'hs  0003 006 003 00010002 000005 8-1\n')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.usbip.vhci._find_free_port',
                               return_value=None):
                b = Bridge(port=0, busid='1-1', sysfs_root=str(root),
                           dev_root=str(devroot), vhci_root=vhci_root)
                try:
                    self.assertTrue(b.start(), b.error)
                    fields = (vhci_root / 'attach').read_text().split()
                    self.assertEqual(len(fields), 3)
                    self.assertEqual(b.attached_port, 3)
                    b.stop()
                    self.assertEqual(
                        (vhci_root / 'detach').read_text().strip(), '3')
                    self.assertFalse(b._attached)
                    self.assertIsNone(b.attached_port)
                    self.assertIsNone(b.detach_error)
                    self.assertFalse(b.retryable_cleanup)
                finally:
                    b.stop()

    def test_detach_resolution_failure_clears_pending_state_and_unblocks_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = make_sysfs(tmp, bound='hid-generic')
            vhci_root = Path(tmp) / 'vhci'
            vhci_root.mkdir()
            (vhci_root / 'attach').write_text('')
            (vhci_root / 'detach').write_text('')
            (vhci_root / 'status').write_text(
                'hub port sta spd dev      sockfd local_busid\n'
                'hs  0000 004 000 00000000 000000 0-0\n')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach',
                               return_value=None) as attach, \
                    mock.patch('ds5.bridge.vhci.detach',
                               wraps=vhci_module.detach) as detach:
                b = Bridge(port=0, busid='1-1', sysfs_root=str(root),
                           dev_root=str(devroot), vhci_root=vhci_root)
                try:
                    self.assertTrue(b.start(), b.error)
                    b.stop()
                    self.assertEqual(detach.call_count, 1)
                    self.assertFalse(b._attached)
                    self.assertIsNone(b.attached_port)
                    self.assertIn('cannot resolve', b.detach_error or '')
                    self.assertIn('cannot resolve', b.error or '')
                    self.assertEqual(b.cleanup_errors[0], b.detach_error)
                    self.assertFalse(b.retryable_cleanup)
                    # The same invalid detach target must not be retried.
                    b.stop()
                    self.assertEqual(detach.call_count, 1)
                    self.assertIsNone(b.detach_error)
                    self.assertFalse(b.retryable_cleanup)
                    # State is no longer blocked for a fresh start.
                    self.assertTrue(b.start(), b.error)
                    self.assertEqual(attach.call_count, 2)
                finally:
                    b.stop()

    def test_stop_one_shot_cleanup_error_is_not_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = make_sysfs(tmp, bound='hid-generic')
            dev = FakeBtDev()
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=4), \
                    mock.patch('ds5.bridge.vhci.detach'):
                b = Bridge(port=0, sysfs_root=str(root),
                           dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    server = b.server
                    real_stop = server.stop
                    def stop_boom():
                        real_stop()
                        raise RuntimeError('server stop boom')
                    server.stop = stop_boom
                    b.stop()
                    self.assertIsNone(b.server)
                    self.assertIn('server stop boom',
                                  ' '.join(b.cleanup_errors))
                    self.assertFalse(b.retryable_cleanup)
                    b.stop()
                    self.assertEqual(
                        sum('server stop boom' in str(e)
                            for e in b.cleanup_errors), 1)
                    self.assertFalse(b.retryable_cleanup)
                    self.assertIsNone(b.detach_error)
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

            def fake_helper(hid, mode):
                if mode == 'playstation':
                    raise RuntimeError(
                        '权限不足；请运行 sudo tools/setup_root.sh')

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.bridge._run_hid_driver_helper',
                               side_effect=fake_helper):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertTrue(b.start(), b.error)
                b.stop()
                self.assertTrue(dev.closed)
                self.assertEqual(b.driver_state, 'restore_failed')
                self.assertIn('playstation', b.driver_error or '')
                self.assertIn('setup_root', b.driver_error or '')
                self.assertIn('setup_root', b.error or '')
                self.assertTrue(any('playstation' in e
                                    for e in b.cleanup_errors))
                self.assertFalse(b.running)

    def test_input_node_root_owned_then_chowned_race_grabs_and_hides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            evfile, _evdir = add_input_node(
                root, devroot, hid_id, 'event0', joystick=True)
            hidraw_file = devroot / 'hidraw0'
            hidraw_file.write_text('')
            os.chmod(hidraw_file, 0o600)
            dev = FakeBtDev(path=str(hidraw_file))
            orig_stat = os.stat
            uid = os.getuid()
            state = {'owner': 0}
            sleeps = []

            def fake_stat(path, *args, **kwargs):
                st = orig_stat(path, *args, **kwargs)
                try:
                    text = os.fspath(path)
                except TypeError:
                    return st
                if text == str(evfile) and state['owner'] != uid:
                    values = list(st)
                    values[4] = state['owner']
                    return os.stat_result(values)
                return st

            def fake_sleep(_seconds):
                sleeps.append(_seconds)
                state['owner'] = uid

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.bridge.os.stat', side_effect=fake_stat), \
                    mock.patch('ds5.bridge.fcntl.ioctl', return_value=0):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot),
                           input_timeout=0.5, poll_interval=0.01,
                           sleep=fake_sleep)
                try:
                    self.assertTrue(b.start(), b.error)
                    self.assertGreaterEqual(len(sleeps), 1)
                    self.assertEqual(len(b.grabbed), 1)
                    self.assertIn(str(evfile), b.hidden_modes)
                    self.assertEqual(
                        orig_stat(evfile).st_mode & 0o777, 0)
                finally:
                    b.stop()
                self.assertEqual(
                    orig_stat(evfile).st_mode & 0o777, 0o644)
                self.assertEqual(b.grabbed, [])
                self.assertEqual(b.driver_state, 'restored')

    def test_persistent_required_joystick_permission_failure_aborts_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            evfile, _evdir = add_input_node(
                root, devroot, hid_id, 'event0', joystick=True)
            dev = FakeBtDev()
            orig_stat = os.stat

            def fake_stat(path, *args, **kwargs):
                st = orig_stat(path, *args, **kwargs)
                try:
                    text = os.fspath(path)
                except TypeError:
                    return st
                if text == str(evfile):
                    values = list(st)
                    values[4] = 0
                    return os.stat_result(values)
                return st

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.bridge.os.stat', side_effect=fake_stat):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot),
                           input_timeout=0.05, poll_interval=0.01,
                           sleep=lambda _s: time.sleep(0.005))
                self.assertFalse(b.start())
                self.assertIn('event0', b.error or '')
                self.assertIn('joystick', b.error or '')
                self.assertIn('setup_root', b.error or '')
                self.assertFalse(dev.opened)
                self.assertFalse(b.running)
                self.assertEqual(
                    self._helper_calls(),
                    [(hid_id, 'generic'), (hid_id, 'playstation')])
                self.assertEqual(b.driver_state, 'restored')

    def test_hide_node_warning_distinguishes_missing_rule_from_udev_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            node = Path(tmp) / 'event0'
            node.write_text('')
            orig_stat = os.stat

            def fake_stat(path, *args, **kwargs):
                st = orig_stat(path, *args, **kwargs)
                if os.fspath(path) == str(node):
                    values = list(st)
                    values[4] = 0
                    return os.stat_result(values)
                return st

            rule = Path(tmp) / 'rule'
            b = Bridge()
            with mock.patch('ds5.bridge.os.stat', side_effect=fake_stat), \
                    mock.patch.object(bridge_module, 'UDEV_RULE_PATH',
                                      str(rule)):
                with self.assertLogs('ds5.bridge', level='WARNING') as logs:
                    self.assertFalse(b._hide_node(str(node)))
                self.assertIn('未配置', '\n'.join(logs.output))
                rule.write_text(bridge_module.UDEV_RULE_VERSION_MARKER
                                + '\n')
                with self.assertLogs('ds5.bridge', level='WARNING') as logs:
                    self.assertFalse(b._hide_node(str(node)))
                self.assertIn('udev 尚未', '\n'.join(logs.output))

    def test_start_original_error_and_cleanup_failure_are_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()

            def fake_helper(hid, mode):
                if mode == 'playstation':
                    raise RuntimeError(
                        '权限不足；请运行 sudo tools/setup_root.sh')

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach',
                               side_effect=RuntimeError('vhci missing')), \
                    mock.patch('ds5.bridge._run_hid_driver_helper',
                               side_effect=fake_helper):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertFalse(b.start())
                err = b.error or ''
                self.assertIn('vhci missing', err)
                self.assertIn('playstation', err)
                self.assertIn('setup_root', err)
                self.assertEqual(b.driver_state, 'restore_failed')
                self.assertTrue(b._driver_prepared)
                self.assertTrue(b._needs_playstation_bind)
                self.assertFalse(b.running)

    def test_stop_retries_failed_driver_restore_until_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()
            attempts = {'playstation': 0}

            def fake_helper(hid, mode):
                if mode == 'playstation':
                    attempts['playstation'] += 1
                    if attempts['playstation'] == 1:
                        raise RuntimeError('playstation busy')

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.bridge._run_hid_driver_helper',
                               side_effect=fake_helper):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot))
                self.assertTrue(b.start(), b.error)
                b.stop()
                self.assertEqual(b.driver_state, 'restore_failed')
                self.assertTrue(b._driver_prepared)
                self.assertTrue(b._needs_playstation_bind)
                self.assertIn('playstation busy', b.error or '')
                self.assertTrue(any('playstation busy' in e
                                    for e in b.cleanup_errors))
                # A later stop retries the pending restore without reattaching.
                b.stop()
                self.assertEqual(attempts['playstation'], 2)
                self.assertEqual(b.driver_state, 'restored')
                self.assertFalse(b._driver_prepared)
                self.assertIsNone(b.driver_error)
                self.assertFalse(b.cleanup_errors)
                self.assertIsNone(b.error)

    def test_invalid_hid_id_is_rejected_before_helper_call(self):
        b = Bridge(port=0)
        for bad_id in ('0005:054C:0CE6.zz',
                       '0005:054C:0CE6.0001;id',
                       '0005:054C:0CE6.0001/../x',
                       '0005:054C:0CE6.'):
            with self.assertRaises(RuntimeError):
                b._prepare_driver_binding(bad_id)
        # Non-Bluetooth devices are ignored without invoking the helper.
        b._prepare_driver_binding('0003:054C:0CE6.0001')
        self.helper.assert_not_called()

    def test_injected_helper_runner_is_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            dev = FakeBtDev()
            calls = []
            runner = lambda hid, mode: calls.append((hid, mode))
            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'):
                b = Bridge(port=0, sysfs_root=str(root), dev_root=str(devroot),
                           helper_runner=runner)
                try:
                    self.assertTrue(b.start(), b.error)
                    b.stop()
                    self.assertEqual(
                        calls, [(hid_id, 'generic'), (hid_id, 'playstation')])
                finally:
                    b.stop()
            self.helper.assert_not_called()


    def test_start_uses_injected_roots_for_find_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            hidraw_file = devroot / 'hidraw0'
            hidraw_file.write_text('')
            os.chmod(hidraw_file, 0o600)

            def fake_read(self, size=64, timeout_ms=20):
                time.sleep(0.005)
                return None

            with mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.device.HidDevice.read_report',
                               side_effect=fake_read), \
                    mock.patch('ds5.device.HidDevice.write_report',
                               return_value=True):
                b = Bridge(port=0, sysfs_root=str(root),
                           dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    self.assertTrue(b.running)
                    self.assertEqual(b.hid_id, hid_id)
                    self.assertEqual(
                        self._helper_calls(), [(hid_id, 'generic')])
                    self.assertIn(str(hidraw_file), b.hidden_modes)
                finally:
                    b.stop()
                self.assertEqual(
                    self._helper_calls(),
                    [(hid_id, 'generic'), (hid_id, 'playstation')])
                self.assertEqual(
                    os.stat(hidraw_file).st_mode & 0o777, 0o600)

    def test_hidraw_hide_failure_aborts_start_and_restores_everything(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='playstation')
            evfile, _evdir = add_input_node(
                root, devroot, hid_id, 'event0', joystick=True)
            hidraw_file = devroot / 'hidraw0'
            hidraw_file.write_text('')
            os.chmod(hidraw_file, 0o600)
            dev = FakeBtDev(path=str(hidraw_file))
            real_chmod = os.chmod

            def deny_hidraw_chmod(path, mode, *args, **kwargs):
                if str(path) == str(hidraw_file):
                    raise PermissionError(13, 'denied', str(path))
                return real_chmod(path, mode, *args, **kwargs)

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach') as attach, \
                    mock.patch('ds5.bridge.vhci.detach'), \
                    mock.patch('ds5.bridge.os.chmod',
                               side_effect=deny_hidraw_chmod), \
                    mock.patch('ds5.bridge.fcntl.ioctl', return_value=0):
                b = Bridge(port=0, sysfs_root=str(root),
                           dev_root=str(devroot))
                self.assertFalse(b.start())
                self.assertIn('hidraw', b.error or '')
                self.assertIn(str(hidraw_file), b.error or '')
                self.assertTrue(dev.opened and dev.closed)
                self.assertEqual(b.hidden_modes, {})
                self.assertEqual(b.grabbed, [])
                self.assertFalse(b.running)
                attach.assert_not_called()
                self.assertEqual(
                    self._helper_calls(),
                    [(hid_id, 'generic'), (hid_id, 'playstation')])
                # The event node hidden before the failure was restored.
                self.assertEqual(
                    os.stat(evfile).st_mode & 0o777, 0o644)

    def test_start_refuses_reuse_while_detach_pending_and_preserves_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='hid-generic')
            dev = FakeBtDev()
            fail = {'flag': True}
            detach_calls = []

            def fake_detach(target):
                detach_calls.append(target)
                if fail['flag']:
                    raise RuntimeError('detach busy')

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=4) as attach, \
                    mock.patch('ds5.bridge.vhci.detach',
                               side_effect=fake_detach):
                b = Bridge(port=0, sysfs_root=str(root),
                           dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    b.stop()
                    self.assertTrue(b._attached)
                    self.assertEqual(b.attached_port, 4)
                    self.assertIn('detach busy', b.detach_error or '')
                    self.assertEqual(attach.call_count, 1)
                    helpers_before = self._helper_calls()
                    self.assertEqual(
                        helpers_before,
                        [(hid_id, 'generic'), (hid_id, 'playstation')])

                    # Reusing while detach is still pending must refuse and
                    # keep every pending state field/error intact.
                    self.assertFalse(b.start())
                    self.assertTrue(b._attached)
                    self.assertEqual(b.attached_port, 4)
                    self.assertIn('detach busy', b.detach_error or '')
                    self.assertIn('启动前清理', b.error or '')
                    self.assertEqual(attach.call_count, 1)
                    self.assertEqual(self._helper_calls(), helpers_before)
                    self.assertFalse(b.running)

                    # Once detach recovers, cleanup runs then a fresh start.
                    fail['flag'] = False
                    self.assertTrue(b.start(), b.error)
                    self.assertTrue(b.running)
                    self.assertIsNone(b.detach_error)
                    self.assertEqual(attach.call_count, 2)
                    self.assertEqual(
                        self._helper_calls(),
                        helpers_before + [(hid_id, 'generic')])
                finally:
                    fail['flag'] = False
                    b.stop()

    def test_start_refuses_reuse_while_hidden_restore_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, hid_id = make_sysfs(tmp, bound='hid-generic')
            hidraw_file = devroot / 'hidraw0'
            hidraw_file.write_text('')
            os.chmod(hidraw_file, 0o600)
            dev = FakeBtDev(path=str(hidraw_file))
            real_chmod = os.chmod

            def deny_restore(path, mode, *args, **kwargs):
                if str(path) == str(hidraw_file):
                    raise PermissionError(13, 'denied', str(path))
                return real_chmod(path, mode, *args, **kwargs)

            with mock.patch('ds5.bridge.find_device', return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach', return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'):
                b = Bridge(port=0, sysfs_root=str(root),
                           dev_root=str(devroot))
                try:
                    self.assertTrue(b.start(), b.error)
                    self.assertEqual(
                        os.stat(hidraw_file).st_mode & 0o777, 0)
                    self.assertIn(str(hidraw_file), b.hidden_modes)
                    with mock.patch('ds5.bridge.os.chmod',
                                    side_effect=deny_restore):
                        b.stop()
                        self.assertIn(str(hidraw_file), b.hidden_modes)
                        self.assertIn('恢复原始蓝牙输入节点权限失败',
                                      b.error or '')
                        helpers_before = self._helper_calls()
                        self.assertFalse(b.start())
                        self.assertIn(str(hidraw_file), b.hidden_modes)
                        self.assertIn(str(hidraw_file), b.error or '')
                        self.assertIn('恢复原始蓝牙输入节点权限失败',
                                      b.error or '')
                        self.assertFalse(b.running)
                        self.assertEqual(
                            self._helper_calls(), helpers_before)
                    # Once permissions can be restored, start cleans up and
                    # starts a fresh bridge successfully.
                    self.assertTrue(b.start(), b.error)
                    self.assertTrue(b.running)
                    self.assertEqual(
                        os.stat(hidraw_file).st_mode & 0o777, 0)
                finally:
                    b.stop()
                self.assertEqual(
                    os.stat(hidraw_file).st_mode & 0o777, 0o600)


class HidDriverHelperInvocationTests(unittest.TestCase):
    HID_ID = '0005:054C:0CE6.0001'

    def test_runs_sudo_n_helper_with_strict_arguments(self):
        proc = SimpleNamespace(returncode=0, stdout='', stderr='')
        with mock.patch('ds5.bridge.subprocess.run',
                        return_value=proc) as run:
            bridge_module._run_hid_driver_helper(self.HID_ID, 'generic')
        args, kwargs = run.call_args
        self.assertEqual(
            args[0],
            ['sudo', '-n', '/usr/local/libexec/ds5hub-linux-hid-driver',
             'switch', self.HID_ID, 'generic'])
        self.assertTrue(kwargs['text'])
        self.assertEqual(kwargs['timeout'], bridge_module.HID_DRIVER_TIMEOUT)

    def test_nonzero_exit_reports_stderr_and_setup_root_hint(self):
        proc = SimpleNamespace(
            returncode=1, stdout='',
            stderr='ds5hub-linux-hid-driver: must be run as root\n')
        with mock.patch('ds5.bridge.subprocess.run', return_value=proc):
            with self.assertRaises(RuntimeError) as ctx:
                bridge_module._run_hid_driver_helper(self.HID_ID, 'generic')
        msg = str(ctx.exception)
        self.assertIn('must be run as root', msg)
        self.assertIn('setup_root', msg)

    def test_missing_hid_generic_driver_reports_module_and_setup_hint(self):
        proc = SimpleNamespace(
            returncode=1, stdout='',
            stderr=('ds5hub-linux-hid-driver: hid-generic driver directory '
                    'not found: /sys/bus/hid/drivers/hid-generic (module '
                    'hid_generic not loaded; load it with: modprobe '
                    'hid_generic, then rerun setup_root.sh)\n'))
        with mock.patch('ds5.bridge.subprocess.run', return_value=proc):
            with self.assertRaises(RuntimeError) as ctx:
                bridge_module._run_hid_driver_helper(self.HID_ID, 'generic')
        msg = str(ctx.exception)
        self.assertIn('modprobe hid_generic', msg)
        self.assertIn('setup_root', msg)

    def test_sudo_missing_and_timeout_report_setup_root_hint(self):
        with mock.patch('ds5.bridge.subprocess.run',
                        side_effect=FileNotFoundError('sudo')):
            with self.assertRaises(RuntimeError) as ctx:
                bridge_module._run_hid_driver_helper(self.HID_ID, 'generic')
        self.assertIn('setup_root', str(ctx.exception))
        with mock.patch('ds5.bridge.subprocess.run',
                        side_effect=bridge_module.subprocess.TimeoutExpired(
                            'sudo', 1)):
            with self.assertRaises(RuntimeError) as ctx:
                bridge_module._run_hid_driver_helper(self.HID_ID, 'generic')
        self.assertIn('超时', str(ctx.exception))
        self.assertIn('setup_root', str(ctx.exception))

    def test_invalid_id_or_mode_rejected_without_running_sudo(self):
        with mock.patch('ds5.bridge.subprocess.run') as run:
            for hid_id, mode in (
                    ('0005:054C:0CE6.zz', 'generic'),
                    ('0005:054C:0CE6.0001', 'other'),
                    ('0003:054C:0CE6.0001', 'generic'),
                    ('0005:054C:0CE6.0001;id', 'generic')):
                with self.assertRaises(RuntimeError):
                    bridge_module._run_hid_driver_helper(hid_id, mode)
            run.assert_not_called()

    def test_valid_edge_id_is_accepted(self):
        proc = SimpleNamespace(returncode=0, stdout='', stderr='')
        with mock.patch('ds5.bridge.subprocess.run', return_value=proc):
            bridge_module._run_hid_driver_helper(
                '0005:054C:0DF2.00AF', 'playstation')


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
                    b = Bridge(port=busy_port, sysfs_root=str(root), dev_root=str(devroot),
                               helper_runner=lambda *args: None)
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


    def test_error_property_includes_backend_feature_and_runtime_errors(self):
        backend = BridgeBackend(FakeBtDev())
        self.assertFalse(
            backend.set_feature_report(0x05, bytes([0x05]) + bytes(40)))
        self.assertTrue(backend.feature_error)
        b = Bridge()
        b.backend = backend
        self.assertIn('feature SET', b.error or '')
        self.assertIn(backend.feature_error, b.error or '')
        backend.error = 'bt link lost while running'
        self.assertIn('bt link lost while running', b.error or '')
        # Errors remain visible after stop detaches the backend object.
        b.stop()
        self.assertIsNone(b.backend)
        self.assertIn(backend.feature_error, b.error or '')
        self.assertIn('bt link lost while running', b.error or '')

    def test_loop_error_records_error_counter_and_stop(self):
        backend = BridgeBackend(FakeBtDev())
        backend._record_loop_error('stream', RuntimeError('boom'),
                                   'stream_errors')
        self.assertEqual(
            backend.pipeline.metrics()['stream_errors'], 1)
        self.assertTrue(backend.stop.is_set())
        self.assertIn('stream', backend.error or '')
        self.assertIn('boom', backend.error or '')


class BridgeDeferredCleanupTests(unittest.TestCase):
    def test_bridge_stop_reaps_deferred_backend_after_worker_exits(self):
        class BlockingBt(FakeBtDev):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def read_report(self, size=78, timeout_ms=50):
                self.entered.set()
                self.release.wait(2.0)
                return None

        class SignalingResource:
            def __init__(self):
                self.closed = 0
                self.event = threading.Event()

            def close(self):
                self.closed += 1
                self.event.set()

        bt = BlockingBt()
        speaker = SpeakerReservoir()
        backend = BridgeBackend(bt, reservoir=speaker)
        backend.THREAD_JOIN_TIMEOUT = 0.05
        tracker = SignalingResource()
        decoder = SignalingResource()
        backend.mic_denoise = tracker
        backend.mic._decoder = decoder
        backend.start()
        b = Bridge(port=0)
        b.backend = backend
        b._running = True
        try:
            self.assertTrue(bt.entered.wait(1.0))
            b.stop()
            # Production Bridge.stop() forgets the backend immediately, while
            # the stuck worker still protects native resources from close().
            self.assertIsNone(b.backend)
            self.assertFalse(b.running)
            self.assertEqual(tracker.closed, 0)
            self.assertEqual(decoder.closed, 0)
            self.assertTrue(backend.threads)
            self.assertFalse(backend._resources_closed)
            reaper = backend._reaper
            self.assertIsNotNone(reaper)
            self.assertTrue(reaper.daemon)

            bt.release.set()
            self.assertTrue(tracker.event.wait(2.0))
            self.assertEqual(tracker.closed, 1)
            self.assertEqual(decoder.closed, 1)
            self.assertTrue(backend._resources_closed)
            self.assertTrue(speaker._closed)
            self.assertEqual(backend.threads, [])
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and backend._reaper is not None:
                time.sleep(0.005)
            self.assertIsNone(backend._reaper)
            # Repeating Bridge.stop() must not close anything a second time.
            b.stop()
            self.assertEqual(tracker.closed, 1)
            self.assertEqual(decoder.closed, 1)
        finally:
            bt.release.set()
            try:
                backend.stop_all()
            except Exception:
                pass

    def test_bridge_stop_defers_dev_close_until_workers_exit(self):
        class BlockingBt(FakeBtDev):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def read_report(self, size=78, timeout_ms=50):
                self.entered.set()
                self.release.wait(2.0)
                return None

        class FakeDev:
            def __init__(self):
                self.close_calls = 0

            def close(self):
                self.close_calls += 1

        bt = BlockingBt()
        backend = BridgeBackend(bt)
        backend.THREAD_JOIN_TIMEOUT = 0.05
        backend.start()
        dev = FakeDev()
        b = Bridge(port=0)
        b.backend = backend
        b.dev = dev
        b._running = True
        try:
            self.assertTrue(bt.entered.wait(1.0))
            b.stop()
            self.assertIsNone(b.backend)
            self.assertIsNone(b.dev)
            self.assertFalse(b.running)
            self.assertEqual(dev.close_calls, 0)
            bt.release.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and dev.close_calls == 0:
                time.sleep(0.005)
            self.assertEqual(dev.close_calls, 1)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and backend._reaper is not None:
                time.sleep(0.005)
            b.stop()
            self.assertEqual(dev.close_calls, 1)
        finally:
            bt.release.set()
            try:
                backend.stop_all()
            except Exception:
                pass

    def test_bridge_mic_controls_concurrent_with_stop_is_safe(self):
        backend = BridgeBackend(FakeBtDev())
        backend.set_mic_controls(True, 0.5, -38.0, False)
        denoise = backend.mic_denoise
        self.assertIsNotNone(denoise)
        self.assertIsNone(denoise._rnnoise)
        b = Bridge(port=0)
        b.backend = backend
        b._running = True
        entered = threading.Event()
        proceed = threading.Event()
        original = backend.set_mic_controls

        def slow_set(*args, **kwargs):
            entered.set()
            proceed.wait(2.0)
            return original(*args, **kwargs)

        backend.set_mic_controls = slow_set
        results = []
        errors = []

        def apply_controls():
            try:
                results.append(b.set_mic_controls(True, 0.9, -20.0, True))
            except Exception as exc:  # pragma: no cover - assertion aid
                errors.append(exc)

        setter = threading.Thread(target=apply_controls)
        stopper = threading.Thread(target=b.stop)
        with mock.patch('ds5.mic.RNNoiseDenoise',
                        side_effect=AssertionError('rebuilt rnnoise')) as ctor:
            try:
                setter.start()
                self.assertTrue(entered.wait(1.0))
                stopper.start()
                stopper.join(2.0)
                self.assertFalse(
                    stopper.is_alive(),
                    'Bridge.stop blocked on a slow mic control call')
                self.assertIsNone(b.backend)
                self.assertFalse(b.running)
                self.assertTrue(backend.stop.is_set())
                self.assertTrue(backend._resources_closed)
                proceed.set()
                setter.join(2.0)
                self.assertFalse(setter.is_alive())
                self.assertFalse(errors)
                ctor.assert_not_called()
            finally:
                proceed.set()
                if setter.is_alive():
                    setter.join(2.0)
                if stopper.is_alive():
                    stopper.join(2.0)
        self.assertEqual(len(results), 1)
        self.assertIs(results[0], b)
        self.assertEqual(b._mic_controls, (True, 0.9, -20.0, True))
        self.assertIs(backend.mic_denoise, denoise)
        self.assertIsNone(denoise._rnnoise)
        self.assertAlmostEqual(denoise.strength, 0.5)
        self.assertEqual(denoise.threshold_db, -38.0)
        self.assertTrue(getattr(denoise, '_bridge_closed', False))
        self.assertFalse(b.retryable_cleanup)
        self.assertFalse(b.cleanup_errors)


if __name__ == '__main__':
    unittest.main()
