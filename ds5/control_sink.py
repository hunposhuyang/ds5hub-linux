"""Field-level output ownership, ControlSink and ControlCoordinator (ADR-0013).

This module is standard-library only (plus the local ``hidproto``/``triggers``
wire helpers).  It intentionally holds no module-level session state: sinks
and coordinators are created per device session and all claims are keyed by
non-reusable tokens.

The P2-09 trigger contract is deliberately minimal: ``TriggerPayload`` only
validates caller-supplied raw 11-byte effect payloads and never interprets
mode semantics.  The only built-in effect is ``triggers.effect_off()``.
"""
from __future__ import annotations

import math
import re
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import hidproto, triggers

# ---------------------------------------------------------------------------
# Control field names and ownership classes
# ---------------------------------------------------------------------------

HEADPHONE_VOLUME = 'headphone_volume'
SPEAKER_VOLUME = 'speaker_volume'
MIC_VOLUME = 'mic_volume'
AUDIO_CONTROL = 'audio_control'
AUDIO_CONTROL2 = 'audio_control2'
TRIGGER_LEFT = 'trigger_left'
TRIGGER_RIGHT = 'trigger_right'
LIGHTBAR_RGB = 'lightbar_rgb'
LED_BRIGHTNESS = 'led_brightness'
PLAYER_LEDS = 'player_leds'
LIGHTBAR_SETUP = 'lightbar_setup'

CONTROL_FIELDS = frozenset({
    HEADPHONE_VOLUME,
    SPEAKER_VOLUME,
    MIC_VOLUME,
    AUDIO_CONTROL,
    AUDIO_CONTROL2,
    TRIGGER_LEFT,
    TRIGGER_RIGHT,
    LIGHTBAR_RGB,
    LED_BRIGHTNESS,
    PLAYER_LEDS,
    LIGHTBAR_SETUP,
})

RESTORABLE_FIELDS = frozenset({
    HEADPHONE_VOLUME,
    SPEAKER_VOLUME,
    MIC_VOLUME,
    AUDIO_CONTROL,
    AUDIO_CONTROL2,
})
TRIGGER_FIELDS = frozenset({TRIGGER_LEFT, TRIGGER_RIGHT})
LED_FIELDS = frozenset({
    LIGHTBAR_RGB,
    LED_BRIGHTNESS,
    PLAYER_LEDS,
    LIGHTBAR_SETUP,
})

VALID_FLAG_KEYS = ('valid_flag0', 'valid_flag1', 'valid_flag2')

# field -> (flag word index 0..2, mask)
FIELD_VALID_FLAGS = {
    HEADPHONE_VOLUME: (0, hidproto.VALID_FLAG0_HEADPHONE_VOLUME),
    SPEAKER_VOLUME: (0, hidproto.VALID_FLAG0_SPEAKER_VOLUME),
    MIC_VOLUME: (0, hidproto.VALID_FLAG0_MIC_VOLUME),
    AUDIO_CONTROL: (0, hidproto.VALID_FLAG0_AUDIO_CONTROL),
    AUDIO_CONTROL2: (1, hidproto.VALID_FLAG1_AUDIO_CONTROL2),
    TRIGGER_LEFT: (0, hidproto.VALID_FLAG0_LEFT_TRIGGER),
    TRIGGER_RIGHT: (0, hidproto.VALID_FLAG0_RIGHT_TRIGGER),
    LIGHTBAR_RGB: (1, hidproto.VALID_FLAG1_LIGHTBAR_CONTROL),
    LED_BRIGHTNESS: (1, hidproto.VALID_FLAG1_LIGHTBAR_CONTROL),
    PLAYER_LEDS: (1, hidproto.VALID_FLAG1_PLAYER_LEDS),
    LIGHTBAR_SETUP: (2, hidproto.VALID_FLAG2_LIGHTBAR_SETUP),
}

RELEASE_LEDS_FLAGS = {
    'valid_flag0': 0,
    'valid_flag1': hidproto.VALID_FLAG1_RELEASE_LEDS,
    'valid_flag2': 0,
}

# ---------------------------------------------------------------------------
# MISSING sentinel
# ---------------------------------------------------------------------------


class _MissingType:
    __slots__ = ()

    def __repr__(self):
        return 'MISSING'

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __reduce__(self):
        return (_get_missing, ())


def _get_missing():
    return MISSING


MISSING = _MissingType()


# ---------------------------------------------------------------------------
# Validation and wire helpers
# ---------------------------------------------------------------------------

_MAC_RE = re.compile(
    r'(?i)(?<![0-9a-f])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![0-9a-f])')
_HEX12_RE = re.compile(r'(?i)(?<![0-9a-f])[0-9a-f]{12}(?![0-9a-f])')
_DEV_RE = re.compile(r'/dev/[^\s,;]+')
_CONTROL_RE = re.compile(r'[\x00-\x1f\x7f]+')
_SAFE_CODE_RE = re.compile(r'[^A-Za-z0-9_.-]')

MAX_ERROR_MESSAGE_LEN = 120
MAX_ERROR_CODE_LEN = 48


def sanitize_error_message(value: Any,
                           max_length: int = MAX_ERROR_MESSAGE_LEN) -> str:
    """Truncate/sanitize a release error message without raw device identity."""
    text = str(value if value is not None else '')
    text = _CONTROL_RE.sub(' ', text).strip()
    text = _MAC_RE.sub('<redacted>', text)
    text = _HEX12_RE.sub('<redacted>', text)
    text = _DEV_RE.sub('<device>', text)
    if len(text) > max_length:
        if max_length <= 3:
            text = text[:max_length]
        else:
            text = text[:max_length - 3] + '...'
    return text or 'control release failed'


