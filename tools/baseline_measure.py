#!/usr/bin/env python3
"""Offline baseline measurements for the official-foundation roadmap.

Deterministic host-side measurements (no controller/audio server required):

* dsp:        HapticEngine per-block processing time and output band energy
* mixer:      event -> HapticMixer response and processing statistics
* downsample: current 48k -> 3k S8 Bluetooth haptics frequency response / THD
* downsample-quality: opt-in 512-tap FIR 48k -> 3k quality downsampler metrics
* stream:     deterministic BT 0x36/0x32 stream mode/sequence/queue scenario
* latency:    documented buffer/queue model (not an end-to-end hardware test)

Run with the project venv (requires numpy/scipy), for example:

    ./.venv/bin/python3 tools/baseline_measure.py --json build/baseline.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from ds5 import __version__, bt_haptic_fir, hidproto  # noqa: E402
from ds5.audio import AUDIO_LATENCY_MS, AUDIO_PROCESS_TIME_MS  # noqa: E402
from ds5.bridge import BridgeBackend  # noqa: E402
from ds5.btstream import STREAM_PERIOD, BtStreamPipeline  # noqa: E402
from ds5.btcodec import (  # noqa: E402
    HAPTIC_BLOCK_SAMPLES_45K,
    HAPTIC_OUTPUT_FRAMES,
    HAPTIC_PAYLOAD_BYTES,
    HAPTIC_RATE,
    INPUT_RATE,
    HapticDownsampler,
    QualityHapticDownsampler,
    opus_version,
)
from ds5.dsp import HOP, RATE, HapticEngine  # noqa: E402
from ds5.event_proto import Event  # noqa: E402
from ds5.event_server import EventInbox  # noqa: E402
from ds5.haptic_mixer import HapticMixer  # noqa: E402
from ds5.haptic_profiles import resolve_profile  # noqa: E402
from ds5.sample_clock import SampleClock  # noqa: E402
from ds5.timeline import Timeline  # noqa: E402


def _percentile(values, p):
    values = sorted(float(v) for v in values)
    if not values:
        return None
    idx = min(len(values) - 1, max(0, int(round((len(values) - 1) * p))))
    return round(values[idx], 4)


def _rms(x):
    arr = np.asarray(x, dtype=np.float64)
    if arr.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(arr * arr)))


def _band_energies(signal, rate, bands):
    arr = np.asarray(signal, dtype=np.float64)
    if arr.size == 0:
        return {}
    spectrum = np.abs(np.fft.rfft(arr)) ** 2
    freqs = np.fft.rfftfreq(arr.size, 1.0 / rate)
    total = float(np.sum(spectrum))
    out = {}
    for name, lo, hi in bands:
        mask = (freqs >= lo) & (freqs < hi)
        out[name] = round(float(np.sum(spectrum[mask])) / total, 6) if total > 0 else 0.0
    return out


def measure_dsp(blocks=120):
    """Measure HapticEngine processing cost and output spectral distribution."""
    profile = resolve_profile()
    engine = HapticEngine(profile)
    rng = np.random.default_rng(20261223)
    times_ms = []
    peaks = []
    outputs = []
    base = 0
    for i in range(int(blocks)):
        t = (np.arange(HOP) + base) / RATE
        base += HOP
        env = 0.55 + 0.45 * np.sin(2 * np.pi * 2.0 * t)
        left = (
            0.09 * np.sin(2 * np.pi * 80.0 * t)
            + 0.05 * np.sin(2 * np.pi * 440.0 * t) * env
            + 0.025 * rng.standard_normal(HOP)
        ).astype(np.float32)
        right = (
            0.08 * np.sin(2 * np.pi * 90.0 * t + 0.3)
            + 0.04 * np.sin(2 * np.pi * 660.0 * t) * env
            + 0.025 * rng.standard_normal(HOP)
        ).astype(np.float32)
        t0 = time.perf_counter()
        wl, wr = engine.process(left, right)
        times_ms.append((time.perf_counter() - t0) * 1000.0)
        peaks.append(max(float(np.max(np.abs(wl))), float(np.max(np.abs(wr)))))
        outputs.append(np.concatenate((wl, wr)))
    joined = np.concatenate(outputs)
    bands = (
        ('lt_120hz', 0, 120),
        ('120_340hz', 120, 340),
        ('340_800hz', 340, 800),
        ('800_1500hz', 800, 1500),
        ('gt_1500hz', 1500, RATE / 2 + 1),
    )
    return {
        'blocks': int(blocks),
        'hop_samples': HOP,
        'hop_ms': round(HOP / RATE * 1000.0, 4),
        'per_block_ms': {
            'p50': _percentile(times_ms, 0.5),
            'p95': _percentile(times_ms, 0.95),
            'max': round(max(times_ms), 4) if times_ms else None,
        },
        'output_peak_max': round(max(peaks), 6) if peaks else 0.0,
        'output_rms': round(_rms(joined), 6),
        'output_band_energy': _band_energies(joined, RATE, bands),
        'profile_bands': [list(b) for b in profile.get('bands', [])],
        'profile_carriers_hz': [b[5] for b in profile.get('bands', [])],
        'event_synth_lowpass_hz': 340,
    }


def measure_mixer(trials=12):
    """Measure event response blocks and HapticMixer processing latency."""
    inbox = EventInbox()
    mixer = HapticMixer(inbox)
    zeros_l = np.zeros(HOP, dtype=np.float32)
    zeros_r = np.zeros(HOP, dtype=np.float32)
    response_blocks = []
    block_times_ms = []
    for _ in range(int(trials)):
        mixer.discard_pending()
        inbox.put(0, Event(event='weapon.fire', variant='pistol',
                           intensity=1.0, pan=0.0))
        first = None
        for block_index in range(1, 11):
            t0 = time.perf_counter()
            wl, wr = mixer.process(zeros_l, zeros_r, enabled=True)
            block_times_ms.append((time.perf_counter() - t0) * 1000.0)
            if first is None and (float(np.max(np.abs(wl))) > 0
                                  or float(np.max(np.abs(wr))) > 0):
                first = block_index
                break
        response_blocks.append(first if first is not None else 0)
    status = mixer.status()
    valid = [b for b in response_blocks if b > 0]
    return {
        'trials': int(trials),
        'event': 'weapon.fire/pistol',
        'first_response_blocks': valid,
        'first_response_ms': [round(b * HOP / RATE * 1000.0, 3) for b in valid],
        'first_response_ms_p50': _percentile(
            [b * HOP / RATE * 1000.0 for b in valid], 0.5),
        'first_response_ms_p95': _percentile(
            [b * HOP / RATE * 1000.0 for b in valid], 0.95),
        'process_block_ms_p50': _percentile(block_times_ms, 0.5),
        'process_block_ms_p95': _percentile(block_times_ms, 0.95),
        'mixer_latency_p50_ms': status.get('latency_p50_ms'),
        'mixer_latency_p95_ms': status.get('latency_p95_ms'),
        'events_applied': status.get('events'),
    }


def _fit_tone(signal, rate, freq):
    """Least-squares fit fundamental + harmonics; return amplitudes/THD."""
    x = np.asarray(signal, dtype=np.float64)
    if x.size < 16:
        return None
    x = x - float(np.mean(x))
    t = np.arange(x.size, dtype=np.float64) / float(rate)
    max_harmonic = min(10, max(1, int((rate / 2.0) // max(freq, 1.0))))
    cols = [np.ones(x.size)]
    for k in range(1, max_harmonic + 1):
        cols.append(np.sin(2 * np.pi * k * freq * t))
        cols.append(np.cos(2 * np.pi * k * freq * t))
    design = np.column_stack(cols)
    coef, *_ = np.linalg.lstsq(design, x, rcond=None)
    amps = []
    for k in range(1, max_harmonic + 1):
        s = coef[1 + (k - 1) * 2]
        c = coef[2 + (k - 1) * 2]
        amps.append(float(math.hypot(s, c)))
    fundamental = amps[0] if amps else 0.0
    harmonics = math.sqrt(sum(a * a for a in amps[1:])) if len(amps) > 1 else 0.0
    residual = x - design @ coef
    thd = (harmonics / fundamental) if fundamental > 1e-12 else None
    return {
        'fundamental': fundamental,
        'harmonics_rms': harmonics,
        'thd': thd,
        'thd_db': (20.0 * math.log10(thd)) if thd and thd > 0 else None,
        'residual_rms': _rms(residual),
        'mean': float(np.mean(signal)),
    }


def _downsample_tone(freq, amplitude=12000.0, duration_s=0.35):
    down = HapticDownsampler()
    total = int(round(RATE * duration_s))
    payloads = []
    t = 0
    while t < total:
        n = min(HOP, total - t)
        tt = (np.arange(n) + t) / RATE
        wave = np.rint(amplitude * np.sin(2 * np.pi * freq * tt)).astype(np.int16)
        left = wave
        right = wave.copy()
        payloads.extend(down.feed(left, right))
        t += n
    if not payloads:
        return None
    raw = b''.join(payloads)
    frames = np.frombuffer(raw, dtype=np.int8).reshape(-1, 2)
    # Skip initial transient packets before analysis.
    skip = min(len(frames) // 4, 6)
    left = frames[skip:, 0].astype(np.float64)
    right = frames[skip:, 1].astype(np.float64)
    fit = _fit_tone(left, HAPTIC_RATE, freq)
    ideal_rms = (amplitude / math.sqrt(2.0)) / 256.0
    out_rms = _rms(left)
    gain_db = (20.0 * math.log10(out_rms / ideal_rms)
               if ideal_rms > 0 and out_rms > 0 else None)
    return {
        'frequency_hz': freq,
        'input_amplitude_s16': amplitude,
        'packets': len(payloads),
        'payload_bytes': len(payloads) * HAPTIC_PAYLOAD_BYTES,
        'output_rms_s8': round(out_rms, 4),
        'ideal_rms_s8': round(ideal_rms, 4),
        'gain_db': round(gain_db, 3) if gain_db is not None else None,
        'thd_db': round(fit['thd_db'], 3) if fit and fit['thd_db'] is not None else None,
        'dc_offset_lsb': round(fit['mean'], 4) if fit else None,
        'residual_rms_lsb': round(fit['residual_rms'], 4) if fit else None,
    }


def measure_downsample(duration_s=0.35):
    freqs = (50, 100, 200, 340, 500, 800, 1000, 1400, 2000)
    responses = {}
    for freq in freqs:
        responses[str(freq)] = _downsample_tone(
            freq, duration_s=duration_s)
    base = responses.get('100') or {}
    base_gain = base.get('gain_db')
    for item in responses.values():
        if item and base_gain is not None and item.get('gain_db') is not None:
            item['relative_to_100hz_db'] = round(
                item['gain_db'] - base_gain, 3)
        elif item:
            item['relative_to_100hz_db'] = None
    low_level = {}
    for amp in (64, 128, 256, 512, 1024):
        low_level[str(amp)] = _downsample_tone(100, amplitude=amp,
                                               duration_s=duration_s)
    return {
        'input_rate_hz': INPUT_RATE,
        'reservoir_rate_hz': 45000,
        'output_rate_hz': HAPTIC_RATE,
        'payload_bytes': HAPTIC_PAYLOAD_BYTES,
        'output_frames_per_packet': HAPTIC_OUTPUT_FRAMES,
        'reservoir_block_samples': HAPTIC_BLOCK_SAMPLES_45K,
        'tone_amplitude_s16': 12000.0,
        'responses': responses,
        'low_level_100hz': low_level,
    }


def _quality_tone(freq, amplitude=12000.0, duration_s=0.35, skip_frames=64):
    """Measure one tone through QualityHapticDownsampler (steady-state).

    The causal 512-tap FIR has a 255.5-sample group delay/fill transient, so
    analysis skips up to 64 output frames (about two 10.67 ms packets) before
    fitting THD/noise/DC.  Legacy ``_downsample_tone`` remains untouched.
    """
    down = QualityHapticDownsampler()
    total = int(round(RATE * duration_s))
    payloads = []
    t = 0
    while t < total:
        n = min(HOP, total - t)
        tt = (np.arange(n) + t) / RATE
        wave = np.rint(amplitude * np.sin(2 * np.pi * freq * tt)).astype(np.int16)
        payloads.extend(down.feed(wave, wave.copy()))
        t += n
    if not payloads:
        return None
    raw = b''.join(payloads)
    frames = np.frombuffer(raw, dtype=np.int8).reshape(-1, 2)
    skip = min(int(skip_frames), max(0, len(frames) // 4))
    left = frames[skip:, 0].astype(np.float64)
    fit = _fit_tone(left, HAPTIC_RATE, freq)
    ideal_rms = (amplitude / math.sqrt(2.0)) / 256.0
    out_rms = _rms(left)
    gain_db = (20.0 * math.log10(out_rms / ideal_rms)
               if ideal_rms > 0 and out_rms > 0 else None)
    residual = fit['residual_rms'] if fit else None
    return {
        'frequency_hz': freq,
        'input_amplitude_s16': amplitude,
        'packets': len(payloads),
        'payload_bytes': len(payloads) * HAPTIC_PAYLOAD_BYTES,
        'analysis_skip_frames': skip,
        'output_rms_s8': round(out_rms, 4),
        'ideal_rms_s8': round(ideal_rms, 4),
        'gain_db': round(gain_db, 3) if gain_db is not None else None,
        'thd_db': round(fit['thd_db'], 3)
        if fit and fit['thd_db'] is not None else None,
        'dc_offset_lsb': round(fit['mean'], 4) if fit else None,
        'residual_rms_lsb': round(residual, 4) if residual is not None else None,
        'noise_floor_rms_lsb': round(residual, 4)
        if residual is not None else None,
        'peak_abs_s8': int(np.max(np.abs(frames[skip:])))
        if frames[skip:].size else 0,
    }


def _fir_quality_fields():
    coeffs = bt_haptic_fir.coefficients_q23()
    pass_freqs = np.linspace(0.0, 1000.0, 1001)
    pass_db = bt_haptic_fir.frequency_response_db(pass_freqs, coeffs)
    pass_ripple = float(np.max(pass_db) - np.min(pass_db))
    rel100 = float(np.max(np.abs(pass_db - pass_db[100])))
    stop_freqs = np.linspace(1400.0, INPUT_RATE / 2.0, 2001)
    stop_db = bt_haptic_fir.frequency_response_db(stop_freqs, coeffs)
    stop_max = float(np.max(stop_db))
    return {
        'taps': bt_haptic_fir.FIR_TAPS,
        'phases': bt_haptic_fir.PHASE_COUNT,
        'phase_count': bt_haptic_fir.PHASE_COUNT,
        'taps_per_phase': bt_haptic_fir.TAPS_PER_PHASE,
        'kaiser_beta': bt_haptic_fir.KAISER_BETA,
        'cutoff_hz': bt_haptic_fir.CUTOFF_HZ,
        'linear_phase': bool(np.array_equal(coeffs, coeffs[::-1])),
        'group_delay_samples': bt_haptic_fir.GROUP_DELAY_SAMPLES,
        'group_delay_ms': bt_haptic_fir.GROUP_DELAY_MS,
        'group_delay_exact_ms': round(
            bt_haptic_fir.GROUP_DELAY_SAMPLES / INPUT_RATE * 1000.0, 6),
        'coefficient_format': 'Q1.23 int32',
        'coefficient_bits': bt_haptic_fir.COEFF_BITS,
        'coefficient_scale': bt_haptic_fir.COEFF_SCALE,
        'coefficient_checksum_sha256': bt_haptic_fir.COEFF_CHECKSUM_SHA256,
        'accumulator': 'int64',
        'quantization_shift_bits': bt_haptic_fir.COEFF_BITS + 8,
        'quantization_divisor': 1 << (bt_haptic_fir.COEFF_BITS + 8),
        'rounding': 'round_half_away_from_zero',
        'clamp': [-128, 127],
        'passband_ripple_db': round(pass_ripple, 6),
        'passband_max_relative_100hz_db': round(rel100, 6),
        'stopband_start_hz': 1400,
        'stopband_attenuation_db': round(-stop_max, 6),
    }


def _quality_zero_input():
    zeros = np.zeros(HOP, dtype=np.int16)
    down = QualityHapticDownsampler()
    payloads = []
    for _ in range(10):
        payloads.extend(down.feed(zeros, zeros))
    all_zero = bool(payloads) and all(p == bytes(64) for p in payloads)
    dither_down = QualityHapticDownsampler(dither='tpdf')
    block = np.zeros(512, dtype=np.int16)
    dither_payloads = dither_down.feed(block, block)
    nonzero_bytes = (sum(1 for b in dither_payloads[0] if b != 0)
                     if dither_payloads else 0)
    return {
        'frames': 10 * HOP,
        'payloads': len(payloads),
        'payload_bytes': sum(len(p) for p in payloads),
        'all_zero': all_zero,
        'dither': 'none',
        'noise_shaping': 'none',
        'dither_tpdf_zero_input_all_zero': bool(nonzero_bytes == 0),
        'dither_tpdf_zero_input_nonzero_bytes': int(nonzero_bytes),
        'note': ('zero input is strictly all-zero only with dither and '
                 'noise_shaping both none; tpdf dither does not guarantee '
                 'zero output for zero input'),
    }


def _quality_cadence(total_frames=24000):
    t = np.arange(int(total_frames), dtype=np.float64)
    left = np.rint(
        8000.0 * np.sin(2 * np.pi * 440.0 * t / RATE)
        + 3000.0 * np.sin(2 * np.pi * 660.0 * t / RATE)
    ).astype(np.int16)
    right = np.rint(
        7000.0 * np.sin(2 * np.pi * 330.0 * t / RATE + 0.3)
        + 2500.0 * np.sin(2 * np.pi * 880.0 * t / RATE)
    ).astype(np.int16)
    chunks = {}
    hashes = {}
    for chunk_size in (48, 100, 480, 512):
        down = QualityHapticDownsampler()
        payloads = []
        first_call = None
        calls = 0
        for start in range(0, total_frames, chunk_size):
            out = down.feed(left[start:start + chunk_size],
                            right[start:start + chunk_size])
            calls += 1
            if out and first_call is None:
                first_call = calls
            payloads.extend(out)
        raw = b''.join(payloads)
        digest = hashlib.sha256(raw).hexdigest()
        hashes[chunk_size] = digest
        chunks[str(chunk_size)] = {
            'calls': calls,
            'packets': len(payloads),
            'payload_bytes': len(raw),
            'first_packet_call': first_call,
            'all_64_bytes': all(len(p) == 64 for p in payloads),
            'combined_sha256': digest,
        }
    expected = total_frames // 512
    old_formula = (total_frames * 15 // 16) // 480
    return {
        'total_frames': int(total_frames),
        'expected_packets': expected,
        'old_formula_floor_n_15_16_480': old_formula,
        'chunks': chunks,
        'phase_continuity_identical': len(set(hashes.values())) == 1,
    }


def _quality_cpu(total_frames=48000):
    rng = np.random.default_rng(20261224)
    left = rng.integers(-32768, 32768, size=total_frames, dtype=np.int16)
    right = rng.integers(-32768, 32768, size=total_frames, dtype=np.int16)
    result = {}
    for chunk_size in (480, 48):
        down = QualityHapticDownsampler()
        times_ms = []
        packets = 0
        for start in range(0, total_frames, chunk_size):
            t0 = time.perf_counter()
            out = down.feed(left[start:start + chunk_size],
                            right[start:start + chunk_size])
            times_ms.append((time.perf_counter() - t0) * 1000.0)
            packets += len(out)
        result[f'chunk_{chunk_size}'] = {
            'calls': len(times_ms),
            'packets': packets,
            'p50_ms': _percentile(times_ms, 0.5),
            'p95_ms': _percentile(times_ms, 0.95),
            'p99_ms': _percentile(times_ms, 0.99),
            'max_ms': round(max(times_ms), 4) if times_ms else None,
        }
    result['chunk_480'].update({
        'budget_p95_ms': 0.5,
        'budget_p99_ms': 1.0,
        'budget_hard_max_ms': 2.0,
    })
    result['chunk_48'].update({'budget_p95_ms': 0.15})
    result['note'] = ('wall-clock timings are informational/non-deterministic; '
                      'packet cadence is deterministic under cadence')
    return result


def measure_downsample_quality(duration_s=0.35):
    """Deterministic quality-downsampler metrics plus noisy CPU timings.

    The legacy ``downsample`` section/algorithm is untouched; this section
    measures the opt-in ``QualityHapticDownsampler`` (ADR-0015 section 1) and
    records comparisons against the legacy implementation.
    """
    freqs = (50, 100, 200, 340, 500, 800, 1000, 1400, 2000)
    fir_fields = _fir_quality_fields()
    quality = {}
    legacy = {}
    for freq in freqs:
        key = str(freq)
        quality[key] = _quality_tone(freq, duration_s=duration_s)
        legacy[key] = _downsample_tone(freq, duration_s=duration_s)
        if quality[key] is None:
            quality[key] = {
                'frequency_hz': freq,
                'input_amplitude_s16': 12000.0,
                'packets': 0,
                'payload_bytes': 0,
                'analysis_skip_frames': 0,
                'output_rms_s8': 0.0,
                'ideal_rms_s8': 0.0,
                'gain_db': None,
                'thd_db': None,
                'dc_offset_lsb': None,
                'residual_rms_lsb': None,
                'noise_floor_rms_lsb': None,
                'peak_abs_s8': 0,
            }
    fir_db = bt_haptic_fir.frequency_response_db(
        np.array(freqs, dtype=np.float64))
    fir_ref = float(fir_db[freqs.index(100)])
    q_base_gain = quality['100'].get('gain_db')
    l_base_gain = (legacy.get('100') or {}).get('gain_db')
    for index, freq in enumerate(freqs):
        key = str(freq)
        item = quality[key]
        leg = legacy.get(key) or {}
        item['fir_response_db'] = round(float(fir_db[index]), 3)
        item['relative_to_100hz_db'] = round(
            float(fir_db[index]) - fir_ref, 3)
        q_gain = item.get('gain_db')
        item['tone_relative_to_100hz_db'] = (
            round(q_gain - q_base_gain, 3)
            if q_gain is not None and q_base_gain is not None else None
        )
        leg_gain = leg.get('gain_db')
        leg_rel = (
            round(leg_gain - l_base_gain, 3)
            if leg_gain is not None and l_base_gain is not None else None
        )
        item['legacy_gain_db'] = leg_gain
        item['legacy_relative_to_100hz_db'] = leg_rel
        if isinstance(leg, dict):
            leg['relative_to_100hz_db'] = leg_rel
        item['legacy_thd_db'] = leg.get('thd_db')
        item['legacy_dc_offset_lsb'] = leg.get('dc_offset_lsb')
        item['legacy_residual_rms_lsb'] = leg.get('residual_rms_lsb')
        item['tone_gain_delta_vs_legacy_db'] = (
            round(q_gain - leg_gain, 3)
            if q_gain is not None and leg_gain is not None else None
        )
        q_thd = item.get('thd_db')
        leg_thd = leg.get('thd_db')
        item['thd_delta_vs_legacy_db'] = (
            round(q_thd - leg_thd, 3)
            if q_thd is not None and leg_thd is not None else None
        )

    low_level = {}
    for amplitude in (64, 128, 256, 512, 1024):
        key = str(amplitude)
        item = _quality_tone(100, amplitude=amplitude, duration_s=duration_s)
        leg = _downsample_tone(100, amplitude=amplitude, duration_s=duration_s)
        if item is not None:
            item['legacy_gain_db'] = leg['gain_db'] if leg else None
            item['legacy_output_rms_s8'] = (
                leg['output_rms_s8'] if leg else None)
            item['legacy_thd_db'] = leg['thd_db'] if leg else None
            item['legacy_residual_rms_lsb'] = (
                leg['residual_rms_lsb'] if leg else None)
            q_gain = item.get('gain_db')
            leg_gain = leg['gain_db'] if leg else None
            item['gain_error_db'] = (
                round(abs(q_gain), 3) if q_gain is not None else None)
            item['legacy_gain_error_db'] = (
                round(abs(leg_gain), 3) if leg_gain is not None else None)
        low_level[key] = item

    q100 = quality['100']
    l100 = legacy.get('100') or {}
    q_thd = q100.get('thd_db')
    l_thd = l100.get('thd_db')
    q_residual = q100.get('residual_rms_lsb')
    l_residual = l100.get('residual_rms_lsb')
    residual_worse = (
        q_residual is not None and l_residual is not None
        and q_residual > l_residual
    )
    thd_summary = {
        'quality_thd_db': q_thd,
        'legacy_thd_db': l_thd,
        'thd_improvement_db': (
            round(l_thd - q_thd, 3)
            if q_thd is not None and l_thd is not None else None),
        'quality_residual_rms_lsb': q_residual,
        'legacy_residual_rms_lsb': l_residual,
        'quality_noise_floor_rms_lsb': q100.get('noise_floor_rms_lsb'),
        'legacy_noise_floor_rms_lsb': l_residual,
        'quality_dc_offset_lsb': q100.get('dc_offset_lsb'),
        'legacy_dc_offset_lsb': l100.get('dc_offset_lsb'),
        'residual_delta_vs_legacy_lsb': (
            round(q_residual - l_residual, 4)
            if q_residual is not None and l_residual is not None else None),
        'residual_worse_than_legacy': residual_worse,
        'noise_note': (
            'Current fixed-spec behavior (round-half-away, dither/NS off): '
            'THD improves vs legacy, but broadband residual/noise-floor RMS '
            'is higher than legacy truncation at 100 Hz and low levels; do '
            'not claim noise-floor improvement'
        ),
    }

    return {
        'input_rate_hz': INPUT_RATE,
        'output_rate_hz': HAPTIC_RATE,
        'decimation_ratio': 16,
        'payload_bytes': HAPTIC_PAYLOAD_BYTES,
        'output_frames_per_packet': HAPTIC_OUTPUT_FRAMES,
        'input_frames_per_packet': 512,
        'fir': fir_fields,
        'config': {
            'downsampler': 'quality',
            'dither': 'none',
            'noise_shaping': 'none',
            'dither_seed': hex(QualityHapticDownsampler.DEFAULT_DITHER_SEED),
            'dither_seed_value': QualityHapticDownsampler.DEFAULT_DITHER_SEED,
            'dither_enabled_default': False,
            'noise_shaping_enabled_default': False,
            'output_format': 'S8 stereo interleaved 64B lane0/lane1',
        },
        'responses': quality,
        'legacy_responses': legacy,
        'thd_noise_dc_100hz': thd_summary,
        'low_level_100hz': low_level,
        'zero_input': _quality_zero_input(),
        'cadence': _quality_cadence(),
        'cpu': _quality_cpu(),
        'info': {
            'note': ('quality section deterministic fields exclude cpu '
                     'wall-clock timings; legacy downsample section values '
                     'are unchanged'),
            'duration_s': float(duration_s),
        },
    }


class _BaselineClock:
    def __init__(self, now=1000.0):
        self.now = float(now)
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, delay):
        delay = float(delay)
        self.sleeps.append(delay)
        self.now += delay


class _BaselineBt:
    def __init__(self):
        self.writes = []

    def write_report(self, data):
        raw = bytes(data)
        self.writes.append(raw)
        return len(raw)

    def read_report(self, size=78, timeout_ms=50):
        return None


class _BaselineReservoir:
    def __init__(self):
        self.feed_calls = 0
        self.reset_calls = 0
        self.close_calls = 0

    def feed(self, left, right):
        index = self.feed_calls
        self.feed_calls += 1
        return [b'\x40' + bytes((index & 0xFF,)) + bytes(198)]

    def reset(self):
        self.reset_calls += 1

    def close(self):
        self.close_calls += 1


class _BaselineDownsampler:
    def __init__(self):
        self.feed_calls = 0
        self.reset_calls = 0
        self.close_calls = 0

    def feed(self, left, right):
        index = self.feed_calls
        self.feed_calls += 1
        return [b'\x80' + bytes((index & 0xFF,)) + bytes(62)]

    def reset(self):
        self.reset_calls += 1

    def close(self):
        self.close_calls += 1


def _stream_frames(speaker=0, haptic=0, count=4):
    arr = np.zeros((count, 4), dtype=np.int16)
    if speaker:
        arr[:, 0] = speaker
        arr[:, 1] = speaker
    if haptic:
        arr[:, 2] = haptic
        arr[:, 3] = haptic
    return arr.tobytes()


def _safe_opus_version():
    try:
        return opus_version()
    except Exception as exc:
        return f'unavailable: {type(exc).__name__}: {exc}'


def _stream_report_kind(raw):
    if raw[0] == hidproto.BT_STREAM_ID and len(raw) == hidproto.BT_STREAM_SIZE:
        return 'stream_0x36'
    if raw[0] == hidproto.BT_HAPTICS_ONLY_ID and len(raw) == 142:
        if len(raw) > 3 and raw[3] == 0x04:
            return 'haptics_only_0x32'
        return 'mic_control_0x32'
    if raw[0] == hidproto.BT_OUTPUT_ID and len(raw) == hidproto.BT_OUTPUT_SIZE:
        return 'output_0x31'
    return f'unknown_0x{raw[0]:02x}'


def _stream_report_summary(raw):
    kind = _stream_report_kind(raw)
    entry = {
        'kind': kind,
        'report_id': raw[0],
        'size': len(raw),
        'seq_nibble': (raw[1] >> 4) & 0x0F if len(raw) > 1 else None,
    }
    if kind == 'stream_0x36':
        entry.update({
            'audio_seq': raw[10],
            'mic': bool(raw[4] & 0x01),
            'latency_byte': raw[9],
            'crc_tail_hex': bytes(raw[394:398]).hex(),
            'crc_ok': bytes(raw[394:398]) == bytes(
                hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, raw)),
        })
    elif kind == 'haptics_only_0x32':
        entry.update({
            'audio_seq': raw[7],
            'mic': bool(raw[4] & 0x01),
            'latency_bytes': [raw[5], raw[6]],
            'crc_tail_hex': bytes(raw[138:142]).hex(),
            'crc_ok': bytes(raw[138:142]) == bytes(
                hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, raw)),
        })
    elif kind == 'mic_control_0x32':
        entry.update({
            'enable': bool(raw[4] & 0x01),
            'crc_tail_hex': bytes(raw[138:142]).hex(),
            'crc_ok': bytes(raw[138:142]) == bytes(
                hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, raw)),
        })
    elif kind == 'output_0x31':
        entry.update({
            'crc_tail_hex': bytes(raw[74:78]).hex(),
            'crc_ok': bytes(raw[74:78]) == bytes(
                hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, raw)),
        })
    return entry


def measure_stream():
    """Run a deterministic fake-clock/fake-codec BT stream scenario.

    All returned fields describe exact sizes, CRC, sequences, mode transitions
    and queue/counter evolution.  Only ``info.wall_time_ms`` is timing data
    and informational; it is excluded from deterministic comparisons.
    """
    started = time.perf_counter()
    clock = _BaselineClock(1000.0)
    bt = _BaselineBt()
    reservoir = _BaselineReservoir()
    downsampler = _BaselineDownsampler()
    pipeline = BtStreamPipeline(
        reservoir=reservoir, downsampler=downsampler)
    backend = BridgeBackend(
        bt, clock=clock, sleep=clock.sleep, pipeline=pipeline)

    modes = [pipeline.metrics()['mode']]
    queue_counts = []

    def record_mode():
        mode = pipeline.metrics()['mode']
        if mode != modes[-1]:
            modes.append(mode)

    def record_queue(event):
        snapshot = pipeline.snapshot()
        queue_counts.append({
            'event': event,
            'mode': snapshot['mode'],
            'opus_pending': len(snapshot['opus_pending']),
            'haptic_pending': len(snapshot['haptic_pending']),
            'opus_drops': int(snapshot['opus_drops']),
            'haptic_drops': int(snapshot['haptic_drops']),
            'opus_discarded': int(snapshot['opus_discarded']),
        })

    backend.on_iso_out(_stream_frames(speaker=8000, haptic=4000))
    record_mode()
    record_queue('active_block')
    next_at, _keep = backend.stream_step(1000.0)
    record_mode()
    record_queue('full_send')

    clock.now = 1002.1
    backend.on_iso_out(_stream_frames(haptic=4000))
    record_mode()
    record_queue('haptic_block')
    next_at, _keep = backend.stream_step(next_at)
    record_mode()
    record_queue('haptics_only_send')

    clock.now = 1002.5
    backend.on_iso_out(_stream_frames())
    record_mode()
    record_queue('silent_block_to_idle')
    next_at, _keep = backend.stream_step(next_at)
    record_mode()
    record_queue('idle_step')

    snapshot = pipeline.snapshot()
    counters = {
        'opus_count': int(snapshot['opus_count']),
        'haptic_count': int(snapshot['haptic_count']),
        'opus_discarded': int(snapshot['opus_discarded']),
        'opus_drops': int(snapshot['opus_drops']),
        'haptic_drops': int(snapshot['haptic_drops']),
        'stream_packets_full': int(snapshot['stream_packets_full']),
        'stream_packets_haptics_only': int(
            snapshot['stream_packets_haptics_only']),
        'stream_idle_transitions': int(snapshot['stream_idle_transitions']),
        'stream_errors': int(snapshot['stream_errors']),
        'bt_write_errors': int(snapshot['bt_write_errors']),
        'haptics_only_write_errors': int(
            snapshot['haptics_only_write_errors']),
        'haptics_only_available': bool(
            snapshot['haptics_only_available']),
        'seq': int(backend.seq),
        'audio_seq': int(snapshot['audio_seq']),
    }
    codecs = {
        'reservoir_feed_calls': int(reservoir.feed_calls),
        'reservoir_reset_calls': int(reservoir.reset_calls),
        'downsampler_feed_calls': int(downsampler.feed_calls),
        'downsampler_reset_calls': int(downsampler.reset_calls),
    }
    reports = [_stream_report_summary(raw) for raw in bt.writes]
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    backend.close()
    return {
        'opus_version': _safe_opus_version(),
        'stream_period_ms': round(STREAM_PERIOD * 1000.0, 6),
        'default_latency_byte': hidproto.STREAM_DEFAULT_LATENCY,
        'reports': reports,
        'mode_transitions': modes,
        'queue_counts': queue_counts,
        'codecs': codecs,
        'counters': counters,
        'info': {
            'note': ('wall_time_ms is informational only and must not be '
                     'used as a deterministic baseline value'),
            'wall_time_ms': round(elapsed_ms, 4),
        },
    }


def _due_op_summary(op):
    return {
        'offset': int(op.offset),
        'session_id': int(op.session_id),
        'command': str(op.command),
        'effective_due': int(op.effective_due),
        'late_samples': int(op.late_samples),
        'admission_seq': int(op.admission_seq),
    }


def measure_timeline():
    """Deterministic SampleClock/Timeline scheduling scenario (no wall clock).

    Covers ASAP and future due submits, half-open block boundaries, late
    resolution, zero-length blocks, capacity rejection and clear cutoff
    (pending cancellation plus in-batch skip counts/offsets).  Every returned
    field is sample-domain deterministic; ``info`` is descriptive only.
    """
    block = HOP
    clock = SampleClock(RATE)
    timeline = Timeline(max_pending=8)
    blocks = []

    # Block 0 [0, 480): ASAP, due inside, due at block end, future block.
    submits = [
        timeline.submit(1, 'asap'),
        timeline.submit(1, 'at_100', 100),
        timeline.submit(2, 'at_250', 250),
        timeline.submit(1, 'at_end_480', 480),
        timeline.submit(2, 'future_960', 960),
    ]
    start = clock.position
    due = timeline.take_due(start, start + block)
    after = clock.advance(block)
    blocks.append({
        'block_start': start,
        'block_end': start + block,
        'clock_after': after,
        'submits_accepted': [bool(v) for v in submits],
        'ops': [_due_op_summary(op) for op in due],
        'offsets': [int(op.offset) for op in due],
        'pending_after': timeline.pending_count(),
    })

    # Block 1 [480, 960): due-at-end triggers at offset 0; future due 960
    # stays pending because the block interval is half-open.
    start = clock.position
    due = timeline.take_due(start, start + block)
    after = clock.advance(block)
    blocks.append({
        'block_start': start,
        'block_end': start + block,
        'clock_after': after,
        'submits_accepted': [],
        'ops': [_due_op_summary(op) for op in due],
        'offsets': [int(op.offset) for op in due],
        'pending_after': timeline.pending_count(),
    })

    # Block 2 [960, 1440): late due=100 resolves at block start (860 late
    # samples); pending due=960 triggers at offset 0; due=1200 at offset 240.
    submits_late = [
        timeline.submit(1, 'late_100', 100),
        timeline.submit(1, 'future_1200', 1200),
    ]
    start = clock.position
    due = timeline.take_due(start, start + block)
    after = clock.advance(block)
    blocks.append({
        'block_start': start,
        'block_end': start + block,
        'clock_after': after,
        'submits_accepted': [bool(v) for v in submits_late],
        'ops': [_due_op_summary(op) for op in due],
        'offsets': [int(op.offset) for op in due],
        'pending_after': timeline.pending_count(),
    })

    # Zero-length block: ASAP and requested==start are taken at offset 0;
    # requested>start stays pending and is taken normally next block.
    ztl = Timeline()
    z_submits = [
        ztl.submit(7, 'asap'),
        ztl.submit(7, 'due_at_start', 0),
        ztl.submit(7, 'after_start', 1),
    ]
    z_due0 = ztl.take_due(0, 0)
    z_pending = ztl.pending_count()
    z_due1 = ztl.take_due(0, block)
    zero_length = {
        'submits_accepted': [bool(v) for v in z_submits],
        'ops': [_due_op_summary(op) for op in z_due0],
        'offsets': [int(op.offset) for op in z_due0],
        'pending_after_empty': int(z_pending),
        'next_offsets': [int(op.offset) for op in z_due1],
        'counters': ztl.stats(),
    }

    # Capacity rejection still advances admission_seq.
    ctl = Timeline(max_pending=2)
    c_accept = [
        ctl.submit(1, 'cap_1'),
        ctl.submit(1, 'cap_2'),
        ctl.submit(1, 'cap_3', 10),
    ]
    c_pending = ctl.pending_count()
    c_due = ctl.take_due(0, block)
    capacity = {
        'max_pending': 2,
        'submits_accepted': [bool(v) for v in c_accept],
        'pending_after_reject': int(c_pending),
        'offsets': [int(op.offset) for op in c_due],
        'counters': ctl.stats(),
    }

    # Clear cutoff: Control('clear') admitted at seq 4 removes pending session
    # 5 entries with seq < 4 and skips an already-due session 5 op (seq 3)
    # from the current batch; a later session 6 entry remains pending.
    cut = Timeline()
    cut.submit(5, 's5_future_1000', 1000)   # seq 1
    cut.submit(6, 's6_future_1000', 1000)   # seq 2
    cut.submit(5, 's5_due_200', 200)        # seq 3
    cut.submit(5, 'clear', None)            # seq 4
    cut_due = cut.take_due(0, block)
    clear_op = next(op for op in cut_due if op.command == 'clear')
    skipped = [
        op for op in cut_due
        if op is not clear_op
        and op.session_id == clear_op.session_id
        and op.admission_seq < clear_op.admission_seq
    ]
    cancelled = cut.cancel_session_before(
        clear_op.session_id, clear_op.admission_seq)
    clear_cutoff = {
        'cutoff_admission_seq': int(clear_op.admission_seq),
        'due_ops': [_due_op_summary(op) for op in cut_due],
        'due_offsets': [int(op.offset) for op in cut_due],
        'skipped_ops': [_due_op_summary(op) for op in skipped],
        'skipped_offsets': [int(op.offset) for op in skipped],
        'cancelled_pending': int(cancelled),
        'timeline_cancelled': int(cancelled + len(skipped)),
        'remaining_pending': int(cut.pending_count()),
        'counters': cut.stats(),
    }

    return {
        'rate_hz': int(RATE),
        'block_samples': int(block),
        'clock_positions': [0] + [b['clock_after'] for b in blocks],
        'blocks': blocks,
        'zero_length': zero_length,
        'capacity': capacity,
        'clear_cutoff': clear_cutoff,
        'counters': timeline.stats(),
        'info': {
            'note': ('deterministic sample-domain scenario; no wall-clock '
                     'time is used or reported'),
        },
    }


def measure_latency_model():
    """Document current buffer/queue constants; NOT an end-to-end measurement."""
    hop_ms = HOP / RATE * 1000.0
    stream_period_ms = STREAM_PERIOD * 1000.0
    pw_latency_ms = float(AUDIO_LATENCY_MS)
    pw_process_ms = float(AUDIO_PROCESS_TIME_MS)
    controller_depth_byte = hidproto.STREAM_DEFAULT_LATENCY
    controller_depth_ms = {0x10: 28.0, 0x20: 40.0, 0x40: 62.5}.get(
        controller_depth_byte)
    known_components = {
        'engine_hop_ms': round(hop_ms, 3),
        'audio_server_latency_ms': pw_latency_ms,
        'audio_server_process_ms': pw_process_ms,
        'bt_stream_period_ms': round(stream_period_ms, 3),
        'controller_buffer_depth_byte': controller_depth_byte,
        'controller_buffer_depth_ms_approx': controller_depth_ms,
    }
    total = sum(v for v in (
        hop_ms, pw_latency_ms, pw_process_ms, stream_period_ms,
        controller_depth_ms) if v is not None)
    return {
        'note': ('Static buffer model only; actual USB/BT end-to-end latency '
                 'must be measured on hardware.'),
        'components': known_components,
        'bridge_queue_limits': {
            'iso_out_queue_max': BridgeBackend.ISO_OUT_QUEUE_MAX,
            'max_pending_packets': BtStreamPipeline.MAX_PENDING_PACKETS,
        },
        'event_time_quantization_ms': round(hop_ms, 3),
        'system_capture_latency_ms_default': float(AUDIO_LATENCY_MS),
        'static_sum_ms_approx': round(total, 3),
    }


WORST_CASE_BLOCKS = 2000
WORST_CASE_FRAMES = HOP
PRODUCT_DEFAULT_WAVEFORM_VOICES = 8
TEST_DEGRADED_WAVEFORM_VOICES = 4
WORST_CASE_EVENT_VOICES = 24
WORST_CASE_EVENT_LAYERS = 8
WORST_CASE_WAVEFORM_TAILS = 4
WORST_CASE_THRESHOLDS = {
    'default_off': {
        'loose': {'p95_ms': 9.5, 'p99_ms': 20.0},
        'strict': {'p95_ms': 4.0, 'p99_ms': 10.0},
    },
    'opt_in': {
        'loose': {'p95_ms': 9.5, 'p99_ms': 20.0},
        'strict': {'p95_ms': 6.0, 'p99_ms': 10.0},
    },
}


def _timing_stats(values):
    return {
        'p50': _percentile(values, 0.5),
        'p95': _percentile(values, 0.95),
        'p99': _percentile(values, 0.99),
        'max': round(max(values), 4) if values else None,
    }


def _synthetic_loop_asset(frames=4800, asset_id='synthetic-loop'):
    """Build a deterministic, in-memory synthetic stereo waveform asset."""
    from ds5.haptic_assets import WaveformAsset

    frames = int(frames)
    t = np.arange(frames, dtype=np.float64) / float(RATE)
    left = (
        0.12 * np.sin(2.0 * np.pi * 300.0 * t)
        + 0.04 * np.sin(2.0 * np.pi * 700.0 * t)
    ).astype(np.float32)
    right = (
        0.10 * np.sin(2.0 * np.pi * 330.0 * t + 0.35)
        + 0.03 * np.sin(2.0 * np.pi * 550.0 * t)
    ).astype(np.float32)
    digest = hashlib.sha256(
        left.tobytes() + right.tobytes()).hexdigest()
    return WaveformAsset(
        left=left, right=right, frames=frames, rate=RATE,
        asset_id=asset_id, variant='default', sha256=digest,
        duration_s=round(frames / float(RATE), 6))


def measure_waveform(blocks=100):
    """Deterministic WaveformPlayer 480-frame render / loop / preemption run.

    Uses only a synthetic in-memory stereo asset (no external files and no
    copyrighted material).  Wall-clock per-block timings are informational;
    the status counters, rendered frame/loop counts and output checksum are
    deterministic for a fixed block count.
    """
    from ds5.waveform_player import (
        WaveformError,
        WaveformPlayer,
        WaveformRequest,
    )

    blocks = int(blocks)
    if blocks < 6:
        raise ValueError('blocks must be >= 6 for the waveform scenario')
    asset = _synthetic_loop_asset(frames=4800, asset_id='synthetic-loop')
    player = WaveformPlayer(max_voices=8, rate=RATE)

    def request(priority):
        return WaveformRequest(
            asset_id=asset.asset_id, variant='default', loop=True,
            loop_start_frame=0, loop_end_frame=asset.frames,
            intensity=0.5, pan=0.0, priority=priority,
            fade_in_ms=0.0, fade_out_ms=1000.0)

    times_ms = []
    checksum = hashlib.sha256()
    frames_rendered = 0
    peak = 0.0
    sumsq = 0.0
    sample_count = 0
    for block_index in range(blocks):
        if block_index < 4:
            player.enqueue_start(asset, request(0))
            player.enqueue_start(asset, request(0))
        elif block_index == 4:
            player.enqueue_start(asset, request(1))
            player.enqueue_start(asset, request(1))
        elif block_index == 5:
            player.enqueue_start(asset, request(2))
            player.enqueue_start(asset, request(2))
        t0 = time.perf_counter()
        out = player.render_at(frames_rendered, HOP)
        times_ms.append((time.perf_counter() - t0) * 1000.0)
        if out is not None:
            left, right = out
            checksum.update(left.tobytes())
            checksum.update(right.tobytes())
            arr_l = np.asarray(left, dtype=np.float64)
            arr_r = np.asarray(right, dtype=np.float64)
            if arr_l.size:
                peak = max(peak, float(np.max(np.abs(arr_l))),
                           float(np.max(np.abs(arr_r))))
                sumsq += float(np.sum(arr_l * arr_l))
                sumsq += float(np.sum(arr_r * arr_r))
                sample_count += int(arr_l.size) + int(arr_r.size)
        frames_rendered += HOP

    status = player.status()
    stats = _timing_stats(times_ms)
    drops = (
        int(status['dropped_waveform_starts'])
        + int(status['dropped_waveforms'])
        + int(status['queue_overflows'])
        + int(status['errors'])
    )

    # Deterministic queue-full probe on a separate player (no timing impact).
    probe = WaveformPlayer(max_voices=8, rate=RATE)
    for index in range(probe.max_queue):
        probe.enqueue_stop(index + 1)
    rejected_code = None
    try:
        probe.enqueue_stop(probe.max_queue + 1)
    except WaveformError as exc:
        rejected_code = exc.code
    probe_status = probe.status()
    queue_probe = {
        'capacity': int(probe.max_queue),
        'accepted': int(probe.max_queue),
        'rejected_code': rejected_code,
        'queue_overflows': int(probe_status['queue_overflows']),
    }

    rms = (math.sqrt(sumsq / float(sample_count))
           if sample_count else 0.0)
    loops = frames_rendered // int(asset.frames)
    return {
        'blocks': blocks,
        'hop_samples': int(HOP),
        'hop_ms': round(HOP / RATE * 1000.0, 4),
        'frames_rendered': int(frames_rendered),
        'loops': int(loops),
        'preemptions': 4,
        'asset': {
            'source': 'synthetic_in_memory',
            'asset_id': asset.asset_id,
            'frames': int(asset.frames),
            'rate': int(asset.rate),
            'loop_start_frame': 0,
            'loop_end_frame': int(asset.frames),
            'fade_out_ms': 1000.0,
            'intensity': 0.5,
            'pan': 0.0,
            'sha256': asset.sha256,
            'external_files': False,
            'copyrighted_material': False,
        },
        'per_block_ms': stats,
        'p50_ms': stats['p50'],
        'p95_ms': stats['p95'],
        'p99_ms': stats['p99'],
        'max_ms': stats['max'],
        'output_peak': round(peak, 6),
        'output_rms': round(rms, 6),
        'output_sha256': checksum.hexdigest(),
        'voices': int(status['voices']),
        'tails': int(status['tails']),
        'queued': int(status['queued']),
        'playing': int(status['playing']),
        'started': int(status['started']),
        'stopped': int(status['stopped']),
        'dropped_waveform_starts': int(
            status['dropped_waveform_starts']),
        'dropped_waveforms': int(status['dropped_waveforms']),
        'dropped_tails': int(status['dropped_tails']),
        'queue_overflows': int(status['queue_overflows']),
        'errors': int(status['errors']),
        'drops': int(drops),
        'status': status,
        'queue_overflow_probe': queue_probe,
        'info': {
            'note': ('per_block_ms values are wall-clock timings and vary '
                     'between runs; status counters, rendered frames/loops, '
                     'output_sha256 and queue_overflow_probe are deterministic '
                     'for a fixed block count. The asset is synthesized in '
                     'memory (no external file or copyrighted sample).'),
        },
    }


def measure_speaker():
    """Deterministic offline speaker timebase + sync-plan truth-table summary."""
    from ds5.timebase import (
        MAX_DELAY_FRAMES,
        MAX_DELAY_MS,
        TimebaseAuthority,
    )

    authority = TimebaseAuthority()
    tb = authority.timebase()
    cases = (
        ('usb_default_disabled', False, False, 'auto', 0, 'usb',
         'quality', 0.0, False),
        ('usb_cue_only', True, False, 'auto', 0, 'usb',
         'quality', 0.0, False),
        ('usb_auto_cue_on', True, True, 'auto', 0, 'usb',
         'quality', 0.0, False),
        ('usb_auto_cue_off', False, True, 'auto', 0, 'usb',
         'quality', 0.0, False),
        ('usb_speaker_delay0', True, True, 'speaker', 0, 'usb',
         'quality', 0.0, False),
        ('usb_speaker_manual_50ms', True, True, 'speaker', 50, 'usb',
         'quality', 0.0, False),
        ('usb_speaker_no_cue', False, True, 'speaker', 50, 'usb',
         'quality', 0.0, False),
        ('usb_haptic_manual_50ms', True, True, 'haptic', 50, 'usb',
         'quality', 0.0, False),
        ('usb_haptic_clamped_250ms', True, True, 'haptic', 250, 'usb',
         'quality', 0.0, False),
        ('bt_quality_auto_lookahead', True, True, 'auto', 0, 'bt',
         'quality', 6.5, True),
        ('bt_quality_auto_no_lookahead', True, True, 'auto', 0, 'bt',
         'quality', 0.0, False),
        ('bt_quality_speaker_clamped', True, True, 'speaker', 250, 'bt',
         'quality', 6.5, True),
        ('bt_legacy_haptic_manual', True, True, 'haptic', 5, 'bt',
         'legacy', 0.0, False),
    )
    plans = []
    for (name, cue_enabled, sync_enabled, target, delay_ms, transport,
         downsampler, lookahead_ms, libopus_available) in cases:
        plan = authority.resolve_plan(
            cue_enabled, sync_enabled, target, delay_ms,
            transport=transport, downsampler=downsampler,
            opus_lookahead_ms=lookahead_ms,
            libopus_available=libopus_available)
        plans.append({
            'name': name,
            'inputs': {
                'cue_enabled': bool(cue_enabled),
                'sync_enabled': bool(sync_enabled),
                'sync_target': target,
                'delay_ms': delay_ms,
                'transport': transport,
                'downsampler': downsampler,
                'opus_lookahead_ms': lookahead_ms,
                'libopus_available': bool(libopus_available),
            },
            'plan': plan.as_dict(),
        })

    return {
        'schema': 1,
        'measured': False,
        'pending_hardware': True,
        'hardware_claimed': False,
        'input_rate_hz': int(tb['input_rate_hz']),
        'reservoir_rate_hz': int(tb['reservoir_rate_hz']),
        'opus_rate_hz': int(tb['opus_rate_hz']),
        'opus_frame_samples': int(tb['opus_frame_samples']),
        'reservoir_frame_samples': int(tb['reservoir_frame_samples']),
        'opus_packet_rate_hz': tb['opus_packet_rate_hz'],
        'opus_nominal_packet_rate_hz': tb['opus_nominal_packet_rate_hz'],
        'opus_nominal_frame_ms': tb['opus_nominal_frame_ms'],
        'bt_packet_interval_ms': tb['bt_packet_interval_ms'],
        'bt_packet_interval_exact_ms': tb['bt_packet_interval_exact_ms'],
        'frame_period_delta_ms': tb['frame_period_delta_ms'],
        'input_frames_per_packet': tb['input_frames_per_packet'],
        'quality_group_delay_samples': tb['quality_group_delay_samples'],
        'quality_group_delay_ms': tb['quality_group_delay_ms'],
        'legacy_resampler_delay_ms': tb['legacy_resampler_delay_ms'],
        'opus_lookahead_ms': tb['opus_lookahead_ms'],
        'get_lookahead': tb['get_lookahead'],
        'first_packet_delay_ms': tb['first_packet_delay_ms'],
        'libopus_available': bool(tb['libopus_available']),
        'warnings': list(tb['warnings']),
        'timebase': tb,
        'speaker_timebase': tb,
        'delay_limits': {
            'max_delay_ms': MAX_DELAY_MS,
            'max_delay_frames': MAX_DELAY_FRAMES,
        },
        'sync_plans': plans,
        'plans': plans,
        'plan_count': len(plans),
        'hardware_sync_claim': False,
        'note': ('Offline 48k/45k/Opus timebase model and sync truth-table '
                 'resolution only. measured=False; system audio <-> haptics '
                 'end-to-end sync, real-device thresholds and 45k/Opus '
                 'calibration remain hardware pending and are not claimed.'),
    }


def _worst_case_perf_strict():
    return os.environ.get('DS5_PERF_STRICT', '').strip().lower() in (
        '1', 'true', 'yes', 'on')


def _worst_case_cpu_model():
    try:
        with open('/proc/cpuinfo', 'r', encoding='utf-8',
                  errors='replace') as handle:
            for line in handle:
                if line.lower().startswith('model name'):
                    return line.split(':', 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine() or 'unknown'


def _worst_case_load_average():
    try:
        return [round(float(value), 3) for value in os.getloadavg()]
    except Exception:
        return None


def _worst_case_rss_kb():
    try:
        with open('/proc/self/status', 'r', encoding='utf-8') as handle:
            for line in handle:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1])
    except Exception:
        pass
    try:
        import resource
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    except Exception:
        return 0


def _worst_case_rss_peak_kb():
    try:
        with open('/proc/self/status', 'r', encoding='utf-8') as handle:
            for line in handle:
                if line.startswith('VmHWM:'):
                    return int(line.split()[1])
    except Exception:
        pass
    return _worst_case_rss_kb()


def _worst_case_environment():
    strict = _worst_case_perf_strict()
    raw = os.environ.get('DS5_PERF_STRICT', '')
    scipy_version = None
    try:
        import scipy
        scipy_version = getattr(scipy, '__version__', None)
    except Exception:
        pass
    return {
        'DS5_PERF_STRICT': raw,
        'perf_strict': bool(strict),
        'perf_profile': 'strict' if strict else 'loose',
        'python': sys.version.split()[0],
        'python_full': sys.version,
        'platform': platform.platform(),
        'machine': platform.machine(),
        'processor': platform.processor(),
        'cpu_model': _worst_case_cpu_model(),
        'cpu_count': os.cpu_count(),
        'load_average': _worst_case_load_average(),
        'numpy': np.__version__,
        'scipy': scipy_version,
        'measured_utc': datetime.now(timezone.utc).isoformat(),
    }


def _worst_case_block_input():
    t = np.arange(HOP, dtype=np.float64) / float(RATE)
    left = (
        0.16 * np.sin(2.0 * np.pi * 440.0 * t)
        + 0.09 * np.sin(2.0 * np.pi * 1320.0 * t)
        + 0.05 * np.sin(2.0 * np.pi * 90.0 * t)
    ).astype(np.float32)
    right = (
        0.16 * np.sin(2.0 * np.pi * 660.0 * t)
        + 0.09 * np.sin(2.0 * np.pi * 1760.0 * t)
        + 0.05 * np.sin(2.0 * np.pi * 110.0 * t)
    ).astype(np.float32)
    return np.stack((left, right), axis=1).astype(np.float32)


class _WorstCaseOut:
    """Deterministic in-memory fake audio sink (no hardware/threads)."""

    __slots__ = ('writes', 'buf', 'sink', 'closed')

    def __init__(self):
        self.writes = 0
        self.buf = None
        self.sink = 'ds-worst-case-fake'
        self.closed = 0

    def write_floats(self, frames):
        self.writes += 1
        self.buf = np.array(frames, copy=True)

    def close(self):
        self.closed += 1


def _worst_case_compensation_doc(controller_key):
    def channel():
        return {
            'polarity': 1,
            'gain_db': 0.0,
            'delay_samples': 1024,
            'biquads': [
                {'b0': 1.0, 'b1': 0.0, 'b2': 0.0,
                 'a0': 1.0, 'a1': 0.0, 'a2': 0.0}
                for _ in range(4)
            ],
            'fir': [1.0] + [0.0] * 127,
        }

    return {
        'schema': 1,
        'controller_key': controller_key,
        'model': 'DualSense',
        'transport': 'usb',
        'firmware_fingerprint': 'c' * 64,
        'provenance': {
            'kind': 'synthetic',
            'absolute_calibrated': False,
            'research_pending': False,
        },
        'profiles': [{
            'profile_id': 'worst-case-max',
            'max_boost_db': 6.0,
            'max_cut_db': 24.0,
            'band_hz': [20.0, 1500.0],
            'left': channel(),
            'right': channel(),
            'crosstalk': {
                'lr_db': None, 'rl_db': None, 'compensated': False,
            },
            'sensitivity': {
                'relative_lr_db': 0.0, 'absolute_calibrated': False,
            },
        }],
    }


def _worst_case_make_engine(tmpdir, opt_in, waveform_voices):
    from ds5.config import Config
    from ds5.engine import Engine

    config_path = Path(tmpdir) / 'config.json'
    if opt_in:
        config_values = {
            'connection': 'usb',
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_waveform_max_voices': int(waveform_voices),
            'haptic_assets_dir': '',
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': True,
            'speaker_sync_target': 'haptic',
            'speaker_cue_delay_ms': 5,
            'haptic_compensation_enabled': True,
            'latency_telemetry_enabled': True,
            'haptics_enabled': True,
            'speaker_enabled': True,
        }
    else:
        config_values = {}
    config_path.write_text(json.dumps(config_values), encoding='utf-8')
    engine = Engine(
        Config(str(config_path)), manage_bridge=False,
        clock=lambda: 0.0)
    engine._engine = HapticEngine(resolve_profile())
    out = _WorstCaseOut()
    engine._out = out
    if not opt_in:
        # Telemetry is enabled as measurement instrumentation only; the
        # default configuration/output path stays untouched.
        engine._telemetry.enabled = True
    return engine, out


def _worst_case_attach_profile(engine, tmpdir):
    from ds5 import actuator_profiles as ap
    from ds5.device_identity import (
        FIRMWARE_SOURCE_USB_LIVE,
        DeviceIdentity,
        FirmwareSnapshot,
    )

    controller_key = 'a' * 32
    store = ap.ProfileStore(str(Path(tmpdir) / 'actuator_profiles'))
    store.save(controller_key, _worst_case_compensation_doc(controller_key))
    engine._actuator_profile_store = store
    engine._device_identity = DeviceIdentity(
        device_key=controller_key, source='usb_serial', model='DualSense',
        transport='usb', link_kind='usb_wired')
    engine._firmware_snapshot = FirmwareSnapshot(
        source=FIRMWARE_SOURCE_USB_LIVE, fingerprint='c' * 64,
        usable_for_profile=True)
    engine._reconcile_actuator_compensation()
    return store


def _worst_case_telemetry_values(engine):
    snapshot = engine._telemetry.snapshot()
    return (float(snapshot.get('write_ms') or 0.0),
            float(snapshot.get('cue_drain_ms') or 0.0))


def _worst_case_scenario_status(per_block_ms, thresholds, profile):
    active = thresholds[profile]
    p95 = per_block_ms['p95']
    p99 = per_block_ms['p99']
    p95_ok = bool(p95 is not None and p95 <= active['p95_ms'])
    p99_ok = bool(p99 is not None and p99 <= active['p99_ms'])
    return {
        'profile': profile,
        'p95_ms': p95,
        'p99_ms': p99,
        'thresholds': active,
        'p95_ok': p95_ok,
        'p99_ok': p99_ok,
        'ok': bool(p95_ok and p99_ok),
    }


def _measure_worst_case_default(blocks=2000):
    from ds5.event_server import EventInbox
    from ds5.haptic_mixer import HapticMixer

    blocks = int(blocks)
    if blocks <= 0:
        raise ValueError('blocks must be positive')
    block = _worst_case_block_input()
    environment = _worst_case_environment()
    profile = environment['perf_profile']
    thresholds = WORST_CASE_THRESHOLDS['default_off']
    failures = []
    with tempfile.TemporaryDirectory(prefix='ds5-worst-default-') as tmp:
        engine, out = _worst_case_make_engine(tmp, False, 0)
        inbox = EventInbox()
        mixer = HapticMixer(inbox, clock=engine._sample_clock)
        engine._haptic_mixer = mixer
        engine._event_inbox = inbox
        # Block generation token for the active session, captured once like
        # the production audio loop does; every measured block passes it
        # explicitly so the generation-token validation and _audio_io_lock
        # paths are exercised (and timed) exactly as in production, and
        # _write_audio's token guard runs per block.  A stale-block scenario
        # is covered separately.
        generation = engine._audio_generation_state
        token = generation.token

        # Default-off active checks (new opt-in objects must not exist).
        if generation.haptic_bus is not None:
            failures.append('default_off: haptic_bus constructed')
        if generation.waveform_player is not None:
            failures.append('default_off: waveform_player constructed')
        if generation.output_stage is not None:
            failures.append('default_off: output_stage constructed')
        if generation.cue_lane is not None:
            failures.append('default_off: cue_lane constructed')
        if generation.sync_plan is not None:
            failures.append('default_off: sync_plan constructed')
        if engine._haptic_bus is not None:
            failures.append('default_off: engine haptic_bus not None')

        times_ms = []
        write_ms = []
        cue_drain_ms = []
        speaker_peak = 0.0
        haptic_peak = 0.0
        output_finite = True
        voice_min = None
        voice_max = None
        layer_min = None
        layer_max = None
        rss_before = _worst_case_rss_kb()
        for _ in range(blocks):
            t0 = time.perf_counter()
            engine._process_block(block, token=token)
            times_ms.append((time.perf_counter() - t0) * 1000.0)
            w, c = _worst_case_telemetry_values(engine)
            write_ms.append(w)
            cue_drain_ms.append(c)
            status = mixer.synth.status()
            voices = int(status['voices'])
            layers = int(status['layers'])
            voice_min = voices if voice_min is None else min(voice_min, voices)
            voice_max = voices if voice_max is None else max(voice_max, voices)
            layer_min = layers if layer_min is None else min(layer_min, layers)
            layer_max = layers if layer_max is None else max(layer_max, layers)
            buf = out.buf
            if buf is not None:
                if not bool(np.all(np.isfinite(buf))):
                    output_finite = False
                speaker_peak = max(
                    speaker_peak, float(np.max(np.abs(buf[:, 0:2]))))
                haptic_peak = max(
                    haptic_peak, float(np.max(np.abs(buf[:, 2:4]))))
        rss_after = _worst_case_rss_kb()
        rss_peak = _worst_case_rss_peak_kb()

        comp_status = engine.actuator_compensation_status()
        cue_status = engine.speaker_cue_status()
        waveform_status = engine.waveform_status()
        if voice_min != 0 or voice_max != 0:
            failures.append(
                f'default_off: synth voices observed {voice_min}..{voice_max}')
        if layer_min != 0 or layer_max != 0:
            failures.append(
                f'default_off: synth layers observed {layer_min}..{layer_max}')
        if comp_status.get('enabled') or comp_status.get('active'):
            failures.append('default_off: compensation enabled/active')
        if comp_status.get('reason') != 'disabled':
            failures.append(
                f"default_off: compensation reason {comp_status.get('reason')!r}")
        if waveform_status.get('enabled') or waveform_status.get('bus_enabled') \
                or waveform_status.get('player_attached'):
            failures.append('default_off: waveform status enabled')
        if cue_status.get('cue_enabled') or cue_status.get('sync_enabled'):
            failures.append('default_off: speaker cue/sync enabled')
        if out.writes != blocks:
            failures.append(
                f'default_off: fake out writes {out.writes} != {blocks}')
        if not output_finite:
            failures.append('default_off: non-finite output')
        if speaker_peak != 0.0:
            failures.append(
                f'default_off: speaker ch0/1 nonzero peak {speaker_peak}')
        if out.buf is None or out.buf.shape != (HOP, 4):
            failures.append(
                f'default_off: last output shape '
                f'{None if out.buf is None else out.buf.shape}')

        per_block = _timing_stats(times_ms)
        write_stats = _timing_stats(write_ms)
        cue_stats = _timing_stats(cue_drain_ms)
        drops_detail = {
            'mixer_dropped_events': int(mixer.status()['dropped_events']),
            'mixer_inbox_dropped': int(getattr(inbox, 'dropped', 0)),
            'waveform_dropped_waveform_starts': 0,
            'waveform_dropped_waveforms': 0,
            'waveform_dropped_tails': 0,
            'waveform_queue_overflows': 0,
            'bus_errors': 0,
            'compensation_errors': int(comp_status.get('errors', 0) or 0),
            'cue_late_cues': int(cue_status.get('late_cues', 0) or 0),
        }
        drops = sum(int(value) for value in drops_detail.values())
        active = {
            'ok': not failures,
            'failures': list(failures),
            'event_voices': 0,
            'event_voices_observed_min': voice_min,
            'event_voices_observed_max': voice_max,
            'event_layers': 0,
            'event_layers_observed_min': layer_min,
            'event_layers_observed_max': layer_max,
            'waveform_voices': 0,
            'waveform_tails': 0,
            'haptic_bus': None,
            'waveform_player': None,
            'output_stage': None,
            'cue_lane': None,
            'compensation': comp_status,
            'speaker_cue': cue_status,
            'waveform_status': waveform_status,
            'speaker_output_peak': round(speaker_peak, 6),
            'haptic_output_peak': round(haptic_peak, 6),
        }
        result = {
            'blocks': blocks,
            'block_frames': int(HOP),
            'hop_ms': round(HOP / RATE * 1000.0, 4),
            'warmup_blocks': 0,
            'per_block_ms': per_block,
            'p50_ms': per_block['p50'],
            'p95_ms': per_block['p95'],
            'p99_ms': per_block['p99'],
            'max_ms': per_block['max'],
            'write_ms': write_stats,
            'cue_drain_ms': cue_stats,
            'rss': {
                'before_kb': int(rss_before),
                'after_kb': int(rss_after),
                'delta_kb': int(rss_after - rss_before),
                'peak_kb': int(rss_peak),
            },
            'rss_kb': int(rss_after),
            'rss_peak_kb': int(rss_peak),
            'rss_delta_kb': int(rss_after - rss_before),
            'drops': int(drops),
            'drops_detail': drops_detail,
            'output': {
                'writes': int(out.writes),
                'shape': list(out.buf.shape) if out.buf is not None else None,
                'finite': bool(output_finite),
                'speaker_peak': round(speaker_peak, 6),
                'haptic_peak': round(haptic_peak, 6),
            },
            'active': active,
            'telemetry_instrumented': True,
            'thresholds': {
                'loose': thresholds['loose'],
                'strict': thresholds['strict'],
                'active': thresholds[profile],
            },
            'status': _worst_case_scenario_status(
                per_block, thresholds, profile),
        }
    if failures:
        raise AssertionError(
            'worst_case default_off active assertions failed: '
            + '; '.join(failures))
    return result


def _new_worst_case_observer():
    """Create mutable observer state for the opt-in worst-case fixture."""
    return {
        'synth_calls': 0,
        'synth_status_calls': 0,
        'synth_errors': [],
        'event_voices_min': None,
        'event_voices_max': None,
        'event_layers_min': None,
        'event_layers_max': None,
        'waveform_render_calls': 0,
        'waveform_voice_calls': 0,
        'waveform_tail_calls': 0,
        'waveform_errors': [],
        'waveform_voices_min': None,
        'waveform_voices_max': None,
        'waveform_tails_min': None,
        'waveform_tails_max': None,
        'waveform_voice_blocks': 0,
        'waveform_tail_blocks': 0,
        'current_voices': 0,
        'current_tails': 0,
        'install_failures': [],
    }


def _reset_worst_case_observer(observer):
    """Reset all measured counters while preserving install diagnostics."""
    install_failures = list(observer.get('install_failures', []))
    fresh = _new_worst_case_observer()
    fresh['install_failures'] = install_failures
    observer.clear()
    observer.update(fresh)


def _install_worst_case_observers(mixer, waveform_player_module, observer):
    """Install active-render observers and verify the wraps are effective.

    Returns ``(original_render_block, original_synth_render)`` for restoration.
    Any missing symbol or failed assignment is recorded in
    ``observer['install_failures']`` so the measurement fails loudly instead
    of silently timing a bypassed path.  The waveform hook is private
    (no public equivalent exposes per-block voice/tail render counts), so its
    original reference is saved and wrapper call counts are asserted later.
    """
    failures = observer.setdefault('install_failures', [])
    original_render_block = getattr(
        waveform_player_module, '_render_playback_block', None)
    if not callable(original_render_block):
        failures.append(
            'observer: waveform_player._render_playback_block is missing '
            'or not callable')
        original_render_block = None
    original_synth_render = getattr(mixer.synth, 'render_at', None)
    if not callable(original_synth_render):
        failures.append(
            'observer: mixer.synth.render_at is missing or not callable')
        original_synth_render = None
    if not callable(getattr(mixer.synth, 'status', None)):
        failures.append(
            'observer: mixer.synth.status is missing or not callable')

    if original_render_block is not None:
        def observed_render_block(pb, n, *, tail):
            try:
                observer['waveform_render_calls'] += 1
                if tail:
                    observer['waveform_tail_calls'] += 1
                    observer['current_tails'] += 1
                else:
                    observer['waveform_voice_calls'] += 1
                    observer['current_voices'] += 1
                return original_render_block(pb, n, tail=tail)
            except Exception as exc:
                observer['waveform_errors'].append(
                    f'{type(exc).__name__}: {exc}')
                raise

        try:
            waveform_player_module._render_playback_block = (
                observed_render_block)
        except Exception as exc:
            failures.append(
                f'observer: waveform wrapper install failed: {exc}')
        else:
            if getattr(waveform_player_module, '_render_playback_block',
                       None) is not observed_render_block:
                failures.append('observer: waveform wrapper is not active')

    if original_synth_render is not None:
        def observed_synth_render(start, n):
            observer['synth_calls'] += 1
            try:
                status_fn = getattr(mixer.synth, 'status', None)
                if not callable(status_fn):
                    raise RuntimeError('mixer.synth.status unavailable')
                status = status_fn()
                if (not isinstance(status, dict)
                        or 'voices' not in status or 'layers' not in status):
                    raise RuntimeError(
                        'mixer.synth.status missing voices/layers')
                voices = int(status['voices'])
                layers = int(status['layers'])
            except Exception as exc:
                observer['synth_errors'].append(
                    f'{type(exc).__name__}: {exc}')
            else:
                observer['synth_status_calls'] += 1
                for key, value in (
                        ('event_voices_min', voices),
                        ('event_voices_max', voices),
                        ('event_layers_min', layers),
                        ('event_layers_max', layers)):
                    current = observer[key]
                    if current is None:
                        observer[key] = value
                    elif key.endswith('_min'):
                        observer[key] = min(current, value)
                    else:
                        observer[key] = max(current, value)
            return original_synth_render(start, n)

        try:
            mixer.synth.render_at = observed_synth_render
        except Exception as exc:
            failures.append(f'observer: synth wrapper install failed: {exc}')
        else:
            if getattr(mixer.synth, 'render_at',
                       None) is not observed_synth_render:
                failures.append('observer: synth wrapper is not active')

    return original_render_block, original_synth_render


def _restore_worst_case_observers(mixer, waveform_player_module,
                                  original_render_block,
                                  original_synth_render):
    """Restore the callables saved by ``_install_worst_case_observers``."""
    if original_render_block is not None:
        try:
            waveform_player_module._render_playback_block = (
                original_render_block)
        except Exception:
            pass
    if original_synth_render is not None:
        try:
            del mixer.synth.render_at
        except Exception:
            pass
        restored = getattr(mixer.synth, 'render_at', None)
        if (restored is not original_synth_render
                and (restored is None
                     or getattr(restored, '__func__', None)
                     is not getattr(original_synth_render, '__func__', None))):
            try:
                mixer.synth.render_at = original_synth_render
            except Exception:
                pass


def _measure_worst_case_opt_in(blocks=2000, waveform_voices=8):
    from ds5.event_proto import Event, Layer
    from ds5.event_server import EventInbox
    from ds5.haptic_mixer import HapticMixer
    from ds5.waveform_player import WaveformRequest
    import ds5.waveform_player as waveform_player_module

    blocks = int(blocks)
    if blocks <= 0:
        raise ValueError('blocks must be positive')
    waveform_voices = int(waveform_voices)
    if not (TEST_DEGRADED_WAVEFORM_VOICES <= waveform_voices
            <= PRODUCT_DEFAULT_WAVEFORM_VOICES):
        raise ValueError(
            f'waveform_voices must be in [{TEST_DEGRADED_WAVEFORM_VOICES}, '
            f'{PRODUCT_DEFAULT_WAVEFORM_VOICES}]')
    low_voices = waveform_voices // 2
    high_voices = waveform_voices - low_voices
    start_priorities = [0] * low_voices + [1] * high_voices

    block = _worst_case_block_input()
    environment = _worst_case_environment()
    profile = environment['perf_profile']
    thresholds = WORST_CASE_THRESHOLDS['opt_in']
    failures = []
    with tempfile.TemporaryDirectory(prefix='ds5-worst-optin-') as tmp:
        engine, out = _worst_case_make_engine(tmp, True, waveform_voices)
        _worst_case_attach_profile(engine, tmp)
        inbox = EventInbox()
        mixer = HapticMixer(inbox, clock=engine._sample_clock)
        engine._haptic_mixer = mixer
        engine._event_inbox = inbox
        generation = engine._audio_generation_state
        # Explicit generation token for the measured blocks (captured once,
        # like the production audio loop): every warmup/measured block passes
        # it so the generation-token validation and _audio_io_lock paths are
        # exercised and timed as in production.  The stale-block scenario is
        # measured separately and never runs inside this session.
        token = generation.token
        stage = generation.output_stage
        ring = getattr(stage, 'delay_ring', None)
        lane = generation.cue_lane
        bus = generation.haptic_bus
        player = generation.waveform_player
        comp = getattr(stage, 'compensator', None)

        # Verify object graph exists before measuring (anti-bypass setup).
        if stage is None or comp is None or ring is None or lane is None \
                or bus is None or player is None:
            failures.append('opt_in: expected stage/comp/ring/lane/bus/player')
        comp_status_initial = engine.actuator_compensation_status()
        if not comp_status_initial.get('active'):
            failures.append(
                f"opt_in: compensation inactive "
                f"({comp_status_initial.get('reason')!r})")
        if comp_status_initial.get('profile_id') != 'worst-case-max':
            failures.append(
                f"opt_in: compensation profile "
                f"{comp_status_initial.get('profile_id')!r}")
        if comp is not None:
            # ActuatorCompensator.status() exposes active/count/delay fields
            # but not the per-channel filter layout, so the biquad/FIR shape
            # is read through the protected channel dict with the original
            # try/except fallback (missing/renamed internals degrade to a
            # recorded failure instead of a crash).
            try:
                left_channel = getattr(comp, '_left', None)
                bq_count = (len(left_channel['biquads'])
                            if isinstance(left_channel, dict) else 0)
                fir_count = (len(left_channel['fir'])
                             if isinstance(left_channel, dict) else 0)
            except (AttributeError, KeyError, TypeError) as exc:
                failures.append(
                    f'opt_in: compensation filter fields unavailable: {exc}')
                bq_count = 0
                fir_count = 0
            if bq_count != 4 or fir_count != 128:
                failures.append(
                    f'opt_in: compensation filters bq={bq_count} '
                    f'fir={fir_count}')
        else:
            bq_count = 0
            fir_count = 0

        asset = _synthetic_loop_asset(frames=4800, asset_id='worst-loop')

        def waveform_request(priority):
            return WaveformRequest(
                asset_id=asset.asset_id, variant='default', loop=True,
                loop_start_frame=0, loop_end_frame=asset.frames,
                intensity=0.5, pan=0.0, priority=priority,
                fade_in_ms=0.0, fade_out_ms=100.0)

        def enqueue_layers():
            for session in (1, 2):
                for index in range(4):
                    inbox.put(
                        session,
                        Layer(f'worst-{session}-{index}', True,
                              'ambience.weather', 'rain', 0.4, 0.0))

        high_play_ids = []

        def waveform_cycle():
            if not high_play_ids:
                raise AssertionError('waveform preemption fixture has no high')
            stop_id = high_play_ids.pop(0)
            new_high = player.enqueue_start(asset, waveform_request(1))
            high_play_ids.append(new_high)
            player.enqueue_stop(stop_id)
            player.enqueue_start(asset, waveform_request(0))
            return 2

        def put_event_pair():
            inbox.put(1, Event('ui.tick', 'default', 1.0, 0.0))
            inbox.put(1, Event('ui.tick', 'default', 1.0, 0.0))

        # --- warmup (not timed) ---
        warmup_blocks = 15
        enqueue_layers()
        started_wave_voices = 0
        for block_index in range(warmup_blocks):
            if started_wave_voices < waveform_voices:
                remaining = waveform_voices - started_wave_voices
                count = min(2, remaining)
                for offset in range(count):
                    priority = start_priorities[started_wave_voices + offset]
                    play_id = player.enqueue_start(
                        asset, waveform_request(priority))
                    if priority > 0:
                        high_play_ids.append(play_id)
                started_wave_voices += count
            elif (block_index - 4) % 5 == 0:
                waveform_cycle()
            if block_index > 0 and block_index % 20 == 0:
                enqueue_layers()
            put_event_pair()
            engine._process_block(block, token=token)

        # warmup should leave 8/4 voices/tails for the default scenario.
        if player.status()['voices'] != waveform_voices:
            failures.append(
                f"opt_in warmup: waveform voices "
                f"{player.status()['voices']} != {waveform_voices}")
        if player.status()['tails'] < 2:
            failures.append(
                f"opt_in warmup: waveform tails "
                f"{player.status()['tails']} < 2")

        # --- counters/status before measurement ---
        comp_before = comp.status() if comp is not None else {}
        bus_before = bus.snapshot() if bus is not None else {}
        lane_before = lane.status() if lane is not None else {}
        mixer_before = mixer.status()

        # --- lightweight active observers (verified/live for every block) ---
        observer = _new_worst_case_observer()

        times_ms = []
        write_ms = []
        cue_drain_ms = []
        cue_drain_nonzero_blocks = 0
        waveform_tails_after = []
        speaker_peak = 0.0
        haptic_peak = 0.0
        output_finite = True
        small_cue = np.full(8, 0.05, dtype=np.float32)
        long_cue = np.full(96000, 0.1, dtype=np.float32)
        out_writes_before = out.writes
        rss_before = _worst_case_rss_kb()
        original_render_block = None
        original_synth_render = None
        try:
            original_render_block, original_synth_render = (
                _install_worst_case_observers(
                    mixer, waveform_player_module, observer))
            if observer['install_failures']:
                failures.extend(observer['install_failures'])
            for block_index in range(blocks):
                # Control-plane setup outside the measured Engine block:
                # event commands (max 2/block cap), layer lease refresh,
                # waveform preempt/stop/start cycle, cue commands.
                put_event_pair()
                if block_index > 0 and block_index % 20 == 0:
                    enqueue_layers()
                if block_index % 5 == 4:
                    waveform_cycle()
                if block_index % 100 == 0:
                    engine.schedule_speaker_cue(long_cue, long_cue)
                for _ in range(3):
                    engine.schedule_speaker_cue(small_cue, small_cue)

                observer['current_voices'] = 0
                observer['current_tails'] = 0
                t0 = time.perf_counter()
                engine._process_block(block, token=token)
                times_ms.append((time.perf_counter() - t0) * 1000.0)
                w, c = _worst_case_telemetry_values(engine)
                write_ms.append(w)
                cue_drain_ms.append(c)
                if c > 0.0:
                    cue_drain_nonzero_blocks += 1

                cur_v = observer['current_voices']
                cur_t = observer['current_tails']
                for key, value in (
                        ('waveform_voices_min', cur_v),
                        ('waveform_voices_max', cur_v),
                        ('waveform_tails_min', cur_t),
                        ('waveform_tails_max', cur_t)):
                    current = observer[key]
                    if current is None:
                        observer[key] = value
                    elif key.endswith('_min'):
                        observer[key] = min(current, value)
                    else:
                        observer[key] = max(current, value)
                if cur_v == waveform_voices:
                    observer['waveform_voice_blocks'] += 1
                if cur_t == WORST_CASE_WAVEFORM_TAILS:
                    observer['waveform_tail_blocks'] += 1
                waveform_tails_after.append(
                    int(player.status()['tails']))

                buf = out.buf
                if buf is not None:
                    if not bool(np.all(np.isfinite(buf))):
                        output_finite = False
                    speaker_peak = max(
                        speaker_peak, float(np.max(np.abs(buf[:, 0:2]))))
                    haptic_peak = max(
                        haptic_peak, float(np.max(np.abs(buf[:, 2:4]))))
        finally:
            _restore_worst_case_observers(
                mixer, waveform_player_module,
                original_render_block, original_synth_render)

        rss_after = _worst_case_rss_kb()
        rss_peak = _worst_case_rss_peak_kb()

        # --- final status / active assertions ---
        player_status = player.status()
        synth_status = mixer.synth.status()
        bus_after = bus.snapshot()
        comp_after = comp.status()
        lane_after = lane.status()
        ring_after = ring.status()
        comp_status_final = engine.actuator_compensation_status()
        cue_status_final = engine.speaker_cue_status()
        mixer_after = mixer.status()

        def require(condition, message):
            if not condition:
                failures.append(message)

        require(not observer['install_failures'],
                f"observer install failures: {observer['install_failures']}")
        require(not observer['synth_errors'],
                f"observer synth errors: {observer['synth_errors']}")
        require(not observer['waveform_errors'],
                f"observer waveform errors: {observer['waveform_errors']}")
        require(observer['synth_calls'] == blocks,
                f"observer synth calls {observer['synth_calls']} != {blocks}")
        require(observer['synth_status_calls'] == blocks,
                "observer synth status calls "
                f"{observer['synth_status_calls']} != {blocks}")
        require(observer['event_voices_min'] == WORST_CASE_EVENT_VOICES
                and observer['event_voices_max'] == WORST_CASE_EVENT_VOICES,
                "event voices observed "
                f"{observer['event_voices_min']}..{observer['event_voices_max']} "
                f"!= {WORST_CASE_EVENT_VOICES}")
        require(observer['event_layers_min'] == WORST_CASE_EVENT_LAYERS
                and observer['event_layers_max'] == WORST_CASE_EVENT_LAYERS,
                "event layers observed "
                f"{observer['event_layers_min']}..{observer['event_layers_max']} "
                f"!= {WORST_CASE_EVENT_LAYERS}")
        require(observer['waveform_render_calls'] > 0,
                "observer waveform render hook was never called")
        require(observer['waveform_voice_calls']
                == blocks * waveform_voices,
                "observer waveform voice calls "
                f"{observer['waveform_voice_calls']} != "
                f"{blocks * waveform_voices}")
        require(observer['waveform_tail_calls']
                == blocks * WORST_CASE_WAVEFORM_TAILS,
                "observer waveform tail calls "
                f"{observer['waveform_tail_calls']} != "
                f"{blocks * WORST_CASE_WAVEFORM_TAILS}")
        require(observer['waveform_render_calls']
                == blocks * (waveform_voices + WORST_CASE_WAVEFORM_TAILS),
                "observer waveform render calls "
                f"{observer['waveform_render_calls']} != "
                f"{blocks * (waveform_voices + WORST_CASE_WAVEFORM_TAILS)}")
        require(observer['waveform_voices_min'] == waveform_voices
                and observer['waveform_voices_max'] == waveform_voices,
                "waveform voices observed "
                f"{observer['waveform_voices_min']}.."
                f"{observer['waveform_voices_max']} != {waveform_voices}")
        require(observer['waveform_tails_min'] == WORST_CASE_WAVEFORM_TAILS
                and observer['waveform_tails_max']
                == WORST_CASE_WAVEFORM_TAILS,
                "waveform tails observed "
                f"{observer['waveform_tails_min']}.."
                f"{observer['waveform_tails_max']} != "
                f"{WORST_CASE_WAVEFORM_TAILS}")
        require(observer['waveform_voice_blocks'] == blocks,
                "waveform voice active blocks "
                f"{observer['waveform_voice_blocks']} != {blocks}")
        require(observer['waveform_tail_blocks'] == blocks,
                "waveform tail active blocks "
                f"{observer['waveform_tail_blocks']} != {blocks}")
        require(player_status['voices'] == waveform_voices,
                f"player voices {player_status['voices']} != "
                f"{waveform_voices}")
        require(player_status['tails'] == WORST_CASE_WAVEFORM_TAILS,
                f"player tails {player_status['tails']} != "
                f"{WORST_CASE_WAVEFORM_TAILS}")
        require(player_status['dropped_waveform_starts'] == 0,
                "waveform dropped starts")
        require(player_status['dropped_waveforms'] == 0,
                "waveform dropped waveforms")
        require(player_status['dropped_tails'] == 0,
                "waveform dropped tails")
        require(player_status['queue_overflows'] == 0,
                "waveform queue overflows")
        require(player_status['errors'] == 0, "waveform errors")
        require(player_status['started'] > 8,
                "waveform preemption/start activity not observed")
        require(comp_after['applied_blocks'] - comp_before[
            'applied_blocks'] == blocks,
            "compensation applied blocks "
            f"{comp_after['applied_blocks'] - comp_before['applied_blocks']} "
            f"!= {blocks}")
        require(comp_after['bypass_blocks'] - comp_before[
            'bypass_blocks'] == 0, "compensation bypass blocks nonzero")
        require(comp_after['errors'] == 0, "compensation errors")
        require(comp_status_final.get('active') is True,
                "compensation final inactive")
        require(comp_status_final.get('errors', 0) == 0,
                "compensation status errors")
        require(bus_after['sources'] == 1,
                f"bus sources {bus_after['sources']} != 1")
        require(bus_after['active_blocks'] - bus_before[
            'active_blocks'] == blocks,
            "bus active blocks "
            f"{bus_after['active_blocks'] - bus_before['active_blocks']} "
            f"!= {blocks}")
        require(bus_after['errors'] == 0, "bus errors")
        require(ring_after.get('active') is True
                and ring_after.get('depth', 0) > 0,
                f"delay ring inactive: {ring_after}")
        require(ring_after.get('delay_frames') == 240,
                f"delay ring delay {ring_after.get('delay_frames')} != 240")
        require(ring_after.get('delay_clamped', 0) == 0,
                "delay ring clamped")
        require(lane_after.get('cue_enabled') is True
                and lane_after.get('sync_enabled') is True
                and lane_after.get('sync_side') == 'haptic',
                f"cue lane status unexpected: {lane_after}")
        require(lane_after.get('playing', 0) >= 1,
                f"cue lane playing {lane_after.get('playing')} < 1")
        require(lane_after.get('total_frames', 0) > 0,
                "cue lane total_frames <= 0")
        require(lane_after.get('late_cues', 0) == 0, "cue late_cues")
        require(lane_after.get('delay_clamped') is False,
                "cue delay_clamped")
        require(cue_drain_nonzero_blocks == blocks,
                "cue drain nonzero blocks "
                f"{cue_drain_nonzero_blocks} != {blocks}")
        require(cue_status_final.get('cue_enabled') is True
                and cue_status_final.get('sync_enabled') is True
                and cue_status_final.get('sync_side') == 'haptic',
                f"speaker cue status unexpected: {cue_status_final}")
        require(mixer_after['dropped_events'] - mixer_before[
            'dropped_events'] == 0, "mixer dropped events nonzero")
        require(int(getattr(inbox, 'dropped', 0)) == 0,
                f"inbox dropped {getattr(inbox, 'dropped', 0)}")
        require(mixer_after['events'] - mixer_before['events']
                == 2 * blocks,
                "mixer applied events "
                f"{mixer_after['events'] - mixer_before['events']} "
                f"!= {2 * blocks}")
        require(0 <= synth_status['voices'] <= WORST_CASE_EVENT_VOICES,
                f"synth final voices {synth_status['voices']} out of range")
        require(synth_status['layers'] == WORST_CASE_EVENT_LAYERS,
                f"synth final layers {synth_status['layers']} != "
                f"{WORST_CASE_EVENT_LAYERS}")
        require(synth_status['dropped'] == 0,
                f"synth dropped {synth_status['dropped']}")
        require(out.writes - out_writes_before == blocks,
                f'fake out writes {out.writes - out_writes_before} != '
                f'{blocks}')
        require(output_finite, 'non-finite output')
        require(speaker_peak > 0.0,
                'speaker cue did not reach fake out ch0/1')
        require(haptic_peak > 0.0,
                'haptic output did not reach fake out ch2/3')
        require(out.buf is not None and out.buf.shape == (HOP, 4),
                f'last output shape '
                f'{None if out.buf is None else out.buf.shape}')

        per_block = _timing_stats(times_ms)
        write_stats = _timing_stats(write_ms)
        cue_stats = _timing_stats(cue_drain_ms)
        drops_detail = {
            'mixer_dropped_events': int(
                mixer_after['dropped_events'] - mixer_before['dropped_events']),
            'mixer_inbox_dropped': int(getattr(inbox, 'dropped', 0)),
            'waveform_dropped_waveform_starts': int(
                player_status['dropped_waveform_starts']),
            'waveform_dropped_waveforms': int(
                player_status['dropped_waveforms']),
            'waveform_dropped_tails': int(player_status['dropped_tails']),
            'waveform_queue_overflows': int(
                player_status['queue_overflows']),
            'bus_errors': int(bus_after['errors'] - bus_before['errors']),
            'compensation_errors': int(
                comp_after['errors'] - comp_before['errors']),
            'cue_late_cues': int(
                lane_after['late_cues'] - lane_before.get('late_cues', 0)),
        }
        drops = sum(int(value) for value in drops_detail.values())
        active = {
            'ok': not failures,
            'failures': list(failures),
            'event_voices': WORST_CASE_EVENT_VOICES,
            'event_voices_observed_min': observer['event_voices_min'],
            'event_voices_observed_max': observer['event_voices_max'],
            'event_layers': WORST_CASE_EVENT_LAYERS,
            'event_layers_observed_min': observer['event_layers_min'],
            'event_layers_observed_max': observer['event_layers_max'],
            'waveform_voices': waveform_voices,
            'waveform_voices_observed_min': observer[
                'waveform_voices_min'],
            'waveform_voices_observed_max': observer[
                'waveform_voices_max'],
            'waveform_tails': WORST_CASE_WAVEFORM_TAILS,
            'waveform_tails_observed_min': observer['waveform_tails_min'],
            'waveform_tails_observed_max': observer['waveform_tails_max'],
            'waveform_voice_active_blocks': int(
                observer['waveform_voice_blocks']),
            'waveform_tail_active_blocks': int(
                observer['waveform_tail_blocks']),
            'waveform_tails_after_min': min(waveform_tails_after)
            if waveform_tails_after else 0,
            'waveform_tails_after_max': max(waveform_tails_after)
            if waveform_tails_after else 0,
            'compensation': {
                'active': bool(comp_status_final.get('active')),
                'profile_id': comp_status_final.get('profile_id'),
                'reason': comp_status_final.get('reason'),
                'biquads_per_channel': int(bq_count),
                'fir_taps_per_channel': int(fir_count),
                'delay_samples': int(comp_status_final.get(
                    'delay_samples', 0) or 0),
                'applied_blocks_during': int(
                    comp_after['applied_blocks']
                    - comp_before['applied_blocks']),
                'bypass_blocks': int(
                    comp_after['bypass_blocks'] - comp_before[
                        'bypass_blocks']),
                'errors': int(comp_after['errors']),
            },
            'delay_ring': dict(ring_after),
            'speaker_cue': {
                **cue_status_final,
                'drain_nonzero_blocks': int(cue_drain_nonzero_blocks),
                'last_drain_ns': int(getattr(lane, 'last_drain_ns', 0)),
            },
            'haptic_bus': {
                'sources': int(bus_after['sources']),
                'active_blocks_during': int(
                    bus_after['active_blocks'] - bus_before['active_blocks']),
                'errors_during': int(
                    bus_after['errors'] - bus_before['errors']),
                'paused': bool(bus_after['paused']),
            },
            'mixer': {
                'events_during': int(
                    mixer_after['events'] - mixer_before['events']),
                'layers_commands_during': int(
                    mixer_after['layers'] - mixer_before['layers']),
                'dropped_events_during': int(
                    mixer_after['dropped_events']
                    - mixer_before['dropped_events']),
                'inbox_dropped': int(getattr(inbox, 'dropped', 0)),
            },
            'player': player_status,
            'synth_final': synth_status,
            'speaker_output_peak': round(speaker_peak, 6),
            'haptic_output_peak': round(haptic_peak, 6),
        }
        result = {
            'blocks': blocks,
            'block_frames': int(HOP),
            'hop_ms': round(HOP / RATE * 1000.0, 4),
            'warmup_blocks': int(warmup_blocks),
            'waveform_voices': int(waveform_voices),
            'product_default_waveform_voices': int(
                PRODUCT_DEFAULT_WAVEFORM_VOICES),
            'degraded_test_combo': bool(
                waveform_voices != PRODUCT_DEFAULT_WAVEFORM_VOICES),
            'per_block_ms': per_block,
            'p50_ms': per_block['p50'],
            'p95_ms': per_block['p95'],
            'p99_ms': per_block['p99'],
            'max_ms': per_block['max'],
            'write_ms': write_stats,
            'cue_drain_ms': cue_stats,
            'rss': {
                'before_kb': int(rss_before),
                'after_kb': int(rss_after),
                'delta_kb': int(rss_after - rss_before),
                'peak_kb': int(rss_peak),
            },
            'rss_kb': int(rss_after),
            'rss_peak_kb': int(rss_peak),
            'rss_delta_kb': int(rss_after - rss_before),
            'drops': int(drops),
            'drops_detail': drops_detail,
            'output': {
                'writes': int(out.writes - out_writes_before),
                'total_writes': int(out.writes),
                'shape': list(out.buf.shape) if out.buf is not None else None,
                'finite': bool(output_finite),
                'speaker_peak': round(speaker_peak, 6),
                'haptic_peak': round(haptic_peak, 6),
            },
            'active': active,
            'telemetry_instrumented': True,
            'thresholds': {
                'loose': thresholds['loose'],
                'strict': thresholds['strict'],
                'active': thresholds[profile],
            },
            'status': _worst_case_scenario_status(
                per_block, thresholds, profile),
        }
    if failures:
        raise AssertionError(
            'worst_case opt_in active assertions failed: '
            + '; '.join(failures))
    return result


def measure_worst_case_opt_in(blocks=2000, waveform_voices=8):
    """Public shared entry for the full opt-in worst-case measurement."""
    return _measure_worst_case_opt_in(
        blocks=blocks, waveform_voices=waveform_voices)


def measure_worst_case_default(blocks=2000):
    """Public shared entry for the default-off worst-case measurement."""
    return _measure_worst_case_default(blocks=blocks)


def measure_worst_case(blocks=WORST_CASE_BLOCKS,
                       waveform_voices=PRODUCT_DEFAULT_WAVEFORM_VOICES):
    """Full Engine._process_block worst-case measurement (default + opt-in).

    Single-threaded, fake output/sample clock, no real audio device or
    background threads.  2000 x 480-frame blocks (20 s equivalent) exercise
    the complete Engine._process_block path including _audio_io_lock, event
    mixer, HapticBus/WaveformPlayer, compensation + final limiter, haptic
    delay ring, speaker cue drain/render and fake sink write.  Sub-timings
    write_ms and cue_drain_ms are recorded separately and are not added to
    the block total.
    """
    blocks = int(blocks)
    waveform_voices = int(waveform_voices)
    environment = _worst_case_environment()
    profile = environment['perf_profile']
    default_result = _measure_worst_case_default(blocks=blocks)
    opt_in_result = _measure_worst_case_opt_in(
        blocks=blocks, waveform_voices=waveform_voices)

    def active_status(result, thresholds):
        active = thresholds[profile]
        p95 = result['per_block_ms']['p95']
        p99 = result['per_block_ms']['p99']
        p95_ok = bool(p95 is not None and p95 <= active['p95_ms'])
        p99_ok = bool(p99 is not None and p99 <= active['p99_ms'])
        return {
            'profile': profile,
            'p95_ms': p95,
            'p99_ms': p99,
            'thresholds': active,
            'p95_ok': p95_ok,
            'p99_ok': p99_ok,
            'ok': bool(p95_ok and p99_ok),
        }

    status_default = active_status(
        default_result, WORST_CASE_THRESHOLDS['default_off'])
    status_opt_in = active_status(
        opt_in_result, WORST_CASE_THRESHOLDS['opt_in'])
    thresholds = {
        'default_off': {
            'loose': dict(WORST_CASE_THRESHOLDS['default_off']['loose']),
            'strict': dict(WORST_CASE_THRESHOLDS['default_off']['strict']),
        },
        'opt_in': {
            'loose': dict(WORST_CASE_THRESHOLDS['opt_in']['loose']),
            'strict': dict(WORST_CASE_THRESHOLDS['opt_in']['strict']),
        },
        'active_profile': profile,
    }
    status = {
        'profile': profile,
        'default_off': status_default,
        'opt_in': status_opt_in,
        'ok': bool(status_default['ok'] and status_opt_in['ok']),
        'default_off_ok': bool(status_default['ok']),
        'opt_in_ok': bool(status_opt_in['ok']),
        'degraded': bool(
            waveform_voices != PRODUCT_DEFAULT_WAVEFORM_VOICES),
        'waveform_voices': int(waveform_voices),
        'product_default_waveform_voices': int(
            PRODUCT_DEFAULT_WAVEFORM_VOICES),
        'note': ('Thresholds apply only to the same environment/profile '
                 '(DS5_PERF_STRICT loose/strict). No threshold is relaxed '
                 'and hardware latency is not claimed.'),
    }
    active_ok = bool(
        default_result['active']['ok'] and opt_in_result['active']['ok'])
    return {
        'blocks': blocks,
        'block_frames': int(HOP),
        'hop_samples': int(HOP),
        'equivalent_seconds': round(blocks * HOP / RATE, 3),
        'waveform_voices': int(waveform_voices),
        'product_default_waveform_voices': int(
            PRODUCT_DEFAULT_WAVEFORM_VOICES),
        'degraded': bool(
            waveform_voices != PRODUCT_DEFAULT_WAVEFORM_VOICES),
        'environment': environment,
        'thresholds': thresholds,
        'default_off': default_result,
        'opt_in': opt_in_result,
        # Convenience aliases for the primary (full opt-in) measurement.
        'per_block_ms': opt_in_result['per_block_ms'],
        'p50_ms': opt_in_result['p50_ms'],
        'p95_ms': opt_in_result['p95_ms'],
        'p99_ms': opt_in_result['p99_ms'],
        'max_ms': opt_in_result['max_ms'],
        'write_ms': opt_in_result['write_ms'],
        'cue_drain_ms': opt_in_result['cue_drain_ms'],
        'rss': opt_in_result['rss'],
        'rss_kb': opt_in_result['rss_kb'],
        'rss_peak_kb': opt_in_result['rss_peak_kb'],
        'rss_delta_kb': opt_in_result['rss_delta_kb'],
        'drops': opt_in_result['drops'],
        'drops_detail': opt_in_result['drops_detail'],
        'active': opt_in_result['active'],
        'active_assertions': {
            'ok': active_ok,
            'default_off': default_result['active'],
            'opt_in': opt_in_result['active'],
        },
        'status': status,
        'info': {
            'note': ('Synthetic in-memory block/waveform/profile fixtures; '
                     'fake sink and SampleClock; single-threaded; no real '
                     'audio/background threads/hardware. Timing, RSS and load '
                     'average are environmental; active counts, thresholds '
                     'and status fields are deterministic for this profile.'),
        },
    }


def collect(section='all'):
    result = {
        'meta': {
            'tool': 'tools/baseline_measure.py',
            'version': __version__,
            'generated_utc': datetime.now(timezone.utc).isoformat(),
            'python': sys.version.split()[0],
            'platform': platform.platform(),
            'numpy': np.__version__,
        },
    }
    if section in ('all', 'dsp'):
        result['dsp'] = measure_dsp()
    if section in ('all', 'mixer'):
        result['mixer'] = measure_mixer()
    if section in ('all', 'downsample'):
        result['downsample'] = measure_downsample()
    if section in ('all', 'downsample-quality'):
        result['downsample_quality'] = measure_downsample_quality()
    if section in ('all', 'stream'):
        result['stream'] = measure_stream()
    if section in ('all', 'latency'):
        result['latency'] = measure_latency_model()
    if section in ('all', 'timeline'):
        result['timeline'] = measure_timeline()
    if section in ('all', 'waveform'):
        result['waveform'] = measure_waveform()
    if section in ('all', 'speaker'):
        result['speaker'] = measure_speaker()
    if section in ('all', 'worst_case'):
        result['worst_case'] = measure_worst_case()
    return result


def _format_text(data):
    lines = []
    meta = data.get('meta', {})
    lines.append('DS5Hub Linux baseline measurement')
    lines.append(f"version={meta.get('version')} python={meta.get('python')} "
                 f"numpy={meta.get('numpy')}")
    if 'dsp' in data:
        d = data['dsp']
        lines.append(
            f"[dsp] blocks={d['blocks']} hop={d['hop_ms']}ms "
            f"per_block p50={d['per_block_ms']['p50']}ms "
            f"p95={d['per_block_ms']['p95']}ms "
            f"rms={d['output_rms']} peak={d['output_peak_max']}")
        lines.append(f"[dsp] output band energy: {d['output_band_energy']}")
    if 'mixer' in data:
        m = data['mixer']
        lines.append(
            f"[mixer] event={m['event']} trials={m['trials']} "
            f"first_response_ms p50={m['first_response_ms_p50']} "
            f"p95={m['first_response_ms_p95']} "
            f"mixer_latency_p50={m['mixer_latency_p50_ms']}ms")
    if 'downsample' in data:
        ds = data['downsample']
        lines.append(
            f"[downsample] {ds['input_rate_hz']}->{ds['output_rate_hz']}Hz "
            f"{ds['payload_bytes']}B/{ds['output_frames_per_packet']}frames")
        for freq, item in ds['responses'].items():
            if item:
                lines.append(
                    f"  {freq:>4}Hz gain={item['gain_db']}dB "
                    f"rel100={item['relative_to_100hz_db']}dB "
                    f"thd={item['thd_db']}dB")
        for amp, item in ds['low_level_100hz'].items():
            if item:
                lines.append(
                    f"  low-level amp={amp} output_rms={item['output_rms_s8']} "
                    f"ideal_rms={item['ideal_rms_s8']} gain={item['gain_db']}dB")
    if 'downsample_quality' in data:
        dq = data['downsample_quality']
        fir = dq['fir']
        lines.append(
            f"[downsample_quality] {dq['input_rate_hz']}->"
            f"{dq['output_rate_hz']}Hz {dq['payload_bytes']}B/"
            f"{dq['output_frames_per_packet']}frames "
            f"ratio=1:{dq['decimation_ratio']}")
        lines.append(
            f"  FIR taps={fir['taps']} phases={fir['phases']}x"
            f"{fir['taps_per_phase']} beta={fir['kaiser_beta']} "
            f"cutoff={fir['cutoff_hz']}Hz "
            f"group_delay={fir['group_delay_samples']}samples/"
            f"{fir['group_delay_ms']}ms "
            f"checksum={fir['coefficient_checksum_sha256']}")
        lines.append(
            f"  passband_ripple={fir['passband_ripple_db']}dB "
            f"rel100={fir['passband_max_relative_100hz_db']}dB "
            f"stopband_attenuation={fir['stopband_attenuation_db']}dB "
            f"dither={dq['config']['dither']} "
            f"noise_shaping={dq['config']['noise_shaping']}")
        for freq, item in dq['responses'].items():
            lines.append(
                f"  {freq:>4}Hz fir_rel100={item['relative_to_100hz_db']}dB "
                f"tone_gain={item['gain_db']}dB "
                f"thd={item['thd_db']}dB "
                f"legacy_gain={item['legacy_gain_db']}dB "
                f"legacy_thd={item['legacy_thd_db']}dB")
        thd = dq['thd_noise_dc_100hz']
        lines.append(
            f"  thd100 quality={thd['quality_thd_db']}dB "
            f"legacy={thd['legacy_thd_db']}dB "
            f"improvement={thd['thd_improvement_db']}dB "
            f"dc={thd['quality_dc_offset_lsb']}lsb "
            f"noise={thd['quality_noise_floor_rms_lsb']}lsb")
        zero = dq['zero_input']
        lines.append(
            f"  zero_input all_zero={zero['all_zero']} "
            f"payloads={zero['payloads']} "
            f"tpdf_nonzero_bytes={zero['dither_tpdf_zero_input_nonzero_bytes']}")
        cad = dq['cadence']
        lines.append(
            f"  cadence packets={cad['expected_packets']} "
            f"old_formula={cad['old_formula_floor_n_15_16_480']} "
            f"phase_identical={cad['phase_continuity_identical']} "
            f"first_calls="
            f"{[cad['chunks'][k]['first_packet_call'] for k in cad['chunks']]}")
        cpu = dq['cpu']
        lines.append(
            f"  cpu chunk480 p95={cpu['chunk_480']['p95_ms']}ms "
            f"p99={cpu['chunk_480']['p99_ms']}ms "
            f"max={cpu['chunk_480']['max_ms']}ms | "
            f"chunk48 p95={cpu['chunk_48']['p95_ms']}ms")
    if 'stream' in data:
        st = data['stream']
        sizes = [r['size'] for r in st['reports']]
        seqs = [r['seq_nibble'] for r in st['reports']]
        lines.append(
            f"[stream] opus_version={st['opus_version']} "
            f"reports={len(st['reports'])} sizes={sizes} seqs={seqs} "
            f"modes={'->'.join(st['mode_transitions'])}")
        lines.append(f"[stream] reports: {st['reports']}")
        lines.append(f"[stream] queue_counts: {st['queue_counts']}")
        lines.append(f"[stream] codecs: {st['codecs']}")
        lines.append(f"[stream] counters: {st['counters']}")
        lines.append(
            f"[stream] INFO wall_time_ms={st['info']['wall_time_ms']} "
            '(informational only)')
    if 'latency' in data:
        lat = data['latency']
        lines.append(f"[latency] {lat['note']}")
        lines.append(f"  components: {lat['components']}")
        lines.append(f"  static_sum_ms_approx={lat['static_sum_ms_approx']}")
    if 'timeline' in data:
        tl = data['timeline']
        c = tl['counters']
        lines.append(
            f"[timeline] rate={tl['rate_hz']} block={tl['block_samples']} "
            f"offsets={[b['offsets'] for b in tl['blocks']]} "
            f"submitted={c['submitted']} taken={c['taken']} "
            f"late={c['late']} late_samples={c['late_samples']} "
            f"capacity_rejected={tl['capacity']['counters']['rejected_capacity']} "
            f"clear_cancelled={tl['clear_cutoff']['timeline_cancelled']}")
        lines.append(f"[timeline] blocks: {tl['blocks']}")
        lines.append(f"[timeline] zero_length: {tl['zero_length']}")
        lines.append(f"[timeline] capacity: {tl['capacity']}")
        lines.append(f"[timeline] clear_cutoff: {tl['clear_cutoff']}")
    if 'waveform' in data:
        wf = data['waveform']
        lines.append(
            f"[waveform] blocks={wf['blocks']} hop={wf['hop_ms']}ms "
            f"frames={wf['frames_rendered']} loops={wf['loops']} "
            f"preemptions={wf['preemptions']} "
            f"p50={wf['p50_ms']}ms p95={wf['p95_ms']}ms "
            f"p99={wf['p99_ms']}ms voices={wf['voices']} "
            f"tails={wf['tails']} started={wf['started']} "
            f"stopped={wf['stopped']} drops={wf['drops']} "
            f"queue_overflows={wf['queue_overflows']} "
            f"errors={wf['errors']} peak={wf['output_peak']}")
        lines.append(
            f"[waveform] asset={wf['asset']['source']} "
            f"sha256={wf['asset']['sha256'][:16]}... "
            f"output_sha256={wf['output_sha256'][:16]}... "
            f"queue_probe={wf['queue_overflow_probe']}")
    if 'speaker' in data:
        sp = data['speaker']
        lines.append(
            f"[speaker] {sp['input_rate_hz']}->{sp['reservoir_rate_hz']}Hz "
            f"opus_packet_rate={sp['opus_packet_rate_hz']}Hz "
            f"frame_samples={sp['opus_frame_samples']} "
            f"bt_interval={sp['bt_packet_interval_ms']}ms "
            f"quality_delay={sp['quality_group_delay_ms']}ms "
            f"lookahead={sp['opus_lookahead_ms']} "
            f"get_lookahead={sp['get_lookahead']} "
            f"first_packet_delay={sp['first_packet_delay_ms']}ms "
            f"measured={sp['measured']} "
            f"hardware_claimed={sp['hardware_claimed']} "
            f"warnings={len(sp['warnings'])}")
        lines.append(
            f"[speaker] sync_plans={sp['plan_count']} "
            f"delay_limits={sp['delay_limits']} "
            f"hardware_sync_claim={sp['hardware_sync_claim']}")
        for item in sp['sync_plans']:
            plan = item['plan']
            lines.append(
                f"  {item['name']}: target={plan['sync_target']} "
                f"side={plan['sync_side']} "
                f"haptic_delay={plan['haptic_delay_frames']} "
                f"speaker_delay={plan['speaker_delay_frames']} "
                f"noop_no_cue={plan['sync_noop_no_cue']} "
                f"clamped={plan['delay_clamped']}")
    if 'worst_case' in data:
        wc = data['worst_case']
        env = wc['environment']
        lines.append(
            f"[worst_case] blocks={wc['blocks']} "
            f"block_frames={wc['block_frames']} "
            f"equivalent_s={wc['equivalent_seconds']} "
            f"profile={env['perf_profile']} "
            f"strict={env['perf_strict']} "
            f"DS5_PERF_STRICT={env['DS5_PERF_STRICT']!r}")
        lines.append(
            f"[worst_case] cpu={env['cpu_model']} "
            f"cpus={env['cpu_count']} load={env['load_average']} "
            f"python={env['python']} numpy={env['numpy']} "
            f"scipy={env['scipy']}")
        for name in ('default_off', 'opt_in'):
            item = wc[name]
            st = wc['status'][name]
            lines.append(
                f"  [{name}] p50={item['p50_ms']}ms "
                f"p95={item['p95_ms']}ms p99={item['p99_ms']}ms "
                f"max={item['max_ms']}ms rss={item['rss_kb']}KB "
                f"drops={item['drops']} "
                f"write_ms p50/p95/p99="
                f"{item['write_ms']['p50']}/{item['write_ms']['p95']}/"
                f"{item['write_ms']['p99']} "
                f"cue_drain_ms p50/p95/p99="
                f"{item['cue_drain_ms']['p50']}/"
                f"{item['cue_drain_ms']['p95']}/"
                f"{item['cue_drain_ms']['p99']} "
                f"p95_ok={st['p95_ok']} p99_ok={st['p99_ok']} "
                f"ok={st['ok']}")
        opt = wc['opt_in']['active']
        lines.append(
            f"  [opt_in active] voices={opt['event_voices']} "
            f"layers={opt['event_layers']} "
            f"waveform_voices={opt['waveform_voices']} "
            f"tails={opt['waveform_tails']} "
            f"comp={opt['compensation']} "
            f"ring={opt['delay_ring']} "
            f"cue={opt['speaker_cue']} "
            f"bus={opt['haptic_bus']}")
        lines.append(
            f"  [worst_case status] ok={wc['status']['ok']} "
            f"degraded={wc['status']['degraded']} "
            f"thresholds={wc['thresholds']} "
            f"note={wc['status']['note']}")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Offline baseline measurements for DS5Hub Linux foundation work')
    parser.add_argument('--section', choices=('all', 'dsp', 'mixer',
                                              'downsample',
                                              'downsample-quality', 'stream',
                                              'latency', 'timeline',
                                              'waveform', 'speaker',
                                              'worst_case'),
                        default='all')
    parser.add_argument('--json', metavar='PATH', default=None,
                        help='write full JSON result to PATH')
    args = parser.parse_args(argv)
    data = collect(args.section)
    print(_format_text(data))
    if args.json:
        out = Path(args.json)
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        out.write_text(json.dumps(data, ensure_ascii=False, indent=2,
                                  allow_nan=False) + '\n',
                       encoding='utf-8')
        print(f'wrote {out}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
