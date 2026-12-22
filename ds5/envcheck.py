"""Environment checks for DualSense Linux (source and AppImage modes).

This module intentionally uses only the Python standard library so it can be
run both from a source checkout and by the AppImage AppRun with ``python -s``:

    python3 -m ds5.envcheck [--mode auto|source|appimage|appdir] [--json]

It never installs packages or changes the system.  Missing items are reported
with distro-specific install commands that the user can run manually.
"""
from __future__ import annotations

import argparse
import ctypes.util
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .audio_probe import host_env, probe_audio

MIN_PYTHON = (3, 10)
SUPPORTED_ARCHES = ('x86_64', 'aarch64')
BUNDLE_MODES = ('appimage', 'appdir')
BUNDLE_PYTHON_TIMEOUT = 10

OK = 'ok'
MISSING = 'missing'
WARNING = 'warning'
STATUS_LABELS = {OK: 'OK', MISSING: '缺少', WARNING: '警告'}

GROUP_LABELS = {
    'system': '系统与运行时',
    'libraries': '运行库',
    'commands': '外部命令',
    'audio': '音频后端（自动探测）',
    'kernel': '内核与系统权限',
    'session': '桌面会话（可选）',
}

OS_RELEASE_PATH = '/etc/os-release'
SYS_MODULE_DIR = '/sys/module'
MODULES_DIR = '/lib/modules'
UDEV_RULE_PATH = '/etc/udev/rules.d/60-dualsense-linux-perms.rules'
PERMS_HELPER_PATH = '/usr/local/libexec/dualsense-linux-perms.sh'
# Keep these paths in sync with ds5.appimage (imported lazily by
# _permission_setup_status to avoid a module-level import cycle).
HID_DRIVER_HELPER_PATH = '/usr/local/libexec/dualsense-linux-hid-driver'
SUDOERS_PATH = '/etc/sudoers.d/dualsense-linux-hid-driver'
PERMISSIONS_STATE_PATH = '/var/lib/dualsense-linux/permissions-state'
UDEV_RULE_VERSION = 4
UDEV_RULE_VERSION_MARKER = f'# dualsense-linux-perms-rule-version={UDEV_RULE_VERSION}'

# Package names for the current (or an older) dependency.  Ubuntu 22.04 is
# the compatibility baseline; package names for other families follow the
# project's docs/install-from-source.md.
PACKAGE_MAP = {
    'python': {
        'debian': ['python3'],
        'fedora': ['python3'],
        'arch': ['python'],
        'suse': ['python3'],
    },
    'gi': {
        'debian': ['python3-gi'],
        'fedora': ['python3-gobject'],
        'arch': ['python-gobject'],
        'suse': ['python3-gobject'],
    },
    'gtk4': {
        'debian': ['gir1.2-gtk-4.0'],
        'fedora': ['gtk4'],
        'arch': ['gtk4'],
        'suse': ['typelib-1_0-Gtk-4_0'],
    },
    'adw1': {
        'debian': ['gir1.2-adw-1'],
        'fedora': ['libadwaita'],
        'arch': ['libadwaita'],
        'suse': ['typelib-1_0-Adw-1'],
    },
    'gdkpixbuf': {
        'debian': ['gir1.2-gdkpixbuf-2.0'],
        'fedora': ['gdk-pixbuf2'],
        'arch': ['gdk-pixbuf2'],
        'suse': ['typelib-1_0-GdkPixbuf-2_0'],
    },
    'numpy': {
        'debian': ['python3-numpy'],
        'fedora': ['python3-numpy'],
        'arch': ['python-numpy'],
        'suse': ['python3-numpy'],
    },
    'scipy': {
        'debian': ['python3-scipy'],
        'fedora': ['python3-scipy'],
        'arch': ['python-scipy'],
        'suse': ['python3-scipy'],
    },
    'libgtk4': {
        'debian': ['libgtk-4-1'],
        'fedora': ['gtk4'],
        'arch': ['gtk4'],
        'suse': ['libgtk-4-1'],
    },
    'libadwaita': {
        'debian': ['libadwaita-1-0'],
        'fedora': ['libadwaita'],
        'arch': ['libadwaita'],
        'suse': ['libadwaita-1-0'],
    },
    'libgdkpixbuf': {
        'debian': ['libgdk-pixbuf-2.0-0'],
        'fedora': ['gdk-pixbuf2'],
        'arch': ['gdk-pixbuf2'],
        'suse': ['libgdk_pixbuf-2_0-0'],
    },
    'libasound': {
        'debian': ['libasound2'],
        'fedora': ['alsa-lib'],
        'arch': ['alsa-lib'],
        'suse': ['libasound2'],
    },
    'libopus': {
        'debian': ['libopus0'],
        'fedora': ['opus'],
        'arch': ['opus'],
        'suse': ['libopus0'],
    },
    'librnnoise': {
        # Ubuntu 22.04 has no librnnoise package; keep this optional item
        # without suggesting a package that may not exist in the repo.
        'debian': [],
        'fedora': ['rnnoise'],
        'arch': ['rnnoise'],
        'suse': ['librnnoise0'],
    },
    'pactl': {
        'debian': ['pulseaudio-utils'],
        'fedora': ['pulseaudio-utils'],
        'arch': ['libpulse'],
        'suse': ['pulseaudio-utils'],
    },
    'parec': {
        'debian': ['pulseaudio-utils'],
        'fedora': ['pulseaudio-utils'],
        'arch': ['libpulse'],
        'suse': ['pulseaudio-utils'],
    },
    'pacat': {
        'debian': ['pulseaudio-utils'],
        'fedora': ['pulseaudio-utils'],
        'arch': ['libpulse'],
        'suse': ['pulseaudio-utils'],
    },
    'pw_cli': {
        'debian': ['pipewire-bin'],
        'fedora': ['pipewire', 'pipewire-utils'],
        'arch': ['pipewire'],
        'suse': ['pipewire-tools'],
    },
    'pw_dump': {
        'debian': ['pipewire-bin'],
        'fedora': ['pipewire', 'pipewire-utils'],
        'arch': ['pipewire'],
        'suse': ['pipewire-tools'],
    },
    'pw_cat': {
        'debian': ['pipewire-bin'],
        'fedora': ['pipewire', 'pipewire-utils'],
        'arch': ['pipewire-audio'],
        'suse': ['pipewire-tools'],
    },
    'modprobe': {
        'debian': ['kmod'],
        'fedora': ['kmod'],
        'arch': ['kmod'],
        'suse': ['kmod'],
    },
    'vhci_hcd': {
        'debian': ['linux-modules-extra-$(uname -r)'],
        'fedora': ['kernel-modules-extra'],
        'arch': ['linux'],
        'suse': ['kernel-default-extra'],
    },
    'hid_playstation': {
        'debian': ['linux-modules-extra-$(uname -r)'],
        'fedora': ['kernel-modules-extra'],
        'arch': ['linux'],
        'suse': ['kernel-default-extra'],
    },
    'hid_generic': {
        'debian': ['linux-modules-extra-$(uname -r)'],
        'fedora': ['kernel-modules-extra'],
        'arch': ['linux'],
        'suse': ['kernel-default-extra'],
    },
    'snd_usb_audio': {
        'debian': ['linux-modules-$(uname -r)'],
        'fedora': ['kernel-modules'],
        'arch': ['linux'],
        'suse': ['kernel-default'],
    },
    'bluez': {
        'debian': ['bluez'],
        'fedora': ['bluez'],
        'arch': ['bluez'],
        'suse': ['bluez'],
    },
}

