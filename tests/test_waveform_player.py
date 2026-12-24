"""Tests for ds5.waveform_player: request, loop, envelope, preemption, queue."""
from __future__ import annotations

from dataclasses import FrozenInstanceError
import gc
import math
import os
from pathlib import Path
import sys
import threading
import types
import unittest
from unittest import mock

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import waveform_player as wf  # noqa: E402
from ds5.haptic_bus import HapticBus, WaveformSource  # noqa: E402
from ds5.waveform_player import (  # noqa: E402
    FADE_MIN_MS,
    LOOP_CROSSFADE_FRAMES,
    LOOP_MIN_FRAMES,
    MAX_DRAIN_PER_BLOCK,
    MAX_PREEMPT_TAILS,
    MAX_START_PER_BLOCK,
    MAX_VOICES,
    QUEUE_CAPACITY,
    WaveformError,
    WaveformPlayer,
    WaveformRequest,
    WaveformStart,
    WaveformStop,
    WaveformStopAll,
)

STATUS_KEYS = {
    'voices', 'tails', 'queued', 'playing', 'started', 'stopped',
    'dropped_waveform_starts', 'dropped_waveforms', 'dropped_tails',
    'queue_overflows', 'errors',
}


class FakeAsset:
    def __init__(self, left, right=None, *, frames=None, rate=48000,
                 asset_id='a', variant='default', sha256='0' * 64):
        self.left = np.asarray(left, dtype=np.float32)
        if right is None:
            right = self.left.copy()
        self.right = np.asarray(right, dtype=np.float32)
        self.frames = int(self.left.shape[0]) if frames is None else int(frames)
        self.rate = rate
        self.asset_id = asset_id
        self.variant = variant
        self.sha256 = sha256


def const_asset(frames=480, value=0.5, *, asset_id='a'):
    left = np.full(frames, value, dtype=np.float32)
    return FakeAsset(left, left.copy(), asset_id=asset_id)


def ramp_asset(frames=960, *, asset_id='a'):
    left = (np.arange(frames, dtype=np.float64) + 1.0) / float(frames + 100)
    right = -left
    return FakeAsset(left, right, asset_id=asset_id)


def loop_request(asset_id='a', *, loop_start=0, loop_end=None,
                 **kwargs):
    if loop_end is None:
        loop_end = kwargs.pop('frames', None)
    if loop_end is None:
        loop_end = 480
    return WaveformRequest(
        asset_id=asset_id, loop=True, loop_start_frame=loop_start,
        loop_end_frame=loop_end, **kwargs)


def render_all(player, total, block=480, start_sample=0):
    out_l, out_r = [], []
    pos = 0
    remaining = total
    while remaining > 0:
        n = min(block, remaining)
        block_out = player.render_at(pos, n)
        if block_out is None:
            break
        left, right = block_out
        assert left.dtype == np.float32
        out_l.append(left)
        out_r.append(right)
        pos += n
        remaining -= n
    if not out_l:
        return (np.zeros(0, np.float32), np.zeros(0, np.float32))
    return np.concatenate(out_l), np.concatenate(out_r)


class RequestValidationTests(unittest.TestCase):
    def test_defaults_and_frozen(self):
        req = WaveformRequest(asset_id='asset')
        self.assertEqual(req.asset_id, 'asset')
        self.assertEqual(req.variant, 'default')
        self.assertFalse(req.loop)
        self.assertEqual(req.loop_start_frame, 0)
        self.assertEqual(req.loop_end_frame, 0)
        self.assertEqual(req.intensity, 1.0)
        self.assertEqual(req.pan, 0.0)
        self.assertEqual(req.priority, 0)
        self.assertEqual(req.fade_in_ms, 0.0)
        self.assertEqual(req.fade_out_ms, 5.0)
        self.assertIsNone(req.seed)
        with self.assertRaises(FrozenInstanceError):
            req.intensity = 0.5

    def test_invalid_fields_raise_stable_code(self):
        bad_kwargs = [
            {'asset_id': ''},
            {'asset_id': 1},
            {'asset_id': None},
            {'variant': ''},
            {'variant': 'solo'},
            {'variant': None},
            {'loop': 1},
            {'loop': 'yes'},
            {'loop_start_frame': -1, 'loop': True,
             'loop_end_frame': 480},
            {'loop_start_frame': True, 'loop': True,
             'loop_end_frame': 480},
            {'loop_end_frame': -1, 'loop': True, 'loop_start_frame': 0},
            {'loop_end_frame': 1.0, 'loop': True,
             'loop_start_frame': 0},
            {'loop': True, 'loop_start_frame': 481,
             'loop_end_frame': 480},
            {'loop': True, 'loop_start_frame': 0,
             'loop_end_frame': 479},
            {'loop': True, 'loop_start_frame': 10,
             'loop_end_frame': 489},
            {'intensity': -0.01},
            {'intensity': 1.01},
            {'intensity': True},
            {'intensity': float('nan')},
            {'intensity': float('inf')},
            {'pan': -1.01},
            {'pan': 1.01},
            {'pan': False},
            {'pan': float('nan')},
            {'priority': -1},
            {'priority': 11},
            {'priority': 1.0},
            {'priority': True},
            {'fade_in_ms': -1},
            {'fade_in_ms': 1000.1},
            {'fade_in_ms': True},
            {'fade_in_ms': float('nan')},
            {'fade_out_ms': -1},
            {'fade_out_ms': 1000.1},
            {'fade_out_ms': False},
            {'fade_out_ms': float('inf')},
            {'seed': -1},
            {'seed': 1 << 32},
            {'seed': 1.0},
            {'seed': True},
        ]
        for kwargs in bad_kwargs:
            data = {'asset_id': 'a'}
            data.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(WaveformError) as ctx:
                    WaveformRequest(**data)
                self.assertEqual(ctx.exception.code, 'waveform_invalid_request')

    def test_valid_boundaries(self):
        req = WaveformRequest(
            asset_id='a', variant='auto', loop=True,
            loop_start_frame=0, loop_end_frame=LOOP_MIN_FRAMES,
            intensity=0.0, pan=-1.0, priority=10,
            fade_in_ms=0.0, fade_out_ms=1000.0, seed=0xFFFFFFFF)
        self.assertTrue(req.loop)
        self.assertEqual(req.loop_end_frame, 480)
        req2 = WaveformRequest(
            asset_id='a', loop_start_frame=999, loop_end_frame=1,
            fade_out_ms=0.0)
        self.assertFalse(req2.loop)


