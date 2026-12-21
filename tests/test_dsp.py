import math
import time
import unittest

import numpy as np

from ds5.dsp import (AutoGain, GRIP_PROFILE, HOP, HapticEngine, NFFT, RATE,
                     SideAnalyzer)


def make_mix(seconds, seed=7):
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    t = np.arange(n) / RATE
    left = (0.16 * np.sin(2 * np.pi * 440 * t)
            + 0.09 * np.sin(2 * np.pi * 1320 * t)
            + 0.05 * np.sin(2 * np.pi * 90 * t)).astype(np.float32)
    right = (0.16 * np.sin(2 * np.pi * 660 * t)
             + 0.09 * np.sin(2 * np.pi * 1760 * t)
             + 0.05 * np.sin(2 * np.pi * 110 * t)).astype(np.float32)
    burst_n = int(0.03 * RATE)
    decay = np.exp(-np.arange(burst_n) / (0.006 * RATE)).astype(np.float32)
    step = int(0.25 * RATE)
    for start in range(int(0.08 * RATE), n - burst_n, step):
        hit = (0.55 * rng.standard_normal(burst_n).astype(np.float32) * decay)
        left[start:start + burst_n] += hit
        right[start:start + burst_n] += 0.8 * hit
    return np.clip(left, -1.0, 1.0), np.clip(right, -1.0, 1.0)


def run_engine(engine, left, right=None):
    right = left if right is None else right
    waves_l = []
    waves_r = []
    for i in range(0, len(left) - HOP + 1, HOP):
        wl, wr = engine.process(left[i:i + HOP], right[i:i + HOP])
        waves_l.append(wl)
        waves_r.append(wr)
    return np.concatenate(waves_l), np.concatenate(waves_r)


class DSPTests(unittest.TestCase):
    def test_silence_is_zero_and_engine_idles(self):
        zero = np.zeros(HOP, dtype=np.float32)
        engine = HapticEngine()
        for _ in range(40):
            wl, wr = engine.process(zero, zero)
            self.assertEqual(float(np.max(np.abs(wl))), 0.0)
            self.assertEqual(float(np.max(np.abs(wr))), 0.0)
        self.assertTrue(engine._idle)

    def test_tone_burst_drives_grip(self):
        sig = np.zeros(int(0.6 * RATE), dtype=np.float32)
        t = np.arange(int(0.2 * RATE)) / RATE
        burst = (0.5 * np.sin(2 * np.pi * 2000 * t)
                 + 0.35 * np.sin(2 * np.pi * 100 * t)).astype(np.float32)
        start = int(0.05 * RATE)
        sig[start:start + len(burst)] = burst

        wl, wr = run_engine(HapticEngine(), sig)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        self.assertGreater(float(np.max(np.abs(wl))), 0.05)
        self.assertGreater(float(np.max(np.abs(wr))), 0.05)
        self.assertLessEqual(float(np.max(np.abs(wl))), 1.0)
        self.assertLessEqual(float(np.max(np.abs(wr))), 1.0)

    def test_mix_output_is_bounded_and_finite(self):
        left, right = make_mix(1.0)
        engine = HapticEngine()
        wl, wr = run_engine(engine, left, right)
        self.assertEqual(len(wl), len(left) // HOP * HOP)
        self.assertEqual(len(wr), len(left) // HOP * HOP)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        self.assertLessEqual(float(np.max(np.abs(wl))), 1.0 + 1e-6)
        self.assertLessEqual(float(np.max(np.abs(wr))), 1.0 + 1e-6)

    def test_determinism(self):
        left, right = make_mix(0.6, seed=31)
        a_l, a_r = run_engine(HapticEngine(), left, right)
        b_l, b_r = run_engine(HapticEngine(), left, right)
        self.assertTrue(np.array_equal(a_l, b_l))
        self.assertTrue(np.array_equal(a_r, b_r))

    def test_nonfinite_input_does_not_poison_engine_and_recovers(self):
        engine = HapticEngine()
        bad_left = np.full(HOP, np.nan, dtype=np.float32)
        bad_left[0] = np.inf
        bad_left[1] = -np.inf
        bad_right = np.full(HOP, -np.inf, dtype=np.float32)
        bad_right[2] = np.nan
        wl, wr = engine.process(bad_left, bad_right)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        self.assertIsNotNone(engine.gl.H)
        self.assertTrue(np.isfinite(engine.gl.H).all())
        self.assertTrue(np.isfinite(engine.gr.H).all())

        left, right = make_mix(0.8, seed=19)
        wl, wr = run_engine(engine, left, right)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        self.assertGreater(float(np.max(np.abs(wl))), 0.05)
        self.assertGreater(float(np.max(np.abs(wr))), 0.05)

        zero = np.zeros(HOP, dtype=np.float32)
        for _ in range(300):
            wl, wr = engine.process(zero, zero)
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
        self.assertTrue(engine._idle)

    def test_side_analyzer_and_autogain_reject_nonfinite_state(self):
        sa = SideAnalyzer(GRIP_PROFILE)
        mag = np.full(NFFT // 2 + 1, np.nan, dtype=np.float64)
        out = sa.step(mag)
        self.assertTrue(np.isfinite(out).all())
        self.assertIsNotNone(sa.H)
        self.assertTrue(np.isfinite(sa.H).all())
        out = sa.step(np.full(NFFT // 2 + 1, np.inf, dtype=np.float64))
        self.assertTrue(np.isfinite(out).all())
        self.assertTrue(np.isfinite(sa.H).all())

        ag = AutoGain()
        for bad in (float('nan'), float('inf'), float('-inf')):
            self.assertTrue(math.isfinite(ag.update(bad)))
        for _ in range(120):
            self.assertTrue(math.isfinite(ag.update(-20.0)))
        self.assertTrue(math.isfinite(ag.gain_db))
        self.assertTrue(math.isfinite(ag._peak))

    def test_realtime_budget(self):
        left, right = make_mix(2.0, seed=47)
        engine = HapticEngine()
        start = time.perf_counter()
        for i in range(0, len(left) - HOP + 1, HOP):
            engine.process(left[i:i + HOP], right[i:i + HOP])
        elapsed = time.perf_counter() - start
        print(f'\n2 s stereo audio at hop {HOP}: {elapsed:.4f} s wall clock')
        self.assertLess(elapsed, 1.0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
