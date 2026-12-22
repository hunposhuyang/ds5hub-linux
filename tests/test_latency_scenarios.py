"""Latency and realistic audio-scenario tests (no real hardware required).

Covers:
  * ds5.dsp.HapticEngine scenario robustness, block-size boundaries, realtime
    per-hop latency, first-response latency, and silent idle behaviour.
  * Bluetooth codec chain (SpeakerReservoir / HapticDownsampler) feed latency,
    fixed packet cadence/flush semantics, and BridgeBackend.on_iso_out
    throughput + bounded downstream queue/drop behaviour.
  * End-to-end host-view simulation: simulated MonitorTap 480-sample ticks ->
    Engine -> HapticEngine -> simulated PwOut writer thread with virtual
    timestamps (no real sleeps).
  * USB/IP loopback ISO OUT pacing latency, rhythm, cancellation and slow
    client isolation using a fake DeviceBackend.
  * Optional real-hardware HID measurements guarded strictly by
    DS5_RUN_HARDWARE=1. Hardware is never probed by default; the class is
    skipped without the env var or without a physical DualSense. Default
    hardware access is read-only and nonblocking; output writes require an
    additional explicit DS5_HARDWARE_ACTUATE=1 opt-in and use zero-valid-bit
    reports only.
"""

from __future__ import annotations

import errno
import os
import queue
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import audio as audio_mod  # noqa: E402
from ds5 import btcodec as bc  # noqa: E402
from ds5 import hidproto  # noqa: E402
from ds5.bridge import BridgeBackend  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.device import HidDevice, enumerate_devices  # noqa: E402
from ds5.dsp import HOP, NFFT, RATE, HapticEngine  # noqa: E402
from ds5.engine import Engine  # noqa: E402
from ds5.usbip import protocol as proto  # noqa: E402
from ds5.usbip.server import DeviceBackend, UsbipServer  # noqa: E402

HOP_NS = HOP * 1_000_000_000 // RATE  # 10 ms expressed in ns
HOP_MS = HOP_NS / 1_000_000.0


# ---------------------------------------------------------------------------
# Measurement helpers
# ---------------------------------------------------------------------------


def _percentile_ms(samples_ns):
    """Return p50/p95/p99/max in milliseconds from nanosecond samples."""
    arr = np.asarray(samples_ns, dtype=np.float64)
    if arr.size == 0:
        raise ValueError("no timing samples")
    ms = arr / 1_000_000.0
    return {
        "count": int(ms.size),
        "p50_ms": float(np.percentile(ms, 50.0)),
        "p95_ms": float(np.percentile(ms, 95.0)),
        "p99_ms": float(np.percentile(ms, 99.0)),
        "max_ms": float(np.max(ms)),
        "mean_ms": float(np.mean(ms)),
        "total_ms": float(np.sum(ms)),
    }


# ---------------------------------------------------------------------------
# Synthetic audio scenario helpers
# ---------------------------------------------------------------------------


def _make_game_audio_frames(n, seed=4242):
    rng = np.random.default_rng(seed)
    t = np.arange(n, dtype=np.float64) / float(RATE)
    left = (0.10 * np.sin(2 * np.pi * 90 * t)
            + 0.08 * np.sin(2 * np.pi * 440 * t)
            + 0.05 * np.sin(2 * np.pi * 1320 * t)
            + 0.02 * rng.standard_normal(n))
    right = (0.10 * np.sin(2 * np.pi * 110 * t)
             + 0.08 * np.sin(2 * np.pi * 660 * t)
             + 0.05 * np.sin(2 * np.pi * 1760 * t)
             + 0.02 * rng.standard_normal(n))
    burst_n = int(0.025 * RATE)
    decay = np.exp(-np.arange(burst_n, dtype=np.float64)
                   / (0.005 * RATE))
    for start_sec in (0.12, 0.37, 0.62, 0.83):
        start = int(start_sec * RATE)
        if start + burst_n > n:
            continue
        hit = 0.55 * rng.standard_normal(burst_n) * decay
        left[start:start + burst_n] += hit
        right[start:start + burst_n] += 0.85 * hit
    return (np.clip(left, -1.0, 1.0).astype(np.float32),
            np.clip(right, -1.0, 1.0).astype(np.float32))


def _make_game_audio(seconds=1.0, seed=4242):
    n = int(round(float(seconds) * RATE))
    return _make_game_audio_frames(n, seed)


def _stereo_mix_frames(frames, seed=20261222):
    rng = np.random.default_rng(seed)
    t = np.arange(frames, dtype=np.float64) / float(RATE)
    left = (0.22 * np.sin(2 * np.pi * 440 * t)
            + 0.12 * np.sin(2 * np.pi * 1320 * t)
            + 0.08 * np.sin(2 * np.pi * 90 * t)
            + 0.03 * rng.standard_normal(frames))
    right = (0.22 * np.sin(2 * np.pi * 660 * t)
             + 0.12 * np.sin(2 * np.pi * 1760 * t)
             + 0.08 * np.sin(2 * np.pi * 110 * t)
             + 0.03 * rng.standard_normal(frames))
    return (np.clip(left, -1.0, 1.0).astype(np.float32),
            np.clip(right, -1.0, 1.0).astype(np.float32))


def _make_audio_scenarios(seconds=0.2):
    hops = max(1, int(round(float(seconds) * RATE / HOP)))
    n = hops * HOP
    rng = np.random.default_rng(20261222)
    t = np.arange(n, dtype=np.float64) / float(RATE)
    scenarios = {}

    scenarios["silence"] = (
        np.zeros(n, dtype=np.float32),
        np.zeros(n, dtype=np.float32),
    )

    amb_l = (2.0e-4 * rng.standard_normal(n)
             + 1.0e-4 * np.sin(2 * np.pi * 50 * t))
    amb_r = (2.0e-4 * rng.standard_normal(n)
             + 1.0e-4 * np.sin(2 * np.pi * 60 * t + 0.7))
    scenarios["low_ambient_noise"] = (
        amb_l.astype(np.float32),
        amb_r.astype(np.float32),
    )

    scenarios["single_tone"] = (
        (0.4 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32),
        (0.4 * np.sin(2 * np.pi * 1000 * t + 0.3)).astype(np.float32),
    )

    multi_l = (0.20 * np.sin(2 * np.pi * 440 * t)
               + 0.12 * np.sin(2 * np.pi * 1320 * t)
               + 0.08 * np.sin(2 * np.pi * 90 * t))
    multi_r = (0.20 * np.sin(2 * np.pi * 660 * t)
               + 0.12 * np.sin(2 * np.pi * 1760 * t)
               + 0.08 * np.sin(2 * np.pi * 110 * t))
    scenarios["multi_tone"] = (
        np.clip(multi_l, -1.0, 1.0).astype(np.float32),
        np.clip(multi_r, -1.0, 1.0).astype(np.float32),
    )

    scenarios["stereo_game_mix"] = _make_game_audio_frames(n, seed=101)

    transient_l = np.zeros(n, dtype=np.float64)
    transient_r = np.zeros(n, dtype=np.float64)
    burst_n = min(int(0.06 * RATE), n)
    offset = min(int(0.05 * RATE), max(0, n - burst_n))
    decay = np.exp(-np.arange(burst_n, dtype=np.float64)
                   / (0.006 * RATE))
    hit = 0.8 * rng.standard_normal(burst_n) * decay
    transient_l[offset:offset + burst_n] += hit
    transient_r[offset:offset + burst_n] += 0.8 * hit
    scenarios["gunshot_transient"] = (
        np.clip(transient_l, -1.0, 1.0).astype(np.float32),
        np.clip(transient_r, -1.0, 1.0).astype(np.float32),
    )

    exp_l = np.zeros(n, dtype=np.float64)
    exp_r = np.zeros(n, dtype=np.float64)
    pulse_n = min(int(0.12 * RATE), n)
    offset = min(int(0.04 * RATE), max(0, n - pulse_n))
    tt = np.arange(pulse_n, dtype=np.float64) / float(RATE)
    decay = np.exp(-tt / 0.03)
    boom = (0.8 * np.sin(2 * np.pi * 60 * tt)
            + 0.35 * np.sin(2 * np.pi * 180 * tt)
            + 0.5 * rng.standard_normal(pulse_n) * np.exp(-tt / 0.01))
    exp_l[offset:offset + pulse_n] += boom * decay
    exp_r[offset:offset + pulse_n] += 0.9 * boom * decay
    scenarios["explosion_low"] = (
        np.clip(exp_l, -1.0, 1.0).astype(np.float32),
        np.clip(exp_r, -1.0, 1.0).astype(np.float32),
    )

    envelope = 0.7 + 0.3 * np.sin(2 * np.pi * 0.5 * t)
    music_l = envelope * (
        0.18 * np.sin(2 * np.pi * 220 * t)
        + 0.12 * np.sin(2 * np.pi * 440 * t)
        + 0.08 * np.sin(2 * np.pi * 880 * t)
        + 0.05 * rng.standard_normal(n)
    )
    music_r = envelope * (
        0.18 * np.sin(2 * np.pi * 330 * t)
        + 0.12 * np.sin(2 * np.pi * 660 * t)
        + 0.08 * np.sin(2 * np.pi * 1320 * t)
        + 0.05 * rng.standard_normal(n)
    )
    scenarios["continuous_music_noise"] = (
        np.clip(music_l, -1.0, 1.0).astype(np.float32),
        np.clip(music_r, -1.0, 1.0).astype(np.float32),
    )

    square_l = np.where(np.sin(2 * np.pi * 500 * t) >= 0.0, 1.0, -1.0)
    square_r = np.clip(1.6 * np.sin(2 * np.pi * 700 * t + 0.4), -1.0, 1.0)
    scenarios["clipped_fullscale"] = (
        square_l.astype(np.float32),
        square_r.astype(np.float32),
    )

    bad_l, bad_r = _stereo_mix_frames(n, seed=909)
    bad_l = bad_l.copy()
    bad_r = bad_r.copy()
    bad_l[::97] = np.nan
    bad_r[::131] = np.inf
    if n > 17:
        bad_l[17] = -np.inf
    if n > 23:
        bad_r[23] = np.nan
    scenarios["nonfinite"] = (bad_l, bad_r)

    return scenarios


