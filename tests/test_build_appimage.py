"""Tests for tools/build_appimage.sh package copy helpers (no build)."""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCRIPT = ROOT / 'tools' / 'build_appimage.sh'


def _shell_function(name):
    lines = SCRIPT.read_text(encoding='utf-8').splitlines()
    start = lines.index(f'{name}() {{')
    for end in range(start + 1, len(lines)):
        if lines[end] == '}':
            return '\n'.join(lines[start:end + 1])
    raise AssertionError(f'unterminated shell function: {name}')


class BuildAppImageSymlinkRepairTests(unittest.TestCase):
    def test_copy_pkg_repairs_external_links_and_keeps_internal_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'with space'
            site = base / 'site-packages'
            pkg_src = base / 'src' / 'scipy'
            (pkg_src / '_lib').mkdir(parents=True)
            (pkg_src / 'data').mkdir()
            (pkg_src / 'tests').mkdir()
            (pkg_src / '__init__.py').write_text('__version__ = "1.8.0"\n')
            (pkg_src / '_lib' / '__init__.py').write_text('')
            (pkg_src / 'data' / 'real.txt').write_text('real\n')
            (pkg_src / 'data' / 'internal-link.txt').symlink_to('real.txt')
            (pkg_src / 'signal.py').write_text(
                'from scipy._lib import decorator\n')

            (base / 'src' / 'decorator.py').write_text('# decorator\n')
            (pkg_src / '_lib' / 'decorator.py').symlink_to(
                '../../decorator.py')

            external = base / 'external.py'
            external.write_text('# external\n')
            (pkg_src / 'external.py').symlink_to(external)
            (pkg_src / 'tests' / 'ignored.py').symlink_to(
                '../../decorator.py')

            site.mkdir()
            runner = base / 'run.sh'
            runner.write_text(
                '#!/usr/bin/env bash\n'
                'set -euo pipefail\n'
                'info() { printf "%s\\n" "$*"; }\n'
                f'DEST_SITE={shlex.quote(str(site))}\n'
                + _shell_function('fix_dangling_symlinks') + '\n'
                + _shell_function('copy_pkg') + '\n'
                + f'copy_pkg {shlex.quote(str(pkg_src))}\n',
                encoding='utf-8')
            subprocess.run(
                ['bash', str(runner)], check=True,
                capture_output=True, text=True, timeout=30)

            copied = site / 'scipy'
            decorator = copied / '_lib' / 'decorator.py'
            self.assertTrue(decorator.is_file())
            self.assertFalse(decorator.is_symlink())
            self.assertEqual(decorator.read_text(), '# decorator\n')

            external_copied = copied / 'external.py'
            self.assertTrue(external_copied.is_file())
            self.assertFalse(external_copied.is_symlink())
            self.assertEqual(external_copied.read_text(), '# external\n')

            internal = copied / 'data' / 'internal-link.txt'
            self.assertTrue(internal.is_symlink())
            self.assertEqual(internal.read_text(), 'real\n')

            self.assertFalse((copied / 'tests').exists())


