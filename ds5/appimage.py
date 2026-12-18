"""AppImage desktop integration and one-time system-permission setup.

Only the Python standard library is imported at module level so this module
can be used from ``python -s -m ds5.appimage`` inside the AppImage.
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

DESKTOP_FILENAME = 'dev.hpsy.DualSense.desktop'
PROMPT_MARKER_NAME = '.appimage-system-setup-prompted'
PROMPT_MARKER_VERSION = 2
PROMPT_MARKER_CONTENT = f'prompted v{PROMPT_MARKER_VERSION}\n'.encode()
UDEV_RULE_PATH = '/etc/udev/rules.d/60-dualsense-linux-perms.rules'
PERMS_HELPER_PATH = '/usr/local/libexec/dualsense-linux-perms.sh'
UDEV_RULE_VERSION = 2
UDEV_RULE_VERSION_MARKER = f'# dualsense-linux-perms-rule-version={UDEV_RULE_VERSION}'
SAFE_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'

_DANGEROUS_ENV_PREFIXES = ('LD_', 'PYTHON')
_DANGEROUS_ENV_NAMES = {
    'GCONV_PATH', 'LOCPATH', 'GI_TYPELIB_PATH', 'GSETTINGS_SCHEMA_DIR',
    'GDK_PIXBUF_MODULE_FILE', 'GDK_PIXBUF_MODULEDIR', 'DS5_LIB_DIR',
    'GTK_PATH', 'GTK_MODULES', 'GIO_EXTRA_MODULES', 'GIO_MODULE_DIR',
    'BASH_ENV', 'ENV', 'CDPATH', 'PERL5LIB', 'RUBYLIB',
    'SHELLOPTS', 'BASHOPTS', 'SUDO_ASKPASS',
    # Front-end identity variables must be supplied by pkexec/sudo, not
    # inherited from the caller's environment.
    'SUDO_USER', 'SUDO_UID', 'SUDO_GID', 'PKEXEC_UID', 'DS5_USER',
}


# ---------------------------------------------------------------------------
# Environment helpers
# ---------------------------------------------------------------------------
def _env(env=None):
    return os.environ if env is None else env


def is_appimage(env=None):
    """True only for a real AppImage runtime (APPIMAGE is set).

    APPDIR alone is also set by extracted/tar.gz installs and by running
    build/AppDir/AppRun directly; those must not trigger AppImage desktop
    integration or the first-run permission prompt.
    """
    env = _env(env)
    return bool((env.get('APPIMAGE') or '').strip())


def appdir_path(env=None):
    """Return the bundle/AppDir path from APPDIR, or None when unset."""
    env = _env(env)
    path = (env.get('APPDIR') or '').strip()
    return path or None


def has_appdir(env=None):
    """True when APPDIR is set (AppImage mount, tar.gz app dir, or AppDir)."""
    return appdir_path(env) is not None


def _is_safe_abs_path(value):
    """True for absolute paths with no '..' component or control chars."""
    if not value or not isinstance(value, str):
        return False
    if not os.path.isabs(value):
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in value):
        return False
    if '..' in value.split('/'):
        return False
    return True


def _default_home():
    """Fallback home directory: safe ~ expansion, then account database."""
    candidates = []
    try:
        candidates.append(os.path.expanduser('~'))
    except Exception:
        pass
    try:
        import pwd
        candidates.append(pwd.getpwuid(os.geteuid()).pw_dir)
    except Exception:
        pass
    for home in candidates:
        if _is_safe_abs_path(home):
            return home.rstrip('/') or '/'
    return '/'


def _home_dir(env):
    home = env.get('HOME')
    if _is_safe_abs_path(home):
        return home.rstrip('/') or '/'
    return _default_home()


def _data_home(env):
    data_home = env.get('XDG_DATA_HOME')
    if _is_safe_abs_path(data_home):
        return data_home.rstrip('/') or '/'
    return os.path.join(_home_dir(env), '.local', 'share')


def _config_home(env):
    config_home = env.get('XDG_CONFIG_HOME')
    if _is_safe_abs_path(config_home):
        return config_home.rstrip('/') or '/'
    return os.path.join(_home_dir(env), '.config')


def _clean_host_env(base=None, *, fixed_path=False):
    env = dict(os.environ if base is None else base)
    for key in list(env):
        if key.startswith(_DANGEROUS_ENV_PREFIXES) or key in _DANGEROUS_ENV_NAMES:
            env.pop(key, None)
    if fixed_path:
        env['PATH'] = SAFE_PATH
    return env


def _which(name, path=None):
    if path is None:
        return shutil.which(name)
    return shutil.which(name, path=path)


# ---------------------------------------------------------------------------
# Desktop file integration
# ---------------------------------------------------------------------------
def desktop_exec_quote(path):
    """Quote an absolute path for a freedesktop Desktop Entry Exec= value.

    The Desktop Entry spec applies its general string escaping before Exec
    argument unquoting.  A literal backslash, double quote, backtick or dollar
    sign therefore ends up backslash-escaped by the Exec quoting layer and
    each resulting backslash is doubled by the string-escaping layer.  Percent
    signs are doubled so they are not interpreted as field codes.
    """
    exec_quoted = []
    for ch in path:
        if ch in ('\\', '"', '`', '$'):
            exec_quoted.append('\\' + ch)
        elif ch == '%':
            exec_quoted.append('%%')
        else:
            exec_quoted.append(ch)
    inner = ''.join(exec_quoted)
    escaped = []
    for ch in inner:
        if ch == '\\':
            escaped.append('\\\\')
        elif ch == '\n':
            escaped.append('\\n')
        elif ch == '\t':
            escaped.append('\\t')
        elif ch == '\r':
            escaped.append('\\r')
        else:
            escaped.append(ch)
    return '"' + ''.join(escaped) + '"'


def _rewrite_desktop_exec(text, exec_value):
    lines = text.splitlines(keepends=True)
    newline = '\r\n' if '\r\n' in text else '\n'
    output = []
    replaced = False
    for line in lines:
        stripped = line.rstrip('\r\n')
        ending = line[len(stripped):]
        if re.match(r'^Exec\s*=', stripped):
            if not replaced:
                output.append(f'Exec={exec_value}{ending}')
                replaced = True
            continue
        output.append(line)
    if not replaced:
        if output and not output[-1].endswith(('\n', '\r')):
            output[-1] += newline
        output.append(f'Exec={exec_value}{newline}')
    return ''.join(output)


def _write_if_changed(path, data, mode=0o644):
    if isinstance(data, str):
        data = data.encode('utf-8')
    target = Path(path)
    try:
        if target.read_bytes() == data:
            return False
    except OSError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.dualsense-', dir=str(target.parent))
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def _resource_root():
    """Directory containing the bundled application data (repo root/AppDir app root)."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _desktop_template_candidates(_appdir=None, env=None):
    root = _resource_root()
    return [
        os.path.join(root, 'data', 'applications', DESKTOP_FILENAME),
        os.path.join(root, DESKTOP_FILENAME),
        os.path.join(root, 'usr', 'share', 'applications', DESKTOP_FILENAME),
    ]


