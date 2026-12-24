"""Four-phase due scheduling, clear/capacity matrix and clock-origin tests."""
import os
import sys
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.event_proto import Control, Event, Layer, SessionClosed  # noqa: E402
from ds5.event_synth import HOP, RATE  # noqa: E402
from ds5.haptic_mixer import HapticMixer  # noqa: E402
from ds5.sample_clock import SampleClock  # noqa: E402

DUE_KEYS = {
    'inbox_due_rejected', 'timeline_rejected_capacity',
    'late', 'late_samples', 'dropped',
}
OLD_STATUS_KEYS = {
    'events', 'layers', 'dropped_events', 'inbox_dropped',
    'sessions_cleared', 'duck', 'synth', 'latency_p50_ms',
    'latency_p95_ms', 'latency_samples', 'sample_pos',
    'timeline_pending', 'timeline_late', 'timeline_late_samples',
    'timeline_rejected_capacity', 'timeline_cancelled',
}


class FakeInbox:
    def __init__(self, items=None):
        self._items = list(items or [])
        self.drain_calls = []
        self.dropped = 0

    def push(self, session_id, cmd):
        self._items.append((session_id, cmd))

    def drain(self, max_items=64):
        self.drain_calls.append(max_items)
        batch = self._items[:max_items]
        del self._items[:max_items]
        return batch

    def clear(self):
        self._items.clear()

    def __len__(self):
        return len(self._items)


class RecordingSynth:
    """Synth stand-in recording exact event/layer/clear call order."""

    rate = RATE

    def __init__(self):
        self.calls = []
        self.voices = []
        self.layers = {}

    def seek(self, start):
        self.calls.append(('seek', int(start)))
        return start

    def render_at(self, start, n):
        self.calls.append(('render', int(start), int(n)))
        return (np.zeros(n, dtype=np.float32),
                np.zeros(n, dtype=np.float32))

    def handle_event(self, session_id, cmd, at_sample=None):
        self.calls.append(('event', session_id, cmd.seq, int(at_sample)))
        self.voices.append((session_id, cmd.seq, int(at_sample)))

    def handle_layer(self, session_id, cmd, lease_ms=None):
        self.calls.append(('layer', session_id, cmd.id, bool(cmd.on)))
        self.layers[(session_id, cmd.id)] = bool(cmd.on)

    def clear_session(self, session_id):
        self.calls.append(('clear_session', session_id))
        self.voices = [v for v in self.voices if v[0] != session_id]
        for key in [k for k in self.layers if k[0] == session_id]:
            del self.layers[key]

    def clear_all(self):
        self.calls.append(('clear_all',))
        self.voices = []
        self.layers.clear()

    def has_active_voices(self):
        return bool(self.voices)

    def has_active_layers(self):
        return any(self.layers.values())

    def status(self):
        return {'voices': len(self.voices), 'layers': len(self.layers)}


def ev(seq, due=None, event='ui.tick', variant='move'):
    return Event(event=event, variant=variant, intensity=1.0, pan=0.0,
                 seq=seq, due_sample=due)


def layer_on(ident='rain'):
    return Layer(id=ident, on=True, event='ambience.weather',
                 variant='rain', intensity=0.8, pan=0.0)


def zeros(blocks=1, n=HOP):
    return np.zeros(blocks * n, dtype=np.float32)


def make_mixer(**kwargs):
    inbox = kwargs.pop('inbox', None)
    synth = kwargs.pop('synth', None) or RecordingSynth()
    if inbox is None:
        inbox = FakeInbox()
    mixer = HapticMixer(inbox=inbox, synth=synth, **kwargs)
    return mixer, inbox, synth


def event_calls(synth):
    return [c for c in synth.calls if c[0] == 'event']


def clear_calls(synth):
    return [c for c in synth.calls
            if c[0] in ('clear_session', 'clear_all')]


def process_block(mixer, n=HOP, enabled=True):
    left = np.zeros(n, dtype=np.float32)
    right = np.zeros(n, dtype=np.float32)
    return mixer.process(left, right, enabled=enabled)


