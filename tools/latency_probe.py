#!/usr/bin/env python3
"""Offline latency probe: generate marker WAV/JSON and analyze recordings.

The tool is standard-library only and is intended for offline/synthetic tests
and for future hardware loopback recordings.  Real USB/BT hardware recording
and end-to-end latency acceptance remain hardware-pending.

Usage::

    python tools/latency_probe.py --generate out.wav --markers markers.json
    python tools/latency_probe.py --analyze recorded.wav markers.json
    python tools/latency_probe.py --analyze recorded.wav --markers markers.json

Generated WAV is 48 kHz stereo PCM16 with fixed, deterministic marker bursts
and silence between them (no copyrighted material).  Markers JSON schema::

    {"schema": 1, "rate": 48000, "channels": 2,
     "markers": [{"id": 0, "sample": ...}, ...], "duration_s": ...}

Analysis accepts PCM16/24/32 WAV files and prints JSON::

    {"schema": 1, "delays_ms": [...], "p50_ms": ..., "p95_ms": ...,
     "max_ms": ..., "markers_detected": ...}

Validation errors are reported as JSON with ``error``/``errors`` and a
non-zero exit code.  Error codes: ``invalid_wav``, ``sample_rate_mismatch``,
``channel_mismatch``, ``markers_invalid``, ``marker_missing``, ``clipped``,
``empty_recording``.
"""
from __future__ import annotations

import argparse
from array import array
import json
import math
import struct
import sys

RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2
BITS = 16
DURATION_S = 6.0
DEFAULT_SEED = 0x5D5EED
MARKER_SAMPLES = (
    int(0.5 * RATE),
    int(1.5 * RATE),
    int(2.5 * RATE),
    int(3.5 * RATE),
    int(4.5 * RATE),
)
MARKER_HALF_WIDTH = 240          # 5 ms half-width triangle pulse (10 ms total)
MARKER_AMPLITUDE = 16384         # 0.5 FS in PCM16; avoids clipping
ERROR_CODES = (
    'invalid_wav',
    'sample_rate_mismatch',
    'channel_mismatch',
    'markers_invalid',
    'marker_missing',
    'clipped',
    'empty_recording',
)


class ProbeError(Exception):
    """Validation/analysis error carrying a stable error code."""

    def __init__(self, code, message=None, base=None):
        self.code = code
        self.base = base
        super().__init__(message or code)


def percentile(values, q):
    """Linear-interpolated percentile over sorted/unsorted numeric values."""
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * float(q)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _marker_burst():
    """Return the deterministic bipolar triangular marker burst.

    The maximum absolute sample is exactly at offset 0 (unique peak), so the
    markers JSON sample is both the nominal burst center and the detection
    reference.  Keeping the burst symmetric and clean makes synthetic-delay
    analysis (integer sample shifts) exact.
    """
    half = MARKER_HALF_WIDTH
    burst = []
    for offset in range(-half, half + 1):
        envelope = 1.0 - (abs(offset) / float(half))
        value = int(round(MARKER_AMPLITUDE * envelope))
        # Alternating sign makes this a short click/burst rather than DC.
        if offset != 0 and (offset % 2):
            value = -value
        burst.append(value)
    return burst


def generate_probe_data(duration_s=DURATION_S, seed=DEFAULT_SEED):
    """Build deterministic interleaved PCM16 samples and marker metadata."""
    if isinstance(duration_s, bool):
        raise ValueError('duration_s must be positive')
    try:
        duration_s = float(duration_s)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('duration_s must be positive') from None
    if not math.isfinite(duration_s) or duration_s <= 0.0:
        raise ValueError('duration_s must be positive')
    total_frames = int(round(duration_s * RATE))
    if total_frames <= 0:
        raise ValueError('duration_s must cover at least one frame')

    # Fixed seed constant is part of the deterministic generator contract.
    _ = int(seed)

    samples = [0] * (total_frames * CHANNELS)
    markers = []
    for ident, marker_sample in enumerate(MARKER_SAMPLES):
        if marker_sample >= total_frames:
            break
        burst = _marker_burst()
        start = marker_sample - MARKER_HALF_WIDTH
        for offset, value in enumerate(burst):
            frame = start + offset
            if 0 <= frame < total_frames:
                base = frame * CHANNELS
                samples[base] = value
                samples[base + 1] = value
        markers.append({'id': ident, 'sample': int(marker_sample)})
    metadata = {
        'schema': 1,
        'rate': RATE,
        'channels': CHANNELS,
        'markers': markers,
        'duration_s': duration_s,
    }
    return samples, metadata