PACKAGE_MANAGERS = {
    'debian': 'sudo apt install -y',
    'fedora': 'sudo dnf install -y',
    'arch': 'sudo pacman -S --needed',
    'suse': 'sudo zypper install -y',
}

LIBRARY_LOOKUP = {
    'libgtk-4.so.1': 'gtk-4',
    'libadwaita-1.so.0': 'adwaita-1',
    'libgdk_pixbuf-2.0.so.0': 'gdk_pixbuf-2.0',
    'libasound.so.2': 'asound',
    'libopus.so.0': 'opus',
    'librnnoise.so.0': 'rnnoise',
}

_IMPORT_PROBE = r'''
import json
import sys

result = {}
try:
    import gi
    result['gi'] = {'ok': True}
except Exception as exc:
    result['gi'] = {'ok': False, 'error': '%s: %s' % (type(exc).__name__, exc)}
    gi = None

for key, name, version in (
        ('gtk4', 'Gtk', '4.0'),
        ('adw1', 'Adw', '1'),
        ('gdkpixbuf', 'GdkPixbuf', '2.0')):
    if gi is None:
        result[key] = {'ok': False, 'error': 'gi is not importable'}
        continue
    try:
        gi.require_version(name, version)
        module = __import__('gi.repository.' + name, fromlist=['*'])
        ver = ''
        try:
            ver = str(getattr(module, '__version__', '') or '')
        except Exception:
            ver = ''
        result[key] = {'ok': True, 'version': ver}
    except Exception as exc:
        result[key] = {
            'ok': False,
            'error': '%s: %s' % (type(exc).__name__, exc),
        }

for key, name in (('numpy', 'numpy'), ('scipy', 'scipy')):
    try:
        module = __import__(name)
        if key == 'scipy':
            # The top-level import can succeed while runtime submodules fail
            # (e.g. a dangling scipy/_lib/decorator.py link breaks
            # scipy.signal).
            __import__('scipy.signal')
            __import__('scipy.ndimage')
        result[key] = {
            'ok': True,
            'version': str(getattr(module, '__version__', '') or ''),
        }
    except Exception as exc:
        result[key] = {
            'ok': False,
            'error': '%s: %s' % (type(exc).__name__, exc),
        }

sys.stdout.write(json.dumps(result))
'''


# ---------------------------------------------------------------------------
# Small testable wrappers
# ---------------------------------------------------------------------------
def which(name):
    return shutil.which(name)


def find_library(soname):
    short = LIBRARY_LOOKUP.get(soname, soname)
    try:
        found = ctypes.util.find_library(short)
    except Exception:
        found = None
    return found or None


def run_command(args, timeout=10, env=None, input=None):
    return subprocess.run(
        args, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=timeout, env=env)


# ---------------------------------------------------------------------------
# Mode and distro detection
# ---------------------------------------------------------------------------
def _package_dir(package_path=None):
    if package_path is not None:
        path = Path(package_path).resolve()
        # Accept either the ds5 package directory or the repository/AppDir
        # share root containing ds5/.
        if path.name == 'ds5':
            return path
        if (path / 'ds5').is_dir():
            return path / 'ds5'
        return path
    return Path(__file__).resolve().parent


def _appdir_from_layout(pkg_dir):
    parent = pkg_dir.parent
    # AppDir root containing AppRun next to the package tree.
    if (parent / 'AppRun').is_file():
        return parent
    # <appdir>/usr/share/dualsense-linux/ds5
    if (parent.name == 'dualsense-linux'
            and parent.parent.name == 'share'
            and parent.parent.parent.name == 'usr'):
        appdir = parent.parent.parent.parent
        if (appdir / 'AppRun').is_file():
            return appdir
    return None


def _is_appdir_layout(pkg_dir):
    return _appdir_from_layout(pkg_dir) is not None


def _env_appdir_matches_package(env, package_path=None):
    """Whether APPDIR is exactly this checkout/bundle root, not a parent dir.

    APPIMAGE/APPDIR are inherited by child processes of other AppImages (for
    example an editor running this checkout from its terminal).  Trust the
    variables only when APPDIR is the exact bundle root containing the
    package tree (and has the AppRun bundle marker).
    """
    appdir = (env.get('APPDIR') or '').strip()
    if not appdir or not os.path.isabs(appdir):
        return False
    try:
        app_real = os.path.realpath(appdir)
        pkg_real = os.path.realpath(_package_dir(package_path))
        if app_real == os.path.sep:
            return False
        if not os.path.isfile(os.path.join(app_real, 'AppRun')):
            return False
        if pkg_real == os.path.join(app_real, 'ds5'):
            return True
        expected = os.path.join(
            app_real, 'usr', 'share', 'dualsense-linux', 'ds5')
        return pkg_real == expected
    except (OSError, ValueError):
        return False


def _env_appimage_trusted(env, package_path=None):
    """Return APPIMAGE only when it belongs to this trusted bundle env."""
    appimage_path = (env.get('APPIMAGE') or '').strip()
    if not appimage_path:
        return ''
    if (env.get('DS5_APPIMAGE_RUNTIME') or '').strip() == '0':
        return ''
    if not _env_appdir_matches_package(env, package_path):
        return ''
    return appimage_path


def detect_mode(mode='auto', env=None, package_path=None):
    if mode in ('source', 'appimage', 'appdir'):
        return mode
    env = os.environ if env is None else env
    if _env_appimage_trusted(env, package_path):
        return 'appimage'
    if _env_appdir_matches_package(env, package_path):
        # APPDIR alone is a tar.gz/extracted AppDir, not a real AppImage
        # runtime (see ds5.appimage.is_appimage()).
        return 'appdir'
    if _is_appdir_layout(_package_dir(package_path)):
        return 'appdir'
    return 'source'


def detect_appdir(env=None, package_path=None, *, verify_env=False):
    env = os.environ if env is None else env
    appdir = (env.get('APPDIR') or '').strip()
    if appdir and (not verify_env or _env_appdir_matches_package(
            env, package_path)):
        return Path(appdir)
    return _appdir_from_layout(_package_dir(package_path))


def parse_os_release_text(text):
    data = {}
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key:
            data[key] = value
    return data


