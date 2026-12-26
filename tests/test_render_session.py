"""RenderSession generation-state and deferred-cleanup ownership tests."""
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.haptic_output_stage import HapticOutputStage  # noqa: E402
from ds5.render_session import (  # noqa: E402
    ConfigPort,
    GenerationSnapshot,
    GenerationState,
    RenderSession,
    TransitionResult,
    UNSET,
)
from ds5.speaker_stream import create_speaker_cue_lane  # noqa: E402
from ds5.speaker_sync import HapticDelayRing, SpeakerSyncError  # noqa: E402


class _Lane:
    def __init__(self, events=None, name='lane'):
        self.events = events if events is not None else []
        self.name = name
        self.clears = 0

    def clear_now(self):
        self.clears += 1
        self.events.append(self.name)


class _Stage:
    def __init__(self, events=None, name='stage'):
        self.events = events if events is not None else []
        self.name = name
        self.clears = 0

    def clear_now(self):
        self.clears += 1
        self.events.append(self.name)


class _Bus:
    def __init__(self, events=None, name='bus', fail=None):
        self.events = events if events is not None else []
        self.name = name
        self.fail = fail
        self.resets = 0
        self.clear_sources = []

    def reset(self, *args, **kwargs):
        if self.fail == 'value':
            raise ValueError('reset failed')
        if self.fail == 'type' and args:
            raise TypeError('no positional arg')
        self.resets += 1
        self.clear_sources.append(kwargs.get('clear_sources'))
        self.events.append(self.name)


class _Player:
    def __init__(self, events=None, name='player'):
        self.events = events if events is not None else []
        self.name = name
        self.resets = 0

    def reset(self):
        self.resets += 1
        self.events.append(self.name)


class _Library:
    def __init__(self, events=None, name='library'):
        self.events = events if events is not None else []
        self.name = name
        self.closes = 0

    def close(self):
        self.closes += 1
        self.events.append(self.name)


class _Mixer:
    def __init__(self):
        self.clears = 0
        self.fail = False

    def clear(self):
        self.clears += 1
        if self.fail:
            raise RuntimeError('clear failed')


def _resource_set(events=None):
    return (
        _Lane(events, 'lane'),
        _Stage(events, 'stage'),
        _Bus(events, 'bus'),
        _Player(events, 'player'),
        _Library(events, 'library'),
    )


def _snapshot(token, *, events=None):
    lane, stage, bus, player, library = _resource_set(events)
    return GenerationSnapshot(
        token, output_stage=stage, cue_lane=lane, sync_plan=None,
        uses_bt_bridge=False, cue_wake=False, haptic_bus=bus,
        waveform_player=player, waveform_player_attached=True,
        waveform_library=library)


def _session(initial=None, *, clock=None, mixer=None):
    clock_ref = [clock]
    mixer_ref = [mixer]
    session = RenderSession(
        clock_provider=lambda: clock_ref[0],
        mixer_provider=lambda: mixer_ref[0],
    )
    if initial is not None:
        session.initialize(initial)
    return session, clock_ref, mixer_ref


class GenerationSnapshotTests(unittest.TestCase):
    def test_legacy_fields_aliases_and_repr(self):
        lane, stage, bus, player, library = _resource_set()
        snap = GenerationSnapshot(
            7, output_stage=stage, cue_lane=lane, sync_plan='plan',
            uses_bt_bridge=1, cue_wake=1, haptic_bus=bus,
            waveform_player=player, waveform_player_attached=1,
            waveform_library=library, waveform_library_error='err',
            waveform_library_message='msg', waveform_library_key='key')
        self.assertEqual(snap.token, 7)
        self.assertIs(snap.output_stage, stage)
        self.assertIs(snap.cue_lane, lane)
        self.assertEqual(snap.sync_plan, 'plan')
        self.assertTrue(snap.uses_bt_bridge)
        self.assertTrue(snap.cue_wake)
        self.assertIs(snap.haptic_bus, bus)
        self.assertIs(snap.waveform_player, player)
        self.assertTrue(snap.waveform_player_attached)
        self.assertIs(snap.waveform_library, library)
        self.assertEqual(snap.waveform_library_error, 'err')
        self.assertEqual(snap.waveform_library_message, 'msg')
        self.assertEqual(snap.waveform_library_key, 'key')
        # Compatibility aliases used by the RenderSession contract.
        self.assertTrue(snap.attached)
        self.assertIs(snap.library, library)
        snap.attached = False
        snap.library = None
        self.assertFalse(snap.waveform_player_attached)
        self.assertIsNone(snap.waveform_library)
        self.assertIn('GenerationSnapshot token=7', repr(snap))

    def test_mixed_runtime_and_legacy_waveform_fields_are_rejected(self):
        _lane, _stage, bus, player, library = _resource_set()
        runtime = types.SimpleNamespace()
        cases = (
            {'haptic_bus': bus},
            {'waveform_player': player},
            {'waveform_player_attached': True},
            {'waveform_library': library},
            {'waveform_library_error': 'err'},
            {'waveform_library_message': 'msg'},
            {'waveform_library_key': 'key'},
        )
        for kwargs in cases:
            with self.subTest(fields=tuple(kwargs)):
                with self.assertRaises(ValueError) as caught:
                    GenerationSnapshot(1, waveform_runtime=runtime, **kwargs)
                message = str(caught.exception)
                self.assertIn('waveform_runtime', message)
                self.assertIn(next(iter(kwargs)), message)

    def test_generation_state_view(self):
        snap = _snapshot(3)
        state = GenerationState(3, snap, out='out')
        self.assertEqual(state.token, 3)
        self.assertIs(state.snapshot, snap)
        self.assertEqual(state.out, 'out')
        self.assertIs(state.output_stage, snap.output_stage)
        self.assertIs(state.cue_lane, snap.cue_lane)
        self.assertIs(state.haptic_bus, snap.haptic_bus)
        self.assertIs(state.waveform_player, snap.waveform_player)
        self.assertTrue(state.attached)
        self.assertIs(state.library, snap.waveform_library)
        self.assertIn('GenerationState token=3', repr(state))

    def test_token_value_accepts_snapshot_and_raw_token(self):
        snap = GenerationSnapshot(5)
        self.assertEqual(RenderSession.token_value(snap), 5)
        self.assertEqual(RenderSession.token_value(11), 11)
        self.assertIsNone(RenderSession.token_value(None))

    def test_coordinator_binding_drives_compat_views(self):
        from ds5.speaker_stream import (
            SpeakerStreamCoordinator,
            StaticStreamModeSource,
        )
        coord = SpeakerStreamCoordinator(
            io_lock=threading.RLock(),
            config_port=_BlockConfig({'speaker_cue_enabled': True}),
            mode_source=StaticStreamModeSource(
                'IDLE', uses_bt_bridge=True, bridge_present=True))
        coord.set_mode('IDLE', uses_bt_bridge=True)
        snap = GenerationSnapshot(
            3, uses_bt_bridge=False, cue_wake=False,
            speaker_coordinator=coord)
        coord.bind_generation(3, lane=None, uses_bt_bridge=True, wake=True)
        self.assertTrue(snap.uses_bt_bridge)
        self.assertTrue(snap.cue_wake)
        coord.set_mode('HAPTICS', uses_bt_bridge=False)
        self.assertFalse(snap.uses_bt_bridge)
        snap.cue_wake = False
        self.assertFalse(coord.cue_wake)
        self.assertFalse(snap.cue_wake)
        # Rebinding to a newer token clears the old generation's wake view.
        coord.bind_generation(4, lane=None, uses_bt_bridge=True, wake=False)
        self.assertFalse(snap.cue_wake)
        self.assertFalse(snap.uses_bt_bridge)
        # Standalone snapshots keep their legacy mutable compatibility fields.
        free = GenerationSnapshot(5, uses_bt_bridge=1, cue_wake=1)
        self.assertTrue(free.uses_bt_bridge)
        self.assertTrue(free.cue_wake)
        free.cue_wake = False
        free.uses_bt_bridge = False
        self.assertFalse(free.cue_wake)
        self.assertFalse(free.uses_bt_bridge)


class TokenLedgerTests(unittest.TestCase):
    def test_initialize_current_and_monotonic_transitions(self):
        events = []
        initial = _snapshot(0, events=events)
        clock = object()
        mixer = _Mixer()
        session, clock_ref, mixer_ref = _session(
            initial, clock=clock, mixer=mixer)
        self.assertEqual(session.current_token(), 0)
        self.assertIs(session.current(), initial)
        self.assertIs(session.stored_snapshot(), initial)
        self.assertIs(session.out, None)
        self.assertTrue(session.is_current(0))
        self.assertTrue(session.is_current(initial))
        self.assertTrue(session.is_current(None))
        self.assertFalse(session.is_current(1))
        self.assertFalse(session.is_current(GenerationSnapshot(1)))

        out1 = object()
        stage1, lane1 = _Stage(), _Lane()
        bus1, player1 = _Bus(), _Player()
        state = session.current_state()
        self.assertEqual(state.token, 0)
        self.assertIs(state.out, None)
        token1, old_gen1, got_clock, got_mixer = session.publish(
            stage1, lane1, 'plan1', True, out1,
            haptic_bus=bus1, waveform_player=player1,
            waveform_attached=True)
        self.assertEqual(token1, 1)
        self.assertIs(old_gen1, initial)
        self.assertIs(got_clock, clock)
        self.assertIs(got_mixer, mixer)
        self.assertIs(session.out, out1)
        self.assertEqual(session.current_token(), 1)
        current1 = session.current()
        self.assertEqual(current1.token, 1)
        self.assertIs(current1.output_stage, stage1)
        self.assertIs(current1.cue_lane, lane1)
        self.assertEqual(current1.sync_plan, 'plan1')
        self.assertTrue(current1.uses_bt_bridge)
        self.assertIs(current1.haptic_bus, bus1)
        self.assertIs(current1.waveform_player, player1)
        self.assertTrue(current1.waveform_player_attached)
        self.assertIsNot(current1, initial)
        self.assertFalse(session.is_current(initial))
        self.assertFalse(session.is_current(0))
        # The retired initial generation was fully cleared while the current
        # generation kept its resources untouched.
        self.assertEqual(initial.cue_wake, False)
        self.assertEqual(events, ['lane', 'stage', 'library', 'bus'])
        self.assertEqual((stage1.clears, lane1.clears, bus1.resets,
                          player1.resets), (0, 0, 0, 0))

        # invalidate(clear_objects=False) bumps token, blanks the snapshot,
        # keeps the output, and leaves the old objects untouched.
        recovered = session.invalidate(clear_objects=False)
        self.assertIs(recovered, current1)
        self.assertEqual(recovered.cue_wake, False)
        self.assertEqual(session.current_token(), 2)
        self.assertIs(session.out, out1)
        blank = session.current()
        self.assertEqual(blank.token, 2)
        self.assertIsNone(blank.output_stage)
        self.assertIsNone(blank.cue_lane)
        self.assertIsNone(blank.haptic_bus)
        self.assertIsNone(blank.waveform_player)
        self.assertEqual((stage1.clears, lane1.clears), (0, 0))

        # invalidate(clear_objects=True) clears the retired generation.
        out2 = object()
        session.publish(None, None, None, False, out2)
        token3 = session.current_token()
        self.assertEqual(token3, 3)
        cleared = session.invalidate(clear_objects=True)
        self.assertEqual(cleared.token, 3)
        self.assertEqual(session.current_token(), 4)
        self.assertIs(session.out, out2)
        self.assertIsNone(session.current().output_stage)

        # teardown and drop_output continue the same monotonic ledger.
        out3 = object()
        current = session.current()
        current.haptic_bus = _Bus()
        session.out = out3
        teardown = session.teardown()
        self.assertIsInstance(teardown, TransitionResult)
        self.assertTrue(teardown.acquired)
        self.assertEqual(teardown.token, 5)
        self.assertIs(teardown.out, out3)
        self.assertIs(teardown.old_generation, current)
        self.assertIs(session.out, None)
        self.assertEqual(session.current_token(), 5)
        self.assertIsNone(session.current().haptic_bus)

        out4 = object()
        session.out = out4
        dropped = session.drop_output()
        self.assertEqual(dropped.token, 6)
        self.assertIs(dropped.out, out4)
        self.assertIs(session.out, None)
        self.assertEqual(session.current_token(), 6)
        tokens = [0, token1, 2, token3, 4, teardown.token, dropped.token]
        self.assertEqual(tokens, sorted(tokens))
        self.assertEqual(len(set(tokens)), len(tokens))

    def test_stale_token_isolation(self):
        session, _clock_ref, mixer_ref = _session(_snapshot(0))
        mixer_ref[0] = None
        token1, old1, _clock, _mixer = session.publish(
            _Stage(), _Lane(), None, False, object())
        self.assertEqual(token1, 1)
        gen1 = session.current()
        self.assertFalse(session.is_current(old1))
        self.assertTrue(session.is_current(gen1))
        token2 = session.current_token()
        session.invalidate(clear_objects=False)
        self.assertGreater(session.current_token(), token2)
        self.assertFalse(session.is_current(gen1))
        self.assertFalse(session.is_current(gen1.token))
        self.assertFalse(session.is_current(token1))
        gen2 = session.current()
        self.assertTrue(session.is_current(gen2))
        self.assertIsNot(gen2, gen1)
        self.assertIsNone(gen2.cue_lane)
        self.assertIsNone(gen2.output_stage)
        # Direct token override invalidates the stored snapshot view without
        # touching object state (legacy token override semantics).
        session.set_token(99)
        self.assertFalse(session.is_current(gen2))
        fallback = session.current()
        self.assertEqual(fallback.token, 99)
        self.assertIsNot(fallback, gen2)
        self.assertIs(session.stored_snapshot(), gen2)