def _to_s16(values):
    arr = np.asarray(values, dtype=np.float32)
    scaled = np.rint(np.clip(arr, -1.0, 1.0) * 32767.0)
    return np.clip(scaled, -32768, 32767).astype(np.int16)


def _stereo_48k_frames(frames, seed=31415, amp=0.45):
    rng = np.random.default_rng(seed)
    t = np.arange(frames, dtype=np.float64) / float(bc.INPUT_RATE)
    left = amp * (0.6 * np.sin(2 * np.pi * 440 * t)
                  + 0.3 * np.sin(2 * np.pi * 1320 * t))
    right = amp * (0.6 * np.sin(2 * np.pi * 660 * t)
                   + 0.3 * np.sin(2 * np.pi * 1760 * t))
    left = left + 0.02 * rng.standard_normal(frames)
    right = right + 0.02 * rng.standard_normal(frames)
    return (np.clip(left, -1.0, 1.0).astype(np.float32),
            np.clip(right, -1.0, 1.0).astype(np.float32))


def _make_4ch_s16(frames, seed=5150, rate=RATE):
    rng = np.random.default_rng(seed)
    t = np.arange(frames, dtype=np.float64) / float(rate)
    left = (0.30 * np.sin(2 * np.pi * 440 * t)
            + 0.10 * np.sin(2 * np.pi * 1320 * t)
            + 0.02 * rng.standard_normal(frames))
    right = (0.30 * np.sin(2 * np.pi * 660 * t)
             + 0.10 * np.sin(2 * np.pi * 1760 * t)
             + 0.02 * rng.standard_normal(frames))
    hap_l = (0.30 * np.sin(2 * np.pi * 90 * t)
             + 0.08 * np.sin(2 * np.pi * 180 * t))
    hap_r = (0.30 * np.sin(2 * np.pi * 110 * t)
             + 0.08 * np.sin(2 * np.pi * 220 * t))
    stacked = np.stack((left, right, hap_l, hap_r), axis=1).astype(np.float32)
    return audio_mod.float32_to_s16(stacked, channels=4)


# ---------------------------------------------------------------------------
# DSP scenario / latency / idle tests
# ---------------------------------------------------------------------------


