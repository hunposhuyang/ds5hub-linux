"""Tests for the offline latency probe tool (generate/analyze/errors)."""
from __future__ import annotations

from array import array
import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_TOOL = _ROOT / 'tools' / 'latency_probe.py'
from tools import latency_probe as probe  # noqa: E402


def _run_cli(*args):
    proc = subprocess.run(
        [sys.executable, str(_TOOL), *map(str, args)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        timeout=60)
    payload = None
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            payload = None
    return proc.returncode, payload, proc.stdout, proc.stderr


def _read_pcm16_frames(path):
    with wave.open(str(path), 'rb') as handle:
        params = handle.getparams()
        raw = handle.readframes(params.nframes)
    return params, raw


def _write_pcm16(path, raw_frames, *, channels=2, rate=48000):
    with wave.open(str(path), 'wb') as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(raw_frames)


def _write_pcm_raw(path, samples, bits, *, channels=2, rate=48000):
    """Write interleaved signed integer samples as PCM16/24/32 WAV."""
    if bits == 16:
        data = array('h', samples)
        if sys.byteorder != 'little':
            data.byteswap()
        data = data.tobytes()
    elif bits == 32:
        data = array('i', samples)
        if sys.byteorder != 'little':
            data.byteswap()
        data = data.tobytes()
    elif bits == 24:
        chunks = bytearray()
        for value in samples:
            chunks.extend(int(value).to_bytes(3, 'little', signed=True))
        data = bytes(chunks)
    else:
        raise ValueError(bits)
    block_align = channels * (bits // 8)
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + len(data), b'WAVE',
        b'fmt ', 16, 1, channels, rate, rate * block_align, block_align,
        bits, b'data', len(data))
    with open(path, 'wb') as handle:
        handle.write(header)
        handle.write(data)


class LatencyProbeGenerateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='latency-probe-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(
            self.tmp, ignore_errors=True))

    def test_generate_wav_and_markers_schema(self):
        wav_path = self.tmp / 'probe.wav'
        markers_path = self.tmp / 'markers.json'
        rc, payload, stdout, stderr = _run_cli(
            '--generate', wav_path, '--markers', markers_path)
        self.assertEqual(rc, 0, stderr)
        self.assertTrue(wav_path.exists())
        self.assertTrue(markers_path.exists())
        meta = json.loads(markers_path.read_text(encoding='utf-8'))
        self.assertEqual(set(meta),
                         {'schema', 'rate', 'channels', 'markers',
                          'duration_s'})
        self.assertEqual(meta['schema'], 1)
        self.assertEqual(meta['rate'], 48000)
        self.assertEqual(meta['channels'], 2)
        self.assertEqual(meta['duration_s'], 6.0)
        self.assertGreaterEqual(len(meta['markers']), 3)
        self.assertEqual([m['id'] for m in meta['markers']],
                         list(range(len(meta['markers']))))
        samples = [m['sample'] for m in meta['markers']]
        self.assertEqual(samples, sorted(samples))
        self.assertTrue(all(isinstance(s, int) and s >= 0 for s in samples))

        params, raw = _read_pcm16_frames(wav_path)
        self.assertEqual(params.nchannels, 2)
        self.assertEqual(params.sampwidth, 2)
        self.assertEqual(params.framerate, 48000)
        self.assertEqual(params.nframes, 6 * 48000)
        pcm = array('h')
        pcm.frombytes(raw)
        if sys.byteorder != 'little':
            pcm.byteswap()
        # Generated pulse peak is exactly at the recorded marker sample.
        for marker in meta['markers']:
            base = marker['sample'] * 2
            self.assertEqual(abs(pcm[base]), 16384)
            self.assertEqual(pcm[base], pcm[base + 1])
        # Deterministic output across runs.
        wav2 = self.tmp / 'probe2.wav'
        markers2 = self.tmp / 'markers2.json'
        rc2, _, _, stderr2 = _run_cli(
            '--generate', wav2, '--markers', markers2)
        self.assertEqual(rc2, 0, stderr2)
        self.assertEqual(wav_path.read_bytes(), wav2.read_bytes())
        self.assertEqual(markers_path.read_bytes(), markers2.read_bytes())

    def test_generate_via_direct_api(self):
        wav_path = self.tmp / 'direct.wav'
        markers_path = self.tmp / 'direct.json'
        meta = probe.generate_wav(wav_path, markers_path)
        self.assertEqual(meta['schema'], 1)
        self.assertTrue(wav_path.exists())
        result = probe.analyze_wav(wav_path, markers_path)
        self.assertEqual(result['schema'], 1)
        self.assertEqual(result['markers_detected'], len(meta['markers']))
        self.assertEqual(result['delays_ms'],
                         [0.0] * len(meta['markers']))
        self.assertEqual(result['p50_ms'], 0.0)
        self.assertEqual(result['p95_ms'], 0.0)
        self.assertEqual(result['max_ms'], 0.0)


class LatencyProbeAnalyzeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='latency-probe-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(
            self.tmp, ignore_errors=True))
        self.wav = self.tmp / 'probe.wav'
        self.markers = self.tmp / 'markers.json'
        probe.generate_wav(self.wav, self.markers)
        self.meta = json.loads(self.markers.read_text(encoding='utf-8'))

    def test_zero_delay_analysis_outputs_schema(self):
        rc, payload, stdout, stderr = _run_cli(
            '--analyze', self.wav, self.markers)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(set(payload), {
            'schema', 'delays_ms', 'p50_ms', 'p95_ms', 'max_ms',
            'markers_detected'})
        self.assertEqual(payload['schema'], 1)
        self.assertEqual(payload['markers_detected'],
                         len(self.meta['markers']))
        self.assertEqual(payload['delays_ms'],
                         [0.0] * len(self.meta['markers']))
        self.assertEqual(payload['p50_ms'], 0.0)
        self.assertEqual(payload['p95_ms'], 0.0)
        self.assertEqual(payload['max_ms'], 0.0)

    def test_analysis_accepts_markers_flag_variant(self):
        rc, payload, stdout, stderr = _run_cli(
            '--analyze', self.wav, '--markers', self.markers)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(payload['max_ms'], 0.0)

    def test_synthetic_delay_analysis(self):
        params, raw = _read_pcm16_frames(self.wav)
        delay_frames = 240  # 5 ms @ 48 kHz
        zero_frame = b'\x00\x00\x00\x00'
        delayed = zero_frame * delay_frames + raw
        delayed_path = self.tmp / 'delayed.wav'
        _write_pcm16(delayed_path, delayed)
        rc, payload, stdout, stderr = _run_cli(
            '--analyze', delayed_path, self.markers)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(payload['markers_detected'],
                         len(self.meta['markers']))
        self.assertEqual(len(payload['delays_ms']),
                         len(self.meta['markers']))
        expected = delay_frames / 48000.0 * 1000.0
        for value in payload['delays_ms']:
            self.assertAlmostEqual(value, expected, places=3)
        self.assertAlmostEqual(payload['p50_ms'], expected, places=3)
        self.assertAlmostEqual(payload['p95_ms'], expected, places=3)
        self.assertAlmostEqual(payload['max_ms'], expected, places=3)

    def test_pcm24_and_pcm32_delayed_recordings(self):
        params, raw = _read_pcm16_frames(self.wav)
        source = array('h')
        source.frombytes(raw)
        if sys.byteorder != 'little':
            source.byteswap()
        delay_frames = 120  # 2.5 ms
        zero = [0] * (delay_frames * 2)
        for bits, shift in ((24, 8), (32, 16)):
            samples = zero + [int(v) << shift for v in source]
            path = self.tmp / f'delayed_pcm{bits}.wav'
            _write_pcm_raw(path, samples, bits)
            rc, payload, stdout, stderr = _run_cli(
                '--analyze', path, self.markers)
            self.assertEqual(rc, 0, f'pcm{bits}: {stderr} {stdout}')
            expected = delay_frames / 48000.0 * 1000.0
            for value in payload['delays_ms']:
                self.assertAlmostEqual(value, expected, places=3)


class LatencyProbeErrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='latency-probe-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(
            self.tmp, ignore_errors=True))
        self.wav = self.tmp / 'probe.wav'
        self.markers = self.tmp / 'markers.json'
        probe.generate_wav(self.wav, self.markers)
        self.meta = json.loads(self.markers.read_text(encoding='utf-8'))

    def _assert_error(self, wav_path, markers_path, expected, *,
                      expect_detected=None):
        rc, payload, stdout, stderr = _run_cli(
            '--analyze', wav_path, markers_path)
        self.assertNotEqual(rc, 0, f'expected failure {expected}: {stdout}')
        self.assertIsNotNone(payload, stdout)
        self.assertEqual(payload.get('error'), expected)
        self.assertEqual(payload.get('errors'), [expected])
        if expect_detected is not None:
            self.assertEqual(payload.get('markers_detected'),
                             expect_detected)

    def test_invalid_wav(self):
        bad = self.tmp / 'bad.wav'
        bad.write_bytes(b'this is not a wave file')
        self._assert_error(bad, self.markers, 'invalid_wav')

    def test_sample_rate_mismatch(self):
        path = self.tmp / 'rate44100.wav'
        _write_pcm16(path, b'\x00\x00' * 2 * 48000, rate=44100)
        self._assert_error(path, self.markers, 'sample_rate_mismatch')

    def test_channel_mismatch(self):
        path = self.tmp / 'mono.wav'
        _write_pcm16(path, b'\x00\x00' * 48000, channels=1)
        self._assert_error(path, self.markers, 'channel_mismatch')

    def test_markers_invalid_variants(self):
        valid_wav = self.wav
        bad_json = self.tmp / 'bad.json'
        bad_json.write_text('{not json', encoding='utf-8')
        self._assert_error(valid_wav, bad_json, 'markers_invalid')

        wrong_schema = self.tmp / 'wrong_schema.json'
        data = dict(self.meta)
        data['schema'] = 2
        wrong_schema.write_text(json.dumps(data), encoding='utf-8')
        self._assert_error(valid_wav, wrong_schema, 'markers_invalid')

        wrong_rate = self.tmp / 'wrong_rate.json'
        data = dict(self.meta)
        data['rate'] = 44100
        wrong_rate.write_text(json.dumps(data), encoding='utf-8')
        self._assert_error(valid_wav, wrong_rate, 'markers_invalid')

        nan_marker = self.tmp / 'nan_marker.json'
        data = json.loads(json.dumps(self.meta))
        data['markers'] = [{'id': 0, 'sample': float('nan')}]
        nan_marker.write_text(json.dumps(data), encoding='utf-8')
        self._assert_error(valid_wav, nan_marker, 'markers_invalid')

        empty_markers = self.tmp / 'empty_markers.json'
        data = dict(self.meta)
        data['markers'] = []
        empty_markers.write_text(json.dumps(data), encoding='utf-8')
        self._assert_error(valid_wav, empty_markers, 'markers_invalid')

    def test_clipped_recording(self):
        params, raw = _read_pcm16_frames(self.wav)
        pcm = array('h')
        pcm.frombytes(raw)
        if sys.byteorder != 'little':
            pcm.byteswap()
        pcm[0] = 32767
        path = self.tmp / 'clipped.wav'
        _write_pcm_raw(path, pcm, 16)
        self._assert_error(path, self.markers, 'clipped')

    def test_empty_recording_zero_frames_and_silence(self):
        zero_frames = self.tmp / 'zero_frames.wav'
        _write_pcm16(zero_frames, b'')
        self._assert_error(zero_frames, self.markers, 'empty_recording')

        silence = self.tmp / 'silence.wav'
        _write_pcm16(silence, b'\x00\x00\x00\x00' * 48000)
        self._assert_error(silence, self.markers, 'empty_recording')

    def test_marker_missing(self):
        params, raw = _read_pcm16_frames(self.wav)
        pcm = array('h')
        pcm.frombytes(raw)
        if sys.byteorder != 'little':
            pcm.byteswap()
        last_marker = self.meta['markers'][-1]['sample']
        for frame in range(last_marker - 300, last_marker + 301):
            base = frame * 2
            pcm[base] = 0
            pcm[base + 1] = 0
        path = self.tmp / 'missing.wav'
        _write_pcm_raw(path, pcm, 16)
        self._assert_error(
            path, self.markers, 'marker_missing',
            expect_detected=len(self.meta['markers']) - 1)

    def test_marker_missing_extra_marker_in_json(self):
        data = json.loads(json.dumps(self.meta))
        data['markers'].append(
            {'id': len(data['markers']), 'sample': 270000})
        markers = self.tmp / 'extra_marker.json'
        markers.write_text(json.dumps(data), encoding='utf-8')
        self._assert_error(
            self.wav, markers, 'marker_missing',
            expect_detected=len(self.meta['markers']))

    def test_direct_api_raises_probe_error_code(self):
        bad = self.tmp / 'bad.wav'
        bad.write_bytes(b'bad')
        with self.assertRaises(probe.ProbeError) as ctx:
            probe.analyze_wav(bad, self.markers)
        self.assertEqual(ctx.exception.code, 'invalid_wav')
        self.assertIn('invalid_wav', probe.ERROR_CODES)
        self.assertTrue(math.isfinite(probe.percentile([1.0, 2.0], 0.5)))


if __name__ == '__main__':
    unittest.main()