class DeferredCleanupTests(unittest.TestCase):
    def test_publish_timeout_defers_old_cleanup_until_process_lock_released(
            self):
        events = []
        initial = _snapshot(0, events=events)
        session, _clock_ref, mixer_ref = _session(initial)
        mixer_ref[0] = None
        held = threading.Event()
        release = threading.Event()

        def hold_process_lock():
            self.assertTrue(session.audio_process_lock.acquire(timeout=1.0))
            held.set()
            release.wait(2.0)
            session.audio_process_lock.release()

        holder = threading.Thread(target=hold_process_lock, daemon=True)
        holder.start()
        self.assertTrue(held.wait(1.0))
        try:
            new_events = []
            lane2, stage2, bus2, player2, library2 = _resource_set(
                new_events)
            out2 = object()
            token, old_gen, _clock, _mixer = session.publish(
                stage2, lane2, None, False, out2,
                haptic_bus=bus2, waveform_player=player2,
                waveform_attached=True)
            self.assertEqual(token, 1)
            self.assertIs(old_gen, initial)
            self.assertIs(session.out, out2)
            # Timeout path: retired resources stay intact while the old block
            # still owns the process lock.
            self.assertEqual(events, [])
            self.assertEqual(initial.cue_lane.clears, 0)
            self.assertEqual(initial.haptic_bus.resets, 0)
            self.assertEqual(
                session.pending_cleanup_snapshot()['retired_generations'],
                [initial])
            self.assertFalse(session.drain_deferred(timeout=0.0))
            self.assertEqual(events, [])
            self.assertEqual(
                session.pending_cleanup_snapshot()['retired_generations'],
                [initial])
        finally:
            release.set()
            holder.join(2.0)
        self.assertFalse(holder.is_alive())
        self.assertTrue(session.drain_deferred(timeout=0.1))
        self.assertEqual(events, ['lane', 'stage', 'library', 'bus'])
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)
        self.assertFalse(session.pending_cleanup_snapshot()['has_pending'])
        # New generation resources were never touched by the deferred drain.
        self.assertEqual(new_events, [])
        self.assertEqual((lane2.clears, stage2.clears, bus2.resets,
                          player2.resets, library2.closes), (0, 0, 0, 0, 0))
        self.assertEqual(session.current_token(), 1)
        self.assertIs(session.current().haptic_bus, bus2)

    def test_retired_generation_cleanup_path_and_current_guard(self):
        events = []
        initial = _snapshot(0, events=events)
        session, _clock_ref, mixer_ref = _session(initial)
        mixer_ref[0] = None
        # Retiring the current generation is ignored: the current object is
        # never queued or cleared by deferred cleanup, and its coordinator
        # binding/cue authorization stays intact.
        coord = session.speaker_coordinator
        session.retire_generation(initial)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)
        self.assertEqual(coord.current_token, 0)
        self.assertIs(coord.binding_view().lane, initial.cue_lane)
        decision = coord.authorize_block(0, basic_playable=True)
        self.assertFalse(decision.stale)
        self.assertIs(decision.lane, initial.cue_lane)
        self.assertTrue(session.drain_deferred(timeout=0.0))
        self.assertEqual(events, [])
        self.assertEqual(initial.cue_lane.clears, 0)

        old = _snapshot(0, events=events)
        session.retire_generation(old)
        session.retire_generation(old)  # dedup by identity
        # A same-token retro-queued snapshot must never drop the live binding
        # belonging to the current generation either.
        self.assertEqual(coord.current_token, 0)
        self.assertIs(coord.binding_view().lane, initial.cue_lane)
        snapshot = session.pending_cleanup_snapshot()
        self.assertEqual(snapshot['retired_generations'], [old])
        self.assertEqual(snapshot['total'], 1)
        self.assertTrue(session.drain_deferred(timeout=0.0))
        self.assertEqual(events, ['lane', 'stage', 'library', 'bus'])
        self.assertEqual(old.cue_lane.clears, 1)
        self.assertEqual(old.output_stage.clears, 1)
        self.assertEqual(old.waveform_library.closes, 1)
        self.assertEqual(old.haptic_bus.resets, 1)
        self.assertEqual(old.waveform_player.resets, 0)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)

    def test_retire_old_generation_clears_only_old_coordinator_binding(self):
        session, _clock_ref, mixer_ref = _session(_snapshot(0))
        mixer_ref[0] = None
        initial = session.current()
        coord = session.speaker_coordinator
        session.publish(None, None, None, True, object())
        self.assertEqual(coord.current_token, 1)
        # Simulate a lingering binding left on the retired token.
        coord.bind_generation(
            0, lane=initial.cue_lane, uses_bt_bridge=True, wake=True)
        self.assertEqual(coord.current_token, 0)
        self.assertTrue(coord.cue_wake)
        session.retire_generation(initial)
        self.assertIsNone(coord.current_token)
        self.assertFalse(coord.cue_wake)
        self.assertFalse(initial.cue_wake)

    def test_publish_rejects_mixed_runtime_and_legacy_waveform_resources(self):
        events = []
        initial = _snapshot(0, events=events)
        session, _clock_ref, mixer_ref = _session(initial)
        mixer_ref[0] = None

        class _Runtime:
            def __init__(self):
                self.releases = 0

            def release(self):
                self.releases += 1

        runtime = _Runtime()
        bus = _Bus(events)
        with self.assertRaises(ValueError) as caught:
            session.publish(
                None, None, None, False, object(),
                haptic_bus=bus, waveform_runtime=runtime)
        self.assertIn('haptic_bus', str(caught.exception))
        # Failed publish is transactional: token, output, and legacy objects
        # are untouched and nothing was queued for cleanup.
        self.assertEqual(session.current_token(), 0)
        self.assertIs(session.current(), initial)
        self.assertIsNone(session.out)
        self.assertEqual(events, [])
        self.assertEqual(runtime.releases, 0)
        self.assertEqual(bus.resets, 0)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)

        # Mutating a snapshot after construction is also rejected at
        # initialize time without disturbing the installed generation.
        mutated = GenerationSnapshot(5, haptic_bus=bus)
        mutated.waveform_runtime = runtime
        with self.assertRaises(ValueError):
            session.initialize(mutated)
        self.assertEqual(session.current_token(), 0)
        self.assertIs(session.current(), initial)
        self.assertEqual(events, [])

        # If a mixed snapshot is retired anyway, cleanup releases both the
        # runtime and the shadowed legacy resources instead of leaking them.
        retired_events = []
        retired_bus = _Bus(retired_events)
        retired_player = _Player(retired_events)
        retired_library = _Library(retired_events)
        mixed = GenerationSnapshot(
            7, haptic_bus=retired_bus, waveform_player=retired_player,
            waveform_library=retired_library)
        mixed.waveform_runtime = runtime
        session.retire_generation(mixed)
        self.assertTrue(session.drain_deferred(timeout=0.0))
        self.assertEqual(runtime.releases, 1)
        self.assertEqual(retired_library.closes, 1)
        self.assertEqual(retired_bus.resets, 1)
        self.assertEqual(retired_bus.clear_sources, [True])
        self.assertEqual(retired_player.resets, 0)

    def test_retired_same_token_snapshot_keeps_active_coordinator_wake(self):
        from ds5.speaker_stream import (
            SpeakerStreamCoordinator, StaticStreamModeSource)
        values = {
            'speaker_cue_enabled': True,
            'speaker_sync_enabled': False,
        }
        config_port = ConfigPort(lambda: values)
        coord = SpeakerStreamCoordinator(
            io_lock=threading.RLock(),
            config_port=config_port,
            mode_source=StaticStreamModeSource(
                'IDLE', uses_bt_bridge=True, bridge_present=True))
        coord.set_mode('IDLE', uses_bt_bridge=True)
        session = RenderSession(
            config_port=config_port, speaker_coordinator=coord)
        initial = GenerationSnapshot(0, uses_bt_bridge=True)
        session.initialize(initial)
        token = coord.schedule_cue(
            np.full(1440, 0.5, np.float32),
            np.full(1440, 0.25, np.float32))
        self.assertEqual(token, 1)
        self.assertTrue(coord.cue_wake)
        self.assertTrue(initial.cue_wake)
        self.assertTrue(initial.cue_lane.has_work())

        # A retro/retired snapshot sharing the active token (and linked to
        # the same coordinator) must never clear the live binding wake when
        # its objects are cleaned up.
        old = GenerationSnapshot(
            0, uses_bt_bridge=True, cue_wake=True,
            speaker_coordinator=coord)
        session.retire_generation(old)
        self.assertEqual(coord.current_token, 0)
        self.assertIs(coord.binding_view().lane, initial.cue_lane)
        self.assertTrue(session.drain_deferred(timeout=0.0))
        self.assertFalse(old._cue_wake)

        self.assertTrue(coord.cue_wake)
        self.assertTrue(initial.cue_wake)
        decision = coord.authorize_block(0, basic_playable=True)
        self.assertTrue(decision.active)
        self.assertTrue(decision.wake)
        result = coord.apply_cue(decision, 0, 48)
        self.assertTrue(result.active)
        self.assertFalse(result.paused)
        self.assertIsNotNone(result.left)
        self.assertEqual(initial.cue_lane.status()['playing'], 1)
        self.assertTrue(initial.cue_lane.has_work())

    def test_waveform_cleanup_path_and_current_resource_guard(self):
        events = []
        initial = _snapshot(0, events=events)
        session, _clock_ref, mixer_ref = _session(initial)
        mixer_ref[0] = None
        old_bus = _Bus(events, 'old_bus')
        old_player = _Player(events, 'old_player')
        old_library = _Library(events, 'old_library')
        session.defer_waveform_cleanup(old_bus, old_player, old_library)
        # A deferred resource still owned by the current generation must not
        # be released by a drain.
        session.defer_waveform_cleanup(
            initial.haptic_bus, initial.waveform_player,
            initial.waveform_library)
        snapshot = session.pending_cleanup_snapshot()
        self.assertEqual(snapshot['pending_waveform_cleanup'], [
            (old_bus, old_player, old_library),
            (initial.haptic_bus, initial.waveform_player,
             initial.waveform_library),
        ])
        self.assertTrue(session.drain_deferred(timeout=0.0))
        self.assertEqual(events, ['old_library', 'old_bus'])
        self.assertEqual(old_library.closes, 1)
        self.assertEqual(old_bus.resets, 1)
        self.assertEqual(old_bus.clear_sources, [True])
        self.assertEqual(old_player.resets, 0)
        self.assertEqual(initial.haptic_bus.resets, 0)
        self.assertEqual(initial.waveform_player.resets, 0)
        self.assertEqual(initial.waveform_library.closes, 0)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)

    def test_release_waveform_resource_fallbacks(self):
        # Bus reset without clear_sources kwarg falls back to reset().
        events = []
        bus = _Bus(events, 'bus', fail='type')
        player = _Player(events, 'player')
        RenderSession.release_waveform_resources(bus, player)
        self.assertEqual(bus.resets, 1)
        self.assertEqual(events, ['bus'])
        self.assertEqual(player.resets, 0)
        # A failing/absent bus reset falls back to player reset.
        events.clear()
        bus2 = _Bus(events, 'bus2', fail='value')
        player2 = _Player(events, 'player2')
        RenderSession.release_waveform_resources(bus2, player2)
        self.assertEqual(events, ['player2'])
        self.assertEqual(player2.resets, 1)
        # Library close always runs and exceptions are swallowed.
        class _BadLibrary:
            def close(self):
                raise RuntimeError('close failed')

        RenderSession.release_waveform_resources(
            None, None, _BadLibrary())

    def test_deferred_mixer_token_and_current_mixer_exclusion(self):
        session, _clock_ref, mixer_ref = _session(_snapshot(0), mixer=None)
        token1, _old, _clock, _mixer = session.publish(
            None, None, None, False, object())
        self.assertEqual(token1, 1)
        old_mixer = _Mixer()
        new_mixer = _Mixer()
        session.defer_mixer(old_mixer)
        session.defer_mixer(old_mixer)  # dedup by identity
        session.defer_mixer(None)
        snapshot = session.pending_cleanup_snapshot()
        self.assertEqual(
            snapshot['deferred_mixer_cleanup'], [(1, old_mixer)])
        self.assertEqual(snapshot['total'], 1)
        # Token is bound at registration time, even after later transitions.
        session.invalidate(clear_objects=False)
        self.assertEqual(session.current_token(), 2)
        snapshot = session.pending_cleanup_snapshot()
        self.assertEqual(
            snapshot['deferred_mixer_cleanup'], [(1, old_mixer)])
        # While the deferred mixer is the current session mixer it is skipped
        # (entry dropped, object never cleared).
        mixer_ref[0] = old_mixer
        self.assertTrue(session.drain_deferred(timeout=0.0))
        self.assertEqual(old_mixer.clears, 0)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)
        # Once it is no longer current it is cleared exactly once.
        session.defer_mixer(old_mixer)
        mixer_ref[0] = new_mixer
        self.assertTrue(session.drain_deferred(timeout=0.0))
        self.assertEqual(old_mixer.clears, 1)
        self.assertEqual(new_mixer.clears, 0)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)
        # forget_deferred_mixer removes matching entries without clearing and
        # preserves other queued entries in the single ledger.
        other_mixer = _Mixer()
        keep_mixer = _Mixer()
        session.defer_mixer(other_mixer)
        session.defer_mixer(keep_mixer)
        session.forget_deferred_mixer(other_mixer)
        snapshot = session.pending_cleanup_snapshot()
        self.assertEqual(
            snapshot['deferred_mixer_cleanup'],
            [(session.current_token(), keep_mixer)])
        self.assertTrue(session.drain_deferred(timeout=0.0))
        self.assertEqual(other_mixer.clears, 0)
        self.assertEqual(keep_mixer.clears, 1)
        # Clear exceptions are swallowed by the drain path.
        bad_mixer = _Mixer()
        bad_mixer.fail = True
        mixer_ref[0] = None
        session.defer_mixer(bad_mixer)
        self.assertTrue(session.drain_deferred(timeout=0.0))
        self.assertEqual(bad_mixer.clears, 1)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)

    def test_unified_pending_cleanup_snapshot_is_independent(self):
        events = []
        initial = _snapshot(0, events=events)
        session, _clock_ref, mixer_ref = _session(initial, mixer=None)
        mixer_ref[0] = None
        old_gen = _snapshot(0, events=events)
        session.retire_generation(old_gen)
        bus, player, library = _Bus(), _Player(), _Library()
        session.defer_waveform_cleanup(bus, player, library)
        mixer = _Mixer()
        session.defer_mixer(mixer)
        snapshot = session.pending_cleanup_snapshot()
        self.assertEqual(snapshot['retired_generations'], [old_gen])
        self.assertEqual(
            snapshot['pending_waveform_cleanup'],
            [(bus, player, library)])
        self.assertEqual(
            snapshot['deferred_mixer_cleanup'],
            [(session.current_token(), mixer)])
        self.assertEqual(snapshot['total'], 3)
        self.assertTrue(snapshot['has_pending'])
        # Returned views are copies: mutating them never alters the ledger.
        snapshot['retired_generations'].clear()
        snapshot['pending_waveform_cleanup'].append(('x', None, None))
        snapshot['deferred_mixer_cleanup'].clear()
        again = session.pending_cleanup_snapshot()
        self.assertEqual(again['retired_generations'], [old_gen])
        self.assertEqual(len(again['pending_waveform_cleanup']), 1)
        self.assertEqual(len(again['deferred_mixer_cleanup']), 1)
        self.assertTrue(session.drain_deferred(timeout=0.0))
        empty = session.pending_cleanup_snapshot()
        self.assertEqual(empty['retired_generations'], [])
        self.assertEqual(empty['pending_waveform_cleanup'], [])
        self.assertEqual(empty['deferred_mixer_cleanup'], [])
        self.assertEqual(empty['total'], 0)
        self.assertFalse(empty['has_pending'])
        self.assertEqual(mixer.clears, 1)
        self.assertEqual(library.closes, 1)
        self.assertEqual(old_gen.cue_lane.clears, 1)