def _icon_source_dir(_appdir=None):
    root = _resource_root()
    for rel in (('data', 'icons', 'hicolor'),
                ('usr', 'share', 'icons', 'hicolor')):
        path = os.path.join(root, *rel)
        if os.path.isdir(path):
            return path
    return os.path.join(root, 'data', 'icons', 'hicolor')


def _copy_icon_tree(source, destination):
    """Copy regular files; only write files whose contents changed."""
    written = 0
    if not os.path.isdir(source):
        return written
    for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
        dirnames[:] = [
            d for d in dirnames
            if not os.path.islink(os.path.join(dirpath, d))]
        for filename in filenames:
            src = os.path.join(dirpath, filename)
            if os.path.islink(src) or not os.path.isfile(src):
                continue
            rel = os.path.relpath(src, source)
            dst = os.path.join(destination, rel)
            try:
                with open(src, 'rb') as f:
                    data = f.read()
            except OSError:
                continue
            if _write_if_changed(dst, data, mode=0o644):
                written += 1
    return written


def _refresh_desktop_caches(applications_dir, icons_dir, env):
    clean_env = _clean_host_env(env)
    commands = (
        ('update-desktop-database', [applications_dir]),
        ('gtk-update-icon-cache', ['-f', '-t', icons_dir]),
    )
    for name, args in commands:
        # Always resolve cache helpers from the fixed safe PATH, never from
        # the caller-controlled environment PATH.
        exe = _which(name, path=SAFE_PATH)
        if not exe:
            continue
        try:
            subprocess.run(
                [exe, *args], stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, env=clean_env, check=False)
        except Exception:
            pass