def sanitize_error_code(value: Any,
                        max_length: int = MAX_ERROR_CODE_LEN) -> str:
    text = _CONTROL_RE.sub('_', str(value if value is not None else '')).strip()
    text = _SAFE_CODE_RE.sub('_', text)
    text = text[:max_length]
    return text or 'release_failed'


def _validate_u8(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'{name} must be an int in 0..255')
    if not 0 <= value <= 0xFF:
        raise ValueError(f'{name} out of range 0..255: {value!r}')
    return int(value)


def _validate_bounded_int(value: Any, minimum: int, maximum: int,
                          name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'{name} must be an int in {minimum}..{maximum}')
    if not minimum <= value <= maximum:
        raise ValueError(
            f'{name} out of range {minimum}..{maximum}: {value!r}')
    return int(value)


def _validate_rgb(value: Any) -> tuple[int, int, int]:
    if not isinstance(value, (tuple, list)) or len(value) != 3:
        raise ValueError('lightbar_rgb must be a 3-tuple of 0..255 ints')
    return tuple(_validate_u8(component, 'lightbar_rgb') for component in value)


def normalize_field_value(field: str, value: Any) -> Any:
    """Validate and normalize one control field value."""
    if field not in CONTROL_FIELDS:
        raise ValueError(f'unknown control field: {field!r}')
    if value is MISSING:
        raise ValueError(f'{field} must not be MISSING')
    if field in TRIGGER_FIELDS:
        if isinstance(value, TriggerPayload):
            return value.payload
        if isinstance(value, (bytes, bytearray)):
            return TriggerPayload(value).payload
        raise ValueError(f'{field} must be a TriggerPayload or 11-byte payload')
    if field == LIGHTBAR_RGB:
        return _validate_rgb(value)
    if field == PLAYER_LEDS:
        return _validate_bounded_int(value, 0, 31, field)
    return _validate_u8(value, field)


def validate_claim_fields(fields: Any) -> frozenset[str]:
    """Return a validated frozenset of control field names."""
    if isinstance(fields, str):
        items = [fields]
    elif isinstance(fields, Mapping):
        items = list(fields.keys())
    else:
        try:
            items = list(fields)
        except TypeError:
            raise ValueError('control fields must be an iterable of names') from None
    if not items:
        raise ValueError('control fields must not be empty')
    out = set()
    for field in items:
        if not isinstance(field, str) or field not in CONTROL_FIELDS:
            raise ValueError(f'unknown control field: {field!r}')
        out.add(field)
    return frozenset(out)


def normalize_valid_flags(valid_flags: Any) -> dict[str, int]:
    """Normalize caller valid flags into the canonical three-key dict."""
    if valid_flags is None:
        return {key: 0 for key in VALID_FLAG_KEYS}
    if isinstance(valid_flags, bool):
        raise ValueError('valid_flags must be a mapping or 3 values')
    if isinstance(valid_flags, int):
        return {'valid_flag0': _validate_u8(valid_flags, 'valid_flag0'),
                'valid_flag1': 0, 'valid_flag2': 0}
    if isinstance(valid_flags, Mapping):
        aliases = {
            'valid_flag0': 'valid_flag0', 'flag0': 'valid_flag0',
            'valid_flag1': 'valid_flag1', 'flag1': 'valid_flag1',
            'valid_flag2': 'valid_flag2', 'flag2': 'valid_flag2',
        }
        result = {key: 0 for key in VALID_FLAG_KEYS}
        for key, value in valid_flags.items():
            canonical = aliases.get(key)
            if canonical is None:
                raise ValueError(f'unknown valid flag key: {key!r}')
            result[canonical] = _validate_u8(value, canonical)
        return result
    if isinstance(valid_flags, (tuple, list)):
        if len(valid_flags) != 3:
            raise ValueError('valid_flags sequence must have 3 entries')
        return {
            'valid_flag0': _validate_u8(valid_flags[0], 'valid_flag0'),
            'valid_flag1': _validate_u8(valid_flags[1], 'valid_flag1'),
            'valid_flag2': _validate_u8(valid_flags[2], 'valid_flag2'),
        }
    raise ValueError('valid_flags must be a mapping or 3 values')


def derive_valid_flags(fields: Any) -> dict[str, int]:
    """Derive valid flags solely from a field collection (no caller flags)."""
    if isinstance(fields, str):
        iterable = [fields]
    else:
        iterable = list(fields)
    flags = {key: 0 for key in VALID_FLAG_KEYS}
    for field in iterable:
        if field not in CONTROL_FIELDS:
            raise ValueError(f'unknown control field: {field!r}')
        index, mask = FIELD_VALID_FLAGS[field]
        flags[VALID_FLAG_KEYS[index]] |= mask
    return flags


def normalize_write_values(values: Any,
                           allowed_fields: frozenset[str] | None = None,
                           ) -> dict[str, Any]:
    """Validate a write mapping against control fields and claim subset."""
    if isinstance(values, LightState):
        values = values.as_dict()
    elif isinstance(values, TriggerPayload):
        if allowed_fields is not None and len(allowed_fields) == 1:
            field = next(iter(allowed_fields))
            if field in TRIGGER_FIELDS:
                values = {field: values}
            else:
                raise ValueError('TriggerPayload requires a trigger claim')
        else:
            raise ValueError(
                'TriggerPayload requires a single trigger field claim')
    if not isinstance(values, Mapping):
        raise ValueError('control values must be a mapping')
    normalized = {}
    for field, value in values.items():
        if not isinstance(field, str) or field not in CONTROL_FIELDS:
            raise ValueError(f'unknown control field: {field!r}')
        if allowed_fields is not None and field not in allowed_fields:
            raise ValueError(f'control field not claimed: {field}')
        normalized[field] = normalize_field_value(field, value)
    if not normalized:
        raise ValueError('control values must not be empty')
    return normalized


