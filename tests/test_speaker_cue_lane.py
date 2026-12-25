"""Tests for SpeakerCueLane (P1-08, ADR-0014 section 5)."""
import gc
import os
import sys
import threading
import time
import unittest
from unittest import mock

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.speaker_sync import (  # noqa: E402
    DEFAULT_FADE_FRAMES,
    DEFAULT_QUEUE_CAPACITY,
    MAX_CUE_FRAMES,
    MAX_DELAY_FRAMES,
    SPEAKER_CUE_STATUS_FIELDS,
    SpeakerCueLane,
    SpeakerSyncError,
    TOTAL_CUE_FRAMES,
)

EXPECTED_STATUS_FIELDS = (
    'cue_enabled', 'sync_enabled', 'sync_target', 'sync_side',
    'sync_noop_no_cue', 'queued', 'playing', 'total_frames',
    'cancelled_queued', 'cancelled_playing', 'late_cues',
    'delay_clamped',
)


def make_lane(**kwargs):
    kwargs.setdefault('cue_enabled', True)
    return SpeakerCueLane(**kwargs)


def render_copy(lane, start_sample, n):
    left, right = lane.render_at(start_sample, n)
    return left.copy(), right.copy()


def fade_out_ramp(fade_frames=240):
    return (
        1.0 - np.arange(1, fade_frames + 1, dtype=np.float64) / fade_frames
    ).astype(np.float32)


def fade_in_ramp(fade_frames=240):
    return (
        np.arange(1, fade_frames + 1, dtype=np.float64) / fade_frames
    ).astype(np.float32)


