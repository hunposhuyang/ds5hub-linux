"""Tests for ds5.appimage (Desktop Entry, markers, root setup)."""
from __future__ import annotations

import contextlib
import io
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import appimage  # noqa: E402

DESKTOP_TEMPLATE = (
    '[Desktop Entry]\n'
    'Type=Application\n'
    'Name=DualSense Linux\n'
    'Comment=Test comment\n'
    'Exec=ds5ui\n'
    'Icon=dev.hpsy.DualSense\n'
    'Terminal=false\n'
    'Categories=Settings;HardwareSettings;\n'
)


class AppImageTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Keep directory modes deterministic across systems with umask 0002
        # (e.g. Ubuntu desktop defaults); parent-chain checks reject
        # group-writable directories.
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)
        self.root = Path(self.tmp.name)
        self.appdir = self.root / 'AppDir'
        self.home = self.root / 'home'
        self.data_home = self.root / 'data'
        self.config_home = self.root / 'config'
        (self.home).mkdir()
        resource_patch = mock.patch.object(
            appimage, '_resource_root', return_value=str(self.appdir))
        resource_patch.start()
        self.addCleanup(resource_patch.stop)
        self.env = {
            'HOME': str(self.home),
            'XDG_DATA_HOME': str(self.data_home),
            'XDG_CONFIG_HOME': str(self.config_home),
            'APPDIR': str(self.appdir),
            'APPIMAGE': str(self.root / 'DualSense Linux.AppImage'),
            'PATH': str(self.root / 'empty-bin'),
        }

    def _write(self, rel, data, mode=None):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data)
        if mode is not None:
            path.chmod(mode)
        return path

    def _make_appdir(self, *, desktop=True, icons=True):
        self.appdir.mkdir(parents=True, exist_ok=True)
        if desktop:
            self._write('AppDir/dev.hpsy.DualSense.desktop', DESKTOP_TEMPLATE)
        if icons:
            self._write('AppDir/usr/share/icons/hicolor/256x256/apps/'
                        'dev.hpsy.DualSense.png', b'PNG-256')
            self._write('AppDir/usr/share/icons/hicolor/scalable/apps/'
                        'dev.hpsy.DualSense.svg', '<svg/>')

    def _patch_env(self):
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)


class AppImageDetectionTests(AppImageTestCase):
    def test_is_appimage_requires_appimage_env(self):
        self.assertTrue(appimage.is_appimage({'APPIMAGE': '/tmp/a.AppImage'}))
        self.assertTrue(appimage.is_appimage(
            {'APPIMAGE': '/tmp/a.AppImage', 'APPDIR': '/tmp/AppDir'}))
        # APPDIR alone is a tar.gz install or unpacked AppDir, not AppImage.
        self.assertFalse(appimage.is_appimage({'APPDIR': '/tmp/AppDir'}))
        self.assertFalse(appimage.is_appimage({}))
        self.assertFalse(appimage.is_appimage({'APPIMAGE': '', 'APPDIR': ''}))
        with mock.patch.dict(os.environ, {'APPIMAGE': '/x.AppImage'}, clear=True):
            self.assertTrue(appimage.is_appimage())
        with mock.patch.dict(os.environ, {'APPDIR': '/x/AppDir'}, clear=True):
            self.assertFalse(appimage.is_appimage())

    def test_appdir_helpers_detect_apdir_only(self):
        self.assertEqual(
            appimage.appdir_path({'APPDIR': ' /tmp/AppDir '}), '/tmp/AppDir')
        self.assertIsNone(appimage.appdir_path({}))
        self.assertIsNone(appimage.appdir_path({'APPDIR': '   '}))
        self.assertTrue(appimage.has_appdir({'APPDIR': '/tmp/AppDir'}))
        self.assertFalse(appimage.has_appdir({'APPIMAGE': '/x.AppImage'}))
        self.assertFalse(appimage.has_appdir({}))

    def test_integrate_desktop_noop_without_appimage(self):
        self._make_appdir()
        env = dict(self.env)
        env.pop('APPIMAGE')
        env.pop('APPDIR')
        self.assertFalse(appimage.integrate_desktop(env=env))
        self.assertFalse(
            (self.data_home / 'applications' /
             'dev.hpsy.DualSense.desktop').exists())

    def test_appdir_only_does_not_integrate_desktop(self):
        self._make_appdir()
        env = dict(self.env)
        env.pop('APPIMAGE')
        self.assertFalse(appimage.integrate_desktop(env=env))
        desktop = self.data_home / 'applications' / 'dev.hpsy.DualSense.desktop'
        self.assertFalse(desktop.exists())
        self.assertFalse((self.data_home / 'icons').exists())
        with mock.patch.dict(os.environ, env, clear=True):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = appimage.main(['--integrate-desktop'])
        self.assertEqual(rc, 0)
        self.assertIn('不是 AppImage', buf.getvalue())
        self.assertFalse(desktop.exists())

    def test_manual_setup_hint_uses_absolute_quoted_appimage(self):
        path = str(self.root / 'dir with space' /
                   "DualSense $x`y'o\"q.AppImage")
        with mock.patch.dict(os.environ, {'APPIMAGE': path}, clear=True):
            hint = appimage.manual_setup_hint()
        self.assertEqual(hint, shlex.quote(path) + ' --setup-root')
        self.assertEqual(shlex.split(hint), [path, '--setup-root'])
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        with mock.patch.dict(os.environ, {'APPIMAGE': 'relative.AppImage'},
                             clear=True):
            hint = appimage.manual_setup_hint()
        expected = os.path.abspath(str(self.root / 'relative.AppImage'))
        self.assertEqual(hint, shlex.quote(expected) + ' --setup-root')
        with mock.patch.dict(os.environ, {}, clear=True):
            hint = appimage.manual_setup_hint()
        self.assertIn('--setup-root', hint)
        self.assertNotIn('DualSense-Linux-<arch>', hint)

    def test_appdir_only_does_not_offer_system_setup(self):
        env = {'APPDIR': str(self.appdir)}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(
                    appimage, 'permission_setup_needed',
                    side_effect=AssertionError('must not check permissions')
                ) as perm, \
                mock.patch.object(
                    appimage, 'should_prompt_setup',
                    side_effect=AssertionError('must not prompt')):
            self.assertFalse(appimage.should_offer_setup_prompt())
        perm.assert_not_called()


