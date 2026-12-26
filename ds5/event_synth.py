"""Deterministic event/layer haptic synthesizer for DualSense grips.

The synth turns protocol-level transient events and sustained layers into a
stereo 48 kHz haptic signal tuned to the DualSense grip actuators:

* transient atoms combine a few damped sinusoidal modes (low-frequency weight
  plus mid-frequency texture) with a band-limited noise burst (mostly
  150-300 Hz), a short 1-3 ms attack and event-specific decay;
* sustained layers are slow, band-limited noise textures with smooth gain,
  intensity and pan changes plus fade-out on release/TTL expiry;
* every output is zero-mean and band-limited well below the audible band
  (final low-pass around 340 Hz), left/right are independent, and all
  randomness comes from deterministic per-voice/per-layer seeds.

The implementation is intentionally self-contained (NumPy + SciPy only) and
keeps the per-block cost in the low microseconds-to-milliseconds range by
pre-rendering transients at trigger time (prepared modal/window tables) and
streaming layers with prepared SOS filters.  Preparation is explicit through
:mod:`ds5.synth_preparation`; a synth constructed with a prepared product
never imports SciPy or builds filter/recipe tables on the audio hot path.
"""
from __future__ import annotations

import math
import threading
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from typing import Dict, List, Optional, Tuple

import numpy as np

from . import synth_preparation
from .haptic_catalog import (
    DEFAULT_CATALOG,
    LAYER_KIND,
    TRANSIENT_KIND,
    CatalogError,
    Event,
    Layer,
)
from .event_proto import (
    TRANSIENT_VARIANTS,
    LAYER_VARIANTS,
    LEASE_MS,
    MAX_LAYERS_TOTAL as MAX_LAYERS,
    MAX_LAYERS_PER_SESSION,
)

RATE = 48000
HOP = 480

MAX_VOICES = 24

_LOWPASS_HZ = 340.0
_TRANSIENT_LOWPASS_ORDER = 6
_LAYER_LOWPASS_ORDER = 4
_FADE_IN_S = 0.030
_FADE_OUT_S = 0.150
_AMP_SMOOTH_S = 0.030
_PAN_SMOOTH_S = 0.030
_TAIL_S = 0.020
_INTENSITY_EXP = 1.3


# ---------------------------------------------------------------------------
# Deterministic numeric helpers


def _clamp(value, lo, hi, default=0.0):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(v):
        return float(default)
    if v < lo:
        return float(lo)
    if v > hi:
        return float(hi)
    return v


def _intensity_gain(intensity):
    i = _clamp(intensity, 0.0, 1.0, 0.0)
    if i <= 0.0:
        return 0.0
    return i ** _INTENSITY_EXP


def _pan_gains(pan):
    p = _clamp(pan, -1.0, 1.0, 0.0)
    # Balance law: exact hard edge (opposite channel is exactly zero) and
    # both channels at unity in the centre.
    gl = 1.0 - max(0.0, p)   # p=-1 -> 1, p=+1 -> 0
    gr = 1.0 + min(0.0, p)   # p=+1 -> 1, p=-1 -> 0
    return gl, gr


def _check_non_negative_int(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f'{name} must be a non-negative integer')
    return int(value)


def _smooth_attack(t, attack):
    if attack <= 0.0:
        return np.ones_like(t)
    u = np.clip(t / attack, 0.0, 1.0)
    return 0.5 - 0.5 * np.cos(np.pi * u)


def _prepared_for(rate: int, prepared=None):
    """Return a matching prepared product (lookup only; never builds here)."""
    requested = int(rate)
    if prepared is not None:
        prep_rate = getattr(prepared, 'rate', None)
        if isinstance(prep_rate, bool) or prep_rate is None:
            raise ValueError('prepared rate must match synth rate')
        try:
            prep_rate_int = int(prep_rate)
        except (TypeError, ValueError, OverflowError):
            raise ValueError('prepared rate must match synth rate') from None
        if prep_rate_int != requested:
            raise ValueError('prepared rate must match synth rate')
        return prepared
    prep = synth_preparation.prepare(requested, strict=True)
    if prep is None:
        raise RuntimeError(
            f'haptic synth preparation unavailable for rate {requested}')
    return prep


def _bandpass_sos(rate: int, lo: float, hi: float, order: int = 4,
                  prepared=None):
    """Look up a prepared band-pass SOS (no SciPy import or filter build)."""
    prep = _prepared_for(rate, prepared)
    return prep.bandpass_sos(lo, hi, order)


def _lowpass_sos(rate: int, hz: float = _LOWPASS_HZ,
                 order: int = _LAYER_LOWPASS_ORDER, prepared=None):
    """Look up a prepared low-pass SOS (no SciPy import or filter build)."""
    prep = _prepared_for(rate, prepared)
    return prep.lowpass_sos(hz, order)


# ---------------------------------------------------------------------------
# Recipes


@dataclass(frozen=True)
class _Recipe:
    """Transient sound atom: damped modes + band-limited noise burst."""
    dur: float
    modes: Tuple[Tuple[float, float, float], ...]  # (freq_hz, amp, decay_s)
    noise_lo: float
    noise_hi: float
    noise_amp: float
    noise_tau: float
    attack: float
    peak: float
    grain: float = 0.0
    grain_hz: float = 0.0
    width: float = 0.06  # stereo private-noise energy fraction


@dataclass(frozen=True)
class _LayerRecipe:
    """Sustained layer: band-limited stereo noise with slow modulation."""
    lo: float
    hi: float
    amp: float
    mods: Tuple[Tuple[float, float], ...] = ()  # (rate_hz, depth)
    corr: float = 0.94  # L/R correlation (slightly decorrelated, stable centre)


class RecipeCoverageError(ValueError):
    """Recipe tables do not exactly cover the declared haptic catalog."""


_TRANSIENT_RECIPE_FIELDS = frozenset(f.name for f in fields(_Recipe))
_LAYER_RECIPE_FIELDS = frozenset(f.name for f in fields(_LayerRecipe))


def _finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def _validate_sequence_of_numbers(value, arity, label):
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        return f'must be a sequence of {label} tuples'
    for item in value:
        if (isinstance(item, (str, bytes))
                or not isinstance(item, (tuple, list))
                or len(item) != arity):
            return f'must be a sequence of {label} tuples'
        if not all(_finite_number(part) for part in item):
            return f'{label} entries must contain finite numbers'
    return None


def _validate_modes(value):
    reason = _validate_sequence_of_numbers(value, 3, '(freq, amp, decay)')
    if reason:
        return reason
    for freq, _amp, tau in value:
        if float(freq) < 0.0:
            return 'frequencies must be >= 0'
        if float(tau) <= 0.0:
            return 'decay constants must be > 0'
    return None


def _validate_mods(value):
    reason = _validate_sequence_of_numbers(value, 2, '(rate, depth)')
    if reason:
        return reason
    for rate, depth in value:
        if float(rate) < 0.0:
            return 'modulation rates must be >= 0'
        if not 0.0 <= float(depth) <= 1.0:
            return 'modulation depths must be within [0, 1]'
    return None


