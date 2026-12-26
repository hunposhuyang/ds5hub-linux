"""Single runtime authority for speaker sync plans and Bluetooth timebase.

This module is deliberately stdlib-only at import time: capabilities and the
latency budget depend on the same constants and must stay importable without
NumPy/SciPy or engine/bridge/audio modules (ADR-0012).  The Opus encoder
lookahead query is imported lazily only when explicitly requested.

Public surface:

* timebase constants (48 kHz host / 45 kHz BT reservoir / 480-frame Opus
  packets / 200 ms delay limit) as the single source of truth;
* :class:`SyncPlan` / :func:`resolve_sync_plan` and
  :func:`speaker_timebase`, preserving the frozen ADR-0014 truth table and
  deterministic ``measured=False`` offline model;
* :class:`TimebaseSnapshot` (immutable/read-only) and
  :class:`TimebaseAuthority` for explicit lookahead/transport injection,
  plan resolution, delay clamping and fixed 12-field status snapshots.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

SCHEMA_VERSION = 1

# ---------------------------------------------------------------------------
# Single-source timebase constants
# ---------------------------------------------------------------------------

HOST_RATE = 48000
BT_RESERVOIR_RATE = 45000
OPUS_RATE = 48000
OPUS_FRAME_SAMPLES = 480
RESERVOIR_FRAME_SAMPLES = 480
HOST_HOP_FRAMES = 480

BT_PACKET_PERIOD_S = OPUS_FRAME_SAMPLES / BT_RESERVOIR_RATE
BT_PACKET_PERIOD_MS = OPUS_FRAME_SAMPLES / BT_RESERVOIR_RATE * 1000.0

MAX_DELAY_MS = 200.0
MAX_DELAY_FRAMES = int(round(MAX_DELAY_MS * HOST_RATE / 1000.0))
MAX_OPUS_LOOKAHEAD_MS = 1000.0

QUALITY_GROUP_DELAY_SAMPLES = 255.5
QUALITY_GROUP_DELAY_MS = 5.323

HOST_SAMPLE_PERIOD_MS = 1000.0 / HOST_RATE
ENGINE_HOP_MS = HOST_HOP_FRAMES / float(HOST_RATE) * 1000.0

SPEAKER_CUE_STATUS_FIELDS = (
    'cue_enabled',
    'sync_enabled',
    'sync_target',
    'sync_side',
    'sync_noop_no_cue',
    'queued',
    'playing',
    'total_frames',
    'cancelled_queued',
    'cancelled_playing',
    'late_cues',
    'delay_clamped',
)

_VALID_TARGETS = ('none', 'haptic', 'speaker')
_VALID_RESOLVE_TARGETS = ('auto', 'speaker', 'haptic')
_VALID_TRANSPORTS = ('usb', 'bt')
_UNSET = object()


class SpeakerSyncError(ValueError):
    """Stable error carrying a ``speaker_cue_*`` error code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _is_bool_like(value) -> bool:
    if isinstance(value, bool):
        return True
    cls = type(value)
    return cls.__name__ == 'bool_' and cls.__module__.startswith('numpy')


def _round(value, digits=3):
    return round(float(value), digits)


def _bt_packet_period_ms():
    return BT_PACKET_PERIOD_MS


def _validate_opus_lookahead_ms(value):
    """Validate an optional modeled Opus lookahead in milliseconds.

    The value must be finite and within ``0..MAX_OPUS_LOOKAHEAD_MS``.  The
    upper bound prevents huge finite inputs from overflowing frame/history
    arithmetic or producing absurd timing values.  All failures surface as
    the stable ``speaker_sync_invalid_lookahead`` error code.
    """
    if value is None:
        return None
    if _is_bool_like(value):
        raise SpeakerSyncError('speaker_sync_invalid_lookahead')
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise SpeakerSyncError('speaker_sync_invalid_lookahead') from None
    if (not math.isfinite(number)
            or number < 0.0
            or number > MAX_OPUS_LOOKAHEAD_MS):
        raise SpeakerSyncError('speaker_sync_invalid_lookahead')
    return number


