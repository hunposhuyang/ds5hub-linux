"""AppImage desktop integration and one-time system-permission setup.

Only the Python standard library is imported at module level so this module
can be used from ``python -s -m ds5.appimage`` inside the AppImage.
"""
from __future__ import annotations

import argparse
import glob
import math
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

DESKTOP_FILENAME = 'dev.hpsy.DS5Hub.desktop'
LEGACY_DESKTOP_FILENAME = 'dev.hpsy.DualSense.desktop'
LEGACY_ICON_PREFIX = 'dev.hpsy.DualSense.'
LEGACY_CONFIG_DIR_NAME = 'dualsense-linux'
PROMPT_MARKER_NAME = '.appimage-system-setup-prompted'
PROMPT_MARKER_VERSION = 4
PROMPT_MARKER_CONTENT = f'prompted v{PROMPT_MARKER_VERSION}\n'.encode()
FIRST_RUN_MARKER_NAME = '.first-run-prompted'
FIRST_RUN_MARKER_VERSION = 1
FIRST_RUN_MARKER_CONTENT = f'first-run v{FIRST_RUN_MARKER_VERSION}\n'.encode()
UDEV_RULE_PATH = '/etc/udev/rules.d/60-ds5hub-linux-perms.rules'
PERMS_HELPER_PATH = '/usr/local/libexec/ds5hub-linux-perms.sh'
HID_DRIVER_HELPER_PATH = '/usr/local/libexec/ds5hub-linux-hid-driver'
SUDOERS_PATH = '/etc/sudoers.d/ds5hub-linux-hid-driver'
PERMISSIONS_STATE_PATH = '/var/lib/ds5hub-linux/permissions-state'
PERMISSIONS_STATE_VERSION = 1
UDEV_RULE_VERSION = 4
UDEV_RULE_VERSION_MARKER = f'# ds5hub-linux-perms-rule-version={UDEV_RULE_VERSION}'
SAFE_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
SETUP_ROOT_TIMEOUT = 300
SETUP_ROOT_KILL_GRACE = 5.0
SETUP_CANCEL_GRACE = 0.2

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


def _appdir_belongs_to_app(appdir):
    """Whether ``appdir`` is exactly this application's bundle root."""
    appdir = (appdir or '').strip()
    if not appdir or not os.path.isabs(appdir):
        return False
    try:
        app_real = os.path.realpath(appdir)
        root_real = os.path.realpath(_resource_root())
        if app_real == os.path.sep:
            return False
        if not os.path.isfile(os.path.join(app_real, 'AppRun')):
            return False
        if root_real == app_real:
            return True
        expected_root = os.path.join(
            app_real, 'usr', 'share', 'ds5hub-linux')
        return root_real == expected_root
    except (OSError, ValueError):
        return False


def _resource_root_is_appdir():
    """Whether the package itself is laid out inside an AppDir."""
    try:
        root = os.path.realpath(_resource_root())
    except OSError:
        return False
    if os.path.basename(root) != 'ds5hub-linux':
        return False
    share = os.path.dirname(root)
    usr = os.path.dirname(share)
    if os.path.basename(share) != 'share' or os.path.basename(usr) != 'usr':
        return False
    appdir = os.path.dirname(usr)
    if not appdir or appdir == os.path.sep:
        return False
    return os.path.isfile(os.path.join(appdir, 'AppRun'))


def _own_appdir(env=None):
    """Return APPDIR only when it is this application's own bundle."""
    env = _env(env)
    appdir = (env.get('APPDIR') or '').strip()
    if appdir and _appdir_belongs_to_app(appdir):
        return appdir
    return None


def _own_appimage_path(env=None):
    """Return APPIMAGE only when it belongs to this application's bundle."""
    env = _env(env)
    appimage_path = (env.get('APPIMAGE') or '').strip()
    if not appimage_path:
        return None
    if _own_appdir(env) is None:
        return None
    runtime_marker = (env.get('DS5_APPIMAGE_RUNTIME') or '').strip()
    if runtime_marker == '0':
        # AppRun detected a stale APPIMAGE inherited from another AppImage.
        return None
    if runtime_marker == '1' or _resource_root_is_appdir():
        return appimage_path
    return None


def is_appimage(env=None):
    """True only for this application's real AppImage runtime.

    APPIMAGE/APPDIR are inherited by child processes of *other* AppImages
    (for example an editor running this checkout from its terminal).  Only
    trust them when APPDIR actually contains this package, so a leaked value
    cannot switch a source checkout into AppImage mode.  APPDIR alone is also
    set by extracted/tar.gz installs and by running build/AppDir/AppRun
    directly; those must not trigger AppImage desktop integration or the
    first-run permission prompt.
    """
    return _own_appimage_path(env) is not None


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
    fd, tmp = tempfile.mkstemp(prefix='.ds5hub-', dir=str(target.parent))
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


