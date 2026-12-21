"""Regression tests for shell installer/build helper behaviors."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _shell_function(script, name):
    lines = script.read_text(encoding='utf-8').splitlines()
    start = lines.index(f'{name}() {{')
    for end in range(start + 1, len(lines)):
        if lines[end] == '}':
            return '\n'.join(lines[start:end + 1])
    raise AssertionError(f'unterminated shell function: {name}')


class InstallerInvokeRootTests(unittest.TestCase):
    def _run_invoke(self, installer, *, owner='0', uid='1000',
                    tool_owner=None, tool_mode='644',
                    pkexec_owner=None, sudo_owner=None,
                    pkexec_mode=None, sudo_mode=None,
                    pkexec_present=True, sudo_present=True,
                    pkexec_exit=0, sudo_exit=0, safe_path=None,
                    pkexec_symlink=False, pkexec_target=None):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        tmp_path = Path(tmp)
        fakebin = tmp_path / 'fakebin'
        fakebin.mkdir()
        tools = []
        if pkexec_present:
            tools.append(('pkexec', pkexec_exit))
        if sudo_present:
            tools.append(('sudo', sudo_exit))
        for tool, exit_code in tools:
            path = fakebin / tool
            if tool == 'pkexec' and pkexec_target is not None:
                path.symlink_to(pkexec_target)
                continue
            path.write_text(
                '#!/bin/sh\n'
                'name=${0##*/}\n'
                'printf "%s\\n" "$@" > "$CAPTURE_DIR/$name.args"\n'
                'cat > "$CAPTURE_DIR/$name.stdin"\n'
                f'exit {int(exit_code)}\n')
            path.chmod(0o755)
            if tool == 'pkexec' and pkexec_symlink:
                target = fakebin / 'pkexec-real'
                path.rename(target)
                path.symlink_to('pkexec-real')
        # The invoke subshell resets PATH to SAFE_PATH before running `env`,
        # so keep an env binary next to the fake tools (SAFE_PATH defaults to
        # fakebin only in these tests).
        for needed in ('env', 'cat'):
            needed_bin = shutil.which(needed) or f'/usr/bin/{needed}'
            if os.path.exists(needed_bin):
                (fakebin / needed).symlink_to(needed_bin)
        capture = tmp_path / 'capture'
        capture.mkdir()
        rv_script = tmp_path / 'setup_root.sh'
        rv_script.write_text('#!/bin/sh\necho root\n')
        rv_script.chmod(0o644)
        func = _shell_function(installer, 'invoke_root_sh')
        harness = tmp_path / 'harness.sh'
        harness.write_text(
            '#!/bin/sh\n'
            'SAFE_PATH="${FAKE_SAFE_PATH:-$FAKE_BIN_DIR}"\n'
            + func + '\n'
            'id() {\n'
            '    case "$1" in\n'
            '        -u) printf "%s\\n" "${FAKE_UID:-1000}" ;;\n'
            '        *) command id "$@" ;;\n'
            '    esac\n'
            '}\n'
            'stat() {\n'
            '    case "$*" in\n'
            '        *" %u "*)\n'
            '            case "$*" in\n'
            '                *"/pkexec"*)\n'
            '                    printf "%s\\n" "${FAKE_PKEXEC_OWNER:-${FAKE_TOOL_OWNER:-${FAKE_OWNER:-0}}}" ;;\n'
            '                *"/sudo"*)\n'
            '                    printf "%s\\n" "${FAKE_SUDO_OWNER:-${FAKE_TOOL_OWNER:-${FAKE_OWNER:-0}}}" ;;\n'
            '                *) printf "%s\\n" "${FAKE_OWNER:-0}" ;;\n'
            '            esac\n'
            '            ;;\n'
            '        *" %a "*)\n'
            '            case "$*" in\n'
            '                *"/pkexec"*)\n'
            '                    printf "%s\\n" "${FAKE_PKEXEC_MODE:-${FAKE_TOOL_MODE:-644}}" ;;\n'
            '                *"/sudo"*)\n'
            '                    printf "%s\\n" "${FAKE_SUDO_MODE:-${FAKE_TOOL_MODE:-644}}" ;;\n'
            '                *) printf "644\\n" ;;\n'
            '            esac\n'
            '            ;;\n'
            '        *) command stat "$@" ;;\n'
            '    esac\n'
            '}\n'
            'readlink() {\n'
            '    case "${1:-}" in\n'
            '        -f)\n'
            '            shift\n'
            '            [ "${1:-}" = "--" ] && shift\n'
            '            command readlink -f -- "${1:-}" 2>/dev/null || printf "%s\\n" "${1:-}"\n'
            '            ;;\n'
            '        *) command readlink "$@" ;;\n'
            '    esac\n'
            '}\n'
            'invoke_root_sh "$RV_SCRIPT"\n'
            'rc=$?\n'
            'printf "RC=%s\\n" "$rc"\n'
            'exit "$rc"\n')
        env = dict(os.environ)
        env.update({
            'PATH': f'{fakebin}:/usr/bin:/bin',
            'FAKE_BIN_DIR': str(fakebin),
            'FAKE_OWNER': owner,
            'FAKE_UID': uid,
            'RV_SCRIPT': str(rv_script),
            'CAPTURE_DIR': str(capture),
        })
        if safe_path is not None:
            env['FAKE_SAFE_PATH'] = str(safe_path)
        if tool_owner is not None:
            env['FAKE_TOOL_OWNER'] = tool_owner
        if tool_mode is not None:
            env['FAKE_TOOL_MODE'] = tool_mode
        if pkexec_owner is not None:
            env['FAKE_PKEXEC_OWNER'] = pkexec_owner
        if sudo_owner is not None:
            env['FAKE_SUDO_OWNER'] = sudo_owner
        if pkexec_mode is not None:
            env['FAKE_PKEXEC_MODE'] = pkexec_mode
        if sudo_mode is not None:
            env['FAKE_SUDO_MODE'] = sudo_mode
        proc = subprocess.run(
            ['/bin/sh', str(harness)], env=env,
            capture_output=True, text=True, timeout=30)
        return proc, capture, rv_script

    def test_root_owned_release_script_accepted_and_pkexec_preferred(self):
        for rel in ('tools/install.sh', 'tools/install-source.sh'):
            with self.subTest(installer=rel):
                proc, capture, rv_script = self._run_invoke(ROOT / rel)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn('RC=0', proc.stdout)
                self.assertTrue((capture / 'pkexec.args').is_file())
                self.assertFalse((capture / 'sudo.args').exists())
                self.assertEqual(
                    (capture / 'pkexec.stdin').read_text(), rv_script.read_text())
                self.assertEqual(
                    (capture / 'pkexec.args').read_text().splitlines(),
                    ['/bin/sh', '-s', '--'])

    def test_untrusted_owner_still_rejected(self):
        for rel in ('tools/install.sh', 'tools/install-source.sh'):
            with self.subTest(installer=rel):
                proc, capture, _script = self._run_invoke(
                    ROOT / rel, owner='44444')
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('所有者不受信任', proc.stderr)
                self.assertFalse((capture / 'pkexec.args').exists())
                self.assertFalse((capture / 'sudo.args').exists())

    def test_privilege_tool_owner_and_mode_are_validated(self):
        installer = ROOT / 'tools/install.sh'
        cases = (
            ('non_root_owner', {'tool_owner': '44444'}, '所有者不是 root'),
            ('group_writable', {'tool_mode': '775'}, '组/其他用户可写'),
            ('world_writable', {'tool_mode': '757'}, '组/其他用户可写'),
        )
        for label, kwargs, needle in cases:
            with self.subTest(case=label):
                proc, capture, _script = self._run_invoke(
                    installer, **kwargs)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(needle, proc.stderr)
                self.assertIn('RC=127', proc.stdout)
                self.assertFalse((capture / 'pkexec.args').exists())
                self.assertFalse((capture / 'sudo.args').exists())

        # A symlinked candidate is accepted when readlink -f resolves it to a
        # root-owned, non-group/world-writable executable; validation happens
        # on the resolved target (fake tool is renamed to pkexec-real).
        for rel in ('tools/install.sh', 'tools/install-source.sh'):
            with self.subTest(installer=rel):
                proc, capture, rv_script = self._run_invoke(
                    ROOT / rel, pkexec_symlink=True, sudo_present=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn('RC=0', proc.stdout)
                self.assertTrue((capture / 'pkexec-real.args').is_file())
                self.assertFalse((capture / 'sudo.args').exists())
                self.assertEqual(
                    (capture / 'pkexec-real.args').read_text().splitlines(),
                    ['/bin/sh', '-s', '--'])
                self.assertEqual(
                    (capture / 'pkexec-real.stdin').read_text(),
                    rv_script.read_text())

        # Symlink to a real root-owned executable is accepted after
        # resolution (the helper runs it with the script on stdin).
        real_root_tool = None
        for candidate in ('/bin/true', '/usr/bin/true', '/usr/bin/env'):
            try:
                st = os.stat(candidate)
            except OSError:
                continue
            if (stat.S_ISREG(st.st_mode) and st.st_uid == 0
                    and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                    and os.access(candidate, os.X_OK)):
                real_root_tool = candidate
                break
        self.assertIsNotNone(real_root_tool)
        for rel in ('tools/install.sh', 'tools/install-source.sh'):
            with self.subTest(installer=rel):
                proc, capture, _script = self._run_invoke(
                    ROOT / rel, pkexec_target=real_root_tool,
                    sudo_present=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn('RC=0', proc.stdout)
                self.assertFalse((capture / 'sudo.args').exists())

        # A symlink whose resolved target is untrusted/writable is rejected.
        for label, kwargs, needle in (
                ('owner', {'pkexec_owner': '44444'}, '所有者不是 root'),
                ('mode', {'pkexec_mode': '775'}, '组/其他用户可写')):
            with self.subTest(case=label):
                proc, capture, _script = self._run_invoke(
                    installer, pkexec_symlink=True, sudo_present=False,
                    **kwargs)
                self.assertEqual(proc.returncode, 127)
                self.assertIn(needle, proc.stderr)
                self.assertFalse((capture / 'pkexec-real.args').exists())

    def test_invalid_pkexec_with_valid_sudo_uses_sudo(self):
        for rel in ('tools/install.sh', 'tools/install-source.sh'):
            with self.subTest(installer=rel):
                proc, capture, rv_script = self._run_invoke(
                    ROOT / rel, pkexec_owner='44444', sudo_owner='0')
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn('RC=0', proc.stdout)
                self.assertIn('所有者不是 root', proc.stderr)
                self.assertFalse((capture / 'pkexec.args').exists())
                self.assertTrue((capture / 'sudo.args').is_file())
                self.assertEqual(
                    (capture / 'sudo.stdin').read_text(), rv_script.read_text())
                self.assertEqual(
                    (capture / 'sudo.args').read_text().splitlines(),
                    ['/bin/sh', '-s', '--'])

    def test_pkexec_failure_falls_back_to_sudo(self):
        for rel in ('tools/install.sh', 'tools/install-source.sh'):
            for code in (126, 127):
                with self.subTest(installer=rel, pkexec_exit=code):
                    proc, capture, rv_script = self._run_invoke(
                        ROOT / rel, pkexec_exit=code, sudo_exit=0)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn('RC=0', proc.stdout)
                    self.assertIn('回退使用 sudo', proc.stderr)
                    self.assertTrue((capture / 'pkexec.args').is_file())
                    self.assertTrue((capture / 'sudo.args').is_file())
                    self.assertEqual(
                        (capture / 'sudo.stdin').read_text(),
                        rv_script.read_text())

    def test_pkexec_failure_without_sudo_returns_failure(self):
        for rel in ('tools/install.sh', 'tools/install-source.sh'):
            with self.subTest(installer=rel):
                proc, capture, _script = self._run_invoke(
                    ROOT / rel, pkexec_exit=126, sudo_present=False)
                self.assertEqual(proc.returncode, 126)
                self.assertIn('RC=126', proc.stdout)
                self.assertTrue((capture / 'pkexec.args').is_file())
                self.assertFalse((capture / 'sudo.args').exists())

    def test_fixed_safe_path_ignores_caller_path(self):
        for rel in ('tools/install.sh', 'tools/install-source.sh'):
            with self.subTest(installer=rel):
                tmp = tempfile.mkdtemp()
                self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
                empty_safe = Path(tmp) / 'empty-safe-bin'
                empty_safe.mkdir()
                proc, capture, _script = self._run_invoke(
                    ROOT / rel, safe_path=empty_safe)
                self.assertEqual(proc.returncode, 127)
                self.assertIn('RC=127', proc.stdout)
                self.assertFalse((capture / 'pkexec.args').exists())
                self.assertFalse((capture / 'sudo.args').exists())


class RelativeDs5PythonTests(unittest.TestCase):
    def _fake_python(self, directory):
        py = directory / 'relpy'
        py.write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$*" > "$CAPTURE_FILE"\n'
            'exit 0\n')
        py.chmod(0o755)
        return py

    def _env(self, capture):
        env = dict(os.environ)
        env.update({
            'DS5_PYTHON': './relpy',
            'CAPTURE_FILE': str(capture),
        })
        return env

    def test_ds5ctl_resolves_relative_ds5_python_before_cd(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._fake_python(tmp_path)
            capture = tmp_path / 'args.txt'
            proc = subprocess.run(
                [str(ROOT / 'ds5ctl'), '--version'],
                cwd=str(tmp_path), env=self._env(capture),
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('-m ds5.cli --version',
                          capture.read_text())

    def test_ds5ui_resolves_relative_ds5_python_before_cd(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._fake_python(tmp_path)
            capture = tmp_path / 'args.txt'
            proc = subprocess.run(
                [str(ROOT / 'ds5ui'), '--test-arg'],
                cwd=str(tmp_path), env=self._env(capture),
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('-m ui.app --test-arg', capture.read_text())

    def test_install_source_check_resolves_relative_ds5_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._fake_python(tmp_path)
            capture = tmp_path / 'args.txt'
            proc = subprocess.run(
                ['/bin/sh', str(ROOT / 'tools' / 'install-source.sh'),
                 '--check'],
                cwd=str(tmp_path), env=self._env(capture),
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('-m ds5.envcheck --mode source',
                          capture.read_text())


class WorkflowRegressionTests(unittest.TestCase):
    def test_ci_checkout_drops_credentials_and_checks_sh_syntax(self):
        text = (ROOT / '.github/workflows/ci.yml').read_text(
            encoding='utf-8')
        self.assertIn('persist-credentials: false', text)
        self.assertIn('sh -n', text)
        self.assertIn('ds5ctl ds5ui', text)
        self.assertIn('compileall', text)

    def test_release_runs_unit_tests_before_building_artifacts(self):
        text = (ROOT / '.github/workflows/release.yml').read_text(
            encoding='utf-8')
        test_index = text.index('Run unit tests')
        build_index = text.index('Build versioned release artifacts')
        self.assertLess(test_index, build_index)
        self.assertIn('xvfb-run -a /usr/bin/python3 -m unittest discover -s tests',
                      text)
        self.assertIn('xvfb xauth', text)


if __name__ == '__main__':
    unittest.main()