class PlayerBasicsTests(unittest.TestCase):
    def test_constructor_validation_and_initial_status(self):
        for bad in (0, 9, -1, True, 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    WaveformPlayer(bad)
        for kwargs in ({'rate': 0}, {'rate': True}, {'max_queue': 0},
                       {'max_queue': True}, {'max_voices': 9}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    WaveformPlayer(**kwargs)
        player = WaveformPlayer()
        self.assertEqual(player.max_voices, 8)
        self.assertEqual(player.rate, 48000)
        status = player.status()
        self.assertEqual(set(status), STATUS_KEYS)
        self.assertEqual(status, {
            'voices': 0, 'tails': 0, 'queued': 0, 'playing': 0,
            'started': 0, 'stopped': 0,
            'dropped_waveform_starts': 0, 'dropped_waveforms': 0,
            'dropped_tails': 0, 'queue_overflows': 0, 'errors': 0,
        })
        self.assertIsNone(player.render_at(0, 48))
        self.assertIsInstance(player, WaveformSource)

    def test_single_shot_natural_end_declick_and_status(self):
        asset = const_asset(1000, 0.5)
        player = WaveformPlayer()
        pid = player.enqueue_start(
            asset, WaveformRequest(asset_id='a'))
        self.assertEqual(pid, 1)
        self.assertEqual(player.status()['queued'], 1)
        blocks = []
        while True:
            out = player.render_at(0, 480)
            if out is None:
                break
            blocks.append(out)
            self.assertEqual(out[0].dtype, np.float32)
            self.assertEqual(out[0].shape, (480,))
            self.assertEqual(out[1].shape, (480,))
            self.assertTrue(np.isfinite(out[0]).all())
        left = np.concatenate([b[0] for b in blocks])
        right = np.concatenate([b[1] for b in blocks])
        self.assertGreaterEqual(left.shape[0], 1000)
        self.assertEqual(float(left[-1]), 0.0)
        self.assertEqual(float(right[-1]), 0.0)
        # Last 5 ms natural fade reaches exact zero.
        self.assertEqual(float(left[999]), 0.0)
        self.assertGreater(float(left[0]), 0.0)
        self.assertAlmostEqual(float(left[0]), 0.5, places=6)
        status = player.status()
        self.assertEqual(status['voices'], 0)
        self.assertEqual(status['tails'], 0)
        self.assertEqual(status['started'], 1)
        self.assertEqual(status['stopped'], 1)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(set(status), STATUS_KEYS)

    def test_local_cursor_ignores_start_sample_and_freezes_without_calls(self):
        asset = ramp_asset(960)
        request = loop_request('a', loop_start=0, loop_end=960)
        continuous = WaveformPlayer()
        continuous.enqueue_start(asset, request)
        ref_l, ref_r = render_all(continuous, 4 * 48, block=48)

        paused = WaveformPlayer()
        paused.enqueue_start(asset, request)
        a_l, a_r = paused.render_at(0, 48)
        b_l, b_r = paused.render_at(100000, 48)
        # Simulate a pause: no source call at all.  Then resume with a wild
        # global-clock value; the local cursor must continue at frame 96.
        c_l, c_r = paused.render_at(99999999, 48)
        d_l, d_r = paused.render_at(5, 48)
        got_l = np.concatenate([a_l, b_l, c_l, d_l])
        got_r = np.concatenate([a_r, b_r, c_r, d_r])
        np.testing.assert_array_equal(got_l, ref_l)
        np.testing.assert_array_equal(got_r, ref_r)

    def test_haptic_bus_pause_and_render_waveform_false_freeze_cursor(self):
        asset = ramp_asset(960)
        request = loop_request('a', loop_start=0, loop_end=960)
        player = WaveformPlayer()
        player.enqueue_start(asset, request)
        bus = HapticBus(sources=[player])
        bed = np.zeros(48, dtype=np.float32)
        bus.render(bed, bed, 0)
        self.assertEqual(len(player._voices), 1)
        pos_after_first = player._voices[0].pos
        self.assertEqual(pos_after_first, 48)
        # render_waveform=False must not call the source or advance cursor.
        bus.render(bed, bed, 48, render_waveform=False)
        self.assertEqual(player._voices[0].pos, pos_after_first)
        # Bus pause also must not call the source or advance/re-consume.
        bus.pause()
        out_l, out_r = bus.render(bed, bed, 96)
        self.assertIs(out_l, bed)
        self.assertIs(out_r, bed)
        self.assertEqual(player._voices[0].pos, pos_after_first)
        bus.resume()
        bus.render(np.zeros(48, np.float32), np.zeros(48, np.float32), 144)
        self.assertEqual(player._voices[0].pos, pos_after_first + 48)

    def test_enqueue_validation_assets_loop_and_play_ids(self):
        player = WaveformPlayer(max_voices=4)
        asset = const_asset(960)
        req = WaveformRequest(asset_id='a')
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_start(asset, {'asset_id': 'a'})
        self.assertEqual(ctx.exception.code, 'waveform_invalid_request')
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_start(None, req)
        self.assertEqual(ctx.exception.code, 'waveform_invalid_asset')
        bad_assets = [
            FakeAsset(np.zeros((2, 2), np.float32)),
            FakeAsset(np.zeros(4, np.float32), np.zeros(5, np.float32)),
            FakeAsset(np.zeros(4, np.float32), frames=5),
            FakeAsset(np.zeros(4, np.float32), rate=44100),
            FakeAsset(np.array([np.nan, 0.0], np.float32)),
            types.SimpleNamespace(
                left=np.array(['a', 'b']), right=np.array(['a', 'b']),
                frames=2, rate=48000, asset_id='a'),
            FakeAsset(np.zeros(0, np.float32)),
        ]
        for bad in bad_assets:
            with self.subTest(bad=bad):
                with self.assertRaises(WaveformError) as ctx:
                    player.enqueue_start(bad, req)
                self.assertEqual(ctx.exception.code, 'waveform_invalid_asset')
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_start(
                const_asset(960, asset_id='other'), req)
        self.assertEqual(ctx.exception.code, 'waveform_invalid_request')
        # Loop bounds checked against the asset frames.
        loop_bad = WaveformRequest(
            asset_id='a', loop=True, loop_start_frame=0,
            loop_end_frame=1000)
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_start(asset, loop_bad)
        self.assertEqual(ctx.exception.code, 'waveform_invalid_request')
        # play_id allocation is monotonic and never reused.
        p1 = player.enqueue_start(asset, req)
        p2 = player.enqueue_start(asset, req)
        self.assertEqual((p1, p2), (1, 2))
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_start(asset, req, play_id=1)
        self.assertEqual(ctx.exception.code, 'waveform_invalid_request')
        p9 = player.enqueue_start(asset, req, play_id=9)
        self.assertEqual(p9, 9)
        player.render_at(0, 1)
        self.assertEqual(player.enqueue_start(asset, req), 10)
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_start(asset, req, play_id=0)
        self.assertEqual(ctx.exception.code, 'waveform_invalid_request')
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_stop(0)
        self.assertEqual(ctx.exception.code, 'waveform_invalid_request')
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_stop(True)
        self.assertEqual(ctx.exception.code, 'waveform_invalid_request')

    def test_render_bad_n_and_internal_errors_are_counted_not_raised(self):
        player = WaveformPlayer()
        for bad in (0, -1, True, None, 'x'):
            with self.subTest(bad=bad):
                self.assertIsNone(player.render_at(0, bad))
                self.assertGreaterEqual(player.status()['errors'], 1)
        player.reset()
        asset = const_asset(480)
        player.enqueue_start(asset, loop_request('a', loop_end=480))
        with mock.patch.object(
                wf, '_render_playback_block',
                side_effect=RuntimeError('injected')):
            self.assertIsNone(player.render_at(0, 48))
        status = player.status()
        self.assertEqual(status['errors'], 1)
        self.assertEqual(status['voices'], 0)
        self.assertEqual(status['tails'], 0)
        # Non-finite output is caught as an internal error as well.
        player.reset()
        player.enqueue_start(asset, loop_request('a', loop_end=480))
        bad_block = (
            np.full(48, np.nan, np.float64),
            np.full(48, 0.0, np.float64), 48, False)
        with mock.patch.object(
                wf, '_render_playback_block', return_value=bad_block):
            self.assertIsNone(player.render_at(0, 48))
        self.assertEqual(player.status()['errors'], 1)
        self.assertEqual(player.status()['voices'], 0)

    def test_reset_clears_state_and_counters_and_keeps_play_ids_unique(self):
        player = WaveformPlayer()
        asset = const_asset(480)
        first = player.enqueue_start(asset, loop_request('a', loop_end=480))
        player.enqueue_stop(first)
        player.render_at(0, 48)
        self.assertGreater(player.status()['started'], 0)
        player.reset()
        status = player.status()
        self.assertEqual(status, {
            'voices': 0, 'tails': 0, 'queued': 0, 'playing': 0,
            'started': 0, 'stopped': 0,
            'dropped_waveform_starts': 0, 'dropped_waveforms': 0,
            'dropped_tails': 0, 'queue_overflows': 0, 'errors': 0,
        })
        self.assertIsNone(player.render_at(0, 48))
        second = player.enqueue_start(asset, loop_request('a', loop_end=480))
        self.assertGreater(second, first)
        # HapticBus.reset(clear_sources=True) calls source.reset().
        bus = HapticBus(sources=[player])
        bus.render(np.zeros(48, np.float32), np.zeros(48, np.float32), 0)
        self.assertEqual(player.status()['voices'], 1)
        bus.reset(clear_sources=True)
        self.assertEqual(player.status()['voices'], 0)
        self.assertEqual(player.status()['started'], 0)
        self.assertEqual(player.status()['queued'], 0)


class LoopTests(unittest.TestCase):
    def test_loop_seam_crossfade_formula_and_wrap_continuity(self):
        frames = 960
        asset = ramp_asset(frames)
        request = WaveformRequest(
            asset_id='a', loop=True, loop_start_frame=0,
            loop_end_frame=frames, intensity=1.0, pan=0.0,
            fade_in_ms=0.0, fade_out_ms=5.0)
        player = WaveformPlayer()
        player.enqueue_start(asset, request)
        total = 2000
        left, right = render_all(player, total, block=480)
        self.assertEqual(left.shape[0], total)
        ordered = sorted(player.status().items())
        self.assertIn(('voices', 1), ordered)
        source_l = asset.left.astype(np.float64)
        source_r = asset.right.astype(np.float64)
        exp_l = np.empty(total, dtype=np.float64)
        exp_r = np.empty(total, dtype=np.float64)
        period = frames - LOOP_CROSSFADE_FRAMES
        for i in range(total):
            if i < frames:
                pos = i
            else:
                pos = LOOP_CROSSFADE_FRAMES + ((i - frames) % period)
            if frames - LOOP_CROSSFADE_FRAMES <= pos < frames:
                k = pos - (frames - LOOP_CROSSFADE_FRAMES)
                w = float(k + 1) / float(LOOP_CROSSFADE_FRAMES)
                exp_l[i] = (1.0 - w) * source_l[pos] + w * source_l[k]
                exp_r[i] = (1.0 - w) * source_r[pos] + w * source_r[k]
            else:
                exp_l[i] = source_l[pos]
                exp_r[i] = source_r[pos]
        np.testing.assert_allclose(left, exp_l.astype(np.float32),
                                   atol=1e-6, rtol=0)
        np.testing.assert_allclose(right, exp_r.astype(np.float32),
                                   atol=1e-6, rtol=0)
        # At the seam the last tail frame is pure loop head frame 239 and the
        # next output is asset frame 240 (continuous, effective period 720).
        seam_last = left[959]
        next_frame = left[960]
        self.assertAlmostEqual(float(seam_last),
                               float(asset.left[239]), places=6)
        self.assertAlmostEqual(float(next_frame),
                               float(asset.left[240]), places=6)
        # Simple continuity check across the wrapped seam.
        self.assertLessEqual(
            abs(float(next_frame) - float(seam_last)),
            abs(float(asset.left[240]) - float(asset.left[239])) + 1e-6)

    def test_loop_block_size_determinism_480_48_100(self):
        asset = ramp_asset(960)
        request = WaveformRequest(
            asset_id='a', loop=True, loop_start_frame=0,
            loop_end_frame=960, fade_in_ms=5.0, fade_out_ms=5.0,
            intensity=0.7, pan=-0.25)
        outputs = {}
        for block in (480, 48, 100):
            player = WaveformPlayer()
            player.enqueue_start(asset, request)
            left, right = render_all(player, 3000, block=block)
            outputs[block] = (left, right)
        base_l, base_r = outputs[480]
        for block in (48, 100):
            with self.subTest(block=block):
                np.testing.assert_array_equal(outputs[block][0], base_l)
                np.testing.assert_array_equal(outputs[block][1], base_r)

    def test_loop_with_start_offset_and_short_blocks(self):
        asset = ramp_asset(1000)
        request = WaveformRequest(
            asset_id='a', loop=True, loop_start_frame=100,
            loop_end_frame=1000, fade_in_ms=0.0, fade_out_ms=0.0)
        player = WaveformPlayer()
        player.enqueue_start(asset, request)
        left_480, right_480 = render_all(player, 1100, block=480)
        player2 = WaveformPlayer()
        player2.enqueue_start(asset, request)
        left_48, right_48 = render_all(player2, 1100, block=48)
        np.testing.assert_array_equal(left_480, left_48)
        np.testing.assert_array_equal(right_480, right_48)
        # Prefix 0..99 plays normally; frames 100..999 are the loop pass.
        np.testing.assert_allclose(
            left_480[:100], asset.left[:100], atol=1e-6, rtol=0)
        # After the loop end the steady cycle starts at loop_start+240 and
        # does not replay loop head 100..339 as pure samples.
        self.assertAlmostEqual(
            float(left_480[1000]), float(asset.left[340]), places=6)

    def test_loop_request_and_asset_bounds(self):
        with self.assertRaises(WaveformError) as ctx:
            WaveformRequest(
                asset_id='a', loop=True, loop_start_frame=0,
                loop_end_frame=479)
        self.assertEqual(ctx.exception.code, 'waveform_invalid_request')
        asset = const_asset(479)
        with self.assertRaises(WaveformError) as ctx:
            WaveformPlayer().enqueue_start(
                asset, WaveformRequest(asset_id='a', loop=True,
                                       loop_start_frame=0,
                                       loop_end_frame=479))
        self.assertEqual(ctx.exception.code, 'waveform_invalid_request')


class EnvelopePanIntensityTests(unittest.TestCase):
    def test_raised_cosine_fade_in_fade_out_exact(self):
        frames = 1000
        asset = const_asset(frames, 1.0)
        request = WaveformRequest(
            asset_id='a', fade_in_ms=5.0, fade_out_ms=5.0)
        player = WaveformPlayer()
        player.enqueue_start(asset, request)
        left, right = render_all(player, frames, block=480)
        self.assertEqual(left.shape[0], frames)
        fade = 240  # 5 ms at 48 kHz
        expected = np.ones(frames, dtype=np.float64)
        for i in range(fade):
            expected[i] *= 0.5 - 0.5 * math.cos(
                math.pi * i / float(fade - 1))
        start = frames - fade
        for j in range(fade):
            expected[start + j] *= 0.5 + 0.5 * math.cos(
                math.pi * j / float(fade - 1))
        np.testing.assert_allclose(
            left, expected.astype(np.float32), atol=1e-6, rtol=0)
        np.testing.assert_array_equal(right, left)
        self.assertEqual(float(left[0]), 0.0)
        self.assertAlmostEqual(float(left[fade - 1]), 1.0, places=6)
        self.assertAlmostEqual(float(left[500]), 1.0, places=6)
        self.assertAlmostEqual(float(left[start]), 1.0, places=6)
        self.assertEqual(float(left[-1]), 0.0)
        # Monotonic ramp-up and ramp-down.
        self.assertTrue(np.all(np.diff(left[:fade]) >= -1e-7))
        self.assertTrue(np.all(np.diff(left[start:]) <= 1e-7))
        self.assertEqual(player.status()['stopped'], 1)

    def test_fade_out_shorter_than_requested_uses_remaining_samples(self):
        frames = 100
        asset = const_asset(frames, 1.0)
        request = WaveformRequest(
            asset_id='a', fade_in_ms=0.0, fade_out_ms=1000.0)
        player = WaveformPlayer()
        player.enqueue_start(asset, request)
        left, _ = render_all(player, frames, block=48)
        expected = np.array([
            0.5 + 0.5 * math.cos(math.pi * j / float(frames - 1))
            for j in range(frames)
        ], dtype=np.float32)
        np.testing.assert_allclose(left, expected, atol=1e-6, rtol=0)
        self.assertEqual(float(left[0]), 1.0)
        self.assertEqual(float(left[-1]), 0.0)

    def test_zero_fade_out_still_declicks_natural_end(self):
        asset = const_asset(480, 0.8)
        player = WaveformPlayer()
        player.enqueue_start(
            asset, WaveformRequest(asset_id='a', fade_out_ms=0.0))
        left, _ = render_all(player, 480, block=480)
        self.assertEqual(float(left[-1]), 0.0)
        # 5 ms floor => the fade starts at frame 240 and decays afterwards.
        self.assertAlmostEqual(float(left[239]), 0.8, places=6)
        self.assertAlmostEqual(float(left[240]), 0.8, places=6)
        self.assertLess(float(left[241]), 0.8)

    def test_pan_balance_and_intensity_linear(self):
        frames = 480
        asset = const_asset(frames, 0.5)
        base_req = dict(
            loop=True, loop_start_frame=0, loop_end_frame=frames,
            fade_in_ms=0.0, fade_out_ms=5.0)
        cases = [
            (0.0, 1.0, 0.5, 0.5),
            (-1.0, 1.0, 0.5, 0.0),
            (1.0, 1.0, 0.0, 0.5),
            (-0.5, 1.0, 0.5, 0.25),
            (0.5, 1.0, 0.25, 0.5),
            (0.0, 0.0, 0.0, 0.0),
            (0.0, 0.5, 0.25, 0.25),
            (0.0, 0.25, 0.125, 0.125),
        ]
        for pan, intensity, exp_l, exp_r in cases:
            with self.subTest(pan=pan, intensity=intensity):
                player = WaveformPlayer()
                player.enqueue_start(
                    asset,
                    WaveformRequest(asset_id='a', pan=pan,
                                    intensity=intensity, **base_req))
                left, right = player.render_at(0, 48)
                np.testing.assert_allclose(
                    left, np.full(48, exp_l, np.float32),
                    atol=1e-6, rtol=0)
                np.testing.assert_allclose(
                    right, np.full(48, exp_r, np.float32),
                    atol=1e-6, rtol=0)
        # Hard edge channel is exactly zero.
        player = WaveformPlayer()
        player.enqueue_start(
            asset, WaveformRequest(asset_id='a', pan=-1.0, **base_req))
        left, right = player.render_at(0, 48)
        self.assertTrue(np.all(right == 0.0))
        self.assertGreater(float(np.max(np.abs(left))), 0.4)

    def test_non_loop_block_size_determinism(self):
        asset = ramp_asset(1000)
        request = WaveformRequest(
            asset_id='a', fade_in_ms=2.0, fade_out_ms=3.0,
            intensity=0.8, pan=0.3)
        outputs = {}
        for block in (480, 48, 100):
            player = WaveformPlayer()
            player.enqueue_start(asset, request)
            outputs[block] = render_all(player, 1000, block=block)
        for block in (48, 100):
            with self.subTest(block=block):
                np.testing.assert_array_equal(
                    outputs[block][0], outputs[480][0])
                np.testing.assert_array_equal(
                    outputs[block][1], outputs[480][1])


class PriorityPreemptTailTests(unittest.TestCase):
    def test_same_or_lower_priority_does_not_preempt(self):
        asset = const_asset(480, 0.4)
        player = WaveformPlayer(max_voices=1)
        p1 = player.enqueue_start(
            asset, loop_request('a', loop_end=480, priority=5))
        player.render_at(0, 48)
        for priority in (5, 4, 0):
            with self.subTest(priority=priority):
                player.enqueue_start(
                    asset, loop_request('a', loop_end=480,
                                        priority=priority))
                out_l, out_r = player.render_at(0, 48)
                np.testing.assert_allclose(
                    out_l, np.full(48, 0.4, np.float32),
                    atol=1e-6, rtol=0)
                status = player.status()
                self.assertEqual(status['voices'], 1)
                self.assertEqual(status['started'], 1)
                self.assertEqual(status['stopped'], 0)
                self.assertEqual(status['tails'], 0)
                self.assertEqual(status['dropped_waveform_starts'],
                                 {5: 1, 4: 2, 0: 3}[priority])
                self.assertEqual(status['dropped_waveforms'],
                                 {5: 1, 4: 2, 0: 3}[priority])
        self.assertEqual(len(player._voices), 1)
        self.assertEqual(player._voices[0].play_id, p1)

    def test_higher_priority_preempts_to_tail_from_current_output(self):
        old_asset = const_asset(480, 0.4)
        new_asset = const_asset(480, 0.8)
        player = WaveformPlayer(max_voices=1)
        p1 = player.enqueue_start(
            old_asset, loop_request('a', loop_end=480, priority=1))
        first_l, _ = player.render_at(0, 48)
        np.testing.assert_allclose(
            first_l, np.full(48, 0.4, np.float32), atol=1e-6, rtol=0)
        p2 = player.enqueue_start(
            new_asset, loop_request('a', loop_end=480, priority=2))
        out_l, out_r = player.render_at(0, 480)
        self.assertEqual(out_l.shape, (480,))
        # Samples 0..239 contain the old voice tail fading from 0.4 while the
        # new voice plays at 0.8; samples 240..479 are the new voice alone.
        tail_len = 240
        expected = np.full(480, 0.8, dtype=np.float64)
        for j in range(tail_len):
            factor = 0.5 + 0.5 * math.cos(
                math.pi * j / float(tail_len - 1))
            expected[j] += 0.4 * factor
        np.testing.assert_allclose(
            out_l, expected.astype(np.float32), atol=1e-6, rtol=0)
        np.testing.assert_array_equal(out_r, out_l)
        self.assertAlmostEqual(float(out_l[0]), 1.2, places=6)
        self.assertAlmostEqual(float(out_l[tail_len - 1]), 0.8, places=6)
        self.assertAlmostEqual(float(out_l[tail_len]), 0.8, places=6)
        status = player.status()
        self.assertEqual(status['voices'], 1)
        self.assertEqual(status['tails'], 0)
        self.assertEqual(status['started'], 2)
        self.assertEqual(status['stopped'], 1)
        self.assertEqual([v.play_id for v in player._voices], [p2])
        self.assertEqual(player._voices[0].priority, 2)
        self.assertNotEqual(p1, p2)

    def test_victim_is_oldest_among_lowest_priority(self):
        asset = const_asset(480, 0.2)
        player = WaveformPlayer(max_voices=3)
        p1 = player.enqueue_start(
            asset, loop_request('a', loop_end=480, priority=1))
        p2 = player.enqueue_start(
            asset, loop_request('a', loop_end=480, priority=0))
        player.render_at(0, 1)  # starts p1, p2
        p3 = player.enqueue_start(
            asset, loop_request('a', loop_end=480, priority=0))
        player.render_at(0, 1)  # starts p3 -> full
        p4 = player.enqueue_start(
            asset, loop_request('a', loop_end=480, priority=5))
        player.render_at(0, 1)
        self.assertEqual(
            [v.play_id for v in player._voices], [p1, p3, p4])
        self.assertEqual([t.play_id for t in player._tails], [p2])
        status = player.status()
        self.assertEqual(status['voices'], 3)
        self.assertEqual(status['tails'], 1)
        self.assertEqual(status['dropped_waveform_starts'], 0)

    def test_eight_voice_pool_plus_four_preempt_tails_cap(self):
        asset = const_asset(480, 0.1)
        player = WaveformPlayer(max_voices=MAX_VOICES)
        # Start two per block until all 8 voices are active.
        for round_index in range(4):
            for _ in range(2):
                player.enqueue_start(
                    asset, loop_request('a', loop_end=480, priority=0))
            player.render_at(0, 1)
        status = player.status()
        self.assertEqual(status['voices'], 8)
        self.assertEqual(status['started'], 8)
        self.assertEqual(status['tails'], 0)
        # Preempt 2 + 2 + 1 = 5 older voices within a few frames so tails
        # stay alive and hit the MAX_PREEMPT_TAILS=4 cap.
        for priorities, expected_tails in (((1, 2), 2), ((3, 4), 4)):
            for priority in priorities:
                player.enqueue_start(
                    asset, loop_request('a', loop_end=480,
                                        priority=priority))
            player.render_at(0, 1)
            status = player.status()
            self.assertEqual(status['voices'], 8)
            self.assertEqual(status['tails'], expected_tails)
        player.enqueue_start(
            asset, loop_request('a', loop_end=480, priority=5))
        player.render_at(0, 1)
        status = player.status()
        self.assertEqual(status['voices'], 8)
        self.assertEqual(status['tails'], MAX_PREEMPT_TAILS)
        self.assertEqual(status['started'], 13)
        self.assertEqual(status['stopped'], 5)
        self.assertEqual(status['dropped_tails'], 1)
        self.assertEqual(status['dropped_waveforms'], 1)
        self.assertEqual(status['dropped_waveform_starts'], 0)
        # Tails do not occupy the voice pool: the next eligible start still
        # preempts an active voice rather than being rejected.
        player.enqueue_start(
            asset, loop_request('a', loop_end=480, priority=6))
        player.render_at(0, 1)
        status = player.status()
        self.assertEqual(status['voices'], 8)
        self.assertEqual(status['dropped_waveform_starts'], 0)
        self.assertEqual(status['tails'], MAX_PREEMPT_TAILS)

    def test_preempt_tail_uses_fade_out_zero_floor(self):
        old_asset = const_asset(480, 0.5)
        new_asset = const_asset(480, 0.25)
        player = WaveformPlayer(max_voices=1)
        player.enqueue_start(
            old_asset, loop_request('a', loop_end=480, priority=1,
                                    fade_out_ms=0.0))
        player.render_at(0, 48)
        player.enqueue_start(
            new_asset, loop_request('a', loop_end=480, priority=2))
        out_l, _ = player.render_at(0, 100)
        self.assertAlmostEqual(float(out_l[0]), 0.75, places=6)
        # Tail still active after 100 frames because of the 5 ms floor.
        self.assertEqual(player.status()['tails'], 1)
        out2_l, _ = player.render_at(0, 140)
        # Total tail length is exactly 240 frames (100 + 140).
        self.assertEqual(player.status()['tails'], 0)
        self.assertAlmostEqual(float(out_l[0]), 0.75, places=6)
        self.assertAlmostEqual(float(out2_l[-1]), 0.25, places=6)

    def test_explicit_stop_fades_from_current_output_and_stop_all(self):
        asset = const_asset(480, 0.5)
        player = WaveformPlayer(max_voices=4)
        p1 = player.enqueue_start(
            asset, loop_request('a', loop_end=480, fade_out_ms=5.0))
        first_l, _ = player.render_at(0, 48)
        np.testing.assert_allclose(
            first_l, np.full(48, 0.5, np.float32), atol=1e-6, rtol=0)
        player.enqueue_stop(p1)
        out_l, out_r = player.render_at(0, 100)
        self.assertEqual(float(out_l[0]), 0.5)
        self.assertGreater(float(out_l[0]), 0.0)
        # Tail continues below the first sample and still exists after 100.
        self.assertLess(float(out_l[-1]), 0.5)
        self.assertGreater(float(out_l[-1]), 0.0)
        self.assertEqual(player.status()['voices'], 0)
        self.assertEqual(player.status()['tails'], 1)
        self.assertEqual(player.status()['stopped'], 1)
        rest_l, _ = player.render_at(0, 140)
        self.assertEqual(player.status()['tails'], 0)
        self.assertEqual(float(rest_l[-1]), 0.0)
        self.assertIsNone(player.render_at(0, 48))

        # Stop unknown id is a harmless no-op.
        player.enqueue_stop(99999)
        self.assertIsNone(player.render_at(0, 48))

        # stop_all moves all active voices to tails.
        p2 = player.enqueue_start(
            asset, loop_request('a', loop_end=480, fade_out_ms=5.0))
        p3 = player.enqueue_start(
            asset, loop_request('a', loop_end=480, fade_out_ms=5.0))
        player.render_at(0, 48)
        self.assertEqual(player.status()['voices'], 2)
        player.enqueue_stop_all()
        all_l, _ = player.render_at(0, 480)
        self.assertEqual(player.status()['voices'], 0)
        self.assertEqual(player.status()['tails'], 0)
        self.assertAlmostEqual(float(all_l[0]), 1.0, places=6)
        self.assertEqual(float(all_l[479]), 0.0)
        self.assertEqual(player.status()['started'], 3)
        self.assertEqual(player.status()['stopped'], 3)

    def test_stop_before_render_has_no_tail_and_stop_all_same_block(self):
        asset = const_asset(480, 0.5)
        player = WaveformPlayer(max_voices=4)
        p1 = player.enqueue_start(asset, loop_request('a', loop_end=480))
        player.enqueue_stop(p1)
        self.assertIsNone(player.render_at(0, 48))
        status = player.status()
        self.assertEqual(status['started'], 1)
        self.assertEqual(status['stopped'], 1)
        self.assertEqual(status['tails'], 0)
        self.assertEqual(status['voices'], 0)

        p2 = player.enqueue_start(asset, loop_request('a', loop_end=480))
        p3 = player.enqueue_start(asset, loop_request('a', loop_end=480))
        player.render_at(0, 48)
        player.enqueue_stop_all()
        player.render_at(0, 48)
        self.assertEqual(player.status()['voices'], 0)
        self.assertEqual(player.status()['tails'], 2)


class AssetSafetyTests(unittest.TestCase):
    def test_asset_preparation_rejects_non_finite_and_out_of_range(self):
        player = WaveformPlayer()
        req = WaveformRequest(asset_id='a')
        bad_cases = (
            ('float32_3e38', np.array([3e38, 0.0], np.float32)),
            ('float64_3e38', np.array([3e38, 0.0], np.float64)),
            ('float64_1e39', np.array([1e39, 0.0], np.float64)),
            ('pos_inf', np.array([np.inf, 0.0], np.float64)),
            ('neg_inf', np.array([-np.inf, 0.0], np.float64)),
            ('nan', np.array([np.nan, 0.0], np.float64)),
            ('above_one', np.array([1.0001, 0.0], np.float64)),
            ('below_minus_one', np.array([-1.0001, 0.0], np.float64)),
        )
        for name, values in bad_cases:
            asset = types.SimpleNamespace(
                left=values, right=values.copy(), frames=2, rate=48000,
                asset_id='a', variant='default', sha256='0' * 64)
            with self.subTest(name=name):
                with self.assertRaises(WaveformError) as ctx:
                    player.enqueue_start(asset, req)
                self.assertEqual(ctx.exception.code, 'waveform_invalid_asset')
        # Exact [-1, 1] boundaries remain valid.
        values = np.zeros(480, np.float64)
        values[0] = -1.0
        values[1] = 1.0
        asset = types.SimpleNamespace(
            left=values, right=values.copy(), frames=480, rate=48000,
            asset_id='a', variant='default', sha256='0' * 64)
        player2 = WaveformPlayer()
        player2.enqueue_start(asset, req)
        left, right = player2.render_at(0, 480)
        self.assertAlmostEqual(float(left[0]), -1.0, places=6)
        self.assertAlmostEqual(float(left[1]), 1.0, places=6)
        self.assertAlmostEqual(float(right[0]), -1.0, places=6)
        self.assertAlmostEqual(float(right[1]), 1.0, places=6)

    def test_render_float32_cast_overflow_is_safe_and_clears_state(self):
        for huge in (3e38, 1e39, float('inf'), float('nan')):
            player = WaveformPlayer()
            asset = const_asset(480)
            player.enqueue_start(
                asset, loop_request('a', loop_end=480))
            injected = (
                np.full(48, huge, dtype=np.float64),
                np.full(48, huge, dtype=np.float64), 48, False)
            with self.subTest(huge=huge):
                with mock.patch.object(
                        wf, '_render_playback_block',
                        return_value=injected):
                    self.assertIsNone(player.render_at(0, 48))
                status = player.status()
                self.assertEqual(status['errors'], 1)
                self.assertEqual(status['voices'], 0)
                self.assertEqual(status['tails'], 0)
                # The player recovers safely on the next valid command.
                player.enqueue_start(
                    asset, loop_request('a', loop_end=480))
                out_l, out_r = player.render_at(0, 48)
                self.assertTrue(np.isfinite(out_l).all())
                self.assertTrue(np.isfinite(out_r).all())
                self.assertTrue(np.all(np.abs(out_l) <= 1.0 + 1e-6))


class AllocationGuardTests(unittest.TestCase):
    def _start_eight_loop_voices(self):
        asset = ramp_asset(960)
        request = WaveformRequest(
            asset_id='a', loop=True, loop_start_frame=0,
            loop_end_frame=960, fade_in_ms=5.0, fade_out_ms=5.0,
            intensity=0.7, pan=-0.25)
        player = WaveformPlayer(max_voices=MAX_VOICES)
        for _ in range(4):
            player.enqueue_start(asset, request)
            player.enqueue_start(asset, request)
            player.render_at(0, 1)
        self.assertEqual(player.status()['voices'], 8)
        return player

    def test_steady_state_eight_voices_do_not_allocate_buffers(self):
        player = self._start_eight_loop_voices()
        warm = player.render_at(0, 480)
        self.assertEqual(warm[0].shape, (480,))
        del warm
        gc.collect()
        with mock.patch(
                'numpy.zeros', side_effect=AssertionError('zeros alloc')), \
                mock.patch(
                    'numpy.empty', side_effect=AssertionError('empty alloc')), \
                mock.patch(
                    'numpy.arange', side_effect=AssertionError('arange alloc')):
            for block in (480, 48, 100, 480):
                with self.subTest(block=block):
                    out_l, out_r = player.render_at(0, block)
                    self.assertEqual(out_l.shape, (block,))
                    self.assertEqual(out_r.shape, (block,))
                    self.assertEqual(out_l.dtype, np.float32)
                    self.assertEqual(out_r.dtype, np.float32)
                    self.assertTrue(np.isfinite(out_l).all())
                    self.assertTrue(np.isfinite(out_r).all())
                    del out_l, out_r
                    gc.collect()
        self.assertEqual(player.status()['voices'], 8)
        self.assertEqual(player.status()['errors'], 0)

    def test_idle_path_does_not_allocate_buffers(self):
        player = WaveformPlayer()
        self.assertIsNone(player.render_at(0, 480))
        gc.collect()
        with mock.patch(
                'numpy.zeros', side_effect=AssertionError('zeros alloc')), \
                mock.patch(
                    'numpy.empty', side_effect=AssertionError('empty alloc')), \
                mock.patch(
                    'numpy.arange', side_effect=AssertionError('arange alloc')):
            for _ in range(100):
                self.assertIsNone(player.render_at(0, 480))
        self.assertEqual(player.status()['voices'], 0)
        self.assertEqual(player.status()['errors'], 0)

    def test_returned_outputs_are_not_overwritten_while_held(self):
        player = WaveformPlayer()
        asset = const_asset(960, 0.5)
        player.enqueue_start(
            asset, loop_request('a', loop_end=480))
        first = player.render_at(0, 16)
        first_l = first[0].copy()
        second = player.render_at(16, 16)
        self.assertFalse(np.shares_memory(first[0], second[0]))
        self.assertFalse(np.shares_memory(first[1], second[1]))
        np.testing.assert_array_equal(first[0], first_l)
        held_slice = first[0][:4]
        del first, second
        gc.collect()
        third = player.render_at(32, 16)
        np.testing.assert_allclose(held_slice, 0.5, atol=1e-7)
        np.testing.assert_allclose(third[0], 0.5, atol=1e-7)


class QueueAndCapsTests(unittest.TestCase):
    def test_start_cap_two_per_block_and_drain_cap_eight(self):
        asset = const_asset(480, 0.2)
        player = WaveformPlayer(max_voices=8)
        for _ in range(10):
            player.enqueue_start(
                asset, loop_request('a', loop_end=480))
        self.assertEqual(player.status()['queued'], 10)
        out = player.render_at(0, 48)
        self.assertIsNotNone(out)
        status = player.status()
        self.assertEqual(status['queued'], 2)
        self.assertEqual(status['voices'], 2)
        self.assertEqual(status['started'], 2)
        self.assertEqual(status['dropped_waveform_starts'], 6)
        self.assertEqual(status['dropped_waveforms'], 6)
        self.assertEqual(status['errors'], 0)
        # Next block drains the remaining 2 commands; both start.
        player.render_at(0, 48)
        status = player.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['voices'], 4)
        self.assertEqual(status['started'], 4)
        self.assertEqual(status['dropped_waveform_starts'], 6)

    def test_drain_cap_eight_independent_of_start_cap_and_stops(self):
        asset = const_asset(480, 0.2)
        player = WaveformPlayer(max_voices=4)
        first = player.enqueue_start(asset, loop_request('a', loop_end=480))
        player.render_at(0, 48)
        self.assertEqual(player.status()['voices'], 1)
        player.enqueue_stop(first)
        player.enqueue_start(asset, loop_request('a', loop_end=480))
        player.enqueue_start(asset, loop_request('a', loop_end=480))
        player.render_at(0, 48)
        status = player.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['voices'], 2)
        self.assertEqual(status['tails'], 1)
        self.assertEqual(status['started'], 3)
        self.assertEqual(status['stopped'], 1)
        self.assertEqual(status['dropped_waveform_starts'], 0)

        # Pure drain cap: 10 stop commands, only 8 drained per block.
        drain_player = WaveformPlayer()
        for _ in range(10):
            drain_player.enqueue_stop(123)
        self.assertEqual(drain_player.status()['queued'], 10)
        self.assertIsNone(drain_player.render_at(0, 1))
        self.assertEqual(drain_player.status()['queued'], 2)
        self.assertIsNone(drain_player.render_at(0, 1))
        self.assertEqual(drain_player.status()['queued'], 0)
        self.assertEqual(drain_player.status()['errors'], 0)

    def test_queue_full_rejects_without_eviction(self):
        player = WaveformPlayer()
        for _ in range(QUEUE_CAPACITY):
            player.enqueue_stop(456)
        self.assertEqual(player.status()['queued'], QUEUE_CAPACITY)
        asset = const_asset(480)
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_start(
                asset, loop_request('a', loop_end=480))
        self.assertEqual(ctx.exception.code, 'waveform_queue_full')
        self.assertEqual(player.status()['queue_overflows'], 1)
        self.assertEqual(player.status()['queued'], QUEUE_CAPACITY)
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_stop(1)
        self.assertEqual(ctx.exception.code, 'waveform_queue_full')
        with self.assertRaises(WaveformError) as ctx:
            player.enqueue_stop_all()
        self.assertEqual(ctx.exception.code, 'waveform_queue_full')
        status = player.status()
        self.assertEqual(status['queue_overflows'], 3)
        self.assertEqual(status['queued'], QUEUE_CAPACITY)
        # No eviction: first render drains 8 of the already queued commands.
        player.render_at(0, 1)
        self.assertEqual(player.status()['queued'], QUEUE_CAPACITY - 8)
        # A failed full-queue start must not consume a play_id.
        player.reset()
        played = player.enqueue_start(
            asset, loop_request('a', loop_end=480))
        self.assertEqual(played, 1)

    def test_concurrent_enqueue_and_render_no_deadlock_or_raise(self):
        player = WaveformPlayer(max_voices=4)
        asset = const_asset(480)
        errors = []

        def producer():
            try:
                for i in range(120):
                    try:
                        player.enqueue_start(
                            asset, loop_request(
                                'a', loop_end=480,
                                priority=i % 11))
                    except WaveformError as exc:
                        if exc.code != 'waveform_queue_full':
                            raise
                    if i % 5 == 0:
                        try:
                            player.enqueue_stop(i + 1)
                        except WaveformError as exc:
                            if exc.code != 'waveform_queue_full':
                                raise
            except Exception as exc:  # pragma: no cover - probe
                errors.append(exc)

        thread = threading.Thread(target=producer)
        thread.start()
        for i in range(150):
            out = player.render_at(i * 48, 48)
            if out is not None:
                left, right = out
                if left.shape != (48,) or right.shape != (48,):
                    errors.append(AssertionError('bad shape'))
                    break
                if not (np.isfinite(left).all()
                        and np.isfinite(right).all()):
                    errors.append(AssertionError('non-finite'))
                    break
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        status = player.status()
        self.assertEqual(set(status), STATUS_KEYS)
        self.assertGreaterEqual(status['started'], 1)