def field_flag(field: str) -> tuple[str, int]:
    """Return (valid_flag key, mask) for one control field."""
    if field not in CONTROL_FIELDS:
        raise ValueError(f'unknown control field: {field!r}')
    index, mask = FIELD_VALID_FLAGS[field]
    return VALID_FLAG_KEYS[index], mask


def valid_fields_in_common(common: bytes | bytearray | memoryview) -> set[str]:
    """Return control fields whose valid flag bit is set in a common47."""
    raw = bytes(common)
    if len(raw) < hidproto.COMMON_SIZE:
        raise ValueError('common output block is shorter than 47 bytes')
    flags = (raw[0], raw[1], raw[38])
    fields = set()
    for field, (index, mask) in FIELD_VALID_FLAGS.items():
        if flags[index] & mask:
            fields.add(field)
    return fields


def read_field_from_common(common: bytes | bytearray | memoryview,
                           field: str) -> Any:
    """Read one control field's value from a 47-byte common output block."""
    if field not in CONTROL_FIELDS:
        raise ValueError(f'unknown control field: {field!r}')
    raw = bytes(common)
    if len(raw) < hidproto.COMMON_SIZE:
        raise ValueError('common output block is shorter than 47 bytes')
    if field == TRIGGER_LEFT:
        start = hidproto.LEFT_EFFECT_OFFSET
        return raw[start:start + hidproto.EFFECT_SIZE]
    if field == TRIGGER_RIGHT:
        start = hidproto.RIGHT_EFFECT_OFFSET
        return raw[start:start + hidproto.EFFECT_SIZE]
    if field == LIGHTBAR_RGB:
        off = hidproto.COMMON_OFFSETS
        return (raw[off['lightbar_red']], raw[off['lightbar_green']],
                raw[off['lightbar_blue']])
    return raw[hidproto.COMMON_OFFSETS[field]]


def write_field_to_common(common: bytearray, field: str, value: Any) -> None:
    """Write one normalized control field into a mutable common47."""
    if field not in CONTROL_FIELDS:
        raise ValueError(f'unknown control field: {field!r}')
    if len(common) < hidproto.COMMON_SIZE:
        raise ValueError('common output block is shorter than 47 bytes')
    normalized = normalize_field_value(field, value)
    if field == TRIGGER_LEFT:
        start = hidproto.LEFT_EFFECT_OFFSET
        common[start:start + hidproto.EFFECT_SIZE] = normalized
    elif field == TRIGGER_RIGHT:
        start = hidproto.RIGHT_EFFECT_OFFSET
        common[start:start + hidproto.EFFECT_SIZE] = normalized
    elif field == LIGHTBAR_RGB:
        off = hidproto.COMMON_OFFSETS
        common[off['lightbar_red']] = normalized[0]
        common[off['lightbar_green']] = normalized[1]
        common[off['lightbar_blue']] = normalized[2]
    else:
        common[hidproto.COMMON_OFFSETS[field]] = normalized


def apply_values_to_common(common: bytearray, values: Mapping[str, Any],
                           valid_flags: Mapping[str, int] | None = None
                           ) -> None:
    """Apply normalized values and OR their valid flags into common47."""
    for field, value in values.items():
        write_field_to_common(common, field, value)
    flags = (derive_valid_flags(values.keys()) if valid_flags is None
             else normalize_valid_flags(valid_flags))
    common[0] |= flags['valid_flag0']
    common[1] |= flags['valid_flag1']
    common[38] |= flags['valid_flag2']


def fields_to_hid_kwargs(values: Mapping[str, Any],
                         valid_flags: Mapping[str, int] | None = None
                         ) -> dict[str, Any]:
    """Build hidproto output-report kwargs for owned fields only."""
    flags = (derive_valid_flags(values.keys()) if valid_flags is None
             else normalize_valid_flags(valid_flags))
    kwargs: dict[str, Any] = {
        'valid_flag0': flags['valid_flag0'],
        'valid_flag1': flags['valid_flag1'],
        'valid_flag2': flags['valid_flag2'],
    }
    for field, value in values.items():
        normalized = normalize_field_value(field, value)
        if field == TRIGGER_LEFT:
            kwargs['left_effect'] = normalized
        elif field == TRIGGER_RIGHT:
            kwargs['right_effect'] = normalized
        elif field == LIGHTBAR_RGB:
            kwargs['lightbar_red'] = normalized[0]
            kwargs['lightbar_green'] = normalized[1]
            kwargs['lightbar_blue'] = normalized[2]
        else:
            kwargs[field] = normalized
    return kwargs


def effect_off_payload() -> bytes:
    """Return the only repository-verifiable trigger effect (off)."""
    raw = bytes(triggers.effect_off())
    if len(raw) != hidproto.EFFECT_SIZE:
        raw = bytes([0x05] + [0] * (hidproto.EFFECT_SIZE - 1))
    return raw


# ---------------------------------------------------------------------------
# Public value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ControlClaim:
    token: Any
    fields: frozenset[str]
    owner: str = 'app'

    def __post_init__(self):
        normalized = validate_claim_fields(self.fields)
        object.__setattr__(self, 'fields', normalized)
        if not isinstance(self.owner, str) or not self.owner:
            raise ValueError('owner must be a non-empty string')


@dataclass(frozen=True)
class TriggerPayload:
    payload: bytes

    def __post_init__(self):
        value = self.payload
        if not isinstance(value, (bytes, bytearray)):
            raise ValueError('trigger payload must be bytes or bytearray')
        if len(value) != hidproto.EFFECT_SIZE:
            raise ValueError(
                f'trigger payload must be {hidproto.EFFECT_SIZE} bytes, '
                f'got {len(value)}')
        object.__setattr__(self, 'payload', bytes(value))

    @property
    def raw(self) -> bytes:
        return self.payload

    @property
    def data(self) -> bytes:
        return self.payload

    def as_bytes(self) -> bytes:
        return self.payload

    def __bytes__(self) -> bytes:
        return self.payload

    def __len__(self) -> int:
        return len(self.payload)

    def hex(self) -> str:
        return self.payload.hex()

    @staticmethod
    def effect_off_payload() -> bytes:
        return effect_off_payload()

    @classmethod
    def effect_off(cls) -> 'TriggerPayload':
        return cls(effect_off_payload())