def _safe_child(base, *parts):
    """Join a validated base directory with fixed child components."""
    base_abs = os.path.abspath(base)
    candidate = os.path.abspath(os.path.join(base_abs, *parts))
    if os.path.commonpath([base_abs, candidate]) != base_abs:
        raise ValueError('目标路径越出用户目录')
    return candidate


def integrate_desktop(env=None):
    """Install the AppImage desktop entry and icons into the user's XDG dirs.

    Returns True when the integration ran (or was already up to date) and
    False when not running from an AppImage.  Raises FileNotFoundError if a
    desktop template is missing from the AppDir.
    """
    env = _env(env)
    if not is_appimage(env):
        return False
    appimage_path = (env.get('APPIMAGE') or '').strip()
    if not os.path.isabs(appimage_path):
        appimage_path = os.path.abspath(appimage_path)

    template_path = None
    for candidate in _desktop_template_candidates():
        candidate = os.path.abspath(candidate)
        if os.path.isfile(candidate):
            template_path = candidate
            break
    if template_path is None:
        raise FileNotFoundError('未找到 AppImage 桌面模板: ' + DESKTOP_FILENAME)
    with open(template_path, encoding='utf-8') as f:
        template = f.read()

    quoted = desktop_exec_quote(appimage_path)
    desktop_content = _rewrite_desktop_exec(template, quoted)
    data_home = _data_home(env)
    applications_dir = _safe_child(data_home, 'applications')
    desktop_dest = _safe_child(data_home, 'applications', DESKTOP_FILENAME)
    desktop_written = _write_if_changed(desktop_dest, desktop_content, mode=0o644)

    icons_dir = _safe_child(data_home, 'icons', 'hicolor')
    icon_source = _icon_source_dir()
    icons_written = _copy_icon_tree(icon_source, icons_dir)

    if desktop_written or icons_written:
        _refresh_desktop_caches(applications_dir, icons_dir, env)
    return True


def manual_setup_hint(env=None):
    """Copy-pasteable command shown when interactive setup fails."""
    env = _env(env)
    appimage_path = (env.get('APPIMAGE') or '').strip()
    if appimage_path:
        if not os.path.isabs(appimage_path):
            appimage_path = os.path.abspath(appimage_path)
        return shlex.quote(appimage_path) + ' --setup-root'
    return './install.sh --setup-root'


def should_offer_setup_prompt(env=None):
    """Whether the UI should show the one-time system setup prompt."""
    env = _env(env)
    if not is_appimage(env):
        return False
    if not (env.get('DISPLAY') or env.get('WAYLAND_DISPLAY')):
        return False
    try:
        if not permission_setup_needed():
            return False
        return bool(should_prompt_setup(env))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Permission setup detection and one-time prompt marker
# ---------------------------------------------------------------------------
def udev_rule_is_current(path):
    """Whether the installed udev rule includes the current permissions."""
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return False
    # Accept either the version marker or current rule content so manually
    # authored/updated rules with the libinput ignore property count too.
    return (UDEV_RULE_VERSION_MARKER in text
            or 'LIBINPUT_IGNORE_DEVICE' in text)