class TransitionTests(unittest.TestCase):
    def test_teardown_clears_when_process_lock_available(self):
        events = []
        initial = _snapshot(0, events=events)
        old_mixer = _Mixer()
        out = object()
        session, _clock_ref, mixer_ref = _session(
            initial, mixer=old_mixer)
        session.out = out
        result = session.teardown()
        self.assertTrue(result.acquired)
        self.assertEqual(result.token, 1)
        self.assertIs(result.old_generation, initial)
        self.assertIs(result.old_bus, initial.haptic_bus)
        self.assertIs(result.old_mixer, old_mixer)
        self.assertIs(result.out, out)
        self.assertIs(session.out, None)
        self.assertEqual(session.current_token(), 1)
        current = session.current()
        self.assertEqual(current.token, 1)
        self.assertIsNone(current.output_stage)
        self.assertIsNone(current.cue_lane)
        self.assertIsNone(current.haptic_bus)
        self.assertEqual(events, ['lane', 'stage', 'library', 'bus'])
        self.assertEqual(old_mixer.clears, 1)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)

    def test_teardown_timeout_defers_generation_and_mixer_cleanup(self):
        events = []
        initial = _snapshot(0, events=events)
        old_mixer = _Mixer()
        out = object()
        session, _clock_ref, mixer_ref = _session(
            initial, mixer=old_mixer)
        session.out = out
        held = threading.Event()
        release = threading.Event()

        def hold_process_lock():
            self.assertTrue(session.audio_process_lock.acquire(timeout=1.0))
            held.set()
            release.wait(2.0)
            session.audio_process_lock.release()

        holder = threading.Thread(target=hold_process_lock, daemon=True)
        holder.start()
        self.assertTrue(held.wait(1.0))
        try:
            result = session.teardown()
            self.assertFalse(result.acquired)
            self.assertEqual(result.token, 1)
            self.assertIs(result.out, out)
            self.assertIs(session.out, None)
            self.assertIs(result.old_generation, initial)
            self.assertIs(result.old_generation.cue_lane, initial.cue_lane)
            # Neither old generation resources nor the old mixer were cleared
            # concurrently while the old block still held the process lock.
            self.assertEqual(events, [])
            self.assertEqual(old_mixer.clears, 0)
            snapshot = session.pending_cleanup_snapshot()
            self.assertEqual(snapshot['retired_generations'], [initial])
            self.assertEqual(
                snapshot['deferred_mixer_cleanup'],
                [(1, old_mixer)])
            # While the shared session mixer is still installed it must not
            # be cleared by a drain; detaching it (event-server stop) allows
            # the deferred entry to clear it once the block exits.
            self.assertFalse(session.drain_deferred(timeout=0.0))
        finally:
            mixer_ref[0] = None
            release.set()
            holder.join(2.0)
        self.assertFalse(holder.is_alive())
        self.assertTrue(session.drain_deferred(timeout=0.1))
        self.assertEqual(events, ['lane', 'stage', 'library', 'bus'])
        self.assertEqual(old_mixer.clears, 1)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)

    def test_generation_transitions_reset_legacy_haptic_bus_paused(self):
        session, _clock_ref, mixer_ref = _session(_snapshot(0))
        mixer_ref[0] = None
        session.haptic_bus_paused = True
        session.publish(None, None, None, False, object())
        self.assertFalse(session.haptic_bus_paused)
        session.haptic_bus_paused = True
        session.invalidate(clear_objects=False)
        self.assertFalse(session.haptic_bus_paused)
        session.haptic_bus_paused = True
        session.teardown()
        self.assertFalse(session.haptic_bus_paused)
        session.haptic_bus_paused = True
        session.drop_output()
        self.assertFalse(session.haptic_bus_paused)

    def test_drop_output_expected_mismatch_and_success(self):
        events = []
        initial = _snapshot(0, events=events)
        old_mixer = _Mixer()
        out = object()
        session, _clock_ref, mixer_ref = _session(
            initial, mixer=old_mixer)
        session.out = out
        # Expected mismatch leaves generation, output, and token untouched.
        self.assertIsNone(session.drop_output(expected=object()))
        self.assertEqual(session.current_token(), 0)
        self.assertIs(session.out, out)
        self.assertIs(session.current(), initial)
        self.assertEqual(events, [])
        # Matching expected output drops it and retires the old generation.
        result = session.drop_output(expected=out)
        self.assertTrue(result.acquired)
        self.assertEqual(result.token, 1)
        self.assertIs(result.old_generation, initial)
        self.assertIs(result.out, out)
        self.assertIs(session.out, None)
        self.assertEqual(session.current_token(), 1)
        self.assertIsNone(session.current().output_stage)
        self.assertEqual(events, ['lane', 'stage', 'library', 'bus'])
        # drop_output does not clear the session mixer (historical behavior).
        self.assertEqual(old_mixer.clears, 0)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)

    def test_drop_output_timeout_defers_cleanup_until_block_releases(self):
        events = []
        initial = _snapshot(0, events=events)
        old_mixer = _Mixer()
        out = object()
        session, _clock_ref, mixer_ref = _session(
            initial, mixer=old_mixer)
        session.out = out
        held = threading.Event()
        release = threading.Event()

        def hold_process_lock():
            self.assertTrue(session.audio_process_lock.acquire(timeout=1.0))
            held.set()
            release.wait(2.0)
            session.audio_process_lock.release()

        holder = threading.Thread(target=hold_process_lock, daemon=True)
        holder.start()
        self.assertTrue(held.wait(1.0))
        try:
            result = session.drop_output(expected=out)
            self.assertFalse(result.acquired)
            self.assertEqual(result.token, 1)
            self.assertIs(result.out, out)
            self.assertIs(session.out, None)
            self.assertEqual(events, [])
            self.assertEqual(
                session.pending_cleanup_snapshot()['retired_generations'],
                [initial])
        finally:
            release.set()
            holder.join(2.0)
        self.assertFalse(holder.is_alive())
        self.assertTrue(session.drain_deferred(timeout=0.1))
        self.assertEqual(events, ['lane', 'stage', 'library', 'bus'])
        self.assertEqual(old_mixer.clears, 0)
        self.assertEqual(session.pending_cleanup_snapshot()['total'], 0)


class LockOrderTests(unittest.TestCase):
    def test_drain_does_not_wait_for_process_lock_holding_io_lock(self):
        session, _clock_ref, _mixer_ref = _session(_snapshot(0))
        mixer = _Mixer()
        session.defer_mixer(mixer)
        process_held = threading.Event()
        release_process = threading.Event()

        def hold_process_lock():
            self.assertTrue(session.audio_process_lock.acquire(timeout=1.0))
            process_held.set()
            release_process.wait(2.0)
            session.audio_process_lock.release()

        holder = threading.Thread(target=hold_process_lock, daemon=True)
        holder.start()
        self.assertTrue(process_held.wait(1.0))
        try:
            result = {}

            def drain():
                result['drained'] = session.drain_deferred(timeout=0.05)

            # Hold _audio_io_lock from this thread while the drain runs in
            # another thread.  A correct drain only times out on the process
            # lock and never blocks on this I/O lock first.
            with session.audio_io_lock:
                drainer = threading.Thread(target=drain, daemon=True)
                drainer.start()
                drainer.join(0.5)
                self.assertFalse(drainer.is_alive())
                self.assertFalse(result.get('drained', True))
            self.assertEqual(mixer.clears, 0)
            self.assertTrue(session.has_deferred_cleanup())
        finally:
            release_process.set()
            holder.join(2.0)
        self.assertFalse(holder.is_alive())
        self.assertTrue(session.drain_deferred(timeout=0.1))
        self.assertEqual(mixer.clears, 1)

    def test_drain_acquires_process_lock_before_io_lock(self):
        log = []

        class _Held:
            def __init__(self):
                self.local = threading.local()

            def view(self):
                data = getattr(self.local, 'data', None)
                if data is None:
                    data = {}
                    self.local.data = data
                return data

        held = _Held()

        class _RecordingLock:
            def __init__(self, name):
                self.name = name
                self._lock = threading.RLock()

            def acquire(self, *args, **kwargs):
                before = {key for key, depth in held.view().items()
                          if depth > 0}
                acquired = self._lock.acquire(*args, **kwargs)
                if acquired:
                    data = held.view()
                    data[self.name] = data.get(self.name, 0) + 1
                    log.append(('acquire', self.name, before))
                return acquired

            def release(self):
                self._lock.release()
                data = held.view()
                if data.get(self.name, 0) > 0:
                    data[self.name] -= 1

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, exc_type, exc, tb):
                self.release()
                return False

        io_lock = _RecordingLock('io')
        process_lock = _RecordingLock('process')
        clock = object()
        mixer = _Mixer()
        session = RenderSession(
            audio_io_lock=io_lock,
            audio_process_lock=process_lock,
            clock_provider=lambda: clock,
            mixer_provider=lambda: mixer,
            initial_snapshot=_snapshot(0),
        )
        # Normal publish also follows process -> io.
        session.publish(None, None, None, False, object())
        session.defer_mixer(_Mixer())
        # Drain acquires process first, then io during cleanup.
        start = len(log)
        self.assertTrue(session.drain_deferred(timeout=0.0))
        drain_log = log[start:]
        self.assertTrue(any(
            op == 'acquire' and name == 'process'
            for op, name, _before in drain_log))
        self.assertTrue(any(
            op == 'acquire' and name == 'io' and 'process' in before
            for op, name, before in drain_log))
        # No acquisition ever waits on the process lock while already holding
        # the io lock (which could deadlock a writer holding both).
        violations = [
            entry for entry in log
            if entry[0] == 'acquire'
            and entry[1] == 'process'
            and 'io' in entry[2]
        ]
        self.assertEqual(violations, [])


