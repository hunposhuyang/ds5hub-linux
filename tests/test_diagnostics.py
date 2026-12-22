"""Tests for configuration diagnostics and config reset."""
from __future__ import annotations

import contextlib
import os
import pwd
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import appimage, diagnostics, envcheck  # noqa: E402
from ds5.config import Config, DEFAULTS  # noqa: E402


def _current_user():
    return pwd.getpwuid(os.getuid()).pw_name


def _write(path, text):
    Path(path).write_text(text, encoding='utf-8')


def _report_item(item_id, name, status, required=True, group='libraries'):
    return {
        'id': item_id,
        'name': name,
        'status': status,
        'required': required,
        'group': group,
        'detail': 'test detail',
        'bundled': False,
    }


def _driver_items(**overrides):
    items = []
    for item_id in diagnostics.DRIVER_MODULE_IDS:
        label = diagnostics.DRIVER_MODULE_LABELS[item_id]
        items.append(_report_item(
            item_id, label, overrides.get(item_id, envcheck.OK),
            group='kernel'))
    return items


class PermissionStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.rule = root / 'rule'
        self.perms = root / 'perms.sh'
        self.hid = root / 'hid-driver'
        self.sudoers = root / 'sudoers'
        self.attrs = root / 'attach'
        self.state = root / 'permissions-state'
        _write(self.rule, envcheck.UDEV_RULE_VERSION_MARKER + '\n')
        _write(self.perms, '#!/bin/sh\n')
        _write(self.hid, '#!/bin/sh\n')
        _write(
            self.sudoers,
            f'{_current_user()} ALL=(root) NOPASSWD: '
            f'{diagnostics.HID_DRIVER_HELPER_PATH} *\n')
        _write(self.attrs, '')

    def status(self, **overrides):
        kwargs = {
            'rule_path': str(self.rule),
            'perms_helper_path': str(self.perms),
            'hid_driver_helper_path': str(self.hid),
            'sudoers_path': str(self.sudoers),
            'vhci_attrs': [str(self.attrs)],
            'state_path': str(self.state),
            'sudoers_runtime_checker': lambda _helper: False,
        }
        kwargs.update(overrides)
        return diagnostics.permission_status(**kwargs)

    def test_complete_setup_is_ok(self):
        with mock.patch.object(diagnostics.os, 'access', return_value=True):
            result = self.status()
        self.assertTrue(result['ok'])
        self.assertEqual(result['missing'], [])
        self.assertEqual(result['outdated'], [])

    def test_missing_components_are_reported(self):
        for path in (self.perms, self.hid, self.sudoers):
            path.unlink()
        with mock.patch.object(diagnostics.os, 'access', return_value=True):
            result = self.status()
        self.assertFalse(result['ok'])
        self.assertEqual(
            result['missing'], ['权限 helper', '驱动 helper', 'sudoers'])
        self.assertEqual(result['outdated'], [])

    def test_outdated_rule_and_sudoers_are_reported(self):
        _write(self.rule, '# dualsense-linux-perms-rule-version=3\n')
        _write(self.sudoers, 'user ALL=(root) /bin/true\n')
        with mock.patch.object(diagnostics.os, 'access', return_value=True):
            result = self.status()
        self.assertFalse(result['ok'])
        self.assertEqual(result['missing'], [])
        self.assertEqual(result['outdated'], ['udev 规则', 'sudoers'])

    def test_vhci_attributes_must_be_writable(self):
        with mock.patch.object(diagnostics.os, 'access', return_value=False):
            result = self.status()
        self.assertFalse(result['ok'])
        self.assertEqual(result['missing'], ['vhci 权限'])

    def test_missing_vhci_attributes_are_ignored(self):
        absent = str(Path(self.tmp.name) / 'absent')
        with mock.patch.object(diagnostics.os, 'access', return_value=False):
            result = self.status(vhci_attrs=[absent])
        self.assertTrue(result['ok'])

    def _state_text(self, *, format_version=None, rule_version=None,
                    helper_path=None, sudoers_path=None):
        fmt = (appimage.PERMISSIONS_STATE_VERSION
               if format_version is None else format_version)
        udev_ver = (appimage.UDEV_RULE_VERSION
                    if rule_version is None else rule_version)
        return (
            f'FORMAT={fmt}\n'
            f'UDEV_RULE_VERSION={udev_ver}\n'
            f'UDEV_RULE={self.rule}\n'
            f'PERMS_HELPER={self.perms}\n'
            f'HID_DRIVER_HELPER={self.hid if helper_path is None else helper_path}\n'
            f'SUDOERS={self.sudoers if sudoers_path is None else sudoers_path}\n'
        )

    @contextlib.contextmanager
    def _root_state_stat(self, *, uid=0, mode=stat.S_IFREG | 0o644):
        real_lstat = os.lstat
        fake = mock.Mock(st_mode=mode, st_uid=uid, st_gid=0)

        def fake_lstat(path):
            if str(path) == str(self.state):
                return fake
            return real_lstat(path)

        with mock.patch.object(
                diagnostics.appimage.os, 'lstat', side_effect=fake_lstat), \
                mock.patch.object(
                    diagnostics.appimage.os, 'fstat', return_value=fake):
            yield

    def test_unreadable_sudoers_is_unverified_not_silently_ok(self):
        with mock.patch.object(
                diagnostics.os, 'stat', side_effect=PermissionError):
            state = diagnostics._sudoers_state(str(self.sudoers))
        self.assertEqual(state, 'unverified')
        with mock.patch('builtins.open', side_effect=PermissionError):
            state = diagnostics._sudoers_state(str(self.sudoers))
        self.assertEqual(state, 'unverified')
        with mock.patch.object(
                diagnostics, '_sudoers_state', return_value='unverified'), \
                mock.patch.object(diagnostics.os, 'access', return_value=True):
            result = self.status()
        # Without a valid root state marker, unreadable sudoers is NOT ok.
        self.assertFalse(result['ok'])
        self.assertEqual(result['unverified'], ['sudoers'])
        self.assertEqual(result.get('state_confirmed'), [])

        # A valid marker matching paths/format confirms the unreadable drop-in.
        self.state.write_text(self._state_text())
        with mock.patch.object(
                diagnostics, '_sudoers_state', return_value='unverified'), \
                mock.patch.object(diagnostics.os, 'access', return_value=True), \
                self._root_state_stat():
            result = self.status()
        self.assertTrue(result['ok'])
        self.assertEqual(result['unverified'], [])
        self.assertEqual(result.get('state_confirmed'), ['sudoers'])

        # Stale marker version/path or unsafe ownership falls back to not ok.
        bad_markers = (
            ('format', self._state_text(format_version=0), 0, None),
            ('rule_version', self._state_text(rule_version=3), 0, None),
            ('helper_path', self._state_text(helper_path='/tmp/evil'), 0,
             None),
            ('sudoers_path', self._state_text(sudoers_path='/tmp/evil'), 0,
             None),
            ('owner', self._state_text(), 1000, None),
            ('group_writable', self._state_text(), 0,
             stat.S_IFREG | 0o664),
        )
        for label, content, uid, mode in bad_markers:
            with self.subTest(case=label):
                self.state.write_text(content)
                mode_value = (stat.S_IFREG | 0o644
                              if mode is None else mode)
                with mock.patch.object(
                        diagnostics, '_sudoers_state',
                        return_value='unverified'), \
                        mock.patch.object(
                            diagnostics.os, 'access', return_value=True), \
                        self._root_state_stat(uid=uid, mode=mode_value):
                    result = self.status()
                self.assertFalse(result['ok'])
                self.assertEqual(result['unverified'], ['sudoers'])
                self.assertEqual(result.get('state_confirmed'), [])

    def test_unreadable_sudoers_confirmed_by_runtime_probe(self):
        with mock.patch.object(
                diagnostics, '_sudoers_state', return_value='unverified'), \
                mock.patch.object(diagnostics.os, 'access', return_value=True):
            result = self.status(
                sudoers_runtime_checker=lambda helper: helper == str(self.hid))
        self.assertTrue(result['ok'])
        self.assertEqual(result['unverified'], [])
        self.assertEqual(result['state_confirmed'], [])
        self.assertEqual(result['runtime_confirmed'], ['sudoers'])

        def broken(_helper):
            raise RuntimeError('probe failed')

        with mock.patch.object(
                diagnostics, '_sudoers_state', return_value='unverified'), \
                mock.patch.object(diagnostics.os, 'access', return_value=True):
            result = self.status(sudoers_runtime_checker=broken)
        self.assertFalse(result['ok'])
        self.assertEqual(result['unverified'], ['sudoers'])
        self.assertEqual(result['runtime_confirmed'], [])

    def test_sudoers_wrong_user_is_outdated(self):
        other = '_ds5_not_current_user_'
        _write(
            self.sudoers,
            f'{other} ALL=(root) NOPASSWD: '
            f'{diagnostics.HID_DRIVER_HELPER_PATH} *\n')
        with mock.patch.object(diagnostics.os, 'access', return_value=True):
            result = self.status()
        self.assertEqual(result['outdated'], ['sudoers'])

    def test_missing_sudoers_path_is_missing(self):
        with mock.patch.object(
                diagnostics.os, 'stat', side_effect=FileNotFoundError):
            state = diagnostics._sudoers_state(str(self.sudoers))
        self.assertEqual(state, 'missing')