def _family_for_id(value):
    value = (value or '').lower()
    if value in (
            'ubuntu', 'debian', 'linuxmint', 'pop', 'kali', 'raspbian',
            'elementary', 'zorin', 'devuan', 'deepin', 'mx'):
        return 'debian'
    if value in (
            'fedora', 'rhel', 'centos', 'rocky', 'almalinux', 'ol',
            'oracle', 'nobara'):
        return 'fedora'
    if value in (
            'arch', 'manjaro', 'endeavouros', 'cachyos', 'garuda',
            'artix', 'arcolinux'):
        return 'arch'
    if value in (
            'opensuse', 'opensuse-leap', 'opensuse-tumbleweed',
            'opensuse-microos', 'sles', 'sled', 'suse'):
        return 'suse'
    return None


def identify_distro(data):
    data = data or {}
    distro_id = (data.get('ID') or '').strip().lower()
    id_like = [p for p in (data.get('ID_LIKE') or '').lower().split() if p]
    family = _family_for_id(distro_id)
    if family is None:
        for token in id_like:
            family = _family_for_id(token)
            if family:
                break
    if family is None:
        family = 'unknown'
    pretty = (data.get('PRETTY_NAME') or data.get('NAME')
              or distro_id or '未知 Linux')
    return {
        'id': distro_id or 'unknown',
        'name': data.get('NAME') or pretty,
        'pretty_name': pretty,
        'version_id': data.get('VERSION_ID') or '',
        'id_like': id_like,
        'family': family,
    }


def detect_distro(os_release_path=None):
    candidates = ([os_release_path] if os_release_path is not None
                  else [OS_RELEASE_PATH, '/usr/lib/os-release'])
    for candidate in candidates:
        try:
            with open(candidate, encoding='utf-8') as f:
                data = parse_os_release_text(f.read())
            if data:
                return identify_distro(data)
        except OSError:
            continue
    return identify_distro({})


def packages_for(item_id, family):
    return list(PACKAGE_MAP.get(item_id, {}).get(family, []))


def _dedupe(items):
    result = []
    for item in items:
        if item and item not in result:
            result.append(item)
    return result


def install_command(family, packages):
    packages = _dedupe(packages)
    if not packages:
        return None
    prefix = PACKAGE_MANAGERS.get(family)
    if prefix:
        return prefix + ' ' + ' '.join(packages)
    return '请手动安装以下软件包: ' + ' '.join(packages)


# ---------------------------------------------------------------------------
# Userland import probe (isolated subprocess)
# ---------------------------------------------------------------------------
def _repo_venv_site_dirs():
    """Matching-version site-packages in the repo's optional .venv.

    The source launchers (ds5ui/ds5ctl) add these directories so a system
    PyGObject can be combined with numpy/scipy installed in .venv.
    """
    repo_root = Path(__file__).resolve().parent.parent
    version = f'{sys.version_info[0]}.{sys.version_info[1]}'
    dirs = []
    for base in (repo_root / '.venv' / 'lib',
                 repo_root / '.venv' / 'lib64'):
        site = base / f'python{version}' / 'site-packages'
        if site.is_dir():
            dirs.append(str(site))
    return dirs


def _with_venv_pythonpath(env):
    venv_sites = _repo_venv_site_dirs()
    if not venv_sites:
        return env
    existing = env.get('PYTHONPATH')
    if existing:
        venv_sites = list(venv_sites) + [existing]
    env['PYTHONPATH'] = ':'.join(venv_sites)
    return env


def _source_probe_env(env=None):
    """Build a source-mode probe env from ``env`` without leaking os.environ."""
    base = dict(os.environ if env is None else env)
    if not base.get('PATH'):
        base['PATH'] = os.environ.get('PATH') or os.defpath
    return _with_venv_pythonpath(base)


def _failed_probe(error):
    keys = ('gi', 'gtk4', 'adw1', 'gdkpixbuf', 'numpy', 'scipy')
    return {key: {'ok': False, 'error': error} for key in keys}


def probe_imports(python=None, env=None, timeout=30):
    python = python or sys.executable or which('python3') or 'python3'
    if env is None and _repo_venv_site_dirs():
        env = _source_probe_env()
    effective_env = os.environ if env is None else env
    isolate = str(effective_env.get('PYTHONNOUSERSITE') or '').strip() not in (
        '', '0')
    args = [python]
    if isolate:
        args.append('-s')
    args.extend(['-c', _IMPORT_PROBE])
    try:
        proc = run_command(args, timeout=timeout, env=env)
    except Exception as exc:
        return _failed_probe(f'{type(exc).__name__}: {exc}')
    output = (proc.stdout or '').strip()
    data = None
    try:
        data = json.loads(output)
    except ValueError:
        for line in reversed(output.splitlines()):
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
    if not isinstance(data, dict):
        err = (proc.stderr or output or '').strip()
        if len(err) > 240:
            err = err[-240:]
        return _failed_probe(
            f'import probe failed (rc={proc.returncode}): {err or "no output"}')
    result = {}
    for key in ('gi', 'gtk4', 'adw1', 'gdkpixbuf', 'numpy', 'scipy'):
        entry = data.get(key)
        if not isinstance(entry, dict):
            result[key] = {'ok': False, 'error': 'missing probe result'}
        else:
            result[key] = {
                'ok': bool(entry.get('ok')),
                'version': entry.get('version') or '',
                'error': entry.get('error') or None,
            }
    return result


# ---------------------------------------------------------------------------
# Bundled AppDir inspection
# ---------------------------------------------------------------------------
def _bundle_roots(appdir):
    for name in ('usr/lib', 'usr/lib64', 'lib', 'lib64'):
        path = appdir / name
        if path.is_dir():
            yield path


def _bundle_library_path(appdir, soname):
    if appdir is None:
        return None
    appdir = Path(appdir)
    candidates = []
    for root in _bundle_roots(appdir):
        candidates.append(root / soname)
        try:
            children = sorted(root.iterdir())
        except OSError:
            children = []
        for child in children:
            if not child.is_dir():
                continue
            # Skip huge Python/numpy/scipy trees; system libs live at the
            # lib root or a multiarch directory one level down.
            if child.name.startswith('python'):
                continue
            candidates.append(child / soname)
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _bundle_typelib_path(appdir, typelib_name):
    if appdir is None:
        return None
    appdir = Path(appdir)
    candidates = []
    for root in _bundle_roots(appdir):
        candidates.append(root / 'girepository-1.0' / typelib_name)
        try:
            children = sorted(root.iterdir())
        except OSError:
            children = []
        for child in children:
            if child.is_dir() and not child.name.startswith('python'):
                candidates.append(
                    child / 'girepository-1.0' / typelib_name)
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _bundle_site_dirs(appdir):
    if appdir is None:
        return []
    appdir = Path(appdir)
    dirs = []
    for pattern in ('usr/lib*/python*/site-packages',
                    'usr/lib*/python*/dist-packages'):
        dirs.extend(sorted(appdir.glob(pattern)))
    return dirs


