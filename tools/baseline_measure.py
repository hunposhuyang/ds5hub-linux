#!/usr/bin/env python3
"""Offline baseline measurements for the official-foundation roadmap.

Deterministic host-side measurements (no controller/audio server required):

* dsp:        HapticEngine per-block processing time and output band energy
* mixer:      event -> HapticMixer response and processing statistics
* downsample: current 48k -> 3k S8 Bluetooth haptics frequency response / THD
* latency:    documented buffer/queue model (not an end-to-end hardware test)

Run with the project venv (requires numpy/scipy), for example:

    ./.venv/bin/python3 tools/baseline_measure.py --json build/baseline.json
"""
from __future__ import annotations

import argparse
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

from ds5 import __version__, hidproto  # noqa: E402
from ds5.btcodec import (  # noqa: E402
    HAPTIC_BLOCK_SAMPLES_45K,
    HAPTIC_OUTPUT_FRAMES,
    HAPTIC_PAYLOAD_BYTES,
    HAPTIC_RATE,
    INPUT_RATE,
    HapticDownsampler,
)
from ds5.dsp import HOP, RATE, HapticEngine  # noqa: E402
from ds5.event_proto import Event  # noqa: E402
from ds5.event_server import EventInbox  # noqa: E402
from ds5.haptic_mixer import HapticMixer  # noqa: E402
from ds5.haptic_profiles import resolve_profile  # noqa: E402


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


def measure_latency_model():
    """Document current buffer/queue constants; NOT an end-to-end measurement."""
    hop_ms = HOP / RATE * 1000.0
    stream_period_ms = 480 / 45000.0 * 1000.0
    pw_latency_ms = 20.0
    pw_process_ms = 10.0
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
            'iso_out_queue_max': 4,
            'max_pending_packets': 3,
        },
        'event_time_quantization_ms': round(hop_ms, 3),
        'system_capture_latency_ms_default': 20.0,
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
    if section in ('all', 'latency'):
        result['latency'] = measure_latency_model()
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
    if 'latency' in data:
        lat = data['latency']
        lines.append(f"[latency] {lat['note']}")
        lines.append(f"  components: {lat['components']}")
        lines.append(f"  static_sum_ms_approx={lat['static_sum_ms_approx']}")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Offline baseline measurements for DS5Hub Linux foundation work')
    parser.add_argument('--section', choices=('all', 'dsp', 'mixer',
                                              'downsample', 'latency'),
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