@dataclass(frozen=True)
class LightState:
    lightbar_rgb: Any = MISSING
    led_brightness: Any = MISSING
    player_leds: Any = MISSING
    lightbar_setup: Any = MISSING

    def __post_init__(self):
        for field in (LIGHTBAR_RGB, LED_BRIGHTNESS, PLAYER_LEDS,
                      LIGHTBAR_SETUP):
            value = getattr(self, field)
            if value is MISSING:
                continue
            normalized = normalize_field_value(field, value)
            object.__setattr__(self, field, normalized)

    def as_dict(self) -> dict[str, Any]:
        out = {}
        for field in (LIGHTBAR_RGB, LED_BRIGHTNESS, PLAYER_LEDS,
                      LIGHTBAR_SETUP):
            value = getattr(self, field)
            if value is not MISSING:
                out[field] = value
        return out

    def fields(self) -> frozenset[str]:
        return frozenset(self.as_dict())


@dataclass(frozen=True)
class ReleaseReport:
    succeeded: int = 0
    failed: int = 0
    attempts: int = 0

    @property
    def ok(self) -> bool:
        return self.failed == 0

    def __bool__(self) -> bool:
        return self.failed == 0


# ---------------------------------------------------------------------------
# Sink interface and shared tracking implementation
# ---------------------------------------------------------------------------


class ControlSink(ABC):
    """Field-level control output sink interface."""

    observability = 'unknown'
    kernel_observable = True

    @abstractmethod
    def claim(self, fields, owner: str = 'app') -> ControlClaim:
        raise NotImplementedError

    @abstractmethod
    def write(self, claim: ControlClaim, values, valid_flags=None) -> bool:
        raise NotImplementedError

    @abstractmethod
    def release(self, claim: ControlClaim) -> bool:
        raise NotImplementedError

    @abstractmethod
    def release_all(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    def snapshot(self) -> dict:
        raise NotImplementedError


class _TrackingControlSink(ControlSink):
    """Shared claim registry, validation, overlay and release policy."""

    def __init__(self, observability: str = 'unknown'):
        self.observability = observability
        self._sink_lock = threading.RLock()
        self._claims: dict[Any, ControlClaim] = {}
        self._next_token = 0
        self._overlay: dict[str, Any] = {}
        self.base_seen: dict[str, bool] = {
            field: False for field in RESTORABLE_FIELDS}
        self.base_values: dict[str, Any] = {}
        self.last_error_code = ''
        self.last_error_message = ''

    # -- hooks ---------------------------------------------------------
    def _is_closed_for_write(self) -> bool:
        return False

    def _is_closed_for_release(self) -> bool:
        return False

    def _perform_write(self, claim: ControlClaim, values: dict[str, Any],
                       valid_flags: dict[str, int], *, release: bool) -> bool:
        raise NotImplementedError

    def _lookup_base_value(self, field: str) -> tuple[bool, Any]:
        return bool(self.base_seen.get(field, False)), self.base_values.get(field)

    def _after_release_success(self, claim: ControlClaim,
                               fields: set[str]) -> None:
        pass

    # -- shared helpers ------------------------------------------------
    def _set_error(self, code: Any, message: Any) -> None:
        self.last_error_code = sanitize_error_code(code)
        self.last_error_message = sanitize_error_message(message)

    def _clear_error(self) -> None:
        self.last_error_code = ''
        self.last_error_message = ''

    def _require_active_claim_locked(self, claim: ControlClaim) -> ControlClaim:
        if not isinstance(claim, ControlClaim):
            raise ValueError('control claim is required')
        active = self._claims.get(claim.token)
        if active is None or active != claim:
            raise ValueError('control claim is not active')
        return active

    def observe_base(self, values: Mapping[str, Any], valid_flags=None):
        """Record host/base values for restorable fields (test helper)."""
        if not isinstance(values, Mapping):
            raise ValueError('base values must be a mapping')
        flags = (None if valid_flags is None
                 else normalize_valid_flags(valid_flags))
        with self._sink_lock:
            for field, value in values.items():
                if field not in RESTORABLE_FIELDS:
                    raise ValueError(
                        f'{field!r} is not a restorable base field')
                normalized = normalize_field_value(field, value)
                self.base_values[field] = normalized
                if flags is None:
                    self.base_seen[field] = True
                else:
                    key, mask = field_flag(field)
                    self.base_seen[field] = bool(flags[key] & mask)
        return self

    set_base_values = observe_base

    # -- ControlSink API ----------------------------------------------
    def claim(self, fields, owner: str = 'app') -> ControlClaim:
        normalized = validate_claim_fields(fields)
        with self._sink_lock:
            self._next_token += 1
            # Instance-scoped prefix keeps tokens non-reusable and distinct
            # between per-session sinks without any module/global counter.
            token = ((id(self) & 0xFFFFFFFFFFFF) << 16) | self._next_token
            claim = ControlClaim(token=token, fields=normalized, owner=owner)
            self._claims[token] = claim
            return claim

    def write(self, claim: ControlClaim, values, valid_flags=None) -> bool:
        with self._sink_lock:
            self._require_active_claim_locked(claim)
            normalized = normalize_write_values(
                values, allowed_fields=claim.fields)
            derived = derive_valid_flags(normalized.keys())
            if valid_flags is not None:
                supplied = normalize_valid_flags(valid_flags)
                if supplied != derived:
                    raise ValueError(
                        'valid_flags do not match written fields')
            if self._is_closed_for_write():
                self._set_error('closed', 'control sink is closed')
                return False
            try:
                ok = bool(self._perform_write(
                    claim, normalized, derived, release=False))
            except Exception as exc:  # pragma: no cover - defensive
                self._set_error(
                    getattr(exc, 'code', None) or type(exc).__name__,
                    exc)
                return False
            if not ok:
                if not self.last_error_code:
                    self._set_error('write_failed', 'control write failed')
                return False
            self._overlay.update(normalized)
            self._clear_error()
            return True

    def release(self, claim: ControlClaim) -> bool:
        with self._sink_lock:
            if not isinstance(claim, ControlClaim):
                raise ValueError('control claim is required')
            active = self._claims.get(claim.token)
            if active is None:
                return True  # idempotent: already released
            if active != claim:
                raise ValueError('control claim mismatch')
            if self._is_closed_for_release():
                self._set_error('closed', 'control sink is closed')
                return False

            fields = set(claim.fields)
            reports: list[tuple[dict[str, Any], dict[str, int]]] = []

            trigger_values = {}
            for field in (TRIGGER_LEFT, TRIGGER_RIGHT):
                if field in fields:
                    trigger_values[field] = effect_off_payload()
            if trigger_values:
                reports.append((
                    trigger_values, derive_valid_flags(trigger_values.keys())))

            restore_values = {}
            for field in sorted(fields & RESTORABLE_FIELDS):
                seen, value = self._lookup_base_value(field)
                if not seen or value is None:
                    continue
                try:
                    restore_values[field] = normalize_field_value(field, value)
                except ValueError:
                    continue
            if restore_values:
                reports.append((
                    restore_values, derive_valid_flags(restore_values.keys())))

            led_fields = fields & LED_FIELDS
            if led_fields:
                other_led_owner = any(
                    other.token != claim.token
                    and bool(set(other.fields) & LED_FIELDS)
                    for other in self._claims.values())
                if not other_led_owner:
                    reports.append((
                        {}, {key: RELEASE_LEDS_FLAGS[key]
                             for key in VALID_FLAG_KEYS}))

            for values, flags in reports:
                try:
                    ok = bool(self._perform_write(
                        claim, values, flags, release=True))
                except Exception as exc:  # pragma: no cover - defensive
                    self._set_error(
                        getattr(exc, 'code', None) or type(exc).__name__,
                        exc)
                    return False
                if not ok:
                    if not self.last_error_code:
                        self._set_error(
                            'release_failed', 'control release failed')
                    return False

            self._claims.pop(claim.token, None)
            for field in fields:
                self._overlay.pop(field, None)
            try:
                self._after_release_success(claim, fields)
            except Exception:  # pragma: no cover - defensive
                pass
            self._clear_error()
            return True

    def release_all(self) -> bool:
        with self._sink_lock:
            claims = list(self._claims.values())
        ok_all = True
        for claim in claims:
            if not self.release(claim):
                ok_all = False
        return ok_all

    def snapshot(self) -> dict:
        with self._sink_lock:
            claims = [
                {'fields': sorted(claim.fields), 'owner': claim.owner}
                for claim in self._claims.values()
            ]
            overlay = {field: _snapshot_value(value)
                       for field, value in self._overlay.items()}
            base_seen = {field: bool(self.base_seen.get(field, False))
                         for field in sorted(RESTORABLE_FIELDS)}
        return {
            'observability': self.observability,
            'kernel_observable': bool(getattr(self, 'kernel_observable', True)),
            'claims': claims,
            'overlay': overlay,
            'base_seen': base_seen,
        }


def _snapshot_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, tuple):
        return list(value)
    return value


