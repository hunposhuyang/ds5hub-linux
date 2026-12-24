"""Pure host haptic catalog and command builders (stdlib-only leaf).

This module is intentionally a dependency leaf: it must not import other
``ds5`` modules, NumPy/SciPy, GI/GTK, or UI code.  It owns:

* the canonical transient-event / layer-event definitions and their default
  intensity/pan ranges;
* the frozen ``Event`` / ``Layer`` command value objects (re-exported by
  ``ds5.event_proto`` and ``ds5.event_synth`` so all three modules expose the
  same classes);
* wire-protocol validation/normalisation helpers (exact legacy error codes,
  messages and field ordering);
* local haptic-studio builders (legacy studio coercion/clamping semantics).

The wire and studio builders deliberately differ: the wire protocol rejects
non-numeric / non-finite values and defaults missing fields, while the local
studio API coerces via ``float()`` and clamps (including NaN/inf behaviour).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

TRANSIENT_KIND = 'transient'
LAYER_KIND = 'layer'
EVENT_KIND = TRANSIENT_KIND
KIND_EVENT = TRANSIENT_KIND
KIND_TRANSIENT = TRANSIENT_KIND
KIND_LAYER = LAYER_KIND
TRANSIENT = TRANSIENT_KIND
EVENT = TRANSIENT_KIND
LAYER = LAYER_KIND
KINDS = (TRANSIENT_KIND, LAYER_KIND)

EVENT_INTENSITY_DEFAULT = 0.6
EVENT_PAN_DEFAULT = 0.0
EVENT_INTENSITY_RANGE = (0.0, 1.0)
EVENT_PAN_RANGE = (-1.0, 1.0)
LAYER_INTENSITY_DEFAULT = 0.4
LAYER_PAN_DEFAULT = 0.0
LAYER_INTENSITY_RANGE = (0.0, 1.0)
LAYER_PAN_RANGE = (-1.0, 1.0)

# Generic aliases kept for callers that do not care about event kind.
DEFAULT_INTENSITY = EVENT_INTENSITY_DEFAULT
DEFAULT_PAN = EVENT_PAN_DEFAULT
INTENSITY_RANGE = EVENT_INTENSITY_RANGE
PAN_RANGE = EVENT_PAN_RANGE

MAX_SEQ = (1 << 53) - 1

MAX_LAYER_ID_LEN = 32
LAYER_ID_MAX_LEN = MAX_LAYER_ID_LEN
LAYER_ID_PATTERN = r'[A-Za-z0-9._-]{1,32}'
LAYER_ID_RE = re.compile(LAYER_ID_PATTERN)


class _Missing:
    """Sentinel distinguishing an omitted argument from an explicit value."""

    __slots__ = ()

    def __repr__(self) -> str:
        return 'MISSING'


MISSING = _Missing()


class CatalogError(ValueError):
    """Base error for catalog/wire/studio validation failures.

    ``code`` mirrors the wire protocol error code so ``event_proto`` can
    translate cleanly without rewriting messages; ``field``/``kind`` carry
    structured context for programmatic callers and tests.
    """

    def __init__(self, code, message='', field=None, kind=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
        self.kind = kind


class UnknownEvent(CatalogError):
    """Event name is not present in the requested catalog kind."""


class UnknownVariant(CatalogError):
    """Variant is not present for the given catalog event."""


class InvalidArgument(CatalogError):
    """Argument/catalog definition is malformed or out of range."""


def _is_finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def _validate_range(field: str, value, kind: str):
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        raise InvalidArgument(
            'bad_request', f'{field} must be a (lo, hi) pair',
            field=field, kind=kind)
    if len(value) != 2:
        raise InvalidArgument(
            'bad_request', f'{field} must be a (lo, hi) pair',
            field=field, kind=kind)
    lo, hi = value
    if not (_is_finite_number(lo) and _is_finite_number(hi)):
        raise InvalidArgument(
            'bad_request', f'{field} bounds must be finite numbers',
            field=field, kind=kind)
    lo = float(lo)
    hi = float(hi)
    if lo > hi:
        raise InvalidArgument(
            'bad_request', f'{field} lower bound exceeds upper bound',
            field=field, kind=kind)
    return (lo, hi)


def _validate_default(field: str, value, bounds, kind: str) -> float:
    if not _is_finite_number(value):
        raise InvalidArgument(
            'bad_request', f'{field} must be a finite number',
            field=field, kind=kind)
    number = float(value)
    lo, hi = bounds
    if number < lo or number > hi:
        raise InvalidArgument(
            'bad_request', f'{field} must be within {bounds}',
            field=field, kind=kind)
    return number


@dataclass(frozen=True)
class EventSpec:
    """Immutable declaration of one transient or layer event."""

    kind: str
    name: str
    variants: tuple = ()
    default_variant: str = 'default'
    intensity_default: float = MISSING
    intensity_range: tuple = EVENT_INTENSITY_RANGE
    pan_default: float = EVENT_PAN_DEFAULT
    pan_range: tuple = EVENT_PAN_RANGE

    def __post_init__(self):
        kind = self.kind
        if kind not in KINDS:
            raise InvalidArgument(
                'bad_request', f'invalid event kind: {kind!r}',
                field='kind', kind=kind)
        name = self.name
        if not isinstance(name, str) or not name:
            raise InvalidArgument(
                'bad_request', 'event name must be a non-empty string',
                field='name', kind=kind)
        variants = self.variants
        if isinstance(variants, (str, bytes)) or not isinstance(
                variants, (tuple, list)):
            raise InvalidArgument(
                'bad_request', 'variants must be a tuple of strings',
                field='variants', kind=kind)
        variants = tuple(variants)
        if not variants:
            raise InvalidArgument(
                'bad_request', 'variants must be non-empty',
                field='variants', kind=kind)
        for variant in variants:
            if not isinstance(variant, str) or not variant:
                raise InvalidArgument(
                    'bad_request', f'invalid variant: {variant!r}',
                    field='variants', kind=kind)
        if len(set(variants)) != len(variants):
            raise InvalidArgument(
                'bad_request', 'variants must not contain duplicates',
                field='variants', kind=kind)
        if self.default_variant != 'default':
            raise InvalidArgument(
                'bad_request', "default_variant must be 'default'",
                field='default_variant', kind=kind)
        if 'default' not in variants:
            raise InvalidArgument(
                'bad_request', "variants must include 'default'",
                field='variants', kind=kind)
        intensity_range = _validate_range(
            'intensity_range', self.intensity_range, kind)
        pan_range = _validate_range('pan_range', self.pan_range, kind)
        raw_intensity_default = self.intensity_default
        if raw_intensity_default is MISSING:
            raw_intensity_default = (
                LAYER_INTENSITY_DEFAULT if kind == LAYER_KIND
                else EVENT_INTENSITY_DEFAULT)
        intensity_default = _validate_default(
            'intensity_default', raw_intensity_default, intensity_range, kind)
        pan_default = _validate_default(
            'pan_default', self.pan_default, pan_range, kind)
        object.__setattr__(self, 'variants', variants)
        object.__setattr__(self, 'intensity_range', intensity_range)
        object.__setattr__(self, 'pan_range', pan_range)
        object.__setattr__(self, 'intensity_default', intensity_default)
        object.__setattr__(self, 'pan_default', pan_default)


class HapticCatalog:
    """Immutable ordered collection of :class:`EventSpec` definitions."""

    __slots__ = ('_specs', '_by_kind', '_by_name')

    def __init__(self, specs=(), *extra_specs):
        ordered = []
        by_kind = {kind: {} for kind in KINDS}
        by_name = {}
        if extra_specs:
            specs = (specs,) + extra_specs
        for spec in _iter_specs(specs):
            if not isinstance(spec, EventSpec):
                raise InvalidArgument(
                    'bad_request', 'catalog entries must be EventSpec instances',
                    field='specs', kind=None)
            if spec.name in by_name:
                raise InvalidArgument(
                    'bad_request', f'duplicate event name: {spec.name}',
                    field='name', kind=spec.kind)
            by_name[spec.name] = spec
            by_kind[spec.kind][spec.name] = spec
            ordered.append(spec)
        object.__setattr__(self, '_specs', tuple(ordered))
        object.__setattr__(self, '_by_kind', by_kind)
        object.__setattr__(self, '_by_name', by_name)

    def __setattr__(self, name, value):
        raise AttributeError('HapticCatalog is immutable')

    def __delattr__(self, name):
        raise AttributeError('HapticCatalog is immutable')

    @staticmethod
    def _check_kind(kind):
        if kind not in KINDS:
            raise InvalidArgument(
                'bad_request', f'invalid event kind: {kind!r}',
                field='kind', kind=kind)

    def events(self, kind):
        """Return event names for ``kind`` in catalog order."""
        self._check_kind(kind)
        return tuple(self._by_kind[kind].keys())

    def spec(self, kind, name):
        """Return the :class:`EventSpec` for ``kind``/``name``."""
        self._check_kind(kind)
        try:
            return self._by_kind[kind][name]
        except (KeyError, TypeError):
            message = ('unknown layer event'
                       if kind == LAYER_KIND else 'unknown event')
            raise UnknownEvent(
                'unsupported_name', message, field='event', kind=kind) from None

    def variants(self, kind, name):
        return self.spec(kind, name).variants

    def default_variant(self, kind, name):
        return self.spec(kind, name).default_variant

    def has(self, kind, name, variant) -> bool:
        if kind not in KINDS:
            return False
        try:
            spec = self._by_kind[kind].get(name)
        except TypeError:
            return False
        if spec is None:
            return False
        return variant in spec.variants

    def require_variant(self, kind, name, variant):
        spec = self.spec(kind, name)
        if not isinstance(variant, str) or variant not in spec.variants:
            message = ('unknown layer variant'
                       if kind == LAYER_KIND else 'unknown event variant')
            raise UnknownVariant(
                'unsupported_name', message, field='variant', kind=kind)
        return variant

    def all_specs(self):
        return self._specs

    def __len__(self) -> int:
        return len(self._specs)

    def __iter__(self):
        return iter(self._specs)


def _iter_specs(specs):
    """Accept the canonical iterable of EventSpecs (plus small mapping forms)."""
    if isinstance(specs, dict):
        # Convenience forms for tests/builders:
        #   {kind: [EventSpec, ...]}
        #   {kind: {name: variants_or_spec, ...}}
        #   {(kind, name): variants_or_spec}
        out = []
        for key, value in specs.items():
            if isinstance(key, tuple) and len(key) == 2:
                kind, name = key
                out.append(_spec_from_mapping_entry(kind, name, value))
            elif key in KINDS:
                if isinstance(value, dict):
                    for name, entry in value.items():
                        out.append(_spec_from_mapping_entry(key, name, entry))
                else:
                    for entry in value:
                        out.append(entry)
            else:
                raise InvalidArgument(
                    'bad_request', f'invalid catalog mapping key: {key!r}',
                    field='specs', kind=None)
        return out
    if isinstance(specs, (str, bytes)) or specs is None:
        raise InvalidArgument(
            'bad_request', 'catalog specs must be an iterable of EventSpec',
            field='specs', kind=None)
    try:
        return list(specs)
    except TypeError:
        raise InvalidArgument(
            'bad_request', 'catalog specs must be an iterable of EventSpec',
            field='specs', kind=None) from None


def _spec_from_mapping_entry(kind, name, value):
    if isinstance(value, EventSpec):
        return value
    if isinstance(value, dict):
        variants = value.get('variants', ())
        default_variant = value.get('default_variant', 'default')
        intensity_default = value.get(
            'intensity_default',
            EVENT_INTENSITY_DEFAULT if kind == TRANSIENT_KIND
            else LAYER_INTENSITY_DEFAULT)
        intensity_range = value.get(
            'intensity_range',
            EVENT_INTENSITY_RANGE if kind == TRANSIENT_KIND
            else LAYER_INTENSITY_RANGE)
        pan_default = value.get(
            'pan_default',
            EVENT_PAN_DEFAULT if kind == TRANSIENT_KIND
            else LAYER_PAN_DEFAULT)
        pan_range = value.get(
            'pan_range',
            EVENT_PAN_RANGE if kind == TRANSIENT_KIND
            else LAYER_PAN_RANGE)
        return EventSpec(
            kind=kind, name=name, variants=variants,
            default_variant=default_variant,
            intensity_default=intensity_default,
            intensity_range=intensity_range,
            pan_default=pan_default, pan_range=pan_range)
    return EventSpec(
        kind=kind, name=name, variants=value,
        intensity_default=EVENT_INTENSITY_DEFAULT if kind == TRANSIENT_KIND
        else LAYER_INTENSITY_DEFAULT,
        intensity_range=EVENT_INTENSITY_RANGE if kind == TRANSIENT_KIND
        else LAYER_INTENSITY_RANGE,
        pan_default=EVENT_PAN_DEFAULT if kind == TRANSIENT_KIND
        else LAYER_PAN_DEFAULT,
        pan_range=EVENT_PAN_RANGE if kind == TRANSIENT_KIND
        else LAYER_PAN_RANGE)


# ---------------------------------------------------------------------------
# Frozen command value objects
#
# Defined here (rather than in event_proto) so the stdlib-only catalog leaf
# owns the protocol-neutral value types.  event_proto/event_synth re-export
# these exact classes.  Moving them changes __module__ for pickles created by
# older releases; compatibility for those legacy pickles is intentionally
# deferred to an ADR / explicit migration decision.


@dataclass(frozen=True)
class Event:
    event: str
    variant: str
    intensity: float
    pan: float
    seq: int | None = None
    due_sample: int | None = None


@dataclass(frozen=True)
class Layer:
    id: str
    on: bool
    event: str | None
    variant: str
    intensity: float
    pan: float


# ---------------------------------------------------------------------------
# Layer id helpers


def validate_layer_id(ident):
    """Validate a wire layer id (ASCII ``[A-Za-z0-9._-]{1,32}``)."""
    if not isinstance(ident, str) or not LAYER_ID_RE.fullmatch(ident):
        raise InvalidArgument(
            'bad_request', 'invalid layer id', field='id', kind=LAYER_KIND)
    return ident


def sanitize_layer_id(ident):
    """Apply the legacy studio layer-id filter/truncation (may return '')."""
    return ''.join(
        ch for ch in str(ident or '')
        if ch.isalnum() or ch in '._-'
    )[:MAX_LAYER_ID_LEN]


# ---------------------------------------------------------------------------
# Wire builders (exact legacy _parse_event/_parse_layer semantics)


def _wire_number(field: str, value, default, lo, hi, kind) -> float:
    if value is MISSING:
        return float(default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidArgument(
            'bad_request', f'{field} must be a finite number',
            field=field, kind=kind)
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise InvalidArgument(
            'bad_request', f'{field} must be a finite number',
            field=field, kind=kind) from None
    if not math.isfinite(number):
        raise InvalidArgument(
            'bad_request', f'{field} must be a finite number',
            field=field, kind=kind)
    if number < lo:
        return float(lo)
    if number > hi:
        return float(hi)
    return number


def build_wire_event(*, event, variant=MISSING, intensity=MISSING,
                     pan=MISSING, seq=MISSING, due_sample=MISSING,
                     **_ignored) -> Event:
    """Build a validated transient Event from wire fields.

    Extra keyword fields (wire objects may carry additional keys) are
    ignored, matching ``_parse_event``'s dict extraction behavior.
    """
    catalog = DEFAULT_CATALOG
    if not isinstance(event, str) or event not in catalog.events(TRANSIENT_KIND):
        raise UnknownEvent(
            'unsupported_name', 'unknown event',
            field='event', kind=TRANSIENT_KIND)
    spec = catalog.spec(TRANSIENT_KIND, event)
    if variant is MISSING:
        variant = 'default'
    if not isinstance(variant, str) or variant not in spec.variants:
        raise UnknownVariant(
            'unsupported_name', 'unknown event variant',
            field='variant', kind=TRANSIENT_KIND)
    intensity_value = _wire_number(
        'intensity', intensity, spec.intensity_default,
        spec.intensity_range[0], spec.intensity_range[1], TRANSIENT_KIND)
    pan_value = _wire_number(
        'pan', pan, spec.pan_default,
        spec.pan_range[0], spec.pan_range[1], TRANSIENT_KIND)
    if seq is MISSING:
        seq_value = None
    else:
        seq_value = seq
        if (isinstance(seq_value, bool) or not isinstance(seq_value, int)
                or seq_value < 0 or seq_value > MAX_SEQ):
            raise InvalidArgument(
                'bad_request', 'seq must be an integer in [0, 2**53-1]',
                field='seq', kind=TRANSIENT_KIND)
    if due_sample is MISSING or due_sample is None:
        due_value = None
    else:
        if (isinstance(due_sample, bool) or not isinstance(due_sample, int)
                or due_sample < 0 or due_sample > MAX_SEQ):
            raise InvalidArgument(
                'bad_request',
                'due_sample must be an integer in [0, 2**53-1]',
                field='due_sample', kind=TRANSIENT_KIND)
        due_value = due_sample
    return Event(event=event, variant=variant,
                 intensity=intensity_value, pan=pan_value, seq=seq_value,
                 due_sample=due_value)


def build_wire_layer(ident, *, on=MISSING, event=MISSING, variant=MISSING,
                     intensity=MISSING, pan=MISSING, **_ignored) -> Layer:
    """Build a validated layer command from wire fields (extra keys ignored)."""
    ident = validate_layer_id(ident)
    catalog = DEFAULT_CATALOG
    if on is MISSING:
        on = True
    if not isinstance(on, bool):
        raise InvalidArgument(
            'bad_request', 'on must be a boolean', field='on', kind=LAYER_KIND)
    if on:
        if not isinstance(event, str) or event not in catalog.events(LAYER_KIND):
            raise UnknownEvent(
                'unsupported_name', 'unknown layer event',
                field='event', kind=LAYER_KIND)
        spec = catalog.spec(LAYER_KIND, event)
        if variant is MISSING:
            variant = 'default'
        if not isinstance(variant, str) or variant not in spec.variants:
            raise UnknownVariant(
                'unsupported_name', 'unknown layer variant',
                field='variant', kind=LAYER_KIND)
        intensity_value = _wire_number(
            'intensity', intensity, spec.intensity_default,
            spec.intensity_range[0], spec.intensity_range[1], LAYER_KIND)
        pan_value = _wire_number(
            'pan', pan, spec.pan_default,
            spec.pan_range[0], spec.pan_range[1], LAYER_KIND)
        return Layer(id=ident, on=True, event=event, variant=variant,
                     intensity=intensity_value, pan=pan_value)

    # Off commands still validate explicitly provided fields in legacy order:
    # event -> variant -> intensity -> pan, then return canonical off values.
    if event is not MISSING:
        if not isinstance(event, str) or event not in catalog.events(LAYER_KIND):
            raise UnknownEvent(
                'unsupported_name', 'unknown layer event',
                field='event', kind=LAYER_KIND)
        spec = catalog.spec(LAYER_KIND, event)
        if variant is not MISSING:
            if not isinstance(variant, str) or variant not in spec.variants:
                raise UnknownVariant(
                    'unsupported_name', 'unknown layer variant',
                    field='variant', kind=LAYER_KIND)
    elif variant is not MISSING:
        if not isinstance(variant, str) or variant != 'default':
            raise UnknownVariant(
                'unsupported_name', 'unknown layer variant',
                field='variant', kind=LAYER_KIND)
    _wire_number(
        'intensity', intensity, LAYER_INTENSITY_DEFAULT,
        LAYER_INTENSITY_RANGE[0], LAYER_INTENSITY_RANGE[1], LAYER_KIND)
    _wire_number(
        'pan', pan, LAYER_PAN_DEFAULT,
        LAYER_PAN_RANGE[0], LAYER_PAN_RANGE[1], LAYER_KIND)
    return Layer(id=ident, on=False, event=None, variant='default',
                 intensity=0.0, pan=0.0)


# ---------------------------------------------------------------------------
# Local haptic-studio builders (legacy studio_event/studio_layer semantics)


def build_studio_event(event, variant='default', intensity=1.0,
                       pan=0.0) -> Event:
    """Build a local studio Event using legacy coercion/clamping semantics."""
    catalog = DEFAULT_CATALOG
    event = str(event)
    variant = str(variant or 'default')
    if event not in catalog.events(TRANSIENT_KIND):
        raise UnknownEvent(
            'unsupported_name', 'unknown event',
            field='event', kind=TRANSIENT_KIND)
    spec = catalog.spec(TRANSIENT_KIND, event)
    if variant not in spec.variants:
        raise UnknownVariant(
            'unsupported_name', 'unknown event variant',
            field='variant', kind=TRANSIENT_KIND)
    # Validation above intentionally happens before float(): invalid
    # event/variant combinations return False in the engine even when a
    # non-convertible intensity/pan value (e.g. 10**400) is supplied.
    intensity = max(0.0, min(1.0, float(intensity)))
    pan = max(-1.0, min(1.0, float(pan)))
    return Event(event=event, variant=variant, intensity=intensity, pan=pan)


def build_studio_layer(ident, event=None, variant='default', intensity=1.0,
                       pan=0.0, on=True) -> Layer:
    """Build a local studio Layer using legacy sanitize/coercion semantics."""
    catalog = DEFAULT_CATALOG
    clean = sanitize_layer_id(ident)
    if not clean:
        raise InvalidArgument(
            'bad_request', 'invalid layer id', field='id', kind=LAYER_KIND)
    on = bool(on)
    if not on:
        # Off commands ignore all other (possibly invalid) arguments.
        return Layer(id=clean, on=False, event=None, variant='default',
                     intensity=0.0, pan=0.0)
    event = str(event or '')
    variant = str(variant or 'default')
    if event not in catalog.events(LAYER_KIND):
        raise UnknownEvent(
            'unsupported_name', 'unknown layer event',
            field='event', kind=LAYER_KIND)
    spec = catalog.spec(LAYER_KIND, event)
    if variant not in spec.variants:
        raise UnknownVariant(
            'unsupported_name', 'unknown layer variant',
            field='variant', kind=LAYER_KIND)
    intensity = max(0.0, min(1.0, float(intensity)))
    pan = max(-1.0, min(1.0, float(pan)))
    return Layer(id=clean, on=True, event=event, variant=variant,
                 intensity=intensity, pan=pan)


# ---------------------------------------------------------------------------
# Default catalog (existing 11/46 transient and 2/5 layer tables)


def _transient_spec(name, variants):
    return EventSpec(
        kind=TRANSIENT_KIND, name=name, variants=tuple(variants),
        default_variant='default',
        intensity_default=EVENT_INTENSITY_DEFAULT,
        intensity_range=EVENT_INTENSITY_RANGE,
        pan_default=EVENT_PAN_DEFAULT,
        pan_range=EVENT_PAN_RANGE)


def _layer_spec(name, variants):
    return EventSpec(
        kind=LAYER_KIND, name=name, variants=tuple(variants),
        default_variant='default',
        intensity_default=LAYER_INTENSITY_DEFAULT,
        intensity_range=LAYER_INTENSITY_RANGE,
        pan_default=LAYER_PAN_DEFAULT,
        pan_range=LAYER_PAN_RANGE)


DEFAULT_CATALOG = HapticCatalog((
    _transient_spec('weapon.fire',
                    ('pistol', 'rifle', 'smg', 'shotgun', 'sniper', 'bow',
                     'default')),
    _transient_spec('combat.parry', ('perfect', 'normal', 'default')),
    _transient_spec('combat.block', ('default',)),
    _transient_spec('combat.clash', ('steel', 'wood', 'stone', 'default')),
    _transient_spec('combat.hit', ('light', 'heavy', 'flesh', 'default')),
    _transient_spec('motion.footstep',
                    ('grass', 'stone', 'wood', 'metal', 'gravel', 'sand',
                     'snow', 'water', 'mud', 'leaves', 'ice', 'default')),
    _transient_spec('motion.swing', ('blade', 'default')),
    _transient_spec('motion.land', ('light', 'heavy', 'default')),
    _transient_spec('motion.bow_release', ('arrow', 'default')),
    _transient_spec('ui.tick', ('move', 'confirm', 'cancel', 'error',
                                'default')),
    _transient_spec('impact', ('blunt', 'explosion', 'default')),
    _layer_spec('ambience.weather', ('wind', 'rain', 'default')),
    _layer_spec('motion.bow_draw', ('taut', 'default')),
))

# Convenience plain-dict views generated from the catalog (same order/type as
# the historical ``event_proto`` tables; callers may mutate their own copies).
TRANSIENT_VARIANTS = {
    spec.name: spec.variants
    for spec in DEFAULT_CATALOG.all_specs()
    if spec.kind == TRANSIENT_KIND
}
LAYER_VARIANTS = {
    spec.name: spec.variants
    for spec in DEFAULT_CATALOG.all_specs()
    if spec.kind == LAYER_KIND
}


__all__ = [
    'TRANSIENT_KIND', 'LAYER_KIND', 'EVENT_KIND', 'KIND_EVENT',
    'KIND_TRANSIENT', 'KIND_LAYER', 'TRANSIENT', 'EVENT', 'LAYER', 'KINDS',
    'MISSING', 'EventSpec', 'HapticCatalog', 'DEFAULT_CATALOG',
    'TRANSIENT_VARIANTS', 'LAYER_VARIANTS',
    'Event', 'Layer',
    'CatalogError', 'UnknownEvent', 'UnknownVariant', 'InvalidArgument',
    'EVENT_INTENSITY_DEFAULT', 'EVENT_PAN_DEFAULT', 'EVENT_INTENSITY_RANGE',
    'EVENT_PAN_RANGE', 'LAYER_INTENSITY_DEFAULT', 'LAYER_PAN_DEFAULT',
    'LAYER_INTENSITY_RANGE', 'LAYER_PAN_RANGE',
    'DEFAULT_INTENSITY', 'DEFAULT_PAN', 'INTENSITY_RANGE', 'PAN_RANGE',
    'MAX_SEQ', 'MAX_LAYER_ID_LEN', 'LAYER_ID_MAX_LEN', 'LAYER_ID_PATTERN',
    'LAYER_ID_RE',
    'validate_layer_id', 'sanitize_layer_id',
    'build_wire_event', 'build_wire_layer',
    'build_studio_event', 'build_studio_layer',
]