def _validate_transient_field(field, value):
    if field == 'modes':
        return _validate_modes(value)
    if not _finite_number(value):
        return 'must be a finite number'
    number = float(value)
    if field in ('dur', 'noise_tau'):
        if number <= 0.0:
            return 'must be > 0'
    elif field in ('noise_lo', 'noise_hi', 'noise_amp', 'attack', 'peak',
                   'grain_hz'):
        if number < 0.0:
            return 'must be >= 0'
    elif field == 'grain':
        if not 0.0 <= number <= 1.0:
            return 'must be within [0, 1]'
    elif field == 'width':
        if not 0.0 <= number <= 0.25:
            return 'must be within [0, 0.25]'
    else:
        return 'is not a valid transient recipe field'
    return None


def _validate_layer_field(field, value):
    if field == 'mods':
        return _validate_mods(value)
    if not _finite_number(value):
        return 'must be a finite number'
    number = float(value)
    if field in ('lo', 'hi', 'amp'):
        if number < 0.0:
            return 'must be >= 0'
    elif field == 'corr':
        if not 0.0 <= number <= 1.0:
            return 'must be within [0, 1]'
    else:
        return 'is not a valid layer recipe field'
    return None


def _validate_base_table(kind, catalog, base, errors):
    if not isinstance(base, Mapping):
        errors.append(f'{kind} base recipe table must be a mapping')
        return
    try:
        events = list(catalog.events(kind))
    except Exception as exc:  # malformed injected catalog
        errors.append(f'{kind} catalog events unavailable: {exc}')
        return
    expected = set(events)
    for event in events:
        if event not in base:
            errors.append(
                f'{kind} {event}/default: missing base recipe')
    for event in base:
        if event not in expected:
            errors.append(
                f'{kind} {event}/default: unexpected base recipe')


def _validate_override_table(kind, catalog, overrides, allowed_fields,
                             field_validator, errors):
    if not isinstance(overrides, Mapping):
        errors.append(f'{kind} override table must be a mapping')
        return
    try:
        specs = {
            spec.name: spec
            for spec in catalog.all_specs()
            if spec.kind == kind
        }
    except Exception as exc:
        errors.append(f'{kind} catalog specs unavailable: {exc}')
        return
    for key, over in overrides.items():
        if not (isinstance(key, tuple) and len(key) == 2):
            errors.append(
                f'{kind} override {key!r}: key must be (event, variant)')
            continue
        event, variant = key
        event_text = event if isinstance(event, str) else repr(event)
        variant_text = variant if isinstance(variant, str) else repr(variant)
        spec = specs.get(event)
        if spec is None:
            errors.append(
                f'{kind} {event_text}/{variant_text}: '
                'override for unknown event')
            continue
        if variant == spec.default_variant:
            errors.append(
                f'{kind} {event_text}/{variant_text}: '
                'default variant must use base recipe, not override')
            continue
        if variant not in spec.variants:
            errors.append(
                f'{kind} {event_text}/{variant_text}: '
                'override for unknown variant')
            continue
        if not isinstance(over, Mapping):
            errors.append(
                f'{kind} {event_text}/{variant_text}: '
                'override must be a mapping')
            continue
        for field, value in over.items():
            if not isinstance(field, str) or field not in allowed_fields:
                errors.append(
                    f'{kind} {event_text}/{variant_text}: '
                    f'unknown recipe field {field!r}')
                continue
            reason = field_validator(field, value)
            if reason:
                errors.append(
                    f'{kind} {event_text}/{variant_text}: '
                    f'field {field!r} {reason}')
    for spec in specs.values():
        for variant in spec.variants:
            if variant == spec.default_variant:
                continue
            if (spec.name, variant) not in overrides:
                errors.append(
                    f'{kind} {spec.name}/{variant}: '
                    'missing explicit recipe override')


def build_recipe_tables(catalog, transient_base, layer_base,
                        transient_overrides, layer_overrides):
    """Validate recipe coverage and build ``(transient, layer)`` tables.

    Coverage is exact: each base table must contain precisely the events of
    its catalog kind, default variants come from base recipes only, and every
    non-default catalog variant requires an explicit override key (an empty
    mapping is allowed).  All validation problems are aggregated into one
    :class:`RecipeCoverageError` whose message mentions each event/variant.
    """
    errors = []
    _validate_base_table(TRANSIENT_KIND, catalog, transient_base, errors)
    _validate_base_table(LAYER_KIND, catalog, layer_base, errors)
    _validate_override_table(
        TRANSIENT_KIND, catalog, transient_overrides,
        _TRANSIENT_RECIPE_FIELDS, _validate_transient_field, errors)
    _validate_override_table(
        LAYER_KIND, catalog, layer_overrides,
        _LAYER_RECIPE_FIELDS, _validate_layer_field, errors)
    if errors:
        raise RecipeCoverageError('; '.join(errors))

    transient_recipes: Dict[Tuple[str, str], _Recipe] = {}
    layer_recipes: Dict[Tuple[str, str], _LayerRecipe] = {}
    merge_errors = []
    for spec in catalog.all_specs():
        if spec.kind == TRANSIENT_KIND:
            base = transient_base[spec.name]
            for variant in spec.variants:
                over = (transient_overrides.get((spec.name, variant))
                        if variant != spec.default_variant else None)
                if over:
                    try:
                        transient_recipes[(spec.name, variant)] = replace(
                            base, **over)
                    except Exception as exc:
                        merge_errors.append(
                            f'{TRANSIENT_KIND} {spec.name}/{variant}: '
                            f'cannot apply recipe override: {exc}')
                    continue
                transient_recipes[(spec.name, variant)] = base
        elif spec.kind == LAYER_KIND:
            base = layer_base[spec.name]
            for variant in spec.variants:
                over = (layer_overrides.get((spec.name, variant))
                        if variant != spec.default_variant else None)
                if over:
                    try:
                        layer_recipes[(spec.name, variant)] = replace(
                            base, **over)
                    except Exception as exc:
                        merge_errors.append(
                            f'{LAYER_KIND} {spec.name}/{variant}: '
                            f'cannot apply recipe override: {exc}')
                    continue
                layer_recipes[(spec.name, variant)] = base
    if merge_errors:
        raise RecipeCoverageError('; '.join(merge_errors))
    return transient_recipes, layer_recipes