def _remove_legacy_desktop_integration(data_home):
    """Remove desktop entry/icons installed by the old dualsense-linux name."""
    removed = False
    legacy_desktop = _safe_child(
        data_home, 'applications', LEGACY_DESKTOP_FILENAME)
    try:
        os.unlink(legacy_desktop)
        removed = True
    except OSError:
        pass
    icons_dir = _safe_child(data_home, 'icons', 'hicolor')
    if os.path.isdir(icons_dir) and not os.path.islink(icons_dir):
        for dirpath, dirnames, filenames in os.walk(
                icons_dir, followlinks=False):
            dirnames[:] = [
                d for d in dirnames
                if not os.path.islink(os.path.join(dirpath, d))]
            for filename in filenames:
                if not filename.startswith(LEGACY_ICON_PREFIX):
                    continue
                try:
                    os.unlink(os.path.join(dirpath, filename))
                    removed = True
                except OSError:
                    pass
    return removed


def integrate_desktop(env=None):
    """Install the AppImage desktop entry and icons into the user's XDG dirs.

    Returns True when the integration ran (or was already up to date) and
    False when not running from an AppImage.  Raises FileNotFoundError if a
    desktop template is missing from the AppDir.
    """
    env = _env(env)
    if not is_appimage(env):
        return False
    appimage_path = _own_appimage_path(env)
    if not appimage_path:
        return False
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
    legacy_removed = _remove_legacy_desktop_integration(data_home)

    if desktop_written or icons_written or legacy_removed:
        _refresh_desktop_caches(applications_dir, icons_dir, env)
    return True


def manual_setup_hint(env=None):
    """Copy-pasteable command shown when interactive setup fails."""
    env = _env(env)
    appimage_path = (_own_appimage_path(env) or '').strip()
    if appimage_path:
        if not os.path.isabs(appimage_path):
            appimage_path = os.path.abspath(appimage_path)
        return shlex.quote(appimage_path) + ' --setup-root'
    appdir = _own_appdir(env)
    if appdir:
        if not os.path.isabs(appdir):
            appdir = os.path.abspath(appdir)
        apprun = os.path.join(appdir, 'AppRun')
        return shlex.quote(apprun) + ' --setup-root'
    if os.path.isfile(os.path.join(os.getcwd(), 'install.sh')):
        return './install.sh --setup-root'
    repo_root = _repo_root()
    setup_script = os.path.join(repo_root, 'tools', 'setup_root.sh')
    if os.path.isfile(setup_script):
        return 'sudo sh ' + shlex.quote(setup_script)
    install_source = os.path.join(repo_root, 'tools', 'install-source.sh')
    if os.path.isfile(install_source):
        return 'sudo sh ' + shlex.quote(install_source) + ' --setup-root'
    return 'sudo sh tools/setup_root.sh'


def should_offer_setup_prompt():
    """Whether the UI should show the one-time system setup prompt."""
    env = _env(None)
    if not is_appimage(env):
        return False
    if not (env.get('DISPLAY') or env.get('WAYLAND_DISPLAY')):
        return False
    try:
        if not permission_setup_needed():
            return False
        return bool(should_prompt_setup())
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Permission setup detection and one-time prompt marker
# ---------------------------------------------------------------------------
def udev_rule_is_current(path):
    """Whether the installed udev rule has the exact current version line."""
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return False
    return any(line.strip() == UDEV_RULE_VERSION_MARKER
               for line in text.splitlines())


def _current_user():
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:
        return ''


def _current_groups(user=None):
    names = set()
    try:
        import grp
        import pwd
    except Exception:
        return names
    try:
        gids = set(os.getgroups())
    except Exception:
        gids = set()
    try:
        gids.add(os.getgid())
    except Exception:
        pass
    if user:
        try:
            pw = pwd.getpwnam(user)
            gids.add(pw.pw_gid)
        except Exception:
            pass
    for gid in gids:
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except Exception:
            continue
    if user:
        try:
            for entry in grp.getgrall():
                if user in entry.gr_mem:
                    names.add(entry.gr_name)
        except Exception:
            pass
    return names


def _sudoers_lines(text):
    pending = ''
    for raw in (text or '').splitlines():
        line = raw.rstrip('\r')
        if pending:
            line = pending + line
            pending = ''
        stripped = line.rstrip()
        if stripped.endswith('\\'):
            backslashes = len(stripped) - len(stripped.rstrip('\\'))
            if backslashes % 2 == 1:
                pending = stripped[:-1] + ' '
                continue
        yield line
    if pending:
        yield pending


def _sudoers_user_spec_matches(spec, user, groups):
    entries = []
    for raw in re.split(r'[,\s]+', str(spec or '')):
        entry = raw.strip()
        if not entry:
            continue
        negated = entry.startswith('!')
        if negated:
            entry = entry[1:].strip()
        entries.append((entry, negated))

    def matches(entry):
        if entry == 'ALL':
            return True
        if entry.startswith('%'):
            group = entry[1:].strip()
            if not group:
                return False
            if group.startswith('#'):
                return False
            return group in groups
        if entry.startswith('+') or entry.startswith('#'):
            return False
        return bool(user and entry == user)

    for entry, negated in entries:
        if negated and matches(entry):
            return False
    return any(not negated and matches(entry) for entry, negated in entries)