class EngineDelegateTests(unittest.TestCase):
    def _engine(self):
        from ds5.config import Config
        from ds5.engine import Engine

        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump({}, tmp)
            tmp.close()
            cfg = Config(tmp.name)
        finally:
            os.unlink(tmp.name)
        return Engine(cfg, manage_bridge=False)

    def test_engine_thin_delegates_and_compatibility_proxies(self):
        eng = self._engine()
        session = eng._render_session
        self.assertIsInstance(session, RenderSession)
        self.assertEqual(eng._audio_generation, 0)
        self.assertIsInstance(eng._audio_generation_state,
                              GenerationSnapshot)
        self.assertIs(eng._audio_generation_state,
                      session.stored_snapshot())
        out = types.SimpleNamespace()
        eng._out = out
        self.assertIs(session.out, out)
        self.assertIs(eng._out, out)
        self.assertEqual(eng._retired_audio_generations, [])
        self.assertEqual(eng._deferred_mixer_cleanup, [])
        self.assertEqual(eng._pending_waveform_cleanup, [])

        stage, lane = _Stage(), _Lane()
        token, old_gen, clock, mixer = eng._publish_audio_generation(
            stage, lane, None, False, out, None)
        self.assertEqual(token, 1)
        self.assertEqual(old_gen.token, 0)
        self.assertIs(clock, eng._sample_clock)
        self.assertIsNone(mixer)
        self.assertEqual(session.current_token(), 1)
        current = session.current()
        self.assertIs(current.output_stage, stage)
        self.assertIs(current.cue_lane, lane)
        self.assertIs(session.out, out)

        old = eng._invalidate_audio_generation(clear_objects=True)
        self.assertIs(old, current)
        self.assertEqual(session.current_token(), 2)
        self.assertIsNone(session.current().output_stage)
        self.assertEqual(stage.clears, 1)
        self.assertEqual(lane.clears, 1)
        self.assertIs(session.out, out)

        stage2, lane2 = _Stage(), _Lane()
        out2 = types.SimpleNamespace()
        token2, _old2, _clock2, _mixer2 = eng._publish_audio_generation(
            stage2, lane2, None, False, out2, None)
        self.assertEqual(token2, 3)
        old3 = eng._invalidate_audio_generation(clear_objects=False)
        self.assertIsNotNone(old3)
        self.assertEqual(session.current_token(), 4)
        self.assertEqual(stage2.clears, 0)
        self.assertEqual(lane2.clears, 0)
        self.assertIs(session.out, out2)

        # Block-render state has no Engine shadow copies: the properties
        # read/write the RenderSession fields directly.
        for name in ('_out', '_stale_blocks', '_audio_local',
                     '_haptic_bus_paused'):
            self.assertNotIn(name, eng.__dict__)
        eng._stale_blocks = 7
        self.assertEqual(session.stale_blocks, 7)
        self.assertEqual(eng._stale_blocks, 7)
        self.assertNotIn('_stale_blocks', eng.__dict__)
        eng._haptic_bus_paused = True
        self.assertTrue(session.haptic_bus_paused)
        self.assertTrue(eng._haptic_bus_paused)
        self.assertNotIn('_haptic_bus_paused', eng.__dict__)
        self.assertIs(eng._audio_local, session.audio_local)
        local = types.SimpleNamespace()
        eng._audio_local = local
        self.assertIs(session.audio_local, local)
        self.assertIs(eng._audio_local, local)

    def test_engine_block_methods_are_thin_delegates(self):
        eng = self._engine()
        session = eng._render_session
        calls = []
        names = (
            'process_block', 'write_audio', 'safe_mixer_cleanup',
            'apply_mixer', 'pause_output_stage', 'apply_output_stage',
            'record_stale_block', 'generation_is_current',
            'record_block_telemetry', 'resolve_cue_gate_locked',
        )
        originals = {}
        for name in names:
            originals[name] = getattr(session, name)

            def make(name):
                def delegate(*args, **kwargs):
                    calls.append((name, args, kwargs))
                    return ('delegated', name)
                return delegate

            setattr(session, name, make(name))
        try:
            block = np.zeros((480, 2), dtype=np.float32)
            wl = np.zeros(480, dtype=np.float32)
            wr = np.zeros(480, dtype=np.float32)
            self.assertEqual(
                eng._process_block(block, token=1),
                ('delegated', 'process_block'))
            self.assertEqual(
                eng._write_audio(wl, wr, token=2, start_sample=3,
                                 cue_mode='active', cue_gate=(True, True,
                                                              'FULL')),
                ('delegated', 'write_audio'))
            self.assertEqual(
                eng._safe_mixer_cleanup('m'),
                ('delegated', 'safe_mixer_cleanup'))
            self.assertEqual(
                eng._apply_mixer('m', wl, wr, True),
                ('delegated', 'apply_mixer'))
            self.assertEqual(
                eng._pause_output_stage('s', 10),
                ('delegated', 'pause_output_stage'))
            self.assertEqual(
                eng._apply_output_stage('s', wl, wr, 0, None, 'FULL'),
                ('delegated', 'apply_output_stage'))
            self.assertEqual(
                eng._record_stale_block('t', True),
                ('delegated', 'record_stale_block'))
            self.assertEqual(
                eng._generation_is_current(1),
                ('delegated', 'generation_is_current'))
            self.assertEqual(
                eng._record_block_telemetry('t', 0.0, None, None),
                ('delegated', 'record_block_telemetry'))
            self.assertEqual(
                eng._resolve_cue_gate_locked(None, None, False, False),
                ('delegated', 'resolve_cue_gate_locked'))
            self.assertEqual(
                [entry[0] for entry in calls],
                ['process_block', 'write_audio', 'safe_mixer_cleanup',
                 'apply_mixer', 'pause_output_stage', 'apply_output_stage',
                 'record_stale_block', 'generation_is_current',
                 'record_block_telemetry', 'resolve_cue_gate_locked'])
            self.assertEqual(
                calls[0], ('process_block', (block,),
                           {'token': 1, 'clock': UNSET, 'mixer': UNSET}))
            self.assertEqual(
                calls[1],
                ('write_audio', (wl, wr),
                 {'token': 2, 'start_sample': 3, 'cue_mode': 'active',
                  'cue_gate': (True, True, 'FULL')}))
        finally:
            for name, original in originals.items():
                setattr(session, name, original)

    def test_engine_compat_publish_haptic_bus_renders_and_resets_paused(self):
        eng = self._engine()
        eng._engine = types.SimpleNamespace(
            process=lambda left, right: (
                np.full(len(left), 0.4, dtype=np.float32),
                np.full(len(right), 0.4, dtype=np.float32)))

        class _CompatBus:
            def __init__(self):
                self.paused = False
                self.resume_calls = 0
                self.render_calls = []

            def pause(self):
                self.paused = True

            def resume(self):
                self.resume_calls += 1
                self.paused = False

            def render(self, left, right, start_sample, *,
                       render_waveform=True):
                self.render_calls.append(
                    (int(start_sample), bool(render_waveform), len(left)))
                return (np.full(len(left), 0.25, dtype=np.float32),
                        np.full(len(right), 0.5, dtype=np.float32))

        bus = _CompatBus()
        out = types.SimpleNamespace(writes=0, buf=None)

        def write_floats(frames):
            out.writes += 1
            out.buf = np.array(frames, copy=True)

        out.write_floats = write_floats
        eng._render_session.haptic_bus_paused = True
        token, _old, _clock, _mixer = eng._publish_audio_generation(
            None, None, None, False, out, haptic_bus=bus)
        # The explicit legacy haptic_bus publish path is wired to the
        # session's active-bus provider and resets the stale pause flag.
        self.assertFalse(eng._render_session.haptic_bus_paused)
        self.assertIs(eng._haptic_bus, bus)
        self.assertIs(eng._render_session.current().haptic_bus, bus)
        self.assertIs(eng._render_session.current().waveform_runtime, None)
        block = np.full((480, 2), 0.4, dtype=np.float32)
        eng._process_block(block, token=token)
        self.assertEqual(bus.resume_calls, 0)
        self.assertEqual(bus.render_calls, [(0, True, 480)])
        np.testing.assert_allclose(out.buf[:, 2], 0.25, atol=1e-6)
        np.testing.assert_allclose(out.buf[:, 3], 0.5, atol=1e-6)

    def test_config_port_reads_live_config_provider(self):
        configs = [types.SimpleNamespace(get=lambda key, default=None: 'a')]
        port = ConfigPort(lambda: configs[0])
        self.assertEqual(port.get('x'), 'a')
        configs[0] = types.SimpleNamespace(
            get=lambda key, default=None: default)
        self.assertIsNone(port.get('x'))
        self.assertEqual(port.get('x', 'fallback'), 'fallback')
        self.assertIsNone(ConfigPort(lambda: None).get('x', None))


class _BlockClock:
    def __init__(self, events=None, position=0):
        self.events = events
        self.position = int(position)
        self.advances = []

    def advance(self, frames):
        frames = int(frames)
        self.advances.append(frames)
        self.position += frames
        if self.events is not None:
            self.events.append(('clock.advance', frames))


class _BlockTelemetry:
    def __init__(self, enabled=True):
        self.enabled = bool(enabled)
        self.records = []

    def record_block(self, *args, **kwargs):
        self.records.append((args, kwargs))


class _BlockConfig:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def get(self, key, default=None):
        return self.values.get(key, default)


class _BlockDsp:
    def __init__(self, events=None, fn=None, error=None):
        self.events = events
        self.fn = fn
        self.error = error
        self.calls = []

    def process(self, left, right):
        self.calls.append((len(left), len(right)))
        if self.events is not None:
            self.events.append('dsp.process')
        if self.fn is not None:
            return self.fn(left, right)
        if self.error is not None:
            raise self.error
        return ((left * 0.5).astype(np.float32),
                (right * 0.5).astype(np.float32))


class _BlockSink:
    def __init__(self, events=None, error=None):
        self.events = events
        self.error = error
        self.buf = None
        self.writes = 0

    def write_floats(self, frames):
        if self.events is not None:
            self.events.append('write')
        if self.error is not None:
            raise self.error
        self.writes += 1
        self.buf = np.array(frames, copy=True)


class _BlockMixer:
    def __init__(self, events=None, result=None, error=None, on_process=None):
        self.events = events
        self.result = result
        self.error = error
        self.on_process = on_process
        self.calls = []
        self.discards = 0
        self.clears = 0

    def process(self, left, right, enabled=True):
        self.calls.append((len(left), bool(enabled)))
        if self.events is not None:
            self.events.append(f'mixer:{bool(enabled)}')
        if self.on_process is not None:
            self.on_process(bool(enabled))
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result(left, right)
        return (np.asarray(left, dtype=np.float32).copy(),
                np.asarray(right, dtype=np.float32).copy())

    def discard_pending(self):
        self.discards += 1
        if self.events is not None:
            self.events.append('mixer.discard')

    def clear(self):
        self.clears += 1
        self.discard_pending()


class _BlockBus:
    def __init__(self, events=None, paused=False, result=None,
                 render_error=None, pause_hook=None):
        self.events = events
        self.paused = bool(paused)
        self.result = result
        self.render_error = render_error
        self.pause_hook = pause_hook
        self.pause_calls = 0
        self.resume_calls = 0
        self.render_calls = []

    def pause(self):
        self.pause_calls += 1
        if self.events is not None:
            self.events.append('bus.pause')
        if self.pause_hook is not None:
            self.pause_hook()
        self.paused = True

    def resume(self):
        self.resume_calls += 1
        if self.events is not None:
            self.events.append('bus.resume')
        self.paused = False

    def render(self, left, right, start_sample, *, render_waveform=True):
        self.render_calls.append(
            (int(start_sample), bool(render_waveform), len(left)))
        if self.events is not None:
            self.events.append('bus.render')
        if self.render_error is not None:
            raise self.render_error
        if self.result is not None:
            return self.result(left, right)
        return (np.asarray(left, dtype=np.float32).copy(),
                np.asarray(right, dtype=np.float32).copy())


class _BlockStage:
    def __init__(self, events=None, enabled=True, result=None,
                 process_error=None, pause_error=None, advance_error=None,
                 on_process=None):
        self.events = events
        self.enabled = enabled
        self.result = result
        self.process_error = process_error
        self.pause_error = pause_error
        self.advance_error = advance_error
        self.on_process = on_process
        self.pause_calls = 0
        self.advance_calls = []
        self.process_calls = []

    def pause_modes(self):
        self.pause_calls += 1
        if self.events is not None:
            self.events.append('stage.pause_modes')
        if self.pause_error is not None:
            raise self.pause_error

    def advance_pause(self, frames):
        self.advance_calls.append(frames)
        if self.events is not None:
            self.events.append('stage.advance_pause')
        if self.advance_error is not None:
            raise self.advance_error

    def process(self, left, right, start_sample, *, delay_frames=0,
                delay_enabled=False):
        self.process_calls.append(
            (int(start_sample), int(delay_frames), bool(delay_enabled),
             len(left)))
        if self.events is not None:
            self.events.append('stage.process')
        if self.on_process is not None:
            self.on_process()
        if self.process_error is not None:
            raise self.process_error
        if self.result is not None:
            return self.result(left, right)
        return left, right


_NO_ACTIVE_BUS = object()


class _BlockLane:
    def __init__(self, events=None, paused=False, render_result=None,
                 has_work=False, on_render=None, on_advance=None,
                 last_drain_ns=0):
        self.events = events
        self._paused = bool(paused)
        self._has_work = bool(has_work)
        self.render_result = render_result
        self.on_render = on_render
        self.on_advance = on_advance
        self.last_drain_ns = int(last_drain_ns)
        self.enabled_calls = []
        self.render_calls = []
        self.pause_clear_calls = 0
        self.advance_calls = []

    @property
    def paused(self):
        return self._paused

    def set_enabled(self, enabled):
        self.enabled_calls.append(bool(enabled))
        if self.events is not None:
            self.events.append('lane.set_enabled')
        if enabled:
            self._paused = False

    def has_work(self):
        return self._has_work

    def render_at(self, start_sample, n):
        self.render_calls.append((int(start_sample), int(n)))
        if self.events is not None:
            self.events.append('lane.render_at')
        if self.on_render is not None:
            self.on_render()
        if self.render_result is not None:
            return self.render_result(start_sample, n)
        return None, None

    def pause_clear(self):
        self.pause_clear_calls += 1
        if self.events is not None:
            self.events.append('lane.pause_clear')
        self._paused = True

    def advance_pause(self, start_sample, n):
        self.advance_calls.append((int(start_sample), int(n)))
        if self.events is not None:
            self.events.append('lane.advance_pause')
        if self.on_advance is not None:
            self.on_advance()