# Base recipe per event is the "default" variant.  Variant overrides below
# change durations, modal frequencies/weights, noise band and level.
_TRANSIENT_BASE: Dict[str, _Recipe] = {
    'weapon.fire': _Recipe(
        dur=0.30,
        modes=((80.0, 0.85, 0.085), (172.0, 0.55, 0.050), (258.0, 0.50, 0.024)),
        noise_lo=165.0, noise_hi=298.0, noise_amp=0.85, noise_tau=0.034,
        attack=0.0013, peak=0.84,
    ),
    'combat.parry': _Recipe(
        dur=0.30,
        modes=((78.0, 0.75, 0.085), (165.0, 0.60, 0.060), (230.0, 0.36, 0.036)),
        noise_lo=150.0, noise_hi=292.0, noise_amp=0.35, noise_tau=0.034,
        attack=0.0016, peak=0.68,
    ),
    'combat.block': _Recipe(
        dur=0.24,
        modes=((66.0, 0.95, 0.070), (110.0, 0.64, 0.045), (180.0, 0.34, 0.025)),
        noise_lo=70.0, noise_hi=200.0, noise_amp=0.46, noise_tau=0.030,
        attack=0.0020, peak=0.66,
    ),
    'combat.clash': _Recipe(
        dur=0.32,
        modes=((70.0, 0.75, 0.075), (160.0, 0.55, 0.050), (235.0, 0.45, 0.036)),
        noise_lo=150.0, noise_hi=292.0, noise_amp=0.36, noise_tau=0.034,
        attack=0.0016, peak=0.68,
    ),
    'combat.hit': _Recipe(
        dur=0.22,
        modes=((95.0, 0.75, 0.065), (165.0, 0.55, 0.036), (235.0, 0.30, 0.020)),
        noise_lo=140.0, noise_hi=282.0, noise_amp=0.45, noise_tau=0.028,
        attack=0.0018, peak=0.62,
    ),
    'motion.footstep': _Recipe(
        dur=0.22,
        modes=((82.0, 0.70, 0.065), (150.0, 0.54, 0.038), (225.0, 0.32, 0.022)),
        noise_lo=140.0, noise_hi=282.0, noise_amp=0.56, noise_tau=0.034,
        attack=0.0020, peak=0.58,
    ),
    'motion.swing': _Recipe(
        dur=0.28,
        modes=((70.0, 0.38, 0.075), (132.0, 0.28, 0.055)),
        noise_lo=145.0, noise_hi=292.0, noise_amp=0.80, noise_tau=0.068,
        attack=0.0030, peak=0.46, grain=0.20, grain_hz=10.0, width=0.09,
    ),
    'motion.land': _Recipe(
        dur=0.24,
        modes=((72.0, 0.70, 0.070), (140.0, 0.50, 0.036), (215.0, 0.25, 0.020)),
        noise_lo=100.0, noise_hi=252.0, noise_amp=0.40, noise_tau=0.030,
        attack=0.0020, peak=0.58,
    ),
    'motion.bow_release': _Recipe(
        dur=0.26,
        modes=((112.0, 0.74, 0.075), (205.0, 0.50, 0.036), (72.0, 0.45, 0.080)),
        noise_lo=150.0, noise_hi=285.0, noise_amp=0.40, noise_tau=0.030,
        attack=0.0018, peak=0.60,
    ),
    'ui.tick': _Recipe(
        dur=0.12,
        modes=((152.0, 0.58, 0.025), (230.0, 0.34, 0.015)),
        noise_lo=140.0, noise_hi=260.0, noise_amp=0.20, noise_tau=0.012,
        attack=0.0015, peak=0.32,
    ),
    'impact': _Recipe(
        dur=0.34,
        modes=((58.0, 1.00, 0.110), (105.0, 0.60, 0.060), (172.0, 0.35, 0.036)),
        noise_lo=80.0, noise_hi=252.0, noise_amp=0.55, noise_tau=0.045,
        attack=0.0020, peak=0.80,
    ),
}

