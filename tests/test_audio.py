"""Unit tests for ds5.audio and ds5.mic.

Run from the repository root with:
    .venv/bin/python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import mic  # noqa: E402
from ds5.audio import AlsaOut, AudioError, MonitorTap, float32_to_s16  # noqa: E402
from ds5.mic import MicBridge, MicDenoise  # noqa: E402


def _live_card():
    try:
        return audio.find_dualsense_card(prefer_bus='usb')
    except AudioError:
        return None


def _pactl_available():
    if not shutil.which('pactl'):
        return False
    rc, _, _ = audio._run_cmd(['pactl', 'info'], timeout=2.0)
    return rc == 0


def _pipewire_pulse_available():
    """True when pactl talks to PipeWire's pulse-compatible server."""
    if not shutil.which('pactl'):
        return False
    rc, out, _ = audio._run_cmd(['pactl', 'info'], timeout=2.0)
    return rc == 0 and 'pipewire' in (out or '').lower()


LIVE_CARD = _live_card()
PACTL_AVAILABLE = _pactl_available()
PIPEWIRE_PULSE_AVAILABLE = _pipewire_pulse_available()


def _estimate_snr(sig, freq, sr=48000):
    """Estimate narrowband tone SNR (middle section) by least-squares fit."""
    sig = np.asarray(sig, dtype=np.float64)
    sig = sig[len(sig) // 6: -len(sig) // 6]
    t = np.arange(len(sig)) / sr
    c = np.cos(2.0 * np.pi * freq * t)
    s = np.sin(2.0 * np.pi * freq * t)
    a = 2.0 * np.mean(sig * c)
    b = 2.0 * np.mean(sig * s)
    tone_power = (a * a + b * b) / 2.0
    residual = sig - (a * c + b * s)
    noise_power = float(np.mean(residual ** 2))
    return 10.0 * np.log10(tone_power / (noise_power + 1e-15))


class MicDenoiseTests(unittest.TestCase):
    def test_snr_improves_and_no_nan(self):
        sr = 48000
        t = np.arange(sr * 2, dtype=np.float64) / sr
        rng = np.random.default_rng(1234)
        noise = rng.normal(0.0, 0.05, len(t))
        tone = 0.25 * np.sin(2.0 * np.pi * 1000.0 * t)
        x = (noise + tone).astype(np.float32)

        dn = MicDenoise(strength=0.5)
        # Feed irregular blocks to exercise streaming/OLA buffering.
        blocks = []
        i = 0
        sizes = [100, 333, 480, 128, 777, 240, 512]
        k = 0
        while i < len(x):
            n = sizes[k % len(sizes)]
            blocks.append(dn.process(x[i:i + n]))
            i += n
            k += 1
        y = np.concatenate(blocks)
        self.assertEqual(len(y), len(x))
        self.assertTrue(np.all(np.isfinite(y)))
        snr_in = _estimate_snr(x, 1000.0)
        snr_out = _estimate_snr(y, 1000.0)
        self.assertGreater(snr_out, snr_in + 3.0,
                           f'SNR did not improve: {snr_in:.1f} -> {snr_out:.1f} dB')

    def test_noise_only_reduces_rms(self):
        sr = 48000
        rng = np.random.default_rng(7)
        x = rng.normal(0.0, 0.1, sr * 2).astype(np.float32)
        dn = MicDenoise(strength=0.5)
        y = np.concatenate([dn.process(x[i:i + 480]) for i in range(0, len(x), 480)])
        rms_in = float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))
        rms_out = float(np.sqrt(np.mean(y.astype(np.float64) ** 2)))
        self.assertTrue(np.all(np.isfinite(y)))
        self.assertLess(rms_out, rms_in * 0.7)

    def test_bypass_and_control(self):
        rng = np.random.default_rng(3)
        x = rng.normal(0.0, 0.1, 1000).astype(np.float32)
        dn = MicDenoise(threshold_db=-80.0)
        dn.set_enabled(False)
        y = dn.process(x)
        np.testing.assert_array_equal(y, x)
        dn.set_enabled(True)
        self.assertIs(dn.set_strength(0.0), dn)
        self.assertIs(dn.set_strength(5.0), dn)
        self.assertEqual(dn.strength, 1.0)
        dn.set_strength(-1.0)
        self.assertEqual(dn.strength, 0.0)
        # Strength changes attenuation floor range.
        floors = []
        for s in (0.0, 1.0):
            d = MicDenoise(strength=s)
            floors.append(d._floor_db)
        self.assertAlmostEqual(floors[0], -18.0)
        self.assertAlmostEqual(floors[1], -30.0)

    def test_highpass_removes_dc(self):
        sr = 48000
        x = np.full(sr, 0.5, dtype=np.float32)
        dn = MicDenoise(highpass=True)
        y = np.concatenate([dn.process(x[i:i + 480]) for i in range(0, len(x), 480)])
        self.assertTrue(np.all(np.isfinite(y)))
        # Ignore start-up transient.
        tail = y[len(y) // 2:]
        self.assertLess(float(np.sqrt(np.mean(tail.astype(np.float64) ** 2))), 0.05)

    def test_empty_block(self):
        dn = MicDenoise()
        y = dn.process(np.zeros(0, dtype=np.float32))
        self.assertEqual(y.shape, (0,))


class AlsaOutFormattingTests(unittest.TestCase):
    def test_float_to_s16_clip_and_convert(self):
        frames = np.array([
            [-2.0, -1.0, -0.5, 0.0],
            [0.5, 1.0, 2.0, np.nan],
        ], dtype=np.float32)
        out = float32_to_s16(frames)
        self.assertEqual(out.dtype, np.int16)
        self.assertEqual(out.shape, (2, 4))
        np.testing.assert_array_equal(
            out[0], np.array([-32768, -32768, -16384, 0], dtype=np.int16))
        np.testing.assert_array_equal(
            out[1], np.array([16384, 32767, 32767, 0], dtype=np.int16))

    def test_float_to_s16_shape_validation(self):
        with self.assertRaises(ValueError):
            float32_to_s16(np.zeros((10, 2), dtype=np.float32))
        with self.assertRaises(ValueError):
            float32_to_s16(np.zeros(10, dtype=np.float32))

    def test_write_interleaved_handles_partial_writes_and_recover(self):
        class FakeLib:
            def __init__(self):
                self.returns = [2, -32, 3]
                self.write_calls = []
                self.recover_calls = []

            def snd_pcm_writei(self, pcm, ptr, frames):
                self.write_calls.append(int(frames))
                if self.returns:
                    return self.returns.pop(0)
                return int(frames)

            def snd_pcm_recover(self, pcm, err, silent):
                self.recover_calls.append(int(err))
                return 0

        out = AlsaOut(card=99)
        fake = FakeLib()
        out._lib = fake
        out._pcm = object()  # mark as open for mock test
        frames = np.arange(20, dtype=np.int16).reshape(5, 4)
        out.write_interleaved(frames)
        self.assertEqual(fake.write_calls, [5, 3, 3])
        self.assertEqual(fake.recover_calls, [-32])

    def test_write_floats_uses_formatting(self):
        out = AlsaOut(card=99)
        captured = {}

        def fake_write(arr):
            captured['arr'] = arr.copy()

        out._write_all = fake_write
        floats = np.array([[0.0, 0.0, 0.0, 0.0],
                           [0.5, -0.5, 1.0, -2.0]], dtype=np.float32)
        out.write_floats(floats)
        arr = captured['arr']
        self.assertEqual(arr.dtype, np.int16)
        self.assertEqual(arr.shape, (2, 4))
        np.testing.assert_array_equal(
            arr[1], np.array([16384, -16384, 32767, -32768], dtype=np.int16))

    def test_close_always_closes_native_handle_if_drain_raises(self):
        class DrainFailLib:
            def __init__(self):
                self.closed = False

            def snd_pcm_drain(self, pcm):
                raise RuntimeError('drain boom')

            def snd_pcm_close(self, pcm):
                self.closed = True
                return 0

        out = AlsaOut(card=99)
        fake = DrainFailLib()
        out._lib = fake
        out._pcm = object()
        out.close()
        self.assertTrue(fake.closed)
        self.assertFalse(out.is_open)
        with self.assertRaises(AudioError):
            out.write_interleaved(np.zeros((1, 4), dtype=np.int16))

    def test_close_serializes_with_inflight_write(self):
        class BlockingLib:
            def __init__(self):
                self.started = threading.Event()
                self.release = threading.Event()
                self.events = []

            def snd_pcm_writei(self, pcm, ptr, frames):
                self.events.append('write-start')
                self.started.set()
                self.release.wait(2.0)
                self.events.append('write-end')
                return int(frames)

            def snd_pcm_drain(self, pcm):
                self.events.append('drain')
                return 0

            def snd_pcm_close(self, pcm):
                self.events.append('close')
                return 0

        out = AlsaOut(card=99)
        fake = BlockingLib()
        out._lib = fake
        out._pcm = object()
        write_errors = []

        def writer():
            try:
                out.write_interleaved(np.zeros((4, 4), dtype=np.int16))
            except BaseException as exc:  # pragma: no cover
                write_errors.append(exc)

        wt = threading.Thread(target=writer, daemon=True)
        wt.start()
        self.assertTrue(fake.started.wait(1.0))
        ct = threading.Thread(target=out.close, daemon=True)
        ct.start()
        time.sleep(0.02)
        self.assertTrue(ct.is_alive())
        self.assertNotIn('close', fake.events)
        fake.release.set()
        wt.join(timeout=1.0)
        ct.join(timeout=1.0)
        self.assertFalse(wt.is_alive())
        self.assertFalse(ct.is_alive())
        self.assertEqual(write_errors, [])
        self.assertEqual(fake.events,
                         ['write-start', 'write-end', 'drain', 'close'])

    def test_busy_open_error_is_informative(self):
        class BusyLib:
            def snd_pcm_open(self, pcm, name, stream, mode):
                return -16

            def snd_strerror(self, code):
                return b'Device or resource busy'

            def snd_pcm_close(self, pcm):
                return 0

        out = AlsaOut(card=7)
        with mock.patch.object(audio, '_ALSA_LIB', BusyLib()):
            with self.assertRaises(AudioError) as cm:
                out.open()
        msg = str(cm.exception).lower()
        self.assertIn('busy', msg)
        self.assertIn('hw:7,0', msg)
        self.assertIsNone(out._pcm)


class MonitorTapTests(unittest.TestCase):
    def test_parsing_fake_pipe(self):
        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)
        frames = np.arange(1, 9, dtype='<f4').reshape(4, 2)
        data = frames.tobytes()
        os.write(wfd, data)

        class FakeProc:
            def __init__(self):
                self.stdout = read_file
                self.returncode = None

            def poll(self):
                return None

            def terminate(self):
                self.returncode = 0

            def kill(self):
                self.returncode = -9

            def wait(self, timeout=None):
                return 0

        proc = FakeProc()
        tap = MonitorTap(source='fake.monitor')
        with mock.patch.object(audio.subprocess, 'Popen', return_value=proc):
            tap.start()
            try:
                first = tap.read(2, timeout=0.5)
                self.assertEqual(first.shape, (2, 2))
                np.testing.assert_allclose(first, frames[:2])
                second = tap.read(2, timeout=0.5)
                np.testing.assert_allclose(second, frames[2:4])
                # Timeout returns exact shape, zero-padded.
                third = tap.read(3, timeout=0.05)
                self.assertEqual(third.shape, (3, 2))
                self.assertEqual(third.dtype, np.float32)
                np.testing.assert_array_equal(third, np.zeros((3, 2), dtype=np.float32))
            finally:
                tap.close()
                os.close(wfd)
                try:
                    read_file.close()
                except Exception:
                    pass

    def test_four_channel_monitor_keeps_channel_order(self):
        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)
        frames = np.array([
            [0.1, 0.2, 0.3, 0.4],
            [0.5, 0.6, 0.7, 0.8],
        ], dtype='<f4')
        os.write(wfd, frames.tobytes())

        class FakeProc:
            stdout = read_file

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

        tap = MonitorTap(source='ds.monitor', channels=4)
        with mock.patch.object(audio.subprocess, 'Popen', return_value=FakeProc()):
            tap.start()
            try:
                got = tap.read(2, timeout=0.5)
            finally:
                tap.close()
                os.close(wfd)
                read_file.close()
        self.assertEqual(got.shape, (2, 4))
        np.testing.assert_allclose(got, frames)

    def test_read_without_start_raises(self):
        tap = MonitorTap(source='fake.monitor')
        with self.assertRaises(AudioError):
            tap.read(10, 0.01)

    def test_zero_timeout_returns_silence_and_caps_backlog(self):
        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)
        frames = np.arange(1, 201, dtype='<f4').reshape(100, 2)
        os.write(wfd, frames.tobytes())

        class FakeProc:
            def __init__(self):
                self.stdout = read_file
                self.returncode = None

            def poll(self):
                return None

            def terminate(self):
                self.returncode = 0

            def kill(self):
                self.returncode = -9

            def wait(self, timeout=None):
                return 0

        tap = MonitorTap(source='fake.monitor')
        with mock.patch.object(audio.subprocess, 'Popen', return_value=FakeProc()):
            tap.start()
            try:
                # Backlog is bounded to 4 * requested blocks, dropping the
                # oldest whole frames (100 frames -> keep newest 8 frames).
                got = tap.read(2, timeout=0.1)
                np.testing.assert_allclose(got, frames[92:94])
                for start in (94, 96, 98):
                    got = tap.read(2, timeout=0.1)
                    np.testing.assert_allclose(got, frames[start:start + 2])
                # Empty pipe with zero timeout pads with silence immediately.
                got = tap.read(2, timeout=0.0)
                np.testing.assert_array_equal(
                    got, np.zeros((2, 2), dtype=np.float32))
            finally:
                tap.close()
                os.close(wfd)
                try:
                    read_file.close()
                except Exception:
                    pass