class FourPhaseOrderTests(unittest.TestCase):
    def test_phase1_at_start_old_pending_before_phase2_batch(self):
        mixer, inbox, synth = make_mixer(scheduler_enabled=True)
        self.assertTrue(mixer.schedule(1, ev(1), due_sample=0))
        inbox.push(2, ev(2))  # no due, ASAP at block start
        process_block(mixer)
        self.assertEqual(event_calls(synth), [
            ('event', 1, 1, 0),
            ('event', 2, 2, 0),
        ])
        st = mixer.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['dropped_events'], 0)
        self.assertEqual(st['due_scheduler']['late'], 0)

    def test_same_batch_no_due_due_lt_due_eq_in_drain_order(self):
        # Advance to block start 480 so due<start/due==start are meaningful.
        mixer, inbox, synth = make_mixer(scheduler_enabled=True)
        process_block(mixer)  # idle block: 0 -> 480
        inbox.push(1, ev(1, due=100))   # late (< start)
        inbox.push(2, ev(2, due=480))   # on-time (== start)
        process_block(mixer)
        self.assertEqual(event_calls(synth), [
            ('event', 1, 1, 480),
            ('event', 2, 2, 480),
        ])
        st = mixer.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['timeline_pending'], 0)
        self.assertEqual(st['timeline_late'], 1)
        self.assertEqual(st['timeline_late_samples'], 380)
        self.assertEqual(st['due_scheduler']['late'], 1)
        self.assertEqual(st['due_scheduler']['late_samples'], 380)

        # no-due and due==start preserve drain order at block start.
        mixer2, inbox2, synth2 = make_mixer()
        process_block(mixer2)
        inbox2.push(3, ev(3))                 # no due
        inbox2.push(4, ev(4, due=480))        # due == start
        process_block(mixer2)
        self.assertEqual(event_calls(synth2), [
            ('event', 3, 3, 480),
            ('event', 4, 4, 480),
        ])
        st2 = mixer2.status()
        self.assertEqual(st2['events'], 2)
        self.assertEqual(st2['timeline_late'], 0)
        self.assertEqual(st2['timeline_late_samples'], 0)

        # due<start followed by no-due keeps original drain positions.
        mixer3, inbox3, synth3 = make_mixer(scheduler_enabled=True)
        process_block(mixer3)
        inbox3.push(5, ev(5, due=50))
        inbox3.push(6, ev(6))
        process_block(mixer3)
        self.assertEqual(event_calls(synth3), [
            ('event', 5, 5, 480),
            ('event', 6, 6, 480),
        ])
        self.assertEqual(mixer3.status()['due_scheduler']['late'], 1)
        self.assertEqual(mixer3.status()['due_scheduler']['late_samples'], 430)

    def test_future_due_submitted_then_phase3_phase4_due_order(self):
        mixer, inbox, synth = make_mixer()
        inbox.push(1, ev(1, due=200))
        inbox.push(2, ev(2, due=100))
        process_block(mixer)
        # Submitted in drain order but applied in effective_due order.
        self.assertEqual(event_calls(synth), [
            ('event', 2, 2, 100),
            ('event', 1, 1, 200),
        ])
        st = mixer.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['timeline_pending'], 0)
        self.assertEqual(st['timeline_late'], 0)

        # Equal due preserves submit/drain order (admission_seq).
        mixer2, inbox2, synth2 = make_mixer()
        inbox2.push(1, ev(1, due=150))
        inbox2.push(2, ev(2, due=150))
        process_block(mixer2)
        self.assertEqual(event_calls(synth2), [
            ('event', 1, 1, 150),
            ('event', 2, 2, 150),
        ])

    def test_old_pending_and_new_submission_merge_order(self):
        # Same effective_due: old pending admission_seq comes before new.
        mixer, inbox, synth = make_mixer()
        self.assertTrue(mixer.schedule(1, ev(1), due_sample=100))
        inbox.push(2, ev(2, due=100))
        process_block(mixer)
        self.assertEqual(event_calls(synth), [
            ('event', 1, 1, 100),
            ('event', 2, 2, 100),
        ])
        st = mixer.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['timeline_pending'], 0)

        # Effective due dominates across old/new; later old pending stays
        # ordered by due.
        mixer2, inbox2, synth2 = make_mixer()
        self.assertTrue(mixer2.schedule(1, ev(1), due_sample=200))
        inbox2.push(2, ev(2, due=100))
        process_block(mixer2)
        self.assertEqual(event_calls(synth2), [
            ('event', 2, 2, 100),
            ('event', 1, 1, 200),
        ])

    def test_future_due_cross_block_and_half_open_boundary(self):
        mixer, inbox, synth = make_mixer()
        inbox.push(1, ev(1, due=HOP + 100))
        process_block(mixer)  # [0, 480): due 580 not due yet
        st = mixer.status()
        self.assertEqual(st['events'], 0)
        self.assertEqual(st['timeline_pending'], 1)
        process_block(mixer)  # [480, 960): offset 100
        self.assertEqual(event_calls(synth), [('event', 1, 1, 580)])
        st = mixer.status()
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['timeline_pending'], 0)

        # requested == block_end stays pending (half-open) and resolves at
        # the next block's at_start phase.
        mixer2, inbox2, synth2 = make_mixer()
        inbox2.push(2, ev(2, due=HOP))
        process_block(mixer2)
        st2 = mixer2.status()
        self.assertEqual(st2['events'], 0)
        self.assertEqual(st2['timeline_pending'], 1)
        process_block(mixer2)
        self.assertEqual(event_calls(synth2), [('event', 2, 2, HOP)])
        self.assertEqual(mixer2.status()['events'], 1)
        self.assertEqual(mixer2.status()['timeline_pending'], 0)

    def test_zero_length_block_handles_due_boundaries(self):
        mixer, inbox, synth = make_mixer()
        inbox.push(1, ev(1, due=0))
        inbox.push(2, ev(2, due=HOP))
        process_block(mixer, n=0)
        self.assertEqual(event_calls(synth), [('event', 1, 1, 0)])
        st = mixer.status()
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['timeline_pending'], 1)
        self.assertEqual(st['sample_pos'], 0)
        # due == block_end stays pending across [0, 480); next block's
        # phase-1 at_start resolves it at sample 480.
        process_block(mixer)
        self.assertEqual(mixer.status()['events'], 1)
        self.assertEqual(mixer.status()['timeline_pending'], 1)
        self.assertEqual(mixer.status()['sample_pos'], HOP)
        process_block(mixer)
        self.assertEqual(event_calls(synth), [
            ('event', 1, 1, 0),
            ('event', 2, 2, HOP),
        ])
        self.assertEqual(mixer.status()['events'], 2)
        self.assertEqual(mixer.status()['timeline_pending'], 0)


