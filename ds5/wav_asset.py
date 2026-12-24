"""Strict standard-library-only RIFF/WAVE parsing for haptic assets.

The parser validates the complete RIFF container instead of trusting chunk
sizes or skipping malformed structure:

* exactly one ``fmt `` chunk and one ``data`` chunk;
* chunk payloads and odd-size pad bytes must stay within the declared RIFF
  form and the file itself;
* a file shorter than the RIFF header declares is truncated, and trailing
  bytes after the declared RIFF form are rejected;
* unknown chunks are skipped safely, including their pad byte;
* only 48 kHz stereo (or the explicitly requested rate/channels) PCM16/24/32
  and IEEE float32 are accepted;
* ``WAVE_FORMAT_EXTENSIBLE`` validates its sub-format GUID, valid bits and
  channel mask;
* IEEE float samples containing NaN/Inf or values with ``abs(x) > 1.0`` are
  rejected.

All failures raise :class:`WavError` with a stable ``asset_*`` code.  The
returned :class:`WavAsset` is a pure data object carrying the raw interleaved
little-endian sample bytes in ``pcm_bytes``; this module deliberately does not
import NumPy so it can be reused by tools or tests in minimal environments.
"""
from __future__ import annotations

from array import array
from dataclasses import dataclass
import math
import struct
import sys
from typing import Any

WAVE_FORMAT_PCM = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE

PCM = 'pcm'
FLOAT = 'float'
FORMATS = (PCM, FLOAT)
DEFAULT_SAMPLE_RATE = 48000
DEFAULT_CHANNELS = 2
MAX_DURATION_ERROR = 'asset_too_long'

# KSDATAFORMAT_SUBTYPE_PCM and KSDATAFORMAT_SUBTYPE_IEEE_FLOAT as stored in
# a WAVE_FORMAT_EXTENSIBLE fmt chunk (little-endian GUID bytes).
GUID_PCM = bytes.fromhex('0100000000001000800000aa00389b71')
GUID_IEEE_FLOAT = bytes.fromhex('0300000000001000800000aa00389b71')

_EXTENSIBLE_FMT_SIZE = 40
_FMT_MIN_SIZE = 16
_PCM_BITS = (16, 24, 32)


class WavError(Exception):
    """WAV parsing error carrying a stable ``asset_*`` error code."""

    def __init__(self, code, message=''):
        self.code = str(code)
        self.message = message or self.code
        self.msg = self.message
        super().__init__(self.message)


@dataclass(frozen=True)
class WavAsset:
    """Validated WAVE container metadata and raw sample payload.

    ``pcm_bytes`` holds the exact interleaved little-endian bytes from the
    ``data`` chunk (pad byte excluded).  Bytes are decoded into normalized
    float32 samples lazily by callers such as :mod:`ds5.haptic_assets`; this
    object and :func:`parse_wav` never import NumPy.
    """

    rate: int
    channels: int
    frames: int
    format: str                 # 'pcm' or 'float'
    bits: int                   # container bits per sample: 16/24/32
    valid_bits: int
    pcm_bytes: bytes
    format_tag: int = WAVE_FORMAT_PCM   # base format tag: 1 or 3
    block_align: int = 0
    byte_rate: int = 0
    data_bytes: int = 0
    extensible: bool = False
    channel_mask: int = 0

    @property
    def duration_s(self):
        if self.rate <= 0:
            return 0.0
        return float(self.frames) / float(self.rate)

    @property
    def container_bytes(self):
        return self.bits // 8

    @property
    def sample_format(self):
        if self.format == FLOAT:
            return 'float32'
        return f'pcm{self.bits}'

    @property
    def audio_format(self):
        """Alias for the base WAVE format tag (1 PCM, 3 IEEE float)."""
        return self.format_tag

    def __repr__(self):
        return (
            f'WavAsset(rate={self.rate!r}, channels={self.channels!r}, '
            f'frames={self.frames!r}, format={self.format!r}, '
            f'bits={self.bits!r}, valid_bits={self.valid_bits!r}, '
            f'format_tag={self.format_tag!r}, extensible={self.extensible!r})')