def _current_hostnames(host=None):
    """Lower-cased host names used to match sudoers Host_List entries."""
    if host is not None:
        if isinstance(host, str):
            values = [host]
        else:
            values = list(host)
    else:
        values = []
        for getter in (socket.gethostname, platform.node, socket.getfqdn):
            try:
                value = getter()
            except Exception:
                continue
            if value:
                values.append(value)
    names = set()
    for value in values:
        text = str(value or '').strip().lower().rstrip('.')
        if text:
            names.add(text)
            if '.' in text:
                names.add(text.split('.', 1)[0])
    return names


def _sudoers_host_spec_matches(spec, hostnames):
    entries = []
    for raw in re.split(r'[,\s]+', str(spec or '')):
        entry = raw.strip()
        if not entry:
            continue
        negated = entry.startswith('!')
        if negated:
            entry = entry[1:].strip()
        entries.append((entry, negated))

    def matches(entry):
        if not entry:
            return False
        if entry.upper() == 'ALL':
            return True
        if entry.startswith(('%', '+', '#')):
            return False
        candidate = entry.lower().rstrip('.')
        if not candidate:
            return False
        for name in hostnames or ():
            hostname = str(name or '').strip().lower().rstrip('.')
            if not hostname:
                continue
            if candidate == hostname:
                return True
            # Accept FQDN/short-name matches in either direction.
            if '.' not in candidate and hostname.startswith(candidate + '.'):
                return True
            if '.' not in hostname and candidate.startswith(hostname + '.'):
                return True
        return False

    for entry, negated in entries:
        if negated and matches(entry):
            return False
    return any(not negated and matches(entry) for entry, negated in entries)


def _sudoers_parse_spec_prefix(item, runas_ok, nopasswd):
    """Strip leading Runas_Spec and Tag_Spec entries from one command spec."""
    while item.startswith('('):
        end = item.find(')')
        if end == -1:
            return None, runas_ok, nopasswd
        runas_spec = item[1:end]
        runas_ok = _sudoers_runas_is_root(runas_spec)
        item = item[end + 1:].strip()
    while True:
        match = re.match(r'^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$', item)
        if not match:
            break
        tag = match.group(1).upper()
        item = match.group(2).strip()
        if tag == 'NOPASSWD':
            nopasswd = True
        elif tag == 'PASSWD':
            nopasswd = False
    return item, runas_ok, nopasswd


def _sudoers_strip_comment(text):
    """Remove an unescaped ``#`` comment from a sudoers line."""
    text = str(text or '')
    for index, ch in enumerate(text):
        if ch != '#':
            continue
        backslashes = 0
        pos = index - 1
        while pos >= 0 and text[pos] == '\\':
            backslashes += 1
            pos -= 1
        if backslashes % 2 == 0:
            return text[:index]
    return text


def _sudoers_tokens_allow_helper(tokens, helper_path):
    if '#' in tokens:
        tokens = tokens[:tokens.index('#')]
    if tokens and tokens[0].lower().startswith(
            ('sha256:', 'sha224:', 'sha384:', 'sha512:')):
        tokens = tokens[1:]
    if not tokens or tokens[0] != helper_path:
        return False
    rest = tokens[1:]
    if rest:
        first = rest[0]
        if first not in ('*', ''):
            return False
        if first == '*' and any(tok != '*' for tok in rest[1:]):
            return False
    return True


def _sudoers_runas_is_root(spec):
    runas_user = str(spec or '').split(':', 1)[0].strip().lower()
    return runas_user in ('root', 'all', '0', '#0')


def _sudoers_commands_allow_helper(right, helper_path):
    nopasswd = False
    runas_ok = True
    right = _sudoers_strip_comment(right)
    for raw_item in str(right or '').split(','):
        item = raw_item.strip()
        if not item:
            continue
        item, runas_ok, nopasswd = _sudoers_parse_spec_prefix(
            item, runas_ok, nopasswd)
        if item is None:
            return False
        # Support multiple command specs separated by ``:`` (e.g.
        # ``NOPASSWD: /bin/true : /helper *``) in addition to commas.
        for part in re.split(r'\s+:\s*', item):
            part = part.strip()
            if not part:
                continue
            part, runas_ok, nopasswd = _sudoers_parse_spec_prefix(
                part, runas_ok, nopasswd)
            if part is None:
                return False
            try:
                tokens = shlex.split(part)
            except ValueError:
                tokens = part.split()
            if (nopasswd and runas_ok
                    and _sudoers_tokens_allow_helper(tokens, helper_path)):
                return True
    return False


def _sudoers_directive_line(line):
    first = (line.split(None, 1)[0] if line else '').lower()
    for directive in ('defaults', 'user_alias', 'host_alias',
                      'cmnd_alias', 'runas_alias'):
        if first == directive:
            return True
        if (first.startswith(directive)
                and len(first) > len(directive)
                and first[len(directive)] in ('@', '!', '#', ':', '/')):
            return True
    return False