class CapacityCapAndClearTests(unittest.TestCase):
    def test_inbox_due_capacity_rejection_counts_without_event_cap(self):
        mixer, inbox, synth = make_mixer(scheduler_enabled=True)
        for i in range(512):
            self.assertTrue(mixer.schedule(
                0, ev(1000 + i, event='ui.tick'), due_sample=100000 + i))
        inbox.push(1, ev(1, due=100))       # future submit rejected
        inbox.push(2, ev(2))                # no due immediate
        inbox.push(3, ev(3))                # no due immediate
        process_block(mixer)
        self.assertEqual(event_calls(synth), [
            ('event', 2, 2, 0),
            ('event', 3, 3, 0),
        ])
        st = mixer.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['dropped_events'], 0)
        self.assertEqual(st['timeline_pending'], 512)
        self.assertEqual(st['timeline_rejected_capacity'], 1)
        self.assertEqual(st['timeline_late'], 0)
        self.assertEqual(st['due_scheduler'], {
            'inbox_due_rejected': 1,
            'timeline_rejected_capacity': 1,
            'late': 0,
            'late_samples': 0,
            'dropped': 0,
        })

    def test_shared_event_cap_across_phases_and_dropped_count(self):
        mixer, inbox, synth = make_mixer(scheduler_enabled=True)
        self.assertTrue(mixer.schedule(1, ev(1), due_sample=0))    # phase1
        self.assertTrue(mixer.schedule(2, ev(2), due_sample=100))  # phase1 later
        inbox.push(3, ev(3))                 # phase2 immediate
        inbox.push(4, ev(4, due=100))        # phase2 future -> phase4
        inbox.push(5, ev(5, due=0))          # phase2 immediate (due==start)
        process_block(mixer)
        # Cap 2 is shared: phase1 seq1 and phase2 seq3 apply; phase2 seq5,
        # phase1 later seq2 and phase4 seq4 are dropped.
        self.assertEqual(event_calls(synth), [
            ('event', 1, 1, 0),
            ('event', 3, 3, 0),
        ])
        st = mixer.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['dropped_events'], 3)
        self.assertEqual(st['timeline_pending'], 0)
        self.assertEqual(st['timeline_cancelled'], 0)
        self.assertEqual(st['due_scheduler']['dropped'], 3)

    def test_late_counts_and_cap_include_late_event_over_cap(self):
        mixer, inbox, synth = make_mixer(scheduler_enabled=True)
        process_block(mixer)  # start 480
        inbox.push(1, ev(1, due=100))  # late 380
        inbox.push(2, ev(2, due=400))  # late 80
        inbox.push(3, ev(3, due=480))  # on-time -> over cap dropped
        process_block(mixer)
        self.assertEqual(event_calls(synth), [
            ('event', 1, 1, 480),
            ('event', 2, 2, 480),
        ])
        st = mixer.status()
        self.assertEqual(st['events'], 2)
        self.assertEqual(st['dropped_events'], 1)
        self.assertEqual(st['timeline_late'], 2)
        self.assertEqual(st['timeline_late_samples'], 460)
        self.assertEqual(st['due_scheduler']['late'], 2)
        self.assertEqual(st['due_scheduler']['late_samples'], 460)
        self.assertEqual(st['due_scheduler']['dropped'], 1)

    def test_clear_and_session_closed_cutoffs_before_and_after(self):
        # A: old pending later op cut by batch clear -> skipped, not dropped.
        mixer, inbox, synth = make_mixer(scheduler_enabled=True)
        self.assertTrue(mixer.schedule(5, ev(1), due_sample=100))
        inbox.push(5, Control('clear'))
        process_block(mixer)
        self.assertEqual(event_calls(synth), [])
        st = mixer.status()
        self.assertEqual(st['events'], 0)
        self.assertEqual(st['dropped_events'], 0)
        self.assertEqual(st['timeline_cancelled'], 1)
        self.assertEqual(st['sessions_cleared'], 1)
        self.assertEqual(st['timeline_pending'], 0)

        # B: future due submitted before clear in same batch is cancelled.
        mixer2, inbox2, synth2 = make_mixer()
        inbox2.push(5, ev(1, due=100))
        inbox2.push(5, Control('clear'))
        process_block(mixer2)
        self.assertEqual(event_calls(synth2), [])
        st2 = mixer2.status()
        self.assertEqual(st2['events'], 0)
        self.assertEqual(st2['dropped_events'], 0)
        self.assertEqual(st2['timeline_cancelled'], 1)
        self.assertEqual(st2['sessions_cleared'], 1)
        self.assertEqual(st2['timeline_pending'], 0)

        # C: clear before future due submit applies in original position:
        # the later command survives and triggers at its due sample.
        mixer3, inbox3, synth3 = make_mixer()
        inbox3.push(5, Control('clear'))
        inbox3.push(5, ev(1, due=100))
        process_block(mixer3)
        self.assertEqual(event_calls(synth3), [('event', 5, 1, 100)])
        self.assertEqual(clear_calls(synth3), [('clear_session', 5)])
        st3 = mixer3.status()
        self.assertEqual(st3['events'], 1)
        self.assertEqual(st3['timeline_cancelled'], 0)
        self.assertEqual(st3['sessions_cleared'], 1)
        self.assertEqual(st3['timeline_pending'], 0)

        # D: clear between two future events in one batch cancels only the
        # earlier admitted one; the later one still triggers.
        mixer4, inbox4, synth4 = make_mixer()
        inbox4.push(5, ev(1, due=100))
        inbox4.push(5, Control('clear'))
        inbox4.push(5, ev(2, due=100))
        process_block(mixer4)
        self.assertEqual(event_calls(synth4), [('event', 5, 2, 100)])
        st4 = mixer4.status()
        self.assertEqual(st4['events'], 1)
        self.assertEqual(st4['dropped_events'], 0)
        self.assertEqual(st4['timeline_cancelled'], 1)
        self.assertEqual(st4['sessions_cleared'], 1)
        self.assertEqual(st4['timeline_pending'], 0)

        # E: SessionClosed batch cutoff behaves like clear for old later ops.
        mixer5, inbox5, synth5 = make_mixer()
        self.assertTrue(mixer5.schedule(7, ev(1), due_sample=100))
        inbox5.push(7, SessionClosed())
        process_block(mixer5)
        self.assertEqual(event_calls(synth5), [])
        st5 = mixer5.status()
        self.assertEqual(st5['events'], 0)
        self.assertEqual(st5['dropped_events'], 0)
        self.assertEqual(st5['timeline_cancelled'], 1)
        self.assertEqual(st5['sessions_cleared'], 1)

        # F: clear-skipped old pending op does not consume the event cap.
        mixer6, inbox6, synth6 = make_mixer()
        self.assertTrue(mixer6.schedule(5, ev(1), due_sample=100))
        inbox6.push(5, Control('clear'))
        inbox6.push(6, ev(2))
        inbox6.push(6, ev(3))
        process_block(mixer6)
        self.assertEqual(event_calls(synth6), [
            ('event', 6, 2, 0),
            ('event', 6, 3, 0),
        ])
        st6 = mixer6.status()
        self.assertEqual(st6['events'], 2)
        self.assertEqual(st6['dropped_events'], 0)
        self.assertEqual(st6['timeline_cancelled'], 1)
        self.assertEqual(st6['timeline_pending'], 0)

    def test_batch_layer_and_clear_keep_original_order(self):
        mixer, inbox, synth = make_mixer()
        inbox.push(1, layer_on('rain'))
        inbox.push(1, ev(1, due=100))
        inbox.push(1, Control('clear'))
        inbox.push(2, ev(2, due=100))
        process_block(mixer)
        self.assertEqual(event_calls(synth), [('event', 2, 2, 100)])
        self.assertEqual(synth.layers, {})
        # Layer was applied before clear; sid1's future due event submitted
        # before the clear was cancelled; sid2's event after clear survives.
        st = mixer.status()
        self.assertEqual(st['layers'], 1)
        self.assertEqual(st['sessions_cleared'], 1)
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['timeline_cancelled'], 1)
        self.assertEqual(st['timeline_pending'], 0)


