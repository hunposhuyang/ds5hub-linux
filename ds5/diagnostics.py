"""Read-only system configuration diagnostics for the control panel.

Combines the environment report from :mod:`ds5.envcheck` with checks for the
components installed by ``tools/setup_root.sh`` and the kernel modules used by
the Bluetooth bridge.  This module only uses the Python standard library.
"""
from __future__ import annotations

import glob
import os

from . import appimage, envcheck

MODULES_LOAD_PATH = '/etc/modules-load.d/dualsense-linux.conf'
HID_DRIVER_HELPER_PATH = appimage.HID_DRIVER_HELPER_PATH
SUDOERS_PATH = appimage.SUDOERS_PATH
UDEV_RULE_PATH = envcheck.UDEV_RULE_PATH
PERMS_HELPER_PATH = envcheck.PERMS_HELPER_PATH

DRIVER_MODULE_IDS = (
    'vhci_hcd', 'hid_playstation', 'hid_generic', 'snd_usb_audio')
DRIVER_MODULE_LABELS = {
    'vhci_hcd': 'vhci-hcd',
    'hid_playstation': 'hid-playstation',
    'hid_generic': 'hid-generic',
    'snd_usb_audio': 'snd-usb-audio',
}
REQUIRED_MODULES_LOAD = ('vhci-hcd', 'hid_playstation', 'hid_generic')


def _vhci_attrs():
    return sorted(set(
        glob.glob('/sys/devices/platform/vhci_hcd.*/attach')
        + glob.glob('/sys/devices/platform/vhci_hcd.*/detach')))


def _current_user():
    return appimage._current_user()


def _sudoers_text_ok(text):
    """Whether a sudoers text grants the current user the strict helper."""
    return appimage.sudoers_text_ok(
        text, helper_path=HID_DRIVER_HELPER_PATH)


def _sudoers_state(path):
    """Return 'ok', 'missing', 'outdated' or 'unverified' for the drop-in.

    ``/etc/sudoers.d`` is commonly root-only, so an unprivileged diagnostics
    process may be unable to stat or read the file even when it exists.
    Report that as unverified instead of silently treating it as configured.
    """
    return appimage.sudoers_state(path, text_checker=_sudoers_text_ok)