class MonitorTapCleanupTests(unittest.TestCase):
    def test_failed_fallback_reaps_new_process_and_closes_stdout(self):
        class OldProc:
            def poll(self):
                return 1

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 1

        class NewProc:
            def __init__(self):
                self.stdout = mock.Mock()
                self.poll_rc = 1
                self.terminated = False
                self.killed = False
                self.wait_calls = []

            def poll(self):
                return self.poll_rc

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.wait_calls.append(timeout)
                return self.poll_rc

        tap = MonitorTap(source='fake.monitor', fallback=True, backend='auto')
        tap._proc = OldProc()
        tap._out_fd = 99
        tap._active_backend = 'parec'
        new_proc = NewProc()
        with mock.patch.object(audio, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(tap, '_spawn_pwcat',
                                  return_value=new_proc), \
                mock.patch.object(audio.time, 'sleep'):
            self.assertFalse(tap._maybe_fallback())
        new_proc.stdout.close.assert_called_once_with()
        self.assertTrue(new_proc.wait_calls)
        self.assertEqual(tap._active_backend, 'parec')

    def test_fallback_setup_failure_terminates_kills_and_reaps(self):
        class OldProc:
            def poll(self):
                return 1

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 1

        class BadStdout:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

            def fileno(self):
                raise OSError('bad fd')

        class NewProc:
            def __init__(self):
                self.stdout = BadStdout()
                self.terminated = False
                self.killed = False
                self.wait_calls = []

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.wait_calls.append(timeout)
                if not self.killed:
                    raise subprocess.TimeoutExpired('pw-cat', timeout)
                return 0

        tap = MonitorTap(source='fake.monitor', fallback=True, backend='auto')
        tap._proc = OldProc()
        tap._out_fd = 99
        tap._active_backend = 'parec'
        new_proc = NewProc()
        with mock.patch.object(audio, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(tap, '_spawn_pwcat',
                                  return_value=new_proc), \
                mock.patch.object(audio.time, 'sleep'):
            self.assertFalse(tap._maybe_fallback())
        self.assertTrue(new_proc.terminated)
        self.assertTrue(new_proc.killed)
        self.assertEqual(len(new_proc.wait_calls), 2)
        self.assertTrue(new_proc.stdout.closed)
        self.assertIsNone(tap._proc)
        self.assertIsNone(tap._out_fd)
        self.assertIsNone(tap._active_backend)

    def test_setup_proc_failure_reaps_and_does_not_commit_partial_state(self):
        class BadStdout:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

            def fileno(self):
                raise OSError('bad fd')

        class BadProc:
            def __init__(self):
                self.stdout = BadStdout()
                self.terminated = False
                self.killed = False
                self.wait_calls = []

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.wait_calls.append(timeout)
                if not self.killed:
                    raise subprocess.TimeoutExpired('parec', timeout)
                return 0

        proc = BadProc()
        tap = MonitorTap(source='fake.monitor')
        with self.assertRaises(OSError):
            tap._setup_proc(proc, 'parec')
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)
        self.assertEqual(len(proc.wait_calls), 2)
        self.assertTrue(proc.stdout.closed)
        self.assertIsNone(tap._proc)
        self.assertIsNone(tap._out_fd)
        self.assertIsNone(tap._active_backend)

    def test_setup_proc_failure_leaves_previous_proc_and_fd_consistent(self):
        class NewProc:
            def __init__(self):
                self.stdout = mock.Mock()
                self.stdout.fileno.return_value = 42
                self.terminated = False
                self.killed = False

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                return 0

        old_proc = mock.Mock()
        tap = MonitorTap(source='fake.monitor')
        tap._proc = old_proc
        tap._out_fd = 7
        tap._active_backend = 'parec'
        new_proc = NewProc()
        with mock.patch.object(audio.os, 'set_blocking',
                               side_effect=OSError('set_blocking failed')):
            with self.assertRaises(OSError):
                tap._setup_proc(new_proc, 'pwcat')
        self.assertTrue(new_proc.terminated)
        new_proc.stdout.close.assert_called_once_with()
        self.assertIs(tap._proc, old_proc)
        self.assertEqual(tap._out_fd, 7)
        self.assertEqual(tap._active_backend, 'parec')

    def test_start_reaps_parec_setup_failure_and_uses_pwcat_fallback(self):
        class BadStdout:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

            def fileno(self):
                raise OSError('bad parec fd')

        class BadProc:
            def __init__(self):
                self.stdout = BadStdout()
                self.terminated = False
                self.killed = False
                self.wait_calls = []

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.wait_calls.append(timeout)
                if not self.killed:
                    raise subprocess.TimeoutExpired('parec', timeout)
                return 0

        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)

        class GoodProc:
            stdout = read_file

            def poll(self):
                return None

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        bad = BadProc()
        good = GoodProc()
        tap = MonitorTap(source='fake.monitor', backend='auto', fallback=True)
        try:
            with mock.patch.object(tap, '_spawn_parec',
                                   return_value=bad), \
                    mock.patch.object(tap, '_spawn_pwcat',
                                      return_value=good), \
                    mock.patch.object(audio, 'pw_cat_supports_raw',
                                      return_value=True), \
                    mock.patch.object(audio.time, 'sleep'):
                tap.start()
            self.assertIs(tap._proc, good)
            self.assertEqual(tap._active_backend, 'pwcat')
            self.assertTrue(bad.terminated)
            self.assertTrue(bad.killed)
            self.assertEqual(len(bad.wait_calls), 2)
            self.assertTrue(bad.stdout.closed)
        finally:
            tap.close()
            try:
                os.close(wfd)
            except OSError:
                pass
            try:
                read_file.close()
            except Exception:
                pass

    def test_close_kills_and_waits_when_terminate_is_ignored(self):
        class StubbornProc:
            def __init__(self):
                self.stdout = mock.Mock()
                self.terminated = False
                self.killed = False
                self.wait_calls = []

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.wait_calls.append(timeout)
                if not self.killed:
                    raise subprocess.TimeoutExpired('parec', timeout)
                return 0

        proc = StubbornProc()
        tap = MonitorTap(source='fake.monitor')
        tap._proc = proc
        tap._out_fd = 99
        tap._active_backend = 'parec'
        tap.close()
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)
        self.assertEqual(len(proc.wait_calls), 2)
        proc.stdout.close.assert_called_once_with()
        self.assertIsNone(tap._proc)

    def test_read_timeout_none_survives_eof_fallback(self):
        old_r, old_w = os.pipe()
        os.close(old_w)
        old_file = os.fdopen(old_r, 'rb', buffering=0)
        new_r, new_w = os.pipe()
        new_file = os.fdopen(new_r, 'rb', buffering=0)

        class OldProc:
            stdout = old_file

            def poll(self):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        class NewProc:
            stdout = new_file

            def poll(self):
                return None

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        tap = MonitorTap(source='fake.monitor', fallback=True, backend='auto')
        old_proc = OldProc()
        new_proc = NewProc()
        tap._proc = old_proc
        tap._out_fd = old_file.fileno()
        os.set_blocking(tap._out_fd, False)
        tap._active_backend = 'parec'
        calls = {'n': 0}

        def fake_fallback():
            calls['n'] += 1
            tap._close_proc()
            tap._setup_proc(new_proc, 'pwcat')
            return True

        tap._maybe_fallback = fake_fallback
        result = {}

        def reader():
            try:
                result['frames'] = tap.read(1, timeout=None)
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            time.sleep(0.15)
            self.assertEqual(calls['n'], 1)
            self.assertTrue(
                thread.is_alive(),
                'timeout=None must not collapse to a short timeout')
            frame = np.array([[0.25, -0.5]], dtype='<f4')
            os.write(new_w, frame.tobytes())
            thread.join(timeout=1.5)
            self.assertFalse(thread.is_alive())
            self.assertNotIn('error', result)
            self.assertEqual(calls['n'], 1)
            np.testing.assert_allclose(result['frames'], frame)
        finally:
            try:
                os.close(new_w)
            except OSError:
                pass
            try:
                new_file.close()
            except Exception:
                pass
            try:
                old_file.close()
            except Exception:
                pass
            tap.close()

    def test_eof_fallback_is_attempted_once_per_read(self):
        rfd, wfd = os.pipe()
        os.close(wfd)
        read_file = os.fdopen(rfd, 'rb', buffering=0)

        class FakeProc:
            stdout = read_file

            def poll(self):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        tap = MonitorTap(source='fake.monitor', fallback=True)
        tap._proc = FakeProc()
        tap._out_fd = read_file.fileno()
        os.set_blocking(tap._out_fd, False)
        calls = {'n': 0}

        def fake_fallback():
            calls['n'] += 1
            return False

        tap._maybe_fallback = fake_fallback
        try:
            frames = tap.read(1, timeout=0.0)
            self.assertEqual(calls['n'], 1)
            self.assertEqual(frames.shape, (1, 2))
            np.testing.assert_allclose(frames, 0.0)
        finally:
            try:
                read_file.close()
            except Exception:
                pass
            tap.close()

    def test_close_interrupts_indefinite_read(self):
        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)

        class FakeProc:
            stdout = read_file

            def poll(self):
                return None

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        tap = MonitorTap(source='fake.monitor')
        tap._proc = FakeProc()
        tap._out_fd = read_file.fileno()
        os.set_blocking(tap._out_fd, False)
        tap._active_backend = 'parec'
        result = {}

        def reader():
            try:
                result['frames'] = tap.read(2, timeout=None)
            except BaseException as exc:  # pragma: no cover
                result['error'] = exc

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            time.sleep(0.05)
            tap.close()
            thread.join(timeout=1.0)
            self.assertFalse(thread.is_alive())
            self.assertNotIn('error', result)
            self.assertEqual(result['frames'].shape, (2, 2))
            np.testing.assert_array_equal(
                result['frames'], np.zeros((2, 2), dtype=np.float32))
        finally:
            try:
                os.close(wfd)
            except OSError:
                pass
            try:
                read_file.close()
            except Exception:
                pass

    def test_read_zero_or_negative_frames_returns_empty(self):
        tap = MonitorTap(source='fake.monitor')
        for n in (0, -1, -480):
            out = tap.read(n, timeout=0.01)
            self.assertEqual(out.shape, (0, 2))
            self.assertEqual(out.dtype, np.float32)

    def test_concurrent_start_spawns_single_process(self):
        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)

        class FakeProc:
            stdout = read_file

            def poll(self):
                return None

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        proc = FakeProc()
        spawned = []
        entered = threading.Event()
        release = threading.Event()

        def spawn(source):
            spawned.append(source)
            entered.set()
            release.wait(2.0)
            return proc

        tap = MonitorTap(source='fake.monitor', backend='parec')
        results = []

        def run_start():
            results.append(tap.start())

        try:
            with mock.patch.object(tap, '_spawn_parec',
                                   side_effect=spawn), \
                    mock.patch.object(audio.time, 'sleep'):
                thread = threading.Thread(target=run_start, daemon=True)
                thread.start()
                self.assertTrue(entered.wait(1.0))
                # A concurrent start is an idempotent no-op while the first
                # start has not published its process yet.
                self.assertIs(tap.start(), tap)
                release.set()
                thread.join(timeout=2.0)
                self.assertFalse(thread.is_alive())
            self.assertEqual(spawned, ['fake.monitor'])
            self.assertEqual(results, [tap])
            self.assertIs(tap._proc, proc)
            self.assertEqual(tap._active_backend, 'parec')
        finally:
            release.set()
            tap.close()
            try:
                os.close(wfd)
            except OSError:
                pass
            try:
                read_file.close()
            except Exception:
                pass

    def test_close_during_fallback_cancels_outside_lock_and_reaps(self):
        class OldProc:
            stdout = None

            def poll(self):
                return 1

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 1

        class NewProc:
            def __init__(self):
                self.stdout = mock.Mock()
                self.terminated = 0
                self.killed = 0
                self.wait_calls = []

            def poll(self):
                return None

            def terminate(self):
                self.terminated += 1

            def kill(self):
                self.killed += 1

            def wait(self, timeout=None):
                self.wait_calls.append(timeout)
                return 0

        old = OldProc()
        new = NewProc()
        entered = threading.Event()
        release = threading.Event()
        tap = MonitorTap(source='fake.monitor', fallback=True, backend='auto')
        tap._proc = old
        tap._out_fd = 99
        tap._active_backend = 'parec'
        result = []

        def run_fallback():
            try:
                result.append(tap._maybe_fallback())
            except BaseException as exc:  # pragma: no cover
                result.append(exc)

        try:
            with mock.patch.object(audio, 'pw_cat_supports_raw',
                                   return_value=True), \
                    mock.patch.object(audio.time, 'sleep'), \
                    mock.patch.object(
                        tap, '_spawn_pwcat',
                        side_effect=lambda source: (
                            entered.set(), release.wait(2.0), new)[-1]):
                thread = threading.Thread(target=run_fallback, daemon=True)
                thread.start()
                self.assertTrue(entered.wait(1.0))
                # The blocking fallback spawn must not hold MonitorTap._lock.
                acquired = tap._lock.acquire(blocking=False)
                if acquired:
                    tap._lock.release()
                self.assertTrue(acquired)
                t0 = time.monotonic()
                tap.close()
                self.assertLess(time.monotonic() - t0, 1.0)
                release.set()
                thread.join(timeout=2.0)
                self.assertFalse(thread.is_alive())
            self.assertEqual(result, [False])
            self.assertIsNone(tap._proc)
            self.assertIsNone(tap._out_fd)
            self.assertIsNone(tap._active_backend)
            self.assertTrue(new.terminated)
            self.assertTrue(new.wait_calls)
            new.stdout.close.assert_called_once_with()
        finally:
            release.set()
            tap.close()