def _bundle_has_module(appdir, module):
    for site in _bundle_site_dirs(appdir):
        if (site / module / '__init__.py').is_file() or (site / f'{module}.py').is_file():
            return str(site / module)
    return None


def _bundle_python(appdir):
    if appdir is None:
        return None
    appdir = Path(appdir)
    candidates = [appdir / 'usr/bin/python3']
    candidates.extend(sorted(appdir.glob('usr/bin/python3.*')))
    candidates.append(appdir / 'usr/bin/python')
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _bundle_command(appdir, name):
    if appdir is None:
        return None
    appdir = Path(appdir)
    for rel in ('usr/bin', 'bin'):
        candidate = appdir / rel / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _appimage_probe_env(appdir, base_env):
    appdir = Path(appdir)
    env = dict(base_env)
    if not env.get('PATH'):
        env['PATH'] = os.environ.get('PATH') or os.defpath
    libdir = appdir / 'usr/lib'
    if libdir.is_dir():
        old = env.get('LD_LIBRARY_PATH')
        env['LD_LIBRARY_PATH'] = str(libdir) + (':' + old if old else '')
    typelib = appdir / 'usr/lib/girepository-1.0'
    if typelib.is_dir():
        env['GI_TYPELIB_PATH'] = str(typelib)
    schemas = appdir / 'usr/share/glib-2.0/schemas'
    if schemas.is_dir():
        env['GSETTINGS_SCHEMA_DIR'] = str(schemas)
    env['XDG_DATA_DIRS'] = (
        str(appdir / 'usr/share') + ':'
        + env.get('XDG_DATA_DIRS', '/usr/local/share:/usr/share'))
    for key in ('GTK_PATH', 'GTK_MODULES', 'GIO_EXTRA_MODULES',
                'GIO_MODULE_DIR', 'GDK_PIXBUF_MODULEDIR',
                'GDK_PIXBUF_MODULE_FILE'):
        env.pop(key, None)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def _appimage_python_env(appdir, base_env):
    appdir = Path(appdir)
    env = _appimage_probe_env(appdir, base_env)
    pythonhome = appdir / 'usr'
    if pythonhome.is_dir():
        env['PYTHONHOME'] = str(pythonhome)
    paths = [str(appdir / 'usr/share/dualsense-linux')]
    paths.extend(str(p) for p in _bundle_site_dirs(appdir))
    env['PYTHONPATH'] = ':'.join(paths)
    env['PYTHONSAFEPATH'] = '1'
    env['PYTHONNOUSERSITE'] = '1'
    return env


# ---------------------------------------------------------------------------
# Kernel module checks
# ---------------------------------------------------------------------------
def _module_stem(filename):
    name = os.path.basename(filename)
    if '.ko' in name:
        return name.split('.ko', 1)[0]
    return name


def kernel_module_info(module_name):
    """Return availability details for a kernel module.

    A module counts as available when it is loaded (sysfs), known to modinfo,
    or present in /lib/modules/<release> (including modules.builtin).
    """
    sys_root = Path(SYS_MODULE_DIR)
    variants = {module_name, module_name.replace('-', '_')}
    for name in variants:
        if (sys_root / name).exists():
            return {
                'available': True,
                'loaded': True,
                'source': 'loaded',
                'detail': f'已加载 (/sys/module/{name})',
            }

    modinfo = which('modinfo')
    if modinfo:
        try:
            proc = run_command([modinfo, module_name], timeout=5,
                               env=host_env())
            if proc.returncode == 0:
                filename = ''
                for line in (proc.stdout or '').splitlines():
                    if line.lower().startswith('filename:'):
                        filename = line.split(':', 1)[1].strip()
                        break
                detail = (f'模块可用: {filename}' if filename
                          else '模块可用（modinfo）')
                return {
                    'available': True,
                    'loaded': False,
                    'source': 'modinfo',
                    'detail': detail,
                }
        except Exception:
            pass

    release = platform.release()
    mod_root = Path(MODULES_DIR) / release
    if mod_root.is_dir():
        norm = {module_name, module_name.replace('-', '_')}
        builtin = mod_root / 'modules.builtin'
        if builtin.is_file():
            try:
                text = builtin.read_text(errors='replace')
            except OSError:
                text = ''
            for line in text.splitlines():
                if _module_stem(line) in norm:
                    return {
                        'available': True,
                        'loaded': False,
                        'source': 'builtin',
                        'detail': f'已内置于内核 ({_module_stem(line)})',
                    }
        dep = mod_root / 'modules.dep'
        if dep.is_file():
            try:
                text = dep.read_text(errors='replace')
            except OSError:
                text = ''
            for line in text.splitlines():
                left = line.split(':', 1)[0]
                if _module_stem(left) in norm:
                    return {
                        'available': True,
                        'loaded': False,
                        'source': 'file',
                        'detail': f'模块可用: {left}',
                    }
        # Fall back to a directory walk for unusual module trees without
        # modules.dep (bounded by the kernel tree size).
        try:
            for dirpath, _dirs, files in os.walk(mod_root):
                for filename in files:
                    if filename.endswith(('.ko', '.ko.gz', '.ko.xz', '.ko.zst')):
                        if _module_stem(filename) in norm:
                            path = os.path.join(dirpath, filename)
                            return {
                                'available': True,
                                'loaded': False,
                                'source': 'file',
                                'detail': f'模块可用: {path}',
                            }
        except OSError:
            pass

    return {
        'available': False,
        'loaded': False,
        'source': None,
        'detail': f'未找到内核模块 {module_name}',
    }


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------
def _item(item_id, name, status, required, detail, group, bundled=False):
    return {
        'id': item_id,
        'name': name,
        'status': status,
        'required': bool(required),
        'detail': detail,
        'group': group,
        'bundled': bool(bundled),
    }


def _userland_entries():
    return (
        ('gi', 'gi (PyGObject)', '必需'),
        ('gtk4', 'GTK 4.0 typelib (Gtk-4.0)', '必需'),
        ('adw1', 'libadwaita 1 typelib (Adw-1)', '必需'),
        ('gdkpixbuf', 'GdkPixbuf 2.0 typelib (GdkPixbuf-2.0)', '必需'),
        ('numpy', 'numpy', '必需'),
        ('scipy', 'scipy', '必需'),
    )


def _typelib_filename(key):
    return {
        'gtk4': 'Gtk-4.0.typelib',
        'adw1': 'Adw-1.typelib',
        'gdkpixbuf': 'GdkPixbuf-2.0.typelib',
    }.get(key)


def _module_for_key(key):
    return {'gi': 'gi', 'numpy': 'numpy', 'scipy': 'scipy'}.get(key)


