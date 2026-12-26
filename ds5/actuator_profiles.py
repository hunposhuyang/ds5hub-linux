"""Actuator response profile schema, storage and selection (ADR-0018).

Standard-library only: this module never imports numpy or scipy so the
read-only status/selection paths and offline tools can validate schemas and
frequency responses without pulling in audio dependencies.

Schema 1 document
-----------------
::

    {
      "schema": 1,
      "controller_key": "<32 lowercase hex>",
      "model": "DualSense" | "DualSense Edge",
      "transport": "usb" | "bt" | "bt_bridge_virtual_usb",
      "firmware_fingerprint": "" | "<64 lowercase hex>",
      "provenance": {
        "kind": "synthetic" | "external_wav",
        "absolute_calibrated": false,
        "research_pending": false
      },
      "profiles": [
        {
          "profile_id": "default",
          "max_boost_db": 6.0,
          "max_cut_db": 24.0,
          "band_hz": [20.0, 1500.0],
          "left": {
            "polarity": 1,
            "gain_db": 0.0,
            "delay_samples": 0,
            "biquads": [{"b0": 1.0, "b1": 0.0, "b2": 0.0,
                          "a0": 1.0, "a1": 0.0, "a2": 0.0}],
            "fir": []
          },
          "right": { ... same shape ... },
          "crosstalk": {"lr_db": null, "rl_db": null, "compensated": false},
          "sensitivity": {"relative_lr_db": 0.0,
                          "absolute_calibrated": false}
        }
      ]
    }

Validation is deliberately strict: every constraint is checked and invalid
profiles are rejected, never clamped.  Frequency responses are evaluated on
the unit circle with :mod:`cmath`/``math`` in the 48 kHz host domain.

Storage security contract
-------------------------
``ProfileStore`` keeps one JSON file per device key (``<device_key>.json``) in
a ``0700`` directory.  Files are written atomically (same-directory temporary
file + ``os.replace``) with mode ``0600``, are capped at 256 KiB, reject
``NaN``/``Infinity`` and unknown keys, and never contain raw controller
identifiers.  Any corrupt/invalid file is quarantined as ``.corrupt[.N]``
(never partially loaded, never deleted beyond recovery) and the load returns an
empty :class:`LoadResult` plus an error status.
"""
from __future__ import annotations

import cmath
import dataclasses
import errno
import json
import math
import os
import re
import secrets
import stat
import threading
from collections.abc import Mapping

from .actuator_limits import (
    DEFAULT_CONFIG_MAX_BOOST_DB,
    DEFAULT_HEADROOM_DB,
    HARD_MAX_BOOST_DB,
    MAX_BIQUADS_BT,
    MAX_BIQUADS_USB,
    MAX_CONFIG_BOOST_DB,
    MAX_CONFIG_HEADROOM_DB,
    MAX_DELAY_SAMPLES,
    MAX_FIR_TAPS,
    MAX_GAIN_DB,
    MIN_GAIN_DB,
    POLE_LIMIT,
    SAMPLE_RATE,
)

SCHEMA_VERSION = 1
MAX_FILE_BYTES = 256 * 1024
MAX_PROFILES = 8
MAX_ATTENUATION_DB = 24.0
MIN_BAND_HZ = 20.0
USB_MAX_BAND_HZ = 1500.0
BT_MAX_BAND_HZ = 1000.0
BT_Q_LIMIT = 2.0
BT_HIGH_CHECK_HZ = 1000.0
BT_HIGH_END_HZ = 24000.0
MIN_CROSSTALK_DB = -60.0
MAX_CROSSTALK_DB = 0.0

TRANSPORT_USB = 'usb'
TRANSPORT_BT = 'bt'
TRANSPORT_BT_BRIDGE_VIRTUAL_USB = 'bt_bridge_virtual_usb'
TRANSPORTS = (
    TRANSPORT_USB,
    TRANSPORT_BT,
    TRANSPORT_BT_BRIDGE_VIRTUAL_USB,
)
BT_TRANSPORTS = (TRANSPORT_BT, TRANSPORT_BT_BRIDGE_VIRTUAL_USB)
MODELS = ('DualSense', 'DualSense Edge')
PROVENANCE_KINDS = ('synthetic', 'external_wav')

_USABLE_FIRMWARE_SOURCES = (
    'usb_live_0x20',
    'bridge_live_0x20',
    'bridge_local_0x20',
)
try:  # Reuse the canonical ADR-0012 mapping when available.
    from .device_identity import USABLE_FIRMWARE_SOURCES as _USABLE_SOURCES
    if _USABLE_SOURCES:
        _USABLE_FIRMWARE_SOURCES = tuple(_USABLE_SOURCES)
except Exception:  # pragma: no cover - defensive fallback for standalone use
    pass

_HEX32_RE = re.compile(r'[0-9a-f]{32}\Z')
_HEX64_RE = re.compile(r'[0-9a-f]{64}\Z')
_PROFILE_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z')
_BIQUAD_TYPE_RE = re.compile(r'[a-z][a-z0-9_]{0,31}\Z')
_BIQUAD_KEYS = ('b0', 'b1', 'b2', 'a0', 'a1', 'a2')
_BIQUAD_OPTIONAL = ('q', 'type')
_PROFILE_CHANNEL_KEYS = ('left', 'right')
_RESPONSE_TOL_DB = 1e-6
_BT_HIGH_TOL_DB = 0.01
_BT_Q_REPORT_REL_TOL = 0.20
_BT_Q_REPORT_ABS_TOL = 0.05
NYQUIST_HZ = SAMPLE_RATE / 2.0
_FULL_BAND_LINEAR_STEP_HZ = 10.0
_FULL_BAND_LOG_POINTS = 1025
_ROOT_SCAN_SPAN = 24.0
_ROOT_SCAN_STEPS = 64
_PRIVATE_DIR_MODE = 0o700
_PRIVATE_FILE_MODE = 0o600
_O_DIRECTORY = getattr(os, 'O_DIRECTORY', 0)
_O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_O_CLOEXEC = getattr(os, 'O_CLOEXEC', 0)
_TEMP_ATTEMPTS = 32


class ProfileValidationError(ValueError):
    """Raised when a schema/profile constraint is violated.

    ``code`` is a stable machine-readable reason such as
    ``unsupported_crosstalk_compensation``; the string form always contains
    the code so callers logging exceptions see it too.
    """

    def __init__(self, code, message=''):
        self.code = str(code)
        self.detail = str(message or '')
        if self.detail:
            super().__init__(f'{self.code}: {self.detail}')
        else:
            super().__init__(self.code)


def _fail(code, message=''):
    raise ProfileValidationError(code, message)


