"""Tests for ds5.envcheck (pure stdlib; no display, hardware or root)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import pwd
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import appimage, envcheck  # noqa: E402
from ds5.audio_probe import AudioProbe, Capability  # noqa: E402


def _audio_probe(server='pipewire-pulse',
                 caps=('output', 'monitor', 'virtual_mic', 'volume'),
                 reason='不可用'):
    capabilities = {}
    for name in ('output', 'monitor', 'virtual_mic', 'volume'):
        ok = name in caps
        capabilities[name] = Capability(ok, '可用' if ok else reason)
    return AudioProbe(server=server, capabilities=capabilities)


def _all_ok_probe():
    return {
        key: {'ok': True, 'version': '1.0', 'error': None}
        for key in ('gi', 'gtk4', 'adw1', 'gdkpixbuf', 'numpy', 'scipy')
    }


class EnvcheckTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.rule = self.tmp_path / '60-dualsense-linux-perms.rules'
        self.helper = self.tmp_path / 'dualsense-linux-perms.sh'
        self.hid_helper = self.tmp_path / 'dualsense-linux-hid-driver'
        self.sudoers = self.tmp_path / 'dualsense-linux-hid-driver.sudoers'
        self.state_file = self.tmp_path / 'permissions-state'
        self.rule.write_text(envcheck.UDEV_RULE_VERSION_MARKER + '\n# rule\n')
        self.helper.write_text('#!/bin/sh\n')
        self.hid_helper.write_text('#!/bin/sh\n')
        user = pwd.getpwuid(os.getuid()).pw_name
        self.sudoers.write_text(
            f'{user} ALL=(root) NOPASSWD: {self.hid_helper} *\n')

    def _env(self, **extra):
        env = {
            'HOME': str(self.tmp_path / 'home'),
            'PATH': '/usr/bin:/bin',
            'DISPLAY': ':0',
            'WAYLAND_DISPLAY': '',
            'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/tmp/test-bus',
            'XDG_RUNTIME_DIR': str(self.tmp_path / 'run'),
        }
        env.update(extra)
        return env

    def _run_source(self, *, which=None, find_library=None, probe=None,
                    kernel=None, env=None, audio_probe=None):
        def default_which(name):
            return f'/usr/bin/{name}'

        def default_find(soname):
            return soname

        def default_kernel(module):
            return {
                'available': True, 'loaded': True, 'source': 'loaded',
                'detail': '已加载',
            }

        patches = [
            mock.patch.object(envcheck, 'which',
                              side_effect=which or default_which),
            mock.patch.object(envcheck, 'find_library',
                              side_effect=find_library or default_find),
            mock.patch.object(envcheck, 'probe_imports',
                              return_value=probe or _all_ok_probe()),
            mock.patch.object(envcheck, 'kernel_module_info',
                              side_effect=kernel or default_kernel),
            mock.patch.object(envcheck, 'UDEV_RULE_PATH', str(self.rule)),
            mock.patch.object(envcheck, 'PERMS_HELPER_PATH', str(self.helper)),
            mock.patch.object(
                envcheck, 'HID_DRIVER_HELPER_PATH', str(self.hid_helper)),
            mock.patch.object(envcheck, 'SUDOERS_PATH', str(self.sudoers)),
            mock.patch.object(
                envcheck, 'PERMISSIONS_STATE_PATH', str(self.state_file)),
            mock.patch.object(appimage.glob, 'glob', return_value=[]),
            mock.patch.object(envcheck, 'probe_audio',
                              return_value=audio_probe or _audio_probe()),
        ]
        if which is not None:
            patches[0] = mock.patch.object(
                envcheck, 'which', side_effect=which)
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return envcheck.run_checks(
            mode='source', env=env or self._env(),
            os_release_path=str(self._ubuntu_release()))

    def _ubuntu_release(self):
        path = self.tmp_path / 'os-release-ubuntu'
        path.write_text(
            'NAME="Ubuntu"\n'
            'VERSION_ID="22.04"\n'
            'PRETTY_NAME="Ubuntu 22.04.4 LTS"\n'
            'ID=ubuntu\n'
            'ID_LIKE=debian\n')
        return path


class ReportStructureTests(EnvcheckTestBase):
    def test_all_ok_report_structure_and_exit_code(self):
        report = self._run_source()
        self.assertTrue(report['ok'])
        self.assertEqual(report['mode'], 'source')
        self.assertEqual(report['distro']['family'], 'debian')
        self.assertEqual(report['distro']['id'], 'ubuntu')
        self.assertEqual(report['summary']['required_missing'], 0)
        self.assertEqual(report['summary']['missing'], 0)
        self.assertIn('items', report)
        self.assertIn('suggested_commands', report)
        self.assertIn('notes', report)
        ids = [item['id'] for item in report['items']]
        for expected in (
                'os', 'arch', 'python', 'gi', 'gtk4', 'adw1', 'gdkpixbuf',
                'numpy', 'scipy', 'libgtk4', 'libadwaita', 'libgdkpixbuf',
                'libasound', 'libopus', 'librnnoise', 'pactl', 'parec',
                'pacat', 'pw_cli', 'pw_dump', 'pw_cat', 'audio_server',
                'audio_output', 'audio_monitor', 'audio_virtual_mic',
                'audio_volume', 'modprobe',
                'vhci_hcd', 'hid_playstation', 'hid_generic', 'snd_usb_audio',
                'udev_permissions', 'display', 'bluez', 'dbus_session',
                'tray'):
            self.assertIn(expected, ids)
        for item in report['items']:
            self.assertIn(item['status'], ('ok', 'missing', 'warning'))
            self.assertIn(item['status_label'], ('OK', '缺少', '警告'))
            self.assertIsInstance(item['required'], bool)
            self.assertIsInstance(item['bundled'], bool)
            self.assertTrue(item['name'])
            self.assertTrue(item['detail'])
        # Optional items are marked optional, required items required.
        by_id = {item['id']: item for item in report['items']}
        self.assertFalse(by_id['pactl']['required'])
        self.assertFalse(by_id['pw_cat']['required'])
        self.assertFalse(by_id['audio_server']['required'])
        self.assertTrue(by_id['libopus']['required'])
        self.assertFalse(by_id['librnnoise']['required'])
        self.assertFalse(by_id['display']['required'])
        self.assertFalse(by_id['bluez']['required'])
        self.assertFalse(by_id['tray']['required'])
        self.assertFalse(by_id['udev_permissions']['required'])

    def test_text_report_has_chinese_status_and_labels(self):
        report = self._run_source()
        text = envcheck.format_report(report)
        self.assertIn('源码运行', text)
        self.assertIn('[OK]', text)
        self.assertIn('必需', text)
        self.assertIn('可选', text)
        self.assertIn('pipewire-pulse', text)
        self.assertIn('结果: 通过', text)

    def test_json_output_is_parseable_and_matches_report(self):
        report = self._run_source()
        with mock.patch.object(envcheck, 'run_checks', return_value=report):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = envcheck.main(['--mode', 'source', '--json'])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data['ok'], True)
        self.assertEqual(data['mode'], 'source')
        self.assertEqual(data['summary']['required_missing'], 0)
        self.assertEqual(len(data['items']), len(report['items']))

    def test_main_returns_1_when_required_missing(self):
        report = self._run_source(
            which=lambda name: None if name == 'modprobe' else f'/usr/bin/{name}')
        self.assertFalse(report['ok'])
        self.assertIn('modprobe', report['missing_required'])
        with mock.patch.object(envcheck, 'run_checks', return_value=report):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = envcheck.main(['--json'])
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(buf.getvalue())['ok'])


class MissingDetectionTests(EnvcheckTestBase):
    def test_missing_commands_and_libraries_are_reported_with_commands(self):
        def which(name):
            return None if name in ('pactl', 'pw-cli') else f'/usr/bin/{name}'

        def find_lib(soname):
            return None if soname in ('libopus.so.0', 'librnnoise.so.0') else soname

        report = self._run_source(which=which, find_library=find_lib)
        self.assertFalse(report['ok'])
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['pactl']['status'], 'warning')
        self.assertEqual(by_id['pw_cli']['status'], 'warning')
        self.assertFalse(by_id['pactl']['required'])
        self.assertEqual(by_id['libopus']['status'], 'missing')
        self.assertEqual(by_id['libopus']['status_label'], '缺少')
        self.assertNotIn('pactl', report['missing_required'])
        self.assertNotIn('pw_cli', report['missing_required'])
        # Optional librnnoise missing is only a warning.
        self.assertEqual(by_id['librnnoise']['status'], 'warning')
        self.assertFalse(by_id['librnnoise']['required'])
        self.assertNotIn('librnnoise', report['missing_required'])
        # Ubuntu 22.04 official repositories have no librnnoise0 package.
        self.assertIsNone(by_id['librnnoise']['fix'])
        self.assertNotIn('librnnoise0',
                         '\n'.join(report['suggested_commands']))
        # Ubuntu 22.04 package names in fix and consolidated command.
        self.assertIn('sudo apt install -y', by_id['libopus']['fix'])
        self.assertIn('libopus0', by_id['libopus']['fix'])
        self.assertIn('pulseaudio-utils', by_id['pactl']['fix'])
        self.assertIn('pipewire-bin', by_id['pw_cli']['fix'])
        joined = '\n'.join(report['suggested_commands'])
        self.assertIn('sudo apt install -y', joined)
        self.assertIn('libopus0', joined)
        self.assertIn('pulseaudio-utils', joined)
        self.assertIn('pipewire-bin', joined)

    def test_optional_missing_items_do_not_fail(self):
        def which(name):
            if name == 'pw-cat':
                return None
            if name in ('bluetoothctl', 'bluetoothd'):
                return None
            return f'/usr/bin/{name}'

        def find_lib(soname):
            return None if soname == 'librnnoise.so.0' else soname

        env = self._env()
        env.pop('DISPLAY', None)
        env.pop('WAYLAND_DISPLAY', None)
        env.pop('DBUS_SESSION_BUS_ADDRESS', None)
        env['XDG_RUNTIME_DIR'] = str(self.tmp_path / 'no-run')
        report = self._run_source(
            which=which, find_library=find_lib, env=env)
        self.assertTrue(report['ok'])
        self.assertEqual(report['missing_required'], [])
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['pw_cat']['status'], 'warning')
        self.assertEqual(by_id['librnnoise']['status'], 'warning')
        self.assertEqual(by_id['display']['status'], 'warning')
        self.assertFalse(by_id['display']['required'])
        self.assertEqual(report['summary']['required_missing'], 0)

    def test_import_probe_failure_marks_runtime_missing(self):
        probe = {
            'gi': {'ok': True},
            'gtk4': {'ok': False, 'error': 'ValueError: Namespace Gtk not available'},
            'adw1': {'ok': True},
            'gdkpixbuf': {'ok': True},
            'numpy': {'ok': True},
            'scipy': {'ok': False, 'error': "ModuleNotFoundError: No module named 'scipy'"},
        }
        report = self._run_source(probe=probe)
        self.assertFalse(report['ok'])
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['gtk4']['status'], 'missing')
        self.assertIn('Gtk', by_id['gtk4']['detail'])
        self.assertEqual(by_id['scipy']['status'], 'missing')
        self.assertIn('scipy', report['missing_required'])
        self.assertIn('gir1.2-gtk-4.0', by_id['gtk4']['fix'])
        self.assertIn('python3-scipy', by_id['scipy']['fix'])

    def test_missing_kernel_module_is_required(self):
        def kernel(module):
            if module == 'vhci-hcd':
                return {
                    'available': False, 'loaded': False, 'source': None,
                    'detail': '未找到内核模块 vhci-hcd',
                }
            return {
                'available': True, 'loaded': True, 'source': 'loaded',
                'detail': '已加载',
            }

        report = self._run_source(kernel=kernel)
        self.assertFalse(report['ok'])
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['vhci_hcd']['status'], 'missing')
        self.assertIn('linux-modules-extra-$(uname -r)',
                      by_id['vhci_hcd']['fix'])
        self.assertIn('vhci_hcd', report['missing_required'])

    def test_missing_hid_generic_module_is_required(self):
        def kernel(module):
            if module == 'hid-generic':
                return {
                    'available': False, 'loaded': False, 'source': None,
                    'detail': '未找到内核模块 hid-generic',
                }
            return {
                'available': True, 'loaded': True, 'source': 'loaded',
                'detail': '已加载',
            }

        report = self._run_source(kernel=kernel)
        self.assertFalse(report['ok'])
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['hid_generic']['status'], 'missing')
        self.assertTrue(by_id['hid_generic']['required'])
        self.assertIn('hid_generic', report['missing_required'])

    def test_missing_udev_setup_is_warning_with_setup_hint(self):
        self.rule.unlink()
        report = self._run_source()
        self.assertTrue(report['ok'])
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['udev_permissions']['status'], 'warning')
        expected = 'sudo sh ' + shlex.quote(
            str(ROOT / 'tools' / 'setup_root.sh'))
        self.assertEqual(by_id['udev_permissions']['fix'], expected)
        self.assertIn(expected, report['suggested_commands'])

    def test_outdated_udev_rule_is_warning_with_setup_hint(self):
        self.rule.write_text('# old vhci rule without libinput ignore\n')
        report = self._run_source()
        self.assertTrue(report['ok'])
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['udev_permissions']['status'], 'warning')
        self.assertIn('版本过旧', by_id['udev_permissions']['detail'])
        expected = 'sudo sh ' + shlex.quote(
            str(ROOT / 'tools' / 'setup_root.sh'))
        self.assertEqual(by_id['udev_permissions']['fix'], expected)

    def test_v2_or_substring_rule_marker_is_outdated(self):
        for content in (
                '# dualsense-linux-perms-rule-version=2\n'
                'SUBSYSTEM=="input", ENV{LIBINPUT_IGNORE_DEVICE}="1"\n',
                '# dualsense-linux-perms-rule-version=3\n',
                '# dualsense-linux-perms-rule-version=30\n'):
            self.rule.write_text(content)
            report = self._run_source()
            by_id = {item['id']: item for item in report['items']}
            self.assertEqual(by_id['udev_permissions']['status'], 'warning',
                             content)
            self.assertIn('版本过旧', by_id['udev_permissions']['detail'])
        self.rule.write_text(envcheck.UDEV_RULE_VERSION_MARKER + '\n')
        report = self._run_source()
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['udev_permissions']['status'], 'ok')

    def test_kernel_permission_check_includes_hid_helper_and_sudoers(self):
        report = self._run_source()
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['udev_permissions']['status'], envcheck.OK)

        self.hid_helper.unlink()
        report = self._run_source()
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['udev_permissions']['status'], envcheck.WARNING)
        self.assertIn('驱动 helper', by_id['udev_permissions']['detail'])
        self.hid_helper.write_text('#!/bin/sh\n')

        self.sudoers.unlink()
        report = self._run_source()
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['udev_permissions']['status'], envcheck.WARNING)
        self.assertIn('sudoers', by_id['udev_permissions']['detail'])
        self.sudoers.write_text('otheruser ALL=(root) /bin/true\n')
        report = self._run_source()
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['udev_permissions']['status'], envcheck.WARNING)
        self.assertIn('版本过旧', by_id['udev_permissions']['detail'])
        self.assertIn('sudoers', by_id['udev_permissions']['detail'])

    def test_kernel_permission_unreadable_sudoers_requires_state_marker(self):
        user = pwd.getpwuid(os.getuid()).pw_name
        self.sudoers.write_text(
            f'{user} ALL=(root) NOPASSWD: {self.hid_helper} *\n')
        with mock.patch.object(
                appimage, 'sudoers_state', return_value='unverified'), \
                mock.patch.object(
                    appimage, 'read_permissions_state', return_value=None), \
                mock.patch.object(
                    appimage, 'sudoers_runtime_ok', return_value=False):
            report = self._run_source()
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['udev_permissions']['status'], envcheck.WARNING)
        self.assertIn('无法确认', by_id['udev_permissions']['detail'])
        self.assertIn('sudoers', by_id['udev_permissions']['detail'])

        marker = {
            'FORMAT': str(appimage.PERMISSIONS_STATE_VERSION),
            'UDEV_RULE_VERSION': str(appimage.UDEV_RULE_VERSION),
            'UDEV_RULE': str(self.rule),
            'PERMS_HELPER': str(self.helper),
            'HID_DRIVER_HELPER': str(self.hid_helper),
            'SUDOERS': str(self.sudoers),
        }
        with mock.patch.object(
                appimage, 'sudoers_state', return_value='unverified'), \
                mock.patch.object(
                    appimage, 'read_permissions_state',
                    return_value=marker):
            report = self._run_source()
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['udev_permissions']['status'], envcheck.OK)
        self.assertIn('状态标记确认', by_id['udev_permissions']['detail'])

    def test_kernel_permission_unreadable_sudoers_confirmed_by_runtime_probe(self):
        user = pwd.getpwuid(os.getuid()).pw_name
        self.sudoers.write_text(
            f'{user} ALL=(root) NOPASSWD: {self.hid_helper} *\n')
        with mock.patch.object(
                appimage, 'sudoers_state', return_value='unverified'), \
                mock.patch.object(
                    appimage, 'read_permissions_state', return_value=None), \
                mock.patch.object(
                    appimage, 'sudoers_runtime_ok',
                    return_value=True) as probe:
            report = self._run_source()
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['udev_permissions']['status'], envcheck.OK)
        self.assertIn('已通过 sudo 非交互探测确认',
                      by_id['udev_permissions']['detail'])
        probe.assert_called_once_with(str(self.hid_helper))

    def test_simulated_ssh_session_does_not_fail(self):
        env = {
            'HOME': str(self.tmp_path / 'home'),
            'PATH': '/usr/bin:/bin',
        }
        report = self._run_source(env=env)
        self.assertTrue(report['ok'])
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['display']['status'], 'warning')

    def test_appimage_setup_root_hint_is_shell_quoted(self):
        path = "/tmp/My App/$HOME/`id`/o'brien\"q\\x.AppImage"
        hint = envcheck._setup_root_hint('appimage', {'APPIMAGE': path})
        self.assertEqual(hint, shlex.quote(path) + ' --setup-root')
        self.assertEqual(shlex.split(hint), [path, '--setup-root'])
        appdir = "/tmp/My App/AppDir"
        hint = envcheck._setup_root_hint(
            'appimage', {'APPDIR': appdir})
        apprun = os.path.join(appdir, 'AppRun')
        self.assertEqual(hint, shlex.quote(apprun) + ' --setup-root')
        self.assertEqual(shlex.split(hint), [apprun, '--setup-root'])
        self.assertEqual(
            envcheck._setup_root_hint('appimage', {}),
            './DualSense-Linux-<arch>.AppImage --setup-root')
        expected_source = 'sudo sh ' + shlex.quote(
            str(ROOT / 'tools' / 'setup_root.sh'))
        self.assertEqual(
            envcheck._setup_root_hint('source', {'APPIMAGE': path}),
            expected_source)
        self.assertEqual(
            envcheck._setup_root_hint('source', {}), expected_source)
        rel_hint = envcheck._setup_root_hint(
            'appimage', {'APPIMAGE': 'relative.AppImage'})
        rel_path = os.path.abspath('relative.AppImage')
        self.assertEqual(rel_hint, shlex.quote(rel_path) + ' --setup-root')


class DistroMappingTests(unittest.TestCase):
    def test_ubuntu_2204_identification(self):
        data = envcheck.parse_os_release_text(
            'NAME="Ubuntu"\nVERSION_ID="22.04"\nID=ubuntu\nID_LIKE=debian\n'
            'PRETTY_NAME="Ubuntu 22.04.4 LTS"\n')
        distro = envcheck.identify_distro(data)
        self.assertEqual(distro['id'], 'ubuntu')
        self.assertEqual(distro['family'], 'debian')
        self.assertEqual(distro['version_id'], '22.04')
        self.assertIn('22.04', distro['pretty_name'])

    def test_known_distro_families_via_id_like(self):
        cases = {
            'Fedora': ('NAME="Fedora Linux"\nID=fedora\n', 'fedora'),
            'Arch': ('NAME="Arch Linux"\nID=arch\n', 'arch'),
            'CachyOS': ('NAME="CachyOS Linux"\nID=cachyos\nID_LIKE=arch\n', 'arch'),
            'openSUSE': ('NAME="openSUSE Tumbleweed"\nID=opensuse-tumbleweed\nID_LIKE="suse"\n', 'suse'),
            'Mint': ('NAME="Linux Mint"\nID=linuxmint\nID_LIKE=ubuntu debian\n', 'debian'),
            'Debian': ('NAME="Debian GNU/Linux"\nID=debian\n', 'debian'),
        }
        for label, (text, family) in cases.items():
            with self.subTest(label=label):
                distro = envcheck.identify_distro(
                    envcheck.parse_os_release_text(text))
                self.assertEqual(distro['family'], family)

    def test_detect_distro_from_file_and_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'os-release'
            path.write_text('ID=opensuse-leap\nVERSION_ID="15.5"\n'
                            'PRETTY_NAME="openSUSE Leap 15.5"\n')
            distro = envcheck.detect_distro(os_release_path=str(path))
            self.assertEqual(distro['family'], 'suse')
            self.assertEqual(distro['id'], 'opensuse-leap')
            missing = envcheck.detect_distro(
                os_release_path=os.path.join(tmp, 'does-not-exist'))
            self.assertEqual(missing['family'], 'unknown')

    def test_install_commands_per_family(self):
        self.assertEqual(
            envcheck.install_command('debian', ['python3-gi', 'gtk4']),
            'sudo apt install -y python3-gi gtk4')
        self.assertEqual(
            envcheck.install_command('fedora', ['python3-gobject', 'gtk4']),
            'sudo dnf install -y python3-gobject gtk4')
        self.assertEqual(
            envcheck.install_command('arch', ['python-gobject', 'gtk4']),
            'sudo pacman -S --needed python-gobject gtk4')
        self.assertEqual(
            envcheck.install_command('suse', ['python3-gobject', 'gtk4']),
            'sudo zypper install -y python3-gobject gtk4')
        self.assertEqual(
            envcheck.install_command('unknown', ['foo']),
            '请手动安装以下软件包: foo')
        self.assertEqual(
            envcheck.install_command('debian', ['foo', 'foo', 'bar']),
            'sudo apt install -y foo bar')

    def test_ubuntu_2204_baseline_package_names(self):
        expected = {
            'python': 'python3',
            'gi': 'python3-gi',
            'gtk4': 'gir1.2-gtk-4.0',
            'adw1': 'gir1.2-adw-1',
            'gdkpixbuf': 'gir1.2-gdkpixbuf-2.0',
            'numpy': 'python3-numpy',
            'scipy': 'python3-scipy',
            'libgtk4': 'libgtk-4-1',
            'libadwaita': 'libadwaita-1-0',
            'libgdkpixbuf': 'libgdk-pixbuf-2.0-0',
            'libasound': 'libasound2',
            'libopus': 'libopus0',
            'pactl': 'pulseaudio-utils',
            'parec': 'pulseaudio-utils',
            'pacat': 'pulseaudio-utils',
            'pw_cli': 'pipewire-bin',
            'pw_dump': 'pipewire-bin',
            'pw_cat': 'pipewire-bin',
            'modprobe': 'kmod',
            'vhci_hcd': 'linux-modules-extra-$(uname -r)',
            'hid_generic': 'linux-modules-extra-$(uname -r)',
            'bluez': 'bluez',
        }
        for item_id, package in expected.items():
            with self.subTest(item=item_id):
                self.assertIn(package,
                              envcheck.packages_for(item_id, 'debian'))
        self.assertEqual(envcheck.packages_for('librnnoise', 'debian'), [])


class ProbeAndHelperTests(unittest.TestCase):
    def test_probe_imports_parses_subprocess_json(self):
        payload = _all_ok_probe()
        proc = SimpleNamespace(returncode=0, stdout=json.dumps(payload),
                               stderr='')
        with mock.patch.object(envcheck, 'run_command',
                               return_value=proc) as run:
            result = envcheck.probe_imports(python='/usr/bin/python3')
        self.assertEqual(result['gi']['ok'], True)
        self.assertEqual(result['scipy']['ok'], True)
        args = run.call_args[0][0]
        self.assertEqual(args[0], '/usr/bin/python3')
        self.assertEqual(args[1], '-c')
        self.assertIn("require_version", args[2])
        self.assertIn("'Gtk', '4.0'", args[2])
        self.assertIn("'Adw', '1'", args[2])
        self.assertIn("scipy.signal", args[2])
        self.assertIn("scipy.ndimage", args[2])

    def test_probe_imports_handles_failure(self):
        with mock.patch.object(envcheck, 'run_command',
                               side_effect=OSError('boom')):
            result = envcheck.probe_imports()
        self.assertFalse(result['gi']['ok'])
        self.assertIn('boom', result['gi']['error'])
        self.assertFalse(result['numpy']['ok'])

    def test_probe_imports_uses_subprocess_run(self):
        payload = _all_ok_probe()
        proc = SimpleNamespace(returncode=0, stdout=json.dumps(payload),
                               stderr='')
        with mock.patch.object(envcheck.subprocess, 'run',
                               return_value=proc) as run:
            result = envcheck.probe_imports(python='/usr/bin/python3')
        self.assertTrue(result['gtk4']['ok'])
        self.assertTrue(run.called)
        args = run.call_args.args[0]
        self.assertEqual(args[:2], ['/usr/bin/python3', '-c'])
        self.assertEqual(run.call_args.kwargs['timeout'], 30)

    def test_probe_imports_adds_isolated_flag_when_user_site_disabled(self):
        payload = _all_ok_probe()
        proc = SimpleNamespace(returncode=0, stdout=json.dumps(payload),
                               stderr='')
        env = {'PATH': '/usr/bin:/bin', 'PYTHONNOUSERSITE': '1'}
        with mock.patch.object(envcheck, 'run_command',
                               return_value=proc) as run:
            result = envcheck.probe_imports(
                python='/usr/bin/python3', env=env)
        self.assertTrue(result['gi']['ok'])
        args = run.call_args[0][0]
        self.assertEqual(args[:3], ['/usr/bin/python3', '-s', '-c'])
        self.assertEqual(run.call_args.kwargs['env']['PYTHONNOUSERSITE'],
                         '1')

    def test_probe_imports_handles_bad_output(self):
        proc = SimpleNamespace(returncode=1, stdout='Traceback...',
                               stderr='ValueError: bad')
        with mock.patch.object(envcheck, 'run_command', return_value=proc):
            result = envcheck.probe_imports()
        self.assertFalse(result['gtk4']['ok'])
        self.assertIn('import probe failed', result['gtk4']['error'])

    def _run_fake_scipy_probe(self, signal_src='', ndimage_src=''):
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp) / 'site'
            scipy_dir = site / 'scipy'
            scipy_dir.mkdir(parents=True)
            (scipy_dir / '__init__.py').write_text(
                '__version__ = "1.8.0"\n')
            (scipy_dir / '_lib').mkdir()
            (scipy_dir / '_lib' / '__init__.py').write_text('')
            (scipy_dir / 'signal.py').write_text(signal_src)
            (scipy_dir / 'ndimage.py').write_text(ndimage_src)
            env = {
                'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                'PYTHONPATH': str(site),
                'PYTHONNOUSERSITE': '1',
            }
            return envcheck.probe_imports(
                python=sys.executable, env=env)

    def test_import_probe_accepts_working_scipy_submodules(self):
        result = self._run_fake_scipy_probe()
        self.assertTrue(result['scipy']['ok'])
        self.assertEqual(result['scipy']['version'], '1.8.0')

    def test_import_probe_reports_broken_scipy_signal(self):
        result = self._run_fake_scipy_probe(
            signal_src='import scipy._lib.decorator\n')
        self.assertFalse(result['scipy']['ok'])
        self.assertIn('scipy._lib.decorator',
                      result['scipy']['error'])

    def test_import_probe_reports_broken_scipy_ndimage(self):
        result = self._run_fake_scipy_probe(
            ndimage_src='raise ImportError("broken ndimage")\n')
        self.assertFalse(result['scipy']['ok'])
        self.assertIn('broken ndimage', result['scipy']['error'])

    def test_mode_auto_detection_env_and_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            appdir = Path(tmp) / 'AppDir'
            pkg = appdir / 'usr/share/dualsense-linux/ds5'
            pkg.mkdir(parents=True)
            (appdir / 'AppRun').write_text('#!/bin/sh\n')
            bundle_env = {'APPIMAGE': '/tmp/a.AppImage',
                          'APPDIR': str(appdir)}
            self.assertEqual(
                envcheck.detect_mode('auto', env=bundle_env,
                                     package_path=pkg),
                'appimage')
            self.assertEqual(
                envcheck.detect_mode('auto', env={'APPDIR': str(appdir)},
                                     package_path=pkg),
                'appdir')
            self.assertEqual(
                envcheck.detect_mode('source', env={'APPDIR': str(appdir)},
                                     package_path=pkg),
                'source')
            self.assertEqual(
                envcheck.detect_mode('appimage', env={}), 'appimage')
            # APPIMAGE/APPDIR leaked from another AppImage must be ignored
            # when the package does not live inside that mount.
            self.assertEqual(
                envcheck.detect_mode('auto', env=bundle_env,
                                     package_path=ROOT / 'ds5'),
                'source')
            self.assertEqual(
                envcheck.detect_mode(
                    'auto', env={'APPDIR': '/tmp/ForeignAppDir'},
                    package_path=ROOT / 'ds5'),
                'source')
            self.assertEqual(
                envcheck.detect_mode(
                    'auto', env={'APPIMAGE': '/tmp/a.AppImage'},
                    package_path=ROOT / 'ds5'),
                'source')
            # Repository package path is source mode.
            self.assertEqual(
                envcheck.detect_mode('auto', env={},
                                     package_path=ROOT / 'ds5'),
                'source')
            self.assertEqual(
                envcheck.detect_mode('auto', env={}, package_path=pkg),
                'appdir')
            self.assertEqual(envcheck.detect_appdir(env={}, package_path=pkg),
                             appdir)
            # Own APPDIR with stale APPIMAGE (AppRun marker=0) is appdir.
            stale_env = {'APPIMAGE': '/tmp/ZCode.AppImage',
                         'APPDIR': str(appdir),
                         'DS5_APPIMAGE_RUNTIME': '0'}
            self.assertEqual(
                envcheck.detect_mode('auto', env=stale_env,
                                     package_path=pkg),
                'appdir')
            stale_env['DS5_APPIMAGE_RUNTIME'] = '1'
            self.assertEqual(
                envcheck.detect_mode('auto', env=stale_env,
                                     package_path=pkg),
                'appimage')
            # Ancestor directories with AppRun are not the bundle root; the
            # validated owner dir still wins over a foreign env APPDIR.
            ancestor = Path(tmp)
            (ancestor / 'AppRun').write_text('#!/bin/sh\n')
            self.assertEqual(
                envcheck.detect_appdir(
                    env={'APPDIR': str(ancestor)}, package_path=pkg,
                    verify_env=True),
                appdir)
            hint = envcheck._setup_root_hint(
                'appdir',
                {'APPIMAGE': '/tmp/ZCode.AppImage',
                 'APPDIR': str(ancestor),
                 'DS5_APPIMAGE_RUNTIME': '0'},
                package_path=pkg, verify_env=True)
            self.assertEqual(
                hint, shlex.quote(str(appdir / 'AppRun')) + ' --setup-root')

    def test_cli_help_lists_appdir_mode(self):
        help_text = envcheck._build_parser().format_help()
        for mode in ('auto', 'source', 'appimage', 'appdir'):
            self.assertIn(mode, help_text)

    def test_check_userland_source_uses_passed_env_and_venv(self):
        items = []
        env = {
            'PATH': '/custom/bin',
            'HOME': '/custom/home',
            'CUSTOM_MARK': '1',
            'PYTHONPATH': '/existing/pythonpath',
        }
        captured = {}

        def fake_probe(python=None, env=None, timeout=30):
            captured['python'] = python
            captured['env'] = env
            return _all_ok_probe()

        with mock.patch.object(
                envcheck, '_repo_venv_site_dirs',
                return_value=['/fake/venv/site-packages']), \
                mock.patch.object(envcheck, 'probe_imports',
                                  side_effect=fake_probe), \
                mock.patch.dict(os.environ, {'ENVCHECK_LEAK': '1',
                                             'PATH': '/host/bin'}):
            envcheck._check_userland('source', env, None, items)
        probe_env = captured['env']
        self.assertEqual(captured['python'], None)
        self.assertEqual(probe_env['PATH'], '/custom/bin')
        self.assertEqual(probe_env['CUSTOM_MARK'], '1')
        self.assertNotIn('ENVCHECK_LEAK', probe_env)
        self.assertEqual(
            probe_env['PYTHONPATH'],
            '/fake/venv/site-packages:/existing/pythonpath')

        # Missing PATH falls back instead of failing subprocess setup.
        captured.clear()
        with mock.patch.object(
                envcheck, '_repo_venv_site_dirs', return_value=[]), \
                mock.patch.object(envcheck, 'probe_imports',
                                  side_effect=fake_probe), \
                mock.patch.dict(os.environ, {'PATH': '/host/bin'}):
            envcheck._check_userland('source', {'CUSTOM_MARK': '2'}, None, [])
        self.assertEqual(captured['env']['PATH'], '/host/bin')
        self.assertNotIn('ENVCHECK_LEAK', captured['env'])

    def test_check_userland_appimage_uses_passed_env_not_os_environ(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            appdir = tmp_path / 'AppDir'
            bindir = appdir / 'usr/bin'
            bindir.mkdir(parents=True)
            bundled_py = bindir / 'python3'
            bundled_py.write_text('')
            bundled_py.chmod(0o755)
            site = appdir / 'usr/lib/python3.10/site-packages'
            site.mkdir(parents=True)
            env = {
                'PATH': '/custom/bin',
                'HOME': '/custom/home',
                'CUSTOM_MARK': '1',
            }
            captured = {}

            def fake_probe(python=None, env=None, timeout=30):
                captured['python'] = python
                captured['env'] = env
                return _all_ok_probe()

            with mock.patch.object(envcheck, 'probe_imports',
                                   side_effect=fake_probe), \
                    mock.patch.dict(os.environ, {'ENVCHECK_LEAK': '1'}):
                envcheck._check_userland('appimage', env, appdir, [])
            probe_env = captured['env']
            self.assertEqual(captured['python'], str(bundled_py))
            self.assertEqual(probe_env['PYTHONHOME'], str(appdir / 'usr'))
            self.assertEqual(probe_env['LD_LIBRARY_PATH'],
                             str(appdir / 'usr/lib'))
            self.assertIn(str(appdir / 'usr/share/dualsense-linux'),
                          probe_env['PYTHONPATH'])
            self.assertIn(str(site), probe_env['PYTHONPATH'])
            self.assertEqual(probe_env.get('PYTHONNOUSERSITE'), '1')
            self.assertNotIn('ENVCHECK_LEAK', probe_env)
            self.assertEqual(probe_env['CUSTOM_MARK'], '1')

    def test_bundled_python_probes_isolate_user_site(self):
        with tempfile.TemporaryDirectory() as tmp:
            appdir = Path(tmp) / 'AppDir'
            bindir = appdir / 'usr/bin'
            bindir.mkdir(parents=True)
            python = bindir / 'python3'
            python.write_text(
                '#!/bin/sh\n'
                'if [ "${1:-}" != "-s" ]; then\n'
                '    echo "missing -s" >&2\n'
                '    exit 41\n'
                'fi\n'
                'if [ "${PYTHONNOUSERSITE:-}" != "1" ]; then\n'
                '    echo "missing PYTHONNOUSERSITE" >&2\n'
                '    exit 42\n'
                'fi\n'
                'cat <<\'EOF\'\n'
                + json.dumps(_all_ok_probe()) + '\n'
                'EOF\n')
            python.chmod(0o755)
            env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin')}
            result = envcheck.probe_imports(
                python=str(python),
                env=envcheck._appimage_python_env(appdir, env))
            self.assertTrue(result['gi']['ok'], result)

            version, error, verified = (
                envcheck._probe_bundle_python_version(
                    str(python), appdir, env))
            self.assertFalse(verified)
            self.assertIsNone(version)
            self.assertIn('无法解析', error or '')

            # --version response output is parsed with -s passed as well.
            proc = SimpleNamespace(
                returncode=0, stdout='Python 3.10.12\n', stderr='')
            with mock.patch.object(envcheck, 'run_command',
                                   return_value=proc) as run:
                version, error, verified = (
                    envcheck._probe_bundle_python_version(
                        str(python), appdir, env))
            self.assertEqual((version, error, verified),
                             ('3.10.12', None, True))
            args = run.call_args[0][0]
            self.assertEqual(args[:3], [str(python), '-s', '--version'])
            sub_env = run.call_args.kwargs['env']
            self.assertEqual(sub_env.get('PYTHONNOUSERSITE'), '1')
            self.assertEqual(sub_env.get('PYTHONSAFEPATH'), '1')

    def _bundled_python_appdir(self, script_body, name='python3.11'):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        appdir = Path(tmp.name) / ('AppDir-' + name)
        bindir = appdir / 'usr/bin'
        bindir.mkdir(parents=True)
        target = bindir / name
        target.write_text('#!/bin/sh\n' + script_body)
        target.chmod(0o755)
        (bindir / 'python3').symlink_to(name)
        return appdir

    def test_check_python_resolves_bundled_symlink_version(self):
        appdir = self._bundled_python_appdir(
            'echo "Python 3.11.2"\n', name='python3.11')
        items = []
        with mock.patch.object(
                envcheck, 'platform',
                SimpleNamespace(python_version=lambda: '3.9.0')), \
                mock.patch.object(
                    envcheck, 'sys',
                    SimpleNamespace(version_info=(3, 9))):
            envcheck._check_python('appimage', appdir, items)
        self.assertEqual(items[0]['id'], 'python')
        self.assertEqual(items[0]['status'], envcheck.OK)
        self.assertTrue(items[0]['bundled'])
        self.assertIn('Python 3.11.2', items[0]['detail'])

        appdir_old = self._bundled_python_appdir(
            'echo "Python 3.9.18"\n', name='python3.9')
        items = []
        with mock.patch.object(
                envcheck, 'platform',
                SimpleNamespace(python_version=lambda: '3.9.0')), \
                mock.patch.object(
                    envcheck, 'sys',
                    SimpleNamespace(version_info=(3, 9))):
            envcheck._check_python('appimage', appdir_old, items)
        self.assertEqual(items[0]['status'], envcheck.MISSING)

    def test_check_python_rejects_unverifiable_bundled_python(self):
        cases = {
            'corrupt_nonzero': ('echo "broken" >&2; exit 3\n', '退出码 3'),
            'empty_unparseable': ('exit 0\n', '输出无法解析'),
        }
        for label, (body, needle) in cases.items():
            with self.subTest(case=label):
                appdir = self._bundled_python_appdir(
                    body, name='python3.11')
                items = []
                envcheck._check_python(
                    'appimage', appdir, items,
                    {'PATH': '/usr/bin:/bin'})
                self.assertEqual(items[0]['status'], envcheck.MISSING)
                self.assertTrue(items[0]['bundled'])
                self.assertIn('无法验证', items[0]['detail'])
                self.assertIn(needle, items[0]['detail'])
                # Filename-derived version is still explicitly unverified.
                self.assertIn('未验证', items[0]['detail'])
                self.assertNotEqual(items[0]['status'], envcheck.OK)

        # Empty/non-executable file named python3.11 must not report OK.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        appdir = Path(tmp.name) / 'AppDir-empty'
        bindir = appdir / 'usr/bin'
        bindir.mkdir(parents=True)
        (bindir / 'python3.11').write_text('')
        (bindir / 'python3').symlink_to('python3.11')
        items = []
        envcheck._check_python('appimage', appdir, items,
                               {'PATH': '/usr/bin:/bin'})
        self.assertEqual(items[0]['status'], envcheck.MISSING)
        self.assertIn('无法验证', items[0]['detail'])
        self.assertIn('不可执行', items[0]['detail'])

    def test_check_python_bundled_timeout_is_not_ok(self):
        appdir = self._bundled_python_appdir(
            'echo "Python 3.10.12"\n', name='python3.10')
        items = []
        with mock.patch.object(
                envcheck, 'run_command',
                side_effect=subprocess.TimeoutExpired('python', 10)):
            envcheck._check_python(
                'appimage', appdir, items, {'PATH': '/usr/bin:/bin'})
        self.assertEqual(items[0]['status'], envcheck.MISSING)
        self.assertIn('超时', items[0]['detail'])
        self.assertIn('无法验证', items[0]['detail'])

    def test_check_python_bundled_normal_version_ok(self):
        appdir = self._bundled_python_appdir(
            'echo "Python 3.10.12"\n', name='python3.10')
        items = []
        with mock.patch.object(
                envcheck, 'platform',
                SimpleNamespace(python_version=lambda: '3.14.0')):
            envcheck._check_python(
                'appimage', appdir, items, {'PATH': '/usr/bin:/bin'})
        self.assertEqual(items[0]['status'], envcheck.OK)
        self.assertTrue(items[0]['bundled'])
        self.assertIn('Python 3.10.12', items[0]['detail'])
        self.assertNotIn('3.14', items[0]['detail'])

    def test_kernel_module_info_modinfo_uses_clean_host_env(self):
        proc = SimpleNamespace(
            returncode=0, stdout='filename: /lib/modules/x/vhci-hcd.ko\n',
            stderr='')
        dirty_env = {
            'PATH': '/usr/bin:/bin',
            'LD_LIBRARY_PATH': '/appdir/usr/lib',
            'LD_PRELOAD': '/bad.so',
            'PYTHONPATH': '/appdir/site',
            'PYTHONHOME': '/appdir/usr',
            'GI_TYPELIB_PATH': '/appdir/typ',
            'GCONV_PATH': '/appdir/gconv',
        }
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, dirty_env, clear=True), \
                    mock.patch.object(envcheck, 'SYS_MODULE_DIR',
                                      str(Path(tmp) / 'sys')), \
                    mock.patch.object(envcheck, 'MODULES_DIR',
                                      str(Path(tmp) / 'modules')), \
                    mock.patch.object(envcheck, 'which',
                                      return_value='/usr/bin/modinfo'), \
                    mock.patch.object(envcheck.subprocess, 'run',
                                      return_value=proc) as run:
                info = envcheck.kernel_module_info('vhci-hcd')
        self.assertTrue(info['available'])
        env = run.call_args.kwargs['env']
        for key in ('LD_LIBRARY_PATH', 'LD_PRELOAD', 'PYTHONPATH',
                    'PYTHONHOME', 'GI_TYPELIB_PATH', 'GCONV_PATH'):
            self.assertNotIn(key, env)
        self.assertEqual(env.get('LC_ALL'), 'C')

    def test_bundle_library_path_rejects_dangling_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            appdir = Path(tmp) / 'AppDir'
            libdir = appdir / 'usr/lib'
            libdir.mkdir(parents=True)
            (libdir / 'libgtk-4.so.1').symlink_to('missing.so.1')
            self.assertIsNone(envcheck._bundle_library_path(
                appdir, 'libgtk-4.so.1'))
            real = libdir / 'real.so.1'
            real.write_bytes(b'ELF')
            (libdir / 'libgtk-4.so.1').unlink()
            (libdir / 'libgtk-4.so.1').symlink_to('real.so.1')
            self.assertEqual(
                envcheck._bundle_library_path(appdir, 'libgtk-4.so.1'),
                str(libdir / 'libgtk-4.so.1'))
            (libdir / 'libgtk-4.so.1').unlink()
            (libdir / 'libgtk-4.so.1').symlink_to('missing.so.1')
            items = []
            with mock.patch.object(envcheck, 'find_library',
                                   return_value=None):
                envcheck._check_libraries('appimage', appdir, items)
            by_id = {item['id']: item for item in items}
            self.assertEqual(by_id['libgtk4']['status'], envcheck.MISSING)
            self.assertNotIn('已捆绑', by_id['libgtk4']['detail'])

    def test_kernel_module_info_sysfs_modules_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sys_root = tmp_path / 'sys_module'
            modules_root = tmp_path / 'modules'
            sys_root.mkdir()
            modules_root.mkdir()
            with mock.patch.object(envcheck, 'SYS_MODULE_DIR', str(sys_root)), \
                    mock.patch.object(envcheck, 'MODULES_DIR', str(modules_root)), \
                    mock.patch.object(envcheck.platform, 'release',
                                      return_value='6.1.0-test'), \
                    mock.patch.object(envcheck, 'which', return_value=None):
                # No sysfs, no tree -> missing.
                info = envcheck.kernel_module_info('vhci-hcd')
                self.assertFalse(info['available'])
                # Loaded module in sysfs.
                (sys_root / 'vhci_hcd').mkdir()
                info = envcheck.kernel_module_info('vhci-hcd')
                self.assertTrue(info['available'])
                self.assertTrue(info['loaded'])
                self.assertEqual(info['source'], 'loaded')
                # Available in modules.dep.
                (sys_root / 'vhci_hcd').rmdir()
                rel = modules_root / '6.1.0-test'
                rel.mkdir()
                (rel / 'modules.dep').write_text(
                    'kernel/drivers/usb/usbip/vhci-hcd.ko.zst:\n')
                info = envcheck.kernel_module_info('vhci-hcd')
                self.assertTrue(info['available'])
                self.assertFalse(info['loaded'])
                self.assertEqual(info['source'], 'file')
                # Built-in module.
                (rel / 'modules.dep').unlink()
                (rel / 'modules.builtin').write_text(
                    'kernel/sound/usb/snd-usb-audio.ko\n')
                info = envcheck.kernel_module_info('snd-usb-audio')
                self.assertTrue(info['available'])
                self.assertEqual(info['source'], 'builtin')


class AudioCapabilityReportTests(EnvcheckTestBase):
    def test_full_pulse_capabilities_are_reported(self):
        report = self._run_source(
            audio_probe=_audio_probe(server='pipewire-pulse'))
        self.assertTrue(report['ok'])
        by_id = {item['id']: item for item in report['items']}
        for item_id in ('audio_server', 'audio_output', 'audio_monitor',
                        'audio_virtual_mic', 'audio_volume'):
            self.assertEqual(by_id[item_id]['status'], 'ok', item_id)
            self.assertFalse(by_id[item_id]['required'], item_id)
        self.assertIn('pipewire-pulse', by_id['audio_server']['detail'])

    def test_pure_alsa_degrades_with_reasons_but_reports_ok(self):
        report = self._run_source(audio_probe=_audio_probe(
            server='alsa', caps=('output',), reason='纯 ALSA 无系统监听'))
        self.assertTrue(report['ok'])
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['audio_server']['status'], 'ok')
        self.assertIn('ALSA', by_id['audio_server']['detail'])
        self.assertEqual(by_id['audio_output']['status'], 'ok')
        self.assertEqual(by_id['audio_monitor']['status'], 'warning')
        self.assertIn('纯 ALSA', by_id['audio_monitor']['detail'])
        self.assertEqual(by_id['audio_virtual_mic']['status'], 'warning')
        self.assertEqual(by_id['audio_volume']['status'], 'warning')

    def test_no_audio_server_only_warns(self):
        report = self._run_source(audio_probe=_audio_probe(
            server='none', caps=(), reason='未检测到音频服务'))
        self.assertTrue(report['ok'])
        by_id = {item['id']: item for item in report['items']}
        self.assertEqual(by_id['audio_server']['status'], 'warning')
        for item_id in ('audio_output', 'audio_monitor',
                        'audio_virtual_mic', 'audio_volume'):
            self.assertEqual(by_id[item_id]['status'], 'warning', item_id)

    def test_probe_failure_is_reported_as_warning(self):
        with mock.patch.object(envcheck, 'probe_audio',
                               side_effect=RuntimeError('probe boom')):
            items = []
            envcheck._check_audio('source', self._env(), None, items)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['id'], 'audio_server')
        self.assertEqual(items[0]['status'], 'warning')
        self.assertIn('probe boom', items[0]['detail'])


class AppImageBundledTests(unittest.TestCase):
    """AppImage mode accepts bundled userland even when the host lacks it."""

    def test_appimage_bundle_satisfies_required_items_without_host_libs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            appdir = tmp_path / 'AppDir'
            typelibs = appdir / 'usr/lib/girepository-1.0'
            typelibs.mkdir(parents=True)
            for name in ('Gtk-4.0.typelib', 'Adw-1.typelib',
                         'GdkPixbuf-2.0.typelib'):
                (typelibs / name).write_bytes(b'typelib')
            site = appdir / 'usr/lib/python3.14/site-packages'
            for module in ('gi', 'numpy', 'scipy'):
                moddir = site / module
                moddir.mkdir(parents=True)
                (moddir / '__init__.py').write_text('')
            libdir = appdir / 'usr/lib'
            for soname in ('libgtk-4.so.1', 'libadwaita-1.so.0',
                           'libgdk_pixbuf-2.0.so.0', 'libasound.so.2',
                           'libopus.so.0', 'librnnoise.so.0'):
                (libdir / soname).write_bytes(b'ELF')
            bindir = appdir / 'usr/bin'
            bindir.mkdir(parents=True)
            bundled_py = bindir / 'python3'
            bundled_py.write_text('#!/bin/sh\necho "Python 3.10.12"\n')
            bundled_py.chmod(0o755)
            for command in ('pactl', 'parec', 'pacat', 'pw-cli', 'pw-dump',
                            'pw-cat', 'modprobe'):
                path = bindir / command
                path.write_text('#!/bin/sh\n')
                path.chmod(0o755)
            rule = tmp_path / 'rule'
            helper = tmp_path / 'helper'
            hid_helper = tmp_path / 'hid-helper'
            sudoers = tmp_path / 'sudoers'
            state = tmp_path / 'permissions-state'
            rule.write_text(envcheck.UDEV_RULE_VERSION_MARKER + '\n')
            helper.write_text('')
            hid_helper.write_text('')
            user = pwd.getpwuid(os.getuid()).pw_name
            sudoers.write_text(
                f'{user} ALL=(root) NOPASSWD: {hid_helper} *\n')
            env = {
                'APPDIR': str(appdir),
                'HOME': str(tmp_path / 'home'),
                'XDG_RUNTIME_DIR': str(tmp_path / 'run'),
                'DISPLAY': ':0',
                'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/tmp/bus',
            }
            ok_kernel = {
                'available': True, 'loaded': True, 'source': 'loaded',
                'detail': '已加载',
            }
            with mock.patch.object(envcheck, 'which', return_value=None), \
                    mock.patch.object(envcheck, 'find_library',
                                      return_value=None), \
                    mock.patch.object(envcheck, 'probe_imports',
                                      return_value=_all_ok_probe()), \
                    mock.patch.object(envcheck, 'kernel_module_info',
                                      return_value=ok_kernel), \
                    mock.patch.object(envcheck, 'UDEV_RULE_PATH', str(rule)), \
                    mock.patch.object(envcheck, 'PERMS_HELPER_PATH', str(helper)), \
                    mock.patch.object(
                        envcheck, 'HID_DRIVER_HELPER_PATH', str(hid_helper)), \
                    mock.patch.object(envcheck, 'SUDOERS_PATH', str(sudoers)), \
                    mock.patch.object(
                        envcheck, 'PERMISSIONS_STATE_PATH', str(state)), \
                    mock.patch.object(appimage.glob, 'glob', return_value=[]), \
                    mock.patch.object(envcheck, 'probe_audio',
                                      return_value=_audio_probe()):
                report = envcheck.run_checks(
                    mode='appimage', env=env,
                    os_release_path=str(tmp_path / 'os-release'))
            self.assertTrue(report['ok'], report['missing_required'])
            self.assertEqual(report['mode'], 'appimage')
            by_id = {item['id']: item for item in report['items']}
            for item_id in ('python', 'gi', 'gtk4', 'adw1', 'gdkpixbuf',
                            'numpy', 'scipy', 'libgtk4', 'libadwaita',
                            'libgdkpixbuf', 'libasound', 'libopus',
                            'librnnoise', 'pactl', 'parec', 'pacat',
                            'pw_cli', 'pw_dump', 'pw_cat', 'modprobe'):
                self.assertEqual(by_id[item_id]['status'], 'ok', item_id)
                self.assertTrue(by_id[item_id]['bundled'], item_id)
                self.assertIn('已捆绑', by_id[item_id]['detail'])
            text = envcheck.format_report(report)
            self.assertIn('已捆绑', text)

    def test_appimage_unbundled_python_does_not_report_bundled_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            appdir = tmp_path / 'AppDir'
            typelibs = appdir / 'usr/lib/girepository-1.0'
            typelibs.mkdir(parents=True)
            (typelibs / 'Gtk-4.0.typelib').write_bytes(b'typelib')
            site = appdir / 'usr/lib/python3.14/site-packages'
            moddir = site / 'numpy'
            moddir.mkdir(parents=True)
            (moddir / '__init__.py').write_text('')
            env = {'APPDIR': str(appdir), 'PATH': '/usr/bin:/bin'}
            items = []
            with mock.patch.object(
                    envcheck, 'probe_imports',
                    return_value=_all_ok_probe()):
                envcheck._check_userland('appimage', env, appdir, items)
            by_id = {item['id']: item for item in items}
            self.assertEqual(by_id['gtk4']['status'], 'missing')
            self.assertIn('未验证', by_id['gtk4']['detail'])
            self.assertFalse(by_id['gtk4']['detail'].startswith('已捆绑:'))

    def test_appimage_bundled_python_version_checked_not_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            appdir = tmp_path / 'AppDir'
            bindir = appdir / 'usr/bin'
            bindir.mkdir(parents=True)
            python = bindir / 'python3'
            python.write_text('#!/bin/sh\necho "Python 3.10.12"\n')
            python.chmod(0o755)
            items = []
            env = {'PATH': '/usr/bin:/bin'}
            with mock.patch.object(
                    envcheck.platform, 'python_version',
                    return_value='3.14.0'), \
                    mock.patch.object(
                        envcheck.sys, 'version_info', (3, 14)):
                envcheck._check_python('appimage', appdir, items, env)
            self.assertEqual(items[0]['status'], envcheck.OK)
            self.assertTrue(items[0]['bundled'])
            self.assertIn('Python 3.10.12', items[0]['detail'])
            self.assertNotIn('3.14', items[0]['detail'])

            python.write_text('#!/bin/sh\necho "Python 3.9.18"\n')
            items = []
            envcheck._check_python('appimage', appdir, items, env)
            self.assertEqual(items[0]['status'], envcheck.MISSING)
            self.assertIn('3.9.18', items[0]['detail'])

            python.unlink()
            items = []
            envcheck._check_python('appimage', appdir, items, env)
            self.assertEqual(items[0]['status'], envcheck.MISSING)
            self.assertFalse(items[0].get('bundled'))
            self.assertIn('未找到捆绑', items[0]['detail'])

    def test_appimage_check_audio_prepends_bundled_bin_to_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            appdir = Path(tmp) / 'AppDir'
            bindir = appdir / 'usr/bin'
            bindir.mkdir(parents=True)
            captured = {}

            def fake_probe(env, resolve=None):
                captured['env'] = dict(env)
                return _audio_probe()

            items = []
            with mock.patch.object(
                    envcheck, 'probe_audio', side_effect=fake_probe):
                envcheck._check_audio(
                    'appimage', {'PATH': '/usr/bin:/bin'}, appdir, items)
            path = captured['env']['PATH'].split(':')
            self.assertEqual(path[0], str(bindir))
            self.assertIn('/usr/bin', path)

    def test_source_mode_audio_env_path_unchanged(self):
        captured = {}

        def fake_probe(env, resolve=None):
            captured['env'] = dict(env)
            return _audio_probe()

        with mock.patch.object(
                envcheck, 'probe_audio', side_effect=fake_probe):
            envcheck._check_audio(
                'source', {'PATH': '/usr/bin:/bin'}, None, [])
        self.assertEqual(captured['env']['PATH'], '/usr/bin:/bin')

    def test_detect_appdir_mode_label(self):
        report = envcheck.finalize_report(
            'appdir',
            envcheck.identify_distro({'ID': 'ubuntu', 'ID_LIKE': 'debian'}),
            [], env={})
        self.assertEqual(report['mode'], 'appdir')
        self.assertIn('AppDir', report['mode_label'])
        hint = envcheck._setup_root_hint(
            'appdir', {'APPDIR': '/tmp/AppDir'})
        self.assertEqual(
            shlex.split(hint), ['/tmp/AppDir/AppRun', '--setup-root'])

    def test_appimage_missing_bundle_required_when_host_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            appdir = tmp_path / 'AppDir'
            appdir.mkdir()
            env = {'APPDIR': str(appdir), 'HOME': str(tmp_path / 'home')}
            with mock.patch.object(envcheck, 'which', return_value=None), \
                    mock.patch.object(envcheck, 'find_library',
                                      return_value=None), \
                    mock.patch.object(envcheck, 'probe_imports',
                                      return_value={
                                          k: {'ok': False, 'error': 'missing'}
                                          for k in ('gi', 'gtk4', 'adw1',
                                                    'gdkpixbuf', 'numpy',
                                                    'scipy')}), \
                    mock.patch.object(envcheck, 'kernel_module_info',
                                      return_value={
                                          'available': False, 'loaded': False,
                                          'source': None, 'detail': 'missing'}), \
                    mock.patch.object(envcheck, 'probe_audio',
                                      return_value=_audio_probe()):
                report = envcheck.run_checks(
                    mode='appimage', env=env,
                    os_release_path=str(tmp_path / 'os-release'))
            self.assertFalse(report['ok'])
            self.assertIn('gtk4', report['missing_required'])
            self.assertIn('libgtk4', report['missing_required'])
            self.assertNotIn('pactl', report['missing_required'])
            by_id = {item['id']: item for item in report['items']}
            self.assertEqual(by_id['pactl']['status'], 'warning')



class Ds5ctlLightweightTests(unittest.TestCase):
    def test_light_commands_work_without_numpy_scipy(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shutil.copy2(ROOT / 'ds5ctl', tmp_path / 'ds5ctl')
            shutil.copy2(ROOT / 'VERSION', tmp_path / 'VERSION')
            shutil.copytree(
                ROOT / 'ds5', tmp_path / 'ds5',
                ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
            fake_mods = tmp_path / 'fake_mods'
            fake_mods.mkdir()
            (fake_mods / 'numpy.py').write_text(
                'raise ImportError("simulated missing numpy")\n')
            (fake_mods / 'scipy.py').write_text(
                'raise ImportError("simulated missing scipy")\n')
            ds5ctl = tmp_path / 'ds5ctl'
            ds5ctl.chmod(0o755)
            env = dict(os.environ)
            env.pop('DS5_PYTHON', None)
            env['HOME'] = str(tmp_path / 'home')
            env['PYTHONPATH'] = str(fake_mods)

            subprocess.run(['/bin/sh', '-n', str(ds5ctl)], check=True)
            proc = subprocess.run(
                [str(ds5ctl), '--version'], env=env,
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            expected_version = (ROOT / 'VERSION').read_text(
                encoding='utf-8').strip()
            self.assertIn(f'ds5ctl {expected_version}', proc.stdout)
            proc = subprocess.run(
                [str(ds5ctl), '-h'], env=env,
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('usage:', proc.stdout.lower())
            proc = subprocess.run(
                [str(ds5ctl), 'devices'], env=env,
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            proc = subprocess.run(
                [str(ds5ctl), 'status'], env=env,
                capture_output=True, text=True, timeout=60)
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + proc.stderr
            self.assertIn('numpy', combined)
            self.assertIn('环境检查报告', proc.stderr)


if __name__ == '__main__':
    unittest.main()
