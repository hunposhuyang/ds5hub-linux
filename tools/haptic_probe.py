#!/usr/bin/env python3
"""Offline synthetic haptic probe: generate WAVs and run HapticBus checks.

Generation is deterministic and standard-library only; generated waveforms
are copyright-free 48 kHz stereo PCM16 synthetic sweeps/pulses.  Offline mode
loads a WAV through the strict asset decoder, plays it through
``HapticBus + WaveformPlayer`` into an in-memory fake sink and prints a
deterministic JSON summary after validating non-finite samples, amplitude,
duration and source end.

Usage::

    python tools/haptic_probe.py --generate sweep --out sweep.wav \
        [--start-hz 20 --end-hz 1500 --duration 1.0 --log|--linear]
    python tools/haptic_probe.py --generate pulse --out pulse.wav \
        [--duration 1.0 --freq-hz 120 --pulse-ms 50]
    python tools/haptic_probe.py --offline --wav sweep.wav [--json out.json]

Exit codes are stable: 0 success, 2 invalid arguments/WAV input, 3 offline
validation failure, 4 filesystem I/O failure.
"""
from __future__ import annotations

import argparse
from array import array
import errno
import json
import math
import os
from pathlib import Path
import stat
import struct
import sys

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

SCHEMA_VERSION = 1
RATE = 48000
CHANNELS = 2
BITS = 16
DEFAULT_AMPLITUDE = 0.8
MAX_DURATION_S = 60.0
DEFAULT_SWEEP_START_HZ = 20.0
DEFAULT_SWEEP_END_HZ = 1500.0
DEFAULT_DURATION_S = 1.0
DEFAULT_PULSE_FREQ_HZ = 120.0
DEFAULT_PULSE_MS = 50.0
OFFLINE_BLOCK_FRAMES = 480

# Harden --offline against untrusted WAV inputs.  The file is opened without
# following symlinks, checked to be a regular file and read with a fixed byte
# ceiling; parsing/playback additionally enforce a bounded duration/frame
# count matching the default asset library limits and a hard render ceiling.
MAX_PROBE_WAV_BYTES = 64 * 1024 * 1024
MAX_OFFLINE_DURATION_S = 30.0
MAX_OFFLINE_FRAMES = int(MAX_OFFLINE_DURATION_S * RATE)
MAX_OFFLINE_TAIL_BLOCKS = 64
MAX_OFFLINE_BLOCKS = (
    (MAX_OFFLINE_FRAMES + OFFLINE_BLOCK_FRAMES - 1)
    // OFFLINE_BLOCK_FRAMES + MAX_OFFLINE_TAIL_BLOCKS)
MAX_OFFLINE_OUTPUT_FRAMES = MAX_OFFLINE_BLOCKS * OFFLINE_BLOCK_FRAMES
MAX_READ_CHUNK_BYTES = 65536

_O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_O_CLOEXEC = getattr(os, 'O_CLOEXEC', 0)
_O_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)
_PROBE_OPEN_FLAGS = (
    os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK)

EXIT_OK = 0
EXIT_INVALID_INPUT = 2
EXIT_VALIDATION_FAILED = 3
EXIT_IO_ERROR = 4


class ProbeError(Exception):
    """Stable probe CLI error."""

    def __init__(self, code, message='', exit_code=EXIT_INVALID_INPUT):
        self.code = str(code)
        self.message = message or self.code
        self.exit_code = int(exit_code)
        super().__init__(self.message)