class BlockRenderTestBase(unittest.TestCase):
    HOP = 480

    def _make_env(self, *, token=0, config=None, stage=None, lane=None,
                  bus=None, dsp=None, mixer=None, telemetry=None, clock=None,
                  sink=None, events=None, plan=None, uses_bt_bridge=False,
                  stream_mode='FULL', active_bus=_NO_ACTIVE_BUS,
                  sink_mute=False, calibration_hold=False):
        events = events if events is not None else []
        values = {
            'haptics_enabled': True,
            'speaker_enabled': True,
            'speaker_cue_enabled': True,
        }
        if config:
            values.update(config)
        cfg = _BlockConfig(values)
        clock = clock if clock is not None else _BlockClock(
            events=events)
        telemetry = telemetry if telemetry is not None else _BlockTelemetry(
            enabled=False)
        dsp = dsp if dsp is not None else _BlockDsp(events=events)
        mixer = mixer if mixer is not None else _BlockMixer(events=events)
        sink = sink if sink is not None else _BlockSink(events=events)
        status = {}
        state = {
            'stream_mode': stream_mode,
            'active_bus': (bus if active_bus is _NO_ACTIVE_BUS
                           else active_bus),
            'sink_mute': bool(sink_mute),
            'calibration_hold': bool(calibration_hold),
            'dsp_refresh_hook': None,
            'output_drops': [],
        }
        clock_ref = [clock]
        mixer_ref = [mixer]
        dsp_ref = [dsp]
        telemetry_ref = [telemetry]

        def refresh():
            if state['dsp_refresh_hook'] is not None:
                state['dsp_refresh_hook']()

        def drop(**kwargs):
            state['output_drops'].append(kwargs)

        session = RenderSession(
            clock_provider=lambda: clock_ref[0],
            mixer_provider=lambda: mixer_ref[0],
            config_port=cfg,
            dsp_provider=lambda: dsp_ref[0],
            dsp_refresh_provider=refresh,
            telemetry_provider=lambda: telemetry_ref[0],
            status_provider=lambda: status,
            stream_mode_provider=lambda: state['stream_mode'],
            active_bus_provider=lambda: state['active_bus'],
            sink_mute_provider=lambda: state['sink_mute'],
            calibration_hold_provider=lambda: state['calibration_hold'],
            output_drop_provider=drop,
        )
        snapshot = GenerationSnapshot(
            token, output_stage=stage, cue_lane=lane,
            sync_plan=plan, uses_bt_bridge=uses_bt_bridge, haptic_bus=bus)
        session.initialize(snapshot)
        session.out = sink
        return types.SimpleNamespace(
            session=session, snapshot=snapshot, clock=clock,
            clock_ref=clock_ref, mixer=mixer, mixer_ref=mixer_ref, cfg=cfg,
            dsp=dsp, dsp_ref=dsp_ref, telemetry=telemetry,
            telemetry_ref=telemetry_ref, status=status, sink=sink,
            state=state, events=events, bus=bus, stage=stage, lane=lane,
            coordinator=session.speaker_coordinator)

    @staticmethod
    def _block(value=0.4, frames=None):
        frames = frames if frames is not None else BlockRenderTestBase.HOP
        return np.full((frames, 2), value, dtype=np.float32)


class BlockRenderStaleTests(BlockRenderTestBase):
    def test_stale_entry_isolation_and_stale_telemetry(self):
        events = []
        clock = _BlockClock(events=events, position=1234)
        telemetry = _BlockTelemetry(enabled=True)
        stage = _BlockStage(events=events)
        bus = _BlockBus(events=events)
        lane = _BlockLane(events=events)
        filter_mixer = _BlockMixer(events=events)
        explicit_clock = _BlockClock(position=77)
        env = self._make_env(
            token=5, clock=clock, telemetry=telemetry, stage=stage,
            bus=bus, lane=lane, mixer=filter_mixer, events=events)
        session = env.session

        session.process_block(
            self._block(), token=4, clock=explicit_clock,
            mixer=filter_mixer)

        self.assertEqual(explicit_clock.advances, [])
        self.assertEqual(explicit_clock.position, 77)
        self.assertEqual(clock.position, 1234)
        self.assertEqual(env.dsp.calls, [])
        self.assertEqual(filter_mixer.calls, [])
        self.assertEqual(stage.process_calls, [])
        self.assertEqual(stage.pause_calls, 0)
        self.assertEqual(bus.render_calls, [])
        self.assertIsNone(env.sink.buf)
        self.assertEqual(session.current_token(), 5)
        self.assertEqual(session.stale_blocks, 1)
        self.assertEqual(env.status['stale_blocks'], 1)
        # Stale telemetry reads the session clock (not the explicit clock)
        # and never advances either clock.
        self.assertEqual(telemetry.records, [((1234, 0.0), {'stale': 1})])

    def test_stale_after_dsp_does_not_touch_shared_mixer_stage_or_clock(self):
        events = []
        env = None

        def bump_token(_left, _right):
            env.session.set_token(2)
            return (np.zeros(self.HOP, np.float32),
                    np.zeros(self.HOP, np.float32))

        clock = _BlockClock(events=events, position=10)
        telemetry = _BlockTelemetry(enabled=True)
        mixer = _BlockMixer(events=events)
        stage = _BlockStage(events=events)
        bus = _BlockBus(events=events)
        lane = _BlockLane(events=events)
        dsp = _BlockDsp(events=events, fn=bump_token)
        env = self._make_env(
            token=1, clock=clock, telemetry=telemetry, mixer=mixer,
            stage=stage, bus=bus, lane=lane, dsp=dsp, events=events)

        env.session.process_block(self._block(), token=1)

        self.assertEqual(mixer.calls, [])
        self.assertEqual(mixer.discards, 0)
        self.assertEqual(stage.process_calls, [])
        self.assertEqual(bus.render_calls, [])
        self.assertEqual(clock.advances, [])
        self.assertEqual(clock.position, 10)
        self.assertIsNone(env.sink.buf)
        self.assertEqual(env.session.stale_blocks, 1)
        self.assertEqual(env.status['stale_blocks'], 1)
        self.assertEqual(telemetry.records, [((10, 0.0), {'stale': 1})])

    def test_stale_error_path_swallows_and_does_not_cleanup_or_advance(self):
        env = None

        def bump_and_fail(_left, _right):
            env.session.set_token(9)
            raise RuntimeError('stale dsp failure')

        clock = _BlockClock(position=44)
        telemetry = _BlockTelemetry(enabled=True)
        mixer = _BlockMixer()
        env = self._make_env(
            token=1, clock=clock, telemetry=telemetry, mixer=mixer,
            dsp=_BlockDsp(fn=bump_and_fail))
        env.session.process_block(self._block(), token=1)

        self.assertEqual(mixer.discards, 0)
        self.assertEqual(clock.advances, [])
        self.assertEqual(env.session.stale_blocks, 1)
        self.assertEqual(telemetry.records, [((44, 0.0), {'stale': 1})])
        self.assertIsNone(env.sink.buf)

    def test_hold_branch_revalidates_before_and_after_enabled_false_mixer(self):
        # Race 1: publish while parked at bus.pause -> revalidation before
        # the destructive enabled=False mixer call must return stale.
        events = []
        holder = {}

        def publish_at_pause():
            holder['env'].session.set_token(2)

        bus = _BlockBus(events=events, pause_hook=publish_at_pause)
        mixer = _BlockMixer(events=events)
        stage = _BlockStage(events=events)
        env = self._make_env(
            token=1, config={'haptics_enabled': False}, bus=bus,
            mixer=mixer, stage=stage, events=events)
        holder['env'] = env
        env.session.process_block(self._block(), token=1)

        self.assertEqual(bus.pause_calls, 1)
        self.assertTrue(env.session.haptic_bus_paused)
        self.assertEqual(stage.pause_calls, 1)
        self.assertEqual(mixer.calls, [])
        self.assertEqual(env.clock.advances, [])
        self.assertIsNone(env.sink.buf)
        self.assertEqual(env.session.stale_blocks, 1)

        # Race 2: publish during enabled=False mixer processing -> post-call
        # stale check discards output/clock but stale is recorded only once.
        events2 = []
        env2 = None

        def publish_in_mixer(_enabled):
            env2.session.set_token(7)

        mixer2 = _BlockMixer(events=events2, on_process=publish_in_mixer)
        stage2 = _BlockStage(events=events2)
        env2 = self._make_env(
            token=1, config={'haptics_enabled': False}, mixer=mixer2,
            stage=stage2, events=events2)
        env2.session.process_block(self._block(), token=1)
        self.assertEqual(mixer2.calls, [(self.HOP, False)])
        self.assertEqual(env2.clock.advances, [])
        self.assertIsNone(env2.sink.buf)
        self.assertEqual(env2.session.stale_blocks, 1)

    def test_hold_disabled_pause_order_mixer_side_effects_and_silent_write(self):
        events = []
        bus = _BlockBus(events=events)
        stage = _BlockStage(events=events)
        mixer = _BlockMixer(
            events=events,
            result=lambda left, right: (
                np.full(len(left), 0.9, dtype=np.float32),
                np.full(len(right), 0.9, dtype=np.float32)))
        env = self._make_env(
            token=0, config={'haptics_enabled': False}, bus=bus,
            stage=stage, mixer=mixer, events=events)

        env.session.process_block(self._block(0.6), token=0)

        self.assertEqual(env.dsp.calls, [])
        self.assertTrue(env.session.haptic_bus_paused)
        self.assertEqual(mixer.calls, [(self.HOP, False)])
        self.assertEqual(env.sink.writes, 1)
        self.assertEqual(env.sink.buf.shape, (self.HOP, 4))
        np.testing.assert_array_equal(
            env.sink.buf, np.zeros((self.HOP, 4), dtype=np.float32))
        self.assertEqual(env.clock.advances, [self.HOP])
        # Hold/disabled side-effect order: bus pause -> stage pause ->
        # mixer enabled=False -> silent write -> clock advance.
        self.assertEqual(events, [
            'bus.pause', 'stage.pause_modes', 'stage.advance_pause',
            'mixer:False', 'write', ('clock.advance', self.HOP)])

    def test_calibration_hold_provider_uses_same_disabled_branch(self):
        env = self._make_env(
            token=0, calibration_hold=True, bus=_BlockBus(),
            stage=_BlockStage(), mixer=_BlockMixer())
        env.session.process_block(self._block(), token=0)
        self.assertEqual(env.dsp.calls, [])
        self.assertEqual(env.mixer.calls, [(self.HOP, False)])
        np.testing.assert_array_equal(
            env.sink.buf, np.zeros((self.HOP, 4), dtype=np.float32))


class BlockRenderErrorPathTests(BlockRenderTestBase):
    def test_dsp_exception_advances_clock_once_and_reraises(self):
        dsp = _BlockDsp(error=RuntimeError('dsp exploded'))
        mixer = _BlockMixer()
        telemetry = _BlockTelemetry(enabled=True)
        env = self._make_env(
            token=0, dsp=dsp, mixer=mixer, telemetry=telemetry)

        with self.assertRaises(RuntimeError) as caught:
            env.session.process_block(self._block(), token=0)

        self.assertIn('dsp exploded', str(caught.exception))
        self.assertEqual(env.clock.advances, [self.HOP])
        self.assertEqual(env.clock.position, self.HOP)
        self.assertEqual(mixer.discards, 1)
        self.assertIsNone(env.sink.buf)
        self.assertEqual(env.session.stale_blocks, 0)
        self.assertEqual(len(telemetry.records), 1)
        args, kwargs = telemetry.records[0]
        self.assertEqual(args, ())
        self.assertEqual(kwargs['sample_pos'], self.HOP)
        self.assertEqual(kwargs['stale'], 0)
        self.assertIsNotNone(kwargs['process_ms'])

    def test_planned_output_length_advances_once_on_later_failure(self):
        class _ShortDsp:
            def process(self, left, right):
                return (np.zeros(17, np.float32),
                        np.zeros(17, np.float32))

        bus = _BlockBus(render_error=RuntimeError('bus exploded'))
        env = self._make_env(
            token=0, dsp=_ShortDsp(), bus=bus, mixer=None)
        with self.assertRaises(RuntimeError) as caught:
            env.session.process_block(self._block(), token=0)
        self.assertIn('bus exploded', str(caught.exception))
        # DSP output length is authoritative for the planned advance.
        self.assertEqual(env.clock.advances, [17])
        self.assertIsNone(env.sink.buf)

    def test_error_path_does_not_double_advance_when_clock_advance_raises(self):
        class _BoomClock:
            def __init__(self):
                self.position = 0
                self.calls = 0

            def advance(self, frames):
                self.calls += 1
                raise RuntimeError('clock failed')

        clock = _BoomClock()
        env = self._make_env(
            token=0, dsp=_BlockDsp(error=ValueError('dsp')),
            clock=clock)
        with self.assertRaises(ValueError):
            env.session.process_block(self._block(), token=0)
        self.assertEqual(clock.calls, 1)