def _is_real(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _finite_number(value, name):
    if not _is_real(value):
        _fail('invalid_number', f'{name} must be a finite number')
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        _fail('invalid_number', f'{name} must be a finite number')
    if not math.isfinite(number):
        _fail('invalid_number', f'{name} must be finite')
    return number


def _strict_bool(value, name):
    if not isinstance(value, bool):
        _fail('invalid_boolean', f'{name} must be a boolean')
    return value


def _integer_value(value, name):
    if isinstance(value, bool):
        _fail('invalid_integer', f'{name} must be an integer')
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    _fail('invalid_integer', f'{name} must be an integer')


def _check_keys(obj, required, optional, context):
    if not isinstance(obj, Mapping):
        _fail('invalid_type', f'{context} must be an object')
    allowed = set(required) | set(optional)
    unknown = [key for key in obj if not isinstance(key, str) or key not in allowed]
    if unknown:
        _fail('unknown_field', f'{context}: unknown fields {unknown!r}')
    missing = [key for key in required if key not in obj]
    if missing:
        _fail('missing_field', f'{context}: missing fields {missing!r}')


# ---------------------------------------------------------------------------
# Basic helpers and configuration limits
# ---------------------------------------------------------------------------
def is_bt_transport(transport):
    return transport in BT_TRANSPORTS


def transport_allowed_band(transport):
    if transport not in TRANSPORTS:
        raise ValueError(f'unknown transport: {transport!r}')
    if is_bt_transport(transport):
        return (MIN_BAND_HZ, BT_MAX_BAND_HZ)
    return (MIN_BAND_HZ, USB_MAX_BAND_HZ)


def transport_matches(profile_transport, identity_transport):
    """Return whether a profile transport serves an identity transport."""
    if identity_transport == TRANSPORT_USB:
        return profile_transport == TRANSPORT_USB
    if identity_transport == TRANSPORT_BT:
        return profile_transport == TRANSPORT_BT
    if identity_transport == TRANSPORT_BT_BRIDGE_VIRTUAL_USB:
        return profile_transport in BT_TRANSPORTS
    return False


def _configured_limits():
    try:
        from .config import OPT_IN_DEFAULTS
        config_max = float(OPT_IN_DEFAULTS.get(
            'haptic_compensation_max_boost_db',
            DEFAULT_CONFIG_MAX_BOOST_DB))
        headroom = float(OPT_IN_DEFAULTS.get(
            'haptic_compensation_headroom_db', DEFAULT_HEADROOM_DB))
        if not (math.isfinite(config_max) and math.isfinite(headroom)):
            raise ValueError('non-finite config default')
        return config_max, headroom
    except Exception:
        return DEFAULT_CONFIG_MAX_BOOST_DB, DEFAULT_HEADROOM_DB


def _limit_value(value, name, code):
    number = _finite_number(value, name)
    if number < 0.0 or number > MAX_CONFIG_BOOST_DB:
        upper = (MAX_CONFIG_HEADROOM_DB if code == 'headroom_out_of_range'
                 else MAX_CONFIG_BOOST_DB)
        _fail(code, f'{name} must be in [0, {upper}]')
    return number


def _resolve_limits(max_boost_db=None, headroom_db=None):
    """Resolve and strictly validate configuration limit overrides."""
    if max_boost_db is None or headroom_db is None:
        config_default, headroom_default = _configured_limits()
        if max_boost_db is None:
            max_boost_db = config_default
        if headroom_db is None:
            headroom_db = headroom_default
    config_max = _limit_value(max_boost_db, 'max_boost_db',
                              'max_boost_out_of_range')
    headroom = _limit_value(headroom_db, 'headroom_db',
                            'headroom_out_of_range')
    return config_max, headroom


def effective_max_boost_db(profile_max_boost_db, config_max_boost_db=None,
                           headroom_db=None):
    """Return the maximum permitted response boost in dB.

    ``min(config_max_boost_db, profile_max_boost_db, 6.0) - headroom_db``
    exactly as frozen by ADR-0018; no clamping is applied.  Invalid limits
    (negative headroom, out-of-range boost caps) are rejected instead of
    silently amplifying the effective ceiling.
    """
    profile_max = _limit_value(profile_max_boost_db, 'profile.max_boost_db',
                               'max_boost_out_of_range')
    config_max, headroom = _resolve_limits(config_max_boost_db, headroom_db)
    return min(config_max, profile_max, HARD_MAX_BOOST_DB) - headroom


# ---------------------------------------------------------------------------
# Frequency response (standard library, unit circle)
# ---------------------------------------------------------------------------
def _log_freqs(lo, hi, count):
    if hi <= lo or count <= 1:
        return [float(lo)]
    ratio = float(hi) / float(lo)
    step = 1.0 / float(count - 1)
    return [float(lo) * (ratio ** (index * step)) for index in range(count)]


def _angle_to_frequency(angle):
    """Map a z-plane angle (radians) onto the 0..Nyquist frequency band."""
    wrapped = abs(float(angle)) % (2.0 * math.pi)
    if wrapped > math.pi:
        wrapped = 2.0 * math.pi - wrapped
    return wrapped * SAMPLE_RATE / (2.0 * math.pi)


def _full_band_freq_grid():
    """Return a dense 20 Hz..Nyquist grid (log + 10 Hz linear samples)."""
    freqs = set(_log_freqs(MIN_BAND_HZ, NYQUIST_HZ, _FULL_BAND_LOG_POINTS))
    freqs.update([MIN_BAND_HZ, NYQUIST_HZ, 100.0, 500.0, 1000.0, 1400.0])
    steps = int(math.floor(
        (NYQUIST_HZ - MIN_BAND_HZ) / _FULL_BAND_LINEAR_STEP_HZ))
    for index in range(steps + 1):
        freq = MIN_BAND_HZ + index * _FULL_BAND_LINEAR_STEP_HZ
        if freq <= NYQUIST_HZ:
            freqs.add(freq)
    return sorted(set(freqs))


def _quadratic_roots(c0, c1, c2):
    scale = max(abs(c0), abs(c1), abs(c2))
    if not math.isfinite(scale) or scale == 0.0:
        return ()
    if abs(c0) <= 1e-15 * scale:
        if abs(c1) <= 1e-15 * scale:
            return ()
        return (-c2 / c1,)
    discriminant = c1 * c1 - 4.0 * c0 * c2
    root = cmath.sqrt(discriminant)
    return ((-c1 + root) / (2.0 * c0), (-c1 - root) / (2.0 * c0))


def _channel_root_frequencies(channel):
    """Collect frequencies around every biquad pole/zero angle.

    A high-Q biquad pole at radius ``r`` has a feature width controlled by
    ``1 - r``.  Sampling at the exact pole/zero angle plus offsets scaled by
    ``1 - r`` guarantees narrow peaks/notches cannot hide between grid points.
    """
    freqs = set()
    for biquad in channel.get('biquads', []) or []:
        roots = list(_quadratic_roots(1.0, biquad.get('a1', 0.0),
                                      biquad.get('a2', 0.0)))
        roots.extend(_quadratic_roots(biquad.get('b0', 0.0),
                                      biquad.get('b1', 0.0),
                                      biquad.get('b2', 0.0)))
        for root in roots:
            if not (isinstance(root, complex) or isinstance(root, (int, float))):
                continue
            if not (math.isfinite(root.real) and math.isfinite(root.imag)):
                continue
            radius = abs(root)
            if not math.isfinite(radius):
                continue
            theta = abs(cmath.phase(complex(root)))
            scale = abs(1.0 - radius)
            if radius >= 0.25 and scale < 0.5:
                span = _ROOT_SCAN_SPAN * max(scale, 1e-12)
                offsets = [0.0]
                for index in range(1, _ROOT_SCAN_STEPS + 1):
                    delta = span * (index / float(_ROOT_SCAN_STEPS))
                    offsets.append(delta)
                    offsets.append(-delta)
                for delta in offsets:
                    freq = _angle_to_frequency(theta + delta)
                    if MIN_BAND_HZ <= freq <= NYQUIST_HZ:
                        freqs.add(freq)
            else:
                freq = _angle_to_frequency(theta)
                if MIN_BAND_HZ <= freq <= NYQUIST_HZ:
                    freqs.add(freq)
    return freqs


def _biquad_magnitude_factor(biquad, z1):
    b0 = biquad['b0']
    b1 = biquad['b1']
    b2 = biquad['b2']
    a1 = biquad['a1']
    a2 = biquad['a2']
    numerator = b0 + z1 * (b1 + z1 * b2)
    denominator = 1.0 + z1 * (a1 + z1 * a2)
    return numerator, denominator


def channel_response_db(channel, freqs_hz, sample_rate=SAMPLE_RATE):
    """Return ``20*log10(|H|)`` dB for a normalized channel on the unit circle."""
    if isinstance(sample_rate, bool) or not _is_real(sample_rate) or sample_rate <= 0:
        raise ValueError('sample_rate must be a positive number')
    gain_db = _finite_number(channel.get('gain_db', 0.0), 'gain_db')
    gain = 10.0 ** (gain_db / 20.0)
    biquads = channel.get('biquads', []) or []
    taps = channel.get('fir', []) or []
    values = []
    for raw_freq in freqs_hz:
        freq = float(raw_freq)
        if not math.isfinite(freq):
            _fail('invalid_frequency', 'frequency must be finite')
        omega = 2.0 * math.pi * freq / float(sample_rate)
        z1 = complex(math.cos(omega), -math.sin(omega))
        numerator = complex(1.0, 0.0)
        denominator = complex(1.0, 0.0)
        for biquad in biquads:
            num_factor, den_factor = _biquad_magnitude_factor(biquad, z1)
            numerator *= num_factor
            denominator *= den_factor
        if taps:
            fir = complex(0.0, 0.0)
            for coefficient in reversed(taps):
                fir = fir * z1 + coefficient
            numerator *= fir
        if abs(denominator) < 1e-300 or abs(numerator) < 1e-300:
            if abs(numerator) < 1e-300 and abs(denominator) < 1e-300:
                _fail('nonfinite_response', 'ambiguous zero response')
            db = -600.0 if abs(numerator) < 1e-300 else 600.0
        else:
            magnitude = abs(numerator / denominator) * gain
            if not math.isfinite(magnitude) or magnitude <= 0.0:
                _fail('nonfinite_response', 'frequency response is not finite')
            db = 20.0 * math.log10(magnitude)
            if not math.isfinite(db):
                _fail('nonfinite_response', 'frequency response is not finite')
        values.append(db)
    return values


def profile_response_db(profile, channel='left', freqs_hz=(),
                        sample_rate=SAMPLE_RATE):
    """Convenience wrapper: response of ``'left'``/``'right'`` in a profile."""
    if not isinstance(profile, Mapping):
        _fail('invalid_type', 'profile must be an object')
    side = channel
    raw_channel = profile.get(side)
    if raw_channel is None and isinstance(profile.get('channels'), Mapping):
        raw_channel = profile['channels'].get(side)
    if not isinstance(raw_channel, Mapping):
        _fail('missing_field', f'profile has no {side!r} channel')
    normalized = _normalize_channel(raw_channel, f'profile.{side}', 'usb')
    return channel_response_db(normalized, freqs_hz, sample_rate)


# ---------------------------------------------------------------------------
# Schema validation
# ---------------------------------------------------------------------------
def _normalize_provenance(raw):
    required = ('kind', 'absolute_calibrated', 'research_pending')
    _check_keys(raw, required, (), 'provenance')
    kind = raw['kind']
    if not isinstance(kind, str) or kind not in PROVENANCE_KINDS:
        _fail('invalid_provenance_kind',
              f"provenance.kind must be one of {PROVENANCE_KINDS!r}")
    absolute = _strict_bool(raw['absolute_calibrated'],
                            'provenance.absolute_calibrated')
    pending = _strict_bool(raw['research_pending'],
                           'provenance.research_pending')
    return {
        'kind': kind,
        'absolute_calibrated': absolute,
        'research_pending': pending,
    }


def _derive_q_from_coeffs(a1, a2):
    """Estimate an RBJ-style Q from biquad denominator coefficients.

    Only used for BT Q<=2 validation when a biquad omits an explicit ``q``
    field.  A complex pole pair radius r satisfies ``r**2 == a2``; the RBJ
    relation ``Q = sin(w0) * (1 + r**2) / (2 * (1 - r**2))`` with
    ``cos(w0) = -a1 / (1 + r**2)`` is then evaluated conservatively.
    """
    discriminant = a1 * a1 - 4.0 * a2
    if discriminant >= 0.0:
        return 0.0
    r2 = a2
    if r2 <= 0.0:
        return 0.0
    denominator = 1.0 - r2
    if denominator <= 0.0:
        return float('inf')
    cos_w0 = -a1 / (1.0 + r2)
    cos_w0 = max(-1.0, min(1.0, cos_w0))
    sin_w0 = math.sqrt(max(0.0, 1.0 - cos_w0 * cos_w0))
    return sin_w0 * (1.0 + r2) / (2.0 * denominator)


def _normalize_biquad(raw, context, transport):
    q_value = None
    type_value = None
    if isinstance(raw, Mapping):
        allowed = set(_BIQUAD_KEYS) | set(_BIQUAD_OPTIONAL)
        unknown = [key for key in raw
                   if not isinstance(key, str) or key not in allowed]
        if unknown:
            _fail('unknown_field', f'{context}: unknown fields {unknown!r}')
        missing = [key for key in _BIQUAD_KEYS if key not in raw]
        if missing:
            _fail('missing_field', f'{context}: missing fields {missing!r}')
        coeffs = {key: _finite_number(raw[key], f'{context}.{key}')
                  for key in _BIQUAD_KEYS}
        if 'q' in raw:
            q_value = _finite_number(raw['q'], f'{context}.q')
            if q_value <= 0.0:
                _fail('invalid_biquad_q', f'{context}.q must be > 0')
        if 'type' in raw and raw['type'] is not None:
            if (not isinstance(raw['type'], str)
                    or not _BIQUAD_TYPE_RE.fullmatch(raw['type'])):
                _fail('invalid_biquad_type',
                      f'{context}.type must match {_BIQUAD_TYPE_RE.pattern}')
            type_value = raw['type']
    elif isinstance(raw, (list, tuple)):
        if len(raw) != 6:
            _fail('invalid_biquad',
                  f'{context} must have 6 coefficients')
        coeffs = {key: _finite_number(value, f'{context}.{key}')
                  for key, value in zip(_BIQUAD_KEYS, raw)}
    else:
        _fail('invalid_biquad', f'{context} must be an object or coefficient list')

    a0 = coeffs['a0']
    if abs(a0 - 1.0) > 1e-12:
        _fail('invalid_biquad_a0', f'{context}.a0 must be 1 (got {a0!r})')
    coeffs['a0'] = 1.0
    a1 = coeffs['a1']
    a2 = coeffs['a2']
    discriminant = a1 * a1 - 4.0 * a2
    root = cmath.sqrt(discriminant)
    roots = ((-a1 + root) / 2.0, (-a1 - root) / 2.0)
    for pole in roots:
        magnitude = abs(pole)
        if not math.isfinite(magnitude) or magnitude >= POLE_LIMIT:
            _fail('unstable_biquad',
                  f'{context}: pole magnitude {magnitude:.9g} must be < {POLE_LIMIT}')
    if is_bt_transport(transport):
        # Always derive effective Q from the actual denominator coefficients.
        # A self-reported ``q`` is never trusted to bypass the BT Q limit;
        # when present it must agree with the derived value.
        q_effective = _derive_q_from_coeffs(a1, a2)
        if not math.isfinite(q_effective) or q_effective > BT_Q_LIMIT + 1e-9:
            _fail('bt_q_exceeds_limit',
                  f'{context}: derived Q {q_effective:.6g} exceeds BT limit '
                  f'{BT_Q_LIMIT}')
        if q_value is not None:
            tolerance = max(
                _BT_Q_REPORT_ABS_TOL,
                _BT_Q_REPORT_REL_TOL * max(q_effective, q_value))
            if abs(q_effective - q_value) > tolerance:
                _fail('bt_q_mismatch',
                      f'{context}: reported Q {q_value:.6g} does not match '
                      f'derived Q {q_effective:.6g}')
    normalized = {key: coeffs[key] for key in _BIQUAD_KEYS}
    normalized['a0'] = 1.0
    if q_value is not None:
        normalized['q'] = q_value
    if type_value is not None:
        normalized['type'] = type_value
    return normalized


def _normalize_channel(raw, context, transport):
    required = ('polarity', 'gain_db', 'delay_samples')
    optional = ('biquads', 'biquad', 'fir', 'fir_taps')
    _check_keys(raw, required, optional, context)

    polarity = _finite_number(raw['polarity'], f'{context}.polarity')
    if polarity not in (-1.0, 1.0):
        _fail('invalid_polarity', f'{context}.polarity must be +1 or -1')
    gain_db = _finite_number(raw['gain_db'], f'{context}.gain_db')
    if gain_db < MIN_GAIN_DB or gain_db > MAX_GAIN_DB:
        _fail('gain_out_of_range',
              f'{context}.gain_db must be in [{MIN_GAIN_DB}, {MAX_GAIN_DB}]')
    delay = _integer_value(raw['delay_samples'], f'{context}.delay_samples')
    if delay < 0 or delay > MAX_DELAY_SAMPLES:
        _fail('delay_out_of_range',
              f'{context}.delay_samples must be in [0, {MAX_DELAY_SAMPLES}]')

    if 'biquads' in raw and 'biquad' in raw:
        _fail('duplicate_field', f'{context}: biquads/biquad both present')
    biquads_raw = raw.get('biquads', raw.get('biquad', []))
    if not isinstance(biquads_raw, list):
        _fail('invalid_biquads', f'{context}.biquads must be a list')
    max_biquads = MAX_BIQUADS_BT if is_bt_transport(transport) else MAX_BIQUADS_USB
    if len(biquads_raw) > max_biquads:
        _fail('too_many_biquads',
              f'{context}: {len(biquads_raw)} biquads exceed limit {max_biquads}')
    biquads = [
        _normalize_biquad(item, f'{context}.biquads[{index}]', transport)
        for index, item in enumerate(biquads_raw)
    ]

    if 'fir' in raw and 'fir_taps' in raw:
        _fail('duplicate_field', f'{context}: fir/fir_taps both present')
    fir_raw = raw.get('fir', raw.get('fir_taps', []))
    if not isinstance(fir_raw, list):
        _fail('invalid_fir', f'{context}.fir must be a list')
    if is_bt_transport(transport) and fir_raw:
        _fail('fir_not_allowed_for_bt',
              f'{context}: FIR coefficients are not allowed for BT profiles')
    if len(fir_raw) > MAX_FIR_TAPS:
        _fail('too_many_fir_taps',
              f'{context}: {len(fir_raw)} FIR taps exceed limit {MAX_FIR_TAPS}')
    fir = [_finite_number(item, f'{context}.fir[{index}]')
           for index, item in enumerate(fir_raw)]

    return {
        'polarity': int(polarity),
        'gain_db': gain_db,
        'delay_samples': delay,
        'biquads': biquads,
        'fir': fir,
    }


def _validate_profile(raw, *, transport, provenance, config_max_boost_db,
                      headroom_db, external_evidence):
    if not isinstance(raw, Mapping):
        _fail('invalid_profile', 'profile must be an object')
    required = ('profile_id', 'max_boost_db')
    optional = (
        'max_cut_db', 'max_attenuation_db',
        'band_hz', 'band', 'frequency_band_hz',
        'left', 'right', 'channels',
        'crosstalk', 'sensitivity', 'absolute_calibrated',
    )
    allowed = set(required) | set(optional)
    unknown = [key for key in raw
               if not isinstance(key, str) or key not in allowed]
    if unknown:
        _fail('unknown_field', f'profile: unknown fields {unknown!r}')
    missing = [key for key in required if key not in raw]
    if missing:
        _fail('missing_field', f'profile: missing fields {missing!r}')

    profile_id = raw['profile_id']
    if not isinstance(profile_id, str) or not _PROFILE_ID_RE.fullmatch(profile_id):
        _fail('invalid_profile_id',
              'profile_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}')

    max_boost = _finite_number(raw['max_boost_db'], 'profile.max_boost_db')
    if max_boost < 0.0 or max_boost > 12.0:
        _fail('max_boost_out_of_range',
              'profile.max_boost_db must be in [0, 12]')

    cut_keys = [key for key in ('max_cut_db', 'max_attenuation_db')
                if key in raw]
    if len(cut_keys) > 1:
        _fail('duplicate_field', 'profile: max_cut_db/max_attenuation_db both present')
    max_cut = (24.0 if not cut_keys else
               _finite_number(raw[cut_keys[0]], 'profile.max_cut_db'))
    if max_cut < 0.0 or max_cut > MAX_ATTENUATION_DB:
        _fail('max_cut_out_of_range',
              f'profile.max_cut_db must be in [0, {MAX_ATTENUATION_DB}]')

    band_allowed = transport_allowed_band(transport)
    band_keys = [key for key in ('band_hz', 'band', 'frequency_band_hz')
                 if key in raw]
    if len(band_keys) > 1:
        _fail('duplicate_field', 'profile: multiple band fields present')
    if band_keys:
        band_raw = raw[band_keys[0]]
        if (not isinstance(band_raw, (list, tuple)) or len(band_raw) != 2):
            _fail('invalid_band', 'profile.band_hz must be [low_hz, high_hz]')
        band_lo = _finite_number(band_raw[0], 'profile.band_hz[0]')
        band_hi = _finite_number(band_raw[1], 'profile.band_hz[1]')
        if not (band_lo < band_hi):
            _fail('invalid_band', 'profile.band_hz low must be below high')
        if band_lo < band_allowed[0] or band_hi > band_allowed[1]:
            _fail('band_out_of_range',
                  f'profile band must be within [{band_allowed[0]}, {band_allowed[1]}] Hz for {transport}')
    else:
        band_lo, band_hi = band_allowed

    has_channels = 'channels' in raw
    has_flat = 'left' in raw or 'right' in raw
    if has_channels and has_flat:
        _fail('invalid_channels',
              'profile must use either channels or left/right, not both')
    if has_channels:
        channels_raw = raw['channels']
        if not isinstance(channels_raw, Mapping):
            _fail('invalid_channels', 'profile.channels must be an object')
        unknown_channels = [key for key in channels_raw if key not in ('left', 'right')]
        if unknown_channels:
            _fail('unknown_field',
                  f'profile.channels: unknown fields {unknown_channels!r}')
        if 'left' not in channels_raw or 'right' not in channels_raw:
            _fail('missing_field', 'profile.channels needs left and right')
        left_raw = channels_raw['left']
        right_raw = channels_raw['right']
    else:
        if 'left' not in raw or 'right' not in raw:
            _fail('missing_field', 'profile needs left and right channels')
        left_raw = raw['left']
        right_raw = raw['right']

    left = _normalize_channel(left_raw, 'profile.left', transport)
    right = _normalize_channel(right_raw, 'profile.right', transport)

    crosstalk_raw = raw.get('crosstalk', {})
    if not isinstance(crosstalk_raw, Mapping):
        _fail('invalid_crosstalk', 'profile.crosstalk must be an object')
    unknown_ct = [key for key in crosstalk_raw
                  if key not in ('lr_db', 'rl_db', 'compensated')]
    if unknown_ct:
        _fail('unknown_field',
              f'profile.crosstalk: unknown fields {unknown_ct!r}')

    compensated = _strict_bool(crosstalk_raw.get('compensated', False),
                               'profile.crosstalk.compensated')
    if compensated:
        _fail('unsupported_crosstalk_compensation',
              'crosstalk compensation is not supported in schema 1')

    def _crosstalk_value(value, name):
        if value is None:
            return None
        number = _finite_number(value, f'profile.crosstalk.{name}')
        if number < MIN_CROSSTALK_DB or number > MAX_CROSSTALK_DB:
            _fail('invalid_crosstalk',
                  f'profile.crosstalk.{name} must be null or in [{MIN_CROSSTALK_DB}, {MAX_CROSSTALK_DB}]')
        return number

    lr_db = _crosstalk_value(crosstalk_raw.get('lr_db'), 'lr_db')
    rl_db = _crosstalk_value(crosstalk_raw.get('rl_db'), 'rl_db')

    sensitivity_raw = raw.get('sensitivity', {})
    if not isinstance(sensitivity_raw, Mapping):
        _fail('invalid_sensitivity', 'profile.sensitivity must be an object')
    unknown_sens = [key for key in sensitivity_raw
                    if key not in ('relative_lr_db', 'relative_db',
                                   'absolute_calibrated')]
    if unknown_sens:
        _fail('unknown_field',
              f'profile.sensitivity: unknown fields {unknown_sens!r}')
    if 'relative_lr_db' in sensitivity_raw and 'relative_db' in sensitivity_raw:
        _fail('duplicate_field', 'profile.sensitivity: relative fields both present')
    if 'relative_lr_db' in sensitivity_raw:
        relative_lr = _finite_number(sensitivity_raw['relative_lr_db'],
                                     'profile.sensitivity.relative_lr_db')
    elif 'relative_db' in sensitivity_raw:
        relative_lr = _finite_number(sensitivity_raw['relative_db'],
                                     'profile.sensitivity.relative_db')
    else:
        relative_lr = 0.0
    if relative_lr < -60.0 or relative_lr > 60.0:
        _fail('invalid_sensitivity',
              'profile.sensitivity.relative_lr_db must be in [-60, 60]')
    absolute_calibrated = _strict_bool(
        sensitivity_raw.get('absolute_calibrated', False),
        'profile.sensitivity.absolute_calibrated')
    if 'absolute_calibrated' in raw:
        profile_absolute = _strict_bool(raw['absolute_calibrated'],
                                        'profile.absolute_calibrated')
        if ('absolute_calibrated' in sensitivity_raw
                and profile_absolute != absolute_calibrated):
            _fail('conflicting_absolute_calibrated',
                  'profile and sensitivity absolute_calibrated disagree')
        absolute_calibrated = profile_absolute
    if absolute_calibrated:
        if not provenance['absolute_calibrated']:
            _fail('absolute_calibration_unsupported',
                  'absolute_calibrated requires provenance.absolute_calibrated=true')
        if not external_evidence:
            _fail('absolute_calibration_requires_external_evidence',
                  'absolute_calibrated requires external_evidence=true')

    limit = effective_max_boost_db(max_boost, config_max_boost_db, headroom_db)
    allowed_cut = min(MAX_ATTENUATION_DB, max_cut)
    base_grid = _full_band_freq_grid()
    for side, channel in (('left', left), ('right', right)):
        grid = sorted(set(base_grid) | _channel_root_frequencies(channel))
        responses = channel_response_db(channel, grid)
        peak = max(responses)
        trough = min(responses)
        if peak > limit + _RESPONSE_TOL_DB:
            _fail('boost_exceeds_limit',
                  f'profile.{side} maximum boost {peak:.3f} dB exceeds {limit:.3f} dB')
        if trough < -allowed_cut - _RESPONSE_TOL_DB:
            _fail('cut_exceeds_limit',
                  f'profile.{side} maximum cut {-trough:.3f} dB exceeds {allowed_cut:.3f} dB')
        if is_bt_transport(transport):
            reference = channel_response_db(channel, [BT_HIGH_CHECK_HZ])[0]
            for freq, value in zip(grid, responses):
                if freq <= BT_HIGH_CHECK_HZ + 1e-9:
                    continue
                if value > 0.0 + _BT_HIGH_TOL_DB:
                    _fail('bt_high_frequency_boost',
                          f'profile.{side} response {value:.4f} dB > 0 dB above 1 kHz at {freq:.1f} Hz')
                if (freq >= BT_HIGH_CHECK_HZ + 400.0 - 1e-9
                        and value > reference + _BT_HIGH_TOL_DB):
                    _fail('bt_high_frequency_relative_boost',
                          f'profile.{side} response at {freq:.1f} Hz exceeds 1 kHz reference by {value - reference:.4f} dB')

    return {
        'profile_id': profile_id,
        'max_boost_db': max_boost,
        'max_cut_db': max_cut,
        'band_hz': [band_lo, band_hi],
        'left': left,
        'right': right,
        'crosstalk': {
            'lr_db': lr_db,
            'rl_db': rl_db,
            'compensated': False,
        },
        'sensitivity': {
            'relative_lr_db': relative_lr,
            'absolute_calibrated': absolute_calibrated,
        },
    }


def _validate_document(document, *, max_boost_db=None, headroom_db=None,
                       external_evidence=False):
    if not isinstance(document, Mapping):
        _fail('invalid_document', 'document must be an object')
    required = ('schema', 'controller_key', 'model', 'transport',
                'firmware_fingerprint', 'provenance', 'profiles')
    _check_keys(document, required, (), 'document')
    schema = document['schema']
    if isinstance(schema, bool) or not isinstance(schema, int):
        _fail('unsupported_schema', 'schema must be integer 1')
    if schema != SCHEMA_VERSION:
        _fail('unsupported_schema',
              f'schema must be {SCHEMA_VERSION} (got {schema!r})')
    controller_key = document['controller_key']
    if not isinstance(controller_key, str) or not _HEX32_RE.fullmatch(controller_key):
        _fail('invalid_controller_key',
              'controller_key must be 32 lowercase hex characters')
    model = document['model']
    if not isinstance(model, str) or model not in MODELS:
        _fail('invalid_model', f'model must be one of {MODELS!r}')
    transport = document['transport']
    if not isinstance(transport, str) or transport not in TRANSPORTS:
        _fail('invalid_transport', f'transport must be one of {TRANSPORTS!r}')
    firmware_fingerprint = document['firmware_fingerprint']
    if not isinstance(firmware_fingerprint, str):
        _fail('invalid_firmware_fingerprint',
              'firmware_fingerprint must be a string')
    if firmware_fingerprint and not _HEX64_RE.fullmatch(firmware_fingerprint):
        _fail('invalid_firmware_fingerprint',
              'firmware_fingerprint must be empty or 64 lowercase hex characters')
    provenance = _normalize_provenance(document['provenance'])
    if provenance['absolute_calibrated'] and not external_evidence:
        _fail('absolute_calibration_requires_external_evidence',
              'provenance.absolute_calibrated requires external_evidence=true')
    profiles_raw = document['profiles']
    if not isinstance(profiles_raw, list):
        _fail('invalid_profiles', 'profiles must be a list')
    if len(profiles_raw) > MAX_PROFILES:
        _fail('too_many_profiles',
              f'profiles count {len(profiles_raw)} exceeds {MAX_PROFILES}')

    max_boost_db, headroom_db = _resolve_limits(max_boost_db, headroom_db)

    seen_ids = set()
    profiles = []
    for index, raw_profile in enumerate(profiles_raw):
        profile = _validate_profile(
            raw_profile, transport=transport, provenance=provenance,
            config_max_boost_db=max_boost_db, headroom_db=headroom_db,
            external_evidence=external_evidence)
        profile_id = profile['profile_id']
        if profile_id in seen_ids:
            _fail('duplicate_profile_id',
                  f'duplicate profile_id {profile_id!r}')
        seen_ids.add(profile_id)
        profiles.append(profile)

    return {
        'schema': SCHEMA_VERSION,
        'controller_key': controller_key,
        'model': model,
        'transport': transport,
        'firmware_fingerprint': firmware_fingerprint,
        'provenance': provenance,
        'profiles': profiles,
    }


def validate_document(document, *, max_boost_db=None, headroom_db=None,
                      external_evidence=False):
    """Validate and return a normalized schema-1 document.

    Unknown keys, non-finite numbers and every profile constraint are
    rejected with :class:`ProfileValidationError`; values are never clamped.
    """
    return _validate_document(
        document, max_boost_db=max_boost_db, headroom_db=headroom_db,
        external_evidence=external_evidence)


def validate_profile(profile, *, transport, provenance,
                     max_boost_db=None, headroom_db=None,
                     external_evidence=False):
    """Validate one profile object within a transport/provenance context."""
    if transport not in TRANSPORTS:
        _fail('invalid_transport', f'transport must be one of {TRANSPORTS!r}')
    prov = _normalize_provenance(provenance)
    if prov['absolute_calibrated'] and not external_evidence:
        _fail('absolute_calibration_requires_external_evidence',
              'provenance.absolute_calibrated requires external_evidence=true')
    max_boost_db, headroom_db = _resolve_limits(max_boost_db, headroom_db)
    return _validate_profile(
        profile, transport=transport, provenance=prov,
        config_max_boost_db=max_boost_db, headroom_db=headroom_db,
        external_evidence=external_evidence)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def default_profiles_dir():
    try:
        from .config import CONFIG_DIR
        return os.path.join(CONFIG_DIR, 'actuator_profiles')
    except Exception:
        base = os.environ.get('XDG_CONFIG_HOME')
        if not base or not os.path.isabs(base):
            base = os.path.join(os.path.expanduser('~'), '.config')
        return os.path.join(base, 'ds5hub-linux', 'actuator_profiles')


@dataclasses.dataclass(frozen=True)
class LoadResult:
    """Result of :meth:`ProfileStore.load`.

    A missing file yields ``reason='not_found'``; corrupt/invalid files yield
    an empty result with the failure code in ``reason`` and a message in
    ``error`` after the file was quarantined.  ``profiles`` is always a list
    (empty on failure).
    """

    device_key: str = ''
    document: dict | None = None
    profiles: list = dataclasses.field(default_factory=list)
    reason: str = 'ok'
    error: str = ''
    quarantined: str = ''

    @property
    def ok(self):
        return self.reason == 'ok' and self.document is not None

    @property
    def doc(self):
        return self.document

    @property
    def data(self):
        return self.document

    @property
    def status(self):
        if self.ok:
            return 'ok'
        if self.reason == 'not_found':
            return 'not_found'
        return 'error'

    @property
    def corrupt(self):
        return self.status == 'error'

    def __bool__(self):
        return self.ok

    def __len__(self):
        return len(self.profiles)

    def __iter__(self):
        return iter(self.profiles)

    def get(self, key, default=None):
        if isinstance(self.document, Mapping):
            return self.document.get(key, default)
        return default


@dataclasses.dataclass(frozen=True)
class Selection:
    """Profile selection outcome; ``profile`` is ``None`` on bypass."""

    profile: dict | None
    reason: str
    profile_id: str | None
    research_pending: bool = False

    @property
    def ok(self):
        return self.profile is not None

    def __bool__(self):
        return self.profile is not None

    def __iter__(self):
        yield self.profile
        yield self.reason
        yield self.profile_id
        yield self.research_pending

    def as_dict(self):
        return {
            'profile': self.profile,
            'reason': self.reason,
            'profile_id': self.profile_id,
            'research_pending': self.research_pending,
        }


class _JsonConstantError(ValueError):
    pass


def _reject_json_constant(value):
    raise _JsonConstantError(f'unsupported JSON constant: {value}')


def _no_duplicate_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'duplicate JSON key: {key!r}')
        obj[key] = value
    return obj


