"""Haptic DSP profile presets and macro parameter resolution.

The default profile is byte-for-byte the v0.2.x ``GRIP_PROFILE``; macro
parameters scale band gains and the final output gain without changing the
DSP structure.  Only ``default`` ships today: named presets must be backed by
measured audio data and A/B validation before they are added.
"""
from __future__ import annotations

import copy
import math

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
    return gain_db + 20.0 * math.log10(multiplier)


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
    def _num(key, default):
        value = config.get(key, default)
        if isinstance(value, bool):
            return default
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return default
        return number if math.isfinite(number) else default

    preset = config.get('haptic_preset', 'default')
    if preset not in PRESETS:
        preset = 'default'
    return (preset,
            _num('haptic_intensity', 1.0),
            _num('haptic_low_boost', 1.0),
            _num('haptic_detail_boost', 1.0))