class SudoersParsingTests(unittest.TestCase):
    HELPER = diagnostics.HID_DRIVER_HELPER_PATH

    def test_valid_direct_user_rule_and_no_arg_variants(self):
        user = _current_user()
        for command in (
                f'{self.HELPER} *',
                self.HELPER,
                f'{self.HELPER} ""',
        ):
            text = f'{user} ALL=(root) NOPASSWD: {command}\n'
            with self.subTest(command=command):
                self.assertTrue(diagnostics._sudoers_text_ok(text))

    def test_comments_do_not_grant(self):
        user = _current_user()
        text = f'# {user} ALL=(root) NOPASSWD: {self.HELPER} *\n'
        self.assertFalse(diagnostics._sudoers_text_ok(text))
        self.assertFalse(diagnostics._sudoers_text_ok(
            f'#\n{text}# trailing\n'))

    def test_helper_in_arguments_of_other_command_is_rejected(self):
        user = _current_user()
        for command in (
                f'/bin/true {self.HELPER} *',
                f'{self.HELPER}/extra *',
                '/usr/bin/other *',
        ):
            with self.subTest(command=command):
                self.assertFalse(diagnostics._sudoers_text_ok(
                    f'{user} ALL=(root) NOPASSWD: {command}\n'))

    def test_missing_nopasswd_or_wrong_runas_is_rejected(self):
        user = _current_user()
        self.assertFalse(diagnostics._sudoers_text_ok(
            f'{user} ALL=(root) {self.HELPER} *\n'))
        self.assertFalse(diagnostics._sudoers_text_ok(
            f'{user} ALL=(other) NOPASSWD: {self.HELPER} *\n'))

    def test_group_rules_require_current_user_membership(self):
        text = f'%wheel ALL=(root) NOPASSWD: {self.HELPER} *\n'
        with mock.patch.object(
                diagnostics.appimage, '_current_user', return_value='alice'), \
                mock.patch.object(
                    diagnostics.appimage, '_current_groups',
                    return_value={'wheel'}):
            self.assertTrue(diagnostics._sudoers_text_ok(text))
        with mock.patch.object(
                diagnostics.appimage, '_current_user', return_value='alice'), \
                mock.patch.object(
                    diagnostics.appimage, '_current_groups',
                    return_value=set()):
            self.assertFalse(diagnostics._sudoers_text_ok(text))

    def test_wrong_user_and_wrong_command_are_rejected(self):
        user = _current_user()
        self.assertFalse(diagnostics._sudoers_text_ok(
            f'other_{user} ALL=(root) NOPASSWD: {self.HELPER} *\n'))
        self.assertFalse(diagnostics._sudoers_text_ok(
            f'{user} ALL=(root) NOPASSWD: /bin/true\n'))

    @contextlib.contextmanager
    def _patched_host(self, short, fqdn=None):
        with mock.patch.object(
                appimage.socket, 'gethostname', return_value=short), \
                mock.patch.object(
                    appimage.platform, 'node', return_value=short), \
                mock.patch.object(
                    appimage.socket, 'getfqdn',
                    return_value=fqdn or short):
            yield

    def test_host_field_must_match_all_current_host_or_fqdn(self):
        user = _current_user()
        host = 'ds5-test-host'
        fqdn = 'ds5-test-host.example.org'
        with self._patched_host(host, fqdn):
            # Wrong host does not grant even for the right user/command.
            self.assertFalse(diagnostics._sudoers_text_ok(
                f'{user} otherhost.invalid=(root) NOPASSWD: '
                f'{self.HELPER} *\n'))
            # ALL matches.
            self.assertTrue(diagnostics._sudoers_text_ok(
                f'{user} ALL=(root) NOPASSWD: {self.HELPER} *\n'))
            # Current short hostname matches.
            self.assertTrue(diagnostics._sudoers_text_ok(
                f'{user} {host}=(root) NOPASSWD: {self.HELPER} *\n'))
            # Current FQDN matches.
            self.assertTrue(diagnostics._sudoers_text_ok(
                f'{user} {fqdn}=(root) NOPASSWD: {self.HELPER} *\n'))
            # Multi-host lists (comma and spaces) containing this host pass.
            for hosts in (
                    f'otherhost,{host}',
                    f'otherhost, {host}',
                    f'ALL, localhost',
                    f'otherhost {host}',
            ):
                with self.subTest(hosts=hosts):
                    self.assertTrue(diagnostics._sudoers_text_ok(
                        f'{user} {hosts}=(root) NOPASSWD: '
                        f'{self.HELPER} *\n'))
            self.assertFalse(diagnostics._sudoers_text_ok(
                f'{user} otherhost, thirdhost=(root) NOPASSWD: '
                f'{self.HELPER} *\n'))

    def test_host_matches_short_name_when_hostname_is_fqdn(self):
        user = _current_user()
        with self._patched_host('ds5host.example.org',
                                'ds5host.example.org'):
            self.assertTrue(diagnostics._sudoers_text_ok(
                f'{user} ds5host=(root) NOPASSWD: {self.HELPER} *\n'))
            self.assertFalse(diagnostics._sudoers_text_ok(
                f'{user} otherhost=(root) NOPASSWD: {self.HELPER} *\n'))

    def test_full_sudoers_grammar_comments_directives_multi_user_group(self):
        user = _current_user()
        host = 'ds5-test-host'
        with self._patched_host(host):
            # Comments and directives are ignored, but a valid rule works.
            text = (
                f'# {user} {host}=(root) NOPASSWD: {self.HELPER} *\n'
                'Defaults env_reset\n'
                'Defaults@somehost !requiretty\n'
                'User_Alias ADMINS = alice\n'
                f'otheruser, {user} {host}=(root) NOPASSWD: '
                f'{self.HELPER} *\n')
            self.assertTrue(diagnostics._sudoers_text_ok(text))
            self.assertFalse(diagnostics._sudoers_text_ok(
                f'# {user} {host}=(root) NOPASSWD: {self.HELPER} *\n'))
            self.assertFalse(diagnostics._sudoers_text_ok(
                f'Defaults {user} {host}=(root) NOPASSWD: '
                f'{self.HELPER} *\n'))
            # Space-separated multi-user list including current user.
            self.assertTrue(diagnostics._sudoers_text_ok(
                f'otheruser {user} {host}=(root) NOPASSWD: '
                f'{self.HELPER} *\n'))
            # Group rules support host validation too.
            text = f'%wheel {host}=(root) NOPASSWD: {self.HELPER} *\n'
            with mock.patch.object(
                    appimage, '_current_user', return_value='alice'), \
                    mock.patch.object(
                        appimage, '_current_groups',
                        return_value={'wheel'}):
                self.assertTrue(diagnostics._sudoers_text_ok(text))
                self.assertFalse(diagnostics._sudoers_text_ok(
                    f'%wheel otherhost=(root) NOPASSWD: '
                    f'{self.HELPER} *\n'))
            with mock.patch.object(
                    appimage, '_current_user', return_value='alice'), \
                    mock.patch.object(
                        appimage, '_current_groups', return_value=set()):
                self.assertFalse(diagnostics._sudoers_text_ok(text))

    def test_comments_with_commas_do_not_grant(self):
        user = _current_user()
        host = 'ds5-test-host'
        with self._patched_host(host):
            self.assertFalse(diagnostics._sudoers_text_ok(
                f'{user} {host}=(root) NOPASSWD: /bin/true '
                f'# comment, {self.HELPER} *\n'))
            self.assertFalse(diagnostics._sudoers_text_ok(
                f'{user} # comment {host}=(root) NOPASSWD: '
                f'{self.HELPER} *\n'))
            self.assertTrue(diagnostics._sudoers_text_ok(
                f'{user} {host}=(root) NOPASSWD: {self.HELPER} * '
                f'# trailing comment\n'))

    def test_multiple_colon_separated_command_specs(self):
        user = _current_user()
        host = 'ds5-test-host'
        with self._patched_host(host):
            self.assertTrue(diagnostics._sudoers_text_ok(
                f'{user} {host}=(root) NOPASSWD: /bin/true : '
                f'{self.HELPER} *\n'))
            self.assertTrue(diagnostics._sudoers_text_ok(
                f'{user} {host}=(root) PASSWD: /bin/true : '
                f'NOPASSWD: {self.HELPER} *\n'))
            self.assertTrue(diagnostics._sudoers_text_ok(
                f'{user} {host}=(root) NOPASSWD: {self.HELPER} * : '
                f'/bin/true\n'))
            self.assertFalse(diagnostics._sudoers_text_ok(
                f'{user} {host}=(root) NOPASSWD: /bin/true, '
                f'/bin/echo : PASSWD: {self.HELPER} *\n'))
            self.assertFalse(diagnostics._sudoers_text_ok(
                f'{user} {host}=(root) NOPASSWD: /bin/true : '
                f'(other) NOPASSWD: {self.HELPER} *\n'))