def _check_userland(mode, env, appdir, items):
    bundle_mode = mode in BUNDLE_MODES and appdir is not None
    bundle_py = _bundle_python(appdir) if bundle_mode else None
    use_bundle_probe = bool(
        bundle_py and os.access(bundle_py, os.X_OK))
    probe = None
    probe_used_bundle = False
    if bundle_mode and use_bundle_probe:
        probe = probe_imports(
            python=bundle_py,
            env=_appimage_python_env(appdir, env))
        probe_used_bundle = True
    else:
        probe = probe_imports(env=_source_probe_env(env))

    for key, name, _required in _userland_entries():
        entry = probe.get(key) or {'ok': False, 'error': 'probe failed'}
        probe_ok = bool(entry.get('ok'))
        version = entry.get('version') or ''
        error = entry.get('error') or ''

        bundled_ok = False
        bundled_path = None
        if bundle_mode:
            module = _module_for_key(key)
            if module:
                bundled_path = _bundle_has_module(appdir, module)
            else:
                typelib = _typelib_filename(key)
                if typelib:
                    bundled_path = _bundle_typelib_path(appdir, typelib)
            bundled_ok = bool(bundled_path)

        if bundle_mode and bundled_ok:
            if probe_used_bundle and probe_ok:
                detail = f'已捆绑: {bundled_path}'
                if version:
                    detail += f'（版本 {version}）'
                items.append(_item(key, name, OK, True, detail, 'system',
                                   bundled=True))
            elif not probe_used_bundle:
                reason = ('缺少可执行的捆绑 Python 解释器'
                          if not bundle_py else '捆绑 Python 解释器不可执行')
                items.append(_item(
                    key, name, MISSING, True,
                    f'已捆绑但未验证（{reason}）: {bundled_path}', 'system',
                    bundled=True))
            else:
                # The bundle contains the files but its own interpreter
                # cannot import them; report a broken bundle.
                items.append(_item(
                    key, name, MISSING, True,
                    f'已捆绑但导入失败: {error or "未知错误"}', 'system',
                    bundled=True))
        elif probe_ok:
            detail = f'可用（版本 {version}）' if version else '可用'
            items.append(_item(key, name, OK, True, detail, 'system'))
        else:
            items.append(_item(
                key, name, MISSING, True,
                f'无法导入: {error or "未知错误"}', 'system'))


def _bundle_python_env(appdir, env=None):
    return _appimage_python_env(appdir, host_env(env))


def _parse_python_version_output(text):
    match = re.search(r'Python\s+(\d+)\.(\d+)(?:\.(\d+))?', text or '')
    if not match:
        return None
    major, minor, patch = match.groups()
    if patch is not None:
        return f'{int(major)}.{int(minor)}.{int(patch)}'
    return f'{int(major)}.{int(minor)}'


def _version_from_python_path(path):
    try:
        real = os.path.realpath(path)
    except OSError:
        real = path
    base = os.path.basename(real)
    match = re.match(r'^python(\d+)\.(\d+)$', base)
    if match:
        return f'{int(match.group(1))}.{int(match.group(2))}'
    return None