class SpeakerCueLaneValidationTests(unittest.TestCase):
    def test_defaults_constants_and_exact_status_fields(self):
        lane = SpeakerCueLane()
        self.assertEqual(MAX_CUE_FRAMES, 96000)
        self.assertEqual(TOTAL_CUE_FRAMES, 480000)
        self.assertEqual(MAX_DELAY_FRAMES, 9600)
        self.assertEqual(DEFAULT_QUEUE_CAPACITY, 64)
        self.assertEqual(DEFAULT_FADE_FRAMES, 240)
        self.assertEqual(SPEAKER_CUE_STATUS_FIELDS, EXPECTED_STATUS_FIELDS)
        status = lane.status()
        self.assertEqual(tuple(status.keys()), EXPECTED_STATUS_FIELDS)
        self.assertEqual(len(status), 12)
        self.assertFalse(status['cue_enabled'])
        self.assertFalse(status['sync_enabled'])
        self.assertEqual(status['sync_target'], 'none')
        self.assertEqual(status['sync_side'], 'none')
        self.assertFalse(status['sync_noop_no_cue'])
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(status['cancelled_queued'], 0)
        self.assertEqual(status['cancelled_playing'], 0)
        self.assertEqual(status['late_cues'], 0)
        self.assertFalse(status['delay_clamped'])
        # status returns a new dict each call.
        status['queued'] = 99
        self.assertEqual(lane.status()['queued'], 0)

    def test_configure_disabled_on_fresh_lane_does_not_start_fade(self):
        lane = SpeakerCueLane()
        lane.configure(cue_enabled=False)
        lane.configure(cue_enabled=True)
        lane.enqueue(
            np.ones(100, np.float32), np.ones(100, np.float32))
        out_l, _ = render_copy(lane, 0, 100)
        np.testing.assert_allclose(out_l, 1.0, atol=1e-7)

    def test_configure_updates_state_without_touching_counters(self):
        lane = make_lane()
        lane.enqueue(np.ones(10, np.float32), np.ones(10, np.float32))
        before = lane.status()
        lane.configure(
            sync_enabled=True, sync_target='speaker', sync_side='speaker',
            sync_noop_no_cue=True, delay_clamped=True)
        after = lane.status()
        self.assertTrue(after['sync_enabled'])
        self.assertEqual(after['sync_target'], 'speaker')
        self.assertEqual(after['sync_side'], 'speaker')
        self.assertTrue(after['sync_noop_no_cue'])
        self.assertTrue(after['delay_clamped'])
        for key in ('queued', 'playing', 'total_frames',
                    'cancelled_queued', 'cancelled_playing', 'late_cues'):
            self.assertEqual(after[key], before[key], key)
        lane.configure(cue_enabled=True, sync_enabled=False,
                       sync_target='none', sync_side='none',
                       sync_noop_no_cue=False, delay_clamped=False)
        after2 = lane.status()
        self.assertTrue(after2['cue_enabled'])
        self.assertFalse(after2['sync_enabled'])
        self.assertEqual(after2['queued'], 1)
        with self.assertRaises(SpeakerSyncError):
            lane.configure(sync_target='auto')
        with self.assertRaises(SpeakerSyncError):
            lane.configure(sync_side='nope')

    def test_tokens_start_at_one_and_are_never_reused(self):
        lane = make_lane(max_cue_frames=4, total_frames=100)
        tokens = []
        for _ in range(3):
            tokens.append(lane.enqueue(
                np.ones(1, np.float32), np.ones(1, np.float32),
                start_sample=1000))
        self.assertEqual(tokens, [1, 2, 3])
        lane.clear_now()
        tok4 = lane.enqueue(
            np.ones(1, np.float32), np.ones(1, np.float32), start_sample=1000)
        self.assertEqual(tok4, 4)
        lane.reset()
        tok5 = lane.enqueue(
            np.ones(1, np.float32), np.ones(1, np.float32), start_sample=1000)
        self.assertEqual(tok5, 5)
        # Rejected enqueues do not consume a token.
        with self.assertRaises(SpeakerSyncError):
            lane.enqueue(np.ones(2, np.float32), np.ones(2, np.float32),
                         gain=-1.0)
        tok6 = lane.enqueue(
            np.ones(1, np.float32), np.ones(1, np.float32), start_sample=1000)
        self.assertEqual(tok6, 6)

    def test_dtype_support_and_int16_scaling(self):
        lane = make_lane()
        l16 = np.array([-32768, -1, 0, 16384, 32767], dtype=np.int16)
        r16 = np.array([32767, 16384, 0, -1, -32768], dtype=np.int16)
        lane.enqueue(l16, r16)
        out_l, out_r = render_copy(lane, 0, 5)
        self.assertEqual(out_l.dtype, np.float32)
        self.assertEqual(out_r.dtype, np.float32)
        np.testing.assert_allclose(
            out_l, l16.astype(np.float32) / np.float32(32768.0), atol=0)
        np.testing.assert_allclose(
            out_r, r16.astype(np.float32) / np.float32(32768.0), atol=0)
        lane.enqueue(
            np.array([0.25, -0.5], dtype=np.float32),
            np.array([0.5, -0.25], dtype=np.float32))
        out_l, _ = render_copy(lane, 0, 2)
        np.testing.assert_allclose(out_l, [0.25, -0.5], atol=1e-7)
        lane.enqueue(
            np.array([0.125, 0.25], dtype=np.float64),
            np.array([-0.125, -0.25], dtype=np.float64))
        out_l, _ = render_copy(lane, 0, 2)
        np.testing.assert_allclose(out_l, [0.125, 0.25], atol=1e-7)

    def test_invalid_samples_dtypes_and_shapes_rejected(self):
        lane = make_lane()
        good = np.ones(4, np.float32)
        for bad in (
                np.ones(4, np.int32), np.ones(4, np.int8),
                np.ones(4, np.float16), np.array(['a'] * 4)):
            with self.assertRaises(SpeakerSyncError) as ctx:
                lane.enqueue(bad, good)
            self.assertEqual(ctx.exception.code, 'speaker_cue_invalid_dtype')
        with self.assertRaises(SpeakerSyncError):
            lane.enqueue(np.ones((2, 2), np.float32), good)
        with self.assertRaises(SpeakerSyncError):
            lane.enqueue(good, np.ones(3, np.float32))
        with self.assertRaises(SpeakerSyncError):
            lane.enqueue(np.empty(0, np.float32), np.empty(0, np.float32))
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)

    def test_non_finite_samples_rejected(self):
        lane = make_lane()
        good = np.ones(4, np.float32)
        for dtype in (np.float32, np.float64):
            for bad_value in (np.nan, np.inf, -np.inf):
                bad = np.ones(4, dtype=dtype)
                bad[2] = bad_value
                with self.assertRaises(SpeakerSyncError) as ctx:
                    lane.enqueue(bad, good)
                self.assertEqual(
                    ctx.exception.code, 'speaker_cue_non_finite')
                with self.assertRaises(SpeakerSyncError) as ctx:
                    lane.enqueue(good, bad)
                self.assertEqual(
                    ctx.exception.code, 'speaker_cue_non_finite')
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)

    def test_gain_validation_and_application(self):
        lane = make_lane()
        for bad in (-0.01, 4.01, float('nan'), float('inf'), True, 'x'):
            with self.assertRaises(SpeakerSyncError) as ctx:
                lane.enqueue(
                    np.ones(2, np.float32), np.ones(2, np.float32),
                    gain=bad)
            self.assertEqual(ctx.exception.code, 'speaker_cue_invalid_gain')
        tok0 = lane.enqueue(
            np.ones(2, np.float32), np.ones(2, np.float32), gain=0.0)
        self.assertEqual(tok0, 1)
        out_l, out_r = render_copy(lane, 0, 2)
        np.testing.assert_array_equal(out_l, np.zeros(2, np.float32))
        np.testing.assert_array_equal(out_r, np.zeros(2, np.float32))
        tok4 = lane.enqueue(
            np.full(2, 0.5, np.float32), np.full(2, 0.25, np.float32),
            gain=4.0)
        self.assertEqual(tok4, 2)
        out_l, out_r = render_copy(lane, 0, 2)
        np.testing.assert_allclose(out_l, [2.0, 2.0], atol=1e-6)
        np.testing.assert_allclose(out_r, [1.0, 1.0], atol=1e-6)

    def test_start_sample_and_delay_validation(self):
        lane = make_lane(max_cue_frames=4, total_frames=100)
        good = np.ones(1, np.float32)
        for bad in (-1, 1.5, True, '0'):
            with self.assertRaises(SpeakerSyncError) as ctx:
                lane.enqueue(good, good, start_sample=bad)
            self.assertEqual(ctx.exception.code, 'speaker_cue_invalid_start')
        for bad in (-1, 9601, 1.5, True):
            with self.assertRaises(SpeakerSyncError) as ctx:
                lane.enqueue(good, good, delay_frames=bad)
            self.assertEqual(ctx.exception.code, 'speaker_cue_invalid_delay')
        self.assertEqual(lane.status()['queued'], 0)
        # Boundaries 0 and 9600 are accepted.
        lane.enqueue(good, good, start_sample=0, delay_frames=0)
        lane.enqueue(good, good, start_sample=0, delay_frames=9600)
        self.assertEqual(lane.status()['queued'], 2)

    def test_length_boundaries_and_too_long(self):
        # Default single-cue limit 96000 frames.
        lane = make_lane()
        n = MAX_CUE_FRAMES
        tok = lane.enqueue(
            np.zeros(n, np.float32), np.zeros(n, np.float32),
            start_sample=100000)
        self.assertEqual(tok, 1)
        self.assertEqual(lane.status()['total_frames'], n)
        with self.assertRaises(SpeakerSyncError) as ctx:
            lane.enqueue(
                np.zeros(n + 1, np.float32),
                np.zeros(n + 1, np.float32))
        self.assertEqual(ctx.exception.code, 'speaker_cue_too_long')
        self.assertEqual(lane.status()['queued'], 1)
        self.assertEqual(lane.status()['total_frames'], n)
        # Small custom limit also enforces the same code.
        small = make_lane(max_cue_frames=8, total_frames=100)
        small.enqueue(np.ones(8, np.float32), np.ones(8, np.float32))
        with self.assertRaises(SpeakerSyncError) as ctx:
            small.enqueue(np.ones(9, np.float32), np.ones(9, np.float32))
        self.assertEqual(ctx.exception.code, 'speaker_cue_too_long')

    def test_memory_capacity_rejects_without_eviction(self):
        lane = make_lane(
            max_cue_frames=20, total_frames=20, queue_capacity=10)
        tok1 = lane.enqueue(
            np.ones(10, np.float32), np.ones(10, np.float32))
        tok2 = lane.enqueue(
            np.full(10, 2.0, np.float32), np.full(10, 2.0, np.float32))
        self.assertEqual((tok1, tok2), (1, 2))
        with self.assertRaises(SpeakerSyncError) as ctx:
            lane.enqueue(np.ones(1, np.float32), np.ones(1, np.float32))
        self.assertEqual(ctx.exception.code, 'speaker_cue_memory_full')
        status = lane.status()
        self.assertEqual(status['queued'], 2)
        self.assertEqual(status['total_frames'], 20)
        # The rejected enqueue did not consume a token; both cues remain.
        lane.cancel(tok1)
        out_l, _ = render_copy(lane, 0, 480)
        np.testing.assert_allclose(out_l[:10], 2.0, atol=1e-6)
        self.assertEqual(float(np.max(np.abs(out_l[10:]))), 0.0)
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(status['cancelled_queued'], 1)
        tok3 = lane.enqueue(np.ones(20, np.float32),
                            np.ones(20, np.float32))
        self.assertEqual(tok3, 3)

    def test_queue_capacity_rejects_without_eviction(self):
        lane = make_lane(
            max_cue_frames=4, total_frames=100, queue_capacity=4)
        good = np.ones(1, np.float32)
        tokens = []
        for _ in range(4):
            tokens.append(lane.enqueue(good, good, start_sample=1000))
        self.assertEqual(tokens, [1, 2, 3, 4])
        with self.assertRaises(SpeakerSyncError) as ctx:
            lane.enqueue(good, good)
        self.assertEqual(ctx.exception.code, 'speaker_cue_queue_full')
        status = lane.status()
        self.assertEqual(status['queued'], 4)
        self.assertEqual(status['total_frames'], 4)
        # cancel also needs a command slot.
        with self.assertRaises(SpeakerSyncError) as ctx:
            lane.cancel(tokens[0])
        self.assertEqual(ctx.exception.code, 'speaker_cue_queue_full')
        self.assertEqual(lane.status()['queued'], 4)
        # Draining frees command capacity without evicting cues.
        render_copy(lane, 0, 480)
        self.assertEqual(lane.status()['queued'], 4)
        self.assertTrue(lane.cancel(tokens[0]))
        render_copy(lane, 480, 480)
        status = lane.status()
        self.assertEqual(status['queued'], 3)
        self.assertEqual(status['total_frames'], 3)
        self.assertEqual(status['cancelled_queued'], 1)

    def test_default_queue_capacity_64(self):
        lane = make_lane(max_cue_frames=2, total_frames=1000)
        good = np.ones(1, np.float32)
        for _ in range(DEFAULT_QUEUE_CAPACITY):
            lane.enqueue(good, good, start_sample=10000)
        with self.assertRaises(SpeakerSyncError) as ctx:
            lane.enqueue(good, good)
        self.assertEqual(ctx.exception.code, 'speaker_cue_queue_full')
        self.assertEqual(
            lane.status()['queued'], DEFAULT_QUEUE_CAPACITY)

    def test_render_argument_validation(self):
        lane = make_lane()
        for bad_start in (1.5, True, '0'):
            with self.assertRaises(SpeakerSyncError):
                lane.render_at(bad_start, 480)
        for bad_n in (0, -1, 1.5, True):
            with self.assertRaises(SpeakerSyncError):
                lane.render_at(0, bad_n)