class DiscoveryTests(unittest.TestCase):
    def test_card_absent_raises_clear_error(self):
        with tempfile.TemporaryDirectory() as d:
            empty_sys = os.path.join(d, 'sound')
            os.makedirs(empty_sys)
            cards_file = os.path.join(d, 'cards')
            Path(cards_file).write_text(
                ' 0 [HDMI           ]: HDA-Intel - HDA ATI HDMI\n'
                '                      HDA ATI HDMI at 0xdfb20000 irq 130\n',
                encoding='utf-8')
            old_sys, old_cards = audio.SYS_SOUND, audio.PROC_ASOUND_CARDS
            audio.SYS_SOUND = empty_sys
            audio.PROC_ASOUND_CARDS = cards_file
            try:
                self.assertEqual(audio.list_dualsense_cards(), [])
                with self.assertRaises(AudioError) as cm:
                    audio.find_dualsense_card()
                self.assertIn('No DualSense ALSA card', str(cm.exception))
            finally:
                audio.SYS_SOUND, audio.PROC_ASOUND_CARDS = old_sys, old_cards

    def test_fake_sysfs_card_and_preference(self):
        with tempfile.TemporaryDirectory() as d:
            sys_root = os.path.join(d, 'sound')
            os.makedirs(sys_root)
            for idx, product in ((4, '0ce6'), (6, '0df2')):
                card_dir = os.path.join(sys_root, f'card{idx}')
                dev_dir = os.path.join(card_dir, 'device')
                os.makedirs(dev_dir)
                Path(card_dir, 'id').write_text('Controller\n', encoding='utf-8')
                Path(dev_dir, 'idVendor').write_text('054c\n', encoding='utf-8')
                Path(dev_dir, 'idProduct').write_text(
                    product + '\n', encoding='utf-8')
            cards_file = os.path.join(d, 'cards')
            Path(cards_file).write_text(
                ' 4 [Controller     ]: USB-Audio - DualSense Wireless Controller\n'
                '                      Sony DualSense Wireless Controller at usb-0000:00:1\n'
                ' 6 [Controller     ]: USB-Audio - DualSense Edge Wireless Controller\n'
                '                      Sony DualSense Edge Wireless Controller at usb-0000:00:2\n',
                encoding='utf-8')
            old_sys, old_cards = audio.SYS_SOUND, audio.PROC_ASOUND_CARDS
            audio.SYS_SOUND = sys_root
            audio.PROC_ASOUND_CARDS = cards_file
            try:
                cards = audio.list_dualsense_cards()
                self.assertEqual([c['index'] for c in cards], [4, 6])
                self.assertEqual(audio.find_dualsense_card(prefer_bus='usb'), 4)
                self.assertEqual(
                    audio.find_dualsense_card(predicate=lambda c: c['is_edge']), 6)
                self.assertEqual(
                    audio.find_dualsense_card(prefer_name='edge'), 6)
            finally:
                audio.SYS_SOUND, audio.PROC_ASOUND_CARDS = old_sys, old_cards

    def test_proc_asound_cards_bluetooth_detection_uses_word_boundary(self):
        with tempfile.TemporaryDirectory() as d:
            cards_file = os.path.join(d, 'cards')
            Path(cards_file).write_text(
                ' 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n'
                '                      BTRFS Audio Controller at pci-0000:00:1f.3\n'
                ' 1 [BT             ]: BT - Headset\n'
                '                      BT Audio at pci-0000:00:2\n'
                ' 2 [Headset        ]: Bluetooth - Headset\n'
                '                      Sony Bluetooth Audio at pci-0000:00:3\n'
                ' 3 [BZ             ]: Audio - BlueZ\n'
                '                      BlueZ HFP Audio at pci-0000:00:4\n'
                ' 4 [BTUSB          ]: btusb - Bluetooth USB\n'
                '                      Bluetooth USB Audio at pci-0000:00:5\n',
                encoding='utf-8')
            cards = audio._parse_proc_asound_cards(cards_file)
        self.assertNotEqual(cards[0]['bus'], 'bt')
        self.assertEqual(cards[1]['bus'], 'bt')
        self.assertEqual(cards[2]['bus'], 'bt')
        self.assertEqual(cards[3]['bus'], 'bt')
        self.assertEqual(cards[4]['bus'], 'bt')

    def test_list_endpoints_filters_dualsense(self):
        cards = [{
            'index': 10,
            'name': 'alsa_card.usb-Sony_DualSense-00',
            'description': 'DualSense wireless controller',
            'properties': {'device.description': 'DualSense'},
        }, {
            'index': 11,
            'name': 'alsa_card.pci-0000_00_1f.3',
            'description': 'Built-in Audio',
            'properties': {},
        }]
        sinks = [{
            'index': 20,
            'name': 'alsa_output.usb-Sony_DualSense-00.sink',
            'description': 'DualSense sink',
            'properties': {},
        }]
        sources = [{
            'index': 21,
            'name': 'alsa_input.usb-Sony_DualSense-00.source',
            'description': 'DualSense mic',
            'properties': {},
        }, {
            'index': 22,
            'name': 'alsa_output.usb-Sony_DualSense-00.sink.monitor',
            'description': 'DualSense monitor',
            'properties': {'device.class': 'monitor'},
        }]

        def fake_run(cmd, timeout=3.0, **kwargs):
            if 'cards' in cmd:
                return 0, json.dumps(cards), ''
            if 'sinks' in cmd:
                return 0, json.dumps(sinks), ''
            if 'sources' in cmd:
                return 0, json.dumps(sources), ''
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            eps = audio.list_dualsense_endpoints()
        self.assertEqual([c['name'] for c in eps['cards']],
                         ['alsa_card.usb-Sony_DualSense-00'])
        self.assertEqual(eps['sinks'][0]['monitor'],
                         'alsa_output.usb-Sony_DualSense-00.sink.monitor')
        self.assertEqual(len(eps['sources']), 2)
        self.assertTrue(eps['sources'][1]['is_monitor'])


    def test_endpoints_text_fallback_for_old_pactl(self):
        card_text = (
            'Card #10\n'
            '\tName: alsa_card.usb-Sony_DualSense-00\n'
            '\tDriver: module-alsa-card.c\n'
            '\tProperties:\n'
            '\t\tdevice.description = "DualSense"\n')
        sink_text = (
            'Sink #20\n'
            '\tName: alsa_output.usb-Sony_DualSense-00.analog\n'
            '\tDescription: DualSense sink\n'
            '\tProperties:\n'
            '\t\tdevice.description = "DualSense"\n')
        source_text = (
            'Source #21\n'
            '\tName: alsa_input.usb-Sony_DualSense-00.mic\n'
            '\tDescription: DualSense mic\n'
            '\tProperties:\n'
            '\t\tdevice.description = "DualSense"\n'
            '\t\tdevice.class = "sound"\n')

        def fake_run(cmd, timeout=3.0, **kwargs):
            if cmd[:2] == ['pactl', '-f']:
                return 1, '', 'unknown option'
            if cmd == ['pactl', 'list', 'cards']:
                return 0, card_text, ''
            if cmd == ['pactl', 'list', 'sinks']:
                return 0, sink_text, ''
            if cmd == ['pactl', 'list', 'sources']:
                return 0, source_text, ''
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            eps = audio.list_dualsense_endpoints()
        self.assertEqual([c['name'] for c in eps['cards']],
                         ['alsa_card.usb-Sony_DualSense-00'])
        self.assertEqual(eps['sinks'][0]['monitor'],
                         'alsa_output.usb-Sony_DualSense-00.analog.monitor')
        self.assertEqual([s['name'] for s in eps['sources']],
                         ['alsa_input.usb-Sony_DualSense-00.mic'])
        self.assertFalse(eps['sources'][0]['is_monitor'])


