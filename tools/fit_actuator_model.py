#!/usr/bin/env python3
"""Offline 48 kHz actuator response fitting tool (ADR-0018 / P1-06).

This tool is hardware-pending by design: it fits a schema-1 actuator profile
from either a built-in synthetic controlled object or an external 48 kHz mono
WAV recording.  It never talks to a controller and never generates a
"hardware" profile; provenance is always ``synthetic`` or ``external_wav``.

Only the 48 kHz host domain is supported.  ``--domain`` values other than
48000 and input WAVs at 3 kHz (or any non-48 kHz rate) are rejected explicitly;
there is no implicit 3 kHz -> 48 kHz conversion.

Measurement safety model
------------------------
* Sweep band: USB 20-1500 Hz, BT / bt_bridge_virtual_usb 20-1000 Hz.
* Sweep duration 1-3 s, raised-cosine ramps 20-50 ms, mono, DC = 0.
* Hard planning caps: peak <= 0.12 FS, total active time <= 5 s,
  cooldown >= 30 s.
* Safety stop: non-finite samples, clipping, peak > 0.15 FS, disconnect or any
  exception immediately aborts and resets the measurement guard.
* Compensation is always forced bypassed during measurement; this tool never
  imports or applies an actuator compensator.

Fitting uses coherence weights (for external recordings), ridge
regularization and a constrained stable biquad cascade (<=4 sections USB,
<=2 sections BT, Q <= 2 for BT), followed by full schema validation.  If the
fitted profile cannot satisfy the constraints, no output is written.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import os
import re
import secrets
import stat
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import actuator_profiles as ap  # noqa: E402
from ds5 import wav_asset as wav_asset_mod  # noqa: E402

SAMPLE_RATE = 48000
SUPPORTED_DOMAINS = (48000,)
DOMAIN_ONLY = 48000

SWEEP_MIN_HZ = 20.0
SWEEP_MAX_HZ_USB = 1500.0
SWEEP_MAX_HZ_BT = 1000.0

SWEEP_DURATION_RANGE = (1.0, 3.0)
RAMP_MS_RANGE = (20.0, 50.0)
DEFAULT_DURATION_S = 1.5
DEFAULT_RAMP_MS = 30.0
DEFAULT_AMPLITUDE_FS = 0.10

SAFE_PEAK_FS = 0.12
ABORT_PEAK_FS = 0.15
MAX_TOTAL_ACTIVE_S = 5.0
MIN_COOLDOWN_S = 30.0
CLIP_LEVEL_FS = 0.999
# Descriptive aliases used by callers/tests.
MAX_SWEEP_PEAK_FS = SAFE_PEAK_FS
MAX_ACTIVE_SECONDS = MAX_TOTAL_ACTIVE_S
MIN_COOLDOWN_SECONDS = MIN_COOLDOWN_S

_DEFAULT_CONTROLLER_KEY = hashlib.sha256(
    b'ds5hub-actuator-offline-fit-v1').hexdigest()[:32]
_HEX32_RE = re.compile(r'[0-9a-f]{32}\Z')
_HEX64_RE = re.compile(r'[0-9a-f]{64}\Z')
_MAX_WAV_BYTES = 64 * 1024 * 1024
_MAX_INPUT_DURATION_S = 5.0
_MAX_INPUT_FRAMES = int(round(_MAX_INPUT_DURATION_S * SAMPLE_RATE))
_FIT_RIDGE = 1e-5
_FIT_TARGET_BOOST_DB = 3.0
_O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_O_CLOEXEC = getattr(os, 'O_CLOEXEC', 0)
_O_DIRECTORY = getattr(os, 'O_DIRECTORY', 0)
_PRIVATE_FILE_MODE = 0o600
_TEMP_ATTEMPTS = 32


class FitError(RuntimeError):
    """Base error for fitting/safety failures (CLI exits non-zero)."""


class DomainError(FitError):
    """Unsupported sample domain or WAV sample rate."""


class SafetyAbort(FitError):
    """Measurement safety stop; the guard is reset before raising."""

    def __init__(self, message, code='safety_abort'):
        self.code = code
        super().__init__(message)


class FitConstraintError(FitError):
    """The fitted profile does not satisfy schema/response constraints."""


# ---------------------------------------------------------------------------
# Protocol validation, sweep generation and safety guard
# ---------------------------------------------------------------------------
def validate_domain(domain):
    if isinstance(domain, bool):
        raise DomainError('domain must be integer 48000 Hz')
    try:
        value = int(domain)
    except (TypeError, ValueError, OverflowError):
        raise DomainError('domain must be integer 48000 Hz') from None
    if value != DOMAIN_ONLY:
        if value == 3000:
            raise DomainError(
                'domain 3000 Hz (3 kHz) is not supported; only 48000 Hz '
                'profiles are supported and 3 kHz recordings are not converted')
        raise DomainError(
            f'domain {value} Hz is not supported; only 48000 Hz is supported')
    return value


def sweep_band_hz(transport):
    if transport not in ap.TRANSPORTS:
        raise FitError(f'unknown transport: {transport!r}')
    if ap.is_bt_transport(transport):
        return (SWEEP_MIN_HZ, SWEEP_MAX_HZ_BT)
    return (SWEEP_MIN_HZ, SWEEP_MAX_HZ_USB)


def validate_sweep_protocol(*, duration_s=DEFAULT_DURATION_S,
                            ramp_ms=DEFAULT_RAMP_MS,
                            amplitude_fs=DEFAULT_AMPLITUDE_FS,
                            total_active_s=None, cooldown_s=MIN_COOLDOWN_S):
    if isinstance(duration_s, bool) or not isinstance(duration_s, (int, float)):
        raise FitError('duration must be a finite number')
    duration = float(duration_s)
    if not math.isfinite(duration):
        raise FitError('duration must be finite')
    if not (SWEEP_DURATION_RANGE[0] <= duration <= SWEEP_DURATION_RANGE[1]):
        raise FitError(
            f'sweep duration must be in {SWEEP_DURATION_RANGE} s (got {duration})')
    if isinstance(ramp_ms, bool) or not isinstance(ramp_ms, (int, float)):
        raise FitError('ramp_ms must be a finite number')
    ramp = float(ramp_ms)
    if not math.isfinite(ramp):
        raise FitError('ramp_ms must be finite')
    if not (RAMP_MS_RANGE[0] <= ramp <= RAMP_MS_RANGE[1]):
        raise FitError(
            f'raised-cosine ramp must be in {RAMP_MS_RANGE} ms (got {ramp})')
    if isinstance(amplitude_fs, bool) or not isinstance(amplitude_fs, (int, float)):
        raise FitError('amplitude_fs must be a finite number')
    amplitude = float(amplitude_fs)
    if not math.isfinite(amplitude) or amplitude <= 0.0:
        raise FitError('amplitude_fs must be positive and finite')
    if amplitude > SAFE_PEAK_FS:
        raise SafetyAbort(
            f'planned sweep peak {amplitude} FS exceeds safe cap {SAFE_PEAK_FS} FS',
            code='peak_cap')
    active = duration if total_active_s is None else float(total_active_s)
    if not math.isfinite(active) or active <= 0.0:
        raise FitError('total_active_s must be positive and finite')
    if active > MAX_TOTAL_ACTIVE_S:
        raise SafetyAbort(
            f'total active time {active} s exceeds cap {MAX_TOTAL_ACTIVE_S} s',
            code='total_active')
    if isinstance(cooldown_s, bool) or not isinstance(cooldown_s, (int, float)):
        raise FitError('cooldown_s must be a finite number')
    cooldown = float(cooldown_s)
    if not math.isfinite(cooldown) or cooldown < MIN_COOLDOWN_S:
        raise SafetyAbort(
            f'cooldown {cooldown} s is below minimum {MIN_COOLDOWN_S} s',
            code='cooldown')
    return {
        'duration_s': duration,
        'ramp_ms': ramp,
        'amplitude_fs': amplitude,
        'total_active_s': active,
        'cooldown_s': cooldown,
    }


def _sweep_signal_n(n_samples, *, transport, ramp_ms, amplitude_fs,
                    sample_rate=SAMPLE_RATE):
    import numpy as np

    if sample_rate != SAMPLE_RATE:
        raise DomainError(
            f'sample rate {sample_rate} Hz is not supported; only 48000 Hz')
    if n_samples <= 0:
        raise FitError('sweep must contain samples')
    lo, hi = sweep_band_hz(transport)
    duration = n_samples / float(sample_rate)
    t = np.arange(n_samples, dtype=np.float64) / float(sample_rate)
    ratio = math.log(float(hi) / float(lo))
    if ratio <= 0.0:
        raise FitError('invalid sweep band')
    phase = ((2.0 * math.pi * lo * duration) / ratio
             * (np.exp(ratio * t / duration) - 1.0))
    signal = float(amplitude_fs) * np.sin(phase)
    ramp_n = int(round(float(ramp_ms) * 0.001 * sample_rate))
    ramp_n = max(2, min(ramp_n, n_samples // 2 if n_samples >= 2 else 2))
    if ramp_n >= 2 and n_samples >= ramp_n:
        steps = np.arange(ramp_n, dtype=np.float64) / float(ramp_n - 1)
        raised = 0.5 * (1.0 - np.cos(math.pi * steps))
        signal[:ramp_n] *= raised
        signal[-ramp_n:] *= raised[::-1]
    # Enforce DC = 0 while keeping both endpoints at zero.
    for _ in range(4):
        signal -= float(np.mean(signal))
        signal[0] = 0.0
        signal[-1] = 0.0
    if not bool(np.all(np.isfinite(signal))):
        raise SafetyAbort('generated sweep contains non-finite samples',
                          code='non_finite')
    peak = float(np.max(np.abs(signal))) if n_samples else 0.0
    # DC removal can shift the sample peak slightly above the requested
    # amplitude.  If that would exceed the safe FS ceiling, normalize at the
    # requested/planned cap so amplitude_fs=0.12 never generates a peak >0.12.
    if peak > SAFE_PEAK_FS:
        peak_cap = min(float(amplitude_fs), SAFE_PEAK_FS)
        signal *= peak_cap / peak
        np.clip(signal, -peak_cap, peak_cap, out=signal)
    peak = float(np.max(np.abs(signal))) if n_samples else 0.0
    if peak > ABORT_PEAK_FS:
        raise SafetyAbort(
            f'sweep peak {peak} FS exceeds abort threshold {ABORT_PEAK_FS} FS',
            code='peak_abort')
    if peak > SAFE_PEAK_FS:
        raise SafetyAbort(
            f'sweep peak {peak} FS exceeds safe cap {SAFE_PEAK_FS} FS',
            code='peak_cap')
    return signal


def generate_sweep(transport='usb', *, duration_s=DEFAULT_DURATION_S,
                   ramp_ms=DEFAULT_RAMP_MS,
                   amplitude_fs=DEFAULT_AMPLITUDE_FS,
                   sample_rate=SAMPLE_RATE):
    """Generate a safe 48 kHz mono sweep with raised-cosine ramps and DC=0."""
    validate_domain(sample_rate)
    validate_sweep_protocol(duration_s=duration_s, ramp_ms=ramp_ms,
                            amplitude_fs=amplitude_fs)
    sweep_band_hz(transport)
    n_samples = int(round(float(duration_s) * SAMPLE_RATE))
    return _sweep_signal_n(
        n_samples, transport=transport, ramp_ms=ramp_ms,
        amplitude_fs=amplitude_fs, sample_rate=SAMPLE_RATE)


class MeasurementGuard:
    """Safety state machine for measurement protocol checks.

    Tracks active time/cooldown and aborts+resets on non-finite data,
    clipping or peak > 0.15 FS.  Also verifies that compensation is forced
    bypassed for the measurement session.
    """

    def __init__(self, *, max_active_s=MAX_TOTAL_ACTIVE_S,
                 cooldown_s=MIN_COOLDOWN_S, safe_peak_fs=SAFE_PEAK_FS,
                 abort_peak_fs=ABORT_PEAK_FS):
        if not math.isfinite(float(max_active_s)) or float(max_active_s) <= 0.0:
            raise FitError('max_active_s must be positive')
        if float(max_active_s) > MAX_TOTAL_ACTIVE_S:
            raise SafetyAbort('max_active_s exceeds hard cap', code='total_active')
        if not math.isfinite(float(cooldown_s)) or float(cooldown_s) < MIN_COOLDOWN_S:
            raise SafetyAbort('cooldown below hard minimum', code='cooldown')
        if not math.isfinite(float(safe_peak_fs)) or float(safe_peak_fs) <= 0.0:
            raise FitError('safe_peak_fs must be positive')
        if float(safe_peak_fs) > SAFE_PEAK_FS:
            raise SafetyAbort('safe peak exceeds hard cap', code='peak_cap')
        if float(abort_peak_fs) > ABORT_PEAK_FS:
            raise SafetyAbort('abort peak exceeds hard cap', code='peak_abort')
        self.max_active_s = float(max_active_s)
        self.cooldown_s = float(cooldown_s)
        self.safe_peak_fs = float(safe_peak_fs)
        self.abort_peak_fs = float(abort_peak_fs)
        self.active_s = 0.0
        self.aborted = False
        self.reason = ''

    def reset(self):
        self.active_s = 0.0
        self.aborted = False
        self.reason = ''

    def abort(self, reason):
        self.aborted = True
        self.reason = str(reason)
        self.active_s = 0.0
        return self

    def check_signal(self, samples):
        import numpy as np

        try:
            arr = np.asarray(samples, dtype=np.float64)
        except Exception as exc:
            self.abort('invalid_signal')
            raise SafetyAbort(
                f'measurement signal is invalid: {type(exc).__name__}',
                code='invalid_signal') from exc
        if not bool(np.all(np.isfinite(arr))):
            self.abort('non_finite')
            raise SafetyAbort('measurement signal contains NaN/Inf',
                              code='non_finite')
        if arr.size:
            peak = float(np.max(np.abs(arr)))
        else:
            peak = 0.0
        if peak >= CLIP_LEVEL_FS:
            self.abort('clipping')
            raise SafetyAbort(
                f'measurement signal clipped at {peak} FS', code='clipping')
        if peak > self.abort_peak_fs:
            self.abort('peak_abort')
            raise SafetyAbort(
                f'peak {peak} FS exceeds abort threshold {self.abort_peak_fs} FS',
                code='peak_abort')
        if peak > self.safe_peak_fs + 1e-9:
            self.abort('peak_cap')
            raise SafetyAbort(
                f'peak {peak} FS exceeds safe cap {self.safe_peak_fs} FS',
                code='peak_cap')
        return peak

    def record_active(self, seconds):
        try:
            value = float(seconds)
        except (TypeError, ValueError, OverflowError):
            self.abort('invalid_active_time')
            raise SafetyAbort('active time must be a finite number',
                              code='invalid_active_time') from None
        if not math.isfinite(value) or value < 0.0:
            self.abort('invalid_active_time')
            raise SafetyAbort('active time must be non-negative and finite',
                              code='invalid_active_time')
        if self.active_s + value > self.max_active_s + 1e-9:
            self.abort('total_active')
            raise SafetyAbort(
                f'total active time {self.active_s + value} s exceeds cap '
                f'{self.max_active_s} s', code='total_active')
        self.active_s += value
        return self.active_s

    def check_cooldown(self, elapsed_s):
        try:
            value = float(elapsed_s)
        except (TypeError, ValueError, OverflowError):
            value = -1.0
        if not math.isfinite(value) or value < self.cooldown_s:
            self.abort('cooldown')
            raise SafetyAbort(
                f'cooldown {value} s is below required {self.cooldown_s} s',
                code='cooldown')
        return True

    def force_bypass_compensation(self, config=None):
        updated = measurement_bypass_config(config)
        return updated


def measurement_bypass_config(base=None):
    """Return config values that force actuator compensation off for a run."""
    config = dict(base or {})
    config.update({
        'haptic_compensation_enabled': False,
        'haptic_compensation_profile': 'none',
        'haptic_compensation_allow_firmware_mismatch': False,
    })
    return config


def assert_bypass_compensation(config):
    if not isinstance(config, dict):
        raise FitError('config must be a dict')
    if config.get('haptic_compensation_enabled') is not False:
        raise SafetyAbort('compensation must be bypassed during measurement',
                          code='compensation_not_bypassed')
    if config.get('haptic_compensation_profile', 'none') != 'none':
        raise SafetyAbort('compensation profile must be none during measurement',
                          code='compensation_not_bypassed')
    return True


# ---------------------------------------------------------------------------
# WAV parsing (48 kHz mono only)
# ---------------------------------------------------------------------------
def _inspect_wav_header(data):
    """Extract rate/channels/frames from a bounded WAV buffer's header."""
    if len(data) < 12 or data[:4] != b'RIFF' or data[8:12] != b'WAVE':
        raise FitError('asset_invalid_wav: input is not a RIFF/WAVE file')
    offset = 12
    fmt = None
    data_size = None
    total = len(data)
    while offset + 8 <= total:
        chunk_id = data[offset:offset + 4]
        chunk_size = struct.unpack_from('<I', data, offset + 4)[0]
        offset += 8
        if offset + chunk_size > total:
            raise FitError('asset_truncated: truncated WAV chunk')
        payload_end = offset + chunk_size
        if chunk_id == b'fmt ' and fmt is None:
            fmt = data[offset:payload_end]
        elif chunk_id == b'data' and data_size is None:
            data_size = chunk_size
        offset = payload_end + (chunk_size & 1)
        if offset > total:
            break
    if fmt is None or data_size is None:
        raise FitError('asset_invalid_wav: WAV is missing fmt or data chunk')
    if len(fmt) < 16:
        raise FitError('asset_invalid_wav: WAV fmt chunk is too short')
    (_format_tag, channels, sample_rate, _byte_rate, block_align,
     _bits) = struct.unpack_from('<HHIIHH', fmt, 0)
    if block_align <= 0:
        raise FitError('asset_invalid_wav: invalid WAV block_align')
    frames = data_size // block_align
    return {
        'channels': channels,
        'sample_rate': sample_rate,
        'block_align': block_align,
        'frames': frames,
        'data_size': data_size,
    }