class SpeakerCueLaneWorkStateTests(unittest.TestCase):
    def test_has_work_tracks_enqueue_playing_finish_clear_and_cancel(self):
        lane = make_lane()
        self.assertEqual(tuple(lane.status().keys()), EXPECTED_STATUS_FIELDS)
        self.assertEqual(len(lane.status()), 12)
        self.assertFalse(lane.has_work())

        # Queued cue counts as work; finishing it in one block clears it.
        lane.enqueue(np.ones(10, np.float32), np.ones(10, np.float32))
        self.assertTrue(lane.has_work())
        render_copy(lane, 0, 480)
        self.assertFalse(lane.has_work())
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['playing'], 0)

        # Playing cue counts until its last frame renders.
        lane.enqueue(np.ones(4800, np.float32), np.ones(4800, np.float32))
        self.assertTrue(lane.has_work())
        render_copy(lane, 480, 480)
        self.assertEqual(lane.status()['playing'], 1)
        self.assertTrue(lane.has_work())
        render_copy(lane, 960, 4800)
        self.assertFalse(lane.has_work())
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertEqual(tuple(lane.status().keys()), EXPECTED_STATUS_FIELDS)

        # clear_now drops both queued and playing work.
        lane.enqueue(np.ones(4800, np.float32), np.ones(4800, np.float32))
        render_copy(lane, 6000, 480)
        self.assertEqual(lane.status()['playing'], 1)
        self.assertTrue(lane.has_work())
        lane.clear_now()
        self.assertFalse(lane.has_work())
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertEqual(len(lane.status()), 12)

        # Cancelling a queued cue keeps work until the cancel drains.
        tok = lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32),
            start_sample=10000)
        self.assertTrue(lane.cancel(tok))
        self.assertTrue(lane.has_work())
        render_copy(lane, 10000, 480)
        self.assertFalse(lane.has_work())
        status = lane.status()
        self.assertEqual(status['cancelled_queued'], 1)
        self.assertEqual(status['queued'], 0)
        self.assertEqual(tuple(status.keys()), EXPECTED_STATUS_FIELDS)

        # Cancelling a playing cue keeps work until its fade-out completes.
        tok = lane.enqueue(np.ones(4800, np.float32), np.ones(4800, np.float32))
        render_copy(lane, 20000, 480)
        self.assertEqual(lane.status()['playing'], 1)
        self.assertTrue(lane.has_work())
        self.assertTrue(lane.cancel(tok))
        self.assertTrue(lane.has_work())
        render_copy(lane, 20480, DEFAULT_FADE_FRAMES)
        self.assertFalse(lane.has_work())
        status = lane.status()
        self.assertEqual(status['cancelled_playing'], 1)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(tuple(status.keys()), EXPECTED_STATUS_FIELDS)

    def test_prepare_enqueue_has_no_side_effects_until_commit(self):
        lane = make_lane()
        prepared = lane.prepare_enqueue(
            np.full(100, 0.5, np.float32),
            np.full(100, -0.25, np.float32),
            gain=2.0, delay_frames=10)
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertFalse(lane.has_work())

        token = lane.enqueue_prepared(prepared)
        self.assertEqual(token, 1)
        self.assertEqual(lane.status()['queued'], 1)
        self.assertTrue(lane.has_work())
        out_l, out_r = render_copy(lane, 1000, 50)
        np.testing.assert_allclose(out_l[:10], 0.0, atol=1e-7)
        np.testing.assert_allclose(out_l[10:50], 1.0, atol=1e-6)
        np.testing.assert_allclose(out_r[10:50], -0.5, atol=1e-6)
        self.assertEqual(lane.status()['playing'], 1)
        self.assertEqual(lane.status()['total_frames'], 100)

        with self.assertRaises(SpeakerSyncError) as ctx:
            lane.prepare_enqueue(
                np.array([np.nan], np.float32), np.ones(1, np.float32))
        self.assertEqual(ctx.exception.code, 'speaker_cue_non_finite')
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['total_frames'], 100)

    def test_enqueue_prepared_capacity_rejections_consume_no_token(self):
        lane = make_lane(
            max_cue_frames=20, total_frames=20, queue_capacity=10)
        first = lane.prepare_enqueue(
            np.ones(10, np.float32), np.ones(10, np.float32))
        second = lane.prepare_enqueue(
            np.full(10, 2.0, np.float32), np.full(10, 2.0, np.float32))
        extra = lane.prepare_enqueue(
            np.ones(1, np.float32), np.ones(1, np.float32))
        self.assertEqual(lane.enqueue_prepared(first), 1)
        self.assertEqual(lane.enqueue_prepared(second), 2)
        with self.assertRaises(SpeakerSyncError) as ctx:
            lane.enqueue_prepared(extra)
        self.assertEqual(ctx.exception.code, 'speaker_cue_memory_full')
        self.assertEqual(lane.status()['queued'], 2)
        self.assertEqual(lane.status()['total_frames'], 20)
        lane.cancel(1)
        render_copy(lane, 0, 480)
        self.assertEqual(lane.enqueue_prepared(extra), 3)