def _query_libopus_lookahead():
    """Query OpusEncoder.get_lookahead() without changing codec state."""
    encoder = None
    try:
        from . import btcodec
        encoder = btcodec.OpusEncoder()
        samples = int(encoder.get_lookahead())
        return samples, None
    except Exception as exc:  # pragma: no cover - depends on host libopus
        return None, f'libopus lookahead query failed: {exc}'
    finally:
        if encoder is not None:
            try:
                encoder.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Offline timebase model (measured=False)
# ---------------------------------------------------------------------------

def speaker_timebase(*, downsampler='quality', opus_lookahead_ms=None,
                     libopus_available=False):
    """Deterministic offline speaker timebase model (measured=False).

    Uses the single-source 48 kHz host, 45 kHz reservoir and 480-frame
    @ 45 kHz packet constants (10.667 ms cadence, 93.75 packets/s) encoded
    with a nominal 48 kHz / 480-sample (10 ms) Opus frame.  The quality
    haptics FIR group delay is 5.323 ms; the legacy resampler delay remains
    unknown (None).  Nothing here is a hardware measurement.
    """
    warnings = []
    if downsampler not in ('legacy', 'quality'):
        warnings.append(
            f'unknown downsampler {downsampler!r}; treated as legacy')
        normalized_downsampler = 'legacy'
    else:
        normalized_downsampler = downsampler
    if normalized_downsampler == 'legacy':
        warnings.append(
            'legacy 48k->45k resampler group delay unknown/pending '
            '(legacy_resampler_delay_ms=None)')

    lookahead_ms = None
    lookahead_samples = None
    if opus_lookahead_ms is not None:
        value = _validate_opus_lookahead_ms(opus_lookahead_ms)
        lookahead_ms = value
        try:
            lookahead_samples = int(round(value * 48.0))
        except (OverflowError, ValueError):
            raise SpeakerSyncError(
                'speaker_sync_invalid_lookahead') from None
        if not libopus_available:
            warnings.append(
                'libopus unavailable; using caller-provided '
                'opus_lookahead_ms (get_lookahead is modeled)')
    elif libopus_available:
        samples, error = _query_libopus_lookahead()
        if error is not None:
            warnings.append(error)
        elif samples is not None:
            lookahead_samples = samples
            lookahead_ms = samples / 48.0
    else:
        warnings.append(
            'libopus unavailable: Opus get_lookahead unknown (None); '
            'speaker path timing incomplete')

    period_ms = _bt_packet_period_ms()
    nominal_ms = (
        float(OPUS_FRAME_SAMPLES) / float(OPUS_RATE) * 1000.0)
    packet_rate_hz = (
        float(BT_RESERVOIR_RATE) / float(OPUS_FRAME_SAMPLES))
    nominal_packet_rate_hz = (
        float(OPUS_RATE) / float(OPUS_FRAME_SAMPLES))
    input_frames_per_packet = (
        float(OPUS_FRAME_SAMPLES) * float(HOST_RATE)
        / float(BT_RESERVOIR_RATE))
    first_packet_delay_ms = _round(
        period_ms + (lookahead_ms or 0.0), 3)

    return {
        'schema': 1,
        'measured': False,
        'pending_hardware': True,
        'downsampler': normalized_downsampler,
        'input_rate_hz': int(HOST_RATE),
        'reservoir_rate_hz': int(BT_RESERVOIR_RATE),
        'opus_rate_hz': int(OPUS_RATE),
        'opus_frame_samples': int(OPUS_FRAME_SAMPLES),
        'reservoir_frame_samples': int(RESERVOIR_FRAME_SAMPLES),
        'opus_packet_rate_hz': round(packet_rate_hz, 6),
        'opus_nominal_packet_rate_hz': round(nominal_packet_rate_hz, 6),
        'opus_nominal_frame_ms': _round(nominal_ms, 3),
        'bt_packet_interval_ms': _round(period_ms, 3),
        'bt_packet_interval_exact_ms': period_ms,
        'reservoir_fill_ms': _round(period_ms, 3),
        'frame_period_delta_ms': _round(period_ms - nominal_ms, 3),
        'input_frames_per_packet': round(input_frames_per_packet, 6),
        'quality_group_delay_samples': float(QUALITY_GROUP_DELAY_SAMPLES),
        'quality_group_delay_ms': float(QUALITY_GROUP_DELAY_MS),
        'legacy_resampler_delay_ms': None,
        'opus_lookahead_ms': lookahead_ms,
        'get_lookahead': lookahead_samples,
        'first_packet_delay_ms': first_packet_delay_ms,
        'libopus_available': bool(libopus_available),
        'warnings': warnings,
    }