def _version_tuple(version):
    parts = str(version or '').split('.')
    try:
        return (int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        return None


def _probe_bundle_python_version(bundled_py, appdir, env=None):
    """Return ``(version, error, verified)`` for a bundled interpreter.

    ``verified`` is True only when the interpreter actually ran and emitted a
    parseable ``--version`` string.  When execution fails (non-zero exit,
    timeout, OSError, or not executable), ``version`` may still be guessed
    from the executable filename (e.g. ``python3.10``), but ``verified`` is
    False and callers must not treat the guess as a passing check.
    """
    errors = []
    if os.access(bundled_py, os.X_OK):
        try:
            proc = run_command(
                [bundled_py, '-s', '--version'],
                timeout=BUNDLE_PYTHON_TIMEOUT,
                env=_bundle_python_env(appdir, env))
            rc = getattr(proc, 'returncode', 1)
            output = ((getattr(proc, 'stdout', '') or '') + '\n'
                      + (getattr(proc, 'stderr', '') or ''))
            version = _parse_python_version_output(output)
            if rc == 0 and version:
                return version, None, True
            errors.append(
                f'--version 失败或输出无法解析（退出码 {rc}）')
        except subprocess.TimeoutExpired:
            errors.append(f'--version 超时（{BUNDLE_PYTHON_TIMEOUT}s）')
        except Exception as exc:
            errors.append(f'{type(exc).__name__}: {exc}')
    else:
        errors.append('捆绑 Python 解释器不可执行')
    from_path = _version_from_python_path(bundled_py)
    return from_path, '；'.join(errors), False


def _check_python(mode, appdir, items, env=None):
    if mode in BUNDLE_MODES and appdir is not None:
        appdir = Path(appdir)
        bundled_py = _bundle_python(appdir)
        if not bundled_py:
            items.append(_item(
                'python', 'Python 解释器', MISSING, True,
                '未找到捆绑的 Python 解释器（AppDir/usr/bin/python3）',
                'system'))
            return
        version, error, verified = _probe_bundle_python_version(
            bundled_py, appdir, env)
        if not verified:
            guess = ''
            if version:
                guess = f'；按文件名推断为 {version}（未验证）'
            detail = (f'已捆绑但无法验证 Python 版本: '
                      f'{error or "未知错误"}{guess}（{bundled_py}）')
            # The bundled interpreter is required for AppImage/AppDir mode:
            # never report OK when it cannot actually be executed.
            items.append(_item(
                'python', 'Python 解释器', MISSING, True, detail,
                'system', bundled=True))
            return
        parsed = _version_tuple(version)
        if parsed is not None and parsed >= MIN_PYTHON:
            detail = (f'已捆绑: {bundled_py}（Python {version}；需要 >= '
                      f'{MIN_PYTHON[0]}.{MIN_PYTHON[1]}）')
            items.append(_item('python', 'Python 解释器', OK, True, detail,
                               'system', bundled=True))
        else:
            items.append(_item(
                'python', 'Python 解释器', MISSING, True,
                f'已捆绑的 Python {version} 过旧，需要 >= '
                f'{MIN_PYTHON[0]}.{MIN_PYTHON[1]}', 'system', bundled=True))
        return

    version = platform.python_version()
    tuple_version = sys.version_info[:2]
    ok = tuple_version >= MIN_PYTHON
    if ok:
        detail = f'Python {version}（需要 >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}）'
        items.append(_item('python', 'Python 解释器', OK, True, detail,
                           'system'))
    else:
        items.append(_item(
            'python', 'Python 解释器', MISSING, True,
            f'Python {version} 过旧，需要 >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}',
            'system'))


def _check_libraries(mode, appdir, items):
    specs = (
        ('libgtk4', 'libgtk-4.so.1', 'libgtk-4.so.1', True),
        ('libadwaita', 'libadwaita-1.so.0', 'libadwaita-1.so.0', True),
        ('libgdkpixbuf', 'libgdk-pixbuf-2.0.so.0',
         'libgdk_pixbuf-2.0.so.0', True),
        ('libasound', 'libasound.so.2', 'libasound.so.2', True),
        ('libopus', 'libopus.so.0', 'libopus.so.0', True),
        ('librnnoise', 'librnnoise.so.0', 'librnnoise.so.0', False),
    )
    for item_id, label, soname, required in specs:
        bundled_path = (_bundle_library_path(appdir, soname)
                        if mode in BUNDLE_MODES and appdir else None)
        if bundled_path:
            items.append(_item(
                item_id, label, OK, required,
                f'已捆绑: {bundled_path}', 'libraries', bundled=True))
            continue
        found = find_library(soname)
        if found:
            items.append(_item(
                item_id, label, OK, required,
                f'找到: {found}', 'libraries'))
        else:
            if required:
                detail = f'未找到 {soname}'
                if mode in BUNDLE_MODES and appdir:
                    detail += '（AppDir 与宿主均未找到）'
                items.append(_item(item_id, label, MISSING, required,
                                   detail, 'libraries'))
            else:
                detail = f'未找到 {soname}（可选；RNNoise 降噪会自动禁用）'
                items.append(_item(item_id, label, WARNING, required,
                                   detail, 'libraries'))


def _find_command(name, appdir, mode):
    if mode in BUNDLE_MODES and appdir:
        bundled = _bundle_command(appdir, name)
        if bundled:
            return bundled, True
    found = which(name)
    if found:
        bundled = False
        if mode in BUNDLE_MODES and appdir:
            try:
                if os.path.realpath(found).startswith(
                        os.path.realpath(appdir) + os.sep):
                    bundled = True
            except OSError:
                pass
        return found, bundled
    return None, False


def _check_commands(mode, appdir, items):
    specs = (
        ('pactl', 'pactl', False,
         '查询/设置 Pulse/PipeWire-Pulse 默认 sink、音量与模块'),
        ('parec', 'parec', False,
         '捕获 Pulse/PipeWire-Pulse 监听源与手柄麦克风'),
        ('pacat', 'pacat', False,
         '向 Pulse/PipeWire-Pulse sink 播放音频'),
        ('pw_cli', 'pw-cli', False,
         '纯 PipeWire 原生路径创建/销毁虚拟降噪麦克风 sink'),
        ('pw_dump', 'pw-dump', False,
         '纯 PipeWire 原生路径节点发现与 ALSA 卡匹配'),
        ('pw_cat', 'pw-cat', False,
         '纯 PipeWire 原生路径采集/播放（需要 --raw/-P 支持）'),
    )
    for item_id, command, required, purpose in specs:
        path, bundled = _find_command(command, appdir, mode)
        if path:
            where = '已捆绑' if bundled else '找到'
            detail = f'{purpose}（{where}: {path}）'
            items.append(_item(item_id, command, OK, required, detail,
                               'commands', bundled=bundled))
        else:
            detail = f'未找到 {command}：{purpose}（可选，按音频后端能力使用）'
            items.append(_item(item_id, command, WARNING, required,
                               detail, 'commands'))


def _audio_probe_env(mode, env, appdir):
    probe_env = dict(env)
    if mode in BUNDLE_MODES and appdir:
        bindirs = []
        for rel in ('usr/bin', 'bin'):
            candidate = Path(appdir) / rel
            if candidate.is_dir():
                bindirs.append(str(candidate))
        if bindirs:
            old_path = (probe_env.get('PATH')
                        or os.environ.get('PATH') or os.defpath)
            probe_env['PATH'] = ':'.join(bindirs + [old_path])
    return probe_env


def _check_audio(mode, env, appdir, items):
    def resolve(name):
        path, _ = _find_command(name, appdir, mode)
        return path

    try:
        probe = probe_audio(
            _audio_probe_env(mode, env, appdir), resolve=resolve)
    except Exception as exc:
        items.append(_item(
            'audio_server', '音频后端', WARNING, False,
            f'探测失败: {type(exc).__name__}: {exc}', 'audio'))
        return None
    server_status = OK if probe.server != 'none' else WARNING
    items.append(_item(
        'audio_server', '音频后端', server_status, False,
        probe.server_label(), 'audio'))
    capabilities = (
        ('audio_output', '音频输出'),
        ('audio_monitor', '系统音频监听'),
        ('audio_virtual_mic', '虚拟降噪麦克风'),
        ('audio_volume', '音量/流路由'),
    )
    for cap_id, label in capabilities:
        cap = probe.capability(cap_id.split('_', 1)[1])
        if cap.ok:
            status = OK
            detail = cap.reason or '可用'
        else:
            status = WARNING
            detail = cap.reason or '不可用'
        items.append(_item(cap_id, label, status, False, detail, 'audio'))
    return probe


def _udev_rule_is_current(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return False
    return any(line.strip() == UDEV_RULE_VERSION_MARKER
               for line in text.splitlines())


def _permission_setup_status():
    """Return appimage.permission_setup_status() for the current paths."""
    # Import lazily so envcheck remains importable as a lightweight module and
    # avoid any import-order surprises.
    from . import appimage
    return appimage.permission_setup_status(
        rule_path=UDEV_RULE_PATH,
        perms_helper_path=PERMS_HELPER_PATH,
        hid_driver_helper_path=HID_DRIVER_HELPER_PATH,
        sudoers_path=SUDOERS_PATH,
        state_path=PERMISSIONS_STATE_PATH)


def _check_kernel(mode, appdir, items):
    # modprobe
    modprobe_path, modprobe_bundled = _find_command('modprobe', appdir, mode)
    if modprobe_path:
        where = '已捆绑' if modprobe_bundled else '找到'
        items.append(_item(
            'modprobe', 'modprobe (kmod)', OK, True,
            f'{where}: {modprobe_path}', 'kernel', bundled=modprobe_bundled))
    else:
        items.append(_item(
            'modprobe', 'modprobe (kmod)', MISSING, True,
            '未找到 modprobe；无法加载内核模块', 'kernel'))

    module_specs = (
        ('vhci_hcd', 'vhci-hcd', 'vhci-hcd（蓝牙桥接必需）'),
        ('hid_playstation', 'hid-playstation', 'hid_playstation（DualSense HID 驱动）'),
        ('hid_generic', 'hid-generic', 'hid_generic（蓝牙桥接 hid-generic 驱动）'),
        ('snd_usb_audio', 'snd-usb-audio', 'snd-usb-audio（虚拟 USB 声卡）'),
    )
    for item_id, module, label in module_specs:
        info = kernel_module_info(module)
        if info['available']:
            items.append(_item(item_id, label, OK, True, info['detail'],
                               'kernel'))
        else:
            items.append(_item(
                item_id, label, MISSING, True,
                f'{info["detail"]}；安装内核模块包后运行 setup_root 加载',
                'kernel'))

    # udev rule / helpers / sudoers: one-time system setup, not fatal for the
    # check so SSH or pre-setup environments are reported as a warning.  Use
    # the same status logic as the UI diagnostics (ds5.appimage) so --check
    # and the control panel agree on missing/outdated components.
    status = _permission_setup_status()
    missing = list(status.get('missing') or [])
    outdated = list(status.get('outdated') or [])
    unverified = list(status.get('unverified') or [])
    confirmed = list(status.get('state_confirmed') or [])
    runtime_confirmed = list(status.get('runtime_confirmed') or [])
    if status.get('ok'):
        detail = (f'已配置: {UDEV_RULE_PATH}、{PERMS_HELPER_PATH}、'
                  f'{HID_DRIVER_HELPER_PATH}、{SUDOERS_PATH}')
        if confirmed:
            detail += ('（' + '、'.join(confirmed)
                       + ' 未直接读取，已由 root 状态标记确认）')
        elif runtime_confirmed:
            detail += ('（' + '、'.join(runtime_confirmed)
                       + ' 已通过 sudo 非交互探测确认）')
        items.append(_item(
            'udev_permissions', 'udev 规则 / 权限 helper', OK, False,
            detail, 'kernel'))
    else:
        parts = []
        if missing:
            parts.append('未配置，缺少: ' + '、'.join(missing))
        if outdated:
            parts.append('版本过旧，请重新运行 setup_root 更新: '
                         + '、'.join(outdated))
        if unverified:
            parts.append('无法确认（权限不足且无有效 root 状态标记）: '
                         + '、'.join(unverified)
                         + '；请重新运行 setup_root 修复')
        items.append(_item(
            'udev_permissions', 'udev 规则 / 权限 helper', WARNING, False,
            '；'.join(parts) or '未配置，请重新运行 setup_root', 'kernel'))


def _check_session(env, items):
    display = env.get('DISPLAY') or ''
    wayland = env.get('WAYLAND_DISPLAY') or ''
    if display or wayland:
        parts = []
        if display:
            parts.append(f'DISPLAY={display}')
        if wayland:
            parts.append(f'WAYLAND_DISPLAY={wayland}')
        items.append(_item(
            'display', '图形会话 (DISPLAY/Wayland)', OK, False,
            '检测到 ' + '，'.join(parts), 'session'))
    else:
        items.append(_item(
            'display', '图形会话 (DISPLAY/Wayland)', WARNING, False,
            '未检测到 DISPLAY/WAYLAND_DISPLAY（SSH/无头环境属正常；GUI 需要图形会话）',
            'session'))

    # BlueZ
    bluez_found = None
    for command in ('bluetoothctl', 'bluetoothd'):
        path = which(command)
        if path:
            bluez_found = path
            break
    if not bluez_found:
        for candidate in ('/usr/lib/bluetooth/bluetoothd',
                          '/usr/libexec/bluetooth/bluetoothd'):
            if os.path.exists(candidate):
                bluez_found = candidate
                break
    if not bluez_found and os.path.isdir('/sys/class/bluetooth'):
        bluez_found = '/sys/class/bluetooth'
    if bluez_found:
        items.append(_item(
            'bluez', 'BlueZ 蓝牙', OK, False,
            f'检测到 BlueZ（{bluez_found}）；蓝牙配对由桌面完成', 'session'))
    else:
        items.append(_item(
            'bluez', 'BlueZ 蓝牙', WARNING, False,
            '未检测到 BlueZ/蓝牙适配器（可选；USB 直连不受影响）', 'session'))

    # Session D-Bus
    uid = os.getuid() if hasattr(os, 'getuid') else None
    bus_addr = env.get('DBUS_SESSION_BUS_ADDRESS') or ''
    runtime_dir = env.get('XDG_RUNTIME_DIR') or ''
    bus_paths = []
    if runtime_dir:
        bus_paths.append(os.path.join(runtime_dir, 'bus'))
    if uid is not None:
        bus_paths.append(f'/run/user/{uid}/bus')
    bus_exists = any(os.path.exists(p) for p in bus_paths)
    dbus_ok = bool(bus_addr) or bus_exists
    if dbus_ok:
        detail = ('检测到会话 D-Bus'
                  + (f'（{bus_addr}）' if bus_addr else ''))
    else:
        detail = '未检测到会话 D-Bus（SSH/无会话环境属正常）'
    items.append(_item(
        'dbus_session', '会话 D-Bus', OK if dbus_ok else WARNING, False,
        detail, 'session'))

    # Tray (StatusNotifierItem over session D-Bus)
    if dbus_ok:
        detail = '会话 D-Bus 可用；托盘仍需桌面提供 StatusNotifierWatcher（GNOME 需 AppIndicator 扩展）'
        items.append(_item('tray', '系统托盘 (StatusNotifier)', OK, False,
                           detail, 'session'))
    else:
        items.append(_item(
            'tray', '系统托盘 (StatusNotifier)', WARNING, False,
            '无会话 D-Bus，托盘不可用（GNOME 还需 AppIndicator 扩展）',
            'session'))


def collect_items(mode='auto', env=None, appdir=None):
    env = os.environ if env is None else env
    items = []

    # OS / architecture.
    sysname = platform.system()
    if sys.platform.startswith('linux') and sysname.lower() == 'linux':
        items.append(_item('os', '操作系统', OK, True,
                           f'Linux（{sysname}）', 'system'))
    else:
        items.append(_item('os', '操作系统', MISSING, True,
                           f'不支持的系统: {sysname}（需要 Linux）', 'system'))
    machine = (platform.machine() or '').lower()
    canonical = {'amd64': 'x86_64', 'arm64': 'aarch64'}.get(machine, machine)
    if canonical in SUPPORTED_ARCHES:
        items.append(_item('arch', 'CPU 架构', OK, True,
                           f'{canonical}（支持 x86_64 / aarch64）', 'system'))
    else:
        items.append(_item(
            'arch', 'CPU 架构', MISSING, True,
            f'{machine or "未知"} 不受支持（仅支持 x86_64 / aarch64）',
            'system'))

    _check_python(mode, appdir, items, env)
    _check_userland(mode, env, appdir, items)
    _check_libraries(mode, appdir, items)
    _check_commands(mode, appdir, items)
    _check_audio(mode, env, appdir, items)
    _check_kernel(mode, appdir, items)
    _check_session(env, items)
    return items


# ---------------------------------------------------------------------------
# Report assembly / output
# ---------------------------------------------------------------------------
def _setup_root_hint(mode, env, *, package_path=None, verify_env=False):
    if mode in BUNDLE_MODES:
        if verify_env:
            appimage_path = _env_appimage_trusted(env, package_path)
            detected = detect_appdir(
                env, package_path=package_path, verify_env=True)
            appdir = str(detected) if detected is not None else ''
        else:
            appimage_path = (env.get('APPIMAGE') or '').strip()
            appdir = (env.get('APPDIR') or '').strip()
            if not appdir:
                detected = detect_appdir(env)
                if detected is not None:
                    appdir = str(detected)
        if appimage_path:
            if not os.path.isabs(appimage_path):
                appimage_path = os.path.abspath(appimage_path)
            return f'{shlex.quote(appimage_path)} --setup-root'
        if appdir:
            if not os.path.isabs(appdir):
                appdir = os.path.abspath(appdir)
            apprun = os.path.join(appdir, 'AppRun')
            return f'{shlex.quote(apprun)} --setup-root'
        if mode == 'appimage':
            return './DualSense-Linux-<arch>.AppImage --setup-root'
        return './AppRun --setup-root'
    repo_root = Path(__file__).resolve().parent.parent
    script = repo_root / 'tools' / 'setup_root.sh'
    return 'sudo sh ' + shlex.quote(str(script))


def _fix_for_item(item, mode, env, family, *, package_path=None,
                  verify_env=False):
    item_id = item['id']
    if item_id == 'udev_permissions':
        return _setup_root_hint(
            mode, env, package_path=package_path, verify_env=verify_env)
    if item_id in ('display', 'dbus_session', 'tray'):
        return None
    packages = packages_for(item_id, family)
    if packages:
        return install_command(family, packages)
    return None


def finalize_report(mode, distro, items, env=None, *, package_path=None,
                    verify_env=False):
    env = os.environ if env is None else env
    family = distro.get('family', 'unknown')
    final_items = []
    suggested_packages = []
    direct_fixes = []
    for item in items:
        entry = dict(item)
        entry.setdefault('bundled', False)
        entry['status_label'] = STATUS_LABELS.get(entry['status'], entry['status'])
        entry['fix'] = None
        if entry['status'] != OK:
            fix = _fix_for_item(
                entry, mode, env, family,
                package_path=package_path, verify_env=verify_env)
            entry['fix'] = fix
            packages = packages_for(entry['id'], family)
            if packages:
                suggested_packages.extend(packages)
            elif fix and fix not in direct_fixes:
                direct_fixes.append(fix)
        final_items.append(entry)

    suggested_commands = []
    pkg_command = install_command(family, suggested_packages)
    if pkg_command:
        suggested_commands.append(pkg_command)
    for fix in direct_fixes:
        if fix not in suggested_commands:
            suggested_commands.append(fix)

    counts = {OK: 0, MISSING: 0, WARNING: 0}
    for item in final_items:
        counts[item['status']] = counts.get(item['status'], 0) + 1
    missing_required = [
        item['id'] for item in final_items
        if item['required'] and item['status'] == MISSING
    ]
    ok = not missing_required
    notes = [
        '音频后端自动探测：Pulse 协议（pactl/parec/pacat）优先，同时覆盖 PulseAudio '
        '与 pipewire-pulse；纯 PipeWire（无 pipewire-pulse）与纯 ALSA 会自动降级：'
        'HID、事件触觉与蓝牙桥接仍可用，系统监听/虚拟麦克风可能不可用。',
        '音频命令行工具、pw-cat、librnnoise、图形会话、BlueZ 与托盘均为可选/能力项，'
        '缺失只警告，不影响必需项判定。',
        '本检查不会自动安装任何软件；请手动执行上方建议命令。',
    ]
    return {
        'mode': mode,
        'mode_label': {
            'appimage': 'AppImage',
            'appdir': 'AppDir/tar.gz',
        }.get(mode, '源码运行'),
        'distro': distro,
        'ok': ok,
        'summary': {
            'ok': counts.get(OK, 0),
            'missing': counts.get(MISSING, 0),
            'warning': counts.get(WARNING, 0),
            'required_missing': len(missing_required),
            'total': len(final_items),
        },
        'missing_required': missing_required,
        'items': final_items,
        'suggested_commands': suggested_commands,
        'notes': notes,
    }


def run_checks(mode='auto', env=None, *, package_path=None, appdir=None,
               os_release_path=None):
    env = dict(os.environ if env is None else env)
    verify_env = mode == 'auto'
    resolved_mode = detect_mode(mode, env, package_path=package_path)
    distro = detect_distro(os_release_path)
    if appdir is None and resolved_mode in BUNDLE_MODES:
        appdir = detect_appdir(
            env, package_path=package_path, verify_env=verify_env)
    if appdir is not None:
        appdir = Path(appdir)
    items = collect_items(resolved_mode, env, appdir)
    return finalize_report(
        resolved_mode, distro, items, env,
        package_path=package_path, verify_env=verify_env)


def format_report(report):
    lines = []
    lines.append(f"DualSense Linux 环境检查（{report['mode_label']}）")
    distro = report.get('distro') or {}
    family = distro.get('family', 'unknown')
    lines.append(
        f"系统: {distro.get('pretty_name', '未知 Linux')} "
        f"[{distro.get('id', 'unknown')}/{family}]")
    lines.append('')
    current_group = None
    for item in report.get('items', []):
        group = item.get('group', '')
        if group != current_group:
            current_group = group
            lines.append(f'[{GROUP_LABELS.get(group, group)}]')
        status = STATUS_LABELS.get(item['status'], item['status'])
        req = '必需' if item.get('required') else '可选'
        if item.get('bundled'):
            req += '，已捆绑'
        lines.append(
            f"  [{status}] {item['name']}（{req}）: {item['detail']}")
        if item.get('status') != OK and item.get('fix'):
            lines.append(f"      修复: {item['fix']}")
    commands = report.get('suggested_commands') or []
    if commands:
        lines.append('')
        lines.append('建议命令（不会自动执行）:')
        for command in commands:
            lines.append(f'  {command}')
    notes = report.get('notes') or []
    if notes:
        lines.append('')
        for note in notes:
            lines.append(f'说明: {note}')
    summary = report.get('summary') or {}
    lines.append('')
    lines.append(
        f"结果: {'通过' if report.get('ok') else '未通过'}"
        f"（OK {summary.get('ok', 0)}，缺少 {summary.get('missing', 0)}，"
        f"警告 {summary.get('warning', 0)}，"
        f"必需缺失 {summary.get('required_missing', 0)}）")
    return '\n'.join(lines)


def _build_parser():
    parser = argparse.ArgumentParser(
        prog='python3 -m ds5.envcheck',
        description='检查 DualSense Linux 的运行环境（不会自动安装或修改系统）。')
    parser.add_argument(
        '--mode', choices=('auto', 'source', 'appimage', 'appdir'),
        default='auto',
        help='运行模式: auto/source/appimage/appdir'
             '（默认自动识别 APPIMAGE/APPDIR/包路径）')
    parser.add_argument(
        '--json', action='store_true', dest='json_output',
        help='输出供测试/CI 使用的 JSON')
    return parser


def main(argv=None, env=None):
    args = _build_parser().parse_args(argv)
    report = run_checks(mode=args.mode, env=env)
    if args.json_output:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0 if report.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(main())