class SpeakerCueLaneRenderTests(unittest.TestCase):
    def test_default_disabled_returns_zero_without_processing(self):
        lane = SpeakerCueLane()
        tok = lane.enqueue(
            np.ones(10, np.float32), np.ones(10, np.float32))
        self.assertEqual(tok, 1)
        out_l, out_r = render_copy(lane, 0, 48)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        self.assertEqual(float(np.max(np.abs(out_r))), 0.0)
        self.assertEqual(lane.status()['queued'], 1)
        lane.configure(cue_enabled=True)
        out_l, _ = render_copy(lane, 0, 48)
        np.testing.assert_allclose(out_l[:10], 1.0, atol=1e-7)
        self.assertEqual(float(np.max(np.abs(out_l[10:]))), 0.0)

    def test_start_none_resolves_at_block_start_plus_delay(self):
        lane = make_lane()
        lane.enqueue(
            np.full(100, 0.5, np.float32),
            np.full(100, -0.5, np.float32))
        out_l, out_r = render_copy(lane, 1000, 480)
        np.testing.assert_allclose(out_l[:100], 0.5, atol=1e-7)
        np.testing.assert_allclose(out_r[:100], -0.5, atol=1e-7)
        self.assertEqual(float(np.max(np.abs(out_l[100:]))), 0.0)

        lane.enqueue(
            np.full(100, 0.25, np.float32),
            np.full(100, 0.125, np.float32), delay_frames=48)
        out_l, _ = render_copy(lane, 2000, 480)
        self.assertEqual(float(np.max(np.abs(out_l[:48]))), 0.0)
        np.testing.assert_allclose(out_l[48:148], 0.25, atol=1e-7)
        self.assertEqual(float(np.max(np.abs(out_l[148:]))), 0.0)

    def test_explicit_start_inside_block_offsets_and_crosses_blocks(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(600, np.float32), np.ones(600, np.float32),
            start_sample=1000, delay_frames=0)
        out_l, _ = render_copy(lane, 0, 480)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        self.assertEqual(lane.status()['queued'], 1)
        out_l, _ = render_copy(lane, 960, 480)
        # Starts at block offset 40 and continues to end of block.
        self.assertEqual(float(np.max(np.abs(out_l[:40]))), 0.0)
        np.testing.assert_allclose(out_l[40:], 1.0, atol=1e-7)
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 1)
        self.assertEqual(status['total_frames'], 600)
        out_l, _ = render_copy(lane, 1440, 480)
        np.testing.assert_allclose(out_l[:160], 1.0, atol=1e-7)
        self.assertEqual(float(np.max(np.abs(out_l[160:]))), 0.0)
        status = lane.status()
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)

    def test_late_explicit_cue_is_dropped_and_counted(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(10, np.float32), np.ones(10, np.float32),
            start_sample=0)
        out_l, _ = render_copy(lane, 480, 480)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        status = lane.status()
        self.assertEqual(status['late_cues'], 1)
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        # A future cue delivered before its due time, then clock jumps past it.
        lane.enqueue(
            np.ones(10, np.float32), np.ones(10, np.float32),
            start_sample=100)
        render_copy(lane, 0, 48)
        self.assertEqual(lane.status()['queued'], 1)
        out_l, _ = render_copy(lane, 500, 48)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        self.assertEqual(lane.status()['late_cues'], 2)
        self.assertEqual(lane.status()['queued'], 0)

    def test_delay_frames_9600_resolves_future(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(10, np.float32), np.ones(10, np.float32),
            start_sample=0, delay_frames=9600)
        out_l, _ = render_copy(lane, 0, 480)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        self.assertEqual(lane.status()['queued'], 1)
        out_l, _ = render_copy(lane, 9600, 480)
        np.testing.assert_allclose(out_l[:10], 1.0, atol=1e-7)
        self.assertEqual(lane.status()['queued'], 0)
        self.assertEqual(lane.status()['playing'], 0)

    def test_additive_mix_without_clipping_or_nan(self):
        lane = make_lane()
        lane.enqueue(
            np.full(100, 0.75, np.float32),
            np.full(100, -0.75, np.float32))
        lane.enqueue(
            np.full(100, 0.5, np.float32),
            np.full(100, -0.5, np.float32))
        out_l, out_r = render_copy(lane, 0, 480)
        self.assertEqual(out_l.dtype, np.float32)
        np.testing.assert_allclose(out_l[:100], 1.25, atol=1e-6)
        np.testing.assert_allclose(out_r[:100], -1.25, atol=1e-6)
        self.assertFalse(np.any(~np.isfinite(out_l)))
        self.assertFalse(np.any(~np.isfinite(out_r)))

    def test_render_drains_at_most_four_commands_per_block(self):
        lane = make_lane()
        values = [0.1, 0.2, 0.3, 0.4, 0.5]
        for value in values:
            lane.enqueue(
                np.full(1000, value, np.float32),
                np.full(1000, value, np.float32))
        status = lane.status()
        self.assertEqual(status['queued'], 5)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 5000)
        out_l, _ = render_copy(lane, 0, 480)
        np.testing.assert_allclose(out_l, 1.0, atol=1e-6)
        status = lane.status()
        self.assertEqual(status['playing'], 4)
        self.assertEqual(status['queued'], 1)
        out_l, _ = render_copy(lane, 480, 480)
        np.testing.assert_allclose(out_l, 1.5, atol=1e-6)
        status = lane.status()
        self.assertEqual(status['playing'], 5)
        self.assertEqual(status['queued'], 0)

    def test_status_queued_playing_total_frames_semantics(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(600, np.float32), np.ones(600, np.float32))
        status = lane.status()
        self.assertEqual((status['queued'], status['playing'],
                          status['total_frames']), (1, 0, 600))
        render_copy(lane, 0, 100)
        status = lane.status()
        self.assertEqual((status['queued'], status['playing'],
                          status['total_frames']), (0, 1, 600))
        render_copy(lane, 100, 200)
        status = lane.status()
        self.assertEqual((status['queued'], status['playing'],
                          status['total_frames']), (0, 1, 600))
        render_copy(lane, 300, 400)
        status = lane.status()
        self.assertEqual((status['queued'], status['playing'],
                          status['total_frames']), (0, 0, 0))

    def test_cancel_playing_fades_out_over_5ms(self):
        lane = make_lane()
        tok = lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        render_copy(lane, 0, 480)
        self.assertEqual(lane.status()['playing'], 1)
        self.assertTrue(lane.cancel(tok))
        self.assertFalse(lane.cancel(tok))
        status = lane.status()
        self.assertEqual(status['playing'], 1)
        self.assertEqual(status['cancelled_playing'], 0)
        out_l, out_r = render_copy(lane, 480, 480)
        expected = np.zeros(480, dtype=np.float32)
        expected[:240] = fade_out_ramp(240)
        np.testing.assert_allclose(out_l, expected, atol=1e-6)
        np.testing.assert_allclose(out_r, expected, atol=1e-6)
        status = lane.status()
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(status['cancelled_playing'], 1)
        self.assertFalse(lane.cancel(tok))
        self.assertEqual(lane.status()['cancelled_playing'], 1)

    def test_cancel_playing_fade_continues_across_short_blocks(self):
        lane = make_lane(fade_frames=240)
        tok = lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        render_copy(lane, 0, 48)
        self.assertTrue(lane.cancel(tok))
        chunks = []
        start = 48
        for _ in range(5):
            out_l, _ = render_copy(lane, start, 48)
            chunks.append(out_l)
            start += 48
        full = np.concatenate(chunks)
        np.testing.assert_allclose(full, fade_out_ramp(240), atol=1e-6)
        status = lane.status()
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['cancelled_playing'], 1)

    def test_cancel_queued_removes_without_fade(self):
        lane = make_lane()
        tok = lane.enqueue(
            np.ones(100, np.float32), np.ones(100, np.float32),
            start_sample=1000)
        render_copy(lane, 0, 480)
        self.assertEqual(lane.status()['queued'], 1)
        self.assertTrue(lane.cancel(tok))
        out_l, _ = render_copy(lane, 480, 480)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(status['cancelled_queued'], 1)

    def test_cancel_staged_before_drain_counts_queued_cancel(self):
        lane = make_lane()
        tok = lane.enqueue(
            np.ones(100, np.float32), np.ones(100, np.float32))
        self.assertTrue(lane.cancel(tok))
        self.assertFalse(lane.cancel(tok))
        out_l, _ = render_copy(lane, 0, 480)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(status['cancelled_queued'], 1)

    def test_cancel_unknown_and_finished_is_false_idempotent(self):
        lane = make_lane()
        self.assertFalse(lane.cancel(0))
        self.assertFalse(lane.cancel(999))
        self.assertFalse(lane.cancel('1'))
        self.assertFalse(lane.cancel(True))
        tok = lane.enqueue(
            np.ones(10, np.float32), np.ones(10, np.float32))
        render_copy(lane, 0, 480)
        self.assertFalse(lane.cancel(tok))
        self.assertEqual(lane.status()['cancelled_queued'], 0)
        self.assertEqual(lane.status()['cancelled_playing'], 0)