_TRANSIENT_OVERRIDES: Dict[Tuple[str, str], dict] = {
    # weapon.fire
    ('weapon.fire', 'pistol'): dict(
        modes=((78.0, 0.80, 0.085), (175.0, 0.55, 0.048), (260.0, 0.55, 0.022)),
        noise_lo=172.0, noise_hi=298.0, noise_amp=0.90, noise_tau=0.032,
        peak=0.85,
    ),
    ('weapon.fire', 'rifle'): dict(
        dur=0.45,
        modes=((52.0, 1.10, 0.170), (96.0, 0.65, 0.085), (215.0, 0.40, 0.045)),
        noise_lo=130.0, noise_hi=292.0, noise_amp=0.75, noise_tau=0.060,
        peak=0.88,
    ),
    ('weapon.fire', 'smg'): dict(
        dur=0.22,
        modes=((95.0, 0.70, 0.060), (185.0, 0.65, 0.035), (270.0, 0.50, 0.018)),
        noise_lo=190.0, noise_hi=298.0, noise_amp=0.76, noise_tau=0.025,
        peak=0.72, attack=0.0012,
    ),
    ('weapon.fire', 'shotgun'): dict(
        dur=0.50,
        modes=((44.0, 1.20, 0.220), (68.0, 0.85, 0.160), (140.0, 0.50, 0.075),
               (235.0, 0.25, 0.030)),
        noise_lo=100.0, noise_hi=282.0, noise_amp=0.95, noise_tau=0.075,
        peak=0.92, attack=0.0018,
    ),
    ('weapon.fire', 'sniper'): dict(
        dur=0.55,
        modes=((40.0, 1.30, 0.260), (58.0, 0.75, 0.200), (130.0, 0.45, 0.090),
               (265.0, 0.40, 0.030)),
        noise_lo=120.0, noise_hi=290.0, noise_amp=0.70, noise_tau=0.065,
        peak=0.90, attack=0.0020,
    ),
    ('weapon.fire', 'bow'): dict(
        dur=0.24,
        modes=((128.0, 0.75, 0.085), (215.0, 0.50, 0.045), (88.0, 0.40, 0.110)),
        noise_lo=150.0, noise_hi=282.0, noise_amp=0.35, noise_tau=0.035,
        peak=0.55, attack=0.0025,
    ),
    # combat.parry
    ('combat.parry', 'perfect'): dict(
        dur=0.36,
        modes=((82.0, 0.85, 0.100), (205.0, 0.55, 0.070), (255.0, 0.65, 0.060),
               (288.0, 0.35, 0.035)),
        noise_lo=210.0, noise_hi=298.0, noise_amp=0.40, noise_tau=0.030,
        peak=0.78, attack=0.0012,
    ),
    ('combat.parry', 'normal'): dict(
        peak=0.68,
    ),
    # combat.clash
    ('combat.clash', 'steel'): dict(
        dur=0.42,
        modes=((205.0, 0.60, 0.160), (265.0, 0.65, 0.120), (288.0, 0.40, 0.080),
               (120.0, 0.35, 0.070)),
        noise_lo=220.0, noise_hi=298.0, noise_amp=0.30, noise_tau=0.030,
        peak=0.76, attack=0.0012,
    ),
    ('combat.clash', 'wood'): dict(
        dur=0.28,
        modes=((88.0, 0.95, 0.070), (135.0, 0.60, 0.045), (188.0, 0.30, 0.030)),
        noise_lo=80.0, noise_hi=210.0, noise_amp=0.45, noise_tau=0.030,
        peak=0.62,
    ),
    ('combat.clash', 'stone'): dict(
        dur=0.30,
        modes=((62.0, 0.85, 0.060), (145.0, 0.55, 0.035), (265.0, 0.35, 0.018)),
        noise_lo=170.0, noise_hi=295.0, noise_amp=0.65, noise_tau=0.028,
        peak=0.68, attack=0.0015, grain=0.35, grain_hz=19.0,
    ),
    # combat.hit
    ('combat.hit', 'light'): dict(
        dur=0.18,
        modes=((118.0, 0.70, 0.055), (205.0, 0.55, 0.028), (268.0, 0.30, 0.016)),
        noise_lo=170.0, noise_hi=298.0, noise_amp=0.45, noise_tau=0.022,
        peak=0.55, attack=0.0015,
    ),
    ('combat.hit', 'heavy'): dict(
        dur=0.38,
        modes=((50.0, 1.15, 0.150), (82.0, 0.80, 0.090), (155.0, 0.45, 0.050)),
        noise_lo=90.0, noise_hi=260.0, noise_amp=0.70, noise_tau=0.055,
        peak=0.82,
    ),
    ('combat.hit', 'flesh'): dict(
        dur=0.26,
        modes=((58.0, 0.95, 0.090), (102.0, 0.60, 0.050), (160.0, 0.25, 0.030)),
        noise_lo=80.0, noise_hi=200.0, noise_amp=0.50, noise_tau=0.040,
        peak=0.60, attack=0.0030,
    ),
    # motion.footstep
    ('motion.footstep', 'grass'): dict(
        dur=0.20,
        modes=((62.0, 0.55, 0.055), (118.0, 0.35, 0.035)),
        noise_lo=70.0, noise_hi=190.0, noise_amp=0.85, noise_tau=0.045,
        attack=0.0030, peak=0.42, grain=0.30, grain_hz=18.0,
    ),
    ('motion.footstep', 'stone'): dict(
        dur=0.18,
        modes=((95.0, 0.65, 0.045), (210.0, 0.60, 0.020), (275.0, 0.40, 0.012)),
        noise_lo=190.0, noise_hi=298.0, noise_amp=0.55, noise_tau=0.018,
        attack=0.0015, peak=0.58,
    ),
    ('motion.footstep', 'wood'): dict(
        dur=0.22,
        modes=((118.0, 0.85, 0.060), (178.0, 0.60, 0.040), (72.0, 0.50, 0.075)),
        noise_lo=120.0, noise_hi=262.0, noise_amp=0.30, noise_tau=0.022,
        peak=0.55,
    ),
    ('motion.footstep', 'metal'): dict(
        dur=0.32,
        modes=((238.0, 0.65, 0.120), (282.0, 0.50, 0.090), (192.0, 0.45, 0.100),
               (88.0, 0.30, 0.050)),
        noise_lo=200.0, noise_hi=298.0, noise_amp=0.35, noise_tau=0.030,
        attack=0.0012, peak=0.62,
    ),
    ('motion.footstep', 'gravel'): dict(
        dur=0.24,
        modes=((72.0, 0.55, 0.050), (155.0, 0.35, 0.030), (245.0, 0.30, 0.020)),
        noise_lo=170.0, noise_hi=295.0, noise_amp=0.85, noise_tau=0.040,
        peak=0.48, grain=0.55, grain_hz=27.0,
    ),
    ('motion.footstep', 'sand'): dict(
        dur=0.22,
        modes=((58.0, 0.50, 0.060), (110.0, 0.30, 0.040)),
        noise_lo=85.0, noise_hi=210.0, noise_amp=0.85, noise_tau=0.050,
        attack=0.0030, peak=0.38, grain=0.30, grain_hz=15.0,
    ),
    ('motion.footstep', 'snow'): dict(
        dur=0.23,
        modes=((68.0, 0.50, 0.050), (150.0, 0.30, 0.035)),
        noise_lo=130.0, noise_hi=270.0, noise_amp=0.75, noise_tau=0.045,
        attack=0.0025, peak=0.44, grain=0.50, grain_hz=22.0,
    ),
    ('motion.footstep', 'water'): dict(
        dur=0.28,
        modes=((75.0, 0.55, 0.070), (130.0, 0.45, 0.060), (220.0, 0.30, 0.045)),
        noise_lo=100.0, noise_hi=292.0, noise_amp=0.80, noise_tau=0.070,
        peak=0.48, grain=0.35, grain_hz=17.0,
    ),
    ('motion.footstep', 'mud'): dict(
        dur=0.25,
        modes=((52.0, 0.70, 0.075), (88.0, 0.40, 0.050), (145.0, 0.25, 0.035)),
        noise_lo=75.0, noise_hi=190.0, noise_amp=0.60, noise_tau=0.050,
        attack=0.0030, peak=0.42, grain=0.25, grain_hz=11.0,
    ),
    ('motion.footstep', 'leaves'): dict(
        dur=0.24,
        modes=((58.0, 0.35, 0.040), (125.0, 0.30, 0.035), (230.0, 0.30, 0.030)),
        noise_lo=160.0, noise_hi=298.0, noise_amp=0.90, noise_tau=0.045,
        peak=0.42, grain=0.55, grain_hz=23.0,
    ),
    ('motion.footstep', 'ice'): dict(
        dur=0.20,
        modes=((102.0, 0.60, 0.045), (235.0, 0.55, 0.026), (280.0, 0.45, 0.014)),
        noise_lo=205.0, noise_hi=298.0, noise_amp=0.60, noise_tau=0.020,
        attack=0.0012, peak=0.55,
    ),
    # motion.swing
    ('motion.swing', 'blade'): dict(
        dur=0.28,
        modes=((80.0, 0.30, 0.060), (190.0, 0.25, 0.040)),
        noise_lo=175.0, noise_hi=298.0, noise_amp=0.95, noise_tau=0.060,
        attack=0.0025, peak=0.50, grain=0.20, grain_hz=12.0, width=0.08,
    ),
    # motion.land
    ('motion.land', 'light'): dict(
        peak=0.58,
    ),
    ('motion.land', 'heavy'): dict(
        dur=0.42,
        modes=((42.0, 1.25, 0.160), (64.0, 0.85, 0.110), (118.0, 0.50, 0.055)),
        noise_lo=70.0, noise_hi=242.0, noise_amp=0.65, noise_tau=0.050,
        peak=0.85,
    ),
    # motion.bow_release
    ('motion.bow_release', 'arrow'): dict(
        dur=0.24,
        modes=((125.0, 0.70, 0.065), (235.0, 0.55, 0.030), (82.0, 0.40, 0.070)),
        noise_lo=175.0, noise_hi=298.0, noise_amp=0.50, noise_tau=0.025,
        attack=0.0015, peak=0.62,
    ),
    # ui.tick
    ('ui.tick', 'move'): dict(
        dur=0.10,
        modes=((185.0, 0.55, 0.020), (255.0, 0.25, 0.012)),
        noise_lo=180.0, noise_hi=292.0, noise_amp=0.18, noise_tau=0.010,
        attack=0.0012, peak=0.28,
    ),
    ('ui.tick', 'confirm'): dict(
        dur=0.18,
        modes=((152.0, 0.55, 0.040), (228.0, 0.55, 0.028), (110.0, 0.30, 0.030)),
        noise_lo=120.0, noise_hi=262.0, noise_amp=0.15, noise_tau=0.015,
        peak=0.38,
    ),
    ('ui.tick', 'cancel'): dict(
        dur=0.18,
        modes=((232.0, 0.50, 0.030), (152.0, 0.55, 0.045), (105.0, 0.35, 0.035)),
        noise_lo=110.0, noise_hi=242.0, noise_amp=0.15, noise_tau=0.015,
        peak=0.36,
    ),
    ('ui.tick', 'error'): dict(
        dur=0.24,
        modes=((88.0, 0.70, 0.060), (122.0, 0.60, 0.050), (166.0, 0.30, 0.030)),
        noise_lo=70.0, noise_hi=192.0, noise_amp=0.30, noise_tau=0.030,
        peak=0.45,
    ),
    # impact
    ('impact', 'blunt'): dict(
        peak=0.80,
    ),
    ('impact', 'explosion'): dict(
        dur=0.60,
        modes=((40.0, 1.30, 0.280), (58.0, 0.95, 0.200), (98.0, 0.55, 0.100),
               (160.0, 0.30, 0.055)),
        noise_lo=50.0, noise_hi=282.0, noise_amp=1.00, noise_tau=0.130,
        peak=0.95, grain=0.20, grain_hz=6.0,
    ),
}