# ---------------------------------------------------------------------------
# Concrete sinks
# ---------------------------------------------------------------------------


def _event_is_set(ev: Any) -> bool:
    if ev is None:
        return False
    checker = getattr(ev, 'is_set', None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:
            return False
    try:
        return bool(ev)
    except Exception:
        return False


class MemoryControlSink(_TrackingControlSink):
    """Deterministic in-memory sink for tests and offline tooling."""

    def __init__(self, observability: str = 'memory', *,
                 fail_writes: int = 0, fail_releases: int = 0,
                 fail_write_times: int | None = None,
                 fail_release_times: int | None = None,
                 write_error_code: str = 'injected_write_failure',
                 release_error_code: str = 'injected_release_failure'):
        super().__init__(observability=observability)
        if fail_write_times is not None:
            fail_writes = fail_write_times
        if fail_release_times is not None:
            fail_releases = fail_release_times
        self.write_failures_remaining = _coerce_nonneg_int(
            fail_writes, 'fail_writes')
        self.release_failures_remaining = _coerce_nonneg_int(
            fail_releases, 'fail_releases')
        self.write_error_code = str(write_error_code or
                                    'injected_write_failure')
        self.release_error_code = str(release_error_code or
                                      'injected_release_failure')
        self.write_error_message = 'injected control write failure'
        self.release_error_message = 'injected control release failure'
        self.closed = False
        self.writes: list[dict] = []
        self.releases: list[dict] = []
        self.release_calls: list[dict] = []
        self.flags: list[dict[str, int]] = []
        self.failed_writes = 0
        self.failed_releases = 0

    @property
    def fail_writes(self) -> int:
        return self.write_failures_remaining

    @fail_writes.setter
    def fail_writes(self, value):
        self.write_failures_remaining = _coerce_nonneg_int(
            value, 'fail_writes')

    @property
    def fail_releases(self) -> int:
        return self.release_failures_remaining

    @fail_releases.setter
    def fail_releases(self, value):
        self.release_failures_remaining = _coerce_nonneg_int(
            value, 'fail_releases')

    @property
    def reports(self):
        return [record.get('report', b'') for record in self.writes]

    def fail_next_write(self, count: int = 1, *,
                        error_code: str | None = None,
                        message: str | None = None):
        n = _coerce_positive_int(count, 'count')
        self.write_failures_remaining += n
        if error_code is not None:
            self.write_error_code = str(error_code)
        if message is not None:
            self.write_error_message = str(message)
        return self

    def fail_next_release(self, count: int = 1, *,
                          error_code: str | None = None,
                          message: str | None = None):
        n = _coerce_positive_int(count, 'count')
        self.release_failures_remaining += n
        if error_code is not None:
            self.release_error_code = str(error_code)
        if message is not None:
            self.release_error_message = str(message)
        return self

    def close(self):
        with self._sink_lock:
            self.closed = True
        return self

    def _is_closed_for_write(self) -> bool:
        return bool(self.closed)

    def _is_closed_for_release(self) -> bool:
        return bool(self.closed)

    def _perform_write(self, claim: ControlClaim, values: dict[str, Any],
                       valid_flags: dict[str, int], *, release: bool) -> bool:
        if self.write_failures_remaining > 0:
            self.write_failures_remaining -= 1
            self.failed_writes += 1
            self._set_error(self.write_error_code, self.write_error_message)
            return False
        kwargs = fields_to_hid_kwargs(values, valid_flags)
        try:
            report = bytes(hidproto.bt_output(0, **kwargs))
        except Exception:
            report = b''
        record = {
            'claim': claim,
            'fields': sorted(values),
            'values': dict(values),
            'valid_flags': dict(valid_flags),
            'flags': dict(valid_flags),
            'release': bool(release),
            'seq': 0,
            'report': report,
        }
        self.writes.append(record)
        self.flags.append(dict(valid_flags))
        if release:
            self.releases.append(record)
        return True

    def release(self, claim: ControlClaim) -> bool:
        with self._sink_lock:
            active = self._claims.get(getattr(claim, 'token', None))
            if (active is not None and active == claim
                    and self.release_failures_remaining > 0):
                self.release_failures_remaining -= 1
                self.failed_releases += 1
                self._set_error(
                    self.release_error_code, self.release_error_message)
                self.release_calls.append({
                    'claim': claim,
                    'fields': sorted(claim.fields),
                    'ok': False,
                })
                return False
        result = super().release(claim)
        with self._sink_lock:
            fields = sorted(claim.fields) if isinstance(claim, ControlClaim) else []
            self.release_calls.append({
                'claim': claim,
                'fields': fields,
                'ok': bool(result),
            })
            if not result:
                self.failed_releases += 1
        return result

    def snapshot(self) -> dict:
        base = super().snapshot()
        with self._sink_lock:
            base['writes'] = [dict(record) for record in self.writes]
            base['releases'] = [dict(record) for record in self.releases]
            base['closed'] = bool(self.closed)
        return base


class BtControlSink(_TrackingControlSink):
    """BT bridge sink delegating to BridgeBackend.control_write."""

    observability = 'bridge_bt'
    kernel_observable = True

    def __init__(self, backend: Any):
        super().__init__(observability='bridge_bt')
        self.backend = backend

    def _is_closed_for_write(self) -> bool:
        if bool(getattr(self.backend, '_resources_closed', False)):
            return True
        return _event_is_set(getattr(self.backend, 'stop', None))

    def _is_closed_for_release(self) -> bool:
        return bool(getattr(self.backend, '_resources_closed', False))

    def _perform_write(self, claim: ControlClaim, values: dict[str, Any],
                       valid_flags: dict[str, int], *, release: bool) -> bool:
        writer = getattr(self.backend, 'control_write', None)
        if not callable(writer):
            raise AttributeError('backend has no control_write()')
        try:
            ok = bool(writer(claim, dict(values), dict(valid_flags)))
        except Exception as exc:
            self._set_error(
                getattr(exc, 'code', None) or type(exc).__name__, exc)
            return False
        if not ok:
            message = (getattr(self.backend, 'bt_write_error', None)
                       or 'control write failed')
            self._set_error('bt_write_failed', message)
        return ok

    def _lookup_base_value(self, field: str) -> tuple[bool, Any]:
        getter = getattr(self.backend, 'control_base_value', None)
        if callable(getter):
            try:
                seen, value = getter(field)
                return bool(seen), value
            except Exception:
                return False, None
        return False, None

    def _after_release_success(self, claim: ControlClaim,
                               fields: set[str]) -> None:
        clearer = getattr(self.backend, 'clear_control_overlay', None)
        if callable(clearer):
            clearer(fields)


class HidrawControlSink(_TrackingControlSink):
    """USB hidraw advisory sink.

    It writes ``hidproto.usb_output`` through the link, records local writes
    only, and cannot observe or block concurrent kernel writes.
    """

    observability = 'hidraw_advisory'
    kernel_observable = False

    def __init__(self, link: Any):
        super().__init__(observability='hidraw_advisory')
        self.link = link

    def _is_closed_for_write(self) -> bool:
        if bool(getattr(self.link, '_closed', False)):
            return True
        return _event_is_set(getattr(self.link, 'stop', None))

    def _is_closed_for_release(self) -> bool:
        return bool(getattr(self.link, '_closed', False))

    def _perform_write(self, claim: ControlClaim, values: dict[str, Any],
                       valid_flags: dict[str, int], *, release: bool) -> bool:
        kwargs = fields_to_hid_kwargs(values, valid_flags)
        send = getattr(self.link, 'send_output', None)
        if callable(send):
            result = send(**kwargs)
            return result is not False
        writer = getattr(self.link, 'write', None)
        if callable(writer):
            report = hidproto.usb_output(**kwargs)
            result = writer(bytes(report))
            return result is not False
        raise AttributeError('link has no send_output()/write()')


# ---------------------------------------------------------------------------
# ControlCoordinator
# ---------------------------------------------------------------------------


class _ClaimEntry(dict):
    """Serializable claim view that also supports membership checks by field."""

    def __eq__(self, other):
        if isinstance(other, str):
            return other in self.get('fields', ())
        return dict.__eq__(self, other)

    def __ne__(self, other):
        return not self.__eq__(other)

    __hash__ = None

    def __contains__(self, item):
        if dict.__contains__(self, item):
            return True
        if isinstance(item, str):
            return item in self.get('fields', ())
        return False


def _coerce_nonneg_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f'{name} must be a non-negative int')
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f'{name} must be a non-negative int') from None
    if number < 0:
        raise ValueError(f'{name} must be a non-negative int')
    return number


