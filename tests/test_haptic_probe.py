"""CLI tests for tools/haptic_probe.py (generate sweep/pulse + offline)."""
from __future__ import annotations

from array import array
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import wav_asset  # noqa: E402
from tools import haptic_probe as probe  # noqa: E402

_TOOL = _ROOT / 'tools' / 'haptic_probe.py'


def run_cli(*args, cwd=None):
    proc = subprocess.run(
        [sys.executable, str(_TOOL), *map(str, args)],
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        timeout=60)
    payload = None
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            payload = None
    return proc.returncode, payload, proc.stdout, proc.stderr


def make_wav_bytes(values, *, bits=16, channels=2, rate=48000):
    if bits == 16:
        arr = array('h', values)
        if sys.byteorder != 'little':
            arr.byteswap()
        data = arr.tobytes()
        tag = 1
    elif bits == 24:
        data = b''.join(
            int(v).to_bytes(3, 'little', signed=True) for v in values)
        tag = 1
    elif bits == 32:
        data = struct.pack('<%df' % len(values), *values)
        tag = 3
    else:
        raise ValueError(bits)
    block_align = channels * (bits // 8)
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + len(data), b'WAVE',
        b'fmt ', 16, tag, channels, rate, rate * block_align, block_align,
        bits, b'data', len(data))
    return header + data


class HapticProbeGenerateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='haptic-probe-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_generate_sweep_defaults_and_determinism(self):
        out1 = self.tmp / 'sweep1.wav'
        out2 = self.tmp / 'sweep2.wav'
        rc, payload, stdout, stderr = run_cli(
            '--generate', 'sweep', '--out', out1)
        self.assertEqual(rc, 0, stderr)
        self.assertTrue(out1.exists())
        self.assertEqual(payload['schema'], 1)
        self.assertEqual(payload['kind'], 'sweep')
        self.assertEqual(payload['rate'], 48000)
        self.assertEqual(payload['channels'], 2)
        self.assertEqual(payload['bits'], 16)
        self.assertEqual(payload['frames'], 48000)
        self.assertEqual(payload['duration_s'], 1.0)
        self.assertEqual(payload['start_hz'], 20.0)
        self.assertEqual(payload['end_hz'], 1500.0)
        self.assertEqual(payload['sweep'], 'log')
        self.assertEqual(payload['file'], str(out1))

        parsed = wav_asset.parse_wav(out1.read_bytes())
        self.assertEqual(parsed.rate, 48000)
        self.assertEqual(parsed.channels, 2)
        self.assertEqual(parsed.frames, 48000)
        self.assertEqual(parsed.format, 'pcm')
        self.assertEqual(parsed.bits, 16)
        samples = wav_asset.decode_samples(parsed)
        self.assertGreater(max(abs(s) for s in samples), 0.5)
        self.assertLessEqual(max(abs(s) for s in samples), 0.81)

        # Same options -> identical PCM bytes; stdout differs only in file.
        rc2, payload2, _, stderr2 = run_cli(
            '--generate', 'sweep', '--out', out2,
            '--start-hz', '20', '--end-hz', '1500',
            '--duration', '1.0', '--log')
        self.assertEqual(rc2, 0, stderr2)
        self.assertEqual(out1.read_bytes(), out2.read_bytes())
        payload2.pop('file')
        payload.pop('file')
        self.assertEqual(payload, payload2)

    def test_generate_sweep_linear_and_options(self):
        log_path = self.tmp / 'log.wav'
        lin_path = self.tmp / 'lin.wav'
        rc, payload, _, stderr = run_cli(
            '--generate', 'sweep', '--out', log_path,
            '--start-hz', '100', '--end-hz', '1000',
            '--duration', '0.1', '--log')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(payload['frames'], 4800)
        self.assertEqual(payload['sweep'], 'log')
        rc2, payload2, _, stderr2 = run_cli(
            '--generate', 'sweep', '--out', lin_path,
            '--start-hz', '100', '--end-hz', '1000',
            '--duration', '0.1', '--linear')
        self.assertEqual(rc2, 0, stderr2)
        self.assertEqual(payload2['sweep'], 'linear')
        self.assertNotEqual(log_path.read_bytes(), lin_path.read_bytes())
        self.assertEqual(wav_asset.parse_wav(lin_path.read_bytes()).frames, 4800)

    def test_generate_pulse_shape_and_options(self):
        pulse_path = self.tmp / 'pulse.wav'
        rc, payload, _, stderr = run_cli(
            '--generate', 'pulse', '--out', pulse_path,
            '--duration', '0.1', '--freq-hz', '120',
            '--pulse-ms', '10', '--amplitude', '0.6')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(payload['kind'], 'pulse')
        self.assertEqual(payload['frames'], 4800)
        self.assertEqual(payload['freq_hz'], 120.0)
        self.assertEqual(payload['pulse_ms'], 10.0)
        parsed = wav_asset.parse_wav(pulse_path.read_bytes())
        samples = wav_asset.decode_samples(parsed)
        self.assertEqual(len(samples), 4800 * 2)
        burst = samples[:480 * 2]  # 10 ms burst
        tail = samples[480 * 2:]
        self.assertGreater(max(abs(s) for s in burst), 0.5)
        self.assertTrue(all(s == 0.0 for s in tail))
        self.assertEqual(samples[0], 0.0)
        # Stereo channels are both present and identical for the pulse.
        self.assertEqual(samples[0::2], samples[1::2])
        out_json = self.tmp / 'pulse.json'
        rc2, _, _, stderr2 = run_cli(
            '--generate', 'pulse', '--out', pulse_path,
            '--duration', '0.1', '--json', out_json)
        self.assertEqual(rc2, 0, stderr2)
        self.assertEqual(json.loads(out_json.read_text(encoding='utf-8'))['kind'],
                         'pulse')

    def test_generate_invalid_arguments_have_stable_exit_codes(self):
        out = self.tmp / 'bad.wav'
        bad_cases = [
            ('--generate', 'sweep', '--out', out, '--duration', '0'),
            ('--generate', 'sweep', '--out', out, '--duration', '-1'),
            ('--generate', 'sweep', '--out', out, '--duration', 'nan'),
            ('--generate', 'sweep', '--out', out, '--start-hz', '0'),
            ('--generate', 'sweep', '--out', out, '--end-hz', '-1'),
            ('--generate', 'sweep', '--out', out, '--amplitude', '1.5'),
            ('--generate', 'sweep', '--out', out, '--duration', '1000'),
            ('--generate', 'pulse', '--out', out, '--freq-hz', '0'),
            ('--generate', 'pulse', '--out', out, '--pulse-ms', '0'),
        ]
        for args in bad_cases:
            with self.subTest(args=args):
                rc, payload, stdout, stderr = run_cli(*args)
                self.assertEqual(rc, probe.EXIT_INVALID_INPUT, stderr)
                self.assertIsNotNone(payload)
                self.assertEqual(payload['schema'], 1)
                self.assertIn('error', payload)
        # Missing --out / unknown kind / mutually exclusive sweep modes.
        for args in (
                ('--generate', 'sweep'),
                ('--generate', 'noise', '--out', out),
                ('--generate', 'sweep', '--out', out, '--log', '--linear'),
                ('--offline', '--wav', out, '--generate', 'sweep')):
            with self.subTest(args=args):
                rc, _, _, _ = run_cli(*args)
                self.assertEqual(rc, 2)


class HapticProbeOfflineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='haptic-probe-offline-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _generate(self, name='sweep.wav', *extra):
        path = self.tmp / name
        rc, payload, stdout, stderr = run_cli(
            '--generate', 'sweep', '--out', path, *extra)
        self.assertEqual(rc, 0, stderr)
        return path

    def test_offline_summary_determinism_and_json_file(self):
        wav_path = self._generate(
            'sweep.wav', '--duration', '0.05', '--start-hz', '100',
            '--end-hz', '1000', '--linear')
        json1 = self.tmp / 'summary1.json'
        json2 = self.tmp / 'summary2.json'
        rc, payload, stdout, stderr = run_cli(
            '--offline', '--wav', wav_path, '--json', json1)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(payload['schema'], 1)
        self.assertEqual(payload['mode'], 'offline')
        self.assertEqual(payload['rate'], 48000)
        self.assertEqual(payload['channels'], 2)
        self.assertEqual(payload['frames'], 2400)
        self.assertAlmostEqual(payload['duration_s'], 0.05, places=6)
        self.assertGreaterEqual(payload['rendered_frames'], 2400)
        self.assertTrue(payload['finite'])
        self.assertTrue(payload['amplitude_ok'])
        self.assertTrue(payload['duration_ok'])
        self.assertTrue(payload['source_ended'])
        self.assertTrue(payload['bus_idle'])
        self.assertEqual(payload['non_finite_samples'], 0)
        self.assertEqual(payload['bus_errors'], 0)
        self.assertEqual(payload['player_errors'], 0)
        self.assertGreater(payload['peak'], 0.0)
        self.assertLessEqual(payload['peak'], 1.0)
        self.assertGreater(payload['rms'], 0.0)
        self.assertEqual(payload['player_status']['voices'], 0)
        self.assertEqual(payload['player_status']['tails'], 0)
        self.assertEqual(payload['player_status']['started'], 1)
        self.assertEqual(payload['player_status']['stopped'], 1)
        self.assertEqual(
            set(payload['player_status']),
            set(probe_summary_status_keys()))
        file_payload = json.loads(json1.read_text(encoding='utf-8'))
        self.assertEqual(file_payload, payload)

        rc2, payload2, stdout2, stderr2 = run_cli(
            '--offline', '--wav', wav_path, '--json', json2)
        self.assertEqual(rc2, 0, stderr2)
        self.assertEqual(payload2, payload)
        self.assertEqual(json1.read_text(encoding='utf-8'),
                         json2.read_text(encoding='utf-8'))
        self.assertEqual(stdout, stdout2)
        # JSON text is deterministic sorted key order.
        self.assertTrue(stdout.startswith('{"'))

    def test_offline_pulse_and_direct_check(self):
        wav_path = self.tmp / 'pulse.wav'
        rc, _, _, stderr = run_cli(
            '--generate', 'pulse', '--out', wav_path,
            '--duration', '0.05', '--freq-hz', '200', '--pulse-ms', '5')
        self.assertEqual(rc, 0, stderr)
        summary = probe.offline_check(wav_path)
        self.assertTrue(summary['finite'])
        self.assertTrue(summary['amplitude_ok'])
        self.assertTrue(summary['source_ended'])
        self.assertEqual(summary['frames'], 2400)
        rc2, payload, _, stderr2 = run_cli(
            '--offline', '--wav', wav_path)
        self.assertEqual(rc2, 0, stderr2)
        self.assertEqual(payload, summary)

    def test_offline_invalid_and_missing_input_exit_codes(self):
        # Missing file -> I/O exit code 4 with stable JSON error.
        rc, payload, stdout, stderr = run_cli(
            '--offline', '--wav', self.tmp / 'missing.wav')
        self.assertEqual(rc, probe.EXIT_IO_ERROR, stderr)
        self.assertEqual(payload['error'], 'io_error')

        # Truncated/invalid WAV -> invalid input exit code 2.
        bad = self.tmp / 'bad.wav'
        bad.write_bytes(b'RIFF')
        rc, payload, _, stderr = run_cli('--offline', '--wav', bad)
        self.assertEqual(rc, probe.EXIT_INVALID_INPUT, stderr)
        self.assertEqual(payload['error'], 'asset_truncated')

        bad.write_bytes(b'not a wav file at all')
        rc, payload, _, _ = run_cli('--offline', '--wav', bad)
        self.assertEqual(rc, probe.EXIT_INVALID_INPUT)
        self.assertEqual(payload['error'], 'asset_invalid_wav')

        # Valid container/content but wrong sample rate / float range errors.
        rate_path = self.tmp / 'rate.wav'
        rate_path.write_bytes(make_wav_bytes([1, 2, 3, 4], rate=44100))
        rc, payload, _, _ = run_cli('--offline', '--wav', rate_path)
        self.assertEqual(rc, probe.EXIT_INVALID_INPUT)
        self.assertEqual(payload['error'], 'asset_sample_rate_mismatch')

        nan_path = self.tmp / 'nan.wav'
        nan_path.write_bytes(make_wav_bytes(
            [0.0, float('nan')], bits=32))
        rc, payload, _, _ = run_cli('--offline', '--wav', nan_path)
        self.assertEqual(rc, probe.EXIT_INVALID_INPUT)
        self.assertEqual(payload['error'], 'asset_float_non_finite')

        # Zero-frame valid WAV fails player start validation -> exit code 3.
        frame_path = self.tmp / 'empty.wav'
        fmt = struct.pack(
            '<HHIIHH', 1, 2, 48000, 48000 * 4, 4, 16)
        body = (b'WAVE' + b'fmt ' + struct.pack('<I', len(fmt)) + fmt
                + b'data' + struct.pack('<I', 0))
        frame_path.write_bytes(
            b'RIFF' + struct.pack('<I', len(body)) + body)
        rc, payload, _, _ = run_cli('--offline', '--wav', frame_path)
        self.assertEqual(rc, probe.EXIT_VALIDATION_FAILED)
        self.assertEqual(payload['error'], 'waveform_start_failed')

    def test_offline_rejects_oversize_file_and_too_long_duration(self):
        # Sparse file larger than the fixed byte ceiling is rejected by fstat
        # before any read.
        big = self.tmp / 'big.wav'
        big.write_bytes(make_wav_bytes([0, 0]))
        with big.open('r+b') as fh:
            fh.truncate(probe.MAX_PROBE_WAV_BYTES + 1)
        rc, payload, _, stderr = run_cli('--offline', '--wav', big)
        self.assertEqual(rc, probe.EXIT_INVALID_INPUT, stderr)
        self.assertEqual(payload['error'], 'asset_file_too_large')
        with mock.patch.object(probe, 'MAX_PROBE_WAV_BYTES', 16):
            with self.assertRaises(probe.ProbeError) as ctx:
                probe.offline_check(big)
            self.assertEqual(ctx.exception.code, 'asset_file_too_large')

        # A valid container declaring more than 30 s of audio is rejected by
        # the duration/frame ceiling before playback.
        frames = probe.MAX_OFFLINE_FRAMES + 1
        data_len = frames * 4
        header = struct.pack(
            '<4sI4s4sIHHIIHH4sI',
            b'RIFF', 36 + data_len, b'WAVE',
            b'fmt ', 16, 1, 2, 48000, 48000 * 4, 4, 16,
            b'data', data_len)
        long_path = self.tmp / 'long.wav'
        long_path.write_bytes(header)
        with long_path.open('r+b') as fh:
            fh.truncate(len(header) + data_len)
        rc, payload, _, stderr = run_cli('--offline', '--wav', long_path)
        self.assertEqual(rc, probe.EXIT_INVALID_INPUT, stderr)
        self.assertEqual(payload['error'], 'asset_too_long')

    def test_offline_rejects_symlinks_special_files_and_changed_proc(self):
        wav_path = self._generate('target.wav', '--duration', '0.01')
        link = self.tmp / 'link.wav'
        link.symlink_to(wav_path)
        rc, payload, _, stderr = run_cli('--offline', '--wav', link)
        self.assertEqual(rc, probe.EXIT_INVALID_INPUT, stderr)
        self.assertEqual(payload['error'], 'asset_symlink')

        directory = self.tmp / 'dir.wav'
        directory.mkdir()
        rc, payload, _, stderr = run_cli('--offline', '--wav', directory)
        self.assertEqual(rc, probe.EXIT_INVALID_INPUT, stderr)
        self.assertEqual(payload['error'], 'asset_not_regular')

        if hasattr(os, 'mkfifo'):
            fifo = self.tmp / 'fifo.wav'
            os.mkfifo(fifo)
            rc, payload, _, stderr = run_cli('--offline', '--wav', fifo)
            self.assertEqual(rc, probe.EXIT_INVALID_INPUT, stderr)
            self.assertEqual(payload['error'], 'asset_not_regular')

        if os.path.exists('/dev/null'):
            rc, payload, _, stderr = run_cli(
                '--offline', '--wav', '/dev/null')
            self.assertEqual(rc, probe.EXIT_INVALID_INPUT, stderr)
            self.assertEqual(payload['error'], 'asset_not_regular')

        # procfs reports a regular file with st_size == 0 but yields data;
        # bounded read detects the size mismatch instead of trusting fstat.
        proc_status = Path('/proc/self/status')
        if proc_status.exists():
            with self.assertRaises(probe.ProbeError) as ctx:
                probe.offline_check(proc_status)
            self.assertIn(
                ctx.exception.code, ('asset_file_changed', 'asset_too_large'))

    def test_offline_render_block_and_frame_caps_fail_closed(self):
        wav_path = self._generate('cap.wav', '--duration', '0.05')
        with mock.patch.object(probe, 'MAX_OFFLINE_BLOCKS', 2):
            with self.assertRaises(probe.ProbeError) as ctx:
                probe.offline_check(wav_path)
            self.assertEqual(ctx.exception.code, 'render_limit_exceeded')
            self.assertEqual(
                ctx.exception.exit_code, probe.EXIT_VALIDATION_FAILED)
        with mock.patch.object(probe, 'MAX_OFFLINE_OUTPUT_FRAMES', 480):
            with self.assertRaises(probe.ProbeError) as ctx:
                probe.offline_check(wav_path)
            self.assertEqual(ctx.exception.code, 'render_limit_exceeded')
            self.assertEqual(
                ctx.exception.exit_code, probe.EXIT_VALIDATION_FAILED)

    def test_offline_json_write_failure(self):
        wav_path = self._generate('ok.wav', '--duration', '0.01')
        bad_json = self.tmp / 'no-such-dir' / 'out.json'
        rc, payload, _, _ = run_cli(
            '--offline', '--wav', wav_path, '--json', bad_json)
        self.assertEqual(rc, probe.EXIT_IO_ERROR)
        self.assertEqual(payload['error'], 'io_error')

    def test_cli_from_different_cwd(self):
        # Tool inserts repository root itself so generation works from tmp.
        out = self.tmp / 'cwd.wav'
        rc, payload, _, stderr = run_cli(
            '--generate', 'pulse', '--out', out, '--duration', '0.02',
            cwd=self.tmp)
        self.assertEqual(rc, 0, stderr)
        self.assertTrue(out.exists())
        self.assertEqual(payload['kind'], 'pulse')


def probe_summary_status_keys():
    from ds5.waveform_player import WaveformPlayer
    return WaveformPlayer().status().keys()


if __name__ == '__main__':
    unittest.main()