def sudoers_text_ok(text, user=None, groups=None, helper_path=None, host=None):
    """Whether a sudoers text grants the current user the strict helper.

    Parses user/host and command specs instead of substring matching so
    comments or arguments containing the helper path cannot spoof a grant.
    A matching rule must also target this host (``ALL`` or the current
    hostname, including FQDN/short-name matches).
    """
    helper = helper_path or HID_DRIVER_HELPER_PATH
    if user is None:
        user = _current_user()
    if groups is None:
        groups = _current_groups(user)
    hostnames = _current_hostnames(host)
    for raw in _sudoers_lines(text):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('@'):
            continue
        line = _sudoers_strip_comment(line).strip()
        if not line or _sudoers_directive_line(line):
            continue
        if '=' not in line:
            continue
        left, right = line.split('=', 1)
        left = re.sub(r'\s*,\s*', ',', left.strip())
        left_tokens = left.split()
        if len(left_tokens) < 2:
            continue
        matched = False
        # Standard sudoers separates User_List from Host_List with
        # whitespace while commas (with optional surrounding spaces) join
        # list entries.  Also accept whitespace-separated list entries by
        # trying split points, so both ``alice ALL`` and ``alice bob ALL``
        # / ``alice host1 host2`` work unambiguously.
        for index in range(1, len(left_tokens)):
            user_spec = ','.join(left_tokens[:index])
            host_spec = ','.join(left_tokens[index:])
            if (_sudoers_user_spec_matches(user_spec, user, groups)
                    and _sudoers_host_spec_matches(host_spec, hostnames)):
                matched = True
                break
        if not matched:
            continue
        if _sudoers_commands_allow_helper(right, helper):
            return True
    return False


def _iter_sudo_list_specs(line):
    """Yield (runas_ok, nopasswd, negated, tokens) from one ``sudo -l`` line."""
    nopasswd = False
    runas_ok = True
    for raw_item in _sudoers_strip_comment(line).split(','):
        item = raw_item.strip()
        if not item:
            continue
        item, runas_ok, nopasswd = _sudoers_parse_spec_prefix(
            item, runas_ok, nopasswd)
        if item is None:
            return
        for part in re.split(r'\s+:\s*', item):
            part = part.strip()
            if not part:
                continue
            part, runas_ok, nopasswd = _sudoers_parse_spec_prefix(
                part, runas_ok, nopasswd)
            if part is None:
                return
            negated = False
            while part.startswith('!'):
                negated = not negated
                part = part[1:].strip()
            part, runas_ok, nopasswd = _sudoers_parse_spec_prefix(
                part, runas_ok, nopasswd)
            if part is None:
                return
            try:
                tokens = shlex.split(part)
            except ValueError:
                tokens = part.split()
            yield runas_ok, nopasswd, negated, tokens


def sudo_list_allows_helper(text, helper_path):
    """Whether ``sudo -n -l`` output grants NOPASSWD access to the helper.

    Command specs are evaluated in order so a trailing negation or PASSWD
    override wins, matching sudoers last-match semantics instead of returning
    True on the first positive entry.
    """
    merged = []
    pending = ''
    for raw in str(text or '').splitlines():
        line = raw.rstrip()
        if line.endswith('\\'):
            pending += line[:-1] + ' '
            continue
        merged.append(pending + line)
        pending = ''
    if pending:
        merged.append(pending)
    state = None
    for line in merged:
        line = line.strip()
        if not line:
            continue
        for runas_ok, nopasswd, negated, tokens in _iter_sudo_list_specs(line):
            if not tokens or tokens[0] != helper_path:
                continue
            if negated:
                state = False
            else:
                state = bool(
                    runas_ok and nopasswd
                    and _sudoers_tokens_allow_helper(tokens, helper_path))
    return bool(state)


def _run_sudo_list(probe_env, timeout):
    """Run the fixed ``sudo -n -l`` command and return stdout or None."""
    kwargs = dict(
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, timeout=timeout,
        env=probe_env, check=False)
    try:
        if _validate_privilege_tool('/usr/bin/sudo'):
            proc = subprocess.run(['/usr/bin/sudo', '-n', '-l'], **kwargs)
        elif _validate_privilege_tool('/bin/sudo'):
            proc = subprocess.run(['/bin/sudo', '-n', '-l'], **kwargs)
        elif _validate_privilege_tool('/usr/sbin/sudo'):
            proc = subprocess.run(['/usr/sbin/sudo', '-n', '-l'], **kwargs)
        elif _validate_privilege_tool('/usr/local/bin/sudo'):
            proc = subprocess.run(
                ['/usr/local/bin/sudo', '-n', '-l'], **kwargs)
        else:
            return None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if getattr(proc, 'returncode', 1) != 0:
        return None
    return getattr(proc, 'stdout', '')


def sudoers_runtime_ok(helper_path=None, *, timeout=2.0):
    """Probe the live sudo policy for a passwordless grant to the helper.

    ``/etc/sudoers.d`` is commonly unreadable to the desktop user, so a
    sudoers drop-in can be active even when diagnostics cannot read it.  Run
    ``sudo -n -l`` (read-only and non-interactive) and parse the NOPASSWD
    command list; when the helper is granted, existing permissions must not
    be reported as unverified.  Any failure returns False conservatively.
    """
    helper = (HID_DRIVER_HELPER_PATH if helper_path is None
              else str(helper_path)).strip()
    if not helper or not os.path.isabs(helper):
        return False
    probe_env = {'PATH': SAFE_PATH, 'LC_ALL': 'C', 'LANG': 'C'}
    output = _run_sudo_list(probe_env, max(0.1, float(timeout)))
    if output is None:
        return False
    return sudo_list_allows_helper(output, helper)


