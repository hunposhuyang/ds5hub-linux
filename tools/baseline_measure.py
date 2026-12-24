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
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Offline baseline measurements for DS5Hub Linux foundation work')
    parser.add_argument('--section', choices=('all', 'dsp', 'mixer',
                                              'downsample',
                                              'downsample-quality', 'stream',
                                              'latency', 'timeline'),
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