class DriverStatusTests(unittest.TestCase):
    def test_all_modules_and_modules_load_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            modules_load = Path(tmp) / 'modules-load.conf'
            _write(modules_load, 'vhci-hcd\nhid_playstation\nhid_generic\n')
            result = diagnostics.driver_status(
                _driver_items(), modules_load_path=str(modules_load))
        self.assertTrue(result['ok'])
        self.assertEqual(result['missing'], [])

    def test_missing_module_and_modules_load_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_load = str(Path(tmp) / 'missing.conf')
            result = diagnostics.driver_status(
                _driver_items(hid_playstation=envcheck.MISSING),
                modules_load_path=missing_load)
        self.assertFalse(result['ok'])
        self.assertEqual(
            result['missing'], ['hid-playstation', '模块加载配置'])

    def test_modules_load_missing_entries_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            modules_load = Path(tmp) / 'modules-load.conf'
            _write(modules_load, 'vhci-hcd\n')
            result = diagnostics.driver_status(
                _driver_items(), modules_load_path=str(modules_load))
        self.assertFalse(result['ok'])
        self.assertEqual(result['missing'], ['模块加载配置'])


class SummarizeReportTests(unittest.TestCase):
    def _summary(self, items, permission=None, modules_load_path=None):
        if permission is None:
            permission = {'ok': True, 'missing': [], 'outdated': []}
        return diagnostics.summarize_report(
            {'items': items}, permission=permission,
            modules_load_path=modules_load_path)

    def test_ok_report_summarizes_ok(self):
        items = _driver_items() + [
            _report_item('python', 'Python', envcheck.OK),
            _report_item('display', '图形会话', envcheck.OK,
                         required=False, group='session'),
        ]
        summary = self._summary(items)
        self.assertTrue(summary['ok'])
        self.assertTrue(summary['driver']['ok'])
        self.assertTrue(summary['dependencies']['ok'])

    def test_missing_required_dependency_is_reported_but_warning_is_not(self):
        items = _driver_items() + [
            _report_item('numpy', 'numpy', envcheck.MISSING),
            _report_item('udev_permissions', 'udev 规则 / 权限 helper',
                         envcheck.WARNING, required=False, group='kernel'),
        ]
        summary = self._summary(items)
        self.assertFalse(summary['ok'])
        self.assertFalse(summary['dependencies']['ok'])
        self.assertEqual(summary['dependencies']['missing'], ['numpy'])
        self.assertEqual(
            summary['dependencies']['warnings'], ['udev 规则 / 权限 helper'])
        self.assertTrue(summary['driver']['ok'])

    def test_missing_driver_and_permission_mark_summary_not_ok(self):
        items = _driver_items(vhci_hcd=envcheck.MISSING)
        permission = {
            'ok': False,
            'missing': ['udev 规则'],
            'outdated': [],
        }
        summary = self._summary(items, permission=permission)
        self.assertFalse(summary['ok'])
        self.assertEqual(summary['driver']['missing'], ['vhci-hcd'])
        self.assertFalse(summary['permission']['ok'])

    def test_permission_defaults_to_live_check(self):
        permission = {'ok': False, 'missing': ['sudoers'], 'outdated': []}
        with mock.patch.object(
                diagnostics, 'permission_status',
                return_value=permission) as check:
            summary = diagnostics.summarize_report(
                {'items': _driver_items()}, modules_load_path=None)
        check.assert_called_once_with()
        self.assertEqual(summary['permission'], permission)