class BlockRenderOutputChainTests(BlockRenderTestBase):
    def test_output_chain_order_block_start_snapshot_and_cue_write(self):
        events = []
        plan = types.SimpleNamespace(
            haptic_delay_frames=240, sync_side='haptic')
        dsp = _BlockDsp(
            events=events,
            fn=lambda left, right: (
                np.full(self.HOP, 0.4, dtype=np.float32),
                np.full(self.HOP, 0.4, dtype=np.float32)))
        mixer = _BlockMixer(
            events=events,
            result=lambda left, right: (
                np.full(len(left), 0.5, dtype=np.float32),
                np.full(len(right), 0.5, dtype=np.float32)))
        bus = _BlockBus(
            events=events,
            result=lambda left, right: (
                np.full(len(left), 0.6, dtype=np.float32),
                np.full(len(right), 0.6, dtype=np.float32)))
        stage = _BlockStage(
            events=events,
            result=lambda left, right: (
                np.full(len(left), 0.7, dtype=np.float32),
                np.full(len(right), 0.7, dtype=np.float32)))
        lane = _BlockLane(
            events=events, has_work=True,
            render_result=lambda start, n: (
                np.full(n, 0.5, dtype=np.float32),
                np.full(n, -0.5, dtype=np.float32)))
        env = self._make_env(
            token=0, plan=plan, uses_bt_bridge=True,
            stream_mode='HAPTICS', dsp=dsp, mixer=mixer, bus=bus,
            stage=stage, lane=lane, events=events)
        env.coordinator.bind_generation(
            0, lane=lane, plan=plan, uses_bt_bridge=True, wake=True)
        env.state['dsp_refresh_hook'] = lambda: events.append('dsp.refresh')
        env.clock.position = 480

        env.session.process_block(self._block(0.8), token=0)

        # DSP -> mixer -> bus -> stage -> cue mix -> write -> clock advance.
        self.assertEqual(events, [
            'dsp.refresh', 'dsp.process', 'mixer:True', 'bus.render',
            'stage.process', 'lane.render_at', 'write',
            ('clock.advance', self.HOP)])
        self.assertEqual(mixer.calls, [(self.HOP, True)])
        self.assertEqual(bus.render_calls, [(480, True, self.HOP)])
        self.assertEqual(
            stage.process_calls, [(480, 240, True, self.HOP)])
        self.assertEqual(lane.render_calls, [(480, self.HOP)])
        # Cue output is additive on ch0/1; stage output reaches ch2/3.
        np.testing.assert_allclose(env.sink.buf[:, 0], 0.5, atol=1e-6)
        np.testing.assert_allclose(env.sink.buf[:, 1], -0.5, atol=1e-6)
        np.testing.assert_allclose(env.sink.buf[:, 2], 0.7, atol=1e-6)
        np.testing.assert_allclose(env.sink.buf[:, 3], 0.7, atol=1e-6)
        self.assertEqual(env.clock.position, 480 + self.HOP)
        self.assertEqual(env.clock.advances, [self.HOP])

    def test_idle_mid_block_scheduled_cue_survives_atomic_final_gate(self):
        plan = types.SimpleNamespace(
            sync_target='speaker', sync_side='speaker',
            sync_noop_no_cue=False, delay_clamped=False)
        lane = create_speaker_cue_lane(plan, {'sync_enabled': False})
        observed = {}
        env = None

        def schedule_during_dsp(left, right):
            if 'scheduled' not in observed:
                observed['scheduled'] = True
                observed['token'] = env.coordinator.schedule_cue(
                    np.full(960, 0.5, dtype=np.float32),
                    np.full(960, 0.25, dtype=np.float32))
                observed['wake'] = env.coordinator.cue_wake
                observed['has_work'] = lane.has_work()
            return (np.full(self.HOP, 0.2, dtype=np.float32),
                    np.full(self.HOP, 0.2, dtype=np.float32))

        env = self._make_env(
            token=0, lane=lane, uses_bt_bridge=True, stream_mode='IDLE',
            dsp=_BlockDsp(fn=schedule_during_dsp))

        env.session.process_block(self._block(0.4), token=0)

        self.assertEqual(observed['token'], 1)
        self.assertTrue(observed['wake'])
        self.assertTrue(observed['has_work'])
        # The cue scheduled from the DSP callback must not be pause-cleared by
        # the stale block-start paused decision.
        self.assertTrue(lane.has_work())
        status = lane.status()
        self.assertEqual(status['playing'], 1)
        self.assertEqual(status['queued'], 0)
        self.assertGreater(status['total_frames'], 0)
        self.assertTrue(env.coordinator.cue_wake)
        self.assertTrue(env.snapshot.cue_wake)
        self.assertGreater(
            float(np.max(np.abs(env.sink.buf[:, 0]))), 0.4)
        self.assertGreater(
            float(np.max(np.abs(env.sink.buf[:, 1]))), 0.2)
        np.testing.assert_allclose(
            env.sink.buf[:, 2], 0.2, atol=1e-6)
        np.testing.assert_allclose(
            env.sink.buf[:, 3], 0.2, atol=1e-6)

        # The next IDLE block keeps playing the wake cue to completion.
        env.session.process_block(self._block(0.4), token=0)
        self.assertEqual(lane.status()['playing'], 0)
        self.assertEqual(lane.status()['total_frames'], 0)
        self.assertFalse(lane.has_work())
        self.assertFalse(env.coordinator.cue_wake)
        self.assertGreater(
            float(np.max(np.abs(env.sink.buf[:, 0]))), 0.4)

    def test_mid_block_stream_mode_change_keeps_block_start_mode(self):
        plan = types.SimpleNamespace(
            haptic_delay_frames=240, sync_side='haptic')
        env = None

        def dsp_change_mode(left, right):
            env.state['stream_mode'] = 'IDLE'
            return (np.full(self.HOP, 0.2, np.float32),
                    np.full(self.HOP, 0.2, np.float32))

        stage = _BlockStage()
        bus = _BlockBus()
        lane = _BlockLane(has_work=True)
        env = self._make_env(
            token=0, plan=plan, uses_bt_bridge=True, stream_mode='FULL',
            dsp=_BlockDsp(fn=dsp_change_mode), bus=bus, stage=stage,
            lane=lane)
        env.session.process_block(self._block(0.4), token=0)
        # Block started FULL: stage ran with HAPTICS delay instead of IDLE
        # pause, and the cue gate saw FULL (active, not paused).
        self.assertEqual(len(stage.process_calls), 1)
        self.assertEqual(stage.process_calls[0][1:3], (240, True))
        self.assertEqual(stage.pause_calls, 0)
        self.assertEqual(len(lane.render_calls), 1)
        self.assertEqual(env.state['stream_mode'], 'IDLE')

    def test_sink_mute_skips_haptic_channels_pauses_stage_and_cue(self):
        events = []
        stage = _BlockStage(events=events)
        lane = _BlockLane(events=events)
        bus = _BlockBus(events=events)
        env = self._make_env(
            token=0, uses_bt_bridge=True, stream_mode='FULL',
            sink_mute=True, bus=bus, stage=stage, lane=lane,
            events=events)
        env.session.process_block(self._block(0.8), token=0)
        self.assertEqual(bus.render_calls, [(0, False, self.HOP)])
        self.assertEqual(stage.pause_calls, 1)
        self.assertEqual(stage.process_calls, [])
        self.assertEqual(lane.pause_clear_calls, 1)
        self.assertEqual(lane.advance_calls, [(0, self.HOP)])
        self.assertEqual(env.sink.writes, 1)
        np.testing.assert_array_equal(
            env.sink.buf, np.zeros((self.HOP, 4), dtype=np.float32))

    def test_bus_resume_when_paused_flag_or_bus_paused(self):
        events = []
        bus = _BlockBus(events=events, paused=True)
        env = self._make_env(token=0, bus=bus, events=events)
        env.session.process_block(self._block(), token=0)
        self.assertEqual(bus.resume_calls, 1)
        self.assertEqual(env.session.haptic_bus_paused, False)
        # Engine-level session pause flag also triggers resume.
        events2 = []
        bus2 = _BlockBus(events=events2, paused=False)
        env2 = self._make_env(token=0, bus=bus2, events=events2)
        env2.session.haptic_bus_paused = True
        env2.session.process_block(self._block(), token=0)
        self.assertEqual(bus2.resume_calls, 1)
        self.assertFalse(env2.session.haptic_bus_paused)


class BlockRenderStagePauseTests(BlockRenderTestBase):
    def test_pause_output_stage_explicit_capability_and_fade_sequence(self):
        class Comp:
            def __init__(self):
                self.resets = 0

            def reset(self):
                self.resets += 1

        comp = Comp()
        ring = HapticDelayRing(max_frames=1024, fade_frames=240)
        stage = HapticOutputStage(compensator=comp, delay_ring=ring)
        left = np.full(480, 0.5, dtype=np.float32)
        ring.process(left, left, 240)
        self.assertGreater(ring.status()['depth'], 0)
        env = self._make_env(token=0, stage=stage, bus=None, lane=None)

        # 48-frame partial advances keep the pause fade active for 4 calls;
        # the 5th (240 frames = 5 ms at 48 kHz) clears the ring.
        for _ in range(4):
            env.session.pause_output_stage(stage, 48)
            self.assertTrue(ring.status()['paused'])
            self.assertGreater(ring.status()['depth'], 0)
        env.session.pause_output_stage(stage, 48)
        self.assertFalse(ring.status()['paused'])
        self.assertEqual(ring.status()['depth'], 0)
        self.assertEqual(comp.resets, 5)

    def test_pause_output_stage_only_capable_ring_and_exception_isolation(self):
        class NoAdvanceRing:
            def __init__(self):
                self.process_calls = 0

            def process(self, left, right, delay_frames):
                self.process_calls += 1
                return left, right

        no_ring = NoAdvanceRing()
        stage = HapticOutputStage(delay_ring=no_ring)
        env = self._make_env(token=0, stage=stage)
        env.session.pause_output_stage(stage, 480)
        # Duck-typed ring without explicit advance_pause capability is not
        # zero-filled (old module-name probe behaviour preserved).
        self.assertEqual(no_ring.process_calls, 0)

        events = []

        class BrokenRing(NoAdvanceRing):
            def advance_pause(self, frames):
                events.append(('ring.advance_pause', frames))
                raise RuntimeError('ring advance failed')

        broken = BrokenRing()
        broken_stage = HapticOutputStage(
            compensator=type('Comp', (), {
                'reset': lambda self: (_ for _ in ()).throw(
                    RuntimeError('reset failed'))})(),
            delay_ring=broken)
        env.session.pause_output_stage(broken_stage, 10)
        self.assertEqual(events, [('ring.advance_pause', 10)])

        calls = []

        class RaisingStage:
            def pause_modes(self):
                calls.append('pause_modes')
                raise RuntimeError('pause failed')

            def advance_pause(self, frames):
                calls.append(('advance_pause', frames))

        env.session.pause_output_stage(RaisingStage(), 7)
        self.assertEqual(calls, ['pause_modes', ('advance_pause', 7)])

        class InvalidFramesStage:
            def pause_modes(self):
                calls.append('pause_modes2')

            def advance_pause(self, frames):
                calls.append(('advance2', frames))

        env.session.pause_output_stage(InvalidFramesStage(), 'bad')
        self.assertEqual(calls, ['pause_modes', ('advance_pause', 7),
                                 'pause_modes2'])

        env.session.pause_output_stage(None, 10)

    def test_apply_output_stage_delay_flags_and_error_fallbacks(self):
        stage = _BlockStage()
        env = self._make_env(token=0, stage=stage)
        wl = np.ones(4, dtype=np.float32)
        wr = np.zeros(4, dtype=np.float32)
        plan = types.SimpleNamespace(
            haptic_delay_frames=240, sync_side='haptic')
        out = env.session.apply_output_stage(stage, wl, wr, 12, plan,
                                             'HAPTICS')
        self.assertIs(out[0], wl)
        self.assertEqual(stage.process_calls,
                         [(12, 240, True, 4)])
        stage.process_calls.clear()
        env.session.apply_output_stage(stage, wl, wr, 12, plan, 'IDLE')
        self.assertEqual(stage.process_calls, [(12, 240, False, 4)])
        # Disabled stage, missing process and raising process all pass through.
        disabled = _BlockStage(enabled=False)
        self.assertIs(
            env.session.apply_output_stage(disabled, wl, wr, 0, plan,
                                           'FULL')[0], wl)
        self.assertEqual(disabled.process_calls, [])

        class NoProcess:
            enabled = True

        self.assertIs(
            env.session.apply_output_stage(NoProcess(), wl, wr, 0, plan,
                                           'FULL')[0], wl)
        bad = _BlockStage(process_error=RuntimeError('stage failed'))
        self.assertIs(
            env.session.apply_output_stage(bad, wl, wr, 0, plan,
                                           'FULL')[0], wl)
        malformed = _BlockStage(result=lambda left, right: (left,))
        self.assertIs(
            env.session.apply_output_stage(malformed, wl, wr, 0, plan,
                                           'FULL')[0], wl)


