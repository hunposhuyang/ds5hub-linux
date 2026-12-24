"""Strict RIFF/WAVE parser tests for ds5.wav_asset."""
from __future__ import annotations

from array import array
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import unittest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import wav_asset  # noqa: E402
from ds5.wav_asset import (  # noqa: E402
    GUID_IEEE_FLOAT,
    GUID_PCM,
    WAVE_FORMAT_EXTENSIBLE,
    WAVE_FORMAT_IEEE_FLOAT,
    WAVE_FORMAT_PCM,
    WavAsset,
    WavError,
    decode_samples,
    parse_wav,
)


def pcm_chunks(samples, *, bits, channels=2, rate=48000,
               valid_bits=None, ext=False, channel_mask=None,
               subformat=None, cb_size=22, block_align=None,
               byte_rate=None, tag=None, fmt_extra=b''):
    """Build a raw ``data`` payload and matching ``fmt `` payload."""
    if bits == 16:
        if isinstance(samples, bytes):
            data = samples
        else:
            arr = array('h', samples)
            if sys.byteorder != 'little':
                arr.byteswap()
            data = arr.tobytes()
    elif bits == 24:
        if isinstance(samples, bytes):
            data = samples
        else:
            data = b''.join(
                int(value).to_bytes(3, 'little', signed=True)
                for value in samples)
    elif bits == 32 and tag == WAVE_FORMAT_IEEE_FLOAT:
        if isinstance(samples, bytes):
            data = samples
        else:
            data = struct.pack(
                '<%df' % len(samples), *samples)
    elif bits == 32:
        if isinstance(samples, bytes):
            data = samples
        else:
            arr = array('i', samples)
            if sys.byteorder != 'little':
                arr.byteswap()
            data = arr.tobytes()
    else:
        data = samples if isinstance(samples, bytes) else bytes(samples)

    actual_bits = bits
    bytes_per_sample = actual_bits // 8
    if block_align is None:
        block_align = channels * bytes_per_sample
    if byte_rate is None:
        byte_rate = rate * block_align
    if valid_bits is None:
        valid_bits = actual_bits
    if tag is None:
        base_tag = WAVE_FORMAT_IEEE_FLOAT if bits == 32 and subformat == GUID_IEEE_FLOAT else None
    else:
        base_tag = tag
    if ext:
        if subformat is None:
            subformat = GUID_PCM
        if base_tag is None:
            base_tag = WAVE_FORMAT_PCM
        fmt = struct.pack(
            '<HHIIHHHHI',
            WAVE_FORMAT_EXTENSIBLE, channels, rate, byte_rate,
            block_align, bits, cb_size, valid_bits,
            channel_mask if channel_mask is not None else
            (0x3 if channels == 2 else 0x4))
        fmt += subformat
    else:
        if base_tag is None:
            base_tag = WAVE_FORMAT_PCM
        fmt = struct.pack(
            '<HHIIHH',
            base_tag, channels, rate, byte_rate, block_align, bits)
        fmt += fmt_extra
    return fmt, data


def raw_chunk(cid, payload, *, pad=True, pad_value=0):
    out = cid + struct.pack('<I', len(payload)) + payload
    if len(payload) & 1:
        if pad:
            out += bytes([pad_value])
    return out


def raw_wav(*chunks, riff_size=None, trailing=b''):
    body = b'WAVE' + b''.join(chunks)
    if riff_size is None:
        riff_size = len(body)
    return b'RIFF' + struct.pack('<I', riff_size) + body + trailing


def make_wav(samples, bits=16, *, channels=2, rate=48000, **kwargs):
    fmt, data = pcm_chunks(samples, bits=bits, channels=channels, rate=rate,
                           **kwargs)
    return raw_wav(
        raw_chunk(b'fmt ', fmt),
        raw_chunk(b'data', data))