class CollectAndFormatTests(unittest.TestCase):
    def test_collect_diagnostics_combines_report_and_summary(self):
        report = {'items': _driver_items() + [
            _report_item('python', 'Python', envcheck.OK),
        ]}
        permission = {'ok': True, 'missing': [], 'outdated': []}
        with mock.patch.object(
                diagnostics.envcheck, 'run_checks',
                return_value=report) as run, \
                mock.patch.object(
                    diagnostics, 'permission_status',
                    return_value=permission) as check:
            got_report, summary = diagnostics.collect_diagnostics(
                mode='source', env={'PATH': '/usr/bin'},
                modules_load_path=None)
        run.assert_called_once_with(mode='source', env={'PATH': '/usr/bin'})
        check.assert_called_once_with()
        self.assertIs(got_report, report)
        self.assertTrue(summary['ok'])

    def test_format_details_appends_permission_summary(self):
        report = {
            'mode': 'source',
            'mode_label': '源码运行',
            'distro': {'pretty_name': 'Test Linux', 'id': 'test',
                       'family': 'debian'},
            'ok': True,
            'summary': {'ok': 1, 'missing': 0, 'warning': 0,
                        'required_missing': 0, 'total': 1},
            'missing_required': [],
            'items': [_report_item('python', 'Python', envcheck.OK)],
            'suggested_commands': [],
            'notes': [],
        }
        summary = {
            'driver': {'ok': False, 'missing': ['hid-playstation']},
            'dependencies': {'ok': True, 'missing': []},
            'permission': {'ok': False, 'missing': ['sudoers'],
                           'outdated': ['udev 规则']},
        }
        text = diagnostics.format_details(report, summary)
        self.assertIn('DualSense Linux 环境检查', text)
        self.assertIn('驱动配置: 缺少 hid-playstation', text)
        self.assertIn('运行依赖: OK', text)
        self.assertIn('系统权限: 缺少 sudoers；过旧 udev 规则', text)

    def test_format_details_notes_unverified_sudoers(self):
        report = {
            'mode': 'source',
            'mode_label': '源码运行',
            'distro': {'pretty_name': 'Test Linux', 'id': 'test',
                       'family': 'debian'},
            'ok': True,
            'summary': {'ok': 1, 'missing': 0, 'warning': 0,
                        'required_missing': 0, 'total': 1},
            'missing_required': [],
            'items': [_report_item('python', 'Python', envcheck.OK)],
            'suggested_commands': [],
            'notes': [],
        }
        summary = {
            'driver': {'ok': True, 'missing': []},
            'dependencies': {'ok': True, 'missing': []},
            'permission': {'ok': True, 'missing': [], 'outdated': [],
                           'unverified': ['sudoers']},
        }
        text = diagnostics.format_details(report, summary)
        self.assertIn('系统权限: 已配置（未确认 sudoers）', text)


    def test_format_details_notes_confirmed_state_marker(self):
        report = {
            'mode': 'source',
            'mode_label': '源码运行',
            'distro': {'pretty_name': 'Test Linux', 'id': 'test',
                       'family': 'debian'},
            'ok': True,
            'summary': {'ok': 1, 'missing': 0, 'warning': 0,
                        'required_missing': 0, 'total': 1},
            'missing_required': [],
            'items': [_report_item('python', 'Python', envcheck.OK)],
            'suggested_commands': [],
            'notes': [],
        }
        summary = {
            'driver': {'ok': True, 'missing': []},
            'dependencies': {'ok': True, 'missing': []},
            'permission': {'ok': True, 'missing': [], 'outdated': [],
                           'unverified': [], 'state_confirmed': ['sudoers']},
        }
        text = diagnostics.format_details(report, summary)
        self.assertIn(
            '系统权限: 已配置（未直接读取 sudoers，已由 root 状态标记确认）',
            text)

    def test_format_details_notes_runtime_confirmed_sudoers(self):
        report = {
            'mode': 'source',
            'mode_label': '源码运行',
            'distro': {'pretty_name': 'Test Linux', 'id': 'test',
                       'family': 'debian'},
            'ok': True,
            'summary': {'ok': 1, 'missing': 0, 'warning': 0,
                        'required_missing': 0, 'total': 1},
            'missing_required': [],
            'items': [_report_item('python', 'Python', envcheck.OK)],
            'suggested_commands': [],
            'notes': [],
        }
        summary = {
            'driver': {'ok': True, 'missing': []},
            'dependencies': {'ok': True, 'missing': []},
            'permission': {'ok': True, 'missing': [], 'outdated': [],
                           'unverified': [],
                           'runtime_confirmed': ['sudoers']},
        }
        text = diagnostics.format_details(report, summary)
        self.assertIn(
            '系统权限: 已配置（已通过 sudo 非交互探测确认 sudoers）', text)

    def test_format_details_unverified_not_ok_mentions_setup_root(self):
        report = {
            'mode': 'source',
            'mode_label': '源码运行',
            'distro': {'pretty_name': 'Test Linux', 'id': 'test',
                       'family': 'debian'},
            'ok': True,
            'summary': {'ok': 1, 'missing': 0, 'warning': 0,
                        'required_missing': 0, 'total': 1},
            'missing_required': [],
            'items': [_report_item('python', 'Python', envcheck.OK)],
            'suggested_commands': [],
            'notes': [],
        }
        summary = {
            'driver': {'ok': True, 'missing': []},
            'dependencies': {'ok': True, 'missing': []},
            'permission': {'ok': False, 'missing': [], 'outdated': [],
                           'unverified': ['sudoers']},
        }
        text = diagnostics.format_details(report, summary)
        self.assertIn('系统权限: 未确认 sudoers', text)
        self.assertIn('setup_root', text)


class ConfigResetTests(unittest.TestCase):
    def test_reset_restores_defaults_and_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            cfg = Config(path=path)
            cfg.set('speaker_volume', 12)
            cfg.set('bridge_auto', False)
            cfg.set('mic_gate_threshold_db', -80.0)
            cfg.reset()
            for key in ('speaker_volume', 'bridge_auto',
                        'mic_gate_threshold_db'):
                self.assertEqual(cfg.get(key), DEFAULTS[key])
            reloaded = Config(path=path)
            self.assertEqual(reloaded.data, DEFAULTS)

    def test_reset_rolls_back_when_save_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            cfg = Config(path=path)
            cfg.set('speaker_volume', 12)
            with mock.patch.object(cfg, 'save', side_effect=OSError('ro')):
                with self.assertRaises(OSError):
                    cfg.reset()
            self.assertEqual(cfg.get('speaker_volume'), 12)
            self.assertEqual(cfg.get('bridge_auto'), DEFAULTS['bridge_auto'])


if __name__ == '__main__':
    unittest.main()