class NullSinkHelperTests(unittest.TestCase):
    def test_create_null_sink_replaces_stale_and_returns_node_id(self):
        with mock.patch.object(audio, 'pw_node_id_by_name',
                               side_effect=[55, 77]) as find, \
                mock.patch.object(audio, '_pw_node_is_managed_null_sink',
                                  return_value=True) as managed, \
                mock.patch.object(audio, 'destroy_pw_node') as destroy, \
                mock.patch.object(
                    audio.subprocess, 'run',
                    return_value=mock.Mock(returncode=0, stdout='',
                                           stderr='')), \
                mock.patch.object(
                    audio, '_run_cmd',
                    return_value=(0, '1\tds5-test\tsink\n', '')):
            node_id = audio.create_null_sink('ds5-test', description='desc',
                                             channels=2, timeout=0.5)
        self.assertEqual(node_id, 77)
        managed.assert_called_once_with(
            'ds5-test', 55, description='desc', timeout=0.5, env=None)
        destroy.assert_called_once_with(55, timeout=0.5, env=None)
        self.assertEqual(find.call_args_list[0],
                         mock.call('ds5-test', timeout=0.5, env=None))

    def test_create_null_sink_failure_destroys_created_node(self):
        calls = []

        def lookup(name, timeout=3.0, env=None):
            calls.append(name)
            return None if len(calls) == 1 else 66

        with mock.patch.object(audio, 'pw_node_id_by_name',
                               side_effect=lookup), \
                mock.patch.object(audio, 'destroy_pw_node') as destroy, \
                mock.patch.object(
                    audio.subprocess, 'run',
                    return_value=mock.Mock(returncode=0, stdout='',
                                           stderr='')), \
                mock.patch.object(audio, '_run_cmd', return_value=(0, '', '')):
            with self.assertRaises(AudioError):
                audio.create_null_sink('ds5-test', timeout=0.05)
        destroy.assert_called_once_with(66, timeout=0.05, env=None)


    def test_create_null_sink_rejects_foreign_existing_node(self):
        with mock.patch.object(audio, 'pw_node_id_by_name',
                               return_value=55), \
                mock.patch.object(audio, '_pw_node_is_managed_null_sink',
                                  return_value=False) as managed, \
                mock.patch.object(audio, 'destroy_pw_node') as destroy, \
                mock.patch.object(audio.subprocess, 'run') as run:
            with self.assertRaises(AudioError) as cm:
                audio.create_null_sink('ds5-test', description='desc',
                                       channels=2, timeout=0.5)
        self.assertIn('already in use', str(cm.exception))
        destroy.assert_not_called()
        run.assert_not_called()
        self.assertEqual(managed.call_count, 1)

    def test_pw_node_is_managed_null_sink_checks_type_and_ownership(self):
        managed_props = {
            'node.name': 'ds5-test',
            'media.class': 'Audio/Sink',
            'factory.name': 'support.null-audio-sink',
            'node.description': 'desc',
            'application.name': 'ds5hub-linux',
        }
        with mock.patch.object(audio, '_pw_node_props_by_id',
                               return_value=managed_props):
            self.assertTrue(audio._pw_node_is_managed_null_sink(
                'ds5-test', 55, description='desc'))
        legacy_props = dict(managed_props,
                            **{'application.name': 'dualsense-linux'})
        with mock.patch.object(audio, '_pw_node_props_by_id',
                               return_value=legacy_props):
            self.assertTrue(audio._pw_node_is_managed_null_sink(
                'ds5-test', 55, description='desc'))
        with mock.patch.object(audio, '_pw_node_props_by_id',
                               return_value={
                                   'node.name': 'ds5-test',
                                   'media.class': 'Audio/Sink',
                                   'factory.name': 'support.null-audio-sink',
                                   'node.description': 'other'}):
            self.assertFalse(audio._pw_node_is_managed_null_sink(
                'ds5-test', 55, description='desc'))
        with mock.patch.object(audio, '_pw_node_props_by_id',
                               return_value={
                                   'node.name': 'ds5-test',
                                   'media.class': 'Audio/Sink',
                                   'factory.name': 'support.null-audio-sink',
                                   'node.description': 'desc',
                                   'pulse.module.id': '42'}):
            self.assertFalse(audio._pw_node_is_managed_null_sink(
                'ds5-test', 55, description='desc'))
        with mock.patch.object(audio, '_pw_node_props_by_id',
                               return_value={
                                   'node.name': 'ds5-test',
                                   'media.class': 'Stream/Output/Audio',
                                   'node.description': 'desc'}):
            self.assertFalse(audio._pw_node_is_managed_null_sink(
                'ds5-test', 55, description='desc'))

    def test_pw_node_props_by_id_merges_pw_cli_info_when_pw_dump_fails(self):
        env = {'X': '1'}
        sparse = {'node.name': 'ds5-test', 'media.class': 'Audio/Sink'}
        full = {
            'node.name': 'ds5-test',
            'media.class': 'Audio/Sink',
            'factory.name': 'support.null-audio-sink',
            'application.name': 'ds5hub-linux',
        }
        with mock.patch.object(audio, '_pw_dump_objects',
                               return_value=None), \
                mock.patch.object(audio, '_pw_cli_nodes',
                                  return_value=[(55, sparse)]) as nodes, \
                mock.patch.object(audio, '_pw_cli_info_props',
                                  return_value=full) as info:
            props = audio._pw_node_props_by_id(55, timeout=1.5, env=env)
        self.assertEqual(props, full)
        nodes.assert_called_once_with(timeout=1.5, env=env)
        info.assert_called_once_with(55, timeout=1.5, env=env)
        with mock.patch.object(audio, '_pw_node_props_by_id',
                               return_value=props):
            self.assertTrue(audio._pw_node_is_managed_null_sink(
                'ds5-test', 55, description='desc', timeout=1.5, env=env))

    def test_create_null_sink_replaces_managed_stale_via_pw_cli_fallback(self):
        sparse = {'node.name': 'ds5-test'}
        full = {
            'node.name': 'ds5-test',
            'media.class': 'Audio/Sink',
            'factory.name': 'support.null-audio-sink',
            'application.name': 'ds5hub-linux',
        }
        with mock.patch.object(audio, '_pw_dump_objects',
                               return_value=None), \
                mock.patch.object(audio, '_pw_cli_nodes',
                                  return_value=[(55, sparse)]), \
                mock.patch.object(audio, '_pw_cli_info_props',
                                  return_value=full), \
                mock.patch.object(audio, 'pw_node_id_by_name',
                                  side_effect=[55, 77]), \
                mock.patch.object(audio, 'destroy_pw_node') as destroy, \
                mock.patch.object(
                    audio.subprocess, 'run',
                    return_value=mock.Mock(returncode=0, stdout='',
                                           stderr='')), \
                mock.patch.object(
                    audio, '_run_cmd',
                    return_value=(0, '1\tds5-test\tsink\n', '')):
            node_id = audio.create_null_sink(
                'ds5-test', description='desc', channels=2, timeout=0.5)
        self.assertEqual(node_id, 77)
        destroy.assert_called_once_with(55, timeout=0.5, env=None)

    def test_pipewire_virtual_sink_close_checks_owned_node_first(self):
        handle = audio.PipeWireVirtualSink('ds5-mic-dn', 88)
        with mock.patch.object(audio, '_pw_node_is_managed_null_sink',
                               return_value=False) as managed, \
                mock.patch.object(audio, 'destroy_pw_node') as destroy:
            handle.close()
        managed.assert_called_once_with('ds5-mic-dn', 88)
        destroy.assert_not_called()

        handle = audio.PipeWireVirtualSink('ds5-mic-dn', 89)
        with mock.patch.object(audio, '_pw_node_is_managed_null_sink',
                               return_value=True) as managed, \
                mock.patch.object(audio, 'destroy_pw_node') as destroy:
            handle.close()
            handle.close()
        managed.assert_called_once_with('ds5-mic-dn', 89)
        destroy.assert_called_once_with(89)

        handle = audio.PipeWireVirtualSink('ds5-mic-dn', 90)
        with mock.patch.object(
                audio, '_pw_node_props_by_id',
                return_value={'node.name': 'other-app',
                              'media.class': 'Audio/Sink',
                              'factory.name': 'support.null-audio-sink',
                              'application.name': 'other'}), \
                mock.patch.object(audio, 'destroy_pw_node') as destroy:
            handle.close()
        destroy.assert_not_called()

    def test_create_null_sink_validates_channels_and_builds_position(self):
        for bad in (0, 9, -1, 'abc'):
            with self.subTest(bad=bad):
                with mock.patch.object(audio, 'pw_node_id_by_name') as find:
                    with self.assertRaises(AudioError):
                        audio.create_null_sink('ds5-test', channels=bad)
                find.assert_not_called()

        cases = {1: 'MONO', 2: 'FL FR', 3: 'FL FR AUX0',
                 8: 'FL FR AUX0 AUX1 AUX2 AUX3 AUX4 AUX5'}
        for channels, position in cases.items():
            with self.subTest(channels=channels):
                proc = mock.Mock(returncode=0, stdout='', stderr='')
                with mock.patch.object(audio, 'pw_node_id_by_name',
                                       side_effect=[None, 77]), \
                        mock.patch.object(audio.subprocess, 'run',
                                          return_value=proc) as run, \
                        mock.patch.object(
                            audio, '_run_cmd',
                            return_value=(0, '1\tds5-test\tsink\n', '')):
                    node_id = audio.create_null_sink(
                        'ds5-test', channels=str(channels), timeout=0.05)
                self.assertEqual(node_id, 77)
                props = run.call_args.args[0][3]
                self.assertIn(f'audio.position=[{position}]', props)


