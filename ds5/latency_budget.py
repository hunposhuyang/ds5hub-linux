"""Static host/USB/BT latency budget model (P0-03, stdlib only).

This module deliberately does **not** claim that any end-to-end latency target
is met.  Every component is marked ``measured=False`` and
``pending_hardware=True``: values are design/configuration constants or
ranges, not measurements.  Hardware loopback measurements (USB and BT
separately) remain pending and must be produced with ``tools/latency_probe.py``
on real hardware.

The returned dictionary has a stable schema::

    {
        'schema': 1,
        'measured': False,
        'pending_hardware': True,
        'components': [
            {
                'name': ..., 'path': ..., 'unit': ...,
                'value': ..., 'min': ..., 'max': ...,
                'measured': False, 'pending_hardware': True,
                'note': ...,
            },
            ...
        ],
    }

Components with a single value use ``value``; range components expose
``value`` (the configured/selected value when applicable) and ``min``/``max``.
Unknown components use ``value=None`` and state that in ``note``.
"""
from __future__ import annotations

import math

from .timebase import (
    BT_PACKET_PERIOD_MS,
    HOST_HOP_FRAMES,
    HOST_RATE,
    MAX_DELAY_MS,
    QUALITY_GROUP_DELAY_SAMPLES,
)

SCHEMA_VERSION = 1

_DEFAULT_RATE = HOST_RATE
_DEFAULT_OUTPUT_LATENCY_MS = 20.0
_DEFAULT_CAPTURE_LATENCY_MS = 20.0
_DEFAULT_CAPTURE_PROCESS_TIME_MS = 10.0
_DEFAULT_COMPENSATION_DELAY_SAMPLES = 0
_DEFAULT_SPEAKER_DELAY_MS = 0.0

_HOST_SAMPLE_PERIOD_MS = 1000.0 / _DEFAULT_RATE          # 0.020833...
_ENGINE_HOP_MS = (
    float(HOST_HOP_FRAMES) / _DEFAULT_RATE * 1000.0)     # 10.0
_BT_STREAM_PERIOD_MS = BT_PACKET_PERIOD_MS               # 10.666...
_QUALITY_GROUP_DELAY_SAMPLES = QUALITY_GROUP_DELAY_SAMPLES
_QUALITY_GROUP_DELAY_MS = (
    _QUALITY_GROUP_DELAY_SAMPLES / _DEFAULT_RATE * 1000.0)  # 5.323
_PROFILE_DELAY_MAX_SAMPLES = 1024
_PROFILE_DELAY_MAX_MS = (
    _PROFILE_DELAY_MAX_SAMPLES / _DEFAULT_RATE * 1000.0)   # 21.333
_SPEAKER_DELAY_MAX_MS = MAX_DELAY_MS


def _round(value, digits=6):
    if value is None:
        return None
    return round(float(value), digits)


def _finite_float(value, default=None):
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _optional_number(value):
    if value is None:
        return None
    if callable(value):
        try:
            value = value()
        except Exception:
            return None
    return _finite_float(value, None)


def _component(name, path, unit, value=None, *, min_value=None, max_value=None,
               note=''):
    return {
        'name': name,
        'path': path,
        'unit': unit,
        'value': value,
        'min': min_value,
        'max': max_value,
        'measured': False,
        'pending_hardware': True,
        'note': note,
    }