class ProfileStore:
    """Strict, atomic, privacy-preserving store for actuator profiles."""

    def __init__(self, directory=None, *, max_boost_db=None, headroom_db=None):
        if max_boost_db is not None:
            max_boost_db = _limit_value(max_boost_db, 'max_boost_db',
                                        'max_boost_out_of_range')
        if headroom_db is not None:
            headroom_db = _limit_value(headroom_db, 'headroom_db',
                                       'headroom_out_of_range')
        self.directory = (os.fspath(directory) if directory is not None
                          else default_profiles_dir())
        self._max_boost_override = max_boost_db
        self._headroom_override = headroom_db
        self._lock = threading.RLock()
        self._stats = {
            'directory': self.directory,
            'loads': 0,
            'saves': 0,
            'errors': 0,
            'quarantined': 0,
            'last_device_key': '',
            'last_status': 'ok',
            'last_reason': 'ok',
            'last_error': '',
            'last_quarantined': '',
        }
        # Best-effort eager directory initialization (0700).
        try:
            self._ensure_directory()
        except Exception:
            pass

    def __repr__(self):
        return f'<ProfileStore directory={self.directory!r}>'

    # -- limits / directory helpers --------------------------------------
    def _limits(self):
        return _resolve_limits(self._max_boost_override,
                               self._headroom_override)

    def _open_directory_fd(self):
        flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
        fd = os.open(self.directory, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(self.directory)
            if info.st_uid != os.geteuid():
                raise PermissionError('profile directory owner mismatch')
            if stat.S_IMODE(info.st_mode) != _PRIVATE_DIR_MODE:
                os.fchmod(fd, _PRIVATE_DIR_MODE)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        return fd

    def _ensure_directory(self):
        os.makedirs(self.directory, mode=_PRIVATE_DIR_MODE, exist_ok=True)
        fd = self._open_directory_fd()
        try:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    @staticmethod
    def _valid_key(device_key):
        return (isinstance(device_key, str)
                and _HEX32_RE.fullmatch(device_key) is not None)

    def _path_for(self, device_key):
        return os.path.join(self.directory, f'{device_key}.json')

    def _quarantine_in_dir(self, dir_fd, name):
        candidates = [f'{name}.corrupt']
        for index in range(1, 1024):
            candidates.append(f'{name}.corrupt.{index}')
        for target in candidates:
            try:
                os.stat(target, dir_fd=dir_fd, follow_symlinks=False)
                continue
            except FileNotFoundError:
                pass
            except OSError:
                continue
            try:
                os.rename(name, target, src_dir_fd=dir_fd,
                          dst_dir_fd=dir_fd)
            except FileNotFoundError:
                return ''
            except OSError:
                continue
            try:
                info = os.stat(target, dir_fd=dir_fd,
                               follow_symlinks=False)
                if not stat.S_ISLNK(info.st_mode):
                    os.chmod(target, _PRIVATE_FILE_MODE, dir_fd=dir_fd)
            except (OSError, NotImplementedError):
                pass
            return os.path.join(self.directory, target)
        return ''

    def _record_load(self, *, reason, error='', device_key='',
                     quarantined=''):
        self._stats['loads'] += 1
        self._stats['last_device_key'] = device_key
        self._stats['last_reason'] = reason
        self._stats['last_error'] = error
        if reason == 'not_found':
            self._stats['last_status'] = 'not_found'
        elif reason == 'ok':
            self._stats['last_status'] = 'ok'
        else:
            self._stats['last_status'] = 'error'
            self._stats['errors'] += 1
            if quarantined:
                self._stats['quarantined'] += 1
                self._stats['last_quarantined'] = quarantined

    def _record_save(self, *, ok, reason='ok', error=''):
        if ok:
            self._stats['saves'] += 1
            self._stats['last_status'] = 'ok'
            self._stats['last_reason'] = 'ok'
            self._stats['last_error'] = ''
        else:
            self._stats['last_status'] = 'error'
            self._stats['last_reason'] = reason
            self._stats['last_error'] = error
            self._stats['errors'] += 1

    # -- load -------------------------------------------------------------
    def load(self, device_key):
        with self._lock:
            if not self._valid_key(device_key):
                error = 'device_key must be 32 lowercase hex characters'
                self._record_load(reason='invalid_device_key', error=error)
                return LoadResult(
                    device_key='', document=None, profiles=[],
                    reason='invalid_device_key', error=error)
            key = device_key
            name = f'{key}.json'
            dir_fd = None
            fd = None

            def _finish(reason, error='', quarantined=''):
                self._record_load(reason=reason, error=error,
                                  device_key=key, quarantined=quarantined)
                return LoadResult(
                    device_key=key, document=None, profiles=[],
                    reason=reason, error=error, quarantined=quarantined)

            try:
                try:
                    self._ensure_directory()
                    dir_fd = self._open_directory_fd()
                except Exception as exc:
                    error = f'cannot prepare profile directory: {type(exc).__name__}'
                    return _finish('io_error', error)
                try:
                    info = os.stat(name, dir_fd=dir_fd,
                                   follow_symlinks=False)
                except FileNotFoundError:
                    return _finish('not_found')
                except OSError as exc:
                    error = f'cannot stat profile file: {type(exc).__name__}'
                    return _finish('io_error', error)
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'corrupt_profile',
                        'corrupt_profile: profile path is not a regular file',
                        quarantined)
                if stat.S_IMODE(info.st_mode) != _PRIVATE_FILE_MODE:
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'unsafe_permissions',
                        'unsafe_permissions: profile file mode must be 0600',
                        quarantined)
                if info.st_uid != os.geteuid():
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'unsafe_owner',
                        'unsafe_owner: profile file is not owned by current user',
                        quarantined)
                if info.st_size > MAX_FILE_BYTES:
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'file_too_large',
                        f'file_too_large: profile file exceeds {MAX_FILE_BYTES} bytes',
                        quarantined)
                flags = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC
                try:
                    fd = os.open(name, flags, dir_fd=dir_fd)
                except PermissionError as exc:
                    error = f'io_error: cannot open profile file: {type(exc).__name__}'
                    return _finish('io_error', error)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        quarantined = self._quarantine_in_dir(dir_fd, name)
                        return _finish(
                            'corrupt_profile',
                            'corrupt_profile: profile path is a symlink',
                            quarantined)
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'corrupt_profile',
                        f'corrupt_profile: cannot open profile file: {type(exc).__name__}',
                        quarantined)
                try:
                    fd_info = os.fstat(fd)
                except OSError as exc:
                    error = f'io_error: cannot stat profile file: {type(exc).__name__}'
                    return _finish('io_error', error)
                if not stat.S_ISREG(fd_info.st_mode):
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'corrupt_profile',
                        'corrupt_profile: profile path is not a regular file',
                        quarantined)
                if fd_info.st_uid != os.geteuid():
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'unsafe_owner',
                        'unsafe_owner: profile file is not owned by current user',
                        quarantined)
                if stat.S_IMODE(fd_info.st_mode) != _PRIVATE_FILE_MODE:
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'unsafe_permissions',
                        'unsafe_permissions: profile file mode must be 0600',
                        quarantined)
                if fd_info.st_size > MAX_FILE_BYTES:
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'file_too_large',
                        f'file_too_large: profile file exceeds {MAX_FILE_BYTES} bytes',
                        quarantined)
                chunks = []
                total = 0
                try:
                    while total <= MAX_FILE_BYTES:
                        chunk = os.read(
                            fd, min(65536, MAX_FILE_BYTES + 1 - total))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                    after = os.fstat(fd)
                except OSError as exc:
                    error = f'io_error: cannot read profile file: {type(exc).__name__}'
                    return _finish('io_error', error)
                raw_bytes = b''.join(chunks)
                if len(raw_bytes) > MAX_FILE_BYTES:
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'file_too_large',
                        f'file_too_large: profile file exceeds {MAX_FILE_BYTES} bytes',
                        quarantined)
                if (after.st_dev != fd_info.st_dev
                        or after.st_ino != fd_info.st_ino
                        or after.st_size != fd_info.st_size
                        or len(raw_bytes) != fd_info.st_size):
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'corrupt_profile',
                        'corrupt_profile: profile file changed while reading',
                        quarantined)
                try:
                    text = raw_bytes.decode('utf-8')
                    parsed = json.loads(
                        text, parse_constant=_reject_json_constant,
                        object_pairs_hook=_no_duplicate_pairs)
                    config_max, headroom = self._limits()
                    document = _validate_document(
                        parsed, max_boost_db=config_max, headroom_db=headroom,
                        external_evidence=False)
                except ProfileValidationError as exc:
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(exc.code, str(exc), quarantined)
                except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                    quarantined = self._quarantine_in_dir(dir_fd, name)
                    return _finish(
                        'corrupt_profile',
                        f'corrupt_profile: {type(exc).__name__}: {exc}',
                        quarantined)
                self._record_load(reason='ok', device_key=key)
                return LoadResult(
                    device_key=key, document=document,
                    profiles=list(document['profiles']), reason='ok')
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if dir_fd is not None:
                    try:
                        os.close(dir_fd)
                    except OSError:
                        pass

    # -- save -------------------------------------------------------------
    def save(self, device_key, document):
        with self._lock:
            if not self._valid_key(device_key):
                error = 'invalid_device_key: device_key must be 32 lowercase hex characters'
                self._record_save(ok=False, reason='invalid_device_key',
                                  error=error)
                raise ProfileValidationError(
                    'invalid_device_key',
                    'device_key must be 32 lowercase hex characters')
            try:
                config_max, headroom = self._limits()
                normalized = _validate_document(
                    document, max_boost_db=config_max, headroom_db=headroom,
                    external_evidence=False)
                if normalized['controller_key'] != device_key:
                    _fail('controller_key_mismatch',
                          'document controller_key must equal device_key')
                payload = json.dumps(
                    normalized, ensure_ascii=True, sort_keys=True,
                    separators=(',', ':'), allow_nan=False).encode('utf-8')
                if len(payload) > MAX_FILE_BYTES:
                    _fail('file_too_large',
                          f'encoded document exceeds {MAX_FILE_BYTES} bytes')
            except ProfileValidationError as exc:
                self._record_save(ok=False, reason=exc.code, error=str(exc))
                raise
            try:
                self._ensure_directory()
            except Exception as exc:
                error = f'io_error: cannot prepare profile directory: {type(exc).__name__}'
                self._record_save(ok=False, reason='io_error', error=error)
                raise OSError(error) from exc
            path = self._path_for(device_key)
            target_name = f'{device_key}.json'
            dir_fd = None
            fd = None
            tmp_name = None
            try:
                try:
                    dir_fd = self._open_directory_fd()
                except Exception as exc:
                    raise OSError(
                        f'cannot open profile directory: {type(exc).__name__}: {exc}'
                    ) from exc
                try:
                    existing = os.stat(target_name, dir_fd=dir_fd,
                                       follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    if stat.S_ISLNK(existing.st_mode):
                        raise OSError('profile target must not be a symlink')
                    if not stat.S_ISREG(existing.st_mode):
                        raise OSError(
                            'profile target exists and is not a regular file')
                    if existing.st_uid != os.geteuid():
                        raise OSError('profile target owner mismatch')
                flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | _O_NOFOLLOW | _O_CLOEXEC)
                for _attempt in range(_TEMP_ATTEMPTS):
                    candidate = f'.{device_key}.{secrets.token_hex(8)}.tmp'
                    try:
                        fd = os.open(candidate, flags, _PRIVATE_FILE_MODE,
                                     dir_fd=dir_fd)
                    except FileExistsError:
                        continue
                    tmp_name = candidate
                    break
                if fd is None:
                    raise OSError('cannot create temporary profile file')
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
                if tmp_name is not None and dir_fd is not None:
                    try:
                        os.unlink(tmp_name, dir_fd=dir_fd)
                    except OSError:
                        pass
                    tmp_name = None
                error = f'io_error: {type(exc).__name__}: {exc}'
                self._record_save(ok=False, reason='io_error', error=error)
                raise
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if dir_fd is not None:
                    try:
                        os.close(dir_fd)
                    except OSError:
                        pass
            self._record_save(ok=True)
            return path

    def status(self):
        with self._lock:
            snapshot = dict(self._stats)
        snapshot['status'] = snapshot.get('last_status', 'ok')
        snapshot['error'] = snapshot.get('last_error', '')
        return snapshot


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------
def _field(obj, names, default=None):
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                return obj[name]
    for name in names:
        if hasattr(obj, name):
            try:
                value = getattr(obj, name)
            except Exception:
                continue
            if not callable(value):
                return value
    getter = getattr(obj, 'get', None)
    if callable(getter) and not isinstance(obj, Mapping):
        for name in names:
            try:
                value = getter(name, None)
            except Exception:
                value = None
            if value is not None:
                return value
    return default


