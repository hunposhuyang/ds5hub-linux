"""Tests for tools/build_appimage.sh package copy helpers (no build)."""
from __future__ import annotations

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


if __name__ == '__main__':
    unittest.main()