class MicBridgeDegradeTests(unittest.TestCase):
    def test_start_raises_without_source_and_stop_is_safe(self):
        b = MicBridge(source=None)
        with mock.patch.object(mic, 'find_dualsense_source', return_value=None):
            with self.assertRaises(AudioError):
                b.start()
        b.stop()
        b.stop()
        st = b.status()
        self.assertFalse(st['active'])
        self.assertIn('source', st)
        self.assertIn('sink', st)
        self.assertIn('level', st)


class MicBridgeCleanupTests(unittest.TestCase):
    def test_stop_destroys_owned_sink_and_is_idempotent(self):
        b = MicBridge(source='fake')
        b._sink_node_id = 4242
        with mock.patch.object(mic, 'destroy_pw_node') as destroy:
            b.stop()
            b.stop()
        destroy.assert_called_once_with(4242)
        self.assertIsNone(b._sink_node_id)

    def test_pump_unexpected_exit_destroys_sink_and_processes(self):
        import threading
        b = MicBridge(source='fake')
        b._sink_node_id = 77
        rfd, wfd = os.pipe()
        os.close(wfd)
        read_file = os.fdopen(rfd, 'rb', buffering=0)

        class FakeProc:
            def __init__(self, stdout=None):
                self.stdout = stdout
                self.stdin = None
                self.returncode = None
                self.terminated = False

            def poll(self):
                return self.returncode

            def terminate(self):
                self.terminated = True
                self.returncode = 0

            def kill(self):
                self.returncode = -9

            def wait(self, timeout=None):
                return self.returncode or 0

        cap = FakeProc(stdout=read_file)
        play = FakeProc()
        b._cap = cap
        b._play = play
        b._denoise = b.denoise
        b._thread = threading.current_thread()
        with mock.patch.object(mic, 'destroy_pw_node') as destroy:
            b._pump()
        destroy.assert_called_once_with(77)
        self.assertIsNone(b._sink_node_id)
        self.assertIsNone(b._cap)
        self.assertIsNone(b._play)
        self.assertFalse(b._active)
        try:
            read_file.close()
        except Exception:
            pass


class HostEnvTests(unittest.TestCase):
    def test_host_env_strips_appimage_and_python_override_keys(self):
        injected = {key: f'/injected/{key}' for key in audio._STRIPPED_ENV_KEYS}
        preserved = {
            'XDG_RUNTIME_DIR': '/run/user/1000',
            'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1000/bus',
            'PULSE_SERVER': 'unix:/run/user/1000/pulse/native',
            'DISPLAY': ':0',
        }
        with mock.patch.dict(os.environ, {**injected, **preserved}, clear=False):
            env = audio.host_env()
            for key in audio._STRIPPED_ENV_KEYS:
                self.assertNotIn(key, env)
            for key, value in preserved.items():
                self.assertEqual(env.get(key), value)
            # host_env returns a copy, leaving the process environment intact.
            self.assertEqual(os.environ.get('LD_LIBRARY_PATH'),
                             injected['LD_LIBRARY_PATH'])

    def test_run_cmd_defaults_and_preserves_explicit_env(self):
        result = mock.Mock(returncode=0, stdout='ok\n', stderr='')
        with mock.patch.object(audio, 'host_env', return_value={'HOST': '1'}), \
                mock.patch.object(audio.subprocess, 'run', return_value=result) as run:
            self.assertEqual(audio._run_cmd(['tool', 'arg']),
                             (0, 'ok\n', ''))
            self.assertEqual(run.call_args.kwargs['env'], {'HOST': '1'})
            audio._run_cmd(['tool'], env={'EXPLICIT': '1'})
            self.assertEqual(run.call_args.kwargs['env'], {'EXPLICIT': '1'})


    def test_run_cmd_requests_replacement_decoding(self):
        result = mock.Mock(returncode=0, stdout='ok', stderr='')
        with mock.patch.object(audio.subprocess, 'run',
                               return_value=result) as run:
            audio._run_cmd(['tool'])
        self.assertEqual(run.call_args.kwargs.get('errors'), 'replace')