class SpeakerCueLanePauseAndConcurrencyTests(unittest.TestCase):
    def test_pause_clear_fades_out_then_clears_queue_and_activity(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        render_copy(lane, 0, 480)
        self.assertEqual(lane.status()['playing'], 1)
        lane.pause_clear()
        chunks = []
        start = 480
        for size in (48, 100, 92):
            out_l, out_r = render_copy(lane, start, size)
            chunks.append(out_l)
            np.testing.assert_allclose(out_r, out_l, atol=1e-6)
            start += size
        full = np.concatenate(chunks)
        np.testing.assert_allclose(full, fade_out_ramp(240), atol=1e-6)
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(status['cancelled_playing'], 0)
        # Remains paused/cleared: renders zero, does not resurrect cues.
        out_l, _ = render_copy(lane, start, 480)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        self.assertEqual(lane.status()['total_frames'], 0)

    def test_pause_clear_clears_waiting_queued_cues(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(100, np.float32), np.ones(100, np.float32),
            start_sample=100000)
        lane.pause_clear()
        out_l, _ = render_copy(lane, 0, 240)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)

    def test_resume_after_pause_applies_5ms_fade_in(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        render_copy(lane, 0, 480)
        lane.pause_clear()
        render_copy(lane, 480, 240)
        self.assertEqual(lane.status()['total_frames'], 0)
        lane.configure(cue_enabled=True)
        lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        out_l, out_r = render_copy(lane, 720, 480)
        expected = np.ones(480, dtype=np.float32)
        expected[:240] = fade_in_ramp(240)
        np.testing.assert_allclose(out_l, expected, atol=1e-6)
        np.testing.assert_allclose(out_r, expected, atol=1e-6)
        self.assertEqual(lane.status()['playing'], 1)

    def test_set_enabled_false_fades_clears_and_true_fades_in(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        render_copy(lane, 0, 480)
        lane.set_enabled(False)
        out_l, _ = render_copy(lane, 480, 240)
        np.testing.assert_allclose(out_l, fade_out_ramp(240), atol=1e-6)
        self.assertEqual(lane.status()['total_frames'], 0)
        lane.set_enabled(True)
        lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        out_l, _ = render_copy(lane, 720, 480)
        expected = np.ones(480, dtype=np.float32)
        expected[:240] = fade_in_ramp(240)
        np.testing.assert_allclose(out_l, expected, atol=1e-6)

    def test_resume_drops_late_due_cue(self):
        lane = make_lane()
        lane.pause_clear()
        # Commands remain staged while paused; resume resolves them against
        # the current block and drops any due before the block start.
        lane.enqueue(
            np.ones(100, np.float32), np.ones(100, np.float32),
            start_sample=50)
        lane.configure(cue_enabled=True)
        out_l, _ = render_copy(lane, 500, 480)
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['late_cues'], 1)
        self.assertEqual(status['total_frames'], 0)

    def test_clear_now_and_reset_counters_keep_tokens_and_flags(self):
        lane = make_lane()
        lane.configure(
            sync_enabled=True, sync_target='haptic', sync_side='haptic',
            sync_noop_no_cue=False, delay_clamped=True)
        tok1 = lane.enqueue(
            np.ones(10, np.float32), np.ones(10, np.float32))
        lane.cancel(tok1)
        render_copy(lane, 0, 480)
        tok2 = lane.enqueue(
            np.ones(10, np.float32), np.ones(10, np.float32),
            start_sample=0)
        render_copy(lane, 480, 480)
        status = lane.status()
        self.assertEqual(status['cancelled_queued'], 1)
        self.assertEqual(status['late_cues'], 1)
        self.assertTrue(status['delay_clamped'])
        lane.clear_now()
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(status['cancelled_queued'], 1)
        self.assertEqual(status['late_cues'], 1)
        self.assertTrue(status['delay_clamped'])
        self.assertEqual(status['sync_target'], 'haptic')
        tok3 = lane.enqueue(
            np.ones(1, np.float32), np.ones(1, np.float32),
            start_sample=10000)
        self.assertEqual(tok3, 3)
        lane.reset()
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(status['cancelled_queued'], 0)
        self.assertEqual(status['cancelled_playing'], 0)
        self.assertEqual(status['late_cues'], 0)
        self.assertTrue(status['delay_clamped'])
        self.assertEqual(status['sync_target'], 'haptic')
        tok4 = lane.enqueue(
            np.ones(1, np.float32), np.ones(1, np.float32),
            start_sample=10000)
        self.assertEqual(tok4, 4)

    def test_render_does_not_hold_lock_during_mix(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        entered = threading.Event()
        release = threading.Event()
        original = lane._render_mix

        def blocking_mix(entries, n, fade_in_pos):
            entered.set()
            release.wait(2.0)
            return original(entries, n, fade_in_pos)

        lane._render_mix = blocking_mix
        result = {}

        def run_render():
            result['out'] = lane.render_at(0, 480)

        thread = threading.Thread(target=run_render)
        thread.start()
        try:
            self.assertTrue(entered.wait(1.0))
            start = time.monotonic()
            status = lane.status()
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 0.5)
            self.assertEqual(status['queued'], 1)
            # Control-plane mutation succeeds while the audio mix is blocked.
            lane.configure(sync_enabled=True, sync_target='speaker',
                           sync_side='speaker')
            lane.enqueue(
                np.ones(10, np.float32), np.ones(10, np.float32),
                start_sample=500)
            self.assertEqual(lane.status()['queued'], 2)
        finally:
            release.set()
            thread.join(2.0)
        self.assertFalse(thread.is_alive())
        out_l, _ = result['out']
        np.testing.assert_allclose(out_l, 1.0, atol=1e-6)
        self.assertEqual(lane.status()['playing'], 1)

    def test_clear_now_during_render_discards_stale_snapshot(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        entered = threading.Event()
        release = threading.Event()
        original = lane._render_mix

        def blocking_mix(entries, n, fade_in_pos):
            entered.set()
            release.wait(2.0)
            return original(entries, n, fade_in_pos)

        lane._render_mix = blocking_mix
        result = {}

        def run_render():
            result['out'] = lane.render_at(0, 480)

        thread = threading.Thread(target=run_render)
        thread.start()
        try:
            self.assertTrue(entered.wait(1.0))
            lane.clear_now()
            self.assertEqual(lane.status()['total_frames'], 0)
        finally:
            release.set()
            thread.join(2.0)
        self.assertFalse(thread.is_alive())
        out_l, out_r = result['out']
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        self.assertEqual(float(np.max(np.abs(out_r))), 0.0)
        status = lane.status()
        self.assertEqual(status['queued'], 0)
        self.assertEqual(status['playing'], 0)
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(status['late_cues'], 0)
        self.assertEqual(status['cancelled_playing'], 0)

    def test_clear_now_during_paused_render_discards_stale_snapshot(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        render_copy(lane, 0, 48)
        lane.pause_clear()
        entered = threading.Event()
        release = threading.Event()
        original = lane._render_paused_mix

        def blocking_mix(entries, n, active_frames, pause_pos):
            entered.set()
            release.wait(2.0)
            return original(entries, n, active_frames, pause_pos)

        lane._render_paused_mix = blocking_mix
        result = {}

        def run_render():
            result['out'] = lane.render_at(48, 48)

        thread = threading.Thread(target=run_render)
        thread.start()
        try:
            self.assertTrue(entered.wait(1.0))
            lane.clear_now()
        finally:
            release.set()
            thread.join(2.0)
        self.assertFalse(thread.is_alive())
        out_l, _ = result['out']
        self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
        status = lane.status()
        self.assertEqual(status['total_frames'], 0)
        self.assertEqual(status['playing'], 0)

    def test_returned_output_views_are_not_overwritten_while_held(self):
        lane = make_lane()
        lane.enqueue(
            np.full(4000, 0.5, np.float32),
            np.full(4000, -0.25, np.float32))
        first = lane.render_at(0, 16)
        first_l = first[0].copy()
        second = lane.render_at(16, 16)
        self.assertFalse(np.shares_memory(first[0], second[0]))
        np.testing.assert_array_equal(first[0], first_l)
        # A slice of a returned view also keeps its backing buffer alive.
        held_slice = first[0][:4]
        del first, second
        gc.collect()
        third = lane.render_at(32, 16)
        np.testing.assert_allclose(held_slice, 0.5, atol=1e-7)
        np.testing.assert_allclose(third[0], 0.5, atol=1e-7)

    def test_prepare_enqueue_does_not_take_lane_state_lock(self):
        lane = make_lane()
        lane._lock.acquire()
        done = threading.Event()
        result = {}

        def run_prepare():
            result['prepared'] = lane.prepare_enqueue(
                np.ones(10, np.float32), np.ones(10, np.float32))
            done.set()

        thread = threading.Thread(target=run_prepare)
        thread.start()
        try:
            self.assertTrue(done.wait(1.0))
        finally:
            lane._lock.release()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        token = lane.enqueue_prepared(result['prepared'])
        self.assertEqual(token, 1)
        self.assertEqual(lane.status()['queued'], 1)

    def test_render_has_no_numpy_buffer_allocation_in_steady_state(self):
        lane = make_lane()
        lane.enqueue(
            np.ones(4800, np.float32), np.ones(4800, np.float32))
        out = lane.render_at(0, 480)
        del out
        gc.collect()
        with mock.patch(
                'numpy.zeros', side_effect=AssertionError('zeros alloc')), \
                mock.patch(
                    'numpy.empty', side_effect=AssertionError('empty alloc')):
            out_l, out_r = lane.render_at(480, 480)
            np.testing.assert_allclose(out_l, 1.0, atol=1e-6)
            np.testing.assert_allclose(out_r, 1.0, atol=1e-6)
            del out_l, out_r
            gc.collect()
            # Cancel fade path uses the preallocated scratch buffer too.
            tok = lane.enqueue(
                np.ones(4800, np.float32), np.ones(4800, np.float32))
            lane.cancel(tok)
            out_l, out_r = lane.render_at(960, 480)
            self.assertEqual(out_l.shape, (480,))
            del out_l, out_r
            gc.collect()
            lane.pause_clear()
            out_l, out_r = lane.render_at(1440, 480)
            self.assertEqual(out_l.shape, (480,))
            self.assertGreater(float(np.max(np.abs(out_l))), 0.0)
            del out_l, out_r
            gc.collect()
            out_l, out_r = lane.render_at(1920, 480)
            self.assertEqual(float(np.max(np.abs(out_l))), 0.0)
            del out_l, out_r


if __name__ == '__main__':
    unittest.main()