class BlockRenderWriteTests(BlockRenderTestBase):
    def test_write_audio_clip_mute_token_and_stop_event_contract(self):
        sink = _BlockSink()
        env = self._make_env(token=4, sink=sink)
        session = env.session
        wl = np.array([1.5, -0.5, 0.25, 0.75], dtype=np.float32)
        wr = np.array([-2.0, 0.5, -0.25, -0.75], dtype=np.float32)

        session.write_audio(wl, wr, token=3)
        self.assertIsNone(sink.buf)
        self.assertEqual(session.stale_blocks, 1)
        self.assertTrue(env.session.audio_local.write_stale)
        self.assertEqual(env.status['stale_blocks'], 1)

        session.write_audio(wl, wr, token=4)
        self.assertIsNotNone(sink.buf)
        np.testing.assert_allclose(sink.buf[:, 2], [1.0, -0.5, 0.25, 0.75])
        np.testing.assert_allclose(sink.buf[:, 3], [-1.0, 0.5, -0.25, -0.75])
        np.testing.assert_array_equal(
            sink.buf[:, 0:2], np.zeros((4, 2), dtype=np.float32))

        # Sink mute silences haptic channels but keeps the output block.
        env.state['sink_mute'] = True
        session.write_audio(wl, wr, token=4)
        np.testing.assert_array_equal(
            sink.buf, np.zeros((4, 4), dtype=np.float32))

        # Thread stop event skips writing, but telemetry still runs its finally.
        sink2 = _BlockSink()
        session.out = sink2
        stop_event = threading.Event()
        stop_event.set()
        session.audio_local.stop_event = stop_event
        session.write_audio(wl, wr, token=4)
        self.assertIsNone(sink2.buf)
        del session.audio_local.stop_event

    def test_write_audio_cue_active_resume_additive_and_drain_metrics(self):
        events = []
        telemetry = _BlockTelemetry(enabled=True)
        lane = _BlockLane(
            events=events, paused=True, has_work=True,
            last_drain_ns=1_000_000,
            render_result=lambda start, n: (
                np.full(n, 0.75, dtype=np.float32),
                np.full(n, -0.75, dtype=np.float32)))
        env = self._make_env(
            token=0, lane=lane, telemetry=telemetry, events=events)
        env.clock.position = 100
        wl = np.full(self.HOP, 0.5, dtype=np.float32)
        wr = np.full(self.HOP, 0.5, dtype=np.float32)

        # Process block path with cue_gate; block-start FULL -> active.
        env.session.process_block(self._block(0.4), token=0)

        self.assertEqual(lane.enabled_calls, [True])
        self.assertEqual(lane.render_calls, [(100, self.HOP)])
        self.assertEqual(events.count('lane.set_enabled'), 1)
        self.assertLess(events.index('lane.set_enabled'),
                        events.index('lane.render_at'))
        self.assertLess(events.index('lane.render_at'),
                        events.index('write'))
        np.testing.assert_allclose(env.sink.buf[:, 0], 0.75, atol=1e-6)
        np.testing.assert_allclose(env.sink.buf[:, 1], -0.75, atol=1e-6)
        local = env.session.audio_local
        self.assertIsNotNone(local.write_ms)
        self.assertGreater(local.write_ms, 0.0)
        self.assertIsNotNone(local.cue_drain_ms)
        self.assertGreater(local.cue_drain_ms, 0.0)
        self.assertLessEqual(local.cue_drain_ms, local.write_ms)
        args, kwargs = telemetry.records[0]
        self.assertEqual(args, ())
        self.assertGreater(kwargs['write_ms'], 0.0)
        self.assertGreater(kwargs['cue_drain_ms'], 0.0)
        self.assertEqual(kwargs['stale'], 0)

        # Direct active cue requires an integer start_sample.
        for bad in (None, 1.5, True, '0'):
            with self.assertRaises(SpeakerSyncError) as caught:
                env.session.write_audio(
                    wl, wr, start_sample=bad, cue_mode='active')
            self.assertEqual(caught.exception.code,
                             'speaker_cue_invalid_render')

    def test_write_audio_cue_paused_uses_explicit_lane_interface(self):
        events = []
        lane = _BlockLane(events=events, paused=True, has_work=True)
        env = self._make_env(token=0, lane=lane, events=events)
        wl = np.ones(8, dtype=np.float32)
        wr = np.ones(8, dtype=np.float32)

        env.session.write_audio(
            wl, wr, start_sample=123, cue_mode='paused')
        self.assertEqual(lane.pause_clear_calls, 1)
        self.assertEqual(lane.advance_calls, [(123, 8)])
        self.assertEqual(lane.render_calls, [])
        self.assertEqual(events[:2], [
            'lane.pause_clear', 'lane.advance_pause'])
        self.assertEqual(events[-1], 'write')

        # Invalid start_sample uses 0 for the explicit paused advance.
        events.clear()
        env.session.write_audio(wl, wr, start_sample='bad',
                                cue_mode='paused')
        self.assertEqual(lane.advance_calls[-1], (0, 8))
        # A lane without explicit advance_pause is simply not advanced.
        class BareLane:
            def __init__(self):
                self.pause_clear_calls = 0

            def pause_clear(self):
                self.pause_clear_calls += 1

        bare = BareLane()
        env.snapshot.cue_lane = bare
        env.session.write_audio(
            wl, wr, start_sample=1, cue_mode='paused')
        self.assertEqual(bare.pause_clear_calls, 1)

    def test_write_audio_active_does_not_probe_private_paused_flag(self):
        class PrivatePausedLane:
            def __init__(self):
                self._paused = True
                self.set_enabled_calls = []

            def set_enabled(self, enabled):
                self.set_enabled_calls.append(bool(enabled))

            def render_at(self, start, n):
                return None, None

        lane = PrivatePausedLane()
        env = self._make_env(token=0, lane=lane)
        env.session.write_audio(
            np.ones(4, dtype=np.float32), np.ones(4, dtype=np.float32),
            start_sample=0, cue_mode='active')
        self.assertEqual(lane.set_enabled_calls, [])

    def test_write_audio_cue_gate_wake_keeps_cue_active_and_clears_no_work(self):
        wl = np.ones(8, dtype=np.float32)
        wr = np.ones(8, dtype=np.float32)
        # Wake + queued/playing work keeps the lane active in IDLE.
        lane = _BlockLane(has_work=True)
        env = self._make_env(
            token=0, lane=lane, uses_bt_bridge=True, stream_mode='IDLE')
        env.coordinator.bind_generation(
            0, lane=lane, uses_bt_bridge=True, wake=True)
        env.session.write_audio(
            wl, wr, start_sample=0,
            cue_gate=(True, True, 'IDLE'))
        self.assertEqual(env.coordinator.cue_wake, True)
        self.assertEqual(lane.pause_clear_calls, 0)
        self.assertEqual(lane.render_calls, [(0, 8)])
        self.assertEqual(lane.advance_calls, [])

        # Wake without work is not playable: cue pauses and wake is cleared.
        lane2 = _BlockLane(has_work=False)
        env2 = self._make_env(
            token=0, lane=lane2, uses_bt_bridge=True, stream_mode='IDLE')
        env2.coordinator.bind_generation(
            0, lane=lane2, uses_bt_bridge=True, wake=True)
        env2.session.write_audio(
            wl, wr, start_sample=0,
            cue_gate=(True, True, 'IDLE'))
        self.assertEqual(env2.coordinator.cue_wake, False)
        self.assertEqual(lane2.pause_clear_calls, 1)
        self.assertEqual(lane2.advance_calls, [(0, 8)])
        self.assertEqual(lane2.render_calls, [])

        # A FULL block clears wake once no work remains after rendering.
        lane3 = _BlockLane(has_work=True)
        env3 = self._make_env(
            token=0, lane=lane3, uses_bt_bridge=True, stream_mode='FULL')
        env3.coordinator.bind_generation(
            0, lane=lane3, uses_bt_bridge=True, wake=True)
        lane3._has_work = False
        env3.session.write_audio(
            wl, wr, start_sample=0,
            cue_gate=(True, True, 'FULL'))
        self.assertEqual(env3.coordinator.cue_wake, False)
        self.assertEqual(lane3.render_calls, [(0, 8)])

    def test_write_error_invokes_output_drop_provider(self):
        sink = _BlockSink(error=OSError('write exploded'))
        env = self._make_env(token=0, sink=sink)
        env.session.write_audio(
            np.ones(4, dtype=np.float32), np.ones(4, dtype=np.float32))
        self.assertEqual(env.state['output_drops'], [
            {'expected': sink, 'error': 'alsa: write exploded'}])


class BlockRenderMidBlockModeTests(BlockRenderTestBase):
    @staticmethod
    def _mode_plan():
        return types.SimpleNamespace(
            sync_target='speaker', sync_side='speaker',
            sync_noop_no_cue=False, delay_clamped=False,
            haptic_delay_frames=0, speaker_delay_frames=0,
            sync_enabled=False, delay_ms=0.0, target='auto',
            transport='bt', downsampler='legacy')

    def test_full_to_non_full_mid_block_cue_keeps_new_wake_and_plays(self):
        for target_mode in ('HAPTICS', 'IDLE'):
            with self.subTest(mode=target_mode):
                plan = self._mode_plan()
                lane = create_speaker_cue_lane(
                    plan, {'sync_enabled': False})
                observed = {}
                env = None

                def switch_and_schedule(left, right):
                    if 'token' not in observed:
                        env.state['stream_mode'] = target_mode
                        view = env.coordinator.refresh_mode()
                        observed['mode_after_refresh'] = view.mode
                        observed['token'] = env.coordinator.schedule_cue(
                            np.full(1440, 0.5, dtype=np.float32),
                            np.full(1440, 0.25, dtype=np.float32))
                        observed['wake_after_schedule'] = (
                            env.coordinator.cue_wake)
                    return (np.full(self.HOP, 0.2, dtype=np.float32),
                            np.full(self.HOP, 0.2, dtype=np.float32))

                env = self._make_env(
                    token=0, plan=plan, lane=lane, uses_bt_bridge=True,
                    stream_mode='FULL',
                    dsp=_BlockDsp(fn=switch_and_schedule))

                # Block-start authorize saw FULL/active; mid-block refresh
                # moves to a non-FULL mode and a new cue arms wake.  The
                # final gate re-resolution must not clear that freshly armed
                # wake using the stale FULL snapshot.
                env.session.process_block(self._block(0.4), token=0)
                self.assertEqual(
                    observed['mode_after_refresh'], target_mode)
                self.assertEqual(observed['token'], 1)
                self.assertTrue(observed['wake_after_schedule'])
                self.assertTrue(env.coordinator.cue_wake)
                self.assertTrue(env.snapshot.cue_wake)
                status = lane.status()
                self.assertEqual(status['playing'], 1)
                self.assertEqual(status['queued'], 0)
                self.assertGreater(status['total_frames'], 0)
                self.assertGreater(
                    float(np.max(np.abs(env.sink.buf[:, 0]))), 0.4)

                # Next non-FULL block authorizes from the preserved wake and
                # keeps playing instead of pause-clearing the remaining cue.
                env.session.process_block(self._block(0.4), token=0)
                self.assertTrue(env.coordinator.cue_wake)
                self.assertTrue(lane.has_work())
                status = lane.status()
                self.assertEqual(status['playing'], 1)
                self.assertEqual(status['cancelled_playing'], 0)

    def test_non_full_to_full_mid_block_keeps_playing_and_new_cue_active(self):
        for start_mode in ('IDLE', 'HAPTICS'):
            with self.subTest(mode=start_mode):
                plan = self._mode_plan()
                lane = create_speaker_cue_lane(
                    plan, {'sync_enabled': False})
                env = self._make_env(
                    token=0, plan=plan, lane=lane, uses_bt_bridge=True,
                    stream_mode=start_mode)
                env.coordinator.refresh_mode()
                self.assertEqual(
                    env.coordinator.mode_view().mode, start_mode)
                first_token = env.coordinator.schedule_cue(
                    np.full(4800, 0.5, dtype=np.float32),
                    np.full(4800, 0.25, dtype=np.float32))
                self.assertEqual(first_token, 1)
                self.assertTrue(env.coordinator.cue_wake)

                # A non-FULL block starts the wake cue.
                env.session.process_block(self._block(0.4), token=0)
                self.assertEqual(lane.status()['playing'], 1)
                self.assertTrue(env.coordinator.cue_wake)
                self.assertGreater(
                    float(np.max(np.abs(env.sink.buf[:, 0]))), 0.4)

                pause_clear_calls = []
                advance_calls = []
                original_pause_clear = lane.pause_clear
                original_advance_pause = lane.advance_pause

                def recording_pause_clear():
                    pause_clear_calls.append(True)
                    return original_pause_clear()

                def recording_advance_pause(start_sample, n):
                    advance_calls.append((int(start_sample), int(n)))
                    return original_advance_pause(start_sample, n)

                lane.pause_clear = recording_pause_clear
                lane.advance_pause = recording_advance_pause

                observed = {}

                def switch_to_full_and_enqueue(left, right):
                    if 'second_token' not in observed:
                        env.state['stream_mode'] = 'FULL'
                        view = env.coordinator.refresh_mode()
                        observed['mode_after_refresh'] = view.mode
                        observed['wake_after_refresh'] = (
                            env.coordinator.cue_wake)
                        observed['second_token'] = (
                            env.coordinator.schedule_cue(
                                np.full(960, 0.75, dtype=np.float32),
                                np.full(960, 0.75, dtype=np.float32)))
                    return (np.full(self.HOP, 0.2, dtype=np.float32),
                            np.full(self.HOP, 0.2, dtype=np.float32))

                env.dsp.fn = switch_to_full_and_enqueue

                # Block-start authorize saw non-FULL/wake-active; mid-block
                # refresh enters FULL (clearing wake) and a second cue is
                # enqueued.  The final gate re-resolution must evaluate FULL
                # as playable instead of pause-clearing the playing/queued
                # cue with the stale non-FULL snapshot.
                env.session.process_block(self._block(0.4), token=0)
                self.assertEqual(observed['mode_after_refresh'], 'FULL')
                self.assertFalse(observed['wake_after_refresh'])
                self.assertEqual(observed['second_token'], 2)
                self.assertEqual(pause_clear_calls, [])
                self.assertEqual(advance_calls, [])
                self.assertFalse(env.coordinator.cue_wake)
                status = lane.status()
                self.assertGreaterEqual(status['playing'], 1)
                self.assertGreater(status['total_frames'], 0)
                self.assertTrue(lane.has_work())
                self.assertGreater(
                    float(np.max(np.abs(env.sink.buf[:, 0]))), 0.4)

                # The next FULL block continues normally without wake.
                env.session.process_block(self._block(0.4), token=0)
                self.assertEqual(pause_clear_calls, [])
                self.assertEqual(lane.status()['playing'], 1)
                self.assertTrue(lane.has_work())

    def test_full_to_non_full_mid_block_old_full_cue_is_not_resurrected(self):
        for target_mode in ('HAPTICS', 'IDLE'):
            with self.subTest(mode=target_mode):
                plan = self._mode_plan()
                lane = create_speaker_cue_lane(
                    plan, {'sync_enabled': False})
                env = self._make_env(
                    token=0, plan=plan, lane=lane, uses_bt_bridge=True,
                    stream_mode='FULL')
                token = env.coordinator.schedule_cue(
                    np.full(4800, 0.75, dtype=np.float32),
                    np.full(4800, 0.75, dtype=np.float32))
                self.assertEqual(token, 1)
                self.assertFalse(env.coordinator.cue_wake)

                # Full-mode cue plays without wake.
                env.session.process_block(self._block(0.4), token=0)
                self.assertEqual(lane.status()['playing'], 1)

                pause_clear_calls = []
                original_pause_clear = lane.pause_clear

                def recording_pause_clear():
                    pause_clear_calls.append(True)
                    return original_pause_clear()

                lane.pause_clear = recording_pause_clear
                switched = {}

                def switch_to_non_full(left, right):
                    if 'done' not in switched:
                        switched['done'] = True
                        env.state['stream_mode'] = target_mode
                        env.coordinator.refresh_mode()
                    return (np.full(self.HOP, 0.2, dtype=np.float32),
                            np.full(self.HOP, 0.2, dtype=np.float32))

                env.dsp.fn = switch_to_non_full

                # The block started FULL, so its block-start snapshot keeps
                # the old cue playing for this block (no wake is invented);
                # the next block snapshots the new mode and pause-clears it
                # instead of resurrecting it.
                env.session.process_block(self._block(0.4), token=0)
                self.assertEqual(
                    env.coordinator.mode_view().mode, target_mode)
                self.assertFalse(env.coordinator.cue_wake)
                self.assertEqual(pause_clear_calls, [])
                self.assertEqual(lane.status()['playing'], 1)
                self.assertTrue(lane.has_work())

                env.session.process_block(self._block(0.4), token=0)
                self.assertFalse(env.coordinator.cue_wake)
                self.assertEqual(pause_clear_calls, [True])
                self.assertFalse(lane.has_work())
                status = lane.status()
                self.assertEqual(status['playing'], 0)
                self.assertEqual(status['total_frames'], 0)

    def test_full_to_non_full_short_muted_block_clears_rejected_wake(self):
        for target_mode in ('HAPTICS', 'IDLE'):
            with self.subTest(mode=target_mode):
                plan = self._mode_plan()
                lane = create_speaker_cue_lane(
                    plan, {'sync_enabled': False})
                switched = {}
                env = None

                def short_block_switch_and_schedule(left, right):
                    if 'done' not in switched:
                        switched['done'] = True
                        env.state['stream_mode'] = target_mode
                        view = env.coordinator.refresh_mode()
                        switched['mode'] = view.mode
                        switched['token'] = env.coordinator.schedule_cue(
                            np.full(1440, 0.5, dtype=np.float32),
                            np.full(1440, 0.25, dtype=np.float32))
                        switched['has_work'] = lane.has_work()
                        return (np.full(120, 0.2, dtype=np.float32),
                                np.full(120, 0.2, dtype=np.float32))
                    return (np.full(self.HOP, 0.2, dtype=np.float32),
                            np.full(self.HOP, 0.2, dtype=np.float32))

                env = self._make_env(
                    token=0, plan=plan, lane=lane, uses_bt_bridge=True,
                    stream_mode='FULL', sink_mute=True,
                    dsp=_BlockDsp(fn=short_block_switch_and_schedule))

                # Block 1 starts FULL with basic_playable=False (sink mute),
                # switches to a non-FULL mode mid-block and arms a wake.  Its
                # short 120-frame output only advances the 240-frame pause
                # fade partially, so the denied cue remains paused in the
                # lane; the rejected wake must still be cleared.
                env.session.process_block(self._block(0.4), token=0)
                self.assertEqual(switched['mode'], target_mode)
                self.assertEqual(switched['token'], 1)
                self.assertTrue(switched['has_work'])
                self.assertFalse(env.coordinator.cue_wake)
                self.assertFalse(env.snapshot.cue_wake)
                self.assertTrue(lane.has_work())
                self.assertTrue(lane.paused)
                self.assertEqual(lane.status()['queued'], 1)
                self.assertEqual(lane.status()['playing'], 0)

                # Block 2 is playable and non-FULL: without a residual wake
                # the denied cue is pause-cleared, never resumed/played.
                env.state['sink_mute'] = False
                env.session.process_block(self._block(0.4), token=0)
                self.assertFalse(env.coordinator.cue_wake)
                self.assertEqual(lane.status()['queued'], 0)
                self.assertEqual(lane.status()['playing'], 0)
                self.assertEqual(lane.status()['total_frames'], 0)
                self.assertFalse(lane.has_work())
                np.testing.assert_allclose(
                    env.sink.buf[:, 0:2], 0.0, atol=1e-6)

