import time
import unittest

import numpy as np
from scipy.signal import butter, sosfilt

from ds5.dsp import (
    FastSOS,
    GRIP_PROFILES,
    HOP,
    HapticEngine,
    RATE,
    RawSpeaker,
    SmartSpeaker,
    SpeakerShaper,
    TRIGGER_PROFILES,
    trigger_curve,
)
from ds5.gates import GameSoundGate, VoiceDetector, suppression_enabled
from ds5.safety import SpeakerSafety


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


def run_engine(engine, left, right=None, press=(0.0, 0.0)):
    right = left if right is None else right
    waves_l = []
    waves_r = []
    trigs = []
    for i in range(0, len(left) - HOP + 1, HOP):
        wl, wr, tg = engine.process(left[i:i + HOP], right[i:i + HOP], press)
        waves_l.append(wl)
        waves_r.append(wr)
        trigs.append(tg)
    return np.concatenate(waves_l), np.concatenate(waves_r), np.asarray(trigs)


class DSPTests(unittest.TestCase):
    def test_silence_is_zero_and_engine_idles(self):
        zero = np.zeros(HOP, dtype=np.float32)
        for grip in ('均衡', '细腻'):
            with self.subTest(grip=grip):
                engine = HapticEngine(grip=grip)
                for _ in range(40):
                    wl, wr, tg = engine.process(zero, zero)
                    self.assertEqual(float(np.max(np.abs(wl))), 0.0)
                    self.assertEqual(float(np.max(np.abs(wr))), 0.0)
                    self.assertEqual(tg, (0.0, 0.0))
                self.assertTrue(engine._idle)

        raw = RawSpeaker()
        raw.analyse(zero, zero)
        self.assertEqual(float(np.max(np.abs(raw.render('原味', 0.8)))), 0.0)
        smart = SmartSpeaker()
        smart.analyse(zero, zero)
        self.assertEqual(float(np.max(np.abs(smart.render()))), 0.0)
        guard = SpeakerSafety()
        for _ in range(10):
            self.assertEqual(float(np.max(np.abs(guard.process(zero)))), 0.0)
        self.assertIsNone(SpeakerShaper('关闭').process(zero, zero, 1.0))
        self.assertEqual(float(np.max(np.abs(SpeakerShaper('冲击声').process(zero, zero, 0.0)))), 0.0)

    def test_tone_burst_drives_grip_and_click_drives_trigger(self):
        rng = np.random.default_rng(11)
        sig = np.zeros(int(0.6 * RATE), dtype=np.float32)
        t = np.arange(int(0.2 * RATE)) / RATE
        burst = (0.5 * np.sin(2 * np.pi * 2000 * t)
                 + 0.35 * np.sin(2 * np.pi * 100 * t)).astype(np.float32)
        start = int(0.05 * RATE)
        sig[start:start + len(burst)] = burst

        wl, wr, tg = run_engine(HapticEngine(), sig)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        self.assertGreater(float(np.max(np.abs(wl))), 0.05)
        self.assertGreater(float(np.max(np.abs(wr))), 0.05)
        self.assertLessEqual(float(np.max(np.abs(wl))), 1.0)
        self.assertLessEqual(float(np.max(np.abs(wr))), 1.0)
        self.assertTrue(np.isfinite(tg).all())

        click_sig = np.zeros(int(0.5 * RATE), dtype=np.float32)
        n = int(0.04 * RATE)
        click = (0.8 * rng.standard_normal(n).astype(np.float32)
                 * np.exp(-np.arange(n) / (0.006 * RATE)).astype(np.float32))
        click_start = 24 * HOP
        click_sig[click_start:click_start + n] = click
        cwl, cwr, ctg = run_engine(HapticEngine(), click_sig)
        self.assertGreater(float(ctg[:, 0].max()), 0.1)
        self.assertGreater(float(ctg[:, 1].max()), 0.1)
        self.assertLessEqual(float(ctg.max()), 1.0)
        self.assertTrue(np.isfinite(cwl).all() and np.isfinite(cwr).all())

    def test_all_profiles_and_groove_styles(self):
        left, right = make_mix(1.0)
        for grip in GRIP_PROFILES:
            for trigger_profile in TRIGGER_PROFILES:
                for style in ('标准', '电影', '音乐'):
                    with self.subTest(grip=grip, trigger=trigger_profile, style=style):
                        engine = HapticEngine(grip, trigger_profile, style=style)
                        wl, wr, tg = run_engine(engine, left, right)
                        self.assertEqual(len(wl), len(left) // HOP * HOP)
                        self.assertEqual(len(wr), len(left) // HOP * HOP)
                        self.assertTrue(np.isfinite(wl).all())
                        self.assertTrue(np.isfinite(wr).all())
                        self.assertTrue(np.isfinite(tg).all())
                        self.assertLessEqual(float(np.max(np.abs(wl))), 1.0 + 1e-6)
                        self.assertLessEqual(float(np.max(np.abs(wr))), 1.0 + 1e-6)
                        self.assertGreaterEqual(float(tg.min()), 0.0)
                        self.assertLessEqual(float(tg.max()), 1.0 + 1e-6)

    def test_speaker_pipeline_is_bounded_finite_and_silent(self):
        left, right = make_mix(1.5, seed=23)
        raw = RawSpeaker()
        guard = SpeakerSafety()
        raw_out = []
        for i in range(0, len(left) - HOP + 1, HOP):
            bl, br = left[i:i + HOP], right[i:i + HOP]
            raw.analyse(bl, br)
            raw_out.append(guard.process(raw.render('原味', 0.7, 2.0)))
        raw_out = np.concatenate(raw_out)
        self.assertTrue(np.isfinite(raw_out).all())
        self.assertLessEqual(float(np.max(np.abs(raw_out))), 0.76 + 1e-6)

        smart = SmartSpeaker(volume=0.6, boost=1.0)
        guard = SpeakerSafety()
        smart_out = []
        for i in range(0, len(left) - HOP + 1, HOP):
            bl, br = left[i:i + HOP], right[i:i + HOP]
            smart.analyse(bl, br)
            smart_out.append(guard.process(smart.render(None, 0.6, 1.0)))
        smart_out = np.concatenate(smart_out)
        self.assertTrue(np.isfinite(smart_out).all())
        self.assertLessEqual(float(np.max(np.abs(smart_out))), 0.76 + 1e-6)

        for headset, edge, ceiling in ((False, False, 0.76), (False, True, 0.68), (True, False, 0.95)):
            with self.subTest(headset=headset, edge=edge):
                g = SpeakerSafety(headset=headset, edge=edge)
                y = np.concatenate([g.process(left[i:i + HOP]) for i in range(0, len(left) - HOP + 1, HOP)])
                self.assertTrue(np.isfinite(y).all())
                self.assertLessEqual(float(np.max(np.abs(y))), ceiling + 1e-6)

        zero = np.zeros(HOP, dtype=np.float32)
        raw = RawSpeaker()
        smart = SmartSpeaker()
        guard = SpeakerSafety()
        for _ in range(12):
            raw.analyse(zero, zero)
            smart.analyse(zero, zero)
            y = guard.process(raw.render('原味', 0.7, 1.0))
            y2 = guard.process(smart.render(None, 0.6, 1.0))
            self.assertEqual(float(np.max(np.abs(y))), 0.0)
            self.assertEqual(float(np.max(np.abs(y2))), 0.0)

    def test_determinism(self):
        left, right = make_mix(0.6, seed=31)
        a_l, a_r, a_t = run_engine(HapticEngine('细腻', '均衡冲击', style='音乐'), left, right, (0.2, 0.7))
        b_l, b_r, b_t = run_engine(HapticEngine('细腻', '均衡冲击', style='音乐'), left, right, (0.2, 0.7))
        self.assertTrue(np.array_equal(a_l, b_l))
        self.assertTrue(np.array_equal(a_r, b_r))
        self.assertTrue(np.array_equal(a_t, b_t))

    def test_realtime_budget(self):
        left, right = make_mix(2.0, seed=47)
        engine = HapticEngine()
        start = time.perf_counter()
        for i in range(0, len(left) - HOP + 1, HOP):
            engine.process(left[i:i + HOP], right[i:i + HOP])
        elapsed = time.perf_counter() - start
        print(f'\n2 s stereo audio at hop {HOP}: {elapsed:.4f} s wall clock')
        self.assertLess(elapsed, 1.0)

    def test_game_sound_gate_opens_on_hit_and_closes_on_music(self):
        idx = np.arange(HOP)
        music = (0.2 * np.sin(2 * np.pi * 300 * idx / RATE)
                 + 0.12 * np.sin(2 * np.pi * 600 * idx / RATE)
                 + 0.08 * np.sin(2 * np.pi * 1200 * idx / RATE)).astype(np.float32)
        rng = np.random.default_rng(5)
        noise = (0.5 * rng.standard_normal(HOP)).astype(np.float32)
        gate = GameSoundGate()
        g = 0.0
        for _ in range(20):
            g = gate.gain(music, music)
        self.assertLess(g, 0.05)
        self.assertGreater(float(gate.background.max()), 1e-4)
        g = gate.gain(noise, noise)
        self.assertEqual(g, 1.0)
        self.assertGreater(gate.hold, 0)
        for _ in range(40):
            g = gate.gain(music, music)
        self.assertLess(g, 0.05)

    def test_voice_detector_import_error_is_lazy(self):
        try:
            import onnxruntime  # noqa: F401
        except ImportError:
            with self.assertRaises(ImportError):
                VoiceDetector(model='/nonexistent/silero_vad.onnx')

    def test_suppression_config_and_fast_sos(self):
        self.assertTrue(suppression_enabled({}))
        self.assertFalse(suppression_enabled({'scene': '音乐'}))
        self.assertFalse(suppression_enabled({'scenes': {'游戏': {'suppress_background': False}}}))
        self.assertTrue(suppression_enabled({'scenes': {'游戏': {'voice_gate': True}}}))

        sos = butter(2, (70, 320), 'bandpass', fs=RATE, output='sos')
        flt = FastSOS(sos, block_len=HOP)
        sig = make_mix(0.3, seed=3)[0]
        zi = np.zeros((sos.shape[0], 2))
        for i in range(0, len(sig) - HOP + 1, HOP):
            block = sig[i:i + HOP]
            ref, zi = sosfilt(sos, block.astype(np.float64), zi=zi)
            got = flt.step(block)
            np.testing.assert_allclose(got, ref, atol=1e-11, rtol=1e-11)
        self.assertAlmostEqual(trigger_curve(0.0), 0.0)
        self.assertLessEqual(trigger_curve(10.0), 0.85)


if __name__ == '__main__':
    unittest.main(verbosity=2)