_LAYER_BASE: Dict[str, _LayerRecipe] = {
    'ambience.weather': _LayerRecipe(
        lo=55.0, hi=250.0, amp=0.80,
        mods=((0.20, 0.35), (0.34, 0.20), (12.0, 0.10)),
        corr=0.88,
    ),
    'motion.bow_draw': _LayerRecipe(
        lo=72.0, hi=165.0, amp=0.62,
        mods=((0.38, 0.14), (3.2, 0.08)),
        corr=0.95,
    ),
}

_LAYER_OVERRIDES: Dict[Tuple[str, str], dict] = {
    ('ambience.weather', 'wind'): dict(
        lo=46.0, hi=172.0, amp=0.95,
        mods=((0.17, 0.48), (0.31, 0.24), (0.07, 0.16)),
        corr=0.90,
    ),
    ('ambience.weather', 'rain'): dict(
        lo=165.0, hi=298.0, amp=0.82,
        mods=((0.45, 0.14), (21.0, 0.26), (34.0, 0.16)),
        corr=0.82,
    ),
    ('motion.bow_draw', 'taut'): dict(
        lo=92.0, hi=192.0, amp=0.58,
        mods=((0.55, 0.12), (6.5, 0.08)),
        corr=0.96,
    ),
}

_TRANSIENT_RECIPES, _LAYER_RECIPES = build_recipe_tables(
    DEFAULT_CATALOG,
    _TRANSIENT_BASE,
    _LAYER_BASE,
    _TRANSIENT_OVERRIDES,
    _LAYER_OVERRIDES,
)


def _resolve_recipe(kind, event, variant, catalog, recipes, label):
    if not isinstance(event, str):
        return None
    try:
        spec = catalog.spec(kind, event)
    except CatalogError:
        return None
    if isinstance(variant, str) and variant in spec.variants:
        target = variant
    else:
        target = spec.default_variant
    key = (event, target)
    try:
        recipe = recipes[key]
    except (KeyError, TypeError):
        recipe = None
    if recipe is None:
        detail = ''
        if target != variant:
            detail = f' (fallback for unknown variant {variant!r})'
        raise RecipeCoverageError(
            f'{label} {event}/{target}: missing recipe{detail}')
    return recipe


def resolve_transient_recipe(event, variant, catalog=DEFAULT_CATALOG,
                             recipes=None) -> Optional[_Recipe]:
    """Resolve a transient recipe from an injectable catalog/recipe table.

    Unknown events are a no-op (``None``).  Unknown variants fall back to the
    event's declared default variant; declared variants with no recipe raise
    :class:`RecipeCoverageError` instead of silently falling back.
    """
    if recipes is None:
        recipes = _TRANSIENT_RECIPES
    return _resolve_recipe(TRANSIENT_KIND, event, variant, catalog, recipes,
                           'transient')


def resolve_layer_recipe(event, variant, catalog=DEFAULT_CATALOG,
                         recipes=None) -> Optional[_LayerRecipe]:
    """Layer counterpart of :func:`resolve_transient_recipe`."""
    if recipes is None:
        recipes = _LAYER_RECIPES
    return _resolve_recipe(LAYER_KIND, event, variant, catalog, recipes,
                           'layer')


def _resolve_transient_recipe(event, variant) -> Optional[_Recipe]:
    # Explicit current-global lookup keeps monkeypatching/tests truthful and
    # avoids binding default arguments to an earlier dictionary object.
    return resolve_transient_recipe(
        event, variant, DEFAULT_CATALOG, _TRANSIENT_RECIPES)


def _resolve_layer_recipe(event, variant) -> Optional[_LayerRecipe]:
    return resolve_layer_recipe(
        event, variant, DEFAULT_CATALOG, _LAYER_RECIPES)


# ---------------------------------------------------------------------------
# Rendering helpers


def _transient_base(recipe: _Recipe, rate: int, prepared=None):
    """Prepared lookup compatibility shim (modal/window build is in prepare)."""
    prep = _prepared_for(rate, prepared)
    return prep.transient_base(recipe)


def prepare(rate: int = RATE, **kwargs):
    """Explicit preparation entry forwarding to :mod:`ds5.synth_preparation`."""
    return synth_preparation.prepare(rate, **kwargs)


def prewarm(rate: int = RATE) -> bool:
    """Compatibility thin wrapper around :func:`prepare`.

    Returns ``True`` when a reusable prepared product is available for
    *rate*; invalid rates or missing/failed SciPy preparation safely return
    ``False``.  No module-global warm-rate table is kept: reuse comes from
    the immutable prepared product cache in :mod:`ds5.synth_preparation`.
    """
    return prepare(rate) is not None