class WavValidFormatTests(unittest.TestCase):
    def test_pcm16_stereo_header_fields_and_decode(self):
        samples = [-32768, -16384, 0, 16384, 32767, -1]
        raw = make_wav(samples, bits=16)
        asset = parse_wav(raw)
        self.assertIsInstance(asset, WavAsset)
        self.assertEqual(asset.rate, 48000)
        self.assertEqual(asset.channels, 2)
        self.assertEqual(asset.frames, 3)
        self.assertEqual(asset.format, 'pcm')
        self.assertEqual(asset.bits, 16)
        self.assertEqual(asset.valid_bits, 16)
        self.assertEqual(asset.format_tag, WAVE_FORMAT_PCM)
        self.assertEqual(asset.block_align, 4)
        self.assertEqual(asset.byte_rate, 48000 * 4)
        self.assertEqual(asset.data_bytes, 12)
        self.assertEqual(asset.pcm_bytes, struct.pack('<6h', *samples))
        self.assertEqual(asset.sample_format, 'pcm16')
        self.assertAlmostEqual(asset.duration_s, 3 / 48000.0, places=12)
        self.assertIs(type(asset.pcm_bytes), bytes)
        decoded = decode_samples(asset)
        self.assertEqual(len(decoded), 6)
        self.assertAlmostEqual(decoded[0], -1.0)
        self.assertAlmostEqual(decoded[4], 32767 / 32768.0)

    def test_pcm24_sign_extension_and_mono_parameter(self):
        samples = [-8388608, -8388607, -1, 0, 1, 8388607]
        raw = make_wav(samples, bits=24, channels=1)
        asset = parse_wav(raw, channels=1)
        self.assertEqual(asset.frames, 6)
        self.assertEqual(asset.channels, 1)
        self.assertEqual(asset.bits, 24)
        self.assertEqual(asset.valid_bits, 24)
        self.assertEqual(asset.block_align, 3)
        decoded = decode_samples(asset)
        self.assertAlmostEqual(decoded[0], -1.0)
        self.assertAlmostEqual(decoded[1], -8388607 / 8388608.0)
        self.assertAlmostEqual(decoded[2], -1.0 / 8388608.0)
        self.assertEqual(decoded[3], 0.0)
        self.assertAlmostEqual(decoded[4], 1.0 / 8388608.0)
        self.assertAlmostEqual(decoded[5], 8388607 / 8388608.0)
        # Negative 24-bit values must not be treated as unsigned positive.
        self.assertLess(decoded[0], 0.0)
        self.assertLess(decoded[1], 0.0)
        self.assertLess(decoded[2], 0.0)

    def test_pcm24_mono_odd_data_chunk_requires_and_accepts_pad(self):
        # 1 frame of mono PCM24 is 3 bytes: odd data chunk size, pad required.
        raw = make_wav([-8388608], bits=24, channels=1)
        self.assertIn(bytes([0]), raw[-1:])
        asset = parse_wav(raw, channels=1)
        self.assertEqual(asset.frames, 1)
        self.assertEqual(asset.pcm_bytes, (-8388608).to_bytes(3, 'little', signed=True))
        self.assertAlmostEqual(decode_samples(asset)[0], -1.0)
        fmt, data = pcm_chunks([-8388608], bits=24, channels=1)
        body = (b'WAVE' + raw_chunk(b'fmt ', fmt)
                + raw_chunk(b'data', data, pad=False))
        bad = b'RIFF' + struct.pack('<I', len(body)) + body
        with self.assertRaises(WavError) as ctx:
            parse_wav(bad, channels=1)
        self.assertEqual(ctx.exception.code, 'asset_invalid_wav')

    def test_pcm32_stereo(self):
        samples = [-2147483648, -1, 0, 2147483647]
        asset = parse_wav(make_wav(samples, bits=32))
        self.assertEqual(asset.frames, 2)
        self.assertEqual(asset.bits, 32)
        self.assertEqual(asset.block_align, 8)
        decoded = decode_samples(asset)
        self.assertAlmostEqual(decoded[0], -1.0)
        self.assertAlmostEqual(decoded[2], 0.0)
        self.assertGreater(decoded[3], 0.999)

    def test_float32_stereo_and_bounds(self):
        samples = [-1.0, -0.5, 0.0, 0.25, 1.0, -0.0]
        raw = make_wav(samples, bits=32, tag=WAVE_FORMAT_IEEE_FLOAT)
        asset = parse_wav(raw)
        self.assertEqual(asset.format, 'float')
        self.assertEqual(asset.bits, 32)
        self.assertEqual(asset.valid_bits, 32)
        self.assertEqual(asset.format_tag, WAVE_FORMAT_IEEE_FLOAT)
        self.assertEqual(asset.sample_format, 'float32')
        decoded = decode_samples(asset)
        for got, want in zip(decoded, samples):
            self.assertEqual(got, want)

    def test_extensible_pcm_and_float(self):
        samples = [-1000, 1000, 2000, -2000]
        raw = make_wav(samples, bits=16, ext=True)
        asset = parse_wav(raw)
        self.assertTrue(asset.extensible)
        self.assertEqual(asset.channel_mask, 0x3)
        self.assertEqual(asset.format, 'pcm')
        self.assertEqual(asset.format_tag, WAVE_FORMAT_PCM)

        raw_f = make_wav(
            [-0.25, 0.25], bits=32, ext=True, subformat=GUID_IEEE_FLOAT,
            tag=WAVE_FORMAT_IEEE_FLOAT)
        asset_f = parse_wav(raw_f)
        self.assertEqual(asset_f.format, 'float')
        self.assertTrue(asset_f.extensible)
        self.assertAlmostEqual(decode_samples(asset_f)[0], -0.25)

        raw_mono = make_wav(
            [1, 2, 3], bits=16, channels=1, ext=True, channel_mask=0x4)
        asset_mono = parse_wav(raw_mono, channels=1)
        self.assertEqual(asset_mono.channel_mask, 0x4)

    def test_unknown_chunks_skipped_with_pad(self):
        fmt, data = pcm_chunks([1, 2, 3, 4], bits=16)
        raw = raw_wav(
            raw_chunk(b'JUNK', b'abc', pad=True),  # odd size + pad
            raw_chunk(b'fmt ', fmt),
            raw_chunk(b'LIST', b'12345', pad=True),
            raw_chunk(b'data', data),
            raw_chunk(b'AFTR', b'xyz', pad=True))
        asset = parse_wav(raw)
        self.assertEqual(asset.frames, 2)
        self.assertEqual(asset.pcm_bytes, struct.pack('<4h', 1, 2, 3, 4))

    def test_pcm_fmt_18_with_zero_extension_accepted(self):
        fmt, data = pcm_chunks([1, 2], bits=16, fmt_extra=b'\x00\x00')
        raw = raw_wav(raw_chunk(b'fmt ', fmt), raw_chunk(b'data', data))
        asset = parse_wav(raw)
        self.assertEqual(asset.frames, 1)

    def test_parse_accepts_bytearray_and_memoryview(self):
        raw = make_wav([1, 2], bits=16)
        for value in (bytearray(raw), memoryview(raw)):
            asset = parse_wav(value)
            self.assertEqual(asset.frames, 1)

    def test_max_duration_and_max_frames(self):
        raw = make_wav([0] * 10, bits=16)  # 5 frames
        self.assertEqual(parse_wav(raw, max_frames=5).frames, 5)
        with self.assertRaises(WavError) as ctx:
            parse_wav(raw, max_frames=4)
        self.assertEqual(ctx.exception.code, 'asset_too_long')
        self.assertEqual(parse_wav(raw, max_duration_s=5 / 48000.0).frames, 5)
        with self.assertRaises(WavError) as ctx:
            parse_wav(raw, max_duration_s=4 / 48000.0)
        self.assertEqual(ctx.exception.code, 'asset_too_long')