class BuildAppImageSelectionAndBaselineTests(unittest.TestCase):
    def test_select_candidate_dir_skips_candidates_missing_key_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            first = base / 'pipewire-empty'
            second = base / 'pipewire-good'
            third = base / 'pipewire-other'
            (first / 'sub').mkdir(parents=True)
            (first / 'sub' / 'unrelated.so').write_text('')
            (second / 'support').mkdir(parents=True)
            (second / 'support' / 'libspa-support.so').write_text('')
            third.mkdir()
            (third / 'libspa-support.so').write_text('')
            runner = base / 'run.sh'
            runner.write_text(
                '#!/usr/bin/env bash\n'
                'set -euo pipefail\n'
                + _shell_function('select_candidate_dir') + '\n'
                'select_candidate_dir libspa-support.so "$@"\n',
                encoding='utf-8')
            proc = subprocess.run(
                ['bash', str(runner), str(first), str(second), str(third)],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), str(second))

            proc = subprocess.run(
                ['bash', str(runner), str(first), str(second) + '-missing',
                 str(third)],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), str(third))
            proc = subprocess.run(
                ['bash', str(runner), str(first), str(first) + '-missing'],
                capture_output=True, text=True, timeout=30)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), '')

    def test_release_rejects_non_310_python_unless_explicitly_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_python = Path(tmp) / 'fake-python'
            fake_python.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "-s" ] && [ "$2" = "-c" ]; then\n'
                '    case "$3" in\n'
                '        *"sys.version_info[:2]"*) printf "3.11\\n"; exit 0 ;;\n'
                '    esac\n'
                'fi\n'
                'exit 0\n')
            fake_python.chmod(0o755)
            env = dict(os.environ)
            env['PYTHON'] = str(fake_python)
            env.pop('DS5_ALLOW_NON_BASELINE_PYTHON', None)
            proc = subprocess.run(
                ['bash', str(SCRIPT), '--release', '--appdir-only'],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                timeout=30)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('Python 基线检查失败', proc.stderr)
            self.assertIn('3.11', proc.stderr)

            env['DS5_ALLOW_NON_BASELINE_PYTHON'] = '1'
            proc = subprocess.run(
                ['bash', str(SCRIPT), '--release', '--appdir-only'],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                timeout=30)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn('Python 基线检查失败', proc.stderr)

    def test_apprun_fallback_pixbuf_cache_is_private_reusable_and_valid_sh(self):
        text = SCRIPT.read_text(encoding='utf-8')
        self.assertNotIn(
            'mktemp "${TMPDIR:-/tmp}/dualsense-linux-pixbuf.XXXXXX"', text)
        self.assertIn(
            'CACHE_DIR="$CACHE_BASE/dualsense-linux-pixbuf-$(id -u)"', text)
        self.assertIn('"$CACHE_DIR/loaders.cache"', text)
        marker = 'cat > "$APP_DIR/AppRun" <<\'APPRUN_EOF\'\n'
        start = text.index(marker) + len(marker)
        end = text.index('\nAPPRUN_EOF\n', start)
        apprun = (text[start:end]
                  .replace('__PY_VER__', '3.10')
                  .replace('__PLATLIBDIR__', 'lib')
                  .replace('__BUILD_VERSION__', '0.0.0'))
        proc = subprocess.run(
            ['/bin/sh', '-n'], input=apprun, capture_output=True, text=True,
            timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_apprun_check_mode_matches_appimage_or_appdir(self):
        text = SCRIPT.read_text(encoding='utf-8')
        marker = 'cat > "$APP_DIR/AppRun" <<\'APPRUN_EOF\'\n'
        start = text.index(marker) + len(marker)
        end = text.index('\nAPPRUN_EOF\n', start)
        apprun = (text[start:end]
                  .replace('__PY_VER__', '3.10')
                  .replace('__PLATLIBDIR__', 'lib')
                  .replace('__BUILD_VERSION__', '0.0.0'))
        self.assertNotIn('ds5.envcheck --mode appimage', apprun)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            appdir = tmp_path / 'AppDir'
            bindir = appdir / 'usr' / 'bin'
            bindir.mkdir(parents=True)
            capture = tmp_path / 'args.txt'
            fake_python = bindir / 'python3.10'
            fake_python.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$@" > "$CAPTURE_FILE"\n')
            fake_python.chmod(0o755)
            apprun_path = appdir / 'AppRun'
            apprun_path.write_text(apprun, encoding='utf-8')
            apprun_path.chmod(0o755)
            base_env = {
                'HOME': str(tmp_path / 'home'),
                'PATH': '/usr/bin:/bin',
                'TMPDIR': tmp,
                'CAPTURE_FILE': str(capture),
            }
            proc = subprocess.run(
                ['/bin/sh', str(apprun_path), '--check'],
                env=base_env, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            args = capture.read_text().splitlines()
            self.assertEqual(
                args, ['-s', '-m', 'ds5.envcheck', '--mode', 'appdir'])
            env = dict(base_env)
            env['APPIMAGE'] = str(tmp_path / 'DualSense.AppImage')
            env['APPDIR'] = str(appdir)
            proc = subprocess.run(
                ['/bin/sh', str(apprun_path), '--check'],
                env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            args = capture.read_text().splitlines()
            self.assertEqual(
                args, ['-s', '-m', 'ds5.envcheck', '--mode', 'appimage'])
            # APPIMAGE inherited from another AppImage (APPDIR missing or
            # pointing elsewhere) must not turn an extracted AppDir into an
            # AppImage.
            for stale_env in (
                    dict(base_env,
                         APPIMAGE=str(tmp_path / 'ZCode.AppImage')),
                    dict(base_env,
                         APPIMAGE=str(tmp_path / 'ZCode.AppImage'),
                         APPDIR=str(tmp_path / 'ZCodeMount'))):
                proc = subprocess.run(
                    ['/bin/sh', str(apprun_path), '--check'],
                    env=stale_env, capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                args = capture.read_text().splitlines()
                self.assertEqual(
                    args, ['-s', '-m', 'ds5.envcheck', '--mode', 'appdir'])



if __name__ == '__main__':
    unittest.main()
