"""MicBridge capture policy tests (pure PipeWire reachable under Pulse)."""
from __future__ import annotations

import os
import sys
import types
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import mic as mic_mod  # noqa: E402
from ds5.audio import AudioError  # noqa: E402
from ds5.mic import MicBridge  # noqa: E402


class _Proc:
    def __init__(self, rc=None):
        self.returncode = rc
        self.stdout = mock.Mock()

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


class _Backend:
    def __init__(self, name='pulse'):
        self.name = name


class CapturePolicyTests(unittest.TestCase):
    def setUp(self):
        self.backend_pulse = _Backend('pulse')
        self.backend_pw = _Backend('pipewire')

    def test_default_policy_and_new_attributes(self):
        b = MicBridge(source='src')
        self.assertEqual(b.capture_policy, 'legacy')
        self.assertIsNone(b.source_pipewire)
        b2 = MicBridge(source='src', capture_policy='pipewire',
                       source_pipewire='pw-node')
        self.assertEqual(b2.capture_policy, 'pipewire')
        self.assertEqual(b2.source_pipewire, 'pw-node')
        self.assertEqual(
            MicBridge(source='src', capture_policy='bogus').capture_policy,
            'legacy')

    def test_legacy_pulse_backend_pwcat_still_rejected_by_guard(self):
        b = MicBridge(source='src', capture_backend='pwcat',
                      backend=self.backend_pulse)
        with mock.patch.object(mic_mod.subprocess, 'Popen') as popen:
            with self.assertRaises(AudioError) as cm:
                b._spawn_capture('src')
        self.assertIn('unavailable on the Pulse audio backend',
                      str(cm.exception))
        popen.assert_not_called()

    def test_policy_pipewire_bypasses_pulse_guard_and_captures_pw_node(self):
        b = MicBridge(source='pulse-src', capture_policy='pipewire',
                      capture_backend='pwcat', backend=self.backend_pulse)
        proc = _Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=True) as raw, \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, name = b._spawn_capture('pulse-src')
        self.assertIs(got, proc)
        self.assertEqual(name, 'pwcat')
        raw.assert_called_once_with()
        self.assertEqual(popen.call_count, 1)
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], 'pw-cat')
        self.assertIn('--record', cmd)
        self.assertIn('--raw', cmd)
        self.assertIn('--channels=1', cmd)
        self.assertEqual(cmd[-2:], ['--target=pulse-src', '-'])
        self.assertFalse(any(arg.startswith('--latency') for arg in cmd))

    def test_policy_pipewire_requires_raw_and_uses_source_pipewire(self):
        b = MicBridge(source='pulse-src', capture_policy='pipewire',
                      backend=self.backend_pulse,
                      source_pipewire='pw-sink-node')
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=False), \
                mock.patch.object(mic_mod.subprocess, 'Popen') as popen:
            with self.assertRaises(AudioError):
                b._spawn_capture('pulse-src')
        popen.assert_not_called()

        proc = _Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, name = b._spawn_capture('pulse-src')
        self.assertIs(got, proc)
        self.assertEqual(name, 'pwcat')
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[-2:], ['--target=pw-sink-node', '-'])

    def test_policy_pipewire_nondefault_latency_before_target(self):
        b = MicBridge(source='pw-node', capture_policy='pipewire',
                      capture_latency_ms=40, capture_process_time_ms=15,
                      backend=self.backend_pulse)
        proc = _Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            b._spawn_capture('pw-node')
        cmd = popen.call_args.args[0]
        self.assertEqual(
            cmd[cmd.index('--latency=40ms'):],
            ['--latency=40ms', '--target=pw-node', '-'])
        self.assertNotIn('--latency-msec=40', cmd)

    def test_policy_pulse_only_parec_and_never_falls_back_to_pwcat(self):
        b = MicBridge(source='pulse-src', capture_policy='pulse',
                      capture_backend='pwcat', backend=self.backend_pw)
        dead = _Proc(rc=1)
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw') as raw, \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=dead) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            with self.assertRaises(AudioError) as cm:
                b._spawn_capture('pulse-src')
        self.assertIn('parec exited rc=1', str(cm.exception))
        self.assertEqual(popen.call_count, 1)
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], 'parec')
        self.assertIn('--device=pulse-src', cmd)
        self.assertIn('--latency-msec=20', cmd)
        self.assertIn('--process-time-msec=10', cmd)
        raw.assert_not_called()

    def test_policy_pulse_success_uses_parec_even_with_pw_output(self):
        b = MicBridge(source='pulse-src', capture_policy='pulse',
                      capture_backend='auto', backend=self.backend_pw)
        proc = _Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw') as raw, \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, name = b._spawn_capture('pulse-src')
        self.assertIs(got, proc)
        self.assertEqual(name, 'parec')
        self.assertEqual(popen.call_args.args[0][0], 'parec')
        raw.assert_not_called()

    def test_policy_auto_pulse_backend_prefers_parec(self):
        b = MicBridge(source='pulse-src', capture_policy='auto',
                      capture_backend='auto', backend=self.backend_pulse)
        proc = _Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw') as raw, \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, name = b._spawn_capture('pulse-src')
        self.assertIs(got, proc)
        self.assertEqual(name, 'parec')
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(popen.call_args.args[0][0], 'parec')
        raw.assert_not_called()

    def test_policy_auto_pulse_failure_falls_back_once_to_pwcat(self):
        b = MicBridge(source='pulse-src', capture_policy='auto',
                      capture_backend='auto', backend=self.backend_pulse,
                      source_pipewire='pw-node')
        dead = _Proc(rc=1)
        live = _Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=True) as raw, \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  side_effect=[dead, live]) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, name = b._spawn_capture('pulse-src')
        self.assertIs(got, live)
        self.assertEqual(name, 'pwcat')
        self.assertEqual(raw.call_count, 1)
        self.assertEqual(popen.call_count, 2)
        first = popen.call_args_list[0].args[0]
        second = popen.call_args_list[1].args[0]
        self.assertEqual(first[0], 'parec')
        self.assertEqual(second[0], 'pw-cat')
        self.assertEqual(second[-2:], ['--target=pw-node', '-'])
        dead.stdout.close.assert_called_once_with()

    def test_policy_auto_pulse_failure_without_raw_does_not_fallback(self):
        b = MicBridge(source='pulse-src', capture_policy='auto',
                      backend=self.backend_pulse)
        dead = _Proc(rc=1)
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=False), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=dead) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            with self.assertRaises(AudioError):
                b._spawn_capture('pulse-src')
        self.assertEqual(popen.call_count, 1)

    def test_policy_auto_nonpulse_backend_pwcat_first_then_parec(self):
        b = MicBridge(source='pulse-src', capture_policy='auto',
                      capture_backend='auto', backend=self.backend_pw,
                      source_pipewire='pw-node')
        dead = _Proc(rc=2)
        live = _Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  side_effect=[dead, live]) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, name = b._spawn_capture('pulse-src')
        self.assertIs(got, live)
        self.assertEqual(name, 'parec')
        self.assertEqual(popen.call_count, 2)
        first = popen.call_args_list[0].args[0]
        second = popen.call_args_list[1].args[0]
        self.assertEqual(first[0], 'pw-cat')
        self.assertEqual(first[-2:], ['--target=pw-node', '-'])
        self.assertEqual(second[0], 'parec')
        self.assertIn('--device=pulse-src', second)

    def test_policy_auto_nonpulse_without_raw_uses_parec(self):
        b = MicBridge(source='pulse-src', capture_policy='auto',
                      backend=self.backend_pw)
        live = _Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=False), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=live) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, name = b._spawn_capture('pulse-src')
        self.assertIs(got, live)
        self.assertEqual(name, 'parec')
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(popen.call_args.args[0][0], 'parec')

    def test_policy_auto_fallback_once_no_infinite_loop(self):
        b = MicBridge(source='pulse-src', capture_policy='auto',
                      backend=self.backend_pw, source_pipewire='pw-node')
        dead1 = _Proc(rc=1)
        dead2 = _Proc(rc=3)
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  side_effect=[dead1, dead2]) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            with self.assertRaises(AudioError) as cm:
                b._spawn_capture('pulse-src')
        self.assertEqual(popen.call_count, 2)
        msg = str(cm.exception)
        self.assertIn('pwcat exited rc=1', msg)
        self.assertIn('parec exited rc=3', msg)


class DefaultArgvRegressionTests(unittest.TestCase):
    def test_legacy_default_and_source_pipewire_ignored(self):
        b = MicBridge(source='src', capture_policy='legacy',
                      capture_backend='auto',
                      source_pipewire='should-be-ignored',
                      backend=_Backend('pipewire'))
        proc = _Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            got, name = b._spawn_capture('src')
        self.assertIs(got, proc)
        self.assertEqual(name, 'pwcat')
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd, [
            'pw-cat', '--record', '--raw', '--format=f32',
            '--rate=48000', '--channels=1', '--target=src', '-'])
        self.assertFalse(any(arg.startswith('--latency') for arg in cmd))

    def test_policy_pulse_nondefault_latency_process(self):
        b = MicBridge(source='pulse-src', capture_policy='pulse',
                      capture_latency_ms=40, capture_process_time_ms=15)
        proc = _Proc()
        with mock.patch.object(mic_mod, 'pw_cat_supports_raw') as raw, \
                mock.patch.object(mic_mod.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            b._spawn_capture('pulse-src')
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[-3:], ['--device=pulse-src',
                                    '--latency-msec=40',
                                    '--process-time-msec=15'])
        raw.assert_not_called()


if __name__ == '__main__':
    unittest.main()