class BlockRenderTelemetryTests(BlockRenderTestBase):
    def test_enabled_process_records_all_fields_and_resets_audio_local(self):
        telemetry = _BlockTelemetry(enabled=True)
        env = self._make_env(token=0, telemetry=telemetry)
        env.clock.position = 480
        env.session.audio_local.deadline_late_ms = 12.5
        env.session.audio_local.write_stale = False

        env.session.process_block(self._block(), token=0)

        self.assertEqual(len(telemetry.records), 1)
        args, kwargs = telemetry.records[0]
        self.assertEqual(args, ())
        self.assertEqual(kwargs['sample_pos'], 480 + self.HOP)
        self.assertIsNotNone(kwargs['process_ms'])
        self.assertGreaterEqual(kwargs['process_ms'], 0.0)
        self.assertEqual(kwargs['deadline_late_ms'], 12.5)
        self.assertIsNotNone(kwargs['mixer_ms'])
        self.assertIsNotNone(kwargs['write_ms'])
        self.assertEqual(kwargs['cue_drain_ms'], 0.0)
        self.assertEqual(kwargs['stale'], 0)
        self.assertEqual(kwargs['dropped_events'], 0)
        self.assertEqual(kwargs['inbox_due_rejected'], 0)
        self.assertFalse(env.session.audio_local.write_stale)

    def test_disabled_telemetry_does_not_time_or_record(self):
        telemetry = _BlockTelemetry(enabled=False)
        env = self._make_env(token=0, telemetry=telemetry)
        env.session.process_block(self._block(), token=0)
        self.assertEqual(telemetry.records, [])
        self.assertIsNotNone(env.sink.buf)

    def test_write_phase_stale_records_telemetry_once(self):
        # Stage mutation changes the token before write_audio; write_audio
        # marks local.write_stale, skips output/clock, and process telemetry
        # records stale=1 exactly once.
        telemetry = _BlockTelemetry(enabled=True)
        holder = {}

        def stage_bump():
            holder['env'].session.set_token(2)

        stage = _BlockStage(on_process=stage_bump)
        env = self._make_env(
            token=1, stage=stage, telemetry=telemetry)
        holder['env'] = env
        env.clock.position = 100

        env.session.process_block(self._block(), token=1)

        self.assertEqual(env.clock.advances, [])
        self.assertEqual(env.clock.position, 100)
        self.assertIsNone(env.sink.buf)
        self.assertEqual(env.session.stale_blocks, 1)
        self.assertEqual(env.status['stale_blocks'], 1)
        self.assertEqual(len(telemetry.records), 1)
        args, kwargs = telemetry.records[0]
        self.assertEqual(args, ())
        self.assertEqual(kwargs['sample_pos'], 100)
        self.assertEqual(kwargs['stale'], 1)
        self.assertIsNotNone(kwargs['process_ms'])
        self.assertIsNotNone(kwargs['write_ms'])

    def test_stale_entry_telemetry_once_and_sample_pos_uses_session_clock(self):
        telemetry = _BlockTelemetry(enabled=True)
        env = self._make_env(
            token=3, telemetry=telemetry,
            clock=_BlockClock(position=999))
        env.session.process_block(self._block(), token=2)
        self.assertEqual(env.session.stale_blocks, 1)
        self.assertEqual(env.status['stale_blocks'], 1)
        self.assertEqual(telemetry.records,
                         [((999, 0.0), {'stale': 1})])

    def test_disabled_and_hold_paths_record_process_telemetry(self):
        telemetry = _BlockTelemetry(enabled=True)
        env = self._make_env(
            token=0, config={'haptics_enabled': False},
            telemetry=telemetry)
        env.session.audio_local.deadline_late_ms = 3.5
        env.session.process_block(self._block(), token=0)
        args, kwargs = telemetry.records[0]
        self.assertEqual(args, ())
        self.assertEqual(kwargs['sample_pos'], self.HOP)
        self.assertEqual(kwargs['deadline_late_ms'], 3.5)
        self.assertIsNotNone(kwargs['mixer_ms'])
        self.assertIsNotNone(kwargs['write_ms'])
        self.assertEqual(kwargs['stale'], 0)


class BlockRenderLockOrderTests(unittest.TestCase):
    class _Held:
        def __init__(self):
            self.local = threading.local()

        def view(self):
            data = getattr(self.local, 'data', None)
            if data is None:
                data = {}
                self.local.data = data
            return data

    class _RecordingLock:
        def __init__(self, name, held, log):
            self.name = name
            self.held = held
            self.log = log
            self._lock = threading.RLock()

        def acquire(self, *args, **kwargs):
            before = {key for key, depth in self.held.view().items()
                      if depth > 0}
            acquired = self._lock.acquire(*args, **kwargs)
            if acquired:
                data = self.held.view()
                data[self.name] = data.get(self.name, 0) + 1
                self.log.append(('acquire', self.name, before))
            return acquired

        def release(self):
            self._lock.release()
            data = self.held.view()
            if data.get(self.name, 0) > 0:
                data[self.name] -= 1

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, exc_type, exc, tb):
            self.release()
            return False

    def _session_with_locks(self):
        held = self._Held()
        log = []
        io_lock = self._RecordingLock('io', held, log)
        process_lock = self._RecordingLock('process', held, log)
        events = []
        clock = _BlockClock(events=events)
        mixer = _BlockMixer(events=events)
        stage = _BlockStage(events=events)
        bus = _BlockBus(events=events)
        lane = _BlockLane(events=events)
        dsp = _BlockDsp(events=events)
        sink = _BlockSink(events=events)
        state = {'sink_mute': False, 'calibration_hold': False,
                 'stream_mode': 'FULL', 'active_bus': bus}
        session = RenderSession(
            audio_io_lock=io_lock,
            audio_process_lock=process_lock,
            clock_provider=lambda: clock,
            mixer_provider=lambda: mixer,
            config_port=_BlockConfig({
                'haptics_enabled': True, 'speaker_enabled': True,
                'speaker_cue_enabled': True}),
            dsp_provider=lambda: dsp,
            telemetry_provider=lambda: _BlockTelemetry(enabled=False),
            status_provider=lambda: {},
            stream_mode_provider=lambda: state['stream_mode'],
            active_bus_provider=lambda: state['active_bus'],
            sink_mute_provider=lambda: state['sink_mute'],
            calibration_hold_provider=lambda: state['calibration_hold'],
        )
        snapshot = GenerationSnapshot(
            0, output_stage=stage, cue_lane=lane, haptic_bus=bus)
        session.initialize(snapshot)
        session.out = sink
        return session, log, io_lock, process_lock, state

    def test_block_paths_acquire_process_before_io_without_violations(self):
        session, log, _io, _process, state = self._session_with_locks()
        session.process_block(
            np.full((self._hop(), 2), 0.4, dtype=np.float32), token=0)
        session.write_audio(
            np.ones(self._hop(), dtype=np.float32),
            np.ones(self._hop(), dtype=np.float32))
        session.process_block(
            np.full((self._hop(), 2), 0.4, dtype=np.float32), token=99)
        state['calibration_hold'] = True
        session.process_block(
            np.full((self._hop(), 2), 0.4, dtype=np.float32), token=0)

        acquisitions = [entry for entry in log if entry[0] == 'acquire']
        self.assertTrue(any(
            name == 'process' for _op, name, _before in acquisitions))
        self.assertTrue(any(
            name == 'io' and 'process' in before
            for _op, name, before in acquisitions))
        violations = [
            entry for entry in log
            if entry[0] == 'acquire' and entry[1] == 'process'
            and 'io' in entry[2]
        ]
        self.assertEqual(violations, [])

    def test_write_audio_never_waits_for_process_lock(self):
        session, _log, _io, process_lock, _state = self._session_with_locks()
        process_lock.acquire()
        try:
            result = {}

            def write():
                session.write_audio(
                    np.ones(self._hop(), dtype=np.float32),
                    np.ones(self._hop(), dtype=np.float32))
                result['done'] = True

            thread = threading.Thread(target=write, daemon=True)
            thread.start()
            thread.join(0.5)
            self.assertFalse(thread.is_alive())
            self.assertTrue(result.get('done'))
        finally:
            process_lock.release()

    @staticmethod
    def _hop():
        return 480


if __name__ == '__main__':
    unittest.main()