def permission_setup_needed(udev_rule=None, helper=None, vhci_attrs=None, *,
                            rule_path=None, helper_path=None,
                            udev_rule_path=None, perms_helper_path=None,
                            vhci=None):
    if udev_rule is None:
        udev_rule = rule_path if rule_path is not None else udev_rule_path
    if helper is None:
        helper = (helper_path if helper_path is not None
                  else perms_helper_path)
    if vhci_attrs is None:
        vhci_attrs = vhci
    rule = udev_rule if udev_rule is not None else UDEV_RULE_PATH
    helper_file = helper if helper is not None else PERMS_HELPER_PATH
    if rule is None or helper_file is None:
        return True
    if not os.path.isfile(rule) or not os.path.isfile(helper_file):
        return True
    if not udev_rule_is_current(rule):
        # Older installs lack the hid driver attribute permissions and the
        # libinput-ignore rules; prompt to rerun setup_root.
        return True
    if vhci_attrs is None:
        attrs = sorted(set(
            glob.glob('/sys/devices/platform/vhci_hcd.*/attach')
            + glob.glob('/sys/devices/platform/vhci_hcd.*/detach')))
    else:
        attrs = [str(a) for a in vhci_attrs]
    for attr in attrs:
        if os.path.exists(attr) and not os.access(attr, os.W_OK):
            return True
    return False


def prompt_marker_path(env=None):
    env = _env(env)
    return os.path.join(
        _config_home(env), 'dualsense-linux', PROMPT_MARKER_NAME)


def _prompt_marker_current(path):
    try:
        with open(path, 'rb') as f:
            content = f.read(128)
    except OSError:
        return False
    return content.strip() == PROMPT_MARKER_CONTENT.strip()


def mark_prompted(env=None):
    path = prompt_marker_path(env)
    try:
        _write_if_changed(path, PROMPT_MARKER_CONTENT, mode=0o644)
        return True
    except OSError:
        return False


def should_prompt_setup(env=None):
    """True when the one-time setup prompt has not been shown/dismissed.

    Callers are responsible for checking AppImage mode (the App UI checks
    ``is_appimage()`` and ``permission_setup_needed()`` separately).
    """
    env = _env(env)
    marker = prompt_marker_path(env)
    if os.path.exists(marker) and _prompt_marker_current(marker):
        return False
    try:
        return bool(permission_setup_needed())
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Root permission setup / uninstall
# ---------------------------------------------------------------------------
def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _setup_script_path(env=None, script_path=None):
    if script_path is not None:
        return script_path
    env = _env(env)
    appdir = appdir_path(env)
    if appdir:
        candidate = os.path.join(
            appdir, 'usr', 'share', 'dualsense-linux', 'tools',
            'setup_root.sh')
        if os.path.lexists(candidate):
            return candidate
        return None
    candidate = os.path.join(_repo_root(), 'tools', 'setup_root.sh')
    if os.path.lexists(candidate):
        return candidate
    return None


def _allowed_script_owners():
    owners = {0}
    try:
        owners.add(os.geteuid())
    except AttributeError:
        owners.add(os.getuid())
    return owners


def _validate_setup_script_parents(path):
    """Reject symlinked or shared-writable (non-sticky) parent directories."""
    directory = os.path.dirname(path)
    while True:
        try:
            st = os.lstat(directory)
        except OSError as exc:
            return f'root 初始化脚本目录不受信任: {directory}（{exc}）'
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return f'root 初始化脚本目录不受信任: {directory}'
        if ((st.st_mode & (stat.S_IWGRP | stat.S_IWOTH))
                and not (st.st_mode & stat.S_ISVTX)):
            return f'root 初始化脚本所在目录不得为共享可写: {directory}'
        if directory == '/':
            break
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    return None


def _read_valid_setup_script(path):
    path = os.fspath(path)
    if not os.path.isabs(path):
        return None, f'root 初始化脚本路径必须是绝对路径: {path}'
    if '..' in path.split('/'):
        return None, f'root 初始化脚本路径不得包含 \'..\': {path}'
    try:
        lst = os.lstat(path)
    except OSError as exc:
        return None, f'无法读取 root 初始化脚本: {path}（{exc}）'
    if not stat.S_ISREG(lst.st_mode):
        return None, f'root 初始化脚本不是普通文件: {path}'
    if lst.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return None, f'root 初始化脚本不得为组/其他用户可写: {path}'
    allowed_owners = _allowed_script_owners()
    if lst.st_uid not in allowed_owners:
        return None, f'root 初始化脚本所有者不受信任: {path}'
    parent_error = _validate_setup_script_parents(path)
    if parent_error:
        return None, parent_error
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None, f'root 初始化脚本不是普通文件: {path}'
            if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                return None, f'root 初始化脚本不得为组/其他用户可写: {path}'
            if st.st_uid not in allowed_owners:
                return None, f'root 初始化脚本所有者不受信任: {path}'
            content = f.read()
    except OSError as exc:
        return None, f'无法读取 root 初始化脚本: {path}（{exc}）'
    if not content.strip():
        return None, f'root 初始化脚本为空: {path}'
    return content, None


