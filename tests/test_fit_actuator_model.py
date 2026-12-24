"""Tests for the offline actuator fitting tool (ADR-0018 / P1-06)."""
from __future__ import annotations

import json
import math
import os
import stat
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import actuator_profiles as ap  # noqa: E402
from tools import fit_actuator_model as fit  # noqa: E402

TOOL = _ROOT / 'tools' / 'fit_actuator_model.py'


def _wav_bytes(pcm_bytes, *, format_tag, channels, sample_rate, bits):
    block_align = channels * (bits // 8)
    byte_rate = sample_rate * block_align
    fmt = struct.pack('<HHIIHH', format_tag, channels, sample_rate,
                      byte_rate, block_align, bits)
    pad = b'\x00' if len(pcm_bytes) % 2 else b''
    chunks = (b'fmt ' + struct.pack('<I', len(fmt)) + fmt
              + b'data' + struct.pack('<I', len(pcm_bytes)) + pcm_bytes + pad)
    return b'RIFF' + struct.pack('<I', 4 + len(chunks)) + b'WAVE' + chunks


def write_pcm16_wav(path, samples, *, sample_rate=48000, channels=1):
    array = np.asarray(samples, dtype=np.float64)
    if channels > 1:
        array = np.repeat(array, channels)
    pcm = np.clip(np.round(array * 32767.0), -32768, 32767).astype('<i2')
    Path(path).write_bytes(_wav_bytes(
        pcm.tobytes(), format_tag=1, channels=channels,
        sample_rate=sample_rate, bits=16))


def write_float32_wav(path, samples, *, sample_rate=48000, channels=1):
    array = np.asarray(samples, dtype='<f4')
    if channels > 1:
        array = np.repeat(array, channels)
    Path(path).write_bytes(_wav_bytes(
        array.tobytes(), format_tag=3, channels=channels,
        sample_rate=sample_rate, bits=32))


def write_pcm24_wav(path, samples, *, sample_rate=48000, channels=1):
    array = np.asarray(samples, dtype=np.float64)
    if channels > 1:
        array = np.repeat(array, channels)
    scaled = np.clip(np.round(array * 8388607.0), -8388608, 8388607)
    values = scaled.astype(np.int32) & 0xFFFFFF
    raw = np.empty(values.size * 3, dtype=np.uint8)
    raw[0::3] = (values & 0xFF).astype(np.uint8)
    raw[1::3] = ((values >> 8) & 0xFF).astype(np.uint8)
    raw[2::3] = ((values >> 16) & 0xFF).astype(np.uint8)
    Path(path).write_bytes(_wav_bytes(
        raw.tobytes(), format_tag=1, channels=channels,
        sample_rate=sample_rate, bits=24))


def write_pcm32_wav(path, samples, *, sample_rate=48000, channels=1):
    array = np.asarray(samples, dtype=np.float64)
    if channels > 1:
        array = np.repeat(array, channels)
    pcm = np.clip(np.round(array * 2147483647.0),
                  -2147483648, 2147483647).astype('<i4')
    Path(path).write_bytes(_wav_bytes(
        pcm.tobytes(), format_tag=1, channels=channels,
        sample_rate=sample_rate, bits=32))


def reference_sweep(transport, *, duration_s, ramp_ms=30.0,
                    amplitude_fs=0.10):
    """Independent log-sweep reference matching tools/haptic_probe.py."""
    lo, hi = fit.sweep_band_hz(transport)
    n_samples = int(round(float(duration_s) * fit.SAMPLE_RATE))
    duration = n_samples / float(fit.SAMPLE_RATE)
    t = np.arange(n_samples, dtype=np.float64) / float(fit.SAMPLE_RATE)
    ratio = math.log(float(hi) / float(lo))
    phase = (2.0 * math.pi * lo * duration / ratio
             * (np.exp(ratio * t / duration) - 1.0))
    signal = float(amplitude_fs) * np.sin(phase)
    ramp_n = int(round(float(ramp_ms) * 0.001 * fit.SAMPLE_RATE))
    ramp_n = max(2, min(ramp_n, n_samples // 2))
    steps = np.arange(ramp_n, dtype=np.float64) / float(ramp_n - 1)
    raised = 0.5 * (1.0 - np.cos(math.pi * steps))
    signal[:ramp_n] *= raised
    signal[-ramp_n:] *= raised[::-1]
    for _ in range(4):
        signal -= float(np.mean(signal))
        signal[0] = 0.0
        signal[-1] = 0.0
    return signal


def render_reference_measurement(transport, *, duration_s, channel='left'):
    sweep = reference_sweep(transport, duration_s=duration_s)
    n = len(sweep)
    spectrum = np.fft.rfft(sweep)
    freqs = np.fft.rfftfreq(n, 1.0 / float(fit.SAMPLE_RATE))
    plant = fit.synthetic_plant_response(freqs, channel=channel)
    return np.asarray(np.fft.irfft(spectrum * plant, n=n), dtype=np.float64)


def run_cli(*args, env_overrides=None):
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, str(TOOL), *[str(arg) for arg in args]],
        capture_output=True, text=True, env=env)


class ProtocolAndSafetyTests(unittest.TestCase):
    def test_domain_and_transport_bands(self):
        self.assertEqual(fit.validate_domain(48000), 48000)
        for bad in (3000, 44100, 0, -48000, 'abc', None, True):
            with self.subTest(bad=bad):
                with self.assertRaises(fit.DomainError):
                    fit.validate_domain(bad)
        with self.assertRaises(fit.DomainError) as caught:
            fit.validate_domain(3000)
        self.assertIn('3000', str(caught.exception))
        self.assertIn('3 kHz', str(caught.exception))
        self.assertEqual(fit.sweep_band_hz('usb'), (20.0, 1500.0))
        self.assertEqual(fit.sweep_band_hz('bt'), (20.0, 1000.0))
        self.assertEqual(fit.sweep_band_hz('bt_bridge_virtual_usb'),
                         (20.0, 1000.0))
        with self.assertRaises(fit.FitError):
            fit.sweep_band_hz('wifi')

    def test_safety_constants_and_protocol_limits(self):
        self.assertEqual(fit.SAFE_PEAK_FS, 0.12)
        self.assertEqual(fit.ABORT_PEAK_FS, 0.15)
        self.assertEqual(fit.MAX_TOTAL_ACTIVE_S, 5.0)
        self.assertEqual(fit.MIN_COOLDOWN_S, 30.0)
        self.assertEqual(fit.SWEEP_DURATION_RANGE, (1.0, 3.0))
        self.assertEqual(fit.RAMP_MS_RANGE, (20.0, 50.0))
        plan = fit.validate_sweep_protocol()
        self.assertEqual(plan['cooldown_s'], 30.0)
        self.assertLessEqual(plan['amplitude_fs'], 0.12)
        for kwargs in ({'duration_s': 0.5}, {'duration_s': 3.5},
                       {'ramp_ms': 19.0}, {'ramp_ms': 51.0},
                       {'amplitude_fs': 0.0}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(fit.FitError):
                    fit.validate_sweep_protocol(**kwargs)
        with self.assertRaises(fit.SafetyAbort):
            fit.validate_sweep_protocol(amplitude_fs=0.13)
        with self.assertRaises(fit.SafetyAbort):
            fit.validate_sweep_protocol(total_active_s=6.0)
        with self.assertRaises(fit.SafetyAbort):
            fit.validate_sweep_protocol(cooldown_s=20.0)

    def test_generate_sweep_band_peak_dc_and_ramps(self):
        for transport, max_hz in (('usb', 1500), ('bt', 1000),
                                  ('bt_bridge_virtual_usb', 1000)):
            with self.subTest(transport=transport):
                sweep = fit.generate_sweep(
                    transport, duration_s=1.0, ramp_ms=30.0,
                    amplitude_fs=0.10)
                self.assertEqual(sweep.ndim, 1)
                self.assertEqual(len(sweep), 48000)
                self.assertTrue(np.all(np.isfinite(sweep)))
                self.assertLessEqual(float(np.max(np.abs(sweep))), 0.12)
                self.assertLess(abs(float(np.mean(sweep))), 1e-6)
                self.assertEqual(sweep[0], 0.0)
                self.assertEqual(sweep[-1], 0.0)
                # Raised-cosine edges are small and non-zero inside the ramp.
                self.assertLess(abs(sweep[1]), abs(sweep[300]))
                self.assertEqual(fit.sweep_band_hz(transport)[1], max_hz)
        with self.assertRaises(fit.DomainError):
            fit.generate_sweep('usb', sample_rate=3000)
        with self.assertRaises(fit.DomainError):
            fit.generate_sweep('usb', sample_rate=44100)
        with self.assertRaises(fit.FitError):
            fit.generate_sweep('usb', duration_s=4.0)

    def test_sweep_phase_matches_probe_reference_for_1_5_and_3_0_s(self):
        for transport, band in (('usb', (20.0, 1500.0)),
                                ('bt', (20.0, 1000.0))):
            self.assertEqual(fit.sweep_band_hz(transport), band)
            lo, hi = band
            for duration in (1.5, 3.0):
                with self.subTest(transport=transport, duration=duration):
                    sweep = fit.generate_sweep(
                        transport, duration_s=duration, ramp_ms=30.0,
                        amplitude_fs=0.10)
                    expected = reference_sweep(
                        transport, duration_s=duration, ramp_ms=30.0,
                        amplitude_fs=0.10)
                    self.assertEqual(len(sweep), int(round(duration * 48000)))
                    np.testing.assert_allclose(sweep, expected, atol=1e-12)
                    # The reference analytic phase covers the full band:
                    # f(t) = lo * (hi/lo)**(t/duration), from lo to hi.
                    ratio = math.log(hi / lo)
                    self.assertAlmostEqual(lo * math.exp(ratio * 0.0), lo,
                                           places=6)
                    self.assertAlmostEqual(lo * math.exp(ratio), hi,
                                           places=6)
                    # Numeric phase slope from the reference matches the
                    # band endpoints at the start and end of the sweep.
                    expected_phase = (
                        2.0 * math.pi * lo * duration / ratio
                        * (np.exp(ratio * np.array([0.0, 1.0])) - 1.0))
                    self.assertAlmostEqual(float(expected_phase[0]), 0.0,
                                           places=9)
                    expected_cycles = float(expected_phase[1]) / (2.0 * math.pi)
                    self.assertAlmostEqual(expected_cycles,
                                           lo * duration * (hi / lo - 1.0)
                                           / ratio, places=6)
                    self.assertGreater(abs(sweep[int(round(0.5 * 48000))]), 0.0)
                    self.assertLess(abs(sweep[0]), 1e-12)
                    self.assertLess(abs(sweep[-1]), 1e-12)

    def test_sweep_amplitude_boundary_at_safe_cap(self):
        plan = fit.validate_sweep_protocol(amplitude_fs=0.12)
        self.assertEqual(plan['amplitude_fs'], 0.12)
        for transport in ('usb', 'bt', 'bt_bridge_virtual_usb'):
            for duration in (1.0, 1.5, 3.0):
                with self.subTest(transport=transport, duration=duration):
                    sweep = fit.generate_sweep(
                        transport, duration_s=duration, ramp_ms=30.0,
                        amplitude_fs=0.12)
                    peak = float(np.max(np.abs(sweep)))
                    self.assertTrue(np.all(np.isfinite(sweep)))
                    self.assertLessEqual(peak, fit.SAFE_PEAK_FS)
                    self.assertLessEqual(peak, 0.12)
                    self.assertLess(abs(float(np.mean(sweep))), 1e-6)
                    guard = fit.MeasurementGuard()
                    self.assertLessEqual(guard.check_signal(sweep), 0.12)
                    self.assertFalse(guard.aborted)

    def test_measurement_guard_aborts_resets_and_enforces_caps(self):
        guard = fit.MeasurementGuard()
        self.assertAlmostEqual(guard.check_signal(np.array([0.1, -0.05])),
                               0.1)
        self.assertFalse(guard.aborted)
        # Peak > abort threshold -> abort and reset active time.
        guard.record_active(1.0)
        with self.assertRaises(fit.SafetyAbort) as caught:
            guard.check_signal(np.array([0.2, 0.0]))
        self.assertEqual(caught.exception.code, 'peak_abort')
        self.assertTrue(guard.aborted)
        self.assertEqual(guard.active_s, 0.0)
        # Non-finite -> abort/reset.
        guard.reset()
        with self.assertRaises(fit.SafetyAbort) as caught:
            guard.check_signal(np.array([float('nan')]))
        self.assertEqual(caught.exception.code, 'non_finite')
        self.assertTrue(guard.aborted)
        guard.reset()
        with self.assertRaises(fit.SafetyAbort) as caught:
            guard.check_signal(np.array([float('inf')]))
        self.assertEqual(caught.exception.code, 'non_finite')
        # Clipping -> abort/reset.
        guard.reset()
        with self.assertRaises(fit.SafetyAbort) as caught:
            guard.check_signal(np.array([0.9995]))
        self.assertEqual(caught.exception.code, 'clipping')
        self.assertTrue(guard.aborted)
        # Peak above planned safe cap but below abort threshold is rejected.
        guard.reset()
        with self.assertRaises(fit.SafetyAbort) as caught:
            guard.check_signal(np.array([0.13]))
        self.assertEqual(caught.exception.code, 'peak_cap')
        # Total active <= 5 s and cooldown >= 30 s.
        guard.reset()
        guard.record_active(4.0)
        with self.assertRaises(fit.SafetyAbort) as caught:
            guard.record_active(2.0)
        self.assertEqual(caught.exception.code, 'total_active')
        self.assertTrue(guard.aborted)
        self.assertEqual(guard.active_s, 0.0)
        guard.reset()
        with self.assertRaises(fit.SafetyAbort) as caught:
            guard.check_cooldown(29.0)
        self.assertEqual(caught.exception.code, 'cooldown')
        self.assertTrue(guard.aborted)
        guard.reset()
        self.assertTrue(guard.check_cooldown(30.0))
        for kwargs in ({'max_active_s': 6.0}, {'cooldown_s': 20.0},
                       {'safe_peak_fs': 0.2}, {'abort_peak_fs': 0.2}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(fit.SafetyAbort):
                    fit.MeasurementGuard(**kwargs)

    def test_measurement_forces_compensation_bypass(self):
        config = fit.measurement_bypass_config({
            'haptic_compensation_enabled': True,
            'haptic_compensation_profile': 'auto',
            'other': 1,
        })
        self.assertIs(config['haptic_compensation_enabled'], False)
        self.assertEqual(config['haptic_compensation_profile'], 'none')
        self.assertEqual(config['other'], 1)
        self.assertTrue(fit.assert_bypass_compensation(config))
        with self.assertRaises(fit.SafetyAbort):
            fit.assert_bypass_compensation({'haptic_compensation_enabled': True,
                                            'haptic_compensation_profile': 'none'})
        with self.assertRaises(fit.SafetyAbort):
            fit.assert_bypass_compensation({'haptic_compensation_enabled': False,
                                            'haptic_compensation_profile': 'auto'})
        guard = fit.MeasurementGuard()
        self.assertIs(guard.force_bypass_compensation(
            {'haptic_compensation_enabled': True})[
                'haptic_compensation_enabled'], False)

    def test_fit_rejects_when_constraints_cannot_be_met(self):
        with self.assertRaises(fit.FitConstraintError):
            fit.fit_document(
                synthetic=True, transport='usb',
                config_max_boost_db=0.0, headroom_db=3.0)

    def test_wav_parser_rejects_unsupported_inputs(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        good = root / 'good.wav'
        write_pcm16_wav(good, np.zeros(4800))
        samples, rate = fit.parse_wav_mono(good)
        self.assertEqual(rate, 48000)
        self.assertEqual(samples.shape, (4800,))
        three_k = root / '3k.wav'
        write_pcm16_wav(three_k, np.zeros(300), sample_rate=3000)
        with self.assertRaises(fit.DomainError) as caught:
            fit.parse_wav_mono(three_k)
        self.assertIn('3 kHz', str(caught.exception))
        stereo = root / 'stereo.wav'
        write_pcm16_wav(stereo, np.zeros(4800), channels=2)
        with self.assertRaises(fit.FitError):
            fit.parse_wav_mono(stereo)
        bad = root / 'bad.wav'
        bad.write_bytes(b'not a wav')
        with self.assertRaises(fit.FitError):
            fit.parse_wav_mono(bad)
        missing = root / 'missing.wav'
        with self.assertRaises(fit.FitError):
            fit.parse_wav_mono(missing)
        float_wav = root / 'float.wav'
        values = np.linspace(-0.1, 0.1, 480, dtype='<f4')
        write_float32_wav(float_wav, values)
        parsed, rate = fit.parse_wav_mono(float_wav)
        self.assertEqual(rate, 48000)
        np.testing.assert_allclose(parsed, values.astype(np.float64),
                                   atol=1e-6)

    def test_wav_parser_secure_io_and_strict_container_limits(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        good = root / 'good.wav'
        write_pcm16_wav(good, np.zeros(4800))
        # 8-bit PCM and 64-bit float are rejected by strict wav_asset parsing.
        pcm8 = root / 'pcm8.wav'
        pcm8.write_bytes(_wav_bytes(bytes([128]) * 480, format_tag=1,
                                    channels=1, sample_rate=48000, bits=8))
        with self.assertRaises(fit.FitError) as caught:
            fit.parse_wav_mono(pcm8)
        self.assertIn('asset_unsupported_format', str(caught.exception))
        float64 = root / 'float64.wav'
        float64.write_bytes(_wav_bytes(bytes(480 * 8), format_tag=3,
                                       channels=1, sample_rate=48000,
                                       bits=64))
        with self.assertRaises(fit.FitError) as caught:
            fit.parse_wav_mono(float64)
        self.assertIn('asset_unsupported_format', str(caught.exception))
        # Symlink input is never followed.
        link = root / 'link.wav'
        link.symlink_to(good)
        with self.assertRaises(fit.FitError) as caught:
            fit.parse_wav_mono(link)
        self.assertIn('symlink', str(caught.exception).lower())
        self.assertEqual(fit.parse_wav_mono(good)[0].shape, (4800,))
        # Oversized file is rejected from fstat before reading.
        oversized = root / 'huge.wav'
        fd = os.open(oversized, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.ftruncate(fd, fit._MAX_WAV_BYTES + 1)
        finally:
            os.close(fd)
        with self.assertRaises(fit.FitError) as caught:
            fit.parse_wav_mono(oversized)
        self.assertIn('exceeds', str(caught.exception))
        # >5 s duration rejected from the header before decoding.
        long_wav = root / 'long.wav'
        write_pcm16_wav(long_wav, np.zeros(int(48000 * 5.1)))
        with self.assertRaises(fit.FitError) as caught:
            fit.parse_wav_mono(long_wav)
        text = str(caught.exception).lower()
        self.assertIn('active', text)
        self.assertIn('5', text)
        # Non-finite / out-of-range float samples rejected.
        nan_wav = root / 'nan.wav'
        values = np.zeros(480, dtype=np.float32)
        values[10] = np.nan
        write_float32_wav(nan_wav, values)
        with self.assertRaises(fit.FitError) as caught:
            fit.parse_wav_mono(nan_wav)
        self.assertTrue(any(word in str(caught.exception).lower()
                            for word in ('nan', 'non_finite', 'finite')))
        range_wav = root / 'range.wav'
        values = np.zeros(480, dtype=np.float32)
        values[10] = 1.5
        write_float32_wav(range_wav, values)
        with self.assertRaises(fit.FitError) as caught:
            fit.parse_wav_mono(range_wav)
        self.assertIn('range', str(caught.exception).lower())
        # Strict container checks: trailing bytes and truncation fail.
        trailing = root / 'trailing.wav'
        trailing.write_bytes(good.read_bytes() + b'\x00')
        with self.assertRaises(fit.FitError):
            fit.parse_wav_mono(trailing)
        truncated = root / 'truncated.wav'
        truncated.write_bytes(good.read_bytes()[:-2])
        with self.assertRaises(fit.FitError):
            fit.parse_wav_mono(truncated)
        # PCM24/PCM32/float32 remain supported.
        for writer in (write_pcm24_wav, write_pcm32_wav, write_float32_wav):
            path = root / f'{writer.__name__}.wav'
            samples = np.linspace(-0.1, 0.1, 480)
            writer(path, samples)
            parsed, rate = fit.parse_wav_mono(path)
            self.assertEqual(rate, 48000)
            self.assertEqual(parsed.shape, (480,))
            np.testing.assert_allclose(parsed, samples, atol=1e-5)
        # A file whose metadata changes during the read is rejected.
        real_fstat = os.fstat
        calls = {'count': 0}

        def fake_fstat(fd):
            info = real_fstat(fd)
            calls['count'] += 1
            if calls['count'] >= 2:
                return types.SimpleNamespace(
                    st_dev=info.st_dev, st_ino=info.st_ino,
                    st_size=info.st_size,
                    st_mtime_ns=info.st_mtime_ns + 1)
            return info

        with mock.patch.object(fit.os, 'fstat', side_effect=fake_fstat):
            with self.assertRaises(fit.FitError) as caught:
                fit.parse_wav_mono(good)
        self.assertIn('changed', str(caught.exception).lower())


class SyntheticCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.out = self.dir / 'profile.json'

    def test_usb_bt_and_virtual_profiles(self):
        cases = (
            ('usb', 1500.0, False, ap.MAX_BIQUADS_USB),
            ('bt', 1000.0, True, ap.MAX_BIQUADS_BT),
            ('bt_bridge_virtual_usb', 1000.0, True, ap.MAX_BIQUADS_BT),
        )
        for transport, band_hi, pending, max_sections in cases:
            with self.subTest(transport=transport):
                output = self.dir / f'{transport}.json'
                result = run_cli(
                    '--domain', '48000', '--transport', transport,
                    '--synthetic', '--output', output)
                self.assertEqual(result.returncode, 0, msg=result.stderr)
                self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
                doc = json.loads(output.read_text(encoding='utf-8'))
                validated = ap.validate_document(doc)
                self.assertEqual(validated['schema'], 1)
                self.assertEqual(validated['transport'], transport)
                provenance = validated['provenance']
                self.assertEqual(provenance['kind'], 'synthetic')
                self.assertIs(provenance['absolute_calibrated'], False)
                self.assertIs(provenance['research_pending'], pending)
                prof = validated['profiles'][0]
                self.assertEqual(prof['band_hz'], [20.0, band_hi])
                self.assertLessEqual(len(prof['left']['biquads']), max_sections)
                self.assertLessEqual(len(prof['right']['biquads']), max_sections)
                self.assertEqual(prof['left']['fir'], [])
                self.assertEqual(prof['right']['fir'], [])
                self.assertFalse(prof['sensitivity']['absolute_calibrated'])
                # Fitting actually corrects the controlled low-frequency tilt.
                low = ap.channel_response_db(prof['left'], [20.0])[0]
                self.assertGreater(low, 0.5)
                self.assertLess(low, 3.0)

    def test_domain_and_protocol_failures_exit_nonzero_without_output(self):
        old_bytes = b'{"old":"profile"}'
        self.out.write_bytes(old_bytes)
        failures = (
            (('--domain', '3000', '--synthetic', '--output', self.out),
             ('3000', '3 kHz')),
            (('--domain', '44100', '--synthetic', '--output', self.out),
             ('48000',)),
            (('--duration', '0.5', '--synthetic', '--output', self.out),
             ('duration',)),
            (('--ramp-ms', '60', '--synthetic', '--output', self.out),
             ('ramp',)),
            (('--output', self.out), ('error',)),
        )
        for args, needles in failures:
            with self.subTest(args=args):
                result = run_cli(*args)
                self.assertNotEqual(result.returncode, 0)
                text = (result.stderr + result.stdout).lower()
                self.assertTrue(any(needle.lower() in text for needle in needles),
                                msg=text)
                self.assertEqual(self.out.read_bytes(), old_bytes)
                self.assertEqual(list(self.dir.glob('*.tmp')), [])

    def test_output_parent_validation_and_no_auto_install(self):
        missing_parent = self.dir / 'missing' / 'out.json'
        result = run_cli('--synthetic', '--output', missing_parent)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(missing_parent.exists())
        self.assertFalse(missing_parent.parent.exists())
        # Existing directory at output path is rejected.
        folder = self.dir / 'folder'
        folder.mkdir()
        result = run_cli('--synthetic', '--output', folder)
        self.assertNotEqual(result.returncode, 0)
        # Explicit output only: XDG config directory is never written.
        xdg = self.dir / 'xdg'
        result = run_cli('--synthetic', '--output', self.out,
                         env_overrides={'XDG_CONFIG_HOME': str(xdg)})
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertTrue(self.out.is_file())
        self.assertFalse(xdg.exists())
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()
                                if p.is_file()), ['profile.json'])
        # Existing old profile gets replaced atomically with mode 0600.
        old = b'old'
        self.out.write_bytes(old)
        os.chmod(self.out, 0o644)
        result = run_cli('--synthetic', '--output', self.out)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        self.assertEqual(list(self.dir.glob('*.tmp')), [])
        ap.validate_document(json.loads(self.out.read_text(encoding='utf-8')))

    def test_output_atomic_symlink_parent_and_replace_failure_safety(self):
        # Existing symlink target is rejected without touching its target.
        real = self.dir / 'real.json'
        real.write_bytes(b'old-real')
        os.chmod(real, 0o600)
        self.out.symlink_to(real)
        result = run_cli('--synthetic', '--output', self.out)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(real.read_bytes(), b'old-real')
        self.assertEqual(list(self.dir.glob('*.tmp')), [])
        self.out.unlink()
        # Symlink parent is rejected.
        realdir = self.dir / 'real-dir'
        realdir.mkdir(mode=0o700)
        linkdir = self.dir / 'link-dir'
        linkdir.symlink_to(realdir, target_is_directory=True)
        result = run_cli('--synthetic', '--output', linkdir / 'out.json')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(realdir.iterdir()), [])
        # Group/world-writable parent permissions are rejected.
        unsafe = self.dir / 'unsafe-dir'
        unsafe.mkdir(mode=0o700)
        os.chmod(unsafe, 0o777)
        try:
            result = run_cli('--synthetic', '--output', unsafe / 'out.json')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('unsafe', (result.stderr + result.stdout).lower())
            self.assertFalse((unsafe / 'out.json').exists())
        finally:
            os.chmod(unsafe, 0o700)
        # Replace failure leaves the old profile intact and removes temp files.
        self.out.write_bytes(b'old-profile')
        with mock.patch.object(fit.os, 'replace',
                               side_effect=OSError('boom')):
            with self.assertRaises(fit.FitError):
                fit.write_profile_output(self.out, {'schema': 1})
        self.assertEqual(self.out.read_bytes(), b'old-profile')
        self.assertEqual(list(self.dir.glob('*.tmp')), [])


class ExternalWavCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.out = self.dir / 'profile.json'
        self.recording = fit.render_synthetic_measurement(
            'usb', channel='left', duration_s=1.0, ramp_ms=30.0)
        self.wav = self.dir / 'recording.wav'
        write_pcm16_wav(self.wav, self.recording)

    def test_external_wav_fit_and_external_evidence(self):
        result = run_cli(
            '--domain', '48000', '--transport', 'usb',
            '--input', self.wav, '--output', self.out)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        doc = json.loads(self.out.read_text(encoding='utf-8'))
        validated = ap.validate_document(doc)
        provenance = validated['provenance']
        self.assertEqual(provenance['kind'], 'external_wav')
        self.assertIs(provenance['absolute_calibrated'], False)
        self.assertIs(provenance['research_pending'], False)
        prof = validated['profiles'][0]
        self.assertEqual(prof['band_hz'], [20.0, 1500.0])
        self.assertLessEqual(len(prof['left']['biquads']), ap.MAX_BIQUADS_USB)
        self.assertFalse(prof['sensitivity']['absolute_calibrated'])
        # --external-evidence is unsupported in 0.4.0 and fails closed without
        # writing or touching the output path.
        evidence_out = self.dir / 'evidence.json'
        old_bytes = b'{"old":"must-stay"}'
        evidence_out.write_bytes(old_bytes)
        result = run_cli(
            '--domain', '48000', '--transport', 'usb',
            '--input', self.wav, '--external-evidence',
            '--output', evidence_out)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('external_evidence_not_supported',
                      (result.stderr + result.stdout).lower())
        self.assertEqual(evidence_out.read_bytes(), old_bytes)
        fresh_out = self.dir / 'fresh-evidence.json'
        result = run_cli(
            '--domain', '48000', '--transport', 'usb',
            '--input', self.wav, '--external-evidence',
            '--output', fresh_out)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(fresh_out.exists())
        with self.assertRaises(fit.FitError) as caught:
            fit.fit_document(input_path=self.wav, transport='usb',
                             external_evidence=True)
        self.assertIn('external_evidence_not_supported',
                      str(caught.exception))
        # BT external WAV is research pending and uses the BT band/order cap.
        bt_out = self.dir / 'bt.json'
        result = run_cli(
            '--transport', 'bt', '--input', self.wav,
            '--output', bt_out)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        bt_doc = json.loads(bt_out.read_text(encoding='utf-8'))
        validated_bt = ap.validate_document(bt_doc)
        self.assertIs(validated_bt['provenance']['research_pending'], True)
        self.assertEqual(validated_bt['profiles'][0]['band_hz'],
                         [20.0, 1000.0])
        self.assertLessEqual(
            len(validated_bt['profiles'][0]['left']['biquads']),
            ap.MAX_BIQUADS_BT)

    def test_external_wav_failures_never_overwrite_old_profile(self):
        old_bytes = b'{"old":"valid-profile"}'
        self.out.write_bytes(old_bytes)

        def assert_failure(args, needles):
            result = run_cli(*args)
            self.assertNotEqual(result.returncode, 0, msg=result.stdout)
            text = (result.stderr + result.stdout).lower()
            self.assertTrue(any(needle.lower() in text for needle in needles),
                            msg=text)
            self.assertEqual(self.out.read_bytes(), old_bytes)
            self.assertEqual(list(self.dir.glob('*.tmp')), [])

        # 3 kHz recording is explicitly rejected (no implicit conversion).
        three_k = self.dir / '3k.wav'
        write_pcm16_wav(three_k, np.zeros(3000), sample_rate=3000)
        assert_failure(('--input', three_k, '--output', self.out),
                       ('3000', '3 khz', '48000'))
        # Non-mono recording.
        stereo = self.dir / 'stereo.wav'
        write_pcm16_wav(stereo, np.zeros(48000), channels=2)
        assert_failure(('--input', stereo, '--output', self.out),
                       ('mono', 'channels'))
        # Unsafe peak > 0.15 FS.
        unsafe = self.dir / 'unsafe.wav'
        t = np.arange(48000) / 48000.0
        write_pcm16_wav(unsafe, 0.2 * np.sin(2.0 * np.pi * 100.0 * t))
        assert_failure(('--input', unsafe, '--output', self.out),
                       ('peak', '0.15'))
        # Non-finite float WAV.
        nan_wav = self.dir / 'nan.wav'
        values = np.zeros(48000, dtype=np.float32)
        values[100] = np.nan
        write_float32_wav(nan_wav, values)
        assert_failure(('--input', nan_wav, '--output', self.out),
                       ('nan', 'non-finite', 'finite'))
        # Clipped float WAV.
        clip_wav = self.dir / 'clip.wav'
        values = np.zeros(48000, dtype=np.float32)
        values[100] = 0.9995
        write_float32_wav(clip_wav, values)
        assert_failure(('--input', clip_wav, '--output', self.out),
                       ('clip',))
        # Total active time > 5 s.
        long_wav = self.dir / 'long.wav'
        write_pcm16_wav(long_wav, np.zeros(int(48000 * 5.2)))
        assert_failure(('--input', long_wav, '--output', self.out),
                       ('active', '5'))
        # Missing input file.
        assert_failure(('--input', self.dir / 'missing.wav',
                        '--output', self.out),
                       ('stat', 'cannot', 'read'))
        # Invalid output path leaves old file untouched.
        result = run_cli('--synthetic',
                         '--output', self.dir / 'missing' / 'out.json')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.out.read_bytes(), old_bytes)

    def test_reference_wav_durations_match_fit_reference(self):
        for transport, band in (('usb', (20.0, 1500.0)),
                                ('bt', (20.0, 1000.0))):
            self.assertEqual(fit.sweep_band_hz(transport), band)
            for duration in (1.5, 3.0):
                with self.subTest(transport=transport, duration=duration):
                    recording = render_reference_measurement(
                        transport, duration_s=duration)
                    wav = self.dir / f'ref-{transport}-{duration}.wav'
                    write_pcm16_wav(wav, recording)
                    parsed, rate = fit.parse_wav_mono(wav)
                    self.assertEqual(rate, 48000)
                    plant_fn, coherence_fn = fit._estimate_plant_from_wav(
                        parsed, transport)
                    freqs = np.array([50.0, 100.0, 200.0])
                    estimated = plant_fn(freqs)
                    expected = fit.synthetic_plant_response(
                        freqs, channel='left')
                    coherence = coherence_fn(freqs)
                    self.assertGreater(float(np.min(coherence)), 0.8)
                    np.testing.assert_allclose(
                        np.abs(estimated), np.abs(expected), atol=0.05)


if __name__ == '__main__':
    unittest.main()