def parse_wav_mono(path, *, require_rate=SAMPLE_RATE):
    """Read a mono 48 kHz WAV with bounded, no-follow I/O and strict parsing.

    The file is opened once with ``O_NOFOLLOW`` and read in bounded chunks
    after ``fstat`` checks (regular file, <=64 MiB, unchanged size/inode).
    Container structure is validated by :func:`ds5.wav_asset.parse_wav`;
    only PCM16/24/32 and IEEE float32 mono 48 kHz files of <=5 s are accepted.
    """
    import numpy as np

    if require_rate != SAMPLE_RATE:
        raise DomainError(
            f'input WAV sample rate must be 48000 Hz (got {require_rate} Hz)')
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise FitError('input WAV must not be a symlink') from exc
        raise FitError(
            f'cannot open input WAV: {type(exc).__name__}: {exc}') from exc
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise FitError('input WAV must be a regular file')
            if info.st_size > _MAX_WAV_BYTES:
                raise FitError(f'input WAV exceeds {_MAX_WAV_BYTES} bytes')
            chunks = []
            total = 0
            limit = _MAX_WAV_BYTES + 1
            while total < limit:
                chunk = os.read(fd, min(65536, limit - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            after = os.fstat(fd)
        except FitError:
            raise
        except OSError as exc:
            raise FitError(
                f'cannot read input WAV: {type(exc).__name__}: {exc}') from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if total > _MAX_WAV_BYTES:
        raise FitError(f'input WAV exceeds {_MAX_WAV_BYTES} bytes')
    if (after.st_dev != info.st_dev or after.st_ino != info.st_ino
            or after.st_size != info.st_size
            or after.st_size != total
            or after.st_mtime_ns != info.st_mtime_ns):
        raise FitError('input WAV changed while reading')
    data = b''.join(chunks)
    header = _inspect_wav_header(data)
    channels = header['channels']
    sample_rate = header['sample_rate']
    if channels != 1:
        raise FitError(
            f'input WAV must be mono (channels=1), got {channels} channels')
    if sample_rate != SAMPLE_RATE:
        if sample_rate == 3000:
            raise DomainError(
                'input WAV sample rate is 3000 Hz (3 kHz); only 48000 Hz '
                'records are supported and 3 kHz recordings are not converted')
        raise DomainError(
            f'input WAV sample rate must be 48000 Hz (got {sample_rate} Hz)')
    if header['frames'] > _MAX_INPUT_FRAMES:
        duration = header['frames'] / float(SAMPLE_RATE)
        raise FitError(
            f'asset_too_long: input WAV duration {duration:.6f} s exceeds '
            f'max active {_MAX_INPUT_DURATION_S} s')
    try:
        asset = wav_asset_mod.parse_wav(
            data, sample_rate=SAMPLE_RATE, channels=1,
            max_duration_s=_MAX_INPUT_DURATION_S)
    except wav_asset_mod.WavError as exc:
        code = getattr(exc, 'code', 'asset_invalid_wav')
        if code == 'asset_sample_rate_mismatch':
            raise DomainError(
                'input WAV sample rate must be 48000 Hz') from exc
        if code == 'asset_channel_count':
            raise FitError(
                f'input WAV must be mono (channels=1): {exc.message}') from exc
        raise FitError(f'{code}: {exc.message}') from exc
    raw = asset.pcm_bytes
    if asset.format == wav_asset_mod.PCM:
        if asset.bits == 16:
            samples = (np.frombuffer(raw, dtype='<i2').astype(np.float64)
                       / 32768.0) if raw else np.zeros(0, dtype=np.float64)
        elif asset.bits == 24:
            if raw:
                triples = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
                values = (triples[:, 0].astype(np.int32)
                          | (triples[:, 1].astype(np.int32) << 8)
                          | (triples[:, 2].astype(np.int32) << 16))
                values = np.where(values >= (1 << 23),
                                  values - (1 << 24), values)
                samples = values.astype(np.float64) / 8388608.0
            else:
                samples = np.zeros(0, dtype=np.float64)
        elif asset.bits == 32:
            samples = (np.frombuffer(raw, dtype='<i4').astype(np.float64)
                       / 2147483648.0) if raw else np.zeros(0, dtype=np.float64)
        else:
            raise FitError(
                f'asset_unsupported_format: unsupported PCM bit depth {asset.bits}')
    elif asset.format == wav_asset_mod.FLOAT:
        if asset.bits != 32:
            raise FitError(
                f'asset_unsupported_format: unsupported float bit depth {asset.bits}')
        samples = (np.frombuffer(raw, dtype='<f4').astype(np.float64)
                   if raw else np.zeros(0, dtype=np.float64))
    else:
        raise FitError(
            f'asset_unsupported_format: unsupported format {asset.format!r}')
    samples = np.asarray(samples, dtype=np.float64)
    if samples.ndim != 1:
        raise FitError('asset_invalid_wav: decoded sample shape is invalid')
    if samples.size:
        if not bool(np.all(np.isfinite(samples))):
            raise FitError('non_finite: decoded WAV contains NaN/Inf samples')
        if float(np.max(np.abs(samples))) > 1.0:
            raise FitError(
                'out_of_range: decoded WAV sample magnitude exceeds 1.0')
    return samples, asset.rate


# ---------------------------------------------------------------------------
# Synthetic controlled object and fitting
# ---------------------------------------------------------------------------
_SYNTHETIC_OBJECTS = {
    'left': {'dc_gain': 0.88, 'corner_hz': 80.0},
    'right': {'dc_gain': 0.91, 'corner_hz': 110.0},
}


def synthetic_plant_response(freqs_hz, channel='left'):
    """Built-in controlled actuator response (minimum-phase low-frequency tilt)."""
    import numpy as np

    if channel not in _SYNTHETIC_OBJECTS:
        raise FitError(f'unknown synthetic channel: {channel!r}')
    params = _SYNTHETIC_OBJECTS[channel]
    freqs = np.asarray(freqs_hz, dtype=np.float64)
    x = 1j * freqs / float(params['corner_hz'])
    return 1.0 - (1.0 - float(params['dc_gain'])) / (1.0 + x)


def render_synthetic_measurement(transport='usb', *,
                                 duration_s=DEFAULT_DURATION_S,
                                 ramp_ms=DEFAULT_RAMP_MS,
                                 amplitude_fs=DEFAULT_AMPLITUDE_FS,
                                 channel='left', sample_rate=SAMPLE_RATE):
    """Render a synthetic recording of the controlled object (for tests)."""
    import numpy as np

    sweep = generate_sweep(
        transport, duration_s=duration_s, ramp_ms=ramp_ms,
        amplitude_fs=amplitude_fs, sample_rate=sample_rate)
    n = len(sweep)
    spectrum = np.fft.rfft(sweep)
    freqs = np.fft.rfftfreq(n, 1.0 / float(SAMPLE_RATE))
    plant = synthetic_plant_response(freqs, channel=channel)
    filtered = np.fft.irfft(spectrum * plant, n=n)
    return np.asarray(filtered, dtype=np.float64)


def _biquad_response(coeffs, freqs, sample_rate=SAMPLE_RATE):
    import numpy as np

    b0, b1, b2, a1, a2 = coeffs
    z1 = np.exp(-1j * 2.0 * np.pi * np.asarray(freqs, dtype=np.float64)
                / float(sample_rate))
    numerator = b0 + b1 * z1 + b2 * z1 * z1
    denominator = 1.0 + a1 * z1 + a2 * z1 * z1
    return numerator / denominator


def _fit_one_biquad(freqs, target, weights, sample_rate=SAMPLE_RATE,
                    ridge=_FIT_RIDGE):
    """Weighted ridge least-squares fit of one stable biquad near identity."""
    import numpy as np

    freqs = np.asarray(freqs, dtype=np.float64)
    target = np.asarray(target, dtype=np.complex128)
    weights = np.asarray(weights, dtype=np.float64)
    if freqs.size == 0:
        return None
    base = np.sqrt(np.clip(weights, 1e-4, 1.0))
    z1 = np.exp(-1j * 2.0 * np.pi * freqs / float(sample_rate))
    z2 = z1 * z1
    rhs_complex = target - 1.0
    # Columns for [db0, db1, db2, a1, a2] with b0 = 1 + db0.
    columns = (
        np.ones_like(z1),
        z1,
        z2,
        -target * z1,
        -target * z2,
    )
    a_prev = 0.0
    a2_prev = 0.0
    solved = None
    for iteration in range(2):
        if iteration == 0:
            scale = base
        else:
            denominator = 1.0 + a_prev * z1 + a2_prev * z2
            scale = base / np.maximum(np.abs(denominator), 0.1)
        weighted = [column * scale for column in columns]
        rhs = rhs_complex * scale
        matrix_complex = np.column_stack(weighted)
        matrix = np.vstack((matrix_complex.real, matrix_complex.imag))
        rhs_real = np.concatenate((rhs.real, rhs.imag))
        total_weight = float(np.sum(base * base)) if base.size else 1.0
        reg = max(1e-12, float(ridge)) * max(1.0, total_weight)
        augmented = np.vstack((
            matrix,
            math.sqrt(reg) * np.eye(5, dtype=np.float64),
        ))
        rhs_augmented = np.concatenate((rhs_real, np.zeros(5)))
        try:
            solution = np.linalg.lstsq(augmented, rhs_augmented, rcond=None)[0]
        except Exception:
            return None
        if not bool(np.all(np.isfinite(solution))):
            return None
        db0, db1, db2, a_prev, a2_prev = [float(value) for value in solution]
        solved = (1.0 + db0, db1, db2, a_prev, a2_prev)
    if solved is None:
        return None
    b0, b1, b2, a1, a2 = solved
    if not all(math.isfinite(value) for value in solved):
        return None
    roots = np.roots([1.0, a1, a2])
    if roots.size and float(np.max(np.abs(roots))) >= 1.0 - 1e-5:
        return None
    return (b0, b1, b2, a1, a2)


def _is_identity_section(coeffs, eps=1e-5):
    b0, b1, b2, a1, a2 = coeffs
    return (abs(b0 - 1.0) <= eps and abs(b1) <= eps and abs(b2) <= eps
            and abs(a1) <= eps and abs(a2) <= eps)


def _fit_cascade(target, freqs, weights, *, max_sections, sample_rate=SAMPLE_RATE):
    """Fit a cascade of stable biquads to a complex target response."""
    import numpy as np

    target = np.asarray(target, dtype=np.complex128)
    freqs = np.asarray(freqs, dtype=np.float64)
    weights = np.asarray(weights, dtype=np.float64)
    sections = []
    residual = target.copy()
    for _index in range(max_sections):
        coeffs = _fit_one_biquad(
            freqs, residual, weights, sample_rate=sample_rate,
            ridge=_FIT_RIDGE)
        if coeffs is None or _is_identity_section(coeffs):
            break
        response = _biquad_response(coeffs, freqs, sample_rate=sample_rate)
        if (not bool(np.all(np.isfinite(response)))
                or bool(np.any(np.abs(response) < 1e-9))):
            break
        sections.append(coeffs)
        residual = residual / response
        weighted_error = float(np.sqrt(np.average(
            np.abs(residual - 1.0) ** 2, weights=np.clip(weights, 1e-6, 1.0))))
        if weighted_error < 0.005:
            break
    return sections


def _fit_frequencies(transport):
    import numpy as np

    lo, hi = sweep_band_hz(transport)
    band = np.geomspace(lo, hi, 120)
    if ap.is_bt_transport(transport):
        high = np.geomspace(1400.0, 24000.0, 24)
        return np.concatenate((band, high)), band.size
    return band, band.size


def _fit_sections_for_target(target_fn, coherence_fn, transport):
    import numpy as np

    freqs, band_count = _fit_frequencies(transport)
    target_raw = np.asarray(target_fn(freqs), dtype=np.complex128)
    gain_db = 20.0 * np.log10(np.maximum(np.abs(target_raw), 1e-12))
    # Keep the target itself within safe response headroom before fitting.
    limit_db = _FIT_TARGET_BOOST_DB
    clipped_db = np.clip(gain_db, -24.0, limit_db)
    magnitude = 10.0 ** (clipped_db / 20.0)
    phase = np.angle(target_raw)
    target_bounded = magnitude * np.exp(1j * phase)
    if coherence_fn is None:
        coherence = np.ones_like(freqs)
    else:
        coherence = np.clip(np.asarray(coherence_fn(freqs), dtype=np.float64),
                            0.0, 1.0)
    # Shrink unreliable (low-coherence) estimated corrections toward unity.
    target = 1.0 + (target_bounded - 1.0) * coherence * coherence
    weights = np.clip(coherence, 0.01, 1.0)
    if ap.is_bt_transport(transport):
        # Explicitly pin the high-frequency region to unity; the validator
        # additionally enforces absolute and 1 kHz-relative <= 0 dB limits.
        high_mask = freqs > 1000.0
        # Slight negative margin keeps the fitted high-frequency response
        # strictly below 0 dB (and below the 1 kHz reference) despite
        # floating-point fitting noise.
        target[high_mask] = 10.0 ** (-0.05 / 20.0) + 0.0j
        weights[high_mask] = 0.5
    max_sections = ap.MAX_BIQUADS_BT if ap.is_bt_transport(transport) else ap.MAX_BIQUADS_USB
    return _fit_cascade(
        target, freqs, weights, max_sections=max_sections,
        sample_rate=SAMPLE_RATE)


def _estimate_plant_from_wav(samples, transport, *, sample_rate=SAMPLE_RATE):
    """Estimate complex plant response and coherence from a 48 kHz recording."""
    import numpy as np

    x = np.asarray(samples, dtype=np.float64)
    n = int(x.size)
    if n < 128:
        raise FitError('input WAV is too short for fitting')
    duration = n / float(sample_rate)
    ramp_ms = min(RAMP_MS_RANGE[1], max(RAMP_MS_RANGE[0],
                                      DEFAULT_RAMP_MS))
    reference = _sweep_signal_n(
        n, transport=transport, ramp_ms=ramp_ms,
        amplitude_fs=DEFAULT_AMPLITUDE_FS, sample_rate=sample_rate)
    segment = 4096
    while segment > n and segment > 256:
        segment //= 2
    if segment > n:
        segment = n
    hop = max(1, segment // 2)
    window = np.hanning(segment)
    pxx = None
    pyy = None
    pxy = None
    starts = range(0, max(1, n - segment + 1), hop)
    count = 0
    for start in starts:
        stop = start + segment
        if stop > n:
            break
        r_seg = reference[start:stop] * window
        x_seg = x[start:stop] * window
        r_fft = np.fft.rfft(r_seg)
        x_fft = np.fft.rfft(x_seg)
        if pxx is None:
            pxx = np.zeros_like(r_fft.real)
            pyy = np.zeros_like(r_fft.real)
            pxy = np.zeros(r_fft.shape, dtype=np.complex128)
        pxx += np.abs(r_fft) ** 2
        pyy += np.abs(x_fft) ** 2
        pxy += np.conj(r_fft) * x_fft
        count += 1
    if count == 0 or pxx is None:
        raise FitError('input WAV has no complete analysis frames')
    eps = 1e-18 * max(float(np.max(pxx)), 1.0)
    # Light frequency smoothing reduces isolated-bin artifacts while keeping
    # coherence weighting meaningful for narrowband recordings.
    kernel = np.array([0.25, 0.5, 0.25], dtype=np.float64)
    pxx_s = np.convolve(pxx, kernel, mode='same')
    pyy_s = np.convolve(pyy, kernel, mode='same')
    pxy_re = np.convolve(pxy.real, kernel, mode='same')
    pxy_im = np.convolve(pxy.imag, kernel, mode='same')
    pxy_s = pxy_re + 1j * pxy_im
    denominator = pxx_s + eps
    plant = pxy_s / denominator
    coherence = (np.abs(pxy_s) ** 2) / np.maximum((pxx_s + eps) * (pyy_s + eps), eps)
    coherence = np.clip(coherence, 0.0, 1.0)
    # If the recording has essentially no coherent signal, return unity.
    if float(np.max(pxx_s)) <= eps * 10.0:
        plant = np.ones_like(plant)
        coherence = np.zeros_like(coherence)
    freqs = np.fft.rfftfreq(segment, 1.0 / float(sample_rate))

    def plant_fn(query):
        q = np.asarray(query, dtype=np.float64)
        real = np.interp(q, freqs, plant.real)
        imag = np.interp(q, freqs, plant.imag)
        return real + 1j * imag

    def coherence_fn(query):
        q = np.asarray(query, dtype=np.float64)
        return np.interp(q, freqs, coherence)

    return plant_fn, coherence_fn


def _channel_document(sections):
    biquads = []
    for b0, b1, b2, a1, a2 in sections:
        if _is_identity_section((b0, b1, b2, a1, a2), eps=1e-7):
            continue
        biquads.append({
            'b0': float(b0),
            'b1': float(b1),
            'b2': float(b2),
            'a0': 1.0,
            'a1': float(a1),
            'a2': float(a2),
        })
    return {
        'polarity': 1,
        'gain_db': 0.0,
        'delay_samples': 0,
        'biquads': biquads,
        'fir': [],
    }


def _build_document(*, transport, model, controller_key, firmware_fingerprint,
                    profile_id, kind, external_evidence, left_sections,
                    right_sections):
    band_lo, band_hi = sweep_band_hz(transport)
    # 0.4.0 has no trusted external-evidence channel; profiles are never
    # absolute-calibrated and fit refuses --external-evidence earlier.
    absolute = False
    pending = ap.is_bt_transport(transport)
    profile = {
        'profile_id': profile_id,
        'max_boost_db': 6.0,
        'max_cut_db': 24.0,
        'band_hz': [band_lo, band_hi],
        'left': _channel_document(left_sections),
        'right': _channel_document(right_sections),
        'crosstalk': {'lr_db': None, 'rl_db': None, 'compensated': False},
        'sensitivity': {
            'relative_lr_db': 0.0,
            'absolute_calibrated': absolute,
        },
    }
    return {
        'schema': 1,
        'controller_key': controller_key,
        'model': model,
        'transport': transport,
        'firmware_fingerprint': firmware_fingerprint,
        'provenance': {
            'kind': kind,
            'absolute_calibrated': absolute,
            'research_pending': pending,
        },
        'profiles': [profile],
    }


def fit_document(*, transport='usb', model='DualSense', controller_key=None,
                 firmware_fingerprint='', profile_id='fitted',
                 input_path=None, synthetic=False, external_evidence=False,
                 samples=None, duration_s=DEFAULT_DURATION_S,
                 ramp_ms=DEFAULT_RAMP_MS, config_max_boost_db=None,
                 headroom_db=None):
    """Fit and validate a schema-1 profile document.

    Either ``synthetic=True`` (built-in controlled object) or ``input_path``
    (external 48 kHz mono WAV) must be provided.  On constraint failure a
    :class:`FitConstraintError` is raised and no caller output is touched.
    """
    if transport not in ap.TRANSPORTS:
        raise FitError(f'unknown transport: {transport!r}')
    if model not in ap.MODELS:
        raise FitError(f'unknown model: {model!r}')
    if external_evidence:
        raise FitError(
            'external_evidence_not_supported: external calibration evidence '
            'is not supported in 0.4.0; refusing to generate an '
            'absolute-calibrated profile')
    if profile_id is None:
        profile_id = 'fitted'
    if not isinstance(profile_id, str) or not re.fullmatch(
            r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', profile_id):
        raise FitError('profile_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}')
    if controller_key is None:
        controller_key = _DEFAULT_CONTROLLER_KEY
    if not isinstance(controller_key, str) or not _HEX32_RE.fullmatch(controller_key):
        raise FitError('controller_key must be 32 lowercase hex characters')
    if not isinstance(firmware_fingerprint, str):
        raise FitError('firmware_fingerprint must be a string')
    if firmware_fingerprint and not _HEX64_RE.fullmatch(firmware_fingerprint):
        raise FitError('firmware_fingerprint must be empty or 64 lowercase hex')
    if synthetic and input_path is not None:
        raise FitError('choose either --synthetic or --input, not both')
    if not synthetic and input_path is None and samples is None:
        raise FitError('either --synthetic or --input is required')
    if not synthetic and samples is None:
        guard = MeasurementGuard()
        config = guard.force_bypass_compensation()
        assert_bypass_compensation(config)
        try:
            loaded, _rate = parse_wav_mono(input_path)
        except FitError:
            guard.reset()
            raise
        guard.check_signal(loaded)
        duration = loaded.size / float(SAMPLE_RATE)
        if duration <= 0.0:
            guard.reset()
            raise FitError('input WAV contains no samples')
        guard.record_active(duration)
        samples = loaded
        kind = 'external_wav'
    else:
        kind = 'synthetic' if synthetic else 'external_wav'
        if synthetic:
            guard = MeasurementGuard()
            config = guard.force_bypass_compensation()
            assert_bypass_compensation(config)
            validate_sweep_protocol(
                duration_s=duration_s, ramp_ms=ramp_ms,
                amplitude_fs=DEFAULT_AMPLITUDE_FS)
            sweep = generate_sweep(
                transport, duration_s=duration_s, ramp_ms=ramp_ms,
                amplitude_fs=DEFAULT_AMPLITUDE_FS)
            guard.check_signal(sweep)
            guard.record_active(len(sweep) / float(SAMPLE_RATE))
            guard.check_cooldown(MIN_COOLDOWN_S)
        elif samples is not None:
            guard = MeasurementGuard()
            guard.force_bypass_compensation()
            guard.check_signal(samples)
            guard.record_active(len(samples) / float(SAMPLE_RATE))

    if config_max_boost_db is None or headroom_db is None:
        try:
            from ds5.config import OPT_IN_DEFAULTS
            if config_max_boost_db is None:
                config_max_boost_db = float(OPT_IN_DEFAULTS.get(
                    'haptic_compensation_max_boost_db',
                    ap.DEFAULT_CONFIG_MAX_BOOST_DB))
            if headroom_db is None:
                headroom_db = float(OPT_IN_DEFAULTS.get(
                    'haptic_compensation_headroom_db',
                    ap.DEFAULT_HEADROOM_DB))
        except Exception:
            config_max_boost_db = (ap.DEFAULT_CONFIG_MAX_BOOST_DB
                                   if config_max_boost_db is None
                                   else config_max_boost_db)
            headroom_db = (ap.DEFAULT_HEADROOM_DB if headroom_db is None
                           else headroom_db)

    if kind == 'synthetic':
        def left_target(freqs, scale=1.0):
            import numpy as np
            plant = synthetic_plant_response(freqs, channel='left')
            return 1.0 + ((1.0 / plant) - 1.0) * scale

        def right_target(freqs, scale=1.0):
            import numpy as np
            plant = synthetic_plant_response(freqs, channel='right')
            return 1.0 + ((1.0 / plant) - 1.0) * scale

        coherence_fn = None
    else:
        plant_fn, coherence_fn = _estimate_plant_from_wav(
            samples, transport, sample_rate=SAMPLE_RATE)

        def _base_target(freqs, scale=1.0):
            import numpy as np
            plant = plant_fn(freqs)
            safe = np.where(np.abs(plant) < 1e-9, 1e-9, plant)
            target = 1.0 / safe
            return 1.0 + (target - 1.0) * scale

        left_target = _base_target
        right_target = _base_target

    last_error = None
    scale = 1.0
    for _attempt in range(16):
        try:
            left_sections = _fit_sections_for_target(
                lambda f, s=scale: left_target(f, s), coherence_fn, transport)
            right_sections = _fit_sections_for_target(
                lambda f, s=scale: right_target(f, s), coherence_fn, transport)
            document = _build_document(
                transport=transport, model=model,
                controller_key=controller_key,
                firmware_fingerprint=firmware_fingerprint,
                profile_id=profile_id, kind=kind,
                external_evidence=external_evidence,
                left_sections=left_sections, right_sections=right_sections)
            ap.validate_document(
                document, max_boost_db=config_max_boost_db,
                headroom_db=headroom_db,
                external_evidence=bool(external_evidence))
            return document
        except (ap.ProfileValidationError, FitError) as exc:
            last_error = exc
            scale *= 0.5
            if scale < 1e-7:
                break
    raise FitConstraintError(
        f'fitted profile does not satisfy actuator constraints: {last_error}')


# ---------------------------------------------------------------------------
# Output writing
# ---------------------------------------------------------------------------
def _split_output_path(output):
    if not isinstance(output, (str, os.PathLike)) or not str(output):
        raise FitError('--output path is required')
    path = os.path.abspath(os.fspath(output))
    parent = os.path.dirname(path)
    target_name = os.path.basename(path)
    if not parent or not target_name:
        raise FitError('--output path must name a file in a parent directory')
    return path, parent, target_name


def _open_output_parent(parent):
    flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
    try:
        dir_fd = os.open(parent, flags)
    except OSError as exc:
        if not os.path.exists(parent) or not os.path.isdir(parent):
            raise FitError(
                'output parent directory does not exist or is not a directory'
            ) from exc
        if os.path.islink(parent):
            raise FitError(
                'output parent directory must not be a symlink') from exc
        raise FitError(
            f'cannot open output parent directory: '
            f'{type(exc).__name__}: {exc}') from exc
    try:
        info = os.fstat(dir_fd)
        if not stat.S_ISDIR(info.st_mode):
            raise FitError(
                'output parent directory does not exist or is not a directory')
        if info.st_uid != os.geteuid():
            raise FitError('output parent directory owner mismatch')
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise FitError(
                'output parent directory has unsafe group/world write permissions')
        if not os.access(parent, os.W_OK | os.X_OK):
            raise FitError('output parent directory is not writable')
    except BaseException:
        try:
            os.close(dir_fd)
        except OSError:
            pass
        raise
    return dir_fd


def _validate_output_target(dir_fd, target_name, path):
    try:
        info = os.stat(target_name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise FitError(
            f'cannot inspect output target: {type(exc).__name__}: {exc}'
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        raise FitError('output path must not be a symlink')
    if not stat.S_ISREG(info.st_mode):
        raise FitError('output path exists and is not a regular file')
    if info.st_uid != os.geteuid():
        raise FitError('output path owner mismatch')


def validate_output_path(output):
    path, parent, target_name = _split_output_path(output)
    dir_fd = _open_output_parent(parent)
    try:
        _validate_output_target(dir_fd, target_name, path)
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass
    return path, parent


def write_profile_output(output, document):
    """Atomically write a validated profile JSON with mode 0600 via dir_fd."""
    path, parent, target_name = _split_output_path(output)
    try:
        payload = json.dumps(
            document, ensure_ascii=True, sort_keys=True,
            separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (TypeError, ValueError, OverflowError) as exc:
        raise FitError(f'cannot serialise profile JSON: {exc}') from exc
    if len(payload) > ap.MAX_FILE_BYTES:
        raise FitError(
            f'profile JSON exceeds {ap.MAX_FILE_BYTES} bytes')
    dir_fd = _open_output_parent(parent)
    fd = None
    tmp_name = None
    try:
        _validate_output_target(dir_fd, target_name, path)
        flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | _O_NOFOLLOW | _O_CLOEXEC)
        for _attempt in range(_TEMP_ATTEMPTS):
            candidate = f'.fit-actuator-{secrets.token_hex(8)}.tmp'
            try:
                fd = os.open(candidate, flags, _PRIVATE_FILE_MODE,
                             dir_fd=dir_fd)
            except FileExistsError:
                continue
            tmp_name = candidate
            break
        if fd is None:
            raise FitError('cannot create temporary output profile file')
        try:
            os.fchmod(fd, _PRIVATE_FILE_MODE)
        except OSError:
            pass
        view = memoryview(payload)
        written = 0
        while written < len(view):
            count = os.write(fd, view[written:])
            if count <= 0:
                raise OSError('short write')
            written += count
        try:
            os.fsync(fd)
        except OSError:
            pass
        os.close(fd)
        fd = None
        os.replace(tmp_name, target_name, src_dir_fd=dir_fd,
                   dst_dir_fd=dir_fd)
        tmp_name = None
    except BaseException as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            fd = None
        if tmp_name is not None:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            tmp_name = None
        if isinstance(exc, FitError):
            raise
        raise FitError(
            f'cannot write output profile: {type(exc).__name__}: {exc}'
        ) from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.close(dir_fd)
        except OSError:
            pass
    return path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser():
    parser = argparse.ArgumentParser(
        description='Fit a 48 kHz actuator response profile (ADR-0018; '
                    'offline synthetic/external WAV only, no hardware access)')
    parser.add_argument('--domain', type=int, default=SUPPORTED_DOMAINS[0],
                        help='sample domain in Hz; only 48000 is supported')
    parser.add_argument('--transport', choices=ap.TRANSPORTS, default='usb')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--input', metavar='PATH',
                        help='external 48 kHz mono WAV recording')
    source.add_argument('--synthetic', action='store_true',
                        help='use the built-in controlled synthetic object')
    parser.add_argument('--output', required=True, metavar='PATH',
                        help='explicit output profile JSON path')
    parser.add_argument('--model', choices=ap.MODELS, default='DualSense')
    parser.add_argument('--controller-key', default=None,
                        help='optional 32 lowercase hex device key placeholder')
    parser.add_argument('--firmware-fingerprint', default='',
                        help='optional 64 lowercase hex firmware fingerprint')
    parser.add_argument('--profile-id', default='fitted')
    parser.add_argument('--external-evidence', action='store_true',
                        help='unsupported in 0.4.0 (fails closed with '
                             'external_evidence_not_supported)')
    parser.add_argument('--duration', type=float, default=DEFAULT_DURATION_S,
                        help='sweep duration 1-3 s (synthetic safety plan)')
    parser.add_argument('--ramp-ms', type=float, default=DEFAULT_RAMP_MS,
                        help='raised-cosine ramp 20-50 ms')
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.external_evidence:
            raise FitError(
                'external_evidence_not_supported: external calibration '
                'evidence is not supported in 0.4.0; no output written')
        validate_domain(args.domain)
        validate_sweep_protocol(
            duration_s=args.duration, ramp_ms=args.ramp_ms,
            amplitude_fs=DEFAULT_AMPLITUDE_FS)
        validate_output_path(args.output)
        document = fit_document(
            transport=args.transport,
            model=args.model,
            controller_key=args.controller_key,
            firmware_fingerprint=args.firmware_fingerprint,
            profile_id=args.profile_id,
            input_path=args.input,
            synthetic=bool(args.synthetic),
            external_evidence=bool(args.external_evidence),
            duration_s=args.duration,
            ramp_ms=args.ramp_ms,
        )
        write_profile_output(args.output, document)
    except (FitError, ap.ProfileValidationError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