class AudioScenarioDspTests(unittest.TestCase):
    def test_scenario_generator_covers_realistic_inputs(self):
        scenarios = _make_audio_scenarios(0.2)
        expected = {
            "silence",
            "low_ambient_noise",
            "single_tone",
            "multi_tone",
            "stereo_game_mix",
            "gunshot_transient",
            "explosion_low",
            "continuous_music_noise",
            "clipped_fullscale",
            "nonfinite",
        }
        self.assertEqual(set(scenarios), expected)
        expected_frames = 20 * HOP
        for name in expected - {"nonfinite"}:
            left, right = scenarios[name]
            self.assertEqual(left.shape, (expected_frames,), msg=name)
            self.assertEqual(right.shape, (expected_frames,), msg=name)
            self.assertEqual(left.dtype, np.float32, msg=name)
            self.assertEqual(right.dtype, np.float32, msg=name)
            self.assertTrue(np.isfinite(left).all(), msg=name)
            self.assertTrue(np.isfinite(right).all(), msg=name)
            self.assertGreaterEqual(float(np.min(left)), -1.0, msg=name)
            self.assertLessEqual(float(np.max(left)), 1.0, msg=name)
            self.assertGreaterEqual(float(np.min(right)), -1.0, msg=name)
            self.assertLessEqual(float(np.max(right)), 1.0, msg=name)
            if name != "silence":
                energy = (float(np.max(np.abs(left)))
                          + float(np.max(np.abs(right))))
                self.assertGreater(energy, 0.0, msg=name)

        for channel in scenarios["silence"]:
            self.assertEqual(float(np.max(np.abs(channel))), 0.0)

        for channel in scenarios["low_ambient_noise"]:
            self.assertLess(float(np.max(np.abs(channel))), 0.01)

        self.assertGreaterEqual(
            float(np.max(np.abs(scenarios["single_tone"][0]))), 0.3)
        self.assertGreater(
            float(np.max(np.abs(scenarios["stereo_game_mix"][0]
                                 - scenarios["stereo_game_mix"][1]))),
            1e-3)
        self.assertGreaterEqual(
            float(np.max(np.abs(scenarios["clipped_fullscale"][0]))), 0.99)
        self.assertGreater(
            float(np.max(np.abs(scenarios["gunshot_transient"][0]))), 0.2)
        self.assertGreater(
            float(np.max(np.abs(scenarios["explosion_low"][0]))), 0.2)

        bad_l, bad_r = scenarios["nonfinite"]
        self.assertTrue(np.isnan(bad_l).any())
        self.assertTrue(np.isposinf(bad_r).any())
        self.assertTrue(np.isneginf(bad_l).any())

    def test_all_scenarios_are_finite_bounded_and_nonfinite_recovers(self):
        scenarios = _make_audio_scenarios(0.2)
        strong = {
            "single_tone",
            "multi_tone",
            "stereo_game_mix",
            "gunshot_transient",
            "explosion_low",
            "continuous_music_noise",
            "clipped_fullscale",
        }
        for name, (left, right) in scenarios.items():
            engine = HapticEngine()
            peak = 0.0
            for start in range(0, len(left), HOP):
                wl, wr = engine.process(left[start:start + HOP],
                                        right[start:start + HOP])
                self.assertEqual(wl.shape, (HOP,), msg=name)
                self.assertEqual(wr.shape, (HOP,), msg=name)
                self.assertEqual(wl.dtype, np.float32, msg=name)
                self.assertEqual(wr.dtype, np.float32, msg=name)
                self.assertTrue(np.isfinite(wl).all(), msg=name)
                self.assertTrue(np.isfinite(wr).all(), msg=name)
                self.assertLessEqual(float(np.max(np.abs(wl))),
                                     1.0 + 1e-6, msg=name)
                self.assertLessEqual(float(np.max(np.abs(wr))),
                                     1.0 + 1e-6, msg=name)
                peak = max(peak, float(np.max(np.abs(wl))),
                           float(np.max(np.abs(wr))))
            if name == "silence":
                self.assertEqual(peak, 0.0)
            if name in strong:
                self.assertGreater(peak, 0.01, msg=name)
            if name == "nonfinite":
                good_l, good_r = _make_game_audio(0.4, seed=777)
                recovered_peak = 0.0
                for start in range(0, len(good_l) - HOP + 1, HOP):
                    wl, wr = engine.process(good_l[start:start + HOP],
                                            good_r[start:start + HOP])
                    self.assertTrue(np.isfinite(wl).all())
                    self.assertTrue(np.isfinite(wr).all())
                    recovered_peak = max(
                        recovered_peak,
                        float(np.max(np.abs(wl))),
                        float(np.max(np.abs(wr))))
                self.assertGreater(recovered_peak, 0.01)

    def test_all_block_sizes_and_hop_boundaries(self):
        sizes = (1, 16, 48, 240, 479, 480, 481, 960, 1024)
        total_calls = 0
        for size in sizes:
            engine = HapticEngine()
            total = max(HOP + 1, size)
            left, right = _stereo_mix_frames(total, seed=1000 + size)
            position = 0
            calls = 0
            while position < total:
                end = min(position + size, total)
                wl, wr = engine.process(left[position:end],
                                        right[position:end])
                calls += 1
                self.assertEqual(wl.shape, (HOP,), msg=f"size={size}")
                self.assertEqual(wr.shape, (HOP,), msg=f"size={size}")
                self.assertEqual(wl.dtype, np.float32, msg=f"size={size}")
                self.assertEqual(wr.dtype, np.float32, msg=f"size={size}")
                self.assertTrue(np.isfinite(wl).all(), msg=f"size={size}")
                self.assertTrue(np.isfinite(wr).all(), msg=f"size={size}")
                self.assertLessEqual(float(np.max(np.abs(wl))),
                                     1.0 + 1e-6, msg=f"size={size}")
                self.assertLessEqual(float(np.max(np.abs(wr))),
                                     1.0 + 1e-6, msg=f"size={size}")
                position = end
            self.assertEqual(calls, (total + size - 1) // size)
            total_calls += calls
        print(f"\n[DSP block coverage] sizes={sizes} calls={total_calls}")

    def test_one_second_game_audio_latency_budget_p50_p95_p99(self):
        left, right = _make_game_audio(1.0, seed=4242)
        engine = HapticEngine()
        timings_ns = []
        outputs_l = []
        outputs_r = []
        start_total = time.perf_counter_ns()
        for start in range(0, len(left) - HOP + 1, HOP):
            t0 = time.perf_counter_ns()
            wl, wr = engine.process(left[start:start + HOP],
                                    right[start:start + HOP])
            timings_ns.append(time.perf_counter_ns() - t0)
            outputs_l.append(wl)
            outputs_r.append(wr)
        total_ns = time.perf_counter_ns() - start_total
        stats = _percentile_ms(timings_ns)
        cumulative_s = total_ns / 1_000_000_000.0
        report = {
            "audio_seconds": 1.0,
            "blocks": len(timings_ns),
            "hop_ms": HOP_MS,
            "per_block_ms": stats,
            "cumulative_ms": total_ns / 1_000_000.0,
            "realtime_factor": cumulative_s / 1.0,
        }
        print(f"\n[DSP per-hop latency] {report}")

        self.assertEqual(len(timings_ns), int(1.0 * RATE) // HOP)
        all_l = np.concatenate(outputs_l)
        all_r = np.concatenate(outputs_r)
        self.assertEqual(all_l.shape, (int(1.0 * RATE),))
        self.assertEqual(all_r.shape, (int(1.0 * RATE),))
        self.assertEqual(all_l.dtype, np.float32)
        self.assertEqual(all_r.dtype, np.float32)
        self.assertTrue(np.isfinite(all_l).all())
        self.assertTrue(np.isfinite(all_r).all())
        self.assertLessEqual(float(np.max(np.abs(all_l))), 1.0 + 1e-6)
        self.assertLessEqual(float(np.max(np.abs(all_r))), 1.0 + 1e-6)
        self.assertGreater(float(np.max(np.abs(all_l))), 0.01)
        self.assertGreater(float(np.max(np.abs(all_r))), 0.01)

        # Wide thresholds: normal p95 is well under the 10 ms hop budget;
        # p99/max allow scheduler/GC jitter on a shared machine.
        self.assertLess(stats["p50_ms"], 5.0)
        self.assertLess(stats["p95_ms"], 10.0)
        self.assertLess(stats["p99_ms"], 25.0)
        self.assertLess(stats["max_ms"], 75.0)
        self.assertLess(cumulative_s, 1.5)

    def test_first_response_hop_for_high_and_low_pulses(self):
        t = np.arange(HOP, dtype=np.float64) / float(RATE)
        pulses = {
            "2000hz_burst": (0.9 * np.sin(2 * np.pi * 2000 * t)
                             ).astype(np.float32),
            "low_100hz_pulse": (0.9 * np.sin(2 * np.pi * 100 * t)
                                ).astype(np.float32),
        }
        report = {}
        for name, pulse in pulses.items():
            engine = HapticEngine()
            zero = np.zeros(HOP, dtype=np.float32)
            first_hop = None
            first_peak = 0.0
            for hop_index in range(30):
                if hop_index == 0:
                    wl, wr = engine.process(pulse, 0.85 * pulse)
                else:
                    wl, wr = engine.process(zero, zero)
                self.assertTrue(np.isfinite(wl).all())
                self.assertTrue(np.isfinite(wr).all())
                value = max(float(np.max(np.abs(wl))),
                            float(np.max(np.abs(wr))))
                if first_hop is None and value > 1e-6:
                    first_hop = hop_index
                    first_peak = value
            self.assertIsNotNone(first_hop, msg=name)
            self.assertGreaterEqual(first_hop, 1, msg=name)
            self.assertLessEqual(first_hop, 10, msg=name)
            self.assertGreater(first_peak, 1e-3, msg=name)
            report[name] = {
                "first_nonzero_hop": first_hop,
                "block_latency_ms": first_hop * HOP_MS,
                "peak": first_peak,
            }
        print(f"\n[DSP first-response] {report}")
        for row in report.values():
            self.assertLessEqual(row["block_latency_ms"], 100.0)

    def test_silence_idle_reuses_shared_zero_block_without_allocation(self):
        zero = np.zeros(HOP, dtype=np.float32)
        engine = HapticEngine()

        wl0, wr0 = engine.process(zero, zero)
        self.assertTrue(engine._idle)
        self.assertIs(wl0, engine._z_hop)
        self.assertIs(wr0, engine._z_hop)
        self.assertFalse(engine._z_hop.flags.writeable)

        active_l, active_r = _make_game_audio(0.1, seed=314)
        for start in range(0, 5 * HOP, HOP):
            engine.process(active_l[start:start + HOP],
                           active_r[start:start + HOP])
        self.assertFalse(engine._idle)

        idle_wl = idle_wr = None
        for _ in range(300):
            wl, wr = engine.process(zero, zero)
            self.assertEqual(wl.shape, (HOP,))
            self.assertEqual(wr.shape, (HOP,))
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
            self.assertLessEqual(float(np.max(np.abs(wl))), 1.0 + 1e-6)
            self.assertLessEqual(float(np.max(np.abs(wr))), 1.0 + 1e-6)
            if engine._idle:
                idle_wl, idle_wr = wl, wr
                break
        self.assertTrue(engine._idle, "engine did not become idle")
        self.assertIsNotNone(idle_wl)
        self.assertIs(idle_wl, engine._z_hop)
        self.assertIs(idle_wr, engine._z_hop)
        self.assertEqual(float(np.max(np.abs(idle_wl))), 0.0)

        for _ in range(5):
            wl, wr = engine.process(zero, zero)
            self.assertIs(wl, engine._z_hop)
            self.assertIs(wr, engine._z_hop)

        self.assertIsNotNone(engine.gl.H)
        self.assertIsNotNone(engine.gr.H)
        self.assertEqual(engine.gl.H.shape, (NFFT // 2 + 1,))
        self.assertEqual(engine.gr.H.shape, (NFFT // 2 + 1,))
        self.assertTrue(np.isfinite(engine.gl.H).all())
        self.assertTrue(np.isfinite(engine.gr.H).all())
        self.assertTrue(np.isfinite(engine.phase).all())
        self.assertTrue(np.isfinite(engine.agc.gain_db))
        self.assertLessEqual(float(np.max(np.abs(engine.prev_amp_l))), 1e-6)
        self.assertLessEqual(float(np.max(np.abs(engine.prev_amp_r))), 1e-6)


# ---------------------------------------------------------------------------
# Bluetooth codec chain tests
# ---------------------------------------------------------------------------


class _FakeBt:
    """Minimal fake Bluetooth hidraw transport for BridgeBackend."""

    def __init__(self):
        self.writes = []
        self.reads = []
        self.lock = threading.Lock()
        self.uniq = "11:22:33:44:55:66"
        self.features = {}

    def write_report(self, data):
        with self.lock:
            self.writes.append(bytes(data))
        return len(data)

    def read_report(self, size=78, timeout_ms=50):
        with self.lock:
            if self.reads:
                return self.reads.pop(0)
        return None

    def get_feature(self, report_id, size=64):
        raise OSError("no feature report in fake transport")

    def close(self):
        return None


class BluetoothCodecLatencyTests(unittest.TestCase):
    def _new_speaker_reservoir(self):
        try:
            return bc.SpeakerReservoir()
        except RuntimeError as exc:
            self.skipTest(f"libopus unavailable: {exc}")

    def _new_bridge_backend(self):
        try:
            return BridgeBackend(_FakeBt())
        except RuntimeError as exc:
            self.skipTest(f"libopus unavailable for BridgeBackend: {exc}")

    def test_speaker_reservoir_cadence_fixed_200_bytes_and_flush(self):
        reservoir = self._new_speaker_reservoir()
        try:
            frames = 48 * 500  # 0.5 s at 48 kHz
            left, right = _stereo_48k_frames(frames, seed=7)
            packets = []
            first_chunk = None
            for chunk_index in range(frames // 48):
                start = chunk_index * 48
                out = reservoir.feed(left[start:start + 48],
                                     right[start:start + 48])
                if out and first_chunk is None:
                    first_chunk = chunk_index + 1
                for packet in out:
                    self.assertEqual(len(packet), 200)
                    self.assertEqual(len(packet), bc.OPUS_PAYLOAD_BYTES)
                packets.extend(out)

            self.assertEqual(first_chunk, 11)
            expected = (frames * 15 // 16) // bc.OPUS_FRAME_SAMPLES
            self.assertEqual(expected, 46)
            self.assertEqual(len(packets), expected)

            flushed = reservoir.flush()
            self.assertEqual(len(flushed), 1)
            self.assertEqual(len(flushed[0]), 200)
            flushed_two = reservoir.flush(2)
            self.assertEqual(len(flushed_two), 2)
            self.assertTrue(all(len(p) == 200 for p in flushed_two))
            self.assertEqual(reservoir.flush(0), [])

            # Flush dropped the partial ring and reset the resampler: ten
            # 48-frame chunks cannot produce a packet, the 11th does.
            for chunk_index in range(10):
                start = chunk_index * 48
                self.assertEqual(
                    reservoir.feed(left[start:start + 48],
                                   right[start:start + 48]),
                    [])
            out = reservoir.feed(left[:48], right[:48])
            self.assertEqual(len(out), 1)
            self.assertEqual(len(out[0]), 200)
        finally:
            reservoir.close()

    def test_speaker_reservoir_chunk_latency_by_frame_size(self):
        frames = 24000  # 0.5 s at 48 kHz
        left, right = _stereo_48k_frames(frames, seed=11)
        report = {}
        for chunk_size in (48, 100, 480):
            self.assertEqual(frames % chunk_size, 0)
            reservoir = self._new_speaker_reservoir()
            try:
                timings_ns = []
                packets = []
                for start in range(0, frames, chunk_size):
                    t0 = time.perf_counter_ns()
                    out = reservoir.feed(left[start:start + chunk_size],
                                         right[start:start + chunk_size])
                    timings_ns.append(time.perf_counter_ns() - t0)
                    packets.extend(out)
            finally:
                reservoir.close()
            stats = _percentile_ms(timings_ns)
            self.assertEqual(len(timings_ns), frames // chunk_size)
            self.assertEqual(
                len(packets), (frames * 15 // 16) // bc.OPUS_FRAME_SAMPLES)
            self.assertTrue(all(len(p) == 200 for p in packets))
            self.assertLess(stats["p95_ms"], 10.0,
                            msg=f"chunk={chunk_size}")
            self.assertLess(stats["p99_ms"], 25.0,
                            msg=f"chunk={chunk_size}")
            self.assertLess(stats["max_ms"], 75.0,
                            msg=f"chunk={chunk_size}")
            report[chunk_size] = {"per_chunk_ms": stats,
                                  "packets": len(packets)}
        print(f"\n[SpeakerReservoir latency] {report}")

    def test_haptic_downsampler_cadence_fixed_64_bytes_and_flush(self):
        frames = 48 * 500
        left_f, right_f = _stereo_48k_frames(frames, seed=13)
        left = _to_s16(left_f)
        right = _to_s16(right_f)
        downsampler = bc.HapticDownsampler()
        payloads = []
        first_chunk = None
        for chunk_index in range(frames // 48):
            start = chunk_index * 48
            out = downsampler.feed(left[start:start + 48],
                                   right[start:start + 48])
            if out and first_chunk is None:
                first_chunk = chunk_index + 1
            for payload in out:
                self.assertEqual(len(payload), 64)
                self.assertEqual(len(payload), bc.HAPTIC_PAYLOAD_BYTES)
            payloads.extend(out)

        self.assertEqual(first_chunk, 11)
        expected = (frames * 15 // 16) // bc.HAPTIC_BLOCK_SAMPLES_45K
        self.assertEqual(expected, 46)
        self.assertEqual(len(payloads), expected)
        self.assertTrue(any(any(byte != 0 for byte in payload)
                            for payload in payloads))

        flushed = downsampler.flush()
        self.assertEqual(len(flushed), 1)
        self.assertEqual(len(flushed[0]), 64)
        self.assertEqual(downsampler.flush(), [])

        for chunk_index in range(10):
            start = chunk_index * 48
            self.assertEqual(
                downsampler.feed(left[start:start + 48],
                                 right[start:start + 48]),
                [])
        out = downsampler.feed(left[:48], right[:48])
        self.assertEqual(len(out), 1)
        self.assertEqual(len(out[0]), 64)

    def test_haptic_downsampler_chunk_latency_by_frame_size(self):
        frames = 24000
        left_f, right_f = _stereo_48k_frames(frames, seed=17)
        left = _to_s16(left_f)
        right = _to_s16(right_f)
        report = {}
        for chunk_size in (48, 100, 480):
            self.assertEqual(frames % chunk_size, 0)
            downsampler = bc.HapticDownsampler()
            timings_ns = []
            payload_count = 0
            for start in range(0, frames, chunk_size):
                t0 = time.perf_counter_ns()
                out = downsampler.feed(left[start:start + chunk_size],
                                       right[start:start + chunk_size])
                timings_ns.append(time.perf_counter_ns() - t0)
                payload_count += len(out)
                self.assertTrue(all(len(p) == 64 for p in out))
            stats = _percentile_ms(timings_ns)
            self.assertEqual(len(timings_ns), frames // chunk_size)
            self.assertEqual(
                payload_count,
                (frames * 15 // 16) // bc.HAPTIC_BLOCK_SAMPLES_45K)
            self.assertLess(stats["p95_ms"], 5.0,
                            msg=f"chunk={chunk_size}")
            self.assertLess(stats["p99_ms"], 10.0,
                            msg=f"chunk={chunk_size}")
            self.assertLess(stats["max_ms"], 30.0,
                            msg=f"chunk={chunk_size}")
            report[chunk_size] = {"per_chunk_ms": stats,
                                  "payloads": payload_count}
        print(f"\n[HapticDownsampler latency] {report}")

    def test_bridge_on_iso_out_real_4ch_s16_latency_and_throughput(self):
        cases = (
            (48, 24000),
            (100, 24000),
            (480, 24000),
            (512, 24064),
        )
        report = {}
        for chunk_size, total_frames in cases:
            self.assertEqual(total_frames % chunk_size, 0)
            frames = _make_4ch_s16(total_frames, seed=100 + chunk_size)
            self.assertEqual(frames.shape, (total_frames, 4))
            self.assertEqual(frames.dtype, np.int16)
            raw = frames.tobytes()
            backend = self._new_bridge_backend()
            try:
                timings_ns = []
                for start in range(0, total_frames, chunk_size):
                    chunk = raw[start * 8:(start + chunk_size) * 8]
                    t0 = time.perf_counter_ns()
                    backend.on_iso_out(chunk)
                    timings_ns.append(time.perf_counter_ns() - t0)
                stats = _percentile_ms(timings_ns)
                expected_packets = (
                    (total_frames * 15 // 16) // bc.OPUS_FRAME_SAMPLES)
                self.assertGreater(expected_packets, 0)
                for queue_name, drops_attr, packet_bytes in (
                    ("opus_pending", "opus_drops", 200),
                    ("haptic_pending", "haptic_drops", 64),
                ):
                    pending = getattr(backend, queue_name)
                    drops = getattr(backend, drops_attr)
                    self.assertLessEqual(
                        len(pending), backend.MAX_PENDING_PACKETS,
                        msg=f"{queue_name} chunk={chunk_size}")
                    self.assertEqual(
                        len(pending),
                        min(expected_packets, backend.MAX_PENDING_PACKETS),
                        msg=f"{queue_name} chunk={chunk_size}")
                    self.assertEqual(
                        drops + len(pending), expected_packets,
                        msg=f"{queue_name} chunk={chunk_size}")
                    self.assertTrue(
                        all(len(packet) == packet_bytes for packet in pending))
                audio_seconds = total_frames / float(RATE)
                total_seconds = sum(timings_ns) / 1_000_000_000.0
                throughput = (audio_seconds / total_seconds
                              if total_seconds > 0 else float("inf"))
                self.assertGreater(throughput, 0.5,
                                   msg=f"chunk={chunk_size}")
                self.assertLess(stats["p95_ms"], 10.0,
                                msg=f"chunk={chunk_size}")
                self.assertLess(stats["p99_ms"], 25.0,
                                msg=f"chunk={chunk_size}")
                self.assertLess(stats["max_ms"], 75.0,
                                msg=f"chunk={chunk_size}")
                report[chunk_size] = {
                    "audio_seconds": audio_seconds,
                    "throughput_x_realtime": throughput,
                    "per_chunk_ms": stats,
                    "packets_generated": expected_packets,
                    "opus_pending": len(backend.opus_pending),
                    "haptic_pending": len(backend.haptic_pending),
                    "opus_drops": backend.opus_drops,
                    "haptic_drops": backend.haptic_drops,
                }
            finally:
                backend.stop_all()
        print(f"\n[BridgeBackend on_iso_out 4ch S16] {report}")

    def test_bridge_pending_threshold_and_oldest_drop_counting(self):
        backend = self._new_bridge_backend()
        try:
            values = [0, 1000, 2000, 3000, 4000, 5000]
            for index, value in enumerate(values):
                frames = np.zeros((512, 4), dtype=np.int16)
                frames[:, 0] = value
                frames[:, 1] = value
                frames[:, 2] = value
                frames[:, 3] = value
                backend.on_iso_out(frames.tobytes())
                count = index + 1
                limit = backend.MAX_PENDING_PACKETS
                expected_len = min(count, limit)
                expected_drops = max(0, count - limit)
                self.assertEqual(len(backend.opus_pending), expected_len)
                self.assertEqual(len(backend.haptic_pending), expected_len)
                self.assertEqual(backend.opus_drops, expected_drops)
                self.assertEqual(backend.haptic_drops, expected_drops)
                self.assertTrue(all(len(p) == 200
                                    for p in backend.opus_pending))
                self.assertTrue(all(len(p) == 64
                                    for p in backend.haptic_pending))
                expected_s8 = [v // 256 for v in
                               values[max(0, count - limit):count]]
                actual_s8 = [
                    int(np.frombuffer(p, dtype=np.int8)[0])
                    for p in backend.haptic_pending
                ]
                self.assertEqual(actual_s8, expected_s8,
                                 msg=f"count={count}")
        finally:
            backend.stop_all()

    def test_bridge_downstream_drops_oldest_for_both_queues(self):
        backend = self._new_bridge_backend()

        class TaggedReservoir:
            def feed(self, left, right):
                return [bytes([0x40, index]) + bytes(198)
                        for index in range(5)]

        class TaggedDownsampler:
            def feed(self, left, right):
                return [bytes([0x80, index]) + bytes(62)
                        for index in range(5)]

        original_reservoir = backend.reservoir
        original_downsampler = backend.downsampler
        for original in (original_reservoir, original_downsampler):
            close_fn = getattr(original, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        backend.reservoir = TaggedReservoir()
        backend.downsampler = TaggedDownsampler()
        try:
            frames = _make_4ch_s16(48, seed=55)
            backend.on_iso_out(frames.tobytes())
            limit = backend.MAX_PENDING_PACKETS
            self.assertGreaterEqual(limit, 1)
            self.assertEqual(len(backend.opus_pending), limit)
            self.assertEqual(len(backend.haptic_pending), limit)
            self.assertEqual(backend.opus_drops, 5 - limit)
            self.assertEqual(backend.haptic_drops, 5 - limit)
            self.assertEqual(
                list(backend.opus_pending),
                [bytes([0x40, index]) + bytes(198)
                 for index in range(5 - limit, 5)])
            self.assertEqual(
                list(backend.haptic_pending),
                [bytes([0x80, index]) + bytes(62)
                 for index in range(5 - limit, 5)])
        finally:
            backend.reservoir = original_reservoir
            backend.downsampler = original_downsampler
            backend.stop_all()

    def test_bridge_iso_out_submit_queue_is_bounded(self):
        backend = self._new_bridge_backend()
        try:
            limit = backend.ISO_OUT_QUEUE_MAX
            frames = [bytes([index]) * 16 for index in range(limit + 3)]
            for frame in frames:
                backend.submit_iso_out(frame)
            self.assertEqual(len(backend.iso_out_queue), limit)
            self.assertEqual(backend.iso_out_drops, 3)
            self.assertEqual(list(backend.iso_out_queue), frames[-limit:])
        finally:
            backend.stop_all()


# ---------------------------------------------------------------------------
# End-to-end host-view latency simulation
# ---------------------------------------------------------------------------


class _SimPwOut:
    """PwOut-like 4-channel sink writing blocks on a dedicated thread."""

    def __init__(self):
        self._input_queue = queue.Queue()
        self._blocks = []
        self._errors = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._writer_loop, name="test-sim-pwout", daemon=True)
        self._thread.start()

    def _writer_loop(self):
        while True:
            frames = self._input_queue.get()
            if frames is None:
                return
            try:
                arr = np.asarray(frames, dtype=np.float32)
                if arr.ndim != 2 or arr.shape[1] != 4:
                    raise ValueError(
                        f"expected shape (n, 4), got {arr.shape}")
                if not np.all(np.isfinite(arr)):
                    raise ValueError("non-finite output frames")
                pcm = audio_mod.float32_to_s16(arr, channels=4)
                if pcm.shape != arr.shape:
                    raise ValueError("4-channel S16 conversion shape mismatch")
                with self._lock:
                    self._blocks.append(np.array(arr, copy=True))
            except Exception as exc:  # recorded and asserted in the test
                with self._lock:
                    self._errors.append(exc)

    def write_floats(self, frames):
        self._input_queue.put(np.array(frames, dtype=np.float32, copy=True))

    def close(self):
        self._input_queue.put(None)
        self._thread.join(timeout=2.0)

    def snapshot(self):
        with self._lock:
            return list(self._blocks), list(self._errors)


def _simulated_monitor_blocks(left, right):
    """Yield (virtual_timestamp_ns, block) at MonitorTap/Engine 480 cadence."""
    frames = min(len(left), len(right))
    for hop_index in range(frames // HOP):
        start = hop_index * HOP
        block = np.empty((HOP, 2), dtype=np.float32)
        block[:, 0] = left[start:start + HOP]
        block[:, 1] = right[start:start + HOP]
        yield hop_index * HOP_NS, block


class EndToEndHostLatencyTests(unittest.TestCase):
    def test_monitor_engine_haptic_pwout_block_latency(self):
        pulse_kinds = ("2000hz_burst", "low_100hz_pulse") * 4
        trials = []
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(os.path.join(tmp, "config.json"))
            engine = Engine(config, manage_bridge=False)
            engine._haptic_mixer = None
            engine._sink_mute = False
            for trial_index, kind in enumerate(pulse_kinds):
                pulse_hop = 1 + (trial_index % 3)
                tail_hops = 12
                total_hops = pulse_hop + tail_hops
                left = np.zeros(total_hops * HOP, dtype=np.float32)
                right = np.zeros(total_hops * HOP, dtype=np.float32)
                t = np.arange(HOP, dtype=np.float64) / float(RATE)
                if kind == "2000hz_burst":
                    pulse = (0.9 * np.sin(2 * np.pi * 2000 * t)
                             ).astype(np.float32)
                else:
                    pulse = (0.9 * np.sin(2 * np.pi * 100 * t)
                             ).astype(np.float32)
                start = pulse_hop * HOP
                left[start:start + HOP] = pulse
                right[start:start + HOP] = 0.85 * pulse

                engine._engine = HapticEngine()
                sink = _SimPwOut()
                engine._out = sink
                try:
                    for _virtual_ts_ns, block in _simulated_monitor_blocks(
                            left, right):
                        engine._process_block(block)
                finally:
                    sink.close()
                    engine._out = None

                self.assertFalse(sink._thread.is_alive())
                blocks, errors = sink.snapshot()
                self.assertEqual(errors, [])
                self.assertEqual(len(blocks), total_hops)
                for block in blocks:
                    self.assertEqual(block.shape, (HOP, 4))
                    self.assertEqual(block.dtype, np.float32)
                    self.assertTrue(np.all(np.isfinite(block)))
                    self.assertEqual(
                        float(np.max(np.abs(block[:, :2]))), 0.0)
                    self.assertLessEqual(
                        float(np.max(np.abs(block[:, 2:4]))), 1.0 + 1e-6)
                for prior_hop in range(pulse_hop):
                    self.assertEqual(
                        float(np.max(np.abs(blocks[prior_hop][:, 2:4]))),
                        0.0)

                first_nonzero_hop = None
                peak = 0.0
                for hop_index in range(pulse_hop, total_hops):
                    value = float(np.max(np.abs(blocks[hop_index][:, 2:4])))
                    if value > 1e-6:
                        first_nonzero_hop = hop_index
                        peak = value
                        break
                self.assertIsNotNone(first_nonzero_hop,
                                     msg=f"no haptic output for {kind}")
                delay_blocks = first_nonzero_hop - pulse_hop
                # After a silent idle, HapticEngine may emit on the same hop
                # as the input pulse (delay 0). Cold-start first-response
                # latency is covered separately by
                # test_first_response_hop_for_high_and_low_pulses.
                self.assertGreaterEqual(delay_blocks, 0)
                input_time_ms = pulse_hop * HOP_MS
                output_time_ms = first_nonzero_hop * HOP_MS
                delay_ms = output_time_ms - input_time_ms
                trials.append({
                    "trial": trial_index,
                    "pulse_kind": kind,
                    "pulse_hop": pulse_hop,
                    "virtual_input_ms": input_time_ms,
                    "first_nonzero_hop": first_nonzero_hop,
                    "virtual_output_ms": output_time_ms,
                    "delay_blocks": delay_blocks,
                    "delay_ms": delay_ms,
                    "peak": peak,
                })

        delay_ns = [row["delay_ms"] * 1_000_000.0 for row in trials]
        latency_stats = _percentile_ms(delay_ns)
        block_delays = [row["delay_blocks"] for row in trials]
        report = {
            "hop_ms": HOP_MS,
            "trials": trials,
            "block_delays": block_delays,
            "delay_blocks_min": 0,
            "delay_blocks_note": (
                "after silent idle the first pulse hop may already emit "
                "(delay_blocks=0); max delay is still bounded"
            ),
            "end_to_end_latency_ms": latency_stats,
        }
        print(f"\n[End-to-end host-view latency] {report}")
        self.assertLess(latency_stats["p50_ms"], 50.0)
        self.assertLess(latency_stats["p95_ms"], 80.0)
        self.assertLess(latency_stats["max_ms"], 120.0)
        self.assertLessEqual(max(block_delays), 8)


# ---------------------------------------------------------------------------
# USB/IP loopback ISO OUT pacing latency tests
# ---------------------------------------------------------------------------


def _recv_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise AssertionError(
                f"socket closed after {len(data)}/{size} bytes")
        data += chunk
    return bytes(data)


def _recv_ret_submit(sock, request_direction):
    header = _recv_exact(sock, proto.HEADER_SIZE)
    fields = struct.unpack(">IIIIIiiiiiII", header)
    if fields[0] != proto.RET_SUBMIT:
        raise AssertionError(f"expected RET_SUBMIT, got {fields[0]}")
    status, actual_length = fields[5], fields[6]
    payload_length = 0
    if (request_direction == proto.USBIP_DIR_IN
            and status == 0 and actual_length > 0):
        payload_length = actual_length
    payload = (_recv_exact(sock, payload_length)
               if payload_length else b"")
    packets = fields[8]
    iso_count = 0 if proto.is_non_iso(packets) else packets
    iso_raw = (_recv_exact(sock, iso_count * proto.ISO_DESCRIPTOR_SIZE)
               if iso_count else b"")
    return proto.decode_ret_submit(
        header + payload + iso_raw, payload_length=payload_length)


def _iso_out_submit(seqnum, n_packets=1, start_frame=0, packet_len=384):
    """Encode a realistic 4ch S16 48 kHz ISO OUT URB (1 ms = 48 frames)."""
    payload = bytes((seqnum + index) & 0xFF
                    for index in range(n_packets * packet_len))
    iso_packets = [
        proto.IsoPacket(index * packet_len, packet_len)
        for index in range(n_packets)
    ]
    return proto.encode_cmd_submit(
        seqnum,
        proto.USBIP_DIR_OUT,
        1,
        b"\x00" * 8,
        payload,
        iso_packets,
        transfer_buffer_length=len(payload),
        start_frame=start_frame,
        number_of_packets=n_packets,
    )


class _IsoRecordingBackend(DeviceBackend):
    def __init__(self):
        self.iso_out = []
        self.lock = threading.Lock()

    def on_iso_out(self, frames):
        with self.lock:
            self.iso_out.append(bytes(frames))

    def snapshot(self):
        with self.lock:
            return list(self.iso_out)


class UsbipPacingLatencyTests(unittest.TestCase):
    def _open_import(self, sock):
        sock.sendall(proto.encode_op_req_import("1-1"))
        header = _recv_exact(sock, 8)
        version, code, status = proto.decode_op_header(header)
        self.assertEqual(version, proto.USBIP_VERSION)
        self.assertEqual(code, proto.OP_REP_IMPORT)
        self.assertEqual(status, 0)
        body = _recv_exact(sock, 312)
        status2, device = proto.decode_op_rep_import(header + body)
        self.assertEqual(status2, 0)
        self.assertIsNotNone(device)
        self.assertEqual(device.busid, "1-1")
        return device

    def test_loopback_iso_out_pacing_latency_p50_p95_p99(self):
        backend = _IsoRecordingBackend()
        server = UsbipServer(backend, host="127.0.0.1", port=0)
        sock = None
        try:
            server.start()
            self.assertGreater(server.port, 0)
            sock = socket.create_connection(
                ("127.0.0.1", server.port), timeout=5.0)
            sock.settimeout(5.0)
            self._open_import(sock)

            # 14 URBs x 8 packets keeps us below the server's 16-entry
            # per-endpoint pacing queue while providing an ~104 ms pacing
            # window, so CI scheduling jitter cannot masquerade as a burst.
            n_urbs = 14
            packets_per_urb = 8
            urb_bytes = packets_per_urb * 384
            send_ns = {}
            for index in range(n_urbs):
                seq = index + 1
                wire = _iso_out_submit(
                    seq,
                    n_packets=packets_per_urb,
                    start_frame=index * packets_per_urb,
                    packet_len=384,
                )
                send_ns[seq] = time.perf_counter_ns()
                sock.sendall(wire)

            recv_ns = {}
            arrival_ns = []
            for _ in range(n_urbs):
                ret = _recv_ret_submit(sock, proto.USBIP_DIR_OUT)
                now = time.perf_counter_ns()
                self.assertEqual(ret.status, 0)
                self.assertEqual(ret.actual_length, urb_bytes)
                self.assertEqual(len(ret.iso_packets), packets_per_urb)
                for packet in ret.iso_packets:
                    self.assertEqual(packet.status, 0)
                    self.assertEqual(packet.length, 384)
                    self.assertEqual(packet.actual_length, 384)
                recv_ns[ret.seqnum] = now
                arrival_ns.append(now)

            self.assertEqual(set(recv_ns), set(range(1, n_urbs + 1)))
            latency_ns = [
                max(0, recv_ns[seq] - send_ns[seq])
                for seq in range(1, n_urbs + 1)
            ]
            stats = _percentile_ms(latency_ns)
            ordered_arrivals = sorted(arrival_ns)
            intervals_ms = [
                (ordered_arrivals[index] - ordered_arrivals[index - 1])
                / 1_000_000.0
                for index in range(1, len(ordered_arrivals))
            ]
            span_ms = ((ordered_arrivals[-1] - ordered_arrivals[0])
                       / 1_000_000.0)
            expected_span_ms = float((n_urbs - 1) * packets_per_urb)
            median_interval_ms = (float(np.median(intervals_ms))
                                  if intervals_ms else 0.0)
            paced_interval_count = sum(
                1 for interval in intervals_ms
                if interval >= 0.5 * packets_per_urb
            )
            snap = backend.snapshot()
            self.assertEqual(len(snap), n_urbs)
            self.assertTrue(all(len(chunk) == urb_bytes for chunk in snap))
            report = {
                "n_urbs": n_urbs,
                "packets_per_urb": packets_per_urb,
                "ret_submit_latency_ms": stats,
                "arrival_span_ms": span_ms,
                "expected_pacing_span_ms": expected_span_ms,
                "median_interval_ms": median_interval_ms,
                "paced_interval_count": paced_interval_count,
                "intervals_ms": intervals_ms,
            }
            print(f"\n[USB/IP ISO pacing] {report}")

            # Relative bounds: track the expected ~104 ms pacing window plus a
            # generous CI jitter margin instead of fragile absolute cutoffs.
            ci_margin_ms = 200.0
            self.assertLess(stats["p50_ms"],
                            expected_span_ms + ci_margin_ms)
            self.assertLess(stats["p95_ms"],
                            expected_span_ms + ci_margin_ms)
            self.assertLess(stats["p99_ms"],
                            expected_span_ms + ci_margin_ms)
            self.assertLess(stats["max_ms"],
                            expected_span_ms + 1.5 * ci_margin_ms)
            # Fourteen 8-packet URBs must be spread roughly one 1 ms SOF per
            # packet (~104 ms total), not delivered as an immediate burst.
            self.assertGreaterEqual(span_ms, 0.5 * expected_span_ms)
            self.assertLessEqual(span_ms,
                                 expected_span_ms + 2.0 * ci_margin_ms)
            # Adjacent URB arrivals should track the ~8 ms packet cadence.
            # Require several paced gaps (tolerating scheduler catch-up
            # batches) and reject a uniformly too-slow median cadence.
            required_paced_intervals = max(1, len(intervals_ms) // 5)
            self.assertGreaterEqual(paced_interval_count,
                                    required_paced_intervals)
            self.assertLessEqual(median_interval_ms,
                                 2.0 * packets_per_urb)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            server.stop()

    def test_loopback_iso_cancel_does_not_stall_next_latency(self):
        backend = _IsoRecordingBackend()
        server = UsbipServer(backend, host="127.0.0.1", port=0)
        sock = None
        try:
            server.start()
            sock = socket.create_connection(
                ("127.0.0.1", server.port), timeout=5.0)
            sock.settimeout(5.0)
            self._open_import(sock)

            # A 128-packet URB schedules the next ISO reply ~128 ms out,
            # leaving ample room for CI scheduling jitter before unlink.
            cancel_window_packets = 128
            sock.sendall(_iso_out_submit(
                1, n_packets=cancel_window_packets, start_frame=0))
            ret1 = _recv_ret_submit(sock, proto.USBIP_DIR_OUT)
            self.assertEqual(ret1.seqnum, 1)
            self.assertEqual(ret1.status, 0)
            self.assertEqual(len(ret1.iso_packets), cancel_window_packets)

            # Submit a second URB and wait until the server has registered
            # its paced entry; then unlink it while it is definitely pending.
            sock.sendall(_iso_out_submit(
                2, n_packets=1, start_frame=cancel_window_packets))
            pending = False
            pending_deadline = time.monotonic() + 1.0
            while time.monotonic() < pending_deadline:
                with server._pace_cv:
                    pending = any(
                        getattr(entry, "seqnum", None) == 2
                        and getattr(entry, "state", None) == "pending"
                        for entry in server._pace_entries.values()
                    )
                if pending:
                    break
                time.sleep(0.001)
            self.assertTrue(pending, "seqnum 2 was not pending before unlink")
            t_submit = time.perf_counter_ns()
            sock.sendall(proto.encode_cmd_unlink(999, 2))
            header = _recv_exact(sock, proto.HEADER_SIZE)
            t_unlink = time.perf_counter_ns()
            seq_unlink, status_unlink = proto.decode_ret_unlink(header)
            self.assertEqual(seq_unlink, 999)
            # Cancelling a pending paced ISO entry reports ECONNRESET.
            self.assertEqual(status_unlink, proto.STATUS_ECONNRESET)
            unlink_ms = (t_unlink - t_submit) / 1_000_000.0
            self.assertLess(unlink_ms, 250.0)

            # The next URB still gets a timely paced completion (within the
            # pacing window plus CI margin) and no stale RET_SUBMIT for the
            # cancelled seqnum 2 appears first.
            t_next = time.perf_counter_ns()
            sock.sendall(_iso_out_submit(
                3, n_packets=1, start_frame=cancel_window_packets + 1))
            ret3 = _recv_ret_submit(sock, proto.USBIP_DIR_OUT)
            t_reply = time.perf_counter_ns()
            self.assertEqual(ret3.seqnum, 3)
            self.assertEqual(ret3.status, 0)
            next_ms = (t_reply - t_next) / 1_000_000.0
            self.assertLess(next_ms, cancel_window_packets + 300.0)
            print(
                "\n[USB/IP ISO cancel] "
                f"{{'cancel_unlink_ms': {unlink_ms:.3f}, "
                f"'post_cancel_ret_submit_ms': {next_ms:.3f}}}")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            server.stop()

    def test_slow_client_send_does_not_delay_fast_client_pacing(self):
        backend = _IsoRecordingBackend()
        server = UsbipServer(backend, host="127.0.0.1", port=0)
        server.start()
        slow_client = object()
        fast_client = object()
        entered = threading.Event()
        release = threading.Event()
        fast_sent = threading.Event()
        original_send = server._send

        def hooked_send(client, data):
            if client is slow_client:
                entered.set()
                release.wait(2.0)
                return
            if client is fast_client:
                fast_sent.set()
                return
            return original_send(client, data)

        server._send = hooked_send
        self.addCleanup(release.set)
        try:
            self.assertTrue(server._enqueue_iso(
                slow_client, (1, 0), 8, 1, b"s" * 64, 0))
            self.assertTrue(entered.wait(1.0))
            t0 = time.perf_counter_ns()
            self.assertTrue(server._enqueue_iso(
                fast_client, (1, 0), 8, 2, b"f" * 64, 0))
            self.assertTrue(fast_sent.wait(1.0))
            elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            print(
                "\n[USB/IP slow client] "
                f"{{'fast_client_dispatch_ms': {elapsed_ms:.3f}}}")
            self.assertLess(elapsed_ms, 250.0)
        finally:
            release.set()
            server._send = original_send
            server.stop()


# ---------------------------------------------------------------------------
# Optional real-hardware latency measurements
# ---------------------------------------------------------------------------


def _hardware_available():
    return os.environ.get("DS5_RUN_HARDWARE") == "1"


def _hardware_actuation_enabled():
    return os.environ.get("DS5_HARDWARE_ACTUATE") == "1"


def _bounded_hardware_call(fn, timeout_s=1.0):
    """Run a HID ioctl in a daemon thread with a bounded timeout."""
    box = {}
    done = threading.Event()

    def runner():
        try:
            box["value"] = fn()
        except Exception as exc:
            box["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(
        target=runner, name="test-dualsense-hw-call", daemon=True)
    thread.start()
    if not done.wait(max(0.01, float(timeout_s))):
        raise TimeoutError(
            f"hardware HID operation timed out after {timeout_s:.2f}s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


@unittest.skipUnless(
    _hardware_available(),
    "set DS5_RUN_HARDWARE=1 to enable real-hardware tests",
)
class HardwareLatencyMeasurementTests(unittest.TestCase):
    """Read-only HID timing on a real pad by default; writes require opt-in.

    Hardware is never probed unless DS5_RUN_HARDWARE=1. The default open mode
    is read-only + nonblocking; output writes require DS5_HARDWARE_ACTUATE=1
    and only use neutral reports with zero valid flags.
    """

    def setUp(self):
        try:
            devices = [device for device in enumerate_devices()
                       if not getattr(device, "virtual", False)]
        except Exception as exc:
            warnings.warn(
                f"DualSense enumeration failed safely: {exc}", RuntimeWarning)
            self.skipTest(f"DualSense enumeration unavailable: {exc}")
        if not devices:
            self.skipTest("no physical DualSense detected")
        self.dev = devices[0]
        self.handle = None
        self.writable = False
        allow_write = _hardware_actuation_enabled()
        try:
            self.handle = HidDevice(
                self.dev.path,
                self.dev.vendor,
                self.dev.product,
                self.dev.bus,
                name=self.dev.name,
                uniq=self.dev.uniq,
                virtual=self.dev.virtual,
                hid_id=self.dev.hid_id,
            )
            try:
                self.handle.open(nonblocking=True, readonly=not allow_write)
                self.writable = allow_write
            except Exception as open_exc:
                if not allow_write:
                    raise
                warnings.warn(
                    "DualSense O_RDWR open failed; falling back to read-only: "
                    f"{type(open_exc).__name__}: {open_exc}",
                    RuntimeWarning,
                )
                self.handle.open(nonblocking=True, readonly=True)
                self.writable = False
        except Exception as exc:
            self.handle = None
            warnings.warn(
                f"cannot open DualSense HID device {self.dev.path}: {exc}",
                RuntimeWarning,
            )
            self.skipTest(f"hardware HID device unavailable: {exc}")
        self.addCleanup(self._close_handle)

    def _close_handle(self):
        handle, self.handle = self.handle, None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

    def _bounded_write(self, payload, timeout_s=1.0, max_attempts=3):
        deadline = time.monotonic() + max(0.01, float(timeout_s))
        attempts = 0
        last_exc = None
        while attempts < max(1, int(max_attempts)):
            if time.monotonic() >= deadline:
                break
            attempts += 1
            try:
                return self.handle.write_report(payload)
            except Exception as exc:
                last_exc = exc
                retryable = isinstance(exc, (BlockingIOError, InterruptedError))
                if not retryable and isinstance(exc, OSError):
                    retryable = exc.errno in (
                        errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR)
                if not retryable:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.001, remaining))
        if last_exc is not None:
            raise TimeoutError(
                "hardware write timed out after "
                f"{attempts} attempt(s): {last_exc}"
            ) from last_exc
        raise TimeoutError("hardware write timed out before first attempt")

    def test_hardware_hid_measurements_within_generous_bounds(self):
        results = {}
        try:
            self.assertIn(self.dev.bus, ("usb", "bt"))
            self.assertEqual(self.dev.vendor, 0x054C)
            self.assertIn(self.dev.product, (0x0CE6, 0x0DF2))
            results["device"] = {
                "path": self.dev.path,
                "bus": self.dev.bus,
                "vendor": f"0x{self.dev.vendor:04x}",
                "product": f"0x{self.dev.product:04x}",
                "name": self.dev.name,
                "readonly": not self.writable,
            }

            # Bounded input-report interval sampling (at most ~0.5 s).
            # Ignore BT microphone packets (0x31, type nibble 2) and any
            # non-input report IDs so only real input reports are timed.
            report_size = 78 if self.dev.bus == "bt" else 64
            intervals_ns = []
            previous_ns = None
            reads = 0
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline and reads < 8:
                report = self.handle.read_report(
                    size=report_size, timeout_ms=10)
                now = time.perf_counter_ns()
                if not report:
                    continue
                if self.dev.bus == "bt":
                    if len(report) < 2 or report[0] != hidproto.BT_INPUT_ID:
                        continue
                    rtype = report[1] & 0x0F
                    if rtype == 2 or not (rtype & 0x01):
                        continue
                elif report[0] != hidproto.USB_INPUT_ID:
                    continue
                if previous_ns is not None:
                    intervals_ns.append(now - previous_ns)
                previous_ns = now
                reads += 1
            if not intervals_ns:
                warnings.warn(
                    f"no HID input reports observed on {self.dev.path} "
                    "within 0.5 s",
                    RuntimeWarning,
                )
                self.skipTest("no hardware input reports observed")
            interval_stats = _percentile_ms(intervals_ns)
            results["input_report_interval_ms"] = interval_stats
            self.assertLess(interval_stats["p50_ms"], 100.0)
            self.assertLess(interval_stats["max_ms"], 500.0)

            # Writes are opt-in only (DS5_HARDWARE_ACTUATE=1). Even then only
            # truly zero-valid-flag reports are sent: no trigger-effect bytes,
            # no motor/LED/mic changes. BT sequence nibble increments.
            if self.writable:
                seq = 0
                write_ns = []
                for _ in range(3):
                    if self.dev.bus == "bt":
                        neutral = bytes(hidproto.bt_output(
                            seq,
                            valid_flag0=0,
                            valid_flag1=0,
                            valid_flag2=0,
                        ))
                        seq = (seq + 1) & 0x0F
                    else:
                        neutral = bytes(hidproto.usb_output(
                            valid_flag0=0,
                            valid_flag1=0,
                            valid_flag2=0,
                        ))
                    t0 = time.perf_counter_ns()
                    self._bounded_write(neutral)
                    write_ns.append(time.perf_counter_ns() - t0)
                    time.sleep(0.001)
                write_stats = _percentile_ms(write_ns)
                results["output_write_ms"] = write_stats
                self.assertLess(write_stats["max_ms"], 250.0)
            else:
                warnings.warn(
                    "hardware output write test skipped: default is read-only; "
                    "set DS5_HARDWARE_ACTUATE=1 to opt in",
                    RuntimeWarning,
                )
                results["output_write_skipped"] = (
                    "read-only default; set DS5_HARDWARE_ACTUATE=1 to opt in")

            feature_stats = None
            feature_timed_out = False
            feature_deadline = time.monotonic() + 3.0
            for report_id, length in ((0x09, 20), (0x20, 64), (0x05, 41)):
                if feature_timed_out:
                    break
                for _attempt in range(2):
                    if time.monotonic() >= feature_deadline:
                        warnings.warn(
                            "feature report read budget exhausted",
                            RuntimeWarning,
                        )
                        feature_timed_out = True
                        break
                    remaining_s = max(
                        0.05,
                        min(1.0, feature_deadline - time.monotonic()),
                    )
                    try:
                        t0 = time.perf_counter_ns()
                        data = _bounded_hardware_call(
                            lambda rid=report_id, ln=length: self.handle.get_feature(rid, ln),
                            timeout_s=remaining_s,
                        )
                        elapsed_ns = time.perf_counter_ns() - t0
                        if data:
                            feature_stats = _percentile_ms([elapsed_ns])
                            results["feature_get_ms"] = feature_stats
                            results["feature_report_id"] = f"0x{report_id:02x}"
                            break
                    except TimeoutError as exc:
                        warnings.warn(
                            f"feature report 0x{report_id:02x} timed out: {exc}",
                            RuntimeWarning,
                        )
                        feature_timed_out = True
                        break
                    except Exception as exc:
                        warnings.warn(
                            f"feature report 0x{report_id:02x} read failed: {exc}",
                            RuntimeWarning,
                        )
                if feature_stats is not None:
                    break
            if feature_stats is not None:
                self.assertLess(feature_stats["max_ms"], 250.0)
            else:
                warnings.warn(
                    "no hardware feature report could be read", RuntimeWarning)

            print(f"\n[Hardware HID latency] {results}")
        except unittest.SkipTest:
            raise
        except AssertionError:
            raise
        except Exception as exc:
            warnings.warn(
                "hardware latency measurement failed safely: "
                f"{type(exc).__name__}: {exc}",
                RuntimeWarning,
            )
            self.skipTest(
                f"hardware measurement skipped after device error: {exc}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