def _modules_load_ok(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return False
    entries = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        entries.add(line.replace('-', '_'))
    return all(name.replace('-', '_') in entries
               for name in REQUIRED_MODULES_LOAD)


def permission_status(*, rule_path=None, perms_helper_path=None,
                      hid_driver_helper_path=None, sudoers_path=None,
                      vhci_attrs=None, state_path=None,
                      sudoers_runtime_checker=None):
    """Check whether the system permission setup is installed and current.

    Returns ``{'ok': bool, 'missing': [...], 'outdated': [...],
    'unverified': [...], 'state_confirmed': [...],
    'runtime_confirmed': [...]}``.  When the sudoers drop-in is unreadable
    (e.g. /etc/sudoers.d is 0750 root:root), a valid root-owned state marker
    written by setup_root.sh confirms it; if the marker is absent, the live
    sudo policy is probed for a passwordless helper grant.  Only when both
    checks fail is it reported as unverified (``ok`` False).
    """
    rule = UDEV_RULE_PATH if rule_path is None else rule_path
    perms_helper = (PERMS_HELPER_PATH if perms_helper_path is None
                    else perms_helper_path)
    hid_helper = (HID_DRIVER_HELPER_PATH if hid_driver_helper_path is None
                  else hid_driver_helper_path)
    sudoers = SUDOERS_PATH if sudoers_path is None else sudoers_path
    return appimage.permission_setup_status(
        rule_path=rule,
        perms_helper_path=perms_helper,
        hid_driver_helper_path=hid_helper,
        sudoers_path=sudoers,
        vhci_attrs=vhci_attrs,
        sudoers_state_fn=_sudoers_state,
        sudoers_runtime_checker=sudoers_runtime_checker,
        state_path=state_path)


def driver_status(items, *, modules_load_path=MODULES_LOAD_PATH):
    """Summarize kernel driver module availability and persistent loading."""
    missing = []
    for item in items or ():
        item_id = item.get('id')
        if item_id in DRIVER_MODULE_IDS and item.get('status') != envcheck.OK:
            missing.append(DRIVER_MODULE_LABELS.get(item_id, item_id))
    if (modules_load_path is not None
            and not _modules_load_ok(modules_load_path)):
        missing.append('模块加载配置')
    return {'ok': not missing, 'missing': missing}


def summarize_report(report, *, permission=None,
                     modules_load_path=MODULES_LOAD_PATH):
    """Turn an envcheck report into the three UI diagnosis states."""
    items = list(report.get('items') or ())
    driver = driver_status(items, modules_load_path=modules_load_path)

    missing_deps = []
    warnings = []
    for item in items:
        item_id = item.get('id')
        if item_id in DRIVER_MODULE_IDS:
            continue
        status = item.get('status')
        name = item.get('name') or item_id or '未知项'
        if status == envcheck.MISSING and item.get('required'):
            missing_deps.append(name)
        elif status == envcheck.WARNING:
            warnings.append(name)

    if permission is None:
        permission = permission_status()
    return {
        'ok': bool(driver['ok'] and not missing_deps
                   and permission.get('ok')),
        'driver': driver,
        'dependencies': {
            'ok': not missing_deps,
            'missing': missing_deps,
            'warnings': warnings,
        },
        'permission': permission,
    }


def collect_diagnostics(*, mode='auto', env=None, permission=None,
                        modules_load_path=MODULES_LOAD_PATH):
    """Run the environment checks and return ``(report, summary)``."""
    report = envcheck.run_checks(mode=mode, env=env)
    perm = permission if permission is not None else permission_status()
    summary = summarize_report(
        report, permission=perm, modules_load_path=modules_load_path)
    return report, summary


def format_details(report, summary=None):
    """Full text shown in the UI details dialog."""
    lines = [envcheck.format_report(report)]
    if summary:
        lines.append('')
        lines.append('系统配置摘要:')
        driver = summary.get('driver') or {}
        if driver.get('ok'):
            lines.append('  驱动配置: OK')
        else:
            missing = '、'.join(driver.get('missing') or ())
            lines.append('  驱动配置: 缺少 ' + (missing or '未知'))
        deps = summary.get('dependencies') or {}
        if deps.get('ok'):
            lines.append('  运行依赖: OK')
        else:
            missing = '、'.join(deps.get('missing') or ())
            lines.append('  运行依赖: 缺少 ' + (missing or '未知'))
        perm = summary.get('permission') or {}
        if perm.get('ok'):
            if perm.get('state_confirmed'):
                lines.append(
                    '  系统权限: 已配置（未直接读取 '
                    + '、'.join(perm['state_confirmed'])
                    + '，已由 root 状态标记确认）')
            elif perm.get('runtime_confirmed'):
                lines.append(
                    '  系统权限: 已配置（已通过 sudo 非交互探测确认 '
                    + '、'.join(perm['runtime_confirmed']) + '）')
            elif perm.get('unverified'):
                lines.append(
                    '  系统权限: 已配置（未确认 '
                    + '、'.join(perm['unverified']) + '）')
            else:
                lines.append('  系统权限: 已配置')
        else:
            parts = []
            if perm.get('missing'):
                parts.append('缺少 ' + '、'.join(perm['missing']))
            if perm.get('outdated'):
                parts.append('过旧 ' + '、'.join(perm['outdated']))
            if perm.get('unverified'):
                parts.append('未确认 ' + '、'.join(perm['unverified']))
            line = '  系统权限: ' + '；'.join(parts or ['未配置'])
            if perm.get('unverified'):
                line += '（请重新运行 setup_root 配置）'
            lines.append(line)
    return '\n'.join(lines)