# ---------------------------------------------------------------------------
# Sync plan resolution (frozen truth table)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SyncPlan:
    sync_target: str
    sync_side: str
    sync_noop_no_cue: bool
    haptic_delay_frames: int
    speaker_delay_frames: int
    delay_clamped: bool
    warnings: list

    def as_dict(self):
        return {
            'sync_target': self.sync_target,
            'sync_side': self.sync_side,
            'sync_noop_no_cue': self.sync_noop_no_cue,
            'haptic_delay_frames': self.haptic_delay_frames,
            'speaker_delay_frames': self.speaker_delay_frames,
            'delay_clamped': self.delay_clamped,
            'warnings': list(self.warnings),
        }


def _delay_ms_to_frames(ms):
    return int(round(float(ms) * 48.0))


def _resolve_delay_value(delay_ms, auto_diff_ms):
    """Return ``(clamped_ms, delay_clamped)`` for manual or auto delay."""
    if delay_ms > 0.0:
        value = delay_ms
        was_clamped = False
    else:
        value = auto_diff_ms
        was_clamped = False
    if value > MAX_DELAY_MS:
        value = MAX_DELAY_MS
        was_clamped = True
    return value, was_clamped


def resolve_sync_plan(cue_enabled, sync_enabled, target, delay_ms, *,
                      transport='usb', downsampler='quality',
                      opus_lookahead_ms=0.0, libopus_available=False):
    """Resolve the frozen P1-08 cue/sync truth table into a ``SyncPlan``."""
    cue_enabled = bool(cue_enabled)
    sync_enabled = bool(sync_enabled)
    if not isinstance(target, str) or target not in _VALID_RESOLVE_TARGETS:
        raise SpeakerSyncError('speaker_cue_invalid_target')
    if (not isinstance(transport, str)
            or transport.lower() not in _VALID_TRANSPORTS):
        raise SpeakerSyncError('speaker_cue_invalid_transport')
    transport = transport.lower()

    lookahead_ms = 0.0
    if opus_lookahead_ms is not None:
        lookahead_ms = _validate_opus_lookahead_ms(opus_lookahead_ms)

    if not sync_enabled:
        return SyncPlan(
            sync_target='none',
            sync_side='none',
            sync_noop_no_cue=False,
            haptic_delay_frames=0,
            speaker_delay_frames=0,
            delay_clamped=False,
            warnings=[],
        )

    if delay_ms is None:
        delay_value = 0.0
    elif _is_bool_like(delay_ms):
        raise SpeakerSyncError('speaker_cue_invalid_delay')
    else:
        try:
            delay_value = float(delay_ms)
        except (TypeError, ValueError, OverflowError):
            raise SpeakerSyncError('speaker_cue_invalid_delay') from None
        if not math.isfinite(delay_value) or delay_value < 0.0:
            raise SpeakerSyncError('speaker_cue_invalid_delay')

    manual_clamped = False
    if delay_value > MAX_DELAY_MS:
        manual_ms = MAX_DELAY_MS
        manual_clamped = True
    else:
        manual_ms = delay_value

    warnings = []
    haptic_ms = 0.0
    speaker_ms = 0.0
    need_model = (
        transport == 'bt'
        and (target == 'auto' or manual_ms == 0.0)
    )
    if transport == 'bt' and need_model:
        if downsampler == 'quality':
            haptic_ms = float(QUALITY_GROUP_DELAY_MS)
        else:
            haptic_ms = 0.0
            warnings.append(
                'BT legacy haptics downsampler delay unknown; modeled as '
                '0.0 ms')
        if not libopus_available:
            warnings.append(
                'libopus unavailable; Opus lookahead unknown/modeled from '
                'provided value')
        if opus_lookahead_ms is None or lookahead_ms <= 0.0:
            warnings.append(
                'Opus lookahead unavailable/zero; modeled as 0.0 ms')
        speaker_ms = lookahead_ms + _bt_packet_period_ms()
    elif transport == 'bt':
        # Manual delay overrides the auto difference; model values are not
        # needed for resolution, but explicit target still needs no diff.
        haptic_ms = (
            float(QUALITY_GROUP_DELAY_MS)
            if downsampler == 'quality' else 0.0)
        speaker_ms = lookahead_ms + _bt_packet_period_ms()

    delay_clamped = False
    if target == 'haptic':
        resolved_target = 'haptic'
        sync_side = 'haptic'
        sync_noop_no_cue = False
        if transport == 'bt':
            auto_diff_ms = max(0.0, speaker_ms - haptic_ms)
        else:
            auto_diff_ms = 0.0
        effective_ms, auto_clamped = _resolve_delay_value(
            manual_ms if manual_ms > 0.0 else 0.0, auto_diff_ms)
        if manual_ms > 0.0:
            delay_clamped = manual_clamped
        else:
            delay_clamped = auto_clamped
    elif target == 'speaker':
        resolved_target = 'speaker'
        if cue_enabled:
            sync_side = 'speaker'
            sync_noop_no_cue = False
        else:
            sync_side = 'none'
            sync_noop_no_cue = True
        if transport == 'bt':
            auto_diff_ms = max(0.0, haptic_ms - speaker_ms)
        else:
            auto_diff_ms = 0.0
        effective_ms, auto_clamped = _resolve_delay_value(
            manual_ms if manual_ms > 0.0 else 0.0, auto_diff_ms)
        if manual_ms > 0.0:
            delay_clamped = manual_clamped
        else:
            delay_clamped = auto_clamped
    else:  # auto
        if transport == 'bt':
            if speaker_ms > haptic_ms:
                selected = 'haptic'
                auto_diff_ms = speaker_ms - haptic_ms
            elif haptic_ms > speaker_ms:
                selected = 'speaker'
                auto_diff_ms = haptic_ms - speaker_ms
            else:
                selected = 'speaker' if cue_enabled else 'haptic'
                auto_diff_ms = 0.0
        else:
            selected = 'speaker' if cue_enabled else 'haptic'
            auto_diff_ms = 0.0
        resolved_target = selected
        if selected == 'speaker':
            if cue_enabled:
                sync_side = 'speaker'
                sync_noop_no_cue = False
            else:
                sync_side = 'none'
                sync_noop_no_cue = True
        else:
            sync_side = 'haptic'
            sync_noop_no_cue = False
        effective_ms, auto_clamped = _resolve_delay_value(
            manual_ms if manual_ms > 0.0 else 0.0, auto_diff_ms)
        if manual_ms > 0.0:
            delay_clamped = manual_clamped
        else:
            delay_clamped = auto_clamped

    if sync_side == 'none':
        haptic_delay_frames = 0
        speaker_delay_frames = 0
    else:
        frames = _delay_ms_to_frames(effective_ms)
        if frames > MAX_DELAY_FRAMES:
            frames = MAX_DELAY_FRAMES
            delay_clamped = True
        if sync_side == 'haptic':
            haptic_delay_frames = frames
            speaker_delay_frames = 0
        else:
            haptic_delay_frames = 0
            speaker_delay_frames = frames

    return SyncPlan(
        sync_target=resolved_target,
        sync_side=sync_side,
        sync_noop_no_cue=sync_noop_no_cue,
        haptic_delay_frames=haptic_delay_frames,
        speaker_delay_frames=speaker_delay_frames,
        delay_clamped=delay_clamped,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Immutable snapshot + runtime authority
# ---------------------------------------------------------------------------

def _freeze_value(value):
    if isinstance(value, Mapping):
        return MappingProxyType(
            {key: _freeze_value(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(item) for item in value)
    return value


def _thaw_value(value):
    if isinstance(value, Mapping):
        return {key: _thaw_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(item) for item in value]
    if isinstance(value, frozenset):
        return [_thaw_value(item) for item in value]
    return value


def _dedupe_warnings(values):
    out = []
    seen = set()
    for value in values:
        try:
            text = str(value)
        except Exception:
            text = repr(value)
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _error_info(exc):
    code = getattr(exc, 'code', None)
    return {
        'type': type(exc).__name__,
        'message': str(exc),
        'code': code if isinstance(code, str) else None,
    }


@dataclass(frozen=True)
class TimebaseSnapshot:
    """Read-only snapshot of resolved timebase, sync plan and provenance."""

    schema: int
    measured: bool
    pending_hardware: bool
    timebase: Mapping
    sync_plan: SyncPlan | None
    provenance: Mapping
    warnings: tuple
    status: Mapping

    def __post_init__(self):
        object.__setattr__(self, 'timebase', _freeze_value(self.timebase))
        object.__setattr__(self, 'provenance', _freeze_value(self.provenance))
        object.__setattr__(self, 'warnings', tuple(self.warnings))
        object.__setattr__(self, 'status', _freeze_value(self.status))

    @property
    def plan(self):
        """Alias for :attr:`sync_plan`."""
        return self.sync_plan

    @property
    def inputs(self):
        """Alias for :attr:`provenance` (injected input provenance)."""
        return self.provenance

    @property
    def input_provenance(self):
        return self.provenance

    def as_dict(self):
        return {
            'schema': self.schema,
            'measured': self.measured,
            'pending_hardware': self.pending_hardware,
            'timebase': _thaw_value(self.timebase),
            'sync_plan': (self.sync_plan.as_dict()
                          if self.sync_plan is not None else None),
            'provenance': _thaw_value(self.provenance),
            'warnings': list(self.warnings),
            'status': _thaw_value(self.status),
        }


def _status_fields_from_plan(plan, cue_enabled, sync_enabled):
    if plan is not None:
        sync_target = plan.sync_target if sync_enabled else 'none'
        sync_side = plan.sync_side if sync_enabled else 'none'
        sync_noop = bool(plan.sync_noop_no_cue) if sync_enabled else False
        delay_clamped = bool(plan.delay_clamped) if sync_enabled else False
    else:
        sync_target = 'none'
        sync_side = 'none'
        sync_noop = False
        delay_clamped = False
    return {
        'cue_enabled': bool(cue_enabled),
        'sync_enabled': bool(sync_enabled),
        'sync_target': sync_target,
        'sync_side': sync_side,
        'sync_noop_no_cue': sync_noop,
        'queued': 0,
        'playing': 0,
        'total_frames': 0,
        'cancelled_queued': 0,
        'cancelled_playing': 0,
        'late_cues': 0,
        'delay_clamped': delay_clamped,
    }


def _status_fields_from_lane(lane_status):
    if isinstance(lane_status, Mapping):
        return {key: lane_status.get(key)
                for key in SPEAKER_CUE_STATUS_FIELDS}
    status_fn = getattr(lane_status, 'status', None)
    if callable(status_fn):
        return {key: status_fn().get(key)
                for key in SPEAKER_CUE_STATUS_FIELDS}
    return {key: None for key in SPEAKER_CUE_STATUS_FIELDS}


class TimebaseAuthority:
    """Explicit-input runtime authority for speaker timebase and sync plans.

    Lookahead input is injected either via a ``lookahead_provider`` callable
    or explicit ``opus_lookahead_ms`` / ``libopus_available`` parameters.
    With no injection (the defaults) the authority reports modeled pending
    semantics: lookahead is treated as unknown/modeled 0.0 ms and libopus is
    unavailable, preserving the historical engine/offline behavior.
    """

    def __init__(self, *, lookahead_provider=None,
                 opus_lookahead_ms=None,
                 libopus_available=False,
                 transport='usb',
                 downsampler='quality'):
        if lookahead_provider is not None and not callable(lookahead_provider):
            raise TypeError('lookahead_provider must be callable or None')
        self._lookahead_provider = lookahead_provider
        self._opus_lookahead_ms = opus_lookahead_ms
        self._libopus_available = bool(libopus_available)
        self._transport = transport
        self._downsampler = downsampler

    # -- input resolution ------------------------------------------------
    @staticmethod
    def _coerce_provider_result(result):
        extra_warnings = []
        if isinstance(result, Mapping):
            lookahead = result.get(
                'opus_lookahead_ms', result.get('lookahead_ms'))
            libopus = result.get(
                'libopus_available', result.get('available', False))
            raw_warnings = result.get('warnings', ())
            if isinstance(raw_warnings, str):
                raw_warnings = (raw_warnings,)
            if isinstance(raw_warnings, (list, tuple)):
                extra_warnings = [str(item) for item in raw_warnings]
            return lookahead, bool(libopus), extra_warnings
        if isinstance(result, (tuple, list)) and len(result) == 2:
            lookahead, libopus = result
            return lookahead, bool(libopus), extra_warnings
        if (hasattr(result, 'opus_lookahead_ms')
                or hasattr(result, 'lookahead_ms')
                or hasattr(result, 'libopus_available')):
            lookahead = getattr(
                result, 'opus_lookahead_ms',
                getattr(result, 'lookahead_ms', None))
            libopus = getattr(result, 'libopus_available', False)
            return lookahead, bool(libopus), extra_warnings
        if (isinstance(result, (int, float))
                and not _is_bool_like(result)):
            return result, True, extra_warnings
        raise TypeError(
            'lookahead provider must return (ms, libopus_available), '
            'a mapping/object with lookahead fields, or None')

    def _resolve_lookahead(self, opus_lookahead_ms=_UNSET,
                           libopus_available=_UNSET):
        """Return ``(ms, available, source, warnings, error)``."""
        warnings = []
        if (opus_lookahead_ms is not _UNSET
                or libopus_available is not _UNSET):
            lookahead = (
                self._opus_lookahead_ms
                if opus_lookahead_ms is _UNSET else opus_lookahead_ms)
            libopus = (
                self._libopus_available
                if libopus_available is _UNSET
                else bool(libopus_available))
            return lookahead, libopus, 'explicit', warnings, None

        provider = self._lookahead_provider
        if provider is not None:
            try:
                result = provider()
            except Exception as exc:
                info = _error_info(exc)
                error = f'{info["type"]}: {info["message"]}'
                warnings.append(
                    f'lookahead provider failed: {error}; using modeled '
                    'pending lookahead (0.0 ms)')
                return None, False, 'provider_error', warnings, error
            if result is None:
                warnings.append(
                    'lookahead provider returned no value; using modeled '
                    'pending lookahead (0.0 ms)')
                return None, False, 'provider_unavailable', warnings, None
            try:
                lookahead, libopus, extra = self._coerce_provider_result(
                    result)
                if lookahead is not None:
                    _validate_opus_lookahead_ms(lookahead)
            except Exception as exc:
                info = _error_info(exc)
                error = f'{info["type"]}: {info["message"]}'
                warnings.append(
                    f'lookahead provider returned invalid input: {error}; '
                    'using modeled pending lookahead (0.0 ms)')
                return None, False, 'provider_error', warnings, error
            warnings.extend(extra)
            return lookahead, bool(libopus), 'provider', warnings, None

        lookahead = self._opus_lookahead_ms
        libopus = self._libopus_available
        source = (
            'modeled_pending'
            if lookahead is None and not libopus else 'explicit')
        return lookahead, libopus, source, warnings, None

    def _safe_timebase(self, downsampler, lookahead, libopus):
        try:
            return speaker_timebase(
                downsampler=downsampler,
                opus_lookahead_ms=lookahead,
                libopus_available=libopus), None
        except Exception as exc:
            info = _error_info(exc)
            fallback_downsampler = (
                downsampler if downsampler in ('legacy', 'quality')
                else 'legacy')
            fallback = speaker_timebase(
                downsampler=fallback_downsampler,
                opus_lookahead_ms=None,
                libopus_available=False)
            return fallback, info

    # -- public authority surface ---------------------------------------
    def timebase(self, *, downsampler=_UNSET, opus_lookahead_ms=_UNSET,
                 libopus_available=_UNSET):
        """Return the deterministic offline timebase model dictionary."""
        effective_downsampler = (
            self._downsampler if downsampler is _UNSET else downsampler)
        lookahead, libopus, _source, _warnings, _error = (
            self._resolve_lookahead(
                opus_lookahead_ms=opus_lookahead_ms,
                libopus_available=libopus_available))
        return speaker_timebase(
            downsampler=effective_downsampler,
            opus_lookahead_ms=lookahead,
            libopus_available=libopus)

    def resolve_plan(self, cue_enabled, sync_enabled, target, delay_ms, *,
                     transport=_UNSET, downsampler=_UNSET,
                     opus_lookahead_ms=_UNSET, libopus_available=_UNSET):
        """Resolve the frozen sync truth table using injected inputs."""
        effective_transport = (
            self._transport if transport is _UNSET else transport)
        effective_downsampler = (
            self._downsampler if downsampler is _UNSET else downsampler)
        lookahead, libopus, _source, _warnings, _error = (
            self._resolve_lookahead(
                opus_lookahead_ms=opus_lookahead_ms,
                libopus_available=libopus_available))
        return resolve_sync_plan(
            cue_enabled, sync_enabled, target, delay_ms,
            transport=effective_transport,
            downsampler=effective_downsampler,
            opus_lookahead_ms=lookahead,
            libopus_available=libopus)

    @staticmethod
    def delay_frames(plan):
        """Apply the single-source 9600-frame (200 ms) delay clamp."""
        if plan is None:
            return 0
        if getattr(plan, 'sync_side', None) != 'speaker':
            return 0
        try:
            frames = int(getattr(plan, 'speaker_delay_frames', 0))
        except (TypeError, ValueError, OverflowError):
            return 0
        if frames <= 0:
            return 0
        return min(frames, int(MAX_DELAY_FRAMES))

    @staticmethod
    def fallback_plan():
        """Return the historical empty fallback plan."""
        return SyncPlan(
            sync_target='none', sync_side='none',
            sync_noop_no_cue=False, haptic_delay_frames=0,
            speaker_delay_frames=0, delay_clamped=False, warnings=[])

    def status_snapshot(self, *, cue_enabled=False, sync_enabled=False,
                        target='auto', delay_ms=0.0,
                        transport=_UNSET, downsampler=_UNSET,
                        plan=_UNSET, lane_status=None,
                        opus_lookahead_ms=_UNSET,
                        libopus_available=_UNSET):
        """Return an immutable :class:`TimebaseSnapshot`.

        ``plan`` may be supplied to reuse an already-resolved plan; when
        omitted and cue/sync is enabled the plan is resolved (with resolver
        exceptions converted into the historical empty fallback plus an
        explicit warning/provenance entry).  When both cue and sync are
        disabled the snapshot keeps ``sync_plan=None`` just like the Engine
        default-off path.
        """
        effective_transport = (
            self._transport if transport is _UNSET else transport)
        effective_downsampler = (
            self._downsampler if downsampler is _UNSET else downsampler)
        lookahead, libopus, source, input_warnings, input_error = (
            self._resolve_lookahead(
                opus_lookahead_ms=opus_lookahead_ms,
                libopus_available=libopus_available))

        warnings = list(input_warnings)
        timebase_model, timebase_error = self._safe_timebase(
            effective_downsampler, lookahead, libopus)
        warnings.extend(timebase_model.get('warnings', ()))
        if timebase_error is not None:
            warnings.append(
                'speaker timebase model failed: '
                f'{timebase_error["type"]}: {timebase_error["message"]}; '
                'using modeled pending model')

        resolver_error = None
        fallback = False
        if plan is not _UNSET:
            resolved_plan = plan
            plan_resolved = plan is not None
        elif not bool(cue_enabled) and not bool(sync_enabled):
            resolved_plan = None
            plan_resolved = False
        else:
            try:
                resolved_plan = self.resolve_plan(
                    cue_enabled, sync_enabled, target, delay_ms,
                    transport=effective_transport,
                    downsampler=effective_downsampler,
                    opus_lookahead_ms=lookahead,
                    libopus_available=libopus)
                plan_resolved = True
            except Exception as exc:
                resolver_error = _error_info(exc)
                warnings.append(
                    'speaker sync plan resolver failed: '
                    f'{resolver_error["type"]}: '
                    f'{resolver_error["message"]}; '
                    'using empty fallback plan')
                resolved_plan = self.fallback_plan()
                plan_resolved = False
                fallback = True

        if resolved_plan is not None:
            warnings.extend(resolved_plan.warnings)

        if lane_status is not None:
            status = _status_fields_from_lane(lane_status)
            status_source = 'lane'
        else:
            status = _status_fields_from_plan(
                resolved_plan, bool(cue_enabled), bool(sync_enabled))
            status_source = 'plan'

        provenance = {
            'transport': effective_transport,
            'downsampler': effective_downsampler,
            'lookahead_source': source,
            'opus_lookahead_ms': lookahead,
            'libopus_available': bool(libopus),
            'lookahead_provider': self._lookahead_provider is not None,
            'lookahead_error': input_error,
            'plan_resolved': plan_resolved,
            'plan_fallback': fallback,
            'resolver_error': resolver_error,
            'timebase_error': timebase_error,
            'cue_enabled': bool(cue_enabled),
            'sync_enabled': bool(sync_enabled),
            'target': target,
            'delay_ms': delay_ms,
            'status_source': status_source,
            'lane_present': lane_status is not None,
        }

        return TimebaseSnapshot(
            schema=SCHEMA_VERSION,
            measured=False,
            pending_hardware=True,
            timebase=timebase_model,
            sync_plan=resolved_plan,
            provenance=provenance,
            warnings=tuple(_dedupe_warnings(warnings)),
            status=status,
        )

    def failure_snapshot(self, error, *, cue_enabled=False,
                         sync_enabled=False, target='auto', delay_ms=0.0,
                         transport='usb', downsampler='legacy',
                         lane_status=None):
        """Build an immutable fallback snapshot for an unexpected failure."""
        info = _error_info(error)
        warnings = [
            'speaker sync plan resolver failed: '
            f'{info["type"]}: {info["message"]}; '
            'using empty fallback plan']
        timebase_model, timebase_error = self._safe_timebase(
            downsampler, None, False)
        warnings.extend(timebase_model.get('warnings', ()))
        plan = self.fallback_plan()
        if lane_status is not None:
            status = _status_fields_from_lane(lane_status)
            status_source = 'lane'
        else:
            status = _status_fields_from_plan(
                plan, bool(cue_enabled), bool(sync_enabled))
            status_source = 'plan'
        provenance = {
            'transport': transport,
            'downsampler': downsampler,
            'lookahead_source': 'modeled_pending',
            'opus_lookahead_ms': None,
            'libopus_available': False,
            'lookahead_provider': self._lookahead_provider is not None,
            'lookahead_error': None,
            'plan_resolved': False,
            'plan_fallback': True,
            'resolver_error': info,
            'timebase_error': timebase_error,
            'cue_enabled': bool(cue_enabled),
            'sync_enabled': bool(sync_enabled),
            'target': target,
            'delay_ms': delay_ms,
            'status_source': status_source,
            'lane_present': lane_status is not None,
        }
        return TimebaseSnapshot(
            schema=SCHEMA_VERSION,
            measured=False,
            pending_hardware=True,
            timebase=timebase_model,
            sync_plan=plan,
            provenance=provenance,
            warnings=tuple(_dedupe_warnings(warnings)),
            status=status,
        )


__all__ = [
    'SCHEMA_VERSION',
    'HOST_RATE',
    'BT_RESERVOIR_RATE',
    'OPUS_RATE',
    'OPUS_FRAME_SAMPLES',
    'RESERVOIR_FRAME_SAMPLES',
    'HOST_HOP_FRAMES',
    'BT_PACKET_PERIOD_S',
    'BT_PACKET_PERIOD_MS',
    'MAX_DELAY_MS',
    'MAX_DELAY_FRAMES',
    'MAX_OPUS_LOOKAHEAD_MS',
    'QUALITY_GROUP_DELAY_SAMPLES',
    'QUALITY_GROUP_DELAY_MS',
    'HOST_SAMPLE_PERIOD_MS',
    'ENGINE_HOP_MS',
    'SPEAKER_CUE_STATUS_FIELDS',
    'SpeakerSyncError',
    'SyncPlan',
    'resolve_sync_plan',
    'speaker_timebase',
    'TimebaseSnapshot',
    'TimebaseAuthority',
]