class StatusAndScheduleTests(unittest.TestCase):
    def test_status_default_unchanged_and_enabled_fixed_keys(self):
        mixer, _, _ = make_mixer(scheduler_enabled=False)
        st = mixer.status()
        self.assertEqual(set(st), OLD_STATUS_KEYS)
        self.assertNotIn('due_scheduler', st)
        self.assertNotIn('inbox_due_rejected', st)
        # Even after using due path, default keys stay unchanged.
        self.assertTrue(mixer.schedule(1, ev(1), due_sample=0))
        process_block(mixer)
        self.assertEqual(set(mixer.status()), OLD_STATUS_KEYS)
        self.assertNotIn('due_scheduler', mixer.status())

        enabled, _, _ = make_mixer(scheduler_enabled=True)
        st2 = enabled.status()
        self.assertEqual(set(st2), OLD_STATUS_KEYS | {'due_scheduler'})
        self.assertEqual(set(st2['due_scheduler']), DUE_KEYS)
        self.assertEqual(st2['due_scheduler']['inbox_due_rejected'], 0)
        self.assertEqual(st2['due_scheduler']['timeline_rejected_capacity'], 0)
        self.assertEqual(st2['due_scheduler']['late'], 0)
        self.assertEqual(st2['due_scheduler']['late_samples'], 0)
        self.assertEqual(st2['due_scheduler']['dropped'], 0)

    def test_schedule_event_due_field_and_argument_conflict(self):
        mixer, _, synth = make_mixer()
        # Event's own due_sample used when argument omitted.
        self.assertTrue(mixer.schedule(1, ev(1, due=100)))
        # Same value provided both ways accepted once.
        self.assertTrue(mixer.schedule(2, ev(2, due=200), due_sample=200))
        st = mixer.status()
        self.assertEqual(st['timeline_pending'], 2)
        # Conflict raises ValueError without mutating timeline.
        with self.assertRaises(ValueError):
            mixer.schedule(3, ev(3, due=300), due_sample=301)
        self.assertEqual(mixer.status()['timeline_pending'], 2)
        # Non-Event due rejection unchanged; invalid values flow to Timeline.
        with self.assertRaises(ValueError):
            mixer.schedule(1, Control('clear'), due_sample=10)
        for bad in (-1, True, False, 1.0, '10'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    mixer.schedule(1, ev(9, due=bad))
        process_block(mixer)
        self.assertEqual(event_calls(synth), [
            ('event', 1, 1, 100),
            ('event', 2, 2, 200),
        ])
        self.assertEqual(mixer.status()['timeline_pending'], 0)


class ClockOriginTests(unittest.TestCase):
    def test_audio_reopen_keeps_same_clock_position_and_drops_pending(self):
        clock = SampleClock(RATE)
        mixer, inbox, synth = make_mixer(clock=clock,
                                         scheduler_enabled=True)
        clock.advance(HOP)
        self.assertTrue(mixer.schedule(1, ev(1), due_sample=1500))
        process_block(mixer)  # start 480, due 1500 is future (pending)
        self.assertEqual(mixer.status()['timeline_pending'], 1)
        self.assertEqual(mixer.status()['events'], 0)
        position_before = clock.position
        inbox.push(2, ev(2))
        # Audio reopen cleanup keeps the same SampleClock/position and drops
        # queued inbox + pending timeline operations.
        mixer.discard_pending()
        self.assertIs(mixer._clock, clock)
        self.assertEqual(clock.position, position_before)
        st = mixer.status()
        self.assertEqual(st['timeline_pending'], 0)
        self.assertEqual(st['timeline_cancelled'], 1)
        self.assertEqual(st['events'], 0)
        self.assertEqual(st['sample_pos'], position_before)
        # A new mixer over the same clock/reused position starts from the
        # preserved origin; old pending does not fire.
        mixer2 = HapticMixer(inbox=FakeInbox(), synth=RecordingSynth(),
                             clock=clock)
        self.assertEqual(mixer2.status()['sample_pos'], position_before)
        self.assertEqual(mixer2.status()['timeline_pending'], 0)
        self.assertTrue(mixer2.schedule(3, ev(3),
                                        due_sample=position_before + 100))
        process_block(mixer2)
        self.assertEqual(event_calls(mixer2.synth), [
            ('event', 3, 3, position_before + 100)])
        self.assertEqual(clock.position, position_before)

    def test_no_audio_does_not_advance_position(self):
        mixer, inbox, synth = make_mixer(scheduler_enabled=True)
        # Internal clock: zero-length blocks (enabled and disabled) do not
        # advance; due==start still resolves without advancing.
        inbox.push(1, ev(1, due=0))
        process_block(mixer, n=0, enabled=True)
        self.assertEqual(mixer.status()['sample_pos'], 0)
        process_block(mixer, n=0, enabled=False)
        self.assertEqual(mixer.status()['sample_pos'], 0)
        # External clock is also never advanced by the mixer.
        clock = SampleClock(RATE)
        ext, _, _ = make_mixer(clock=clock)
        process_block(ext, n=0, enabled=True)
        process_block(ext, n=HOP, enabled=True)
        process_block(ext, n=0, enabled=False)
        self.assertEqual(clock.position, 0)
        self.assertEqual(ext.status()['sample_pos'], 0)

    def test_stop_start_new_clock_origin_invalidates_old_due(self):
        old_clock = SampleClock(RATE)
        old_mixer, _, old_synth = make_mixer(
            clock=old_clock, scheduler_enabled=True)
        old_clock.advance(HOP)
        self.assertTrue(old_mixer.schedule(1, ev(1), due_sample=1000))
        process_block(old_mixer)  # start 480; old due 1000 still pending
        self.assertEqual(old_mixer.status()['timeline_pending'], 1)
        # Stop discards pending; start creates a fresh clock at origin 0.
        old_mixer.discard_pending()
        new_clock = SampleClock(RATE)
        new_mixer, _, new_synth = make_mixer(
            clock=new_clock, scheduler_enabled=True)
        self.assertIsNot(new_clock, old_clock)
        self.assertEqual(new_clock.position, 0)
        self.assertEqual(new_mixer.status()['sample_pos'], 0)
        self.assertEqual(new_mixer.status()['timeline_pending'], 0)
        self.assertEqual(new_mixer.status()['events'], 0)
        # Old due_sample=1000 is not carried across restart.  The fresh run
        # crosses sample 1000 on its new clock without any event firing.
        for _ in range(3):
            new_clock.advance(HOP)
            process_block(new_mixer)
        self.assertEqual(event_calls(new_synth), [])
        self.assertEqual(new_mixer.status()['events'], 0)
        self.assertEqual(new_mixer.status()['sample_pos'], 3 * HOP)
        # Old run's mixer/clock stay stopped with no pending work left.
        self.assertEqual(old_mixer.status()['timeline_pending'], 0)
        self.assertEqual(old_clock.position, HOP)
        self.assertEqual(event_calls(old_synth), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
