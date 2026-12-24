"""Haptic DSP profile presets and macro parameter resolution.

The default profile is byte-for-byte the v0.2.x ``GRIP_PROFILE``; macro
parameters scale band gains and the final output gain without changing the
DSP structure.  Only ``default`` ships today: named presets must be backed by
measured audio data and A/B validation before they are added.
"""
from __future__ import annotations

import copy
import math
from collections.abc import Mapping

# Original grip DSP profile (kept identical to v0.2.1).
BASE_GRIP_PROFILE = {
    'floor_pct': 30,
    'floor_ms': 280,
    'span_hz': 260,
    'mask_floor': .35,
    'onset': 2.0,
    'accent_db': 4,
    'bands': [
        (120, 2000, -35, 9, 60, 65),
        (2000, 4200, -36, 7, 20, 115),
        (4200, 11000, -39, 8, 11, 165),
    ],
    'output_gain': 1.0,
}

PRESETS = {'default': BASE_GRIP_PROFILE}
PRESET_NAMES = tuple(PRESETS)

INTENSITY_RANGE = (0.0, 1.5)
BOOST_RANGE = (0.0, 2.0)

RATE = 48000

_PROFILE_KEYS = frozenset({
    'floor_pct', 'floor_ms', 'span_hz', 'mask_floor', 'onset', 'accent_db',
    'bands', 'output_gain',
})
_REQUIRED_PROFILE_KEYS = (
    'floor_pct', 'floor_ms', 'span_hz', 'mask_floor', 'onset', 'accent_db',
    'bands',
)
_BAND_COUNT_RANGE = (1, 8)


def _clamp(value, lo, hi, default):
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number):
        return default
    return max(lo, min(hi, number))


def _boost_gain_db(multiplier, gain_db):
    if multiplier <= 0.0:
        return -120.0
    # Clamp to the validated band gain range so arbitrarily small positive
    # boost multipliers cannot produce gains rejected by validate_profile.
    return max(-240.0, min(120.0, gain_db + 20.0 * math.log10(multiplier)))


def _profile_number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{name} must be a finite number')
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f'{name} must be a finite number') from None
    if not math.isfinite(number):
        raise ValueError(f'{name} must be finite')
    return number


def _profile_range(value, name, lo, hi, *, lo_open=False, hi_open=False):
    number = _profile_number(value, name)
    too_low = number <= lo if lo_open else number < lo
    too_high = number >= hi if hi_open else number > hi
    if too_low or too_high:
        left = '(' if lo_open else '['
        right = ')' if hi_open else ']'
        raise ValueError(f'{name} must be in {left}{lo}, {hi}{right}')
    return number


def validate_profile(profile):
    """Validate and return a normalized deep copy of a DSP profile.

    The function is standard-library only (it never imports numpy/dsp) so it
    can be reused by config and engine layers.  Invalid input raises
    :class:`ValueError` without mutating the caller's data.
    """
    if not isinstance(profile, Mapping):
        raise ValueError('profile must be a mapping')
    unknown = [key for key in profile if key not in _PROFILE_KEYS]
    if unknown:
        raise ValueError(f'unknown profile keys: {unknown!r}')
    missing = [key for key in _REQUIRED_PROFILE_KEYS if key not in profile]
    if missing:
        raise ValueError(f'missing profile keys: {missing!r}')

    floor_pct = _profile_range(
        profile['floor_pct'], 'floor_pct', 0.1, 100.0)
    floor_ms = _profile_range(
        profile['floor_ms'], 'floor_ms', 1.0, 60000.0)
    span_hz = _profile_range(
        profile['span_hz'], 'span_hz', 1.0, 2000.0)
    mask_floor = _profile_range(
        profile['mask_floor'], 'mask_floor', 0.0, 1.0)
    onset = _profile_range(
        profile['onset'], 'onset', 1e-3, 1000.0)
    accent_db = _profile_range(
        profile['accent_db'], 'accent_db', -120.0, 120.0)

    bands_raw = profile['bands']
    if not isinstance(bands_raw, (list, tuple)) or not bands_raw:
        raise ValueError('bands must be a non-empty list or tuple')
    if not (_BAND_COUNT_RANGE[0] <= len(bands_raw) <= _BAND_COUNT_RANGE[1]):
        raise ValueError(
            f'bands count must be in [{_BAND_COUNT_RANGE[0]}, '
            f'{_BAND_COUNT_RANGE[1]}]')
    nyquist = RATE / 2.0
    bands = []
    for index, band in enumerate(bands_raw):
        if not isinstance(band, (list, tuple)) or len(band) != 6:
            raise ValueError(f'band {index} must be a list/tuple of 6 numbers')
        lo = _profile_range(
            band[0], f'band[{index}].lo', 0.0, nyquist, hi_open=True)
        hi = _profile_range(
            band[1], f'band[{index}].hi', 0.0, nyquist)
        if not lo < hi:
            raise ValueError(f'band[{index}] must satisfy lo < hi')
        thr_db = _profile_range(
            band[2], f'band[{index}].thr_db', -200.0, 0.0)
        gdb = _profile_range(
            band[3], f'band[{index}].gdb', -240.0, 120.0)
        release_ms = _profile_range(
            band[4], f'band[{index}].release_ms', 1.0, 60000.0)
        carrier = _profile_range(
            band[5], f'band[{index}].carrier', 1.0, nyquist, hi_open=True)
        bands.append((lo, hi, thr_db, gdb, release_ms, carrier))

    if 'output_gain' in profile:
        output_gain = _profile_range(
            profile['output_gain'], 'output_gain', 0.0, 4.0)
    else:
        output_gain = 1.0

    return {
        'floor_pct': floor_pct,
        'floor_ms': floor_ms,
        'span_hz': span_hz,
        'mask_floor': mask_floor,
        'onset': onset,
        'accent_db': accent_db,
        'bands': bands,
        'output_gain': output_gain,
    }