class PwCatCapabilityTests(unittest.TestCase):
    def setUp(self):
        self._old_cache = audio._PW_CAT_RAW_SUPPORT
        audio._PW_CAT_RAW_SUPPORT = None

    def tearDown(self):
        audio._PW_CAT_RAW_SUPPORT = self._old_cache

    def test_pipewire_0_3_48_help_without_raw_is_unsupported(self):
        proc = mock.Mock(stdout=(
            'Usage: pw-cat [options]\n'
            '  -P, --properties   Set properties\n'),
            stderr='', returncode=0)
        with mock.patch.object(audio, 'host_env', return_value={'PATH': '/bin'}), \
                mock.patch.object(audio.subprocess, 'run',
                                  return_value=proc) as run:
            self.assertFalse(audio.pw_cat_supports_raw())
        self.assertEqual(run.call_args.args[0], ['pw-cat', '--help'])
        self.assertEqual(run.call_args.kwargs['env'], {'PATH': '/bin'})

    def test_help_with_raw_and_properties_is_supported_and_cached(self):
        proc = mock.Mock(stdout=(
            'Usage: pw-cat [options]\n'
            '  --raw                 Raw stream\n'
            '  -P, --properties      Set properties\n'),
            stderr='', returncode=0)
        with mock.patch.object(audio.subprocess, 'run',
                               return_value=proc) as run:
            self.assertTrue(audio.pw_cat_supports_raw())
            self.assertTrue(audio.pw_cat_supports_raw())
        self.assertEqual(run.call_count, 1)

    def test_help_with_raw_without_properties_is_unsupported(self):
        proc = mock.Mock(stdout='Usage: pw-cat [options]\n  --raw\n',
                         stderr='', returncode=0)
        with mock.patch.object(audio.subprocess, 'run', return_value=proc):
            self.assertFalse(audio.pw_cat_supports_raw())

    def test_missing_pw_cat_is_unsupported(self):
        with mock.patch.object(audio.subprocess, 'run',
                               side_effect=FileNotFoundError('pw-cat')):
            self.assertFalse(audio.pw_cat_supports_raw())


def _pw_node(media_class, name, props=None):
    merged = {'media.class': media_class, 'node.name': name}
    merged.update(props or {})
    return {
        'type': 'PipeWire:Interface:Node',
        'id': 10,
        'info': {'props': merged},
    }


class CardNodeLookupTests(unittest.TestCase):
    def _lookup(self, func, card, nodes, rc=0, out=None,
                expect_pw_cli=False):
        if out is None:
            out = json.dumps(nodes)
        with mock.patch.object(audio, '_run_cmd',
                               return_value=(rc, out, '')) as run:
            result = func(card)
        if expect_pw_cli:
            self.assertEqual(run.call_args_list[0],
                             mock.call(['pw-dump'], timeout=5.0))
            self.assertEqual(run.call_args_list[1],
                             mock.call(['pw-cli', 'ls', 'Node'], timeout=5.0))
            self.assertEqual(run.call_count, 2)
        else:
            run.assert_called_once_with(['pw-dump'], timeout=5.0)
        return result

    def test_source_matches_dict_by_path_and_props(self):
        card = {
            'id': 'Controller',
            'index': 4,
            'name': 'DualSense Wireless Controller',
        }
        matching_props = [
            {'api.alsa.path': 'hw:4,0'},
            {'api.alsa.path': 'hw:Controller'},
            {'api.alsa.path': 'plughw:4'},
            {'api.alsa.path': 'plughw:Controller,0'},
            {'api.alsa.path': 'front:4'},
            {'api.alsa.path': 'front:4,0'},
            {'api.alsa.path': 'CARD=Controller'},
            {'api.alsa.path': 'hw:CARD=Controller,DEV=0'},
            {'api.alsa.card': '4'},
            {'api.alsa.pcm.card': '4'},
            {'api.alsa.card.id': 'Controller'},
            {'api.alsa.pcm.card.id': 'Controller'},
            {'api.alsa.card.name': 'DualSense Wireless Controller'},
        ]
        for props in matching_props:
            with self.subTest(props=props):
                node = _pw_node('Audio/Source', 'alsa_input.test', props)
                self.assertEqual(
                    self._lookup(audio.find_source_for_card, card, [node]),
                    'alsa_input.test')

    def test_sink_matches_dict_and_backward_compatible_strings_or_ints(self):
        card = {'id': 'Controller', 'index': 4}
        sink = _pw_node('Audio/Sink', 'alsa_output.test',
                        {'api.alsa.path': 'hw:4,0',
                         'api.alsa.card.id': 'Controller'})
        self.assertEqual(
            self._lookup(audio.find_sink_for_card, card, [sink]),
            'alsa_output.test')
        self.assertEqual(
            self._lookup(audio.find_sink_for_card, 'Controller', [sink]),
            'alsa_output.test')
        self.assertEqual(
            self._lookup(audio.find_sink_for_card, 4, [sink]),
            'alsa_output.test')
        self.assertEqual(
            self._lookup(audio.find_sink_for_card, '4', [sink]),
            'alsa_output.test')
        src = _pw_node('Audio/Source', 'alsa_input.test',
                       {'api.alsa.path': 'plughw:Controller'})
        self.assertEqual(
            self._lookup(audio.find_source_for_card, 'Controller', [src]),
            'alsa_input.test')

    def test_card_index_zero_matches(self):
        card = {'id': 'Controller', 'index': 0}
        node = _pw_node('Audio/Sink', 'alsa_output.zero',
                        {'api.alsa.path': 'hw:0,0'})
        self.assertEqual(
            self._lookup(audio.find_sink_for_card, card, [node]),
            'alsa_output.zero')

    def test_non_matching_cards_return_none_without_substring_matches(self):
        card = {'id': 'Controller', 'index': 4}
        nodes = [
            # Wrong media class.
            _pw_node('Audio/Sink', 'sink.only', {'api.alsa.path': 'hw:4,0'}),
        ]
        self.assertIsNone(
            self._lookup(audio.find_source_for_card, card, nodes))
        for path in ('hw:40', 'plughw:Controller_1', 'front:40,0',
                     'CARD=Controller_2', 'hw:Other'):
            with self.subTest(path=path):
                node = _pw_node('Audio/Source', 'alsa_input.other',
                                {'api.alsa.path': path})
                self.assertIsNone(
                    self._lookup(audio.find_source_for_card, card, [node]))
        node = _pw_node('Audio/Source', 'alsa_input.other',
                        {'api.alsa.card.id': 'Other',
                         'api.alsa.card': '9'})
        self.assertIsNone(
            self._lookup(audio.find_source_for_card, card, [node]))
        self.assertIsNone(
            self._lookup(audio.find_source_for_card, card, [], rc=1,
                         expect_pw_cli=True))
        self.assertIsNone(
            self._lookup(audio.find_source_for_card, card, [], out='not-json',
                         expect_pw_cli=True))

    def test_pw_cli_fallback_queries_info_when_ls_props_are_sparse(self):
        calls = []

        def fake_run(cmd, timeout=3.0, **kwargs):
            calls.append(list(cmd))
            if cmd == ['pw-dump']:
                return 1, '', 'pw-dump failed'
            if cmd == ['pw-cli', 'ls', 'Node']:
                return 0, (
                    '\tid 81, type PipeWire:Interface:Node/3\n'
                    '\t\tnode.name = "sink.full"\n'
                    '\t\tmedia.class = "Audio/Sink"\n'), ''
            if cmd == ['pw-cli', 'info', '81']:
                return 0, (
                    '*\tproperties:\n'
                    '*\t\tapi.alsa.card = "4"\n'
                    '*\t\tnode.name = "sink.full"\n'
                    '*\t\tmedia.class = "Audio/Sink"\n'), ''
            return 1, '', 'unexpected'

        card = {'id': 'Controller', 'index': 4}
        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            self.assertEqual(audio.find_sink_for_card(card), 'sink.full')
        self.assertIn(['pw-cli', 'info', '81'], calls)

    def test_strong_card_mismatch_does_not_fall_back_to_shared_name(self):
        # Two DualSense cards share the product name; a node with a strong
        # card id/index for the other card must not match by name.
        card_4 = {'id': 'Controller', 'index': 4,
                  'name': 'DualSense Wireless Controller'}
        node_3 = _pw_node('Audio/Sink', 'sink.card3', {
            'api.alsa.card': '3',
            'api.alsa.card.name': 'DualSense Wireless Controller',
            'api.alsa.path': 'hw:3',
        })
        node_4 = _pw_node('Audio/Sink', 'sink.card4', {
            'api.alsa.card': '4',
            'api.alsa.card.name': 'DualSense Wireless Controller',
            'api.alsa.path': 'hw:4',
        })
        self.assertEqual(
            self._lookup(audio.find_sink_for_card, card_4, [node_3, node_4]),
            'sink.card4')
        self.assertIsNone(
            self._lookup(audio.find_sink_for_card, card_4, [node_3]))
        # Weak name-only props are still accepted when no strong id exists.
        weak = _pw_node('Audio/Sink', 'sink.weak',
                        {'api.alsa.card.name': 'DualSense Wireless Controller'})
        self.assertEqual(
            self._lookup(audio.find_sink_for_card, card_4, [weak]),
            'sink.weak')