class TailOverflowAndPriorityEdgeTests(unittest.TestCase):
    def test_tail_fifo_drops_oldest_and_counters(self):
        asset = const_asset(480, 0.3)
        player = WaveformPlayer(max_voices=1)
        # Repeatedly preempt within frames so all five tails stay alive; the
        # fifth tail overflows MAX_PREEMPT_TAILS=4 and evicts oldest p1.
        play_ids = []
        for priority in range(6):
            pid = player.enqueue_start(
                asset, loop_request('a', loop_end=480, priority=priority))
            play_ids.append(pid)
            player.render_at(0, 1)
            expected_tails = min(priority, MAX_PREEMPT_TAILS)
            self.assertEqual(
                len(player._tails), expected_tails)
        self.assertEqual(
            [t.play_id for t in player._tails], play_ids[1:5])
        status = player.status()
        self.assertEqual(status['dropped_tails'], 1)
        self.assertEqual(status['dropped_waveforms'], 1)
        self.assertEqual(len(player._voices), 1)
        self.assertEqual(player._voices[0].play_id, play_ids[5])

    def test_status_playing_includes_tails(self):
        asset = const_asset(480, 0.5)
        player = WaveformPlayer(max_voices=1)
        player.enqueue_start(
            asset, loop_request('a', loop_end=480, priority=1))
        player.render_at(0, 10)
        player.enqueue_start(
            asset, loop_request('a', loop_end=480, priority=2))
        player.render_at(0, 10)
        status = player.status()
        self.assertEqual(status['voices'], 1)
        self.assertEqual(status['tails'], 1)
        self.assertEqual(status['playing'], 2)


if __name__ == '__main__':
    unittest.main()