# Historical/ergonomic aliases for callers that prefer other names.
WavData = WavAsset
WavInfo = WavAsset


def _invalid(message):
    raise WavError('asset_invalid_wav', message)


def _unsupported(message):
    raise WavError('asset_unsupported_format', message)


def _check_positive_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'{name} must be a positive integer')
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f'{name} must be a positive integer') from None
    if number <= 0:
        raise ValueError(f'{name} must be a positive integer')
    return number


def _check_non_negative_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'{name} must be a non-negative integer')
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f'{name} must be a non-negative integer') from None
    if number < 0:
        raise ValueError(f'{name} must be a non-negative integer')
    return number


def _check_optional_limit(value, name):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{name} must be positive')
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f'{name} must be positive') from None
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError(f'{name} must be positive')
    return number


def _valid_channel_mask(mask, channels):
    # Stereo haptic assets require front-left/front-right (0x3).  Mono files
    # used by the fitting tool accept the common front-left/front-centre
    # layouts; other channel counts require a mask whose bit count matches.
    if channels == 2:
        return mask == 0x3
    if channels == 1:
        return mask in (0x1, 0x4)
    return mask != 0 and int(mask).bit_count() == channels


def _parse_fmt(payload, sample_rate, channels):
    length = len(payload)
    if length < _FMT_MIN_SIZE:
        _invalid('fmt chunk is shorter than 16 bytes')
    (format_tag, fmt_channels, rate, byte_rate,
     block_align, bits) = struct.unpack_from('<HHIIHH', payload, 0)

    if fmt_channels <= 0 or fmt_channels != channels:
        raise WavError(
            'asset_channel_count',
            f'expected {channels} channel(s), got {fmt_channels}')
    if rate != sample_rate:
        raise WavError(
            'asset_sample_rate_mismatch',
            f'expected {sample_rate} Hz, got {rate} Hz')

    extensible = False
    channel_mask = 0
    if format_tag == WAVE_FORMAT_EXTENSIBLE:
        if length != _EXTENSIBLE_FMT_SIZE:
            _invalid(
                'WAVE_FORMAT_EXTENSIBLE fmt chunk must be exactly 40 bytes')
        cb_size, valid_bits, channel_mask = struct.unpack_from(
            '<HHI', payload, 16)
        if cb_size != 22:
            _invalid('WAVE_FORMAT_EXTENSIBLE cbSize must be 22')
        subformat = payload[24:40]
        if subformat == GUID_PCM:
            base_tag = WAVE_FORMAT_PCM
        elif subformat == GUID_IEEE_FLOAT:
            base_tag = WAVE_FORMAT_IEEE_FLOAT
        else:
            _unsupported('unsupported WAVE_FORMAT_EXTENSIBLE sub-format GUID')
        if valid_bits != bits:
            _unsupported(
                f'EXTENSIBLE valid bits ({valid_bits}) must match container '
                f'bits ({bits})')
        if not _valid_channel_mask(channel_mask, fmt_channels):
            _unsupported(
                f'invalid EXTENSIBLE channel mask 0x{channel_mask:x} for '
                f'{fmt_channels} channel(s)')
        extensible = True
    else:
        if length not in (16, 18):
            _invalid('fmt chunk must be 16 or 18 bytes for PCM/IEEE float')
        if length == 18:
            cb_size = struct.unpack_from('<H', payload, 16)[0]
            if cb_size != 0:
                _invalid('unexpected fmt chunk extension bytes')
        valid_bits = bits
        if format_tag == WAVE_FORMAT_PCM:
            base_tag = WAVE_FORMAT_PCM
        elif format_tag == WAVE_FORMAT_IEEE_FLOAT:
            base_tag = WAVE_FORMAT_IEEE_FLOAT
        else:
            _unsupported(f'unsupported WAVE format tag 0x{format_tag:04x}')

    if base_tag == WAVE_FORMAT_PCM:
        if bits not in _PCM_BITS:
            _unsupported('only PCM16/24/32 is supported')
        if valid_bits != bits:
            _unsupported('PCM valid bits must match container bits')
        format_name = PCM
    else:
        if bits != 32:
            _unsupported('only IEEE float32 is supported')
        if valid_bits != 32:
            _unsupported('IEEE float valid bits must be 32')
        format_name = FLOAT

    expected_block_align = fmt_channels * (bits // 8)
    if block_align != expected_block_align:
        _invalid(
            f'block_align {block_align} does not match '
            f'{fmt_channels}ch x {bits}bit ({expected_block_align})')
    expected_byte_rate = rate * block_align
    if byte_rate != expected_byte_rate:
        _invalid(
            f'byte_rate {byte_rate} does not match rate x block_align '
            f'({expected_byte_rate})')

    return {
        'format': format_name,
        'format_tag': base_tag,
        'bits': bits,
        'valid_bits': valid_bits,
        'block_align': block_align,
        'byte_rate': byte_rate,
        'extensible': extensible,
        'channel_mask': channel_mask,
    }


def _validate_float_samples(data):
    """Reject IEEE float32 NaN/Inf and magnitudes above 1.0."""
    if array('f').itemsize == 4:
        values = array('f')
        values.frombytes(data)
        if sys.byteorder != 'little':
            values.byteswap()
        iterator = values
    else:  # pragma: no cover - exotic platforms with non-32-bit C float
        iterator = (item[0] for item in struct.iter_unpack('<f', data))
    for value in iterator:
        if not math.isfinite(value):
            raise WavError(
                'asset_float_non_finite',
                'IEEE float32 sample is NaN or infinite')
        if abs(value) > 1.0:
            raise WavError(
                'asset_float_out_of_range',
                f'IEEE float32 sample {value!r} is outside [-1.0, 1.0]')


def parse_wav(data, *, sample_rate=DEFAULT_SAMPLE_RATE,
              channels=DEFAULT_CHANNELS, max_duration_s=None,
              max_frames=None):
    """Strictly parse and validate a RIFF/WAVE byte buffer.

    Parameters
    ----------
    data:
        Complete file bytes (``bytes``/``bytearray``/``memoryview``).
    sample_rate, channels:
        Required format, defaulting to 48 kHz stereo.  The fitting tool can
        pass ``channels=1`` to reuse this strict parser for mono captures.
    max_duration_s, max_frames:
        Optional duration/frame ceiling checked after parsing the ``data``
        chunk size; exceeding them raises :class:`WavError` with code
        ``asset_too_long``.
    """
    sample_rate = _check_positive_int(sample_rate, 'sample_rate')
    channels = _check_positive_int(channels, 'channels')
    max_duration_s = _check_optional_limit(max_duration_s, 'max_duration_s')
    if max_frames is not None:
        max_frames = _check_non_negative_int(max_frames, 'max_frames')

    if isinstance(data, bytes):
        raw = data
    elif isinstance(data, (bytearray, memoryview)):
        raw = bytes(data)
    else:
        raise WavError(
            'asset_invalid_wav', 'WAV data must be a bytes-like object')

    total = len(raw)
    if total < 12:
        raise WavError('asset_truncated', 'RIFF header is truncated')
    if raw[0:4] != b'RIFF':
        _invalid("missing 'RIFF' signature")
    if raw[8:12] != b'WAVE':
        _invalid("missing 'WAVE' form type")
    riff_size = struct.unpack_from('<I', raw, 4)[0]
    declared_end = riff_size + 8
    if declared_end > total:
        raise WavError(
            'asset_truncated',
            f'RIFF declares {declared_end} bytes but file has {total}')
    if declared_end < total:
        _invalid(
            f'trailing data after RIFF form ({total - declared_end} bytes)')
    if riff_size < 4:
        _invalid('RIFF size is smaller than the WAVE form type')

    fmt_payload = None
    pcm_bytes = None
    offset = 12
    while offset < declared_end:
        if declared_end - offset < 8:
            _invalid('truncated chunk header inside RIFF form')
        chunk_id = raw[offset:offset + 4]
        chunk_size = struct.unpack_from('<I', raw, offset + 4)[0]
        offset += 8
        if chunk_size > declared_end - offset:
            _invalid(
                f'chunk {chunk_id!r} data exceeds the declared RIFF boundary')
        payload = raw[offset:offset + chunk_size]
        offset += chunk_size
        if chunk_size & 1:
            if offset >= declared_end:
                _invalid(f'chunk {chunk_id!r} is missing its odd-size pad byte')
            if raw[offset] != 0:
                _invalid(f'chunk {chunk_id!r} has a non-zero pad byte')
            offset += 1
        if chunk_id == b'fmt ':
            if fmt_payload is not None:
                _invalid('duplicate fmt chunk')
            fmt_payload = payload
        elif chunk_id == b'data':
            if pcm_bytes is not None:
                _invalid('duplicate data chunk')
            pcm_bytes = payload
        # Unknown chunks are skipped safely (payload and pad already bounded).
    if offset != declared_end:
        _invalid('chunk layout overruns the declared RIFF boundary')
    if fmt_payload is None:
        _invalid('missing fmt chunk')
    if pcm_bytes is None:
        _invalid('missing data chunk')

    fmt = _parse_fmt(fmt_payload, sample_rate, channels)
    data_len = len(pcm_bytes)
    block_align = fmt['block_align']
    if data_len % block_align != 0:
        _invalid(
            f'data chunk size {data_len} is not a multiple of block_align '
            f'{block_align}')
    frames = data_len // block_align
    if max_frames is not None and frames > max_frames:
        raise WavError(
            MAX_DURATION_ERROR,
            f'{frames} frames exceeds max_frames {max_frames}')
    if max_duration_s is not None:
        if frames > max_duration_s * sample_rate:
            raise WavError(
                MAX_DURATION_ERROR,
                f'duration {frames / sample_rate:.6f}s exceeds '
                f'{max_duration_s}s')

    if fmt['format'] == FLOAT:
        _validate_float_samples(pcm_bytes)

    return WavAsset(
        rate=sample_rate,
        channels=channels,
        frames=frames,
        format=fmt['format'],
        bits=fmt['bits'],
        valid_bits=fmt['valid_bits'],
        pcm_bytes=pcm_bytes,
        format_tag=fmt['format_tag'],
        block_align=block_align,
        byte_rate=fmt['byte_rate'],
        data_bytes=data_len,
        extensible=fmt['extensible'],
        channel_mask=fmt['channel_mask'],
    )


def decode_samples(asset):
    """Decode ``asset.pcm_bytes`` into normalized interleaved floats.

    This helper is intended for tests/tools and deliberately uses only the
    standard library; the library playback path decodes vectorized with
    NumPy inside :mod:`ds5.haptic_assets`.
    """
    if not isinstance(asset, WavAsset):
        raise TypeError('asset must be a WavAsset')
    data = asset.pcm_bytes
    out = []
    if asset.format == FLOAT:
        for (value,) in struct.iter_unpack('<f', data):
            out.append(float(value))
        return out
    if asset.bits == 16:
        for (value,) in struct.iter_unpack('<h', data):
            out.append(value / 32768.0)
        return out
    if asset.bits == 24:
        for index in range(0, len(data), 3):
            value = (data[index]
                     | (data[index + 1] << 8)
                     | (data[index + 2] << 16))
            if value & 0x800000:
                value -= 0x1000000
            out.append(value / 8388608.0)
        return out
    if asset.bits == 32:
        for (value,) in struct.iter_unpack('<i', data):
            out.append(value / 2147483648.0)
        return out
    raise WavError('asset_unsupported_format', 'unsupported PCM bit depth')


# Common aliases used by callers/tests.
decode_wav_samples = decode_samples
parse_wav_bytes = parse_wav
WavErrorCode = WavError


__all__ = [
    'DEFAULT_CHANNELS', 'DEFAULT_SAMPLE_RATE', 'FLOAT', 'FORMATS',
    'GUID_IEEE_FLOAT', 'GUID_PCM', 'PCM', 'WAVE_FORMAT_EXTENSIBLE',
    'WAVE_FORMAT_IEEE_FLOAT', 'WAVE_FORMAT_PCM', 'WavAsset', 'WavData',
    'WavError', 'WavInfo', 'decode_samples', 'decode_wav_samples',
    'parse_wav', 'parse_wav_bytes',
]