def _coerce_positive_int(value: Any, name: str) -> int:
    number = _coerce_nonneg_int(value, name)
    if number < 1:
        raise ValueError(f'{name} must be a positive int')
    return number


def _coerce_delay_seconds(retry_delay_ms: Any) -> float:
    if isinstance(retry_delay_ms, bool):
        raise ValueError('retry_delay_ms must be a non-negative number')
    try:
        delay_ms = float(retry_delay_ms)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('retry_delay_ms must be a non-negative number') from None
    if not math.isfinite(delay_ms) or delay_ms < 0.0:
        raise ValueError('retry_delay_ms must be a non-negative number')
    return delay_ms / 1000.0


class ControlCoordinator:
    """Per-session owner of claims, writes, releases and observation state."""

    MODES = ('off', 'observe', 'enforce')
    MAX_CLAIMS = 64

    def __init__(self, sink: ControlSink, mode: str = 'enforce', *,
                 clock=None, sleep=None):
        if not isinstance(mode, str) or mode not in self.MODES:
            raise ValueError(f'invalid control arbiter mode: {mode!r}')
        self.sink = sink
        self.mode = mode
        self._lock = threading.RLock()
        self._claims: dict[Any, ControlClaim] = {}
        self._used_tokens: set[Any] = set()
        self._conflicts: dict[str, int] = {}
        self._failures: dict[Any, dict[str, Any]] = {}
        self._clock = clock
        self._sleep = sleep

    @property
    def kernel_observable(self) -> bool:
        return bool(getattr(self.sink, 'kernel_observable', True))

    def _now(self) -> float:
        if self._clock is None:
            return time.monotonic()
        try:
            return float(self._clock())
        except Exception:
            return time.monotonic()

    def _wait(self, delay_seconds: float) -> None:
        if delay_seconds <= 0:
            return
        sleeper = self._sleep or time.sleep
        sleeper(delay_seconds)

    def claim(self, fields, owner: str = 'app') -> ControlClaim:
        normalized = validate_claim_fields(fields)
        with self._lock:
            if len(self._claims) >= self.MAX_CLAIMS:
                raise ValueError('too many active control claims')
            for existing in self._claims.values():
                overlap = normalized & existing.fields
                if overlap:
                    names = ', '.join(sorted(overlap))
                    raise ValueError(
                        f'control field already claimed: {names}')
            try:
                claim = self.sink.claim(normalized, owner=owner)
            except TypeError:
                claim = self.sink.claim(normalized)
            if not isinstance(claim, ControlClaim):
                raise ValueError('sink returned an invalid control claim')
            if claim.fields != normalized:
                raise ValueError('sink claim fields do not match request')
            if not isinstance(claim.owner, str) or not claim.owner:
                raise ValueError('sink claim has an invalid owner')
            if claim.token in self._used_tokens:
                raise ValueError('control claim token has been reused')
            self._used_tokens.add(claim.token)
            self._claims[claim.token] = claim
            return claim

    def _require_active_locked(self, claim: ControlClaim) -> ControlClaim:
        if not isinstance(claim, ControlClaim):
            raise ValueError('control claim is required')
        active = self._claims.get(claim.token)
        if active is None or active != claim:
            raise ValueError('control claim is not active')
        return active

    def claim_active(self, claim: ControlClaim) -> bool:
        """Return whether *claim* is still held by this coordinator.

        Read-only helper for schedulers that need to distinguish a live claim
        from one released externally (for example by ``Bridge.stop_all()``).
        It does not mutate claims, failures or snapshot state.
        """
        if not isinstance(claim, ControlClaim):
            return False
        with self._lock:
            active = self._claims.get(claim.token)
            return active is not None and active == claim

    def write(self, claim: ControlClaim, values, valid_flags=None) -> bool:
        with self._lock:
            active = self._require_active_locked(claim)
            normalized = normalize_write_values(
                values, allowed_fields=active.fields)
            derived = derive_valid_flags(normalized.keys())
            if valid_flags is not None:
                supplied = normalize_valid_flags(valid_flags)
                if supplied != derived:
                    raise ValueError(
                        'valid_flags do not match written fields')
            if self.mode != 'enforce':
                return False
            try:
                return bool(self.sink.write(active, normalized, derived))
            except Exception:
                return False

    def _attempt_release_locked(self, claim: ControlClaim) -> bool:
        error_code = ''
        error_message = ''
        try:
            result = self.sink.release(claim)
        except Exception as exc:
            result = False
            error_code = str(getattr(exc, 'code', None)
                             or type(exc).__name__)
            error_message = str(exc)
        else:
            if not result:
                error_code = str(
                    getattr(self.sink, 'last_error_code', '') or '')
                error_message = str(
                    getattr(self.sink, 'last_error_message', '') or '')
        if result:
            self._claims.pop(claim.token, None)
            self._failures.pop(claim.token, None)
            return True
        existing = self._failures.get(claim.token)
        attempts = (int(existing['attempts']) + 1) if existing else 1
        failure = {
            'fields': tuple(sorted(claim.fields)),
            'attempts': attempts,
            'error_code': sanitize_error_code(
                error_code or 'release_failed'),
            'error_message': sanitize_error_message(
                error_message or 'control release failed'),
            'last_attempt_monotonic': float(self._now()),
        }
        self._failures[claim.token] = failure
        return False

    def release(self, claim: ControlClaim) -> bool:
        with self._lock:
            if not isinstance(claim, ControlClaim):
                raise ValueError('control claim is required')
            active = self._claims.get(claim.token)
            if active is None:
                return True
            if active != claim:
                raise ValueError('control claim mismatch')
            if self.mode != 'enforce':
                self._claims.pop(claim.token, None)
                self._failures.pop(claim.token, None)
                return True
            return self._attempt_release_locked(claim)

    def _release_claims(self, max_attempts: Any, retry_delay_ms: Any,
                        ) -> ReleaseReport:
        max_attempts = _coerce_positive_int(max_attempts, 'max_attempts')
        delay = _coerce_delay_seconds(retry_delay_ms)
        with self._lock:
            claims = list(self._claims.values())
            if self.mode != 'enforce':
                succeeded = len(claims)
                for claim in claims:
                    self._claims.pop(claim.token, None)
                    self._failures.pop(claim.token, None)
                return ReleaseReport(
                    succeeded=succeeded, failed=0, attempts=0)

        succeeded = 0
        failed = 0
        total_attempts = 0
        for claim in claims:
            released = False
            for attempt in range(max_attempts):
                with self._lock:
                    active = self._claims.get(claim.token)
                    if active is None:
                        released = True
                        break
                    if active != claim:
                        break
                    ok = self._attempt_release_locked(claim)
                    total_attempts += 1
                if ok:
                    succeeded += 1
                    released = True
                    break
                if attempt + 1 < max_attempts:
                    try:
                        self._wait(delay)
                    except Exception:
                        pass
            if not released:
                with self._lock:
                    if claim.token in self._claims:
                        failed += 1
        return ReleaseReport(
            succeeded=succeeded, failed=failed, attempts=total_attempts)

    def release_all(self, max_attempts: int = 2,
                    retry_delay_ms: float = 5) -> ReleaseReport:
        return self._release_claims(max_attempts, retry_delay_ms)

    def release_pending(self, max_attempts: int = 2,
                        retry_delay_ms: float = 5) -> ReleaseReport:
        return self._release_claims(max_attempts, retry_delay_ms)

    def record_foreign_write_conflict(self, field: str,
                                      count: int = 1) -> None:
        if field not in CONTROL_FIELDS:
            raise ValueError(f'unknown control field: {field!r}')
        increment = _coerce_positive_int(count, 'count')
        with self._lock:
            self._conflicts[field] = (
                int(self._conflicts.get(field, 0)) + increment)

    def record_foreign_write_conflicts(self, fields, count: int = 1) -> None:
        if isinstance(fields, str):
            names = [fields]
        else:
            names = list(fields)
        increment = _coerce_positive_int(count, 'count')
        normalized = []
        for field in names:
            if field not in CONTROL_FIELDS:
                raise ValueError(f'unknown control field: {field!r}')
            normalized.append(field)
        if not normalized:
            return
        with self._lock:
            for field in normalized:
                self._conflicts[field] = (
                    int(self._conflicts.get(field, 0)) + increment)

    def snapshot(self) -> dict:
        with self._lock:
            claims = []
            pending = []
            for token, claim in self._claims.items():
                entry = _ClaimEntry({
                    'fields': sorted(claim.fields),
                    'owner': claim.owner,
                })
                claims.append(entry)
                if token in self._failures:
                    pending.append(_ClaimEntry({
                        'fields': sorted(claim.fields),
                        'owner': claim.owner,
                    }))
            failures = []
            for token, failure in self._failures.items():
                if token not in self._claims:
                    continue
                failures.append({
                    'fields': list(failure['fields']),
                    'attempts': int(failure['attempts']),
                    'error_code': str(failure['error_code']),
                    'error_message': str(failure['error_message']),
                    'last_attempt_monotonic': float(
                        failure['last_attempt_monotonic']),
                })
            conflicts = {
                field: int(count)
                for field, count in sorted(self._conflicts.items())
                if count
            }
        return {
            'mode': self.mode,
            'claims': claims,
            'foreign_write_conflicts': conflicts,
            'pending_unreleased': pending,
            'release_failures': failures,
        }