def _validate_privilege_tool(path):
    """Validate a pkexec/sudo candidate resolved from the fixed SAFE_PATH."""
    if not path or not isinstance(path, str):
        return None
    if not os.path.isabs(path):
        return None
    try:
        resolved = os.path.realpath(path)
    except (OSError, ValueError):
        return None
    if not os.path.isabs(resolved):
        return None
    try:
        st = os.lstat(resolved)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    if st.st_uid != 0:
        return None
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return None
    if not os.access(resolved, os.X_OK):
        return None
    return resolved


def _privilege_command(extra_args=None):
    tool = None
    for name in ('pkexec', 'sudo'):
        candidate = _which(name, path=SAFE_PATH)
        if not candidate:
            continue
        validated = _validate_privilege_tool(candidate)
        if not validated:
            continue
        tool = validated
        break
    if not tool:
        return None, None
    command = [tool, '/bin/sh', '-s', '--']
    if extra_args:
        command.extend(str(arg) for arg in extra_args)
    return command, tool


def run_setup_root(extra_args=None, *, script_path=None, env=None):
    """Run setup_root.sh as root via pkexec (preferred) or sudo.

    The script contents are read and validated by this unprivileged process
    and piped over stdin, so root never opens a user-writable path.
    Returns ``(ok, message)``.
    """
    env = _env(env)
    path = _setup_script_path(env, script_path=script_path)
    if not path:
        return False, '未找到 root 初始化脚本 setup_root.sh'
    content, error = _read_valid_setup_script(path)
    if error:
        return False, error

    command, tool = _privilege_command(extra_args)
    if not command:
        return False, '未找到 pkexec 或 sudo，无法请求管理员权限'

    child_env = _clean_host_env(env, fixed_path=True)
    try:
        proc = subprocess.run(
            command, input=content, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=child_env)
    except OSError as exc:
        return False, f'无法执行 {tool}: {exc}'

    stdout = proc.stdout
    stderr = proc.stderr
    if isinstance(stdout, bytes):
        stdout = stdout.decode('utf-8', errors='replace')
    if isinstance(stderr, bytes):
        stderr = stderr.decode('utf-8', errors='replace')
    if proc.returncode == 0:
        return True, '系统权限配置完成。'
    output = ((stderr or '') + '\n' + (stdout or '')).strip()
    if len(output) > 400:
        output = output[-400:]
    if proc.returncode in (126, 127):
        message = f'未获得管理员授权或无法运行 {tool}（退出码 {proc.returncode}）。'
    else:
        message = f'系统权限配置失败（退出码 {proc.returncode}）。'
    if output:
        message += '\n' + output
    return False, message


def run_uninstall_system():
    return run_setup_root(['--uninstall'])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser():
    parser = argparse.ArgumentParser(
        prog='python3 -m ds5.appimage',
        description='DualSense Linux AppImage 桌面集成与系统权限配置。')
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        '--setup-root', action='store_true',
        help='通过 pkexec/sudo 执行 root 初始化（udev 规则与 vhci 权限）')
    group.add_argument(
        '--uninstall-system', action='store_true',
        help='通过 pkexec/sudo 移除 root 系统配置')
    group.add_argument(
        '--integrate-desktop', action='store_true',
        help='把 AppImage 的桌面文件与图标写入用户 XDG 目录')
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.setup_root:
        ok, message = run_setup_root()
        print(message)
        return 0 if ok else 1
    if args.uninstall_system:
        ok, message = run_uninstall_system()
        print(message)
        return 0 if ok else 1
    if args.integrate_desktop:
        if not is_appimage():
            print('当前不是 AppImage 运行环境，跳过桌面集成。')
            return 0
        try:
            integrate_desktop()
        except Exception as exc:
            print(f'桌面集成失败: {exc}', file=sys.stderr)
            return 1
        print('桌面菜单项与图标已集成。')
        return 0
    parser.print_help()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