def sudoers_state(path, text_checker=None):
    """Return 'ok', 'missing', 'outdated' or 'unverified' for the drop-in."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return 'missing'
    except PermissionError:
        return 'unverified'
    except OSError:
        return 'missing'
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except PermissionError:
        return 'unverified'
    except OSError:
        return 'missing'
    checker = text_checker or sudoers_text_ok
    try:
        ok = bool(checker(text))
    except Exception:
        ok = False
    return 'ok' if ok else 'outdated'


# Root-owned state marker written by tools/setup_root.sh after a successful
# install.  It lets unprivileged processes confirm a sudoers drop-in that
# lives inside a root-only /etc/sudoers.d directory (0750 root:root) without
# weakening the actual-content check when the file is readable.
def _permissions_state_stat_safe(st):
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    if st.st_uid != 0:
        return False
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return False
    return True


def parse_permissions_state(text):
    """Parse the KEY=VALUE state marker; return dict or None if malformed."""
    data = {}
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if '=' not in line:
            return None
        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip()
        if not key or key in data:
            return None
        if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in key + value):
            return None
        data[key] = value
    return data or None


def read_permissions_state(path=None):
    """Read and validate the root-owned permissions state marker.

    Returns the parsed mapping only when the marker is a regular file owned
    by root with no group/other write permission (validated both on lstat and
    on the opened file descriptor).  Any failure returns None so callers fall
    back conservatively to 'unverified'.
    """
    path = PERMISSIONS_STATE_PATH if path is None else path
    try:
        lst = os.lstat(path)
    except OSError:
        return None
    if not _permissions_state_stat_safe(lst):
        return None
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            if not _permissions_state_stat_safe(st):
                return None
            content = f.read(4097)
    except OSError:
        return None
    if len(content) > 4096:
        return None
    return parse_permissions_state(content.decode('utf-8', errors='replace'))


def _expected_permissions_state(rule, perms_helper, hid_helper, sudoers):
    return {
        'FORMAT': str(PERMISSIONS_STATE_VERSION),
        'UDEV_RULE_VERSION': str(UDEV_RULE_VERSION),
        'UDEV_RULE': str(rule),
        'PERMS_HELPER': str(perms_helper),
        'HID_DRIVER_HELPER': str(hid_helper),
        'SUDOERS': str(sudoers),
    }


def permissions_state_matches(data, *, rule_path=None, perms_helper_path=None,
                              hid_driver_helper_path=None, sudoers_path=None):
    """Whether a parsed state marker matches the current format and paths."""
    if not isinstance(data, dict):
        return False
    rule = UDEV_RULE_PATH if rule_path is None else rule_path
    perms_helper = (PERMS_HELPER_PATH if perms_helper_path is None
                    else perms_helper_path)
    hid_helper = (HID_DRIVER_HELPER_PATH
                  if hid_driver_helper_path is None
                  else hid_driver_helper_path)
    sudoers = SUDOERS_PATH if sudoers_path is None else sudoers_path
    return data == _expected_permissions_state(
        rule, perms_helper, hid_helper, sudoers)


def permissions_state_valid(path=None, *, rule_path=None,
                            perms_helper_path=None,
                            hid_driver_helper_path=None, sudoers_path=None):
    return permissions_state_matches(
        read_permissions_state(path),
        rule_path=rule_path,
        perms_helper_path=perms_helper_path,
        hid_driver_helper_path=hid_driver_helper_path,
        sudoers_path=sudoers_path)


def permission_setup_status(*, rule_path=None, perms_helper_path=None,
                            hid_driver_helper_path=None, sudoers_path=None,
                            vhci_attrs=None, sudoers_state_fn=None,
                            sudoers_runtime_checker=None,
                            udev_rule_checker=None, state_path=None):
    """Check every component installed by setup_root for permissions.

    Returns ``{'ok': bool, 'missing': [...], 'outdated': [...],
    'unverified': [...], 'state_confirmed': [...],
    'runtime_confirmed': [...]}``.  ``state_confirmed`` lists components
    that could not be read directly but were confirmed by the root-owned
    state marker written by setup_root.sh.  ``runtime_confirmed`` lists
    components confirmed by probing the live sudo policy (for example when
    an older install has no state marker yet).
    """
    rule = UDEV_RULE_PATH if rule_path is None else rule_path
    perms_helper = (PERMS_HELPER_PATH if perms_helper_path is None
                    else perms_helper_path)
    hid_helper = (HID_DRIVER_HELPER_PATH
                  if hid_driver_helper_path is None
                  else hid_driver_helper_path)
    sudoers = SUDOERS_PATH if sudoers_path is None else sudoers_path
    missing = []
    outdated = []
    unverified = []
    state_confirmed = []
    runtime_confirmed = []
    if not os.path.isfile(rule):
        missing.append('udev 规则')
    else:
        checker = udev_rule_checker or udev_rule_is_current
        if not checker(rule):
            outdated.append('udev 规则')
    if not os.path.isfile(perms_helper):
        missing.append('权限 helper')
    if not os.path.isfile(hid_helper):
        missing.append('驱动 helper')
    if sudoers_state_fn is None:
        helper_for_check = hid_helper

        def state_fn(path):
            return sudoers_state(
                path,
                text_checker=lambda text: sudoers_text_ok(
                    text, helper_path=helper_for_check))
    else:
        state_fn = sudoers_state_fn
    try:
        sudoers_value = state_fn(sudoers)
    except Exception:
        sudoers_value = 'unverified'
    if sudoers_value == 'missing':
        missing.append('sudoers')
    elif sudoers_value == 'outdated':
        outdated.append('sudoers')
    elif sudoers_value == 'unverified':
        marker_path = (PERMISSIONS_STATE_PATH if state_path is None
                       else state_path)
        marker = None
        try:
            marker = read_permissions_state(marker_path)
        except Exception:
            marker = None
        if permissions_state_matches(
                marker,
                rule_path=rule,
                perms_helper_path=perms_helper,
                hid_driver_helper_path=hid_helper,
                sudoers_path=sudoers):
            state_confirmed.append('sudoers')
        else:
            checker = (sudoers_runtime_ok if sudoers_runtime_checker is None
                       else sudoers_runtime_checker)
            try:
                confirmed = bool(checker(hid_helper))
            except Exception:
                confirmed = False
            if confirmed:
                runtime_confirmed.append('sudoers')
            else:
                unverified.append('sudoers')
    if vhci_attrs is None:
        attrs = sorted(set(
            glob.glob('/sys/devices/platform/vhci_hcd.*/attach')
            + glob.glob('/sys/devices/platform/vhci_hcd.*/detach')))
    else:
        attrs = [str(a) for a in vhci_attrs]
    existing = [a for a in attrs if os.path.exists(a)]
    if existing and not all(os.access(a, os.W_OK) for a in existing):
        missing.append('vhci 权限')
    return {
        'ok': not missing and not outdated and not unverified,
        'missing': missing,
        'outdated': outdated,
        'unverified': unverified,
        'state_confirmed': state_confirmed,
        'runtime_confirmed': runtime_confirmed,
    }


def permission_setup_needed(udev_rule=None, helper=None, vhci_attrs=None, *,
                            rule_path=None, helper_path=None,
                            udev_rule_path=None, perms_helper_path=None,
                            vhci=None, hid_helper=None,
                            hid_driver_helper_path=None, hid_helper_path=None,
                            sudoers=None, sudoers_path=None,
                            state_path=None):
    if udev_rule is None:
        udev_rule = rule_path if rule_path is not None else udev_rule_path
    if helper is None:
        helper = (helper_path if helper_path is not None
                  else perms_helper_path)
    if vhci_attrs is None:
        vhci_attrs = vhci
    if hid_driver_helper_path is None:
        hid_driver_helper_path = (hid_helper if hid_helper is not None
                                  else hid_helper_path)
    if sudoers_path is None:
        sudoers_path = sudoers
    rule = udev_rule if udev_rule is not None else UDEV_RULE_PATH
    helper_file = helper if helper is not None else PERMS_HELPER_PATH
    if rule is None or helper_file is None:
        return True
    status = permission_setup_status(
        rule_path=rule,
        perms_helper_path=helper_file,
        hid_driver_helper_path=hid_driver_helper_path,
        sudoers_path=sudoers_path,
        vhci_attrs=vhci_attrs,
        state_path=state_path)
    return not status['ok']


def prompt_marker_path(env=None):
    env = _env(env)
    return _safe_child(
        _config_home(env), 'ds5hub-linux', PROMPT_MARKER_NAME)


def legacy_prompt_marker_path(env=None):
    env = _env(env)
    return _safe_child(
        _config_home(env), LEGACY_CONFIG_DIR_NAME, PROMPT_MARKER_NAME)


def _prompt_marker_current(path, expected=PROMPT_MARKER_CONTENT):
    try:
        with open(path, 'rb') as f:
            content = f.read(128)
    except OSError:
        return False
    return content.strip() == expected.strip()


def mark_prompted(env=None):
    path = prompt_marker_path(env)
    try:
        _write_if_changed(path, PROMPT_MARKER_CONTENT, mode=0o644)
        return True
    except OSError:
        return False


def first_run_marker_path():
    return _safe_child(
        _config_home(os.environ), 'ds5hub-linux', FIRST_RUN_MARKER_NAME)


def legacy_first_run_marker_path():
    return _safe_child(
        _config_home(os.environ), LEGACY_CONFIG_DIR_NAME,
        FIRST_RUN_MARKER_NAME)


def first_run_prompted():
    """Whether the one-time first-run welcome/reminder was already shown."""
    marker = first_run_marker_path()
    if os.path.exists(marker) and _prompt_marker_current(
            marker, FIRST_RUN_MARKER_CONTENT):
        return True
    # Existing users who already handled the old permission prompt must not
    # be treated as brand-new users after upgrading.  Check both the old
    # dualsense-linux config directory and the current prompt marker.
    legacy = legacy_prompt_marker_path()
    if os.path.exists(legacy) and _prompt_marker_current(legacy):
        return True
    legacy_first = legacy_first_run_marker_path()
    if os.path.exists(legacy_first) and _prompt_marker_current(
            legacy_first, FIRST_RUN_MARKER_CONTENT):
        return True
    current_prompt = prompt_marker_path()
    return os.path.exists(current_prompt) and _prompt_marker_current(
        current_prompt)


def mark_first_run_prompted():
    path = first_run_marker_path()
    try:
        _write_if_changed(path, FIRST_RUN_MARKER_CONTENT, mode=0o644)
        return True
    except OSError:
        return False


def should_show_first_run_prompt():
    """Show the first-run reminder once on the first graphical AppImage launch.

    Permission status is intentionally not checked here: whether setup is
    complete is reported continuously in the UI diagnostics/warning badge.
    """
    env = os.environ
    if not is_appimage(env):
        return False
    if not (env.get('DISPLAY') or env.get('WAYLAND_DISPLAY')):
        return False
    return not first_run_prompted()


def should_prompt_setup():
    """True when the one-time setup prompt has not been shown/dismissed.

    Callers are responsible for checking AppImage mode (the App UI checks
    ``is_appimage()`` and ``permission_setup_needed()`` separately).
    """
    marker = prompt_marker_path()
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
    appdir = _own_appdir(env)
    if appdir:
        candidate = os.path.join(
            appdir, 'usr', 'share', 'ds5hub-linux', 'tools',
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
    """Validate a pkexec/sudo candidate resolved from the fixed SAFE_PATH.

    Symlink candidates are allowed only when ``os.path.realpath`` resolves
    them to an absolute, root-owned, non-group/other-writable executable
    regular file.  A resolved path that is itself a symlink (e.g. a swap
    race) or a non-regular file is rejected.
    """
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


def _privilege_tool_command(tool, extra_args=None):
    command = [tool, '/bin/sh', '-s', '--']
    if extra_args:
        command.extend(str(arg) for arg in extra_args)
    return command


def _privilege_candidates(extra_args=None):
    """Return all validated elevation commands in preference order."""
    candidates = []
    for name in ('pkexec', 'sudo'):
        candidate = _which(name, path=SAFE_PATH)
        if not candidate:
            continue
        validated = _validate_privilege_tool(candidate)
        if not validated:
            continue
        candidates.append(
            (_privilege_tool_command(validated, extra_args), validated))
    return candidates


def _privilege_command(extra_args=None):
    candidates = _privilege_candidates(extra_args)
    if not candidates:
        return None, None
    return candidates[0]


_active_setup_lock = threading.Lock()
_active_setup_proc = None
_active_setup_cancelled = False


def _reset_setup_cancellation():
    global _active_setup_cancelled
    with _active_setup_lock:
        if _active_setup_proc is None:
            _active_setup_cancelled = False


def _register_active_setup(proc):
    global _active_setup_proc
    with _active_setup_lock:
        _active_setup_proc = proc


def _unregister_active_setup(proc):
    global _active_setup_proc
    with _active_setup_lock:
        if _active_setup_proc is proc:
            _active_setup_proc = None


def _setup_was_cancelled():
    with _active_setup_lock:
        return _active_setup_cancelled


def _process_group_alive(pgid):
    if not isinstance(pgid, int) or pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _signal_process_group(pgid, signum):
    if not isinstance(pgid, int) or pgid <= 0:
        return
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _wait_process_group_gone(pgid, timeout):
    if timeout is None or timeout <= 0:
        return
    deadline = time.monotonic() + timeout
    while _process_group_alive(pgid):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.01, remaining))


def _close_process_streams(proc):
    for name in ('stdin', 'stdout', 'stderr'):
        stream = getattr(proc, name, None)
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def cancel_active_setup():
    """Cancel the currently running root setup/uninstall subprocess.

    Safe to call from the UI/main thread at any time, including when no
    privileged operation is active (returns False).  Sends SIGTERM to the
    active process group, waits at most a short grace period (bounded well
    below one second), escalates to SIGKILL if needed, and reaps the child.
    Idempotent: the active handle is detached before signalling so repeated
    or concurrent calls do not signal again.  Returns True when an active
    operation was cancelled.
    """
    global _active_setup_proc, _active_setup_cancelled
    with _active_setup_lock:
        proc = _active_setup_proc
        if proc is None:
            return False
        _active_setup_proc = None
        _active_setup_cancelled = True
    _terminate_process_group(
        proc, grace=SETUP_CANCEL_GRACE, close_streams=False)
    return True


def _resolve_setup_timeout(timeout, env):
    def _parse(value):
        if value is None:
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(parsed) or parsed <= 0:
            return None
        return parsed

    if timeout is None:
        raw = (env.get('DS5_SETUP_TIMEOUT') or '').strip()
        parsed = _parse(raw) if raw else None
        return parsed if parsed is not None else float(SETUP_ROOT_TIMEOUT)
    parsed = _parse(timeout)
    return parsed if parsed is not None else float(SETUP_ROOT_TIMEOUT)


def _terminate_process_group(proc, grace=None, *, close_streams=True):
    """Terminate ``proc`` and its whole session/process group.

    The child is started with ``start_new_session=True`` so sudo/pkexec and
    any root helper children share its process group.  Send SIGTERM first,
    wait up to ``grace`` seconds, then escalate to SIGKILL and reap the child.
    If the direct child exits on SIGTERM while a grandchild ignores SIGTERM,
    the surviving process group members are detected and SIGKILLed too.
    """
    grace = SETUP_ROOT_KILL_GRACE if grace is None else grace
    pid = getattr(proc, 'pid', None)
    valid_pid = isinstance(pid, int) and pid > 0
    if valid_pid:
        _signal_process_group(pid, signal.SIGTERM)
    timed_out = False
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        timed_out = True
    except OSError:
        pass
    # Only probe the process group when the direct child exited on SIGTERM;
    # on timeout we already escalate to SIGKILL unconditionally.
    group_alive = (not timed_out and valid_pid
                   and _process_group_alive(pid))
    if timed_out or group_alive:
        if valid_pid:
            _signal_process_group(pid, signal.SIGKILL)
        if timed_out:
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=grace)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass
        else:
            # The direct child is already reaped; confirm the SIGKILL
            # cleared any grandchildren still in its process group.
            _wait_process_group_gone(pid, min(max(float(grace), 0.0), 0.5))
    if close_streams:
        _close_process_streams(proc)


def _format_privilege_failure(tool, returncode, stdout, stderr):
    output = ((stderr or '') + '\n' + (stdout or '')).strip()
    if len(output) > 400:
        output = output[-400:]
    if returncode in (126, 127):
        message = f'未获得管理员授权或无法运行 {tool}（退出码 {returncode}）。'
    else:
        message = f'系统权限配置失败（退出码 {returncode}）。'
    if output:
        message += '\n' + output
    return message


def run_setup_root(extra_args=None, *, script_path=None, env=None,
                   timeout=None):
    """Run setup_root.sh as root via pkexec (preferred) or sudo.

    The script contents are read and validated by this unprivileged process
    and piped over stdin, so root never opens a user-writable path.
    Validated candidates are tried in order (pkexec then sudo); a failing
    front-end falls back to the next validated one at most once each.
    Returns ``(ok, message)``.
    """
    env = _env(env)
    path = _setup_script_path(env, script_path=script_path)
    if not path:
        return False, '未找到 root 初始化脚本 setup_root.sh'
    content, error = _read_valid_setup_script(path)
    if error:
        return False, error

    candidates = _privilege_candidates(extra_args)
    if not candidates:
        return False, '未找到 pkexec 或 sudo，无法请求管理员权限'

    child_env = _clean_host_env(env, fixed_path=True)
    run_timeout = _resolve_setup_timeout(timeout, env)
    _reset_setup_cancellation()
    failures = []
    for command, tool in candidates:
        if _setup_was_cancelled():
            return False, '系统权限操作已取消。'
        try:
            proc = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=child_env,
                start_new_session=True)
        except OSError as exc:
            failures.append((tool, f'无法执行 {tool}: {exc}'))
            continue
        except Exception as exc:
            failures.append((tool, f'执行 {tool} 失败: {exc}'))
            continue
        _register_active_setup(proc)
        try:
            try:
                stdout, stderr = proc.communicate(
                    input=content, timeout=run_timeout)
            except subprocess.TimeoutExpired:
                _terminate_process_group(proc)
                if _setup_was_cancelled():
                    return False, f'{tool} 系统权限操作已取消。'
                return False, (
                    f'{tool} 执行超时（超过 {run_timeout:g} 秒），'
                    '已终止进程组并中止系统权限操作。'
                    '请确认授权对话框未卡住后重试。')
            except Exception as exc:
                if _setup_was_cancelled():
                    _terminate_process_group(
                        proc, grace=SETUP_CANCEL_GRACE)
                    return False, f'{tool} 系统权限操作已取消。'
                _terminate_process_group(proc)
                failures.append((tool, f'执行 {tool} 失败: {exc}'))
                continue
        finally:
            _unregister_active_setup(proc)
            _close_process_streams(proc)

        if _setup_was_cancelled():
            return False, f'{tool} 系统权限操作已取消。'
        if isinstance(stdout, bytes):
            stdout = stdout.decode('utf-8', errors='replace')
        if isinstance(stderr, bytes):
            stderr = stderr.decode('utf-8', errors='replace')
        returncode = getattr(proc, 'returncode', None)
        if returncode == 0:
            if failures:
                return True, (
                    f'系统权限配置完成（已回退使用 {tool}）。')
            return True, '系统权限配置完成。'
        failures.append(
            (tool, _format_privilege_failure(
                tool, returncode, stdout, stderr)))

    if not failures:
        return False, '未找到 pkexec 或 sudo，无法请求管理员权限'
    if len(failures) == 1:
        return False, failures[0][1]
    lines = ['系统权限配置失败（已尝试全部已验证的提权工具）:']
    for failed_tool, message in failures:
        lines.append(f'- {failed_tool}: {message}')
    return False, '\n'.join(lines)


def run_uninstall_system():
    return run_setup_root(['--uninstall'])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser():
    parser = argparse.ArgumentParser(
        prog='python3 -m ds5.appimage',
        description='DS5Hub Linux AppImage 桌面集成与系统权限配置。')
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