__all__ = [
    'MISSING',
    'CONTROL_FIELDS',
    'RESTORABLE_FIELDS',
    'TRIGGER_FIELDS',
    'LED_FIELDS',
    'FIELD_VALID_FLAGS',
    'RELEASE_LEDS_FLAGS',
    'HEADPHONE_VOLUME',
    'SPEAKER_VOLUME',
    'MIC_VOLUME',
    'AUDIO_CONTROL',
    'AUDIO_CONTROL2',
    'TRIGGER_LEFT',
    'TRIGGER_RIGHT',
    'LIGHTBAR_RGB',
    'LED_BRIGHTNESS',
    'PLAYER_LEDS',
    'LIGHTBAR_SETUP',
    'ControlClaim',
    'TriggerPayload',
    'LightState',
    'ReleaseReport',
    'ControlSink',
    'MemoryControlSink',
    'BtControlSink',
    'HidrawControlSink',
    'ControlCoordinator',
    'effect_off_payload',
    'normalize_field_value',
    'validate_claim_fields',
    'normalize_valid_flags',
    'derive_valid_flags',
    'normalize_write_values',
    'field_flag',
    'valid_fields_in_common',
    'read_field_from_common',
    'write_field_to_common',
    'apply_values_to_common',
    'fields_to_hid_kwargs',
    'sanitize_error_message',
    'sanitize_error_code',
]