class MonitorTapCapabilityTests(unittest.TestCase):
    def test_parec_start_does_not_probe_or_spawn_pwcat(self):
        rfd, wfd = os.pipe()
        read_file = os.fdopen(rfd, 'rb', buffering=0)

        class FakeProc:
            stdout = read_file

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

        proc = FakeProc()
        tap = MonitorTap(source='fake.monitor', backend='auto')
        try:
            with mock.patch.object(tap, '_spawn_parec',
                                   return_value=proc) as parec, \
                    mock.patch.object(tap, '_spawn_pwcat') as pwcat, \
                    mock.patch.object(audio, 'pw_cat_supports_raw') as probe, \
                    mock.patch.object(audio.time, 'sleep'):
                tap.start()
            parec.assert_called_once_with('fake.monitor')
            pwcat.assert_not_called()
            probe.assert_not_called()
            self.assertEqual(tap._active_backend, 'parec')
        finally:
            tap.close()
            try:
                os.close(wfd)
            except OSError:
                pass
            try:
                read_file.close()
            except Exception:
                pass

    def test_old_pwcat_without_raw_not_spawned_when_parec_missing(self):
        tap = MonitorTap(source='fake.monitor', backend='auto')
        with mock.patch.object(audio, 'pw_cat_supports_raw',
                               return_value=False), \
                mock.patch.object(tap, '_spawn_pwcat') as pwcat, \
                mock.patch.object(tap, '_spawn_parec',
                                  side_effect=FileNotFoundError('parec')):
            with self.assertRaises(AudioError) as cm:
                tap.start()
        pwcat.assert_not_called()
        msg = str(cm.exception)
        self.assertIn('parec', msg)
        self.assertIn('pw-cat', msg)

    def test_explicit_pwcat_backend_unsupported_raises_clear_error(self):
        tap = MonitorTap(source='fake.monitor', backend='pwcat')
        with mock.patch.object(audio, 'pw_cat_supports_raw',
                               return_value=False), \
                mock.patch.object(tap, '_spawn_pwcat') as pwcat, \
                mock.patch.object(tap, '_spawn_parec') as parec:
            with self.assertRaises(AudioError) as cm:
                tap.start()
        pwcat.assert_not_called()
        parec.assert_not_called()
        self.assertIn('pw-cat', str(cm.exception))
        self.assertIn('--raw', str(cm.exception))

    def test_spawn_methods_pass_host_env(self):
        tap = MonitorTap(source='fake.monitor')
        with mock.patch.object(audio, 'host_env',
                               return_value={'HOST': '1'}), \
                mock.patch.object(audio.subprocess, 'Popen') as popen:
            tap._spawn_parec('fake.monitor')
            self.assertEqual(popen.call_args.kwargs['env'], {'HOST': '1'})
            tap._spawn_pwcat('fake.monitor')
            self.assertEqual(popen.call_args.kwargs['env'], {'HOST': '1'})


class _FakePopenProc:
    def __init__(self, rc=None):
        self.returncode = rc
        self.stdin = mock.Mock()
        self.stdout = mock.Mock()

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode if self.returncode is not None else 0