def _output_process_ms(output_latency_ms):
    """Derive the Pulse process-time from output latency (PwOut rule).

    Production PwOut uses ``10 if latency == 20 else max(1, int(latency)//2)``
    (integer floor division, clamped to at least 1 ms).
    """
    latency = _finite_float(output_latency_ms, _DEFAULT_OUTPUT_LATENCY_MS)
    if latency is None:
        latency = _DEFAULT_OUTPUT_LATENCY_MS
    if latency == _DEFAULT_OUTPUT_LATENCY_MS:
        return 10
    return max(1, int(latency) // 2)


def build_latency_budget(downsampler='legacy', output_latency_ms=None,
                         capture_latency_ms=None,
                         capture_process_time_ms=None,
                         compensation_delay_samples=None,
                         speaker_delay_ms=None, opus_lookahead_ms=None,
                         output_process_time_ms=None):
    """Build the static latency budget component table.

    All arguments are optional and default to the v0.3.8/opt-in defaults.
    Nothing in the returned structure is a hardware measurement.
    """
    if downsampler not in ('legacy', 'quality'):
        downsampler = 'legacy'

    if output_latency_ms is None:
        output_latency_ms = _DEFAULT_OUTPUT_LATENCY_MS
    output_latency_ms = _finite_float(
        output_latency_ms, _DEFAULT_OUTPUT_LATENCY_MS)
    if output_latency_ms is None:
        output_latency_ms = _DEFAULT_OUTPUT_LATENCY_MS

    if capture_latency_ms is None:
        capture_latency_ms = _DEFAULT_CAPTURE_LATENCY_MS
    capture_latency_ms = _finite_float(
        capture_latency_ms, _DEFAULT_CAPTURE_LATENCY_MS)
    if capture_latency_ms is None:
        capture_latency_ms = _DEFAULT_CAPTURE_LATENCY_MS

    if capture_process_time_ms is None:
        capture_process_time_ms = _DEFAULT_CAPTURE_PROCESS_TIME_MS
    capture_process_time_ms = _finite_float(
        capture_process_time_ms, _DEFAULT_CAPTURE_PROCESS_TIME_MS)
    if capture_process_time_ms is None:
        capture_process_time_ms = _DEFAULT_CAPTURE_PROCESS_TIME_MS

    if output_process_time_ms is None:
        output_process_time_ms = _output_process_ms(output_latency_ms)
    else:
        output_process_time_ms = _finite_float(
            output_process_time_ms, _output_process_ms(output_latency_ms))
        if output_process_time_ms is None:
            output_process_time_ms = _output_process_ms(output_latency_ms)

    if compensation_delay_samples is None:
        compensation_delay_samples = _DEFAULT_COMPENSATION_DELAY_SAMPLES
    compensation_delay_samples = _finite_float(
        compensation_delay_samples, float(_DEFAULT_COMPENSATION_DELAY_SAMPLES))
    if compensation_delay_samples is None:
        compensation_delay_samples = float(_DEFAULT_COMPENSATION_DELAY_SAMPLES)
    # Preserve an integer-looking sample count for readability.
    if compensation_delay_samples.is_integer():
        compensation_delay_samples = int(compensation_delay_samples)
    compensation_delay_ms = _round(
        float(compensation_delay_samples) / _DEFAULT_RATE * 1000.0, 3)

    if speaker_delay_ms is None:
        speaker_delay_ms = _DEFAULT_SPEAKER_DELAY_MS
    speaker_delay_ms = _finite_float(
        speaker_delay_ms, _DEFAULT_SPEAKER_DELAY_MS)
    if speaker_delay_ms is None:
        speaker_delay_ms = _DEFAULT_SPEAKER_DELAY_MS

    opus_lookahead = _optional_number(opus_lookahead_ms)
    if opus_lookahead is not None:
        opus_lookahead = _round(opus_lookahead, 6)

    quality_note = (
        'QualityHapticDownsampler 512-tap linear-phase FIR group delay '
        '(255.5 samples @ 48 kHz); design value, not measured'
        + ('; selected downsampler' if downsampler == 'quality'
           else '; optional (legacy selected)'))
    legacy_note = (
        'Legacy HapticDownsampler 48k->45k linear resampler + 15:1 '
        'rectangular average; effective group delay not formally '
        'characterized (unknown/pending)'
        + ('; selected downsampler' if downsampler == 'legacy'
           else '; optional (quality selected)'))

    components = [
        _component(
            'host_sample_period_ms', 'host', 'ms',
            _round(_HOST_SAMPLE_PERIOD_MS, 6),
            note='One host sample at 48 kHz = 1/48000 s (0.020833 ms); '
                 'host sample granularity'),
        _component(
            'engine_hop_ms', 'host', 'ms', _round(_ENGINE_HOP_MS, 6),
            note='Engine block/HOP = 480 samples @ 48 kHz = 10 ms; '
                 'event/due quantization granularity'),
        _component(
            'usb_uac_packet_ms', 'usb', 'ms', 1.0,
            note='USB UAC packet/service granularity (1 ms); physical '
                 'transport pending hardware measurement'),
        _component(
            'usb_host_buffer_ms', 'usb', 'ms', _round(output_latency_ms, 6),
            note='Host output buffer configured via audio_output_latency_ms; '
                 'USB host buffer, not a measured end-to-end value'),
        _component(
            'audio_output_latency_ms', 'audio', 'ms',
            _round(output_latency_ms, 6), min_value=2.0, max_value=1000.0,
            note='Configured audio_output_latency_ms (PwOut/pacat latency; '
                 'default 20 ms)'),
        _component(
            'audio_output_process_time_ms', 'audio', 'ms',
            _round(output_process_time_ms, 6), min_value=1.0,
            max_value=1000.0,
            note='Derived PwOut process time (10 ms at latency 20 ms, '
                 'else max(1, int(latency)//2)); not a measurement'),
        _component(
            'audio_capture_latency_ms', 'audio', 'ms',
            _round(capture_latency_ms, 6), min_value=2.0, max_value=1000.0,
            note='Configured audio_capture_latency_ms (MonitorTap/MicBridge; '
                 'default 20 ms)'),
        _component(
            'audio_capture_process_time_ms', 'audio', 'ms',
            _round(capture_process_time_ms, 6), min_value=1.0,
            max_value=100.0,
            note='Configured audio_capture_process_time_ms (Pulse path '
                 'clamped <= capture latency; default 10 ms)'),
        _component(
            'bt_stream_period_ms', 'bt', 'ms', _round(_BT_STREAM_PERIOD_MS, 3),
            note='BT packet cadence = 480 frames @ 45 kHz = 10.667 ms '
                 '(3 kHz haptics 64 B / 32 frames)'),
        _component(
            'bt_controller_buffer_0x10_ms', 'bt', 'ms', 28.0,
            note='Controller buffer depth byte 0x10 approximate 28 ms '
                 '(optional weak-link setting; pending hardware)'),
        _component(
            'bt_controller_buffer_0x20_ms', 'bt', 'ms', 40.0,
            note='Controller buffer depth byte 0x20 approximate 40 ms '
                 '(STREAM_DEFAULT_LATENCY); pending hardware'),
        _component(
            'bt_controller_buffer_0x40_ms', 'bt', 'ms', 62.5,
            note='Controller buffer depth byte 0x40 approximate 62.5 ms; '
                 'pending hardware'),
        _component(
            'opus_lookahead_ms', 'bt', 'ms', opus_lookahead,
            note='Opus encoder lookahead (caller-provided value or None); '
                 'real encoder/controller lookahead pending hardware'),
        _component(
            'quality_downsampler_group_delay_ms', 'bt', 'ms',
            _round(_QUALITY_GROUP_DELAY_MS, 3),
            note=quality_note),
        _component(
            'legacy_resampler_delay_ms', 'bt', 'ms', None,
            min_value=0.0, max_value=_round(_BT_STREAM_PERIOD_MS, 3),
            note=legacy_note + '; unknown value, bounded by one 10.667 ms '
                               'reservoir block range'),
        _component(
            'profile_delay_samples', 'host', 'samples',
            compensation_delay_samples, min_value=0,
            max_value=_PROFILE_DELAY_MAX_SAMPLES,
            note='P1-06 ActuatorCompensator profile delay 0..1024 samples '
                 '@ 48 kHz; configured value shown, compensation disabled '
                 'unless opt-in'),
        _component(
            'profile_delay_ms', 'host', 'ms', compensation_delay_ms,
            min_value=0.0, max_value=_round(_PROFILE_DELAY_MAX_MS, 3),
            note='P1-06 profile delay in ms (0..21.333 ms at 48 kHz); '
                 'configured value shown, not measured'),
        _component(
            'speaker_delay_ring_ms', 'host', 'ms',
            _round(speaker_delay_ms, 6), min_value=0.0,
            max_value=_SPEAKER_DELAY_MAX_MS,
            note='P1-08 HapticDelayRing range 0..200 ms; configured '
                 'speaker_delay_ms shown, not measured'),
    ]
    return {
        'schema': SCHEMA_VERSION,
        'measured': False,
        'pending_hardware': True,
        'components': components,
    }


__all__ = ['SCHEMA_VERSION', 'build_latency_budget']