class WavErrorMatrixTests(unittest.TestCase):
    def assert_code(self, raw, code, **kwargs):
        with self.assertRaises(WavError) as ctx:
            parse_wav(raw, **kwargs)
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))

    def test_truncated_and_invalid_container(self):
        fmt, data = pcm_chunks([1, 2], bits=16)
        good = raw_wav(raw_chunk(b'fmt ', fmt), raw_chunk(b'data', data))
        self.assert_code(b'', 'asset_truncated')
        self.assert_code(b'RIFF', 'asset_truncated')
        self.assert_code(good[:-1], 'asset_truncated')
        self.assert_code(b'RIFX' + good[4:], 'asset_invalid_wav')
        self.assert_code(good[:8] + b'AVI ' + good[12:], 'asset_invalid_wav')
        self.assert_code(good + b'x', 'asset_invalid_wav')
        # RIFF size smaller than actual body.
        small = b'RIFF' + struct.pack('<I', len(good) - 10) + good[8:]
        self.assert_code(small, 'asset_invalid_wav')
        # Trailing incomplete chunk header inside declared RIFF.
        body = b'WAVE' + raw_chunk(b'fmt ', fmt) + raw_chunk(b'data', data) + b'abc'
        bad = b'RIFF' + struct.pack('<I', len(body)) + body
        self.assert_code(bad, 'asset_invalid_wav')

    def test_chunk_boundaries_pad_and_duplicates(self):
        fmt, data = pcm_chunks([1, 2], bits=16)
        # Chunk size exceeds declared RIFF boundary.
        body = (b'WAVE' + raw_chunk(b'fmt ', fmt)
                + b'data' + struct.pack('<I', len(data) + 10) + data)
        raw = b'RIFF' + struct.pack('<I', len(body)) + body
        self.assert_code(raw, 'asset_invalid_wav')
        # Odd unknown chunk missing pad byte.
        body = (b'WAVE' + raw_chunk(b'fmt ', fmt)
                + raw_chunk(b'data', data)
                + b'JUNK' + struct.pack('<I', 1) + b'x')
        raw = b'RIFF' + struct.pack('<I', len(body)) + body
        self.assert_code(raw, 'asset_invalid_wav')
        # Odd unknown chunk non-zero pad byte.
        raw = raw_wav(
            raw_chunk(b'fmt ', fmt),
            raw_chunk(b'data', data),
            raw_chunk(b'JUNK', b'x', pad=True, pad_value=1))
        self.assert_code(raw, 'asset_invalid_wav')
        # Duplicate fmt/data.
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt), raw_chunk(b'fmt ', fmt),
                    raw_chunk(b'data', data)),
            'asset_invalid_wav')
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt), raw_chunk(b'data', data),
                    raw_chunk(b'data', data)),
            'asset_invalid_wav')
        # Missing fmt/data.
        self.assert_code(raw_wav(raw_chunk(b'data', data)), 'asset_invalid_wav')
        self.assert_code(raw_wav(raw_chunk(b'fmt ', fmt)), 'asset_invalid_wav')

    def test_format_tag_bits_and_extensible_validation(self):
        fmt, data = pcm_chunks([1, 2], bits=16)
        # Unsupported tag (ADPCM=2).
        fmt8, _ = pcm_chunks([0], bits=16, tag=2)
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt8), raw_chunk(b'data', fmt8)),
            'asset_unsupported_format')
        # Unsupported PCM bits 8.
        fmt_bits, data_bits = pcm_chunks(
            b'\x00\x00', bits=8, channels=1, block_align=1)
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt_bits), raw_chunk(b'data', data_bits)),
            'asset_unsupported_format', channels=1)
        # Float64 unsupported.
        fmt_f64, data_f64 = pcm_chunks(
            struct.pack('<d', 0.0), bits=64, channels=1,
            tag=WAVE_FORMAT_IEEE_FLOAT)
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt_f64), raw_chunk(b'data', data_f64)),
            'asset_unsupported_format', channels=1)
        # Wrong EXTENSIBLE GUID.
        bad_guid = bytes.fromhex('0100000000001000800000aa00389b70')
        raw = make_wav([1, 2], bits=16, ext=True, subformat=bad_guid)
        self.assert_code(raw, 'asset_unsupported_format')
        # EXTENSIBLE valid bits mismatch.
        raw = make_wav([1, 2], bits=16, ext=True, valid_bits=12)
        self.assert_code(raw, 'asset_unsupported_format')
        # EXTENSIBLE channel mask mismatch (stereo expects 0x3).
        raw = make_wav([1, 2], bits=16, ext=True, channel_mask=0x4)
        self.assert_code(raw, 'asset_unsupported_format')
        raw = make_wav([1, 2], bits=16, ext=True, channel_mask=0x0)
        self.assert_code(raw, 'asset_unsupported_format')
        # EXTENSIBLE wrong cbSize / size.
        raw = make_wav([1, 2], bits=16, ext=True, cb_size=0)
        self.assert_code(raw, 'asset_invalid_wav')
        # Plain fmt chunk size 18 with non-zero extension.
        fmt18, _ = pcm_chunks([1, 2], bits=16, fmt_extra=b'\x01\x00')
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt18), raw_chunk(b'data', data)),
            'asset_invalid_wav')
        # Non-standard plain fmt size 20.
        fmt20, _ = pcm_chunks([1, 2], bits=16, fmt_extra=b'\x00\x00\x00\x00')
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt20), raw_chunk(b'data', data)),
            'asset_invalid_wav')

    def test_rate_channel_alignment_and_size_errors(self):
        fmt, data = pcm_chunks([1, 2], bits=16, rate=44100)
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt), raw_chunk(b'data', data)),
            'asset_sample_rate_mismatch')
        fmt, data = pcm_chunks([1, 2], bits=16, channels=1)
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt), raw_chunk(b'data', data)),
            'asset_channel_count')
        # Valid mono works when requested.
        self.assertEqual(
            parse_wav(
                raw_wav(raw_chunk(b'fmt ', fmt), raw_chunk(b'data', data)),
                channels=1).frames, 2)
        # block_align and byte_rate mismatches.
        fmt, data = pcm_chunks([1, 2], bits=16, block_align=6)
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt), raw_chunk(b'data', data)),
            'asset_invalid_wav')
        fmt, data = pcm_chunks([1, 2], bits=16, byte_rate=12345)
        self.assert_code(
            raw_wav(raw_chunk(b'fmt ', fmt), raw_chunk(b'data', data)),
            'asset_invalid_wav')
        # Data size not a multiple of block_align.
        fmt, data = pcm_chunks([1, 2], bits=16)
        bad_data = data[:-1]
        raw = raw_wav(
            raw_chunk(b'fmt ', fmt),
            raw_chunk(b'data', bad_data))
        self.assert_code(raw, 'asset_invalid_wav')

    def test_float_non_finite_and_out_of_range(self):
        def float_wav(values):
            fmt, data = pcm_chunks(
                struct.pack('<%df' % len(values), *values),
                bits=32, tag=WAVE_FORMAT_IEEE_FLOAT)
            return raw_wav(raw_chunk(b'fmt ', fmt), raw_chunk(b'data', data))
        for bad in (float('nan'), float('inf'), float('-inf')):
            with self.subTest(bad=bad):
                self.assert_code(float_wav([0.0, bad]), 'asset_float_non_finite')
        for bad in (1.0001, -1.0001, 2.0, -2.0):
            with self.subTest(bad=bad):
                self.assert_code(float_wav([bad, 0.0]), 'asset_float_out_of_range')
        # Exact +/-1.0 is allowed.
        asset = parse_wav(float_wav([-1.0, 1.0]))
        self.assertEqual(asset.frames, 1)

    def test_argument_and_input_validation(self):
        raw = make_wav([1, 2], bits=16)
        with self.assertRaises(WavError) as ctx:
            parse_wav('not bytes')
        self.assertEqual(ctx.exception.code, 'asset_invalid_wav')
        with self.assertRaises(ValueError):
            parse_wav(raw, sample_rate=0)
        with self.assertRaises(ValueError):
            parse_wav(raw, sample_rate=True)
        with self.assertRaises(ValueError):
            parse_wav(raw, channels=0)
        with self.assertRaises(ValueError):
            parse_wav(raw, max_frames=-1)
        with self.assertRaises(ValueError):
            parse_wav(raw, max_duration_s=0)
        # Non-integral floats, NaN/Inf, bools and strings must be rejected
        # with ValueError rather than silently truncating or leaking
        # OverflowError from int()/float().
        bad_values = (
            48000.9, 2.7, 48000.0, 2.0,
            float('nan'), float('inf'), float('-inf'),
            True, False, '48000', '2', None, [], object(),
        )
        for bad in bad_values:
            with self.subTest(sample_rate=bad):
                with self.assertRaises(ValueError):
                    parse_wav(raw, sample_rate=bad)
            with self.subTest(channels=bad):
                with self.assertRaises(ValueError):
                    parse_wav(raw, channels=bad)
        for bad in bad_values:
            if bad is None:
                continue  # None means "no limit" for optional maxima.
            with self.subTest(max_frames=bad):
                with self.assertRaises(ValueError):
                    parse_wav(raw, max_frames=bad)
        for bad in (float('nan'), float('inf'), float('-inf'),
                    True, False, '48000', '2', [], object()):
            with self.subTest(max_duration_s=bad):
                with self.assertRaises(ValueError):
                    parse_wav(raw, max_duration_s=bad)
        # Empty string / bool limits are rejected before chunk parsing.
        for bad in ('', True, False, float('nan'), float('inf'),
                    float('-inf'), -1.0, -1, [1], object()):
            with self.subTest(max_duration_s=bad):
                with self.assertRaises(ValueError):
                    parse_wav(raw, max_duration_s=bad)
        for bad in (-1, -2, '5', '0', 5.0, float('nan'), float('inf')):
            with self.subTest(max_frames=bad):
                with self.assertRaises(ValueError):
                    parse_wav(raw, max_frames=bad)


class WavStdlibOnlyTests(unittest.TestCase):
    def test_import_does_not_import_numpy(self):
        code = (
            'import sys; '
            f'sys.path.insert(0, {str(_ROOT)!r}); '
            'import ds5.wav_asset; '
            "assert 'numpy' not in sys.modules, 'numpy was imported'"
        )
        proc = subprocess.run(
            [sys.executable, '-c', code], capture_output=True, text=True,
            timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Module itself must not expose an accidental numpy binding.
        self.assertFalse(hasattr(wav_asset, 'np'))


if __name__ == '__main__':
    unittest.main()