class PwOutBackendTests(unittest.TestCase):
    def test_old_pipewire_uses_pacat_float32le_with_channel_map(self):
        proc = _FakePopenProc()
        with mock.patch.object(audio, 'pw_cat_supports_raw',
                               return_value=False), \
                mock.patch.object(audio, 'host_env',
                                  return_value={'PATH': '/bin'}), \
                mock.patch.object(audio.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(audio.time, 'sleep'):
            out = audio.PwOut('dualsense-sink')
            out.open()
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], 'pacat')
        self.assertIn('--playback', cmd)
        self.assertIn('--raw', cmd)
        self.assertIn('--format=float32le', cmd)
        self.assertIn('--rate=48000', cmd)
        self.assertIn('--channels=4', cmd)
        self.assertIn('--channel-map=front-left,front-right,rear-left,rear-right',
                      cmd)
        self.assertIn('--device=dualsense-sink', cmd)
        self.assertEqual(popen.call_args.kwargs['env'], {'PATH': '/bin'})
        self.assertTrue(out.is_open)
        self.assertEqual(out._backend, 'pacat')
        frames = np.zeros((3, 4), dtype=np.float32)
        out.write_floats(frames)
        written = proc.stdin.write.call_args.args[0]
        self.assertEqual(len(written), frames.size * 4)

    def test_new_pipewire_prefers_pwcat_raw_s16(self):
        proc = _FakePopenProc()
        with mock.patch.object(audio, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(audio.subprocess, 'Popen',
                                  return_value=proc) as popen, \
                mock.patch.object(audio.time, 'sleep'):
            out = audio.PwOut('dualsense-sink')
            out.open()
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], 'pw-cat')
        self.assertIn('--raw', cmd)
        self.assertIn('-P', cmd)
        self.assertIn('--target=dualsense-sink', cmd)
        self.assertEqual(out._backend, 'pwcat')
        frames = np.zeros((3, 4), dtype=np.float32)
        out.write_floats(frames)
        self.assertEqual(len(proc.stdin.write.call_args.args[0]),
                         frames.size * 2)

    def test_pwcat_early_exit_falls_back_to_pacat(self):
        dead = _FakePopenProc(rc=1)
        live = _FakePopenProc()
        with mock.patch.object(audio, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(audio.subprocess, 'Popen',
                                  side_effect=[dead, live]) as popen, \
                mock.patch.object(audio.time, 'sleep'):
            out = audio.PwOut('dualsense-sink')
            out.open()
        self.assertEqual(popen.call_count, 2)
        self.assertEqual(popen.call_args_list[0].args[0][0], 'pw-cat')
        self.assertEqual(popen.call_args_list[1].args[0][0], 'pacat')
        self.assertEqual(out._backend, 'pacat')
        self.assertTrue(out.is_open)

    def test_all_backends_fail_raises_audio_error(self):
        with mock.patch.object(audio, 'pw_cat_supports_raw',
                               return_value=False), \
                mock.patch.object(audio.subprocess, 'Popen',
                                  side_effect=FileNotFoundError('pacat')):
            with self.assertRaises(AudioError):
                audio.PwOut('dualsense-sink').open()


class PwOutStreamInputTests(unittest.TestCase):
    def test_prefers_unique_stream_id_and_ignores_ambiguous_legacy_streams(self):
        out = audio.PwOut('dualsense-sink')
        out.node_name = 'ds5-haptics-123'
        legacy = [
            {'index': 1, 'sink': 10,
             'properties': {'application.name': 'ds5hub-linux'}},
            {'index': 2, 'sink': 10,
             'properties': {'application.name': 'ds5hub-linux'}},
        ]
        with mock.patch.object(audio, '_pactl_json_items',
                               return_value=legacy) as helper:
            self.assertIsNone(out._stream_input())
        helper.assert_called_once_with(
            'sink-inputs', timeout=3.0, env=None)

        mixed = [
            legacy[0],
            {'index': 3, 'sink': 10,
             'properties': {'application.name': 'ds5hub-linux',
                            'media.name': 'ds5-haptics-123'}},
        ]
        with mock.patch.object(audio, '_pactl_json_items',
                               return_value=mixed):
            item = out._stream_input()
        self.assertEqual(item['index'], 3)

        pwcat = [
            legacy[0],
            {'index': 4, 'sink': 10,
             'properties': {'node.name': 'ds5-haptics-123'}},
        ]
        with mock.patch.object(audio, '_pactl_json_items',
                               return_value=pwcat):
            item = out._stream_input()
        self.assertEqual(item['index'], 4)

    def test_text_fallback_retains_env_and_parses_sink_input_fields(self):
        out = audio.PwOut('dualsense-sink', env={'CUSTOM_ENV': '1'})
        out.node_name = 'ds5-haptics-123'
        calls = []

        def fake_run(cmd, timeout=3.0, **kwargs):
            calls.append((list(cmd), dict(kwargs)))
            if cmd[:2] == ['pactl', '-f']:
                return 1, '', 'unknown option'
            if cmd == ['pactl', 'list', 'sink-inputs']:
                return 0, (
                    'Sink Input #7\n'
                    '\tClient: 3\n'
                    '\tSink: 54\n'
                    '\tProperties:\n'
                    '\t\tapplication.name = "ds5hub-linux"\n'
                    '\t\tmedia.name = "ds5-haptics-123"\n'), ''
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            item = out._stream_input()
        self.assertIsNotNone(item)
        self.assertEqual(item['index'], 7)
        self.assertEqual(item['sink'], 54)
        self.assertEqual(item['properties']['media.name'], 'ds5-haptics-123')
        self.assertTrue(calls)
        for _cmd, kwargs in calls:
            self.assertEqual(kwargs.get('env', {}).get('CUSTOM_ENV'), '1')


class PwOutWriteTests(unittest.TestCase):
    class _Proc:
        def __init__(self, stdin=None, wait_effects=None):
            self.stdin = stdin
            self.stdout = None
            self.returncode = None
            self._wait_effects = list(wait_effects or [])
            self.terminated = 0
            self.killed = 0
            self.wait_calls = []

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated += 1

        def kill(self):
            self.killed += 1

        def wait(self, timeout=None):
            self.wait_calls.append(timeout)
            if self._wait_effects:
                effect = self._wait_effects.pop(0)
                if isinstance(effect, BaseException):
                    raise effect
                return effect
            return self.returncode

    def test_stalled_pipe_write_times_out_and_raises_audio_error(self):
        rfd, wfd = os.pipe()
        writer = os.fdopen(wfd, 'wb', buffering=0)
        os.set_blocking(wfd, False)
        try:
            while True:
                try:
                    os.write(wfd, b'\x00' * 4096)
                except BlockingIOError:
                    break
            proc = self._Proc(stdin=writer)
            with mock.patch.object(audio, 'pw_cat_supports_raw',
                                   return_value=True), \
                    mock.patch.object(audio.subprocess, 'Popen',
                                      return_value=proc), \
                    mock.patch.object(audio.time, 'sleep'):
                out = audio.PwOut('dualsense-sink')
                out.WRITE_TIMEOUT = 0.05
                out.open()
                start = time.monotonic()
                with self.assertRaises(AudioError):
                    out.write_floats(np.zeros((10, 4), dtype=np.float32))
                elapsed = time.monotonic() - start
                self.assertGreaterEqual(elapsed, 0.03)
                self.assertLess(elapsed, 1.0)
                out.close()
                with self.assertRaises(AudioError):
                    out.write_floats(np.zeros((10, 4), dtype=np.float32))
        finally:
            try:
                writer.close()
            except Exception:
                pass
            try:
                os.close(rfd)
            except OSError:
                pass

    def test_short_writes_are_completed_and_stdin_set_nonblocking(self):
        class ShortWriter:
            def __init__(self):
                self.data = bytearray()
                self.calls = 0
                self.flushed = 0
                self.closed = False

            def fileno(self):
                return 42

            def write(self, payload):
                self.calls += 1
                raw = bytes(payload)
                if not raw:
                    return 0
                chunk = raw[:3]
                self.data.extend(chunk)
                return len(chunk)

            def flush(self):
                self.flushed += 1

            def close(self):
                self.closed = True

        stdin = ShortWriter()
        proc = self._Proc(stdin=stdin)
        frames = np.array([
            [0.0, 0.5, -0.5, 1.0],
            [-1.0, 0.25, 0.0, -0.25],
        ], dtype=np.float32)
        expected = float32_to_s16(frames).tobytes()
        with mock.patch.object(audio, 'pw_cat_supports_raw',
                               return_value=True), \
                mock.patch.object(audio.subprocess, 'Popen',
                                  return_value=proc), \
                mock.patch.object(audio.os, 'set_blocking') as set_blocking, \
                mock.patch.object(audio.time, 'sleep'):
            out = audio.PwOut('dualsense-sink')
            out.open()
            set_blocking.assert_called_once_with(42, False)
            out.write_floats(frames)
            self.assertEqual(bytes(stdin.data), expected)
            self.assertGreater(stdin.calls, 1)
            self.assertEqual(stdin.flushed, 1)
            out.close()
        self.assertTrue(stdin.closed)
        self.assertEqual(proc.wait_calls, [1.0])

    def test_close_kills_and_waits_after_timeout(self):
        stdin = mock.Mock()
        proc = self._Proc(
            stdin=stdin,
            wait_effects=[subprocess.TimeoutExpired('pw-cat', 1.0), 0])
        out = audio.PwOut('dualsense-sink')
        out._proc = proc
        out.close()
        stdin.close.assert_called_once_with()
        self.assertEqual(proc.terminated, 1)
        self.assertEqual(proc.killed, 1)
        self.assertEqual(len(proc.wait_calls), 2)
        with self.assertRaises(AudioError):
            out.write_floats(np.zeros((1, 4), dtype=np.float32))


class PulseSinkHelpersTests(unittest.TestCase):
    def test_list_pulse_sinks_parses_short_listing(self):
        calls = []

        def fake_run(cmd, timeout=3.0, **kwargs):
            calls.append(list(cmd))
            if cmd == ['pactl', 'list', 'short', 'sinks']:
                return (0, '1\tbuiltin\tPipeWire\ts16le 2ch\tRUNNING\n'
                           '2\tds5-mic-dn\tPipeWire\ts16le 2ch\tIDLE\n', '')
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            self.assertEqual(audio.list_pulse_sinks(),
                             ['builtin', 'ds5-mic-dn'])
        self.assertIn(['pactl', 'list', 'short', 'sinks'], calls)

    def test_set_pulse_default_sink_uses_pactl(self):
        with mock.patch.object(audio, '_run_cmd',
                               return_value=(0, '', '')) as run:
            self.assertTrue(audio.set_pulse_default_sink('builtin'))
            self.assertFalse(audio.set_pulse_default_sink(''))
        run.assert_called_once_with(
            ['pactl', 'set-default-sink', 'builtin'], timeout=2.0)


@unittest.skipUnless(LIVE_CARD is not None, 'DualSense ALSA card not connected')
class LiveAlsaTests(unittest.TestCase):
    def test_silent_buffer_write(self):
        out = AlsaOut(card=LIVE_CARD)
        try:
            out.open()
        except AudioError as exc:
            if 'busy' in str(exc).lower() or 'code -16' in str(exc):
                self.skipTest(f'ALSA card busy: {exc}')
            raise
        try:
            frames = np.zeros((960, 4), dtype=np.int16)
            out.write_interleaved(frames)
            out.write_floats(np.zeros((240, 4), dtype=np.float32))
        finally:
            out.close()


class MonitorPlanTests(unittest.TestCase):
    def test_non_dualsense_default_always_uses_two_channels(self):
        for channels in (2, 4, 6, 8):
            plan = audio.resolve_monitor_plan(
                'ds-sink', 'hdmi-sink', lambda _name: channels)
            self.assertEqual(plan.target, 'hdmi-sink')
            self.assertEqual(plan.channels, 2)
            self.assertIsNone(plan.channel_map)
            self.assertFalse(plan.is_dualsense)

    def test_sink_none_uses_dualsense_name_detection(self):
        plan = audio.resolve_monitor_plan(
            None, 'usb-DualSense-controller', lambda _name: 4)
        self.assertEqual(plan.target, 'usb-DualSense-controller')
        self.assertEqual(plan.channels, 4)
        self.assertEqual(plan.channel_map, audio.DEFAULT_4CH_CHANNEL_MAP)
        self.assertTrue(plan.is_dualsense)

    def test_dualsense_target_requires_four_channels(self):
        plan = audio.resolve_monitor_plan(
            'usb-DualSense-controller', 'usb-DualSense-controller',
            lambda _name: 4)
        self.assertEqual(plan.target, 'usb-DualSense-controller')
        self.assertEqual(plan.channels, 4)
        self.assertEqual(plan.channel_map, audio.DEFAULT_4CH_CHANNEL_MAP)
        with self.assertRaises(AudioError):
            audio.resolve_monitor_plan(
                'usb-DualSense-controller', 'usb-DualSense-controller',
                lambda _n: 2)
        with self.assertRaises(AudioError):
            audio.resolve_monitor_plan(
                'usb-DualSense-controller', 'usb-DualSense-controller',
                lambda _n: (_ for _ in ()).throw(RuntimeError('boom')))

    def test_non_dualsense_sink_equal_default_is_captured_as_two_channels(self):
        for detected in (2, 4, 6):
            plan = audio.resolve_monitor_plan(
                'hdmi-sink', 'hdmi-sink', lambda _name: detected)
            self.assertEqual(plan.target, 'hdmi-sink')
            self.assertEqual(plan.channels, 2)
            self.assertIsNone(plan.channel_map)
            self.assertFalse(plan.is_dualsense)

    def test_missing_default_sink_raises(self):
        with self.assertRaises(AudioError):
            audio.resolve_monitor_plan('ds-sink', None, lambda _n: 4)


class RestoreSinkHelperTests(unittest.TestCase):
    def test_is_virtual_mic_sink_matches_runtime_name(self):
        self.assertTrue(audio.is_virtual_mic_sink('ds5-mic-dn'))
        self.assertTrue(audio.is_virtual_mic_sink('ds5-mic-dn-extra'))
        self.assertFalse(audio.is_virtual_mic_sink('builtin-sink'))
        self.assertFalse(audio.is_virtual_mic_sink(None))

    def test_select_restore_default_sink_prefers_previous_or_available(self):
        self.assertEqual(audio.select_restore_default_sink(
            'builtin', 'ds5-mic-dn', ['ds5-mic-dn', 'hdmi']), 'builtin')
        self.assertEqual(audio.select_restore_default_sink(
            'ds5-mic-dn', 'ds5-mic-dn', ['ds5-mic-dn', 'builtin']), 'builtin')
        self.assertEqual(audio.select_restore_default_sink(
            '', 'ds5-mic-dn', ['ds5-mic-dn']), '')
        self.assertEqual(audio.select_restore_default_sink(
            'ds5-mic-dn', 'ds5-mic-dn', ['ds5-mic-dn-x', 'other']), 'other')


@unittest.skipUnless(PIPEWIRE_PULSE_AVAILABLE and shutil.which('pw-cli'),
                     'PipeWire pulse-compatible session not available')
class VirtualSinkTests(unittest.TestCase):
    def test_create_null_sink_and_cleanup(self):
        name = f'ds5-mic-dn-test-{os.getpid()}-{uuid.uuid4().hex[:8]}'
        node_id = None
        try:
            node_id = audio.create_null_sink(name, channels=2)
            rc, out, _ = audio._run_cmd(['pactl', 'list', 'short', 'sources'])
            self.assertEqual(rc, 0)
            self.assertIn(name + '.monitor', out)
        finally:
            if node_id is not None:
                audio.destroy_pw_node(node_id)
            leftover = audio.pw_node_id_by_name(name)
            if leftover is not None:
                audio.destroy_pw_node(leftover)
        deadline = time.monotonic() + 2.0
        out = ''
        rc = 0
        while time.monotonic() < deadline:
            rc, out, _ = audio._run_cmd(['pactl', 'list', 'short', 'sources'])
            if rc != 0 or name + '.monitor' not in out:
                break
            time.sleep(0.02)
        if rc == 0:
            self.assertNotIn(name + '.monitor', out)
        self.assertIsNone(audio.pw_node_id_by_name(name))


if __name__ == '__main__':
    unittest.main()
