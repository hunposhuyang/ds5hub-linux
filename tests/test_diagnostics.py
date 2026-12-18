"""Tests for configuration diagnostics and config reset."""
from __future__ import annotations

import os
import pwd
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import diagnostics, envcheck  # noqa: E402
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
        self.assertTrue(result['ok'])
        self.assertEqual(result['unverified'], ['sudoers'])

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