def _write_wav_pcm16(path, samples, rate=RATE, channels=CHANNELS):
    """Write interleaved integer samples as a 16-bit PCM RIFF/WAVE file."""
    pcm = array('h', samples)
    if sys.byteorder != 'little':
        pcm.byteswap()
    data = pcm.tobytes()
    block_align = channels * 2
    byte_rate = rate * block_align
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + len(data), b'WAVE',
        b'fmt ', 16, 1, channels, rate, byte_rate, block_align, 16,
        b'data', len(data))
    with open(path, 'wb') as handle:
        handle.write(header)
        handle.write(data)


def generate_wav(out_wav, markers_json, *, duration_s=DURATION_S,
                 seed=DEFAULT_SEED):
    """Generate ``out_wav`` and ``markers_json``; return marker metadata."""
    samples, metadata = generate_probe_data(
        duration_s=duration_s, seed=seed)
    _write_wav_pcm16(out_wav, samples)
    with open(markers_json, 'w', encoding='utf-8') as handle:
        json.dump(metadata, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    return metadata


def _parse_fmt(chunk):
    if len(chunk) < 16:
        raise ProbeError('invalid_wav', 'fmt chunk too short')
    (audio_format, channels, sample_rate, byte_rate,
     block_align, bits) = struct.unpack_from('<HHIIHH', chunk, 0)
    if audio_format != 1:
        raise ProbeError('invalid_wav', 'only PCM WAV is supported')
    if bits not in (16, 24, 32):
        raise ProbeError('invalid_wav', 'only PCM16/24/32 is supported')
    if channels <= 0 or sample_rate <= 0:
        raise ProbeError('invalid_wav', 'invalid fmt fields')
    bytes_per_sample = bits // 8
    if block_align != channels * bytes_per_sample:
        raise ProbeError('invalid_wav', 'invalid block_align')
    if byte_rate != sample_rate * block_align:
        raise ProbeError('invalid_wav', 'invalid byte_rate')
    return {
        'format': audio_format,
        'channels': channels,
        'rate': sample_rate,
        'block_align': block_align,
        'bits': bits,
        'bytes_per_sample': bytes_per_sample,
    }


def _decode_pcm(data, bits):
    """Decode PCM16/24/32 little-endian bytes into an array of signed ints."""
    if bits == 16:
        if len(data) % 2:
            raise ProbeError('invalid_wav', 'odd PCM16 data length')
        out = array('h')
        out.frombytes(data)
        if sys.byteorder != 'little':
            out.byteswap()
        return out
    if bits == 32:
        if len(data) % 4:
            raise ProbeError('invalid_wav', 'odd PCM32 data length')
        out = array('i')
        if out.itemsize != 4:
            # Fallback for exotic platforms where 'i' is not 32-bit.
            return [int.from_bytes(data[i:i + 4], 'little', signed=True)
                    for i in range(0, len(data), 4)]
        out.frombytes(data)
        if sys.byteorder != 'little':
            out.byteswap()
        return out
    if bits == 24:
        if len(data) % 3:
            raise ProbeError('invalid_wav', 'odd PCM24 data length')
        out = array('i')
        for offset in range(0, len(data), 3):
            value = (data[offset] | (data[offset + 1] << 8)
                     | (data[offset + 2] << 16))
            if value & 0x800000:
                value -= 0x1000000
            out.append(value)
        return out
    raise ProbeError('invalid_wav', 'unsupported PCM width')


def read_wav(path):
    """Read and validate a 48 kHz stereo PCM16/24/32 WAV file.

    Returns a dict with rate/channels/bits/frames/samples (interleaved signed
    integers).  Raises :class:`ProbeError` with a stable error code.
    """
    try:
        with open(path, 'rb') as handle:
            blob = handle.read()
    except OSError as exc:
        raise ProbeError('invalid_wav', f'cannot read WAV: {exc}') from None
    if len(blob) < 12 or blob[0:4] != b'RIFF' or blob[8:12] != b'WAVE':
        raise ProbeError('invalid_wav', 'missing RIFF/WAVE header')
    try:
        riff_size = struct.unpack_from('<I', blob, 4)[0]
    except struct.error:
        raise ProbeError('invalid_wav', 'truncated RIFF header') from None
    if riff_size < 4 or riff_size + 8 > len(blob):
        raise ProbeError('invalid_wav', 'truncated RIFF payload')

    fmt = None
    data = None
    offset = 12
    end = len(blob)
    while offset + 8 <= end:
        chunk_id = blob[offset:offset + 4]
        try:
            chunk_size = struct.unpack_from('<I', blob, offset + 4)[0]
        except struct.error:
            raise ProbeError('invalid_wav', 'truncated chunk header') from None
        payload_start = offset + 8
        payload_end = payload_start + chunk_size
        if payload_end > end:
            raise ProbeError('invalid_wav', 'truncated chunk payload')
        payload = blob[payload_start:payload_end]
        if chunk_id == b'fmt ':
            if fmt is not None:
                raise ProbeError('invalid_wav', 'duplicate fmt chunk')
            fmt = _parse_fmt(payload)
        elif chunk_id == b'data':
            if data is not None:
                raise ProbeError('invalid_wav', 'duplicate data chunk')
            data = payload
        offset = payload_end + (chunk_size & 1)
    if fmt is None or data is None:
        raise ProbeError('invalid_wav', 'missing fmt or data chunk')

    if fmt['rate'] != RATE:
        raise ProbeError(
            'sample_rate_mismatch',
            f"expected {RATE} Hz, got {fmt['rate']} Hz")
    if fmt['channels'] != CHANNELS:
        raise ProbeError(
            'channel_mismatch',
            f"expected {CHANNELS} channels, got {fmt['channels']}")

    frame_size = fmt['block_align']
    if len(data) % frame_size != 0:
        raise ProbeError('invalid_wav', 'data length not frame aligned')
    frames = len(data) // frame_size
    samples = _decode_pcm(data, fmt['bits'])
    if len(samples) != frames * CHANNELS:
        raise ProbeError('invalid_wav', 'decoded sample count mismatch')
    return {
        'rate': fmt['rate'],
        'channels': fmt['channels'],
        'bits': fmt['bits'],
        'frames': frames,
        'samples': samples,
    }


def _finite_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def load_markers(path):
    """Load and validate markers JSON; returns normalized metadata."""
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            raw = json.load(handle)
    except (OSError, ValueError, TypeError) as exc:
        raise ProbeError('markers_invalid', f'cannot read markers: {exc}') \
            from None
    if not isinstance(raw, dict):
        raise ProbeError('markers_invalid', 'markers root must be an object')
    schema = raw.get('schema')
    if isinstance(schema, bool) or schema != 1:
        raise ProbeError('markers_invalid', 'markers schema must be 1')
    rate = raw.get('rate')
    if isinstance(rate, bool) or rate != RATE:
        raise ProbeError('markers_invalid', 'markers rate must be 48000')
    channels = raw.get('channels')
    if isinstance(channels, bool) or channels != CHANNELS:
        raise ProbeError('markers_invalid', 'markers channels must be 2')
    if 'duration_s' in raw:
        duration_raw = raw.get('duration_s')
        if isinstance(duration_raw, bool) or not isinstance(
                duration_raw, (int, float)):
            raise ProbeError('markers_invalid', 'invalid duration_s')
        duration = _finite_number(duration_raw)
        if duration is None or duration <= 0.0:
            raise ProbeError('markers_invalid', 'invalid duration_s')
    markers_raw = raw.get('markers')
    if not isinstance(markers_raw, list) or not markers_raw:
        raise ProbeError('markers_invalid', 'markers must be a non-empty list')

    markers = []
    seen_ids = set()
    seen_samples = set()
    for index, item in enumerate(markers_raw):
        if not isinstance(item, dict):
            raise ProbeError('markers_invalid', 'marker entry must be object')
        ident = item.get('id')
        if isinstance(ident, bool) or not isinstance(ident, int):
            raise ProbeError('markers_invalid', 'marker id must be int')
        if ident in seen_ids:
            raise ProbeError('markers_invalid', 'duplicate marker id')
        sample = item.get('sample')
        if isinstance(sample, bool) or not isinstance(sample, (int, float)):
            raise ProbeError(
                'markers_invalid', 'marker sample must be non-negative int')
        sample_num = _finite_number(sample)
        if sample_num is None or sample_num != int(sample_num) \
                or sample_num < 0:
            raise ProbeError('markers_invalid', 'marker sample must be >= 0')
        sample = int(sample_num)
        if sample in seen_samples:
            raise ProbeError('markers_invalid', 'duplicate marker sample')
        seen_ids.add(ident)
        seen_samples.add(sample)
        markers.append({'id': ident, 'sample': sample, 'order': index})
    if len(markers) > 1:
        # JSON order is not required, detection uses sample order.
        markers_sorted = sorted(markers, key=lambda m: m['sample'])
    else:
        markers_sorted = list(markers)
    return {
        'markers': markers_sorted,
        'duration_s': _finite_number(raw.get('duration_s')),
    }


def _result_payload(delays_ms=None, detected=0):
    delays = list(delays_ms or [])
    if delays:
        ordered = sorted(delays)
        p50 = percentile(ordered, 0.50)
        p95 = percentile(ordered, 0.95)
        maximum = ordered[-1]
    else:
        p50 = p95 = maximum = None
    return {
        'schema': 1,
        'delays_ms': delays,
        'p50_ms': p50,
        'p95_ms': p95,
        'max_ms': maximum,
        'markers_detected': int(detected),
    }


def analyze_probe_data(wav, markers_meta):
    """Analyze parsed WAV/markers and return result or raise ProbeError."""
    frames = wav['frames']
    samples = wav['samples']
    if frames <= 0:
        raise ProbeError('empty_recording', 'WAV has no frames')

    bits = wav['bits']
    full_scale = 1 << (bits - 1)
    min_value = -full_scale
    max_value = full_scale - 1
    peak = 0
    clipped = False
    for value in samples:
        if value == 0:
            continue
        if value >= max_value or value <= min_value:
            clipped = True
        mag = -value if value < 0 else value
        if mag > peak:
            peak = mag
    if clipped:
        raise ProbeError('clipped', 'recording contains clipped samples')
    if peak == 0:
        raise ProbeError('empty_recording', 'recording is silent')

    threshold = max(1, int(peak * 0.05))
    marker_list = markers_meta['markers']
    delays_by_order = {}
    detected = 0
    missing = None
    for position, marker in enumerate(marker_list):
        start = marker['sample']
        if position + 1 < len(marker_list):
            end = marker_list[position + 1]['sample']
        else:
            end = frames
        if start >= frames or end <= start:
            missing = marker
            break
        stop = min(end, frames)
        best_value = -1
        best_frame = None
        for frame in range(start, stop):
            base = frame * CHANNELS
            left = samples[base]
            right = samples[base + 1] if base + 1 < len(samples) else 0
            mag = left if left >= 0 else -left
            mag_r = right if right >= 0 else -right
            if mag_r > mag:
                mag = mag_r
            if mag > best_value:
                best_value = mag
                best_frame = frame
        if best_frame is None or best_value < threshold:
            missing = marker
            break
        detected += 1
        delay_ms = (best_frame - marker['sample']) / float(RATE) * 1000.0
        delays_by_order[marker['order']] = round(delay_ms, 6)
    if missing is not None:
        payload = _result_payload(
            [delays_by_order[key] for key in sorted(delays_by_order)],
            detected)
        raise ProbeError(
            'marker_missing', f"marker {missing['id']} missing",
            base=payload) from None

    delays = [delays_by_order[key] for key in sorted(delays_by_order)]
    return _result_payload(delays, detected)


def analyze_wav(recorded_wav, markers_json):
    """Analyze ``recorded_wav`` against ``markers_json``; return result dict."""
    wav = read_wav(recorded_wav)
    markers_meta = load_markers(markers_json)
    return analyze_probe_data(wav, markers_meta)


def _error_payload(code, base=None, message=None):
    payload = {
        'schema': 1,
        'error': code,
        'errors': [code],
    }
    if base is not None:
        payload.update(base)
    else:
        payload.update(_result_payload([], 0))
    if message:
        payload['message'] = message
    return payload


def _build_parser():
    parser = argparse.ArgumentParser(
        prog='latency_probe',
        description='Generate marker WAV/JSON and analyze latency recordings.')
    parser.add_argument('--generate', metavar='OUT_WAV',
                        help='generate synthetic marker WAV')
    parser.add_argument('--analyze', metavar='RECORDED_WAV',
                        help='analyze a recorded WAV against markers JSON')
    parser.add_argument('--markers', metavar='MARKERS_JSON',
                        help='markers JSON path (output for --generate, input '
                             'for --analyze)')
    parser.add_argument('paths', nargs='*', metavar='PATH',
                        help='positional markers path for --analyze')
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.generate and args.analyze:
        parser.error('--generate and --analyze are mutually exclusive')
    if not args.generate and not args.analyze:
        parser.error('one of --generate or --analyze is required')

    if args.generate:
        markers_path = args.markers
        if markers_path is None and args.paths:
            if len(args.paths) != 1:
                parser.error('unexpected extra arguments')
            markers_path = args.paths[0]
        if not markers_path:
            parser.error('--generate requires --markers <out.json>')
        try:
            metadata = generate_wav(args.generate, markers_path)
        except (OSError, ValueError) as exc:
            print(json.dumps({'schema': 1, 'error': 'invalid_wav',
                              'message': str(exc)}))
            return 2
        print(json.dumps(metadata, ensure_ascii=False))
        return 0

    markers_path = args.markers
    if markers_path is None:
        if len(args.paths) != 1:
            parser.error('--analyze requires <recorded.wav> <markers.json>')
        markers_path = args.paths[0]
    elif args.paths:
        # Accept --analyze rec.wav markers.json --markers markers.json too.
        if len(args.paths) != 1:
            parser.error('unexpected extra arguments')
        if args.paths[0] != markers_path and markers_path is None:
            markers_path = args.paths[0]
    try:
        result = analyze_wav(args.analyze, markers_path)
    except ProbeError as exc:
        base = getattr(exc, 'base', None)
        print(json.dumps(_error_payload(exc.code, base)))
        return 2
    except (OSError, ValueError, TypeError) as exc:
        print(json.dumps(_error_payload('invalid_wav', message=str(exc))))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


# Short aliases for importers/tests.
generate = generate_wav
analyze = analyze_wav
generate_probe = generate_wav
analyze_probe = analyze_wav


if __name__ == '__main__':
    sys.exit(main())