def _render_transient(recipe: _Recipe, intensity: float, pan: float, seed: int,
                      rate: int, prepared=None) -> Tuple[np.ndarray, np.ndarray]:
    """Render one stereo transient voice (float32, pan applied, peak bounded)."""
    rate = int(rate)
    prep = _prepared_for(rate, prepared)
    t, modal, win, wsum = prep.transient_base(recipe)
    n = t.shape[0]
    rng = np.random.default_rng(int(seed) & 0xFFFFFFFFFFFFFFFF)

    # Band-limited stereo noise: common component plus a small private part so
    # the centre stays stable while L/R have slight texture decorrelation.
    raw = rng.standard_normal((2, n))
    a, b = raw[0], raw[1]
    w = max(0.0, min(0.25, float(recipe.width)))
    common = math.sqrt(max(0.0, 1.0 - w))
    private = math.sqrt(w)
    stack = np.empty((2, n), dtype=np.float64)
    stack[0] = common * a + private * b
    stack[1] = common * a - private * b
    bp = _bandpass_sos(rate, recipe.noise_lo, recipe.noise_hi, 4,
                       prepared=prep)
    noise = prep.sosfilt(bp, stack, axis=1)

    noise_env = np.exp(-t / max(float(recipe.noise_tau), 1e-4))
    if recipe.grain > 0.0 and recipe.grain_hz > 0.0:
        phase = ((int(seed) * 2654435761) & 0xFFFF) / 65536.0 * 2.0 * math.pi
        grain_mod = 0.5 + 0.5 * np.cos(2.0 * np.pi * float(recipe.grain_hz) * t + phase)
        noise_env *= (1.0 - float(recipe.grain)) + float(recipe.grain) * grain_mod

    both = np.empty((2, n), dtype=np.float64)
    noise_scale = float(recipe.noise_amp) * noise_env
    both[0] = modal + noise[0] * noise_scale
    both[1] = modal + noise[1] * noise_scale

    # Final band limit, comfortably below the audible range.
    lp = _lowpass_sos(rate, _LOWPASS_HZ, _TRANSIENT_LOWPASS_ORDER,
                      prepared=prep)
    out = prep.sosfilt(lp, both, axis=1)

    # Windowed DC removal: exact zero mean and zero endpoints.
    left = out[0]
    right = out[1]
    c_l = float(np.sum(left * win)) / wsum
    c_r = float(np.sum(right * win)) / wsum
    left = (left - c_l) * win
    right = (right - c_r) * win

    peak = max(float(np.max(np.abs(left))), float(np.max(np.abs(right))))
    if not math.isfinite(peak) or peak <= 1e-12:
        z = np.zeros(n, dtype=np.float32)
        return z, z.copy()

    gain = float(recipe.peak) * _intensity_gain(intensity)
    if gain <= 0.0:
        z = np.zeros(n, dtype=np.float32)
        return z, z.copy()
    scale = gain / peak
    gl, gr = _pan_gains(pan)
    if gl == 0.0:
        left = np.zeros(n, dtype=np.float64)
    else:
        left = left * (scale * gl)
    if gr == 0.0:
        right = np.zeros(n, dtype=np.float64)
    else:
        right = right * (scale * gr)
    left = np.nan_to_num(left, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
    right = np.nan_to_num(right, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
    return left.astype(np.float32), right.astype(np.float32)


class _Voice:
    __slots__ = ('session_id', 'start_pos', 'end_pos', 'recipe', 'intensity',
                 'pan', 'seed', 'wl', 'wr')

    def __init__(self, session_id, start_pos, recipe, intensity, pan, seed, rate):
        self.session_id = session_id
        self.start_pos = int(start_pos)
        self.recipe = recipe
        self.intensity = _clamp(intensity, 0.0, 1.0, 0.0)
        self.pan = _clamp(pan, -1.0, 1.0, 0.0)
        self.seed = int(seed)
        n = max(1, int(round(float(recipe.dur) * rate)))
        self.end_pos = self.start_pos + n
        self.wl: Optional[np.ndarray] = None
        self.wr: Optional[np.ndarray] = None

    def ensure_rendered(self, rate, prepared=None):
        if self.wl is None or self.wr is None:
            self.wl, self.wr = _render_transient(self.recipe, self.intensity,
                                                 self.pan, self.seed, rate,
                                                 prepared=prepared)


class _LayerState:
    __slots__ = (
        'key', 'session_id', 'ident', 'event', 'variant', 'recipe',
        'intensity', 'pan', 'target_pan', 'pan_cur', 'amp_cur', 'target_amp',
        'gain', 'on', 'expire_at', 'age', 'phase_seed', 'rng',
        'sos_bp', 'sos_lp', 'zi_bp_l', 'zi_bp_r', 'zi_lp_l', 'zi_lp_r',
    )

    def __init__(self, key, session_id, ident, event, variant, recipe,
                 intensity, pan, seed, expire_at, rate, prepared=None):
        self.key = key
        self.session_id = int(session_id)
        self.ident = ident
        self.event = event
        self.variant = variant
        self.recipe = recipe
        self.intensity = _clamp(intensity, 0.0, 1.0, 0.0)
        self.pan = _clamp(pan, -1.0, 1.0, 0.0)
        self.target_pan = self.pan
        self.pan_cur = self.pan
        self.target_amp = float(recipe.amp) * _intensity_gain(self.intensity)
        self.amp_cur = self.target_amp
        self.gain = 0.0
        self.on = True
        self.expire_at = int(expire_at)
        self.age = 0
        self.phase_seed = ((int(seed) * 40503) & 0xFFFF) / 65536.0 * 2.0 * math.pi
        self.rng = np.random.default_rng(int(seed) & 0xFFFFFFFFFFFFFFFF)
        prep = _prepared_for(int(rate), prepared)
        self.sos_bp = _bandpass_sos(int(rate), recipe.lo, recipe.hi, 4,
                                    prepared=prep)
        self.sos_lp = _lowpass_sos(int(rate), _LOWPASS_HZ, _LAYER_LOWPASS_ORDER,
                                   prepared=prep)
        self.zi_bp_l = np.zeros((self.sos_bp.shape[0], 2), dtype=np.float64)
        self.zi_bp_r = np.zeros((self.sos_bp.shape[0], 2), dtype=np.float64)
        self.zi_lp_l = np.zeros((self.sos_lp.shape[0], 2), dtype=np.float64)
        self.zi_lp_r = np.zeros((self.sos_lp.shape[0], 2), dtype=np.float64)

    def set_recipe(self, recipe, rate, prepared=None):
        changed = (recipe != self.recipe)
        self.recipe = recipe
        self.target_amp = float(recipe.amp) * _intensity_gain(self.intensity)
        if changed:
            prep = _prepared_for(int(rate), prepared)
            self.sos_bp = _bandpass_sos(int(rate), recipe.lo, recipe.hi, 4,
                                        prepared=prep)
            self.zi_bp_l = np.zeros((self.sos_bp.shape[0], 2), dtype=np.float64)
            self.zi_bp_r = np.zeros((self.sos_bp.shape[0], 2), dtype=np.float64)


# ---------------------------------------------------------------------------
# Synth


class HapticSynth:
    """Deterministic stereo haptic event/layer synthesizer."""

    def __init__(self, rate: int = 48000, prepared=None):
        try:
            r = int(rate)
        except (TypeError, ValueError):
            raise ValueError('rate must be a positive integer') from None
        if r <= 0:
            raise ValueError('rate must be a positive integer')
        if prepared is not None:
            prep_rate = getattr(prepared, 'rate', None)
            if isinstance(prep_rate, bool) or prep_rate is None:
                raise ValueError('prepared rate must match synth rate')
            try:
                prep_rate_int = int(prep_rate)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(
                    'prepared rate must match synth rate') from None
            if prep_rate_int != r:
                raise ValueError('prepared rate must match synth rate')
        self.rate = r
        self._prepared = prepared
        self._sample_pos = 0
        self._voices: List[_Voice] = []
        self._layers: Dict[Tuple[int, object], _LayerState] = {}
        self._dropped = 0
        self._voice_seed_counter = 0
        self._layer_seed_counter = 0
        self._lock = threading.RLock()

    @property
    def prepared(self):
        return self._prepared

    def _ensure_prepared(self):
        prep = self._prepared
        if prep is not None:
            return prep
        prep = synth_preparation.prepare(self.rate, strict=True)
        if prep is None:
            raise RuntimeError(
                f'haptic synth preparation unavailable for rate {self.rate}')
        if int(prep.rate) != self.rate:
            raise ValueError('prepared rate must match synth rate')
        self._prepared = prep
        return prep

    # -- introspection ---------------------------------------------------
    @property
    def sample_pos(self) -> int:
        with self._lock:
            return int(self._sample_pos)

    @property
    def layer_count(self) -> int:
        with self._lock:
            self._expire_layers(self._sample_pos)
            return len(self._layers)

    def _purge_finished_voices(self, pos: Optional[int] = None):
        p = self._sample_pos if pos is None else pos
        if self._voices:
            self._voices = [v for v in self._voices if v.end_pos > p]

    def has_active_voices(self) -> bool:
        with self._lock:
            self._purge_finished_voices()
            return bool(self._voices)

    def has_active_layers(self) -> bool:
        with self._lock:
            self._expire_layers(self._sample_pos)
            return bool(self._layers)

    def active(self) -> bool:
        with self._lock:
            self._purge_finished_voices()
            self._expire_layers(self._sample_pos)
            return bool(self._voices or self._layers)

    def status(self) -> dict:
        with self._lock:
            self._purge_finished_voices()
            self._expire_layers(self._sample_pos)
            return {
                'voices': len(self._voices),
                'layers': len(self._layers),
                'dropped': int(self._dropped),
            }

    # -- commands --------------------------------------------------------
    def handle_event(self, session_id: int, cmd: Event,
                     at_sample: Optional[int] = None) -> None:
        with self._lock:
            if at_sample is not None:
                at_sample = _check_non_negative_int(at_sample, 'at_sample')
                if at_sample < self._sample_pos:
                    raise ValueError('at_sample must be >= sample_pos')
            try:
                event = cmd.event
                variant = cmd.variant
                intensity = cmd.intensity
                pan = cmd.pan
            except AttributeError:
                return
            if not isinstance(event, str):
                return
            if not isinstance(variant, str):
                variant = 'default'
            prep = self._prepared
            if prep is not None:
                recipe = prep.resolve_transient(event, variant)
            else:
                recipe = _resolve_transient_recipe(event, variant)
            if recipe is None:
                return
            gain = _intensity_gain(intensity)
            if gain <= 0.0:
                return
            self._purge_finished_voices()
            if len(self._voices) >= MAX_VOICES:
                # Never pre-render into a full voice pool; drop the newest
                # event (counted) so bursts cannot stall the audio thread.
                # Future-scheduled voices occupy a slot exactly like active
                # ones until the cursor actually reaches them.
                self._dropped += 1
                return
            self._voice_seed_counter += 1
            seed = (0x9E3779B1 * self._voice_seed_counter + 0x51ED270B) & 0xFFFFFFFF
            start_pos = self._sample_pos if at_sample is None else at_sample
            if prep is None:
                prep = self._ensure_prepared()
            voice = _Voice(session_id, start_pos, recipe, intensity, pan,
                           seed, self.rate)
            voice.ensure_rendered(self.rate, prep)  # trigger-time pre-render
            self._voices.append(voice)

    def handle_layer(self, session_id: int, cmd: Layer, lease_ms: int = LEASE_MS) -> None:
        with self._lock:
            try:
                ident = cmd.id
                on = bool(cmd.on)
            except AttributeError:
                return
            key = (int(session_id), ident)
            existing = self._layers.get(key)
            if not on:
                if existing is not None:
                    # Release fades out at the current pan/intensity; off
                    # commands normally omit those fields.
                    existing.on = False
                return
            event = getattr(cmd, 'event', None)
            variant = getattr(cmd, 'variant', 'default')
            if not isinstance(event, str):
                return
            if not isinstance(variant, str):
                variant = 'default'
            prep = self._prepared
            if prep is not None:
                recipe = prep.resolve_layer(event, variant)
            else:
                recipe = _resolve_layer_recipe(event, variant)
            if recipe is None:
                return
            try:
                lease = float(lease_ms)
            except (TypeError, ValueError):
                lease = 1000.0
            if not math.isfinite(lease) or lease < 0.0:
                lease = 0.0
            lease_samples = int(round(lease * self.rate / 1000.0))
            expire_at = self._sample_pos + lease_samples
            intensity = _clamp(getattr(cmd, 'intensity', 0.0), 0.0, 1.0, 0.0)
            pan = _clamp(getattr(cmd, 'pan', 0.0), -1.0, 1.0, 0.0)

            if existing is not None:
                # Update/refresh in place.  Preserve the noise/filter state when
                # the timbre is unchanged so updates stay click-free.
                same_recipe = (existing.event == event and existing.variant == variant
                               and existing.recipe == recipe)
                existing.on = True
                existing.expire_at = expire_at
                existing.intensity = intensity
                existing.pan = pan
                existing.target_pan = pan
                existing.target_amp = float(recipe.amp) * _intensity_gain(intensity)
                if not same_recipe:
                    existing.event = event
                    existing.variant = variant
                    if prep is None:
                        prep = self._ensure_prepared()
                    existing.set_recipe(recipe, self.rate, prepared=prep)
                    existing.age = 0
                return

            # Expire stale layers before capacity checks so a replacement at a
            # lease boundary is not rejected behind fading slots.  Fading
            # layers are still rendered until silence, so active + fading
            # layers share both caps; evict the oldest fading layers first to
            # make room, then reject only if active capacity is genuinely full.
            self._expire_layers(self._sample_pos)
            sid = int(session_id)
            total = len(self._layers)
            if total >= MAX_LAYERS:
                total -= self._evict_fading_layers(
                    needed=total - MAX_LAYERS + 1)
            per_session = sum(1 for l in self._layers.values()
                              if l.session_id == sid)
            if per_session >= MAX_LAYERS_PER_SESSION:
                evicted = self._evict_fading_layers(
                    needed=per_session - MAX_LAYERS_PER_SESSION + 1,
                    session_id=sid)
                per_session -= evicted
                total -= evicted
            if per_session >= MAX_LAYERS_PER_SESSION or total >= MAX_LAYERS:
                self._dropped += 1
                return
            self._layer_seed_counter += 1
            seed = (0x85EBCA6B * self._layer_seed_counter + 0x27D4EB2F) & 0xFFFFFFFF
            if prep is None:
                prep = self._ensure_prepared()
            layer = _LayerState(key, session_id, ident, event, variant, recipe,
                                intensity, pan, seed, expire_at, self.rate,
                                prepared=prep)
            self._layers[key] = layer

    def clear_session(self, session_id: int) -> None:
        with self._lock:
            sid = int(session_id)
            if self._voices:
                self._voices = [v for v in self._voices if v.session_id != sid]
            # Remove this session's layers immediately: no stale layer or
            # capacity reservation can survive a closed/cleared session.
            drop = [k for k, l in self._layers.items() if l.session_id == sid]
            for k in drop:
                del self._layers[k]

    def clear_all(self) -> None:
        with self._lock:
            self._voices.clear()
            self._layers.clear()

    # -- layer expiry ----------------------------------------------------
    def _expire_layers(self, pos: int):
        for layer in self._layers.values():
            if layer.on and pos >= layer.expire_at:
                layer.on = False

    def _evict_fading_layers(self, needed: int = 1, session_id=None) -> int:
        """Drop oldest fading layers to make capacity for new layers.

        Fading layers still consume render time until their 150 ms fade
        completes, so active and fading layers share the same bounded
        capacity.  Active layers are never evicted.
        """
        if needed <= 0:
            return 0
        evicted = 0
        for key, layer in list(self._layers.items()):
            if evicted >= needed:
                break
            if layer.on:
                continue
            if session_id is not None and layer.session_id != int(session_id):
                continue
            del self._layers[key]
            evicted += 1
        return evicted

    # -- rendering -------------------------------------------------------
    def _render_layer_chunk(self, layer: _LayerState, n: int,
                            prepared=None) -> Tuple[np.ndarray, np.ndarray]:
        if n <= 0:
            z = np.zeros(0, dtype=np.float64)
            return z, z.copy()
        prep = prepared if prepared is not None else self._prepared
        if prep is None:
            prep = self._ensure_prepared()
        rate = float(self.rate)

        # Fade envelope: linear per sample toward 1 (on) or 0 (released).
        target_gain = 1.0 if layer.on else 0.0
        g0 = layer.gain
        if abs(target_gain - g0) <= 1e-12:
            fade = np.full(n, target_gain, dtype=np.float64)
            layer.gain = target_gain
        else:
            fade_s = _FADE_IN_S if target_gain > g0 else _FADE_OUT_S
            step = (target_gain - g0)  # magnitude normalized below
            step = math.copysign(1.0 / (max(fade_s, 1e-4) * rate), step)
            g = g0 + step * np.arange(n, dtype=np.float64)
            if step > 0.0:
                g = np.minimum(g, target_gain)
                g_next = min(target_gain, g0 + step * n)
            else:
                g = np.maximum(g, target_gain)
                g_next = max(target_gain, g0 + step * n)
            fade = g
            layer.gain = g_next

        # Smoothed amplitude (recipe gain * intensity curve).
        target_amp = layer.target_amp
        cur_amp = layer.amp_cur
        if abs(target_amp - cur_amp) <= 1e-12:
            amp_vals = target_amp
            layer.amp_cur = target_amp
        else:
            tau = max(_AMP_SMOOTH_S, 1e-4)
            decay = np.exp(-np.arange(1, n + 1, dtype=np.float64) / (rate * tau))
            vals = target_amp + (cur_amp - target_amp) * decay
            amp_vals = vals
            layer.amp_cur = float(vals[-1])

        # Smoothed pan.
        target_pan = layer.target_pan
        cur_pan = layer.pan_cur
        if abs(target_pan - cur_pan) <= 1e-12:
            pan_vals = target_pan
            layer.pan_cur = target_pan
        else:
            tau = max(_PAN_SMOOTH_S, 1e-4)
            decay = np.exp(-np.arange(1, n + 1, dtype=np.float64) / (rate * tau))
            vals = target_pan + (cur_pan - target_pan) * decay
            pan_vals = vals
            layer.pan_cur = float(vals[-1])
        if isinstance(pan_vals, np.ndarray):
            gl = 1.0 - np.maximum(0.0, pan_vals)
            gr = 1.0 + np.minimum(0.0, pan_vals)
        else:
            gl, gr = _pan_gains(pan_vals)

        # Stereo band-limited noise with slight L/R decorrelation.
        pair = layer.rng.standard_normal((2, n))
        a, b = pair[0], pair[1]
        rho = max(0.0, min(1.0, float(layer.recipe.corr)))
        side = math.sqrt(max(0.0, 1.0 - rho * rho))
        nl = a
        nr = rho * a + side * b
        yl, layer.zi_bp_l = prep.sosfilt(layer.sos_bp, nl, zi=layer.zi_bp_l)
        yr, layer.zi_bp_r = prep.sosfilt(layer.sos_bp, nr, zi=layer.zi_bp_r)

        # Slow modulation (wind swell / rain grain / bow tension flutter).
        t = (layer.age + np.arange(n, dtype=np.float64)) / rate
        mod = np.ones(n, dtype=np.float64)
        for j, (mrate, depth) in enumerate(layer.recipe.mods):
            depth = max(0.0, min(1.0, float(depth)))
            if depth <= 0.0 or float(mrate) <= 0.0:
                continue
            phase = layer.phase_seed + j * 1.7
            s = 0.5 + 0.5 * np.sin(2.0 * np.pi * float(mrate) * t + phase)
            mod *= (1.0 - depth) + depth * s
        layer.age += n

        env = fade * amp_vals * mod
        raw_l = yl * env * gl
        raw_r = yr * env * gr
        out_l, layer.zi_lp_l = prep.sosfilt(layer.sos_lp, raw_l,
                                            zi=layer.zi_lp_l)
        out_r, layer.zi_lp_r = prep.sosfilt(layer.sos_lp, raw_r,
                                            zi=layer.zi_lp_r)
        return out_l, out_r

    def _process_chunk(self, n: int) -> Tuple[np.ndarray, np.ndarray]:
        pos = self._sample_pos
        left = np.zeros(n, dtype=np.float64)
        right = np.zeros(n, dtype=np.float64)
        any_audio = False

        # Voices (pre-rendered lazily on first overlap).
        prep = self._prepared
        for voice in self._voices:
            if voice.end_pos <= pos or voice.start_pos >= pos + n:
                continue
            voice.ensure_rendered(self.rate, prep)
            dst = max(0, voice.start_pos - pos)
            src = max(0, pos - voice.start_pos)
            length = min(n - dst, voice.wl.shape[0] - src)
            if length <= 0:
                continue
            left[dst:dst + length] += voice.wl[src:src + length]
            right[dst:dst + length] += voice.wr[src:src + length]
            any_audio = True

        # Layers.
        for layer in list(self._layers.values()):
            if layer.on and pos >= layer.expire_at:
                layer.on = False
            if not layer.on and layer.gain <= 0.0:
                # Fully faded (or never rendered while closing): drop it.
                continue
            el, er = self._render_layer_chunk(layer, n, prepared=prep)
            left += el
            right += er
            any_audio = True

        # Drop voices that finished in this chunk and layers that faded out.
        if self._voices:
            end_pos = pos + n
            self._voices = [v for v in self._voices if v.end_pos > end_pos]
        dead_layers = [k for k, l in self._layers.items()
                       if not l.on and l.gain <= 0.0]
        for k in dead_layers:
            del self._layers[k]

        self._sample_pos = pos + n
        if not any_audio:
            return (np.zeros(n, dtype=np.float32), np.zeros(n, dtype=np.float32))
        left = np.nan_to_num(left, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
        right = np.nan_to_num(right, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
        return left.astype(np.float32), right.astype(np.float32)

    def seek(self, start: int) -> int:
        """Set the render cursor to a future empty position.

        ``start`` must be a non-negative integer and may not move backwards.
        Advancing across a gap is only allowed when no voice or layer state
        exists at the current cursor (including future-scheduled voices), so
        pre-rendered voices and layer filter state can never be invalidated.
        """
        start = _check_non_negative_int(start, 'start')
        with self._lock:
            cursor = self._sample_pos
            if start < cursor:
                raise ValueError('start must be >= sample_pos')
            if start == cursor:
                return int(cursor)
            self._purge_finished_voices()
            self._expire_layers(cursor)
            if self._voices or self._layers:
                raise ValueError('cannot seek past active voices or layers')
            self._sample_pos = start
            return int(self._sample_pos)

    def render_at(self, start: int, n: int):
        """Render ``n`` samples starting exactly at cursor ``start``.

        Unlike :meth:`process`, ``start`` must equal the current cursor; use
        :meth:`seek` to move the cursor across an idle gap.  A zero-length
        render returns empty arrays without purging, expiring layers or
        moving the cursor (matching ``process(0)`` ordering).
        """
        start = _check_non_negative_int(start, 'start')
        n = _check_non_negative_int(n, 'n')
        with self._lock:
            if start != self._sample_pos:
                raise ValueError('start must equal sample_pos')
            if n == 0:
                return (np.zeros(0, dtype=np.float32),
                        np.zeros(0, dtype=np.float32))
            total = n
            self._purge_finished_voices()
            self._expire_layers(self._sample_pos)
            if not self._voices and not self._layers:
                self._sample_pos += total
                return (np.zeros(total, dtype=np.float32),
                        np.zeros(total, dtype=np.float32))
            if total <= HOP:
                return self._process_chunk(total)
            out_l = np.empty(total, dtype=np.float32)
            out_r = np.empty(total, dtype=np.float32)
            done = 0
            while done < total:
                step = min(HOP, total - done)
                wl, wr = self._process_chunk(step)
                out_l[done:done + step] = wl
                out_r[done:done + step] = wr
                done += step
            return out_l, out_r

    def process(self, n: int = 480):
        try:
            total = int(n)
        except (TypeError, ValueError):
            raise ValueError('n must be a non-negative integer') from None
        if total < 0:
            raise ValueError('n must be a non-negative integer')
        with self._lock:
            if total == 0:
                return (np.zeros(0, dtype=np.float32),
                        np.zeros(0, dtype=np.float32))
            return self.render_at(self._sample_pos, total)


__all__ = [
    'HapticSynth', 'RATE', 'HOP', 'MAX_VOICES', 'MAX_LAYERS', 'MAX_LAYERS_PER_SESSION',
    'Event', 'Layer', 'TRANSIENT_VARIANTS', 'LAYER_VARIANTS',
    'RecipeCoverageError', 'build_recipe_tables',
    'resolve_transient_recipe', 'resolve_layer_recipe',
    'prepare', 'prewarm',
]