def _extract_research_pending(document):
    if isinstance(document, Mapping):
        provenance = document.get('provenance')
        if isinstance(provenance, Mapping):
            return provenance.get('research_pending') is True
    return False


def _selection_from_failure(result, reason_override=None):
    raw_reason = getattr(result, 'reason', '') or ''
    reason = reason_override or raw_reason or 'no_matching_profile'
    if reason == 'not_found':
        reason = 'no_matching_profile'
    return Selection(profile=None, reason=reason, profile_id=None,
                     research_pending=False)


def select_profile(profiles_doc_or_store_result, identity, firmware, *,
                   mode='auto', allow_firmware_mismatch=False,
                   max_boost_db=None, headroom_db=None,
                   external_evidence=False, profile_id=None):
    """Select one matching profile or return a bypass reason.

    ``profiles_doc_or_store_result`` may be a raw schema-1 document or a
    :class:`LoadResult`.  Selection enforces exact ``(controller_key, model,
    transport)`` matching, firmware usability/fingerprint rules, ambiguity
    rejection and the internal ``profile_id`` diagnostic filter.
    """
    if mode not in ('auto', 'none'):
        raise ValueError("mode must be 'auto' or 'none'")
    max_boost_db, headroom_db = _resolve_limits(max_boost_db, headroom_db)
    if isinstance(profiles_doc_or_store_result, LoadResult):
        result = profiles_doc_or_store_result
        pending = _extract_research_pending(result.document)
        if mode == 'none':
            return Selection(None, 'profile_disabled', None, pending)
        if not result.ok:
            return _selection_from_failure(result)
        raw_document = result.document
    else:
        raw_document = profiles_doc_or_store_result
        pending = _extract_research_pending(raw_document)
        if mode == 'none':
            return Selection(None, 'profile_disabled', None, pending)
    if mode == 'none':  # defensive (mode checked above)
        return Selection(None, 'profile_disabled', None, pending)

    if not isinstance(raw_document, Mapping):
        return Selection(None, 'no_matching_profile', None, False)

    mode_auto = mode == 'auto'
    if not mode_auto:
        raise ValueError("mode must be 'auto' or 'none'")

    try:
        document = _validate_document(
            raw_document, max_boost_db=max_boost_db,
            headroom_db=headroom_db,
            external_evidence=bool(external_evidence))
    except ProfileValidationError as exc:
        return Selection(None, exc.code, None, pending)
    pending = bool(document['provenance']['research_pending'])

    if profile_id is not None and not isinstance(profile_id, str):
        return Selection(None, 'no_matching_profile', None, pending)

    controller_key = _field(identity, ('device_key', 'key'), '')
    identity_model = _field(identity, ('model',), '')
    identity_transport = _field(identity, ('transport',), '')
    if (controller_key != document['controller_key']
            or identity_model != document['model']):
        return Selection(None, 'no_matching_profile', None, pending)
    if not transport_matches(document['transport'], identity_transport):
        return Selection(None, 'no_matching_profile', None, pending)

    candidates = list(document['profiles'])
    if profile_id is not None:
        candidates = [
            item for item in candidates
            if item.get('profile_id') == profile_id
        ]
        if not candidates:
            return Selection(None, 'no_matching_profile', None, pending)

    if not allow_firmware_mismatch:
        usable = _field(firmware, ('usable_for_profile',), False) is True
        source = _field(firmware, ('source',), 'unknown')
        device_fingerprint = _field(
            firmware, ('fingerprint', 'firmware_fingerprint'), '')
        if not usable or source not in _USABLE_FIRMWARE_SOURCES:
            return Selection(None, 'firmware_unusable', None, pending)
        if (not isinstance(device_fingerprint, str)
                or not _HEX64_RE.fullmatch(device_fingerprint)):
            return Selection(None, 'firmware_fingerprint_missing', None, pending)
        profile_fingerprint = document['firmware_fingerprint']
        if not profile_fingerprint:
            return Selection(None, 'firmware_fingerprint_missing', None, pending)
        if profile_fingerprint != device_fingerprint:
            candidates = []

    if not candidates:
        return Selection(None, 'no_matching_profile', None, pending)
    if len(candidates) > 1:
        return Selection(None, 'ambiguous_profile', None, pending)
    selected = candidates[0]
    return Selection(
        profile=selected,
        reason='selected',
        profile_id=selected['profile_id'],
        research_pending=pending,
    )