def _signature_from_values(preset, intensity, low_boost, detail_boost):
    def _num(value, default):
        if isinstance(value, bool):
            return default
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return default
        return number if math.isfinite(number) else default

    if not isinstance(preset, str) or preset not in PRESETS:
        preset = 'default'
    return (preset,
            _num(intensity, 1.0),
            _num(low_boost, 1.0),
            _num(detail_boost, 1.0))


def resolve_profile(preset='default', intensity=1.0, low_boost=1.0,
                    detail_boost=1.0):
    """Return a DSP profile dict for the given preset and macro knobs.

    Invalid inputs fall back to the default profile values.  With default
    knobs (``default``, 1.0/1.0/1.0) the result is identical to
    :data:`BASE_GRIP_PROFILE`.
    """
    base = PRESETS.get(preset) if isinstance(preset, str) else None
    base = copy.deepcopy(base if base is not None else BASE_GRIP_PROFILE)

    intensity = _clamp(intensity, *INTENSITY_RANGE, 1.0)
    low_boost = _clamp(low_boost, *BOOST_RANGE, 1.0)
    detail_boost = _clamp(detail_boost, *BOOST_RANGE, 1.0)

    bands = [list(band) for band in base['bands']]
    if low_boost != 1.0:
        bands[0][3] = _boost_gain_db(low_boost, bands[0][3])
    if detail_boost != 1.0:
        bands[1][3] = _boost_gain_db(detail_boost, bands[1][3])
        bands[2][3] = _boost_gain_db(detail_boost, bands[2][3])
    base['bands'] = [tuple(band) for band in bands]
    base['output_gain'] = intensity
    return base


def resolve_from_config(config):
    """Resolve a profile from a Config-like object."""
    return resolve_profile(
        config.get('haptic_preset', 'default'),
        config.get('haptic_intensity', 1.0),
        config.get('haptic_low_boost', 1.0),
        config.get('haptic_detail_boost', 1.0),
    )


def config_signature(config):
    """Hashable signature of the haptic config fields for change detection."""
    return _signature_from_values(
        config.get('haptic_preset', 'default'),
        config.get('haptic_intensity', 1.0),
        config.get('haptic_low_boost', 1.0),
        config.get('haptic_detail_boost', 1.0))


def resolve_from_config_snapshot(config):
    """Read haptic config once and return ``(profile, signature)``.

    The profile and signature are derived from the same four snapshotted
    values so a concurrent config edit cannot mix two generations.  The
    profile follows :func:`resolve_profile` (clamped macros); the signature
    follows :func:`config_signature` (raw finite numeric values, no clamp).
    """
    preset = config.get('haptic_preset', 'default')
    intensity = config.get('haptic_intensity', 1.0)
    low_boost = config.get('haptic_low_boost', 1.0)
    detail_boost = config.get('haptic_detail_boost', 1.0)
    profile = resolve_profile(preset, intensity, low_boost, detail_boost)
    signature = _signature_from_values(
        preset, intensity, low_boost, detail_boost)
    return profile, signature