def _finite_positive(value, name, *, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProbeError(
            'invalid_argument', f'{name} must be a finite number')
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ProbeError(
            'invalid_argument', f'{name} must be a finite number') from None
    if not math.isfinite(number):
        raise ProbeError('invalid_argument', f'{name} must be finite')
    if allow_zero:
        if number < 0.0:
            raise ProbeError('invalid_argument', f'{name} must be >= 0')
    elif number <= 0.0:
        raise ProbeError('invalid_argument', f'{name} must be > 0')
    return number


def _duration_frames(duration_s):
    duration_s = _finite_positive(duration_s, 'duration')
    if duration_s > MAX_DURATION_S:
        raise ProbeError(
            'duration_too_long',
            f'duration must be <= {MAX_DURATION_S} seconds')
    frames = int(round(duration_s * RATE))
    if frames <= 0:
        raise ProbeError('invalid_argument', 'duration is shorter than a frame')
    return duration_s, frames


def _raised_cosine_fade(index, frames):
    if frames <= 1:
        return 0.0
    if index <= 0:
        return 0.0
    if index >= frames - 1:
        return 1.0
    return 0.5 - 0.5 * math.cos(math.pi * index / float(frames - 1))


def _sweep_phase(i, frames, duration_s, start_hz, end_hz, log_sweep):
    t = float(i) / float(RATE)
    if start_hz == end_hz:
        return 2.0 * math.pi * start_hz * t
    if log_sweep:
        ratio = end_hz / start_hz
        log_ratio = math.log(ratio)
        # Integral of start * ratio**(t/T) from 0 to t.
        return (
            2.0 * math.pi * start_hz * duration_s / log_ratio
            * (math.exp(log_ratio * t / duration_s) - 1.0))
    # Linear frequency ramp: f(t) = start + (end-start) * t/T.
    return 2.0 * math.pi * (
        start_hz * t
        + 0.5 * (end_hz - start_hz) * t * t / duration_s)


def generate_sweep_samples(*, start_hz=DEFAULT_SWEEP_START_HZ,
                           end_hz=DEFAULT_SWEEP_END_HZ,
                           duration_s=DEFAULT_DURATION_S,
                           log_sweep=True, amplitude=DEFAULT_AMPLITUDE):
    """Return interleaved PCM16 samples and generation metadata."""
    start_hz = _finite_positive(start_hz, 'start_hz')
    end_hz = _finite_positive(end_hz, 'end_hz')
    duration_s, frames = _duration_frames(duration_s)
    amplitude = _finite_positive(amplitude, 'amplitude')
    if amplitude > 1.0:
        raise ProbeError('invalid_argument', 'amplitude must be <= 1.0')
    fade = min(240, frames // 2)
    samples = []
    for i in range(frames):
        phase = _sweep_phase(
            i, frames, duration_s, start_hz, end_hz, bool(log_sweep))
        value = amplitude * math.sin(phase)
        if fade > 0:
            if i < fade:
                value *= _raised_cosine_fade(i, fade)
            elif i >= frames - fade:
                value *= _raised_cosine_fade(frames - 1 - i, fade)
        sample = int(round(max(-1.0, min(1.0, value)) * 32767.0))
        samples.append(sample)
        samples.append(sample)
    metadata = {
        'schema': SCHEMA_VERSION,
        'kind': 'sweep',
        'rate': RATE,
        'channels': CHANNELS,
        'bits': BITS,
        'frames': frames,
        'duration_s': round(float(duration_s), 6),
        'start_hz': float(start_hz),
        'end_hz': float(end_hz),
        'sweep': 'log' if log_sweep else 'linear',
        'amplitude': float(amplitude),
    }
    return samples, metadata


def generate_pulse_samples(*, duration_s=DEFAULT_DURATION_S,
                           freq_hz=DEFAULT_PULSE_FREQ_HZ,
                           pulse_ms=DEFAULT_PULSE_MS,
                           amplitude=DEFAULT_AMPLITUDE):
    """Return interleaved PCM16 samples of a Hann-windowed tone burst."""
    duration_s, frames = _duration_frames(duration_s)
    freq_hz = _finite_positive(freq_hz, 'freq_hz')
    pulse_ms = _finite_positive(pulse_ms, 'pulse_ms')
    amplitude = _finite_positive(amplitude, 'amplitude')
    if amplitude > 1.0:
        raise ProbeError('invalid_argument', 'amplitude must be <= 1.0')
    pulse_frames = int(round(pulse_ms * RATE / 1000.0))
    if pulse_frames <= 0:
        pulse_frames = 1
    if pulse_frames > frames:
        pulse_frames = frames
    samples = []
    for i in range(frames):
        if i < pulse_frames:
            if pulse_frames > 1:
                env = 0.5 - 0.5 * math.cos(
                    2.0 * math.pi * i / float(pulse_frames - 1))
            else:
                env = 0.0
            value = (
                amplitude * env
                * math.sin(2.0 * math.pi * freq_hz * i / float(RATE)))
        else:
            value = 0.0
        sample = int(round(max(-1.0, min(1.0, value)) * 32767.0))
        samples.append(sample)
        samples.append(sample)
    metadata = {
        'schema': SCHEMA_VERSION,
        'kind': 'pulse',
        'rate': RATE,
        'channels': CHANNELS,
        'bits': BITS,
        'frames': frames,
        'duration_s': round(float(duration_s), 6),
        'freq_hz': float(freq_hz),
        'pulse_ms': float(pulse_ms),
        'amplitude': float(amplitude),
    }
    return samples, metadata


def write_pcm16_wav(path, samples, *, rate=RATE, channels=CHANNELS):
    """Write interleaved PCM16 samples as a 48 kHz stereo RIFF/WAVE file."""
    pcm = array('h', samples)
    if sys.byteorder != 'little':
        pcm.byteswap()
    data = pcm.tobytes()
    block_align = channels * 2
    byte_rate = rate * block_align
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + len(data), b'WAVE',
        b'fmt ', 16, 1, channels, rate, byte_rate, block_align, BITS,
        b'data', len(data))
    Path(path).write_bytes(header + data)


def generate_probe(kind, out_path, *, start_hz=DEFAULT_SWEEP_START_HZ,
                   end_hz=DEFAULT_SWEEP_END_HZ, duration_s=DEFAULT_DURATION_S,
                   log_sweep=True, freq_hz=DEFAULT_PULSE_FREQ_HZ,
                   pulse_ms=DEFAULT_PULSE_MS,
                   amplitude=DEFAULT_AMPLITUDE):
    """Generate *kind* (``sweep``/``pulse``) WAV at *out_path*."""
    if kind == 'sweep':
        samples, metadata = generate_sweep_samples(
            start_hz=start_hz, end_hz=end_hz, duration_s=duration_s,
            log_sweep=log_sweep, amplitude=amplitude)
    elif kind == 'pulse':
        samples, metadata = generate_pulse_samples(
            duration_s=duration_s, freq_hz=freq_hz, pulse_ms=pulse_ms,
            amplitude=amplitude)
    else:
        raise ProbeError('invalid_argument', f'unknown probe kind {kind!r}')
    try:
        write_pcm16_wav(out_path, samples)
    except OSError as exc:
        raise ProbeError(
            'io_error', f'{out_path}: {exc}', EXIT_IO_ERROR) from None
    metadata = dict(metadata)
    metadata['file'] = str(out_path)
    return metadata


def _round_float(value, digits=6):
    rounded = round(float(value), digits)
    if rounded == 0.0:
        return 0.0
    return rounded


def _read_offline_wav(wav_path):
    """Open/read a WAV without following symlinks and with bounded size."""
    try:
        target = os.fspath(wav_path)
    except TypeError as exc:
        raise ProbeError(
            'invalid_argument', str(exc), EXIT_INVALID_INPUT) from None
    try:
        fd = os.open(target, _PROBE_OPEN_FLAGS)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ProbeError(
                'asset_symlink',
                f'{wav_path}: symlinks are not accepted',
                EXIT_INVALID_INPUT) from None
        raise ProbeError(
            'io_error', f'{wav_path}: {exc}', EXIT_IO_ERROR) from None
    try:
        try:
            st = os.fstat(fd)
        except OSError as exc:
            raise ProbeError(
                'io_error', f'{wav_path}: {exc}', EXIT_IO_ERROR) from None
        if not stat.S_ISREG(st.st_mode):
            raise ProbeError(
                'asset_not_regular',
                f'{wav_path}: not a regular file',
                EXIT_INVALID_INPUT)
        limit = MAX_PROBE_WAV_BYTES
        if st.st_size > limit:
            raise ProbeError(
                'asset_file_too_large',
                f'{wav_path}: size {st.st_size} exceeds limit {limit}',
                EXIT_INVALID_INPUT)
        chunks = []
        total = 0
        while total <= limit:
            try:
                chunk = os.read(
                    fd, min(MAX_READ_CHUNK_BYTES, limit + 1 - total))
            except InterruptedError:
                continue
            except OSError as exc:
                raise ProbeError(
                    'io_error', f'{wav_path}: {exc}',
                    EXIT_IO_ERROR) from None
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > limit:
            raise ProbeError(
                'asset_file_too_large',
                f'{wav_path}: exceeds limit {limit} bytes',
                EXIT_INVALID_INPUT)
        if total != st.st_size:
            raise ProbeError(
                'asset_file_changed',
                f'{wav_path}: changed while reading',
                EXIT_INVALID_INPUT)
        return b''.join(chunks)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def offline_check(wav_path):
    """Play *wav_path* through HapticBus/WaveformPlayer and validate output."""
    # Lazy imports keep generation usable without NumPy.
    import numpy as np
    from ds5 import wav_asset
    from ds5.haptic_assets import AssetError, decode_wav_data
    from ds5.haptic_bus import HapticBus
    from ds5.waveform_player import WaveformPlayer, WaveformRequest

    path = Path(wav_path)
    raw = _read_offline_wav(wav_path)
    try:
        wav_asset.parse_wav(
            raw,
            sample_rate=RATE,
            channels=CHANNELS,
            max_duration_s=MAX_OFFLINE_DURATION_S,
            max_frames=MAX_OFFLINE_FRAMES,
        )
    except wav_asset.WavError as exc:
        raise ProbeError(
            exc.code, exc.message, EXIT_INVALID_INPUT) from None
    try:
        asset = decode_wav_data(
            raw, asset_id=path.name or 'probe', variant='default',
            max_duration_s=MAX_OFFLINE_DURATION_S)
    except AssetError as exc:
        raise ProbeError(exc.code, exc.message, EXIT_INVALID_INPUT) from None
    except Exception as exc:
        raise ProbeError(
            'asset_decode_failed', str(exc), EXIT_INVALID_INPUT) from None

    player = WaveformPlayer(max_voices=8)
    bus = HapticBus(rate=RATE, sources=[player])
    request = WaveformRequest(
        asset_id=asset.asset_id, variant='default', loop=False,
        fade_in_ms=0.0, fade_out_ms=5.0)
    try:
        player.enqueue_start(asset, request)
    except Exception as exc:
        raise ProbeError(
            'waveform_start_failed', str(exc), EXIT_VALIDATION_FAILED) from None

    block = OFFLINE_BLOCK_FRAMES
    bed_l = np.zeros(block, dtype=np.float32)
    bed_r = np.zeros(block, dtype=np.float32)
    position = 0
    blocks = 0
    output_frames = 0
    non_finite = 0
    peak = 0.0
    sum_sq_l = 0.0
    sum_sq_r = 0.0
    source_ended = False
    bus_idle = False
    natural_blocks = (asset.frames + block - 1) // block
    max_blocks = min(
        natural_blocks + MAX_OFFLINE_TAIL_BLOCKS, MAX_OFFLINE_BLOCKS)
    cap_reached = False
    final_status = player.status()
    final_bus = bus.snapshot()
    for _ in range(max_blocks):
        if blocks >= MAX_OFFLINE_BLOCKS:
            cap_reached = True
            raise ProbeError(
                'render_limit_exceeded',
                f'block limit {MAX_OFFLINE_BLOCKS} exceeded',
                EXIT_VALIDATION_FAILED)
        out_l, out_r = bus.render(bed_l, bed_r, position)
        frames_now = int(np.asarray(out_l).shape[0])
        if output_frames + frames_now > MAX_OFFLINE_OUTPUT_FRAMES:
            raise ProbeError(
                'render_limit_exceeded',
                f'output frame limit {MAX_OFFLINE_OUTPUT_FRAMES} exceeded',
                EXIT_VALIDATION_FAILED)
        blocks += 1
        position += block
        left64 = np.asarray(out_l, dtype=np.float64)
        right64 = np.asarray(out_r, dtype=np.float64)
        frames_now = int(left64.shape[0])
        output_frames += frames_now
        finite_l = np.isfinite(left64)
        finite_r = np.isfinite(right64)
        if not finite_l.all():
            non_finite += int(frames_now - finite_l.sum())
            left64 = np.where(finite_l, left64, 0.0)
        if not finite_r.all():
            non_finite += int(frames_now - finite_r.sum())
            right64 = np.where(finite_r, right64, 0.0)
        peak_now = max(
            float(np.max(np.abs(left64))) if frames_now else 0.0,
            float(np.max(np.abs(right64))) if frames_now else 0.0)
        if peak_now > peak:
            peak = peak_now
        sum_sq_l += float(np.sum(left64 * left64))
        sum_sq_r += float(np.sum(right64 * right64))
        final_status = player.status()
        final_bus = bus.snapshot()
        if (final_status['voices'] == 0 and final_status['tails'] == 0
                and final_status['queued'] == 0
                and final_status['started'] > 0):
            source_ended = True
            if (final_bus['m'] == 0.0
                    and final_bus['residual_left'] == 0
                    and not final_bus['prev_active']):
                bus_idle = True
                break
    else:
        cap_reached = max_blocks >= MAX_OFFLINE_BLOCKS

    if not source_ended and cap_reached:
        raise ProbeError(
            'render_limit_exceeded',
            f'waveform source did not finish within {blocks} blocks',
            EXIT_VALIDATION_FAILED)
    if source_ended and not bus_idle and cap_reached:
        raise ProbeError(
            'render_limit_exceeded',
            f'haptic bus did not become idle within {blocks} blocks',
            EXIT_VALIDATION_FAILED)

    if output_frames > 0:
        rms = math.sqrt((sum_sq_l + sum_sq_r) / (2.0 * output_frames))
    else:
        rms = 0.0

    amplitude_ok = bool(
        non_finite == 0 and math.isfinite(peak) and peak <= 1.0 + 1e-6)
    duration_ok = bool(output_frames >= asset.frames and asset.frames > 0)
    bus_errors = int(final_bus.get('errors', 0))
    player_errors = int(final_status.get('errors', 0))

    summary = {
        'schema': SCHEMA_VERSION,
        'mode': 'offline',
        'wav': str(wav_path),
        'asset_id': asset.asset_id,
        'rate': asset.rate,
        'channels': asset.channels,
        'frames': asset.frames,
        'duration_s': _round_float(asset.duration_s),
        'rendered_frames': int(output_frames),
        'blocks': int(blocks),
        'peak': _round_float(peak),
        'rms': _round_float(rms),
        'finite': non_finite == 0,
        'non_finite_samples': int(non_finite),
        'amplitude_ok': amplitude_ok,
        'duration_ok': duration_ok,
        'source_ended': bool(source_ended),
        'bus_idle': bool(bus_idle),
        'bus_errors': bus_errors,
        'player_errors': player_errors,
        'player_status': {
            key: int(final_status[key])
            for key in sorted(final_status)
            if isinstance(final_status[key], int)
        },
    }
    if non_finite:
        raise ProbeError(
            'non_finite_output',
            f'{non_finite} non-finite output samples',
            EXIT_VALIDATION_FAILED)
    if not amplitude_ok:
        raise ProbeError(
            'amplitude_out_of_range',
            f'peak amplitude {peak:.6f} exceeds 1.0',
            EXIT_VALIDATION_FAILED)
    if not duration_ok:
        raise ProbeError(
            'duration_mismatch',
            f'rendered {output_frames} frames for asset {asset.frames}',
            EXIT_VALIDATION_FAILED)
    if not source_ended:
        raise ProbeError(
            'source_not_ended',
            'waveform source did not finish within the render bound',
            EXIT_VALIDATION_FAILED)
    if bus_errors or player_errors:
        raise ProbeError(
            'waveform_errors',
            f'bus_errors={bus_errors} player_errors={player_errors}',
            EXIT_VALIDATION_FAILED)
    return summary


def _error_payload(code, message):
    return {
        'schema': SCHEMA_VERSION,
        'error': str(code),
        'message': str(message),
    }


def _emit_json(payload, json_path=None):
    text = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, indent=2) + '\n'
    if json_path:
        try:
            Path(json_path).write_text(text, encoding='utf-8')
        except OSError as exc:
            raise ProbeError(
                'io_error', f'{json_path}: {exc}', EXIT_IO_ERROR) from None
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _build_parser():
    parser = argparse.ArgumentParser(
        prog='haptic_probe',
        description='Generate synthetic haptic probe WAVs or run offline '
                    'HapticBus verification.')
    parser.add_argument(
        '--generate', choices=('sweep', 'pulse'),
        help='generate a synthetic 48k stereo PCM16 WAV')
    parser.add_argument('--out', metavar='PATH', help='generated WAV output')
    parser.add_argument(
        '--offline', action='store_true',
        help='play a WAV through HapticBus+WaveformPlayer and validate')
    parser.add_argument('--wav', metavar='PATH', help='WAV input for --offline')
    parser.add_argument('--json', metavar='PATH', help='write JSON summary')
    parser.add_argument('--start-hz', type=float, default=DEFAULT_SWEEP_START_HZ)
    parser.add_argument('--end-hz', type=float, default=DEFAULT_SWEEP_END_HZ)
    parser.add_argument('--duration', type=float, default=DEFAULT_DURATION_S)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        '--log', dest='sweep_mode', action='store_const', const='log',
        help='logarithmic sweep (default)')
    mode_group.add_argument(
        '--linear', dest='sweep_mode', action='store_const', const='linear',
        help='linear sweep')
    parser.set_defaults(sweep_mode='log')
    parser.add_argument(
        '--freq-hz', '--frequency-hz', '--freq', dest='freq_hz', type=float,
        default=DEFAULT_PULSE_FREQ_HZ)
    parser.add_argument(
        '--pulse-ms', type=float, default=DEFAULT_PULSE_MS)
    parser.add_argument(
        '--amplitude', type=float, default=DEFAULT_AMPLITUDE)
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.generate and args.offline:
        parser.error('--generate and --offline are mutually exclusive')
    if not args.generate and not args.offline:
        parser.error('one of --generate or --offline is required')

    if args.generate:
        if not args.out:
            parser.error('--generate requires --out PATH')
        try:
            metadata = generate_probe(
                args.generate, args.out,
                start_hz=args.start_hz, end_hz=args.end_hz,
                duration_s=args.duration,
                log_sweep=(args.sweep_mode != 'linear'),
                freq_hz=args.freq_hz, pulse_ms=args.pulse_ms,
                amplitude=args.amplitude)
            _emit_json(metadata, args.json)
        except ProbeError as exc:
            print(json.dumps(
                _error_payload(exc.code, exc.message),
                ensure_ascii=False, sort_keys=True))
            return exc.exit_code
        return EXIT_OK

    if not args.wav:
        parser.error('--offline requires --wav PATH')
    try:
        summary = offline_check(args.wav)
        _emit_json(summary, args.json)
    except ProbeError as exc:
        if exc.code == 'io_error' and args.json:
            # Do not attempt to write an error into a failing output path.
            pass
        print(json.dumps(
            _error_payload(exc.code, exc.message),
            ensure_ascii=False, sort_keys=True))
        return exc.exit_code
    return EXIT_OK


if __name__ == '__main__':
    sys.exit(main())