def _profile_channel(profile, side):
    """Return a normalized channel mapping from a profile (lenient helper)."""
    if not isinstance(profile, Mapping):
        _fail('invalid_profile', 'profile must be an object')
    raw_channel = profile.get(side)
    if raw_channel is None and isinstance(profile.get('channels'), Mapping):
        raw_channel = profile['channels'].get(side)
    if raw_channel is None:
        raw_channel = {'polarity': 1, 'gain_db': 0.0, 'delay_samples': 0,
                       'biquads': [], 'fir': []}
    return _normalize_channel(raw_channel, f'profile.{side}', 'usb')


__all__ = [
    'SCHEMA_VERSION',
    'MAX_FILE_BYTES',
    'MAX_PROFILES',
    'MAX_BIQUADS_USB',
    'MAX_BIQUADS_BT',
    'MAX_FIR_TAPS',
    'MAX_DELAY_SAMPLES',
    'MIN_GAIN_DB',
    'MAX_GAIN_DB',
    'MAX_ATTENUATION_DB',
    'HARD_MAX_BOOST_DB',
    'DEFAULT_CONFIG_MAX_BOOST_DB',
    'DEFAULT_HEADROOM_DB',
    'MAX_CONFIG_BOOST_DB',
    'MAX_CONFIG_HEADROOM_DB',
    'MIN_BAND_HZ',
    'USB_MAX_BAND_HZ',
    'BT_MAX_BAND_HZ',
    'BT_Q_LIMIT',
    'TRANSPORT_USB',
    'TRANSPORT_BT',
    'TRANSPORT_BT_BRIDGE_VIRTUAL_USB',
    'TRANSPORTS',
    'BT_TRANSPORTS',
    'MODELS',
    'PROVENANCE_KINDS',
    'ProfileValidationError',
    'effective_max_boost_db',
    'transport_allowed_band',
    'transport_matches',
    'is_bt_transport',
    'channel_response_db',
    'profile_response_db',
    'validate_document',
    'validate_profile',
    'default_profiles_dir',
    'LoadResult',
    'Selection',
    'ProfileStore',
    'select_profile',
]