class SetupRootPermissionTests(AppImageTestCase):
    def _script(self):
        return (ROOT / 'tools' / 'setup_root.sh').read_text(encoding='utf-8')

    def _hid_helper_source(self):
        text = self._script()
        start = text.index("cat > \"$helper_hid_tmp\" <<'EOS'")
        end = text.index('\nEOS\n', start)
        block = text[start:end]
        return block.split('\n', 1)[1]

    def _helper_script(self, sysroot):
        source = self._hid_helper_source()
        source = source.replace('/sys/', str(sysroot) + '/')
        source = source.replace('[ "$(id -u)" -eq 0 ]', '[ 0 -eq 0 ]')
        path = self.root / 'dualsense-linux-hid-driver-test'
        path.write_text(source, encoding='utf-8')
        path.chmod(0o755)
        return path

    def _run_helper(self, sysroot, *args):
        helper = self._helper_script(sysroot)
        return subprocess.run(
            [str(helper), *args], capture_output=True, text=True)

    def _make_fake_hid_sysfs(self, tmp, *, bound='playstation',
                             hid_id='0005:054C:0CE6.0001',
                             uevent_id='0005:0000054C:00000CE6',
                             param_value='0\n'):
        sysroot = Path(tmp) / 'sys'
        bus_dev = sysroot / 'bus/hid/devices' / hid_id
        bus_dev.mkdir(parents=True)
        if uevent_id is not None:
            (bus_dev / 'uevent').write_text(
                f'HID_ID={uevent_id}\nHID_NAME=DualSense\n')
        drivers = sysroot / 'bus/hid/drivers'
        for drv in ('playstation', 'hid-generic'):
            (drivers / drv).mkdir(parents=True)
            (drivers / drv / 'unbind').write_text('')
            (drivers / drv / 'bind').write_text('')
        if bound:
            (drivers / bound / hid_id).symlink_to(bus_dev)
        param = sysroot / 'module/hid/parameters/ignore_special_drivers'
        param.parent.mkdir(parents=True)
        if param_value is not None:
            param.write_text(param_value)
        return sysroot, bus_dev, drivers, param

    def test_perms_helper_keeps_global_hid_attrs_root_only(self):
        text = self._script()
        for attr in (
                '/sys/bus/hid/drivers/playstation/unbind',
                '/sys/bus/hid/drivers/playstation/bind',
                '/sys/bus/hid/drivers/hid-generic/unbind',
                '/sys/bus/hid/drivers/hid-generic/bind',
                '/sys/module/hid/parameters/ignore_special_drivers'):
            self.assertIn(attr, text)
        start = text.index("cat > \"$helper_tmp\" <<'EOS'")
        end = text.index('\nEOS\n', start)
        helper = text[start:end]
        # Only the vhci attributes are chowned to the desktop user.
        self.assertEqual(helper.count('chown -- "$TARGET_USER" "$f"'), 1)
        self.assertIn('/sys/devices/platform/vhci_hcd.*/attach', helper)
        self.assertIn('chown root:root "$f"', helper)
        self.assertIn('chmod 200 "$f"', helper)
        self.assertIn('chmod 600 "$f"', helper)
        self.assertIn('ignore_special_drivers', helper)
        self.assertNotIn('chmod 666', text)
        # Install and uninstall both repair legacy HID ownership.
        self.assertIn('restore_legacy_hid_perms', text)
        self.assertGreaterEqual(text.count('restore_legacy_hid_perms'), 3)

    def _run_user_validation(self, env_extra):
        text = self._script()
        start = text.index('TARGET_USER=""\n')
        end = text.index('if ! command -v modprobe', start)
        block = text[start:end]
        harness = """
id() {
    case "$1" in
        --) return 0 ;;
        -u) printf '%s\\n' "$FAKE_UID" ;;
        *) return 1 ;;
    esac
}
getent() { return 2; }
""" + block + "\necho VALIDATION_OK\n"
        env = {
            'PATH': '/usr/bin:/bin',
            'SUDO_USER': 'fakeuser',
            'FAKE_UID': '1001',
        }
        env.update(env_extra)
        return subprocess.run(
            ['/bin/sh', '-c', harness], capture_output=True, text=True,
            env=env)

    def test_target_user_validation_rejects_system_and_nonlogin_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            passwd = Path(tmp) / 'passwd'
            passwd.write_text(
                'fakeuser:x:1001:1001:Fake:/home/fake:/bin/bash\n'
                'sysuser:x:999:999:System:/var/lib/sys:/bin/sh\n'
                'nogin:x:1002:1002:No:/home/no:/usr/sbin/nologin\n'
                'mismatch:x:1000:1000:M:/home/m:/bin/bash\n')
            ok = self._run_user_validation({
                'DS5_PASSWD_FILE': str(passwd)})
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn('VALIDATION_OK', ok.stdout)
            # UID < 1000 is a system account.
            low = self._run_user_validation({
                'SUDO_USER': 'sysuser', 'FAKE_UID': '999',
                'DS5_PASSWD_FILE': str(passwd)})
            self.assertNotEqual(low.returncode, 0)
            self.assertIn('UID < 1000', low.stderr)
            # Interactive UID but nologin/false shell is still refused.
            nologin = self._run_user_validation({
                'SUDO_USER': 'nogin', 'FAKE_UID': '1002',
                'DS5_PASSWD_FILE': str(passwd)})
            self.assertNotEqual(nologin.returncode, 0)
            self.assertIn('non-login shell', nologin.stderr)
            # passwd UID differing from id -u is refused.
            mismatch = self._run_user_validation({
                'SUDO_USER': 'mismatch', 'FAKE_UID': '1001',
                'DS5_PASSWD_FILE': str(passwd)})
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertIn('UID mismatch', mismatch.stderr)
            # Name whitelist still rejects shell metacharacters.
            bad = self._run_user_validation({
                'SUDO_USER': 'bad;id', 'DS5_PASSWD_FILE': str(passwd)})
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn('unsupported user name', bad.stderr)

    def test_installs_strict_helper_sudoers_and_uninstall_removes_them(self):
        text = self._script()
        self.assertIn(
            'HID_DRIVER_HELPER=/usr/local/libexec/dualsense-linux-hid-driver',
            text)
        self.assertIn(
            'SUDOERS_FILE=/etc/sudoers.d/dualsense-linux-hid-driver', text)
        self.assertIn('helper_hid_tmp', text)
        self.assertIn('chown root:root "$helper_hid_tmp"', text)
        self.assertIn('chmod 755 "$helper_hid_tmp"', text)
        self.assertIn(
            '$TARGET_USER ALL=(root) NOPASSWD: '
            '/usr/local/libexec/dualsense-linux-hid-driver *',
            text)
        # hid_generic is loaded and persisted for the bridge driver switch.
        self.assertIn('modprobe hid_generic', text)
        self.assertIn("printf 'vhci-hcd\\nhid_playstation\\nhid_generic\\n'",
                      text)
        # System accounts are rejected without weakening the name whitelist.
        self.assertIn('TARGET_UID" -lt 1000', text)
        self.assertIn('nologin|false)', text)
        self.assertIn('case "$TARGET_USER" in', text)
        self.assertIn('*[!A-Za-z0-9._-]*', text)
        self.assertIn('chown root:root "$sudoers_tmp"', text)
        self.assertIn('chmod 440 "$sudoers_tmp"', text)
        self.assertIn('visudo -cf', text)
        self.assertIn('"$HID_DRIVER_HELPER"', text)
        self.assertIn('"$SUDOERS_FILE"', text)
        uninstall = text[text.index('uninstall() {'):text.index('if [ "${1:-}" = "--uninstall" ]')]
        self.assertIn('"$HID_DRIVER_HELPER"', uninstall)
        self.assertIn('"$SUDOERS_FILE"', uninstall)
        self.assertIn('restore_legacy_hid_perms', uninstall)

    def test_strict_helper_validates_arguments_and_has_no_eval(self):
        source = self._hid_helper_source()
        self.assertNotIn('eval', source)
        self.assertIn('ignore_special_drivers', source)
        self.assertIn('0005:0000054C:00000CE6', source)
        self.assertIn('0005:0000054C:00000DF2', source)
        self.assertIn('generic|playstation', source)
        with tempfile.TemporaryDirectory() as tmp:
            sysroot, _dev, drivers, param = self._make_fake_hid_sysfs(tmp)
            for args, needle in (
                    ((), 'usage:'),
                    (('switch', '0005:054C:0CE6.0001'), 'usage:'),
                    (('run', '0005:054C:0CE6.0001', 'generic'),
                     'unsupported action'),
                    (('switch', '0005:054C:0CE6.zz', 'generic'),
                     'invalid hid_id'),
                    (('switch', '0005:054C:0CE6.0001;id', 'generic'),
                     'invalid hid_id'),
                    (('switch', '0003:054C:0CE6.0001', 'generic'),
                     'invalid hid_id'),
                    (('switch', '0005:054C:0CE6.0001', 'other'),
                     'invalid mode'),
                    (('switch', '0005:054C:0CE6.9999', 'generic'),
                     'not found')):
                proc = self._run_helper(sysroot, *args)
                self.assertNotEqual(proc.returncode, 0, args)
                self.assertIn(needle, proc.stderr)
            self.assertEqual(param.read_text().strip(), '0')
            self.assertFalse(
                (drivers / 'playstation/unbind').read_text().strip())
        # Syntax check via /bin/sh -n on the generated script.
        with tempfile.TemporaryDirectory() as tmp:
            helper = self._helper_script(Path(tmp) / 'sys')
            proc = subprocess.run(['/bin/sh', '-n', str(helper)],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_helper_sets_param_during_generic_bind_and_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysroot, _dev, drivers, param = self._make_fake_hid_sysfs(
                tmp, bound='playstation')
            hid_id = '0005:054C:0CE6.0001'
            bind = drivers / 'hid-generic/bind'
            bind.unlink()
            os.mkfifo(bind)
            helper = self._helper_script(sysroot)
            proc = subprocess.Popen(
                [str(helper), 'switch', hid_id, 'generic'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            seen = None
            deadline = time.time() + 5
            while time.time() < deadline:
                seen = param.read_text().strip()
                if seen == '1' or proc.poll() is not None:
                    break
                time.sleep(0.01)
            self.assertEqual(seen, '1')
            with open(bind, 'r') as f:
                written = f.read().strip()
            _out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, err)
            self.assertEqual(written, hid_id)
            self.assertEqual(param.read_text().strip(), '0')

    def test_helper_reports_missing_driver_directory_with_modprobe_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysroot, _dev, drivers, param = self._make_fake_hid_sysfs(tmp)
            (drivers / 'hid-generic').rename(drivers / 'hid-generic.off')
            proc = self._run_helper(
                sysroot, 'switch', '0005:054C:0CE6.0001', 'generic')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('hid-generic driver directory not found',
                          proc.stderr)
            self.assertIn('modprobe hid_generic', proc.stderr)
            self.assertEqual(param.read_text().strip(), '0')

    def test_helper_playstation_bind_failure_rebinds_hid_generic(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysroot, _dev, drivers, param = self._make_fake_hid_sysfs(
                tmp, bound='hid-generic')
            hid_id = '0005:054C:0CE6.0001'
            (drivers / 'playstation/bind').unlink()
            (drivers / 'playstation/bind').mkdir()
            proc = self._run_helper(sysroot, 'switch', hid_id, 'playstation')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('failed to write', proc.stderr)
            self.assertEqual(
                (drivers / 'hid-generic/unbind').read_text().strip(), hid_id)
            self.assertEqual(
                (drivers / 'hid-generic/bind').read_text().strip(), hid_id)

    def test_helper_switches_generic_restores_param_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysroot, _dev, drivers, param = self._make_fake_hid_sysfs(
                tmp, bound='playstation')
            hid_id = '0005:054C:0CE6.0001'
            proc = self._run_helper(sysroot, 'switch', hid_id, 'generic')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(param.read_text().strip(), '0')
            self.assertEqual(
                (drivers / 'playstation/unbind').read_text().strip(), hid_id)
            self.assertEqual(
                (drivers / 'hid-generic/bind').read_text().strip(), hid_id)
            # Already on hid-generic: idempotent and parameter untouched.
            (drivers / 'playstation' / hid_id).unlink()
            (drivers / 'hid-generic' / hid_id).symlink_to(
                sysroot / 'bus/hid/devices' / hid_id)
            param.write_text('0\n')
            for rel in ('playstation/unbind', 'hid-generic/bind'):
                (drivers / rel).write_text('')
            proc = self._run_helper(sysroot, 'switch', hid_id, 'generic')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(param.read_text().strip(), '0')
            self.assertEqual(
                (drivers / 'hid-generic/bind').read_text(), '')
            self.assertEqual(
                (drivers / 'playstation/unbind').read_text(), '')

    def test_helper_switch_playstation_and_preserves_param(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysroot, _dev, drivers, param = self._make_fake_hid_sysfs(
                tmp, bound='hid-generic')
            hid_id = '0005:054C:0CE6.0001'
            param.write_text('1\n')
            proc = self._run_helper(sysroot, 'switch', hid_id, 'playstation')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(param.read_text().strip(), '1')
            self.assertEqual(
                (drivers / 'hid-generic/unbind').read_text().strip(), hid_id)
            self.assertEqual(
                (drivers / 'playstation/bind').read_text().strip(), hid_id)
            # Already on playstation: idempotent success.
            (drivers / 'hid-generic' / hid_id).unlink()
            (drivers / 'playstation' / hid_id).symlink_to(
                sysroot / 'bus/hid/devices' / hid_id)
            (drivers / 'hid-generic/unbind').write_text('')
            proc = self._run_helper(sysroot, 'switch', hid_id, 'playstation')
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_helper_bind_failure_restores_param_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysroot, _dev, drivers, param = self._make_fake_hid_sysfs(
                tmp, bound='playstation')
            hid_id = '0005:054C:0CE6.0001'
            (drivers / 'hid-generic/bind').unlink()
            (drivers / 'hid-generic/bind').mkdir()
            proc = self._run_helper(sysroot, 'switch', hid_id, 'generic')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('failed to write', proc.stderr)
            self.assertEqual(param.read_text().strip(), '0')
            self.assertEqual(
                (drivers / 'playstation/bind').read_text().strip(), hid_id)

    def test_helper_param_failures_are_reported_without_silent_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysroot, _dev, drivers, param = self._make_fake_hid_sysfs(
                tmp, bound='playstation')
            hid_id = '0005:054C:0CE6.0001'
            # Unreadable parameter file (directory) fails before unbinding.
            param.unlink()
            param.mkdir()
            proc = self._run_helper(sysroot, 'switch', hid_id, 'generic')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('cannot read', proc.stderr)
            self.assertEqual(
                (drivers / 'playstation/unbind').read_text(), '')
            # Read-only parameter file fails to write; playstation is rolled back.
            param.rmdir()
            param.write_text('0\n')
            if os.geteuid() == 0:
                self.skipTest('root bypasses chmod-based permission test')
            param.chmod(0o400)
            proc = self._run_helper(sysroot, 'switch', hid_id, 'generic')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('failed to write', proc.stderr)
            self.assertEqual(param.read_text().strip(), '0')
            self.assertEqual(
                (drivers / 'playstation/bind').read_text().strip(), hid_id)

    def test_helper_rejects_uevent_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysroot, _dev, drivers, param = self._make_fake_hid_sysfs(
                tmp, bound='playstation',
                uevent_id='0005:0000054C:00000DF2')
            proc = self._run_helper(
                sysroot, 'switch', '0005:054C:0CE6.0001', 'generic')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('HID_ID mismatch', proc.stderr)
            self.assertEqual(
                (drivers / 'playstation/unbind').read_text(), '')
            self.assertEqual(param.read_text().strip(), '0')

    def test_udev_rule_reapplies_perms_after_hid_generic_loads(self):
        text = self._script()
        self.assertIn('KERNEL=="hid_generic"', text)
        self.assertIn('KERNEL=="hid_playstation"', text)
        self.assertIn('KERNEL=="hid"', text)

    def test_udev_rule_ignores_libinput_only_for_event_nodes(self):
        text = self._script()
        self.assertIn(appimage.UDEV_RULE_VERSION_MARKER, text)
        rule = text[text.index("cat > \"$UDEV_RULE\" <<'EOS'"):]
        rule = rule[:rule.index('\nEOS\n')]
        libinput_lines = [line for line in rule.splitlines()
                          if 'LIBINPUT_IGNORE_DEVICE' in line]
        self.assertEqual(len(libinput_lines), 2)
        for line in libinput_lines:
            self.assertIn('SUBSYSTEM=="input"', line)
            self.assertIn('KERNEL=="event*"', line)
            self.assertIn('ENV{LIBINPUT_IGNORE_DEVICE}="1"', line)
        self.assertTrue(any('054C:0CE6' in line for line in libinput_lines))
        self.assertTrue(any('054C:0DF2' in line for line in libinput_lines))
        # hidraw/js access is not affected by the ignore property.
        for line in rule.splitlines():
            if 'LIBINPUT_IGNORE_DEVICE' in line:
                self.assertNotIn('hidraw', line)
        # Bluetooth 0005: nodes are OWNER-only 0600, never uaccess; USB/virtual
        # 0003: nodes use uaccess and are kept separate.
        uaccess_lines = [line for line in rule.splitlines()
                         if 'TAG+="uaccess"' in line]
        self.assertEqual(len(uaccess_lines), 4)
        for line in uaccess_lines:
            self.assertIn('0003:054C:', line)
            self.assertNotIn('0005:', line)
        owner_lines = [line for line in rule.splitlines()
                       if 'OWNER="@TARGET_USER@"' in line]
        self.assertEqual(len(owner_lines), 4)
        for line in owner_lines:
            self.assertIn('0005:054C:', line)
            self.assertIn('MODE="0600"', line)
            self.assertNotIn('uaccess', line)


class DesktopIntegrationTests(AppImageTestCase):
    def test_exec_quoting_handles_special_characters(self):
        path = '/tmp/a b/$x`y"z%w\\v.AppImage'
        quoted = appimage.desktop_exec_quote(path)
        # Freedesktop: Exec quoting then desktop string escaping.
        # literal \ -> \\\" in Exec layer -> \\\\\\\\ in file
        # (assert via parsing the generated Exec line instead of a brittle
        # full literal).
        self.assertTrue(quoted.startswith('"'))
        self.assertTrue(quoted.endswith('"'))
        body = quoted[1:-1]
        # No raw % (field code) and no raw unescaped newline.
        self.assertNotIn('\n', body)
        # Every % is doubled.
        self.assertEqual(body.count('%'), 2)
        # Compare to the spec two-layer transformation independently.
        exec_layer = []
        for ch in path:
            if ch in ('\\', '"', '`', '$'):
                exec_layer.append('\\' + ch)
            elif ch == '%':
                exec_layer.append('%%')
            else:
                exec_layer.append(ch)
        expected = ('"' + ''.join(exec_layer).replace('\\', '\\\\') + '"')
        self.assertEqual(quoted, expected)

    def test_integrate_desktop_quotes_absolute_appimage_and_preserves_fields(self):
        self._make_appdir()
        appimage_path = str(self.root / 'dir with space' /
                            'DualSense $x`y"z%w\\q.AppImage')
        self.env['APPIMAGE'] = appimage_path
        with mock.patch.object(appimage.subprocess, 'run') as run:
            # Fake cache tools exist so the refresh commands are exercised.
            bin_dir = self.root / 'bin'
            bin_dir.mkdir()
            for tool in ('update-desktop-database', 'gtk-update-icon-cache'):
                tool_path = bin_dir / tool
                tool_path.write_text('#!/bin/sh\nexit 0\n')
                tool_path.chmod(0o755)
            self.env['PATH'] = str(bin_dir)
            with mock.patch.object(
                    appimage, '_which',
                    side_effect=lambda name, path=None: str(bin_dir / name)), \
                    mock.patch.dict(os.environ, self.env, clear=True):
                changed = appimage.integrate_desktop()
            self.assertTrue(changed)
            self.assertEqual(run.call_count, 2)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertTrue(commands[0][0].endswith('update-desktop-database'))
            self.assertIn(str(self.data_home / 'applications'),
                          commands[0])
            self.assertTrue(commands[1][0].endswith('gtk-update-icon-cache'))
            self.assertIn('-t', commands[1])
            for call in run.call_args_list:
                env = call.kwargs['env']
                self.assertNotIn('LD_LIBRARY_PATH', env)
        desktop = self.data_home / 'applications' / 'dev.hpsy.DualSense.desktop'
        self.assertTrue(desktop.is_file())
        mode = stat.S_IMODE(desktop.stat().st_mode)
        self.assertEqual(mode, 0o644)
        text = desktop.read_text()
        exec_lines = [line for line in text.splitlines()
                      if line.startswith('Exec=')]
        self.assertEqual(len(exec_lines), 1)
        expected_exec = 'Exec=' + appimage.desktop_exec_quote(
            os.path.abspath(appimage_path))
        self.assertEqual(exec_lines[0], expected_exec)
        self.assertIn('Name=DualSense Linux\n', text)
        self.assertIn('Icon=dev.hpsy.DualSense\n', text)
        self.assertIn('Categories=Settings;HardwareSettings;\n', text)
        self.assertNotIn('Exec=ds5ui', text)
        # Other template fields/lines preserved exactly.
        self.assertEqual(len(text.splitlines()), len(DESKTOP_TEMPLATE.splitlines()))
        # Icons copied.
        icons_root = self.data_home / 'icons' / 'hicolor'
        self.assertEqual(
            (icons_root / '256x256/apps/dev.hpsy.DualSense.png').read_bytes(),
            b'PNG-256')
        self.assertEqual(
            (icons_root / 'scalable/apps/dev.hpsy.DualSense.svg').read_text(),
            '<svg/>')

    def test_integrate_desktop_relative_appimage_becomes_absolute(self):
        self._make_appdir()
        self.env['APPIMAGE'] = 'relative.AppImage'
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        with mock.patch.dict(os.environ, self.env, clear=True):
            appimage.integrate_desktop()
        desktop = self.data_home / 'applications' / 'dev.hpsy.DualSense.desktop'
        line = [l for l in desktop.read_text().splitlines()
                if l.startswith('Exec=')][0]
        self.assertEqual(
            line,
            'Exec=' + appimage.desktop_exec_quote(
                str(self.root / 'relative.AppImage')))

    def test_integration_is_idempotent_and_updates_changed_content_only(self):
        self._make_appdir()
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertTrue(appimage.integrate_desktop())
        desktop = self.data_home / 'applications' / 'dev.hpsy.DualSense.desktop'
        icon = self.data_home / 'icons/hicolor/256x256/apps/dev.hpsy.DualSense.png'
        desktop_mtime = desktop.stat().st_mtime_ns
        icon_mtime = icon.stat().st_mtime_ns
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertTrue(appimage.integrate_desktop())
        self.assertEqual(desktop.stat().st_mtime_ns, desktop_mtime)
        self.assertEqual(icon.stat().st_mtime_ns, icon_mtime)
        # Change one icon: only that file is rewritten.
        self._write('AppDir/usr/share/icons/hicolor/256x256/apps/'
                    'dev.hpsy.DualSense.png', b'PNG-NEW')
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertTrue(appimage.integrate_desktop())
        self.assertEqual(icon.read_bytes(), b'PNG-NEW')
        self.assertNotEqual(icon.stat().st_mtime_ns, icon_mtime)
        self.assertEqual(desktop.stat().st_mtime_ns, desktop_mtime)
        other_icon = (self.data_home / 'icons/hicolor/scalable/apps/'
                      'dev.hpsy.DualSense.svg')
        self.assertEqual(other_icon.read_text(), '<svg/>')

    def test_integrate_accepts_usr_share_applications_template(self):
        self.appdir.mkdir(parents=True)
        self._write('AppDir/usr/share/applications/dev.hpsy.DualSense.desktop',
                    DESKTOP_TEMPLATE)
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertTrue(appimage.integrate_desktop())
        desktop = self.data_home / 'applications' / 'dev.hpsy.DualSense.desktop'
        self.assertIn('Exec="', desktop.read_text())

    def test_missing_template_raises_file_not_found(self):
        self._make_appdir(desktop=False)
        with mock.patch.dict(os.environ, self.env, clear=True):
            with self.assertRaises(FileNotFoundError):
                appimage.integrate_desktop()

    def test_desktop_rewrite_adds_exec_when_missing_and_deduplicates(self):
        rewritten = appimage._rewrite_desktop_exec(
            '[Desktop Entry]\nName=X\n', '" /x "')
        self.assertIn('Exec=" /x "\n', rewritten)
        rewritten = appimage._rewrite_desktop_exec(
            '[Desktop Entry]\nExec=one\nName=X\nExec=two\n', '"x"')
        self.assertEqual(rewritten, '[Desktop Entry]\nExec="x"\nName=X\n')

    def test_refresh_desktop_caches_uses_fixed_safe_path(self):
        fakebin = self.root / 'fakebin'
        fakebin.mkdir()
        for tool in ('update-desktop-database', 'gtk-update-icon-cache'):
            path = fakebin / tool
            path.write_text('#!/bin/sh\nexit 0\n')
            path.chmod(0o755)
        env = dict(self.env)
        env['PATH'] = str(fakebin)
        calls = []

        def fake_which(name, path=None):
            calls.append((name, path))
            return None

        with mock.patch.object(appimage.shutil, 'which',
                               side_effect=fake_which):
            appimage._refresh_desktop_caches('/apps', '/icons', env)
        self.assertEqual(
            calls,
            [('update-desktop-database', appimage.SAFE_PATH),
             ('gtk-update-icon-cache', appimage.SAFE_PATH)])
        self.assertTrue(all(path == appimage.SAFE_PATH
                            for _name, path in calls))

    def test_shell_desktop_escape_matches_python(self):
        samples = [
            '/home/u/plain/dualsense-linux',
            '/tmp/a b/$x`y"z%w\\v.AppImage',
            '/home/o\'brien/"q"\\$`%`/bin',
        ]
        for rel in ('tools/install.sh', 'tools/install-source.sh'):
            text = (ROOT / rel).read_text(encoding='utf-8')
            start = text.index('desktop_escape() {')
            end = text.index('\n}', start) + 2
            func = text[start:end]
            self.assertIn('-e \'s/\\\\/\\\\\\\\/g\'', func)
            for sample in samples:
                proc = subprocess.run(
                    ['/bin/sh', '-c', func + '\ndesktop_escape "$1"',
                     'sh', sample],
                    capture_output=True, text=True, check=True)
                self.assertEqual(
                    proc.stdout,
                    appimage.desktop_exec_quote(sample)[1:-1],
                    f'{rel}: {sample!r}')


class PermissionSetupTests(AppImageTestCase):
    def test_permission_setup_needed_paths_and_vhci_permissions(self):
        rule = self.root / 'rule'
        helper = self.root / 'helper'
        self.assertTrue(appimage.permission_setup_needed(
            rule, helper, vhci_attrs=[]))
        rule.write_text('')
        self.assertTrue(appimage.permission_setup_needed(
            rule, helper, vhci_attrs=[]))
        helper.write_text('')
        # Old/empty rule content is outdated and needs setup_root rerun.
        self.assertTrue(appimage.permission_setup_needed(
            rule, helper, vhci_attrs=[]))
        rule.write_text(appimage.UDEV_RULE_VERSION_MARKER + '\n')
        self.assertFalse(appimage.permission_setup_needed(
            rule, helper, vhci_attrs=[]))
        attr = self.root / 'attach'
        attr.write_text('')
        self.assertFalse(appimage.permission_setup_needed(
            rule, helper, vhci_attrs=[attr]))
        with mock.patch.object(appimage.os, 'access', return_value=False):
            self.assertTrue(appimage.permission_setup_needed(
                rule, helper, vhci_attrs=[attr]))

    def test_old_rule_content_and_unchanged_rule_marker_detection(self):
        old = self.root / 'old.rules'
        new = self.root / 'new.rules'
        v2 = self.root / 'v2.rules'
        v3 = self.root / 'v3.rules'
        prefix = self.root / 'prefix.rules'
        prop = self.root / 'prop.rules'
        old.write_text('# old vhci rules only\n')
        new.write_text(appimage.UDEV_RULE_VERSION_MARKER + '\n')
        v2.write_text('# dualsense-linux-perms-rule-version=2\n'
                      'LIBINPUT_IGNORE_DEVICE\n')
        v3.write_text('# dualsense-linux-perms-rule-version=3\n')
        prefix.write_text('# dualsense-linux-perms-rule-version=30\n')
        prop.write_text('SUBSYSTEM=="input", ENV{LIBINPUT_IGNORE_DEVICE}="1"\n')
        self.assertFalse(appimage.udev_rule_is_current(old))
        self.assertTrue(appimage.udev_rule_is_current(new))
        self.assertFalse(appimage.udev_rule_is_current(v2))
        self.assertFalse(appimage.udev_rule_is_current(v3))
        self.assertFalse(appimage.udev_rule_is_current(prefix))
        self.assertFalse(appimage.udev_rule_is_current(prop))
        self.assertFalse(appimage.udev_rule_is_current(self.root / 'missing'))

    def test_stale_prompt_marker_reprompts_after_rule_update(self):
        marker = Path(appimage.prompt_marker_path(
            env={'XDG_CONFIG_HOME': str(self.config_home)}))
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('prompted v2\n')
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(appimage, 'permission_setup_needed',
                                  return_value=True):
            self.assertTrue(appimage.should_prompt_setup())
            self.assertTrue(appimage.mark_prompted())
            self.assertFalse(appimage.should_prompt_setup())
            self.assertEqual(marker.read_text(), 'prompted v4\n')

    def test_permission_setup_uses_module_paths_by_default(self):
        rule = self.root / 'rule2'
        helper = self.root / 'helper2'
        with mock.patch.object(appimage, 'UDEV_RULE_PATH', str(rule)), \
                mock.patch.object(appimage, 'PERMS_HELPER_PATH', str(helper)):
            self.assertTrue(appimage.permission_setup_needed(vhci_attrs=[]))
            rule.write_text(appimage.UDEV_RULE_VERSION_MARKER + '\n')
            helper.write_text('')
            self.assertFalse(appimage.permission_setup_needed(vhci_attrs=[]))

    def test_prompt_marker_path_and_one_time_logic(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            marker = appimage.prompt_marker_path()
            self.assertEqual(
                marker,
                str(self.config_home / 'dualsense-linux' /
                    '.appimage-system-setup-prompted'))
            self.assertEqual(
                appimage.prompt_marker_path(
                    env={'HOME': str(self.home)}),
                str(self.home / '.config' / 'dualsense-linux' /
                    '.appimage-system-setup-prompted'))
            with mock.patch.object(appimage, 'permission_setup_needed',
                                   return_value=True):
                self.assertTrue(appimage.should_prompt_setup())
                self.assertTrue(appimage.mark_prompted())
                self.assertTrue(Path(marker).is_file())
                self.assertFalse(appimage.should_prompt_setup())
                # Idempotent.
                self.assertTrue(appimage.mark_prompted())
                self.assertTrue(Path(marker).is_file())
            with mock.patch.object(appimage, 'permission_setup_needed',
                                   return_value=False):
                self.assertFalse(appimage.should_prompt_setup())

    def test_should_prompt_false_when_permission_already_configured(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            with mock.patch.object(appimage, 'permission_setup_needed',
                                   return_value=False):
                self.assertFalse(appimage.should_prompt_setup())
                self.assertFalse(Path(appimage.prompt_marker_path()).exists())

    def test_data_and_config_home_reject_unsafe_paths(self):
        bad_paths = [
            'relative/path',
            '/tmp/../etc',
            '/tmp/bad\nname',
            '/tmp/bad\rname',
            '/tmp/bad\x01name',
            '/tmp/bad\x7fname',
        ]
        for bad in bad_paths:
            with self.subTest(bad=bad):
                env = {
                    'HOME': str(self.home),
                    'XDG_DATA_HOME': bad,
                    'XDG_CONFIG_HOME': bad,
                }
                self.assertEqual(
                    appimage._data_home(env),
                    str(self.home / '.local' / 'share'))
                self.assertEqual(
                    appimage._config_home(env),
                    str(self.home / '.config'))
        with mock.patch.object(appimage, '_default_home',
                               return_value='/safe/default/home'):
            env = {
                'HOME': 'relative/home',
                'XDG_DATA_HOME': 'data',
                'XDG_CONFIG_HOME': '/tmp/../config',
            }
            self.assertEqual(
                appimage._data_home(env),
                '/safe/default/home/.local/share')
            self.assertEqual(
                appimage._config_home(env),
                '/safe/default/home/.config')
            self.assertEqual(
                appimage.prompt_marker_path(env),
                '/safe/default/home/.config/dualsense-linux/'
                '.appimage-system-setup-prompted')
        self.assertTrue(os.path.isabs(appimage._default_home()))

    def test_integrate_desktop_rejects_unsafe_xdg_home(self):
        self._make_appdir()
        fallback = self.root / 'fallback-home'
        fallback.mkdir()
        env = dict(self.env)
        env.update({
            'HOME': 'relative/home',
            'XDG_DATA_HOME': '../evil-data',
            'XDG_CONFIG_HOME': '../evil-config',
        })
        with mock.patch.object(appimage, '_default_home',
                               return_value=str(fallback)), \
                mock.patch.object(appimage, '_refresh_desktop_caches'):
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertTrue(appimage.integrate_desktop())
        self.assertTrue(
            (fallback / '.local' / 'share' / 'applications' /
             'dev.hpsy.DualSense.desktop').is_file())
        self.assertTrue(
            (fallback / '.local' / 'share' / 'icons').is_dir())


class PrivilegeCommandTests(AppImageTestCase):
    def test_privilege_command_uses_fixed_safe_path(self):
        fakebin = self.root / 'fakebin'
        fakebin.mkdir()
        fake = fakebin / 'pkexec'
        fake.write_text('#!/bin/sh\nexit 0\n')
        fake.chmod(0o755)
        calls = []

        def fake_which(name, path=None):
            calls.append((name, path))
            if path == str(fakebin):
                return str(fake)
            return None

        with mock.patch.object(appimage.shutil, 'which',
                               side_effect=fake_which):
            command, tool = appimage._privilege_command()
        self.assertIsNone(command)
        self.assertIsNone(tool)
        self.assertEqual(
            calls,
            [('pkexec', appimage.SAFE_PATH), ('sudo', appimage.SAFE_PATH)])
        self.assertTrue(all(path == appimage.SAFE_PATH
                            for _name, path in calls))

    def test_privilege_command_rejects_fake_tools_and_falls_back(self):
        fake_pkexec = self.root / 'pkexec'
        fake_sudo = self.root / 'sudo'
        for path in (fake_pkexec, fake_sudo):
            path.write_text('#!/bin/sh\nexit 0\n')
            path.chmod(0o755)

        def fake_which(name, path=None):
            if path != appimage.SAFE_PATH:
                return None
            if name == 'pkexec':
                return str(fake_pkexec)
            if name == 'sudo':
                return str(fake_sudo)
            return None

        # Both fake tools are owned by the current user, not root.
        with mock.patch.object(appimage, '_which',
                               side_effect=fake_which):
            self.assertEqual(appimage._privilege_command(), (None, None))

        # Invalid pkexec falls back to a valid sudo.
        def validate(path):
            return path if path == str(fake_sudo) else None

        with mock.patch.object(appimage, '_which',
                               side_effect=fake_which), \
                mock.patch.object(appimage, '_validate_privilege_tool',
                                  side_effect=validate):
            command, tool = appimage._privilege_command(['--uninstall'])
        self.assertEqual(
            command,
            [str(fake_sudo), '/bin/sh', '-s', '--', '--uninstall'])
        self.assertEqual(tool, str(fake_sudo))

    def test_validate_privilege_tool_checks_type_owner_and_mode(self):
        fake = self.root / 'pkexec'
        fake.write_text('#!/bin/sh\nexit 0\n')
        fake.chmod(0o755)

        def check(st_mode, st_uid, path=None, access=True):
            target = str(fake) if path is None else path
            st = SimpleNamespace(st_mode=st_mode, st_uid=st_uid)
            with mock.patch.object(appimage.os.path, 'realpath',
                                   return_value=target), \
                    mock.patch.object(appimage.os, 'lstat', return_value=st), \
                    mock.patch.object(appimage.os, 'access',
                                      return_value=access):
                return appimage._validate_privilege_tool(target)

        self.assertEqual(
            check(stat.S_IFREG | 0o755, 0), str(fake))
        self.assertIsNone(check(stat.S_IFREG | 0o775, 0))
        self.assertIsNone(check(stat.S_IFREG | 0o757, 0))
        self.assertIsNone(check(stat.S_IFREG | 0o755, 1000))
        self.assertIsNone(check(stat.S_IFDIR | 0o755, 0))
        self.assertIsNone(check(stat.S_IFLNK | 0o777, 0))
        self.assertIsNone(check(stat.S_IFREG | 0o755, 0, access=False))
        self.assertIsNone(appimage._validate_privilege_tool('relative/pkexec'))
        self.assertIsNone(appimage._validate_privilege_tool(''))


class SetupRootTests(AppImageTestCase):
    def _make_script(self, content=b'#!/bin/sh\necho ok\n', mode=0o644):
        script = (self.appdir / 'usr/share/dualsense-linux/tools/'
                  'setup_root.sh')
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_bytes(content)
        script.chmod(mode)
        return script

    def test_missing_script_fails(self):
        self.appdir.mkdir(parents=True)
        with mock.patch.dict(os.environ, self.env, clear=True):
            ok, message = appimage.run_setup_root()
        self.assertFalse(ok)
        self.assertIn('setup_root.sh', message)

    def test_rejects_non_regular_group_world_writable_and_empty_scripts(self):
        script = self._make_script(mode=0o664)
        with mock.patch.dict(os.environ, self.env, clear=True):
            ok, message = appimage.run_setup_root()
        self.assertFalse(ok)
        self.assertIn('组/其他用户可写', message)
        script.chmod(0o666)
        with mock.patch.dict(os.environ, self.env, clear=True):
            ok, message = appimage.run_setup_root()
        self.assertFalse(ok)
        self.assertIn('组/其他用户可写', message)
        script.chmod(0o644)
        script.write_bytes(b'   \n')
        with mock.patch.dict(os.environ, self.env, clear=True):
            ok, message = appimage.run_setup_root()
        self.assertFalse(ok)
        self.assertIn('为空', message)
        script.write_bytes(b'#!/bin/sh\n')
        link = self.root / 'link.sh'
        link.symlink_to(script)
        with mock.patch.dict(os.environ, self.env, clear=True):
            ok, message = appimage.run_setup_root(script_path=str(link))
        self.assertFalse(ok)
        self.assertIn('不是普通文件', message)
        # Directory path is not a regular file either.
        directory = self.root / 'dir-script'
        directory.mkdir()
        with mock.patch.dict(os.environ, self.env, clear=True):
            ok, message = appimage.run_setup_root(script_path=str(directory))
        self.assertFalse(ok)
        self.assertIn('不是普通文件', message)

    def test_read_valid_setup_script_owner_and_parent_checks(self):
        script = self._make_script()
        real_lstat = os.lstat

        # Untrusted owner (neither root nor current euid) is rejected.
        fake_owner_stat = SimpleNamespace(
            st_mode=stat.S_IFREG | 0o644, st_uid=44444, st_gid=44444)

        def fake_lstat(path):
            if os.fspath(path) == str(script):
                return fake_owner_stat
            return real_lstat(path)

        with mock.patch.object(appimage.os, 'lstat', side_effect=fake_lstat):
            content, error = appimage._read_valid_setup_script(str(script))
        self.assertIsNone(content)
        self.assertIn('所有者', error)

        # Root-owned AppDir/AppImage files remain accepted (owner 0).
        root_owned_stat = SimpleNamespace(
            st_mode=stat.S_IFREG | 0o644, st_uid=0, st_gid=0)

        def fake_root_lstat(path):
            if os.fspath(path) == str(script):
                return root_owned_stat
            return real_lstat(path)

        with mock.patch.object(appimage.os, 'lstat',
                               side_effect=fake_root_lstat):
            content, error = appimage._read_valid_setup_script(str(script))
        self.assertIsNone(error)
        self.assertEqual(content, b'#!/bin/sh\necho ok\n')

        # Symlinked parent directory is rejected.
        real_dir = self.root / 'real-dir'
        real_dir.mkdir()
        real_script = real_dir / 'setup_root.sh'
        real_script.write_text('#!/bin/sh\necho ok\n')
        real_script.chmod(0o644)
        link_dir = self.root / 'link-dir'
        link_dir.symlink_to(real_dir, target_is_directory=True)
        content, error = appimage._read_valid_setup_script(
            str(link_dir / 'setup_root.sh'))
        self.assertIsNone(content)
        self.assertIn('目录不受信任', error)

        # Non-sticky group/other-writable parent directory is rejected.
        shared = self.root / 'shared-dir'
        shared.mkdir()
        shared.chmod(0o777)
        shared_script = shared / 'setup_root.sh'
        shared_script.write_text('#!/bin/sh\necho ok\n')
        shared_script.chmod(0o644)
        try:
            content, error = appimage._read_valid_setup_script(
                str(shared_script))
        finally:
            shared.chmod(0o755)
        self.assertIsNone(content)
        self.assertIn('共享可写', error)

        # Sticky shared directory (e.g. /tmp or an AppImage mount parent)
        # is allowed.
        sticky = self.root / 'sticky-dir'
        sticky.mkdir()
        sticky.chmod(0o1777)
        sticky_script = sticky / 'setup_root.sh'
        sticky_script.write_text('#!/bin/sh\necho ok\n')
        sticky_script.chmod(0o644)
        try:
            content, error = appimage._read_valid_setup_script(
                str(sticky_script))
        finally:
            sticky.chmod(0o755)
        self.assertIsNone(error)
        self.assertEqual(content, b'#!/bin/sh\necho ok\n')

        # Relative paths and '..' components are rejected.
        content, error = appimage._read_valid_setup_script('setup_root.sh')
        self.assertIsNone(content)
        self.assertIn('绝对路径', error)
        content, error = appimage._read_valid_setup_script(
            str(self.root / 'a' / '..' / 'setup_root.sh'))
        self.assertIsNone(content)
        self.assertIn('..', error)

    def test_run_setup_root_pkexec_content_pipe_and_clean_env(self):
        script = self._make_script()
        env = dict(self.env)
        env.update({
            'LD_LIBRARY_PATH': '/bad/lib',
            'LD_PRELOAD': '/bad/preload.so',
            'PYTHONPATH': '/bad/python',
            'PYTHONHOME': '/bad/home',
            'GCONV_PATH': '/bad/gconv',
            'LOCPATH': '/bad/loc',
            'DISPLAY': ':42',
            'SUDO_USER': 'spoofed',
            'PKEXEC_UID': '0',
        })
        proc = SimpleNamespace(returncode=0, stdout=b'', stderr=b'')
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(appimage, '_which',
                                   side_effect=lambda name, path=None:
                                   '/usr/bin/pkexec' if name == 'pkexec'
                                   else None), \
                    mock.patch.object(appimage, '_validate_privilege_tool',
                                      side_effect=lambda path: path), \
                    mock.patch.object(appimage.subprocess, 'run',
                                      return_value=proc) as run:
                ok, message = appimage.run_setup_root()
        self.assertTrue(ok)
        self.assertIn('完成', message)
        args = run.call_args[0][0]
        self.assertEqual(args, ['/usr/bin/pkexec', '/bin/sh', '-s', '--'])
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs['input'], script.read_bytes())
        child_env = kwargs['env']
        for key in ('LD_LIBRARY_PATH', 'LD_PRELOAD', 'PYTHONPATH',
                    'PYTHONHOME', 'GCONV_PATH', 'LOCPATH', 'SUDO_USER',
                    'PKEXEC_UID', 'SHELLOPTS', 'BASHOPTS', 'SUDO_ASKPASS'):
            self.assertNotIn(key, child_env)
        self.assertEqual(
            child_env['PATH'],
            '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin')
        self.assertEqual(child_env['DISPLAY'], ':42')
        self.assertEqual(child_env['HOME'], str(self.home))

    def test_run_setup_root_falls_back_to_sudo_and_extra_args(self):
        self._make_script()
        proc = SimpleNamespace(returncode=0, stdout='', stderr='')
        with mock.patch.dict(os.environ, self.env, clear=True):
            with mock.patch.object(appimage, '_which',
                                   side_effect=lambda name, path=None:
                                   '/usr/bin/sudo' if name == 'sudo' else None), \
                    mock.patch.object(appimage, '_validate_privilege_tool',
                                      side_effect=lambda path: path), \
                    mock.patch.object(appimage.subprocess, 'run',
                                      return_value=proc) as run:
                ok, message = appimage.run_setup_root(['--uninstall'])
        self.assertTrue(ok)
        self.assertIn('完成', message)
        self.assertEqual(
            run.call_args[0][0],
            ['/usr/bin/sudo', '/bin/sh', '-s', '--', '--uninstall'])

    def test_run_uninstall_system_uses_uninstall_arg(self):
        self._make_script()
        proc = SimpleNamespace(returncode=0, stdout='', stderr='')
        with mock.patch.dict(os.environ, self.env, clear=True):
            with mock.patch.object(appimage, '_which',
                                   side_effect=lambda name, path=None:
                                   '/usr/bin/pkexec' if name == 'pkexec'
                                   else None), \
                    mock.patch.object(appimage, '_validate_privilege_tool',
                                      side_effect=lambda path: path), \
                    mock.patch.object(appimage.subprocess, 'run',
                                      return_value=proc) as run:
                ok, message = appimage.run_uninstall_system()
        self.assertTrue(ok)
        self.assertEqual(
            run.call_args[0][0],
            ['/usr/bin/pkexec', '/bin/sh', '-s', '--', '--uninstall'])

    def test_missing_privilege_tool_and_failure_exit(self):
        self._make_script()
        with mock.patch.dict(os.environ, self.env, clear=True):
            with mock.patch.object(appimage, '_which', return_value=None):
                ok, message = appimage.run_setup_root()
        self.assertFalse(ok)
        self.assertIn('pkexec', message)
        self.assertIn('sudo', message)
        proc = SimpleNamespace(returncode=1, stdout='oops-out',
                               stderr='oops-err')
        with mock.patch.dict(os.environ, self.env, clear=True):
            with mock.patch.object(appimage, '_which',
                                   side_effect=lambda name, path=None:
                                   '/usr/bin/pkexec' if name == 'pkexec'
                                   else None), \
                    mock.patch.object(appimage, '_validate_privilege_tool',
                                      side_effect=lambda path: path), \
                    mock.patch.object(appimage.subprocess, 'run',
                                      return_value=proc):
                ok, message = appimage.run_setup_root()
        self.assertFalse(ok)
        self.assertIn('退出码 1', message)
        self.assertIn('oops-err', message)

    def test_source_mode_falls_back_to_repo_setup_script(self):
        env = dict(self.env)
        env.pop('APPDIR', None)
        env.pop('APPIMAGE', None)
        script = ROOT / 'tools' / 'setup_root.sh'
        self.assertTrue(script.is_file())
        proc = SimpleNamespace(returncode=0, stdout='', stderr='')
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(appimage, '_which',
                                   side_effect=lambda name, path=None:
                                   '/usr/bin/pkexec' if name == 'pkexec'
                                   else None), \
                    mock.patch.object(appimage, '_validate_privilege_tool',
                                      side_effect=lambda path: path), \
                    mock.patch.object(appimage.subprocess, 'run',
                                      return_value=proc) as run:
                ok, _message = appimage.run_setup_root()
        self.assertTrue(ok)
        self.assertEqual(run.call_args.kwargs['input'], script.read_bytes())

    def test_cli_dispatch_and_exit_codes(self):
        with mock.patch.object(appimage, 'run_setup_root',
                               return_value=(True, '配置完成')) as setup:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = appimage.main(['--setup-root'])
            self.assertEqual(rc, 0)
            self.assertIn('配置完成', buf.getvalue())
            setup.assert_called_once_with()
        with mock.patch.object(appimage, 'run_setup_root',
                               return_value=(False, '失败')):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = appimage.main(['--setup-root'])
            self.assertEqual(rc, 1)
            self.assertIn('失败', buf.getvalue())
        with mock.patch.object(appimage, 'run_uninstall_system',
                               return_value=(True, '已移除')) as uninstall:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = appimage.main(['--uninstall-system'])
            self.assertEqual(rc, 0)
            uninstall.assert_called_once_with()
        # --integrate-desktop is optional and reports no-op outside AppImage.
        with mock.patch.dict(os.environ, {}, clear=True):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = appimage.main(['--integrate-desktop'])
            self.assertEqual(rc, 0)
            self.assertIn('不是 AppImage', buf.getvalue())


if __name__ == '__main__':
    unittest.main()
