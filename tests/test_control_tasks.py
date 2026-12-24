"""Tests for ds5.control_tasks P2-09 host-tick scheduler (ADR-0013)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import control_tasks  # noqa: E402
from ds5 import control_sink as cs  # noqa: E402
from ds5 import hidproto, triggers  # noqa: E402
from ds5.bridge import BridgeBackend  # noqa: E402
from ds5.control_tasks import (  # noqa: E402
    ControlTaskScheduler,
    ControlTaskSpec,
    TaskStartResult,
    TaskStep,
)


class FakeClock:
    def __init__(self, now=0.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance_ms(self, ms):
        self.now += float(ms) / 1000.0


class _FakeBt:
    def __init__(self):
        self.writes = []
        self.attempts = []

    def write_report(self, data):
        raw = bytes(data)
        self.attempts.append(raw)
        self.writes.append(raw)
        return len(raw)

    def read_report(self, size=78, timeout_ms=50):
        return None


class _FakeMic:
    def __init__(self):
        self.reset_calls = 0
        self.close_calls = 0

    def reset(self):
        self.reset_calls += 1

    def close(self):
        self.close_calls += 1


def _spec(task_id, fields, steps, duration_ms=100, release_on_end=True):
    return ControlTaskSpec(
        task_id=task_id,
        fields=tuple(fields),
        steps=tuple(TaskStep(at, values) for at, values in steps),
        duration_ms=duration_ms,
        release_on_end=release_on_end)


def _scheduler(mode='enforce', sink=None, *, max_tasks=16,
               owner='tasks', clock=None):
    sink = sink if sink is not None else cs.MemoryControlSink()
    coordinator = cs.ControlCoordinator(sink, mode=mode)
    scheduler = ControlTaskScheduler(
        coordinator, clock=clock or FakeClock(),
        max_tasks=max_tasks, owner=owner)
    return scheduler, coordinator, sink


class ValidationTests(unittest.TestCase):
    def test_task_step_and_spec_validation(self):
        with self.assertRaises(ValueError):
            TaskStep(-1, {'player_leds': 1})
        with self.assertRaises(ValueError):
            TaskStep(True, {'player_leds': 1})
        with self.assertRaises(ValueError):
            TaskStep(0, 'not-a-mapping')
        step = TaskStep(0, cs.LightState(player_leds=1, lightbar_rgb=(1, 2, 3)))
        self.assertEqual(dict(step.values), {
            'player_leds': 1, 'lightbar_rgb': (1, 2, 3)})
        with self.assertRaises(TypeError):
            step.values['player_leds'] = 2

        bad_kwargs = (
            dict(task_id='', fields=('player_leds',),
                 steps=(TaskStep(0, {'player_leds': 1}),)),
            dict(task_id='t', fields=(),
                 steps=(TaskStep(0, {'player_leds': 1}),)),
            dict(task_id='t', fields='player_leds',
                 steps=(TaskStep(0, {'player_leds': 1}),)),
            dict(task_id='t', fields=('player_leds', 'player_leds'),
                 steps=(TaskStep(0, {'player_leds': 1}),)),
            dict(task_id='t', fields=('bogus',),
                 steps=(TaskStep(0, {'bogus': 1}),)),
            dict(task_id='t', fields=('player_leds',), steps=()),
            dict(task_id='t', fields=('player_leds',),
                 steps=('not-a-step',)),
            dict(task_id='t', fields=('player_leds',),
                 steps=(TaskStep(10, {'player_leds': 1}),)),
            dict(task_id='t', fields=('player_leds',),
                 steps=(TaskStep(0, {'player_leds': 1}),
                        TaskStep(30, {'player_leds': 2}),
                        TaskStep(20, {'player_leds': 3})),
                 duration_ms=100),
            dict(task_id='t', fields=('player_leds',),
                 steps=(TaskStep(0, {'player_leds': 1}),
                        TaskStep(50, {'player_leds': 2})),
                 duration_ms=40),
            dict(task_id='t', fields=('player_leds',),
                 steps=(TaskStep(0, {'player_leds': 1}),),
                 duration_ms=-1),
            dict(task_id='t', fields=('player_leds',),
                 steps=(TaskStep(0, {'player_leds': 1}),),
                 duration_ms=True),
            dict(task_id='t', fields=('player_leds',),
                 steps=(TaskStep(0, {'player_leds': 1}),),
                 release_on_end=1),
            dict(task_id='t', fields=('player_leds',),
                 steps=(TaskStep(0, {'trigger_left': triggers.effect_off()}),)),
            dict(task_id='t', fields=('player_leds',),
                 steps=(TaskStep(0, {'player_leds': 1, 'bogus': 2}),)),
        )
        for kwargs in bad_kwargs:
            with self.subTest(kwargs=kwargs):
                params = dict(kwargs)
                params.setdefault('duration_ms', 100)
                with self.assertRaises(ValueError):
                    ControlTaskSpec(**params)

        for bad_trigger in (b'\x05' * 10, b'\x05' * 12, [0] * 11,
                            'not-bytes'):
            with self.subTest(bad_trigger=bad_trigger):
                with self.assertRaises(ValueError):
                    _spec('t', ('trigger_left',),
                          [(0, {'trigger_left': bad_trigger})])

        spec = _spec(
            't', ('trigger_left', 'player_leds'),
            [(0, {'trigger_left': bytearray(triggers.effect_off()),
                  'player_leds': 1}),
             (20, {'trigger_left': cs.TriggerPayload.effect_off()})],
            duration_ms=20)
        self.assertEqual(spec.fields, ('trigger_left', 'player_leds'))
        self.assertEqual(spec.steps[0].values['trigger_left'],
                         triggers.effect_off())
        self.assertEqual(spec.steps[0].values['player_leds'], 1)
        self.assertEqual(spec.steps[1].values['trigger_left'],
                         triggers.effect_off())
        with self.assertRaises(Exception):
            spec.task_id = 'other'

    def test_task_id_validation_rejects_unsafe_values(self):
        base = dict(
            fields=('player_leds',),
            steps=(TaskStep(0, {'player_leds': 1}),),
            duration_ms=20)
        bad_ids = (
            '', ' ', 'bad id', 'bad\tid', 'bad\nid', 'bad\rid',
            'bad\x00id', 'bad\x1fid', 'bad/id', 'bad@id', 'bad"id',
            'bad\\id', 'bad;id', 'bad\u00e9id', '\u4e2d\u6587',
            'a' * (control_tasks.MAX_TASK_ID_LEN + 1),
            None, 123, True, b'task', ['task'],
        )
        for bad in bad_ids:
            with self.subTest(task_id=bad):
                with self.assertRaises(ValueError) as ctx:
                    ControlTaskSpec(task_id=bad, **base)
                self.assertIsInstance(ctx.exception,
                                      control_tasks.ControlTaskError)
                self.assertEqual(ctx.exception.code,
                                 'control_task_invalid_id')
                self.assertEqual(str(ctx.exception),
                                 'control_task_invalid_id')

        valid_ids = (
            'a', 'A-Z_0.9:', 'task-1:foo.bar_baz',
            'a' * control_tasks.MAX_TASK_ID_LEN,
        )
        for good in valid_ids:
            with self.subTest(task_id=good):
                spec = ControlTaskSpec(task_id=good, **base)
                self.assertEqual(spec.task_id, good)

    def test_scheduler_rejects_mutated_invalid_task_id_without_claim(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        spec = _spec('valid', ('player_leds',),
                     [(0, {'player_leds': 1})], duration_ms=20)
        # Bypass the frozen dataclass constructor to exercise the scheduler's
        # own defensive validation of a live spec.
        object.__setattr__(spec, 'task_id', 'bad id\n\x00')
        result = scheduler.start(spec)
        self.assertFalse(result)
        self.assertEqual(result.task_id, '')
        self.assertEqual(result.error_code, 'control_task_invalid_id')
        self.assertEqual(sink.writes, [])
        self.assertEqual(coordinator.snapshot()['claims'], [])
        self.assertEqual(scheduler.snapshot()['active_tasks'], [])
        self.assertEqual(scheduler.snapshot()['counters']['started'], 0)
        self.assertEqual(scheduler.snapshot()['last_error_code'],
                         'control_task_invalid_id')

    def test_no_unverified_named_trigger_apis(self):
        names = ('feedback', 'resistance', 'weapon', 'bow', 'vibration',
                 'feedback_effect', 'resistance_effect', 'weapon_effect',
                 'bow_effect', 'vibration_effect')
        for name in names:
            with self.subTest(name=name):
                self.assertFalse(hasattr(control_tasks, name))
                self.assertFalse(hasattr(ControlTaskScheduler, name))
        # Arbitrary raw 11-byte payloads are accepted without interpretation.
        raw = bytes(range(11))
        spec = _spec('raw', ('trigger_left',),
                     [(0, {'trigger_left': raw})], duration_ms=20)
        self.assertEqual(spec.steps[0].values['trigger_left'], raw)


class StartAndTickTests(unittest.TestCase):
    def test_start_enforce_claims_all_fields_without_writing(self):
        sink = cs.MemoryControlSink()
        coordinator = cs.ControlCoordinator(sink, mode='enforce')
        scheduler = ControlTaskScheduler(coordinator, clock=FakeClock())
        light = cs.LightState(
            lightbar_rgb=(1, 2, 3), led_brightness=9, player_leds=7,
            lightbar_setup=5)
        values = dict(light.as_dict())
        values['trigger_left'] = bytearray(triggers.effect_off())
        values['trigger_right'] = cs.TriggerPayload(bytes(range(11)))
        fields = ('trigger_left', 'trigger_right', 'lightbar_rgb',
                  'led_brightness', 'player_leds', 'lightbar_setup')
        spec = _spec('multi', fields, [(0, values)], duration_ms=40)

        result = scheduler.start(spec)
        self.assertIsInstance(result, TaskStartResult)
        self.assertTrue(result.ok)
        self.assertTrue(result)
        self.assertEqual(result.task_id, 'multi')
        self.assertEqual(sink.writes, [])
        claims = coordinator.snapshot()['claims']
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]['fields'], sorted(fields))
        self.assertEqual(claims[0]['owner'], 'tasks')
        snap = scheduler.snapshot()
        self.assertTrue(snap['enabled'])
        self.assertEqual(snap['mode'], 'enforce')
        self.assertEqual(snap['active_tasks'], [{
            'task_id': 'multi',
            'fields': sorted(fields),
            'owner': 'tasks',
        }])
        self.assertEqual(snap['pending_release'], [])
        self.assertEqual(snap['counters']['started'], 1)

        # schedule() is an alias for start().
        other = _spec('speaker', ('speaker_volume',),
                      [(0, {'speaker_volume': 5})], duration_ms=20)
        result2 = scheduler.schedule(other)
        self.assertTrue(result2.ok)
        self.assertEqual(scheduler.snapshot()['counters']['started'], 2)

    def test_off_and_observe_zero_write_no_task_created(self):
        spec = _spec('t1', ('trigger_left',),
                     [(0, {'trigger_left': triggers.effect_off()})])
        for mode in ('off', 'observe'):
            with self.subTest(mode=mode):
                clock = FakeClock()
                scheduler, coordinator, sink = _scheduler(
                    mode=mode, clock=clock)
                result = scheduler.start(spec)
                self.assertFalse(result)
                self.assertFalse(result.ok)
                self.assertEqual(result.error_code,
                                 'control_mode_not_enforce')
                self.assertEqual(sink.writes, [])
                self.assertEqual(coordinator.snapshot()['claims'], [])
                snap = scheduler.snapshot()
                self.assertFalse(snap['enabled'])
                self.assertEqual(snap['mode'], mode)
                self.assertEqual(snap['active_tasks'], [])
                self.assertEqual(snap['pending_release'], [])
                self.assertEqual(snap['counters']['started'], 0)
                scheduler.tick(now=clock.now)
                self.assertEqual(sink.writes, [])

    def test_first_tick_writes_at_zero_and_multistep_with_duration_release(
            self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        spec = _spec('led', ('player_leds',),
                     [(0, {'player_leds': 1}),
                      (40, {'player_leds': 2}),
                      (80, {'player_leds': 3})],
                     duration_ms=100)
        self.assertTrue(scheduler.start(spec).ok)
        self.assertEqual(sink.writes, [])

        scheduler.tick(now=0.0)
        self.assertEqual(len(sink.writes), 1)
        self.assertEqual(sink.writes[0]['fields'], ['player_leds'])
        self.assertEqual(sink.writes[0]['values'], {'player_leds': 1})
        self.assertFalse(sink.writes[0]['release'])
        self.assertEqual(sink.writes[0]['valid_flags'], {
            'valid_flag0': 0, 'valid_flag1': 0x10, 'valid_flag2': 0})
        self.assertEqual(sink.writes[0]['report'][0], 0x31)
        self.assertEqual(sink.writes[0]['report'][3 + 43], 1)

        scheduler.tick(now=0.02)
        self.assertEqual(len(sink.writes), 1)
        scheduler.tick(now=0.039)
        self.assertEqual(len(sink.writes), 1)
        scheduler.tick(now=0.04)
        self.assertEqual(len(sink.writes), 2)
        self.assertEqual(sink.writes[1]['values'], {'player_leds': 2})
        scheduler.tick(now=0.08)
        self.assertEqual(len(sink.writes), 3)
        self.assertEqual(sink.writes[2]['values'], {'player_leds': 3})
        scheduler.tick(now=0.099)
        self.assertEqual(len(sink.writes), 3)
        self.assertEqual(len(scheduler.snapshot()['active_tasks']), 1)

        scheduler.tick(now=0.1)
        self.assertEqual(len(sink.writes), 4)
        release = sink.writes[-1]
        self.assertTrue(release['release'])
        self.assertEqual(release['fields'], [])
        self.assertEqual(release['values'], {})
        self.assertEqual(release['valid_flags'], {
            'valid_flag0': 0,
            'valid_flag1': hidproto.VALID_FLAG1_RELEASE_LEDS,
            'valid_flag2': 0,
        })
        self.assertEqual(release['report'][3], 0)
        self.assertEqual(release['report'][4],
                         hidproto.VALID_FLAG1_RELEASE_LEDS)
        self.assertEqual(release['report'][3 + 43], 0)
        self.assertEqual(release['report'][3 + 44:3 + 47], bytes(3))

        snap = scheduler.snapshot()
        self.assertEqual(snap['active_tasks'], [])
        self.assertEqual(snap['pending_release'], [])
        self.assertEqual(snap['counters'], {
            'started': 1, 'cancelled': 0, 'finished': 1,
            'writes': 3, 'releases': 1, 'release_failures': 0,
            'stale_claims': 0,
        })
        self.assertEqual(coordinator.snapshot()['claims'], [])

    def test_multifield_single_claim_raw_triggers_and_lightstate_bytes(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        fields = ('trigger_left', 'trigger_right', 'lightbar_rgb',
                  'led_brightness', 'player_leds', 'lightbar_setup')
        light = cs.LightState(
            lightbar_rgb=(1, 2, 3), led_brightness=9, player_leds=7,
            lightbar_setup=5)
        values = dict(light.as_dict())
        values['trigger_left'] = bytearray(triggers.effect_off())
        values['trigger_right'] = cs.TriggerPayload(bytes(range(11)))
        spec = _spec('multi', fields, [(0, values)], duration_ms=40)
        self.assertTrue(scheduler.start(spec).ok)
        self.assertEqual(len(coordinator.snapshot()['claims']), 1)
        self.assertEqual(sink.writes, [])

        scheduler.tick(now=0.0)
        self.assertEqual(len(sink.writes), 1)
        record = sink.writes[0]
        self.assertEqual(record['fields'], sorted(fields))
        self.assertEqual(record['valid_flags'], {
            'valid_flag0': (
                hidproto.VALID_FLAG0_LEFT_TRIGGER
                | hidproto.VALID_FLAG0_RIGHT_TRIGGER),
            'valid_flag1': (
                hidproto.VALID_FLAG1_LIGHTBAR_CONTROL
                | hidproto.VALID_FLAG1_PLAYER_LEDS),
            'valid_flag2': hidproto.VALID_FLAG2_LIGHTBAR_SETUP,
        })
        self.assertEqual(record['values']['trigger_left'],
                         triggers.effect_off())
        self.assertEqual(record['values']['trigger_right'],
                         bytes(range(11)))
        report = record['report']
        self.assertEqual(report[0], 0x31)
        self.assertEqual(report[3], 0x0C)
        self.assertEqual(report[4], 0x14)
        self.assertEqual(report[3 + 38], 0x02)
        common = report[3:50]
        self.assertEqual(cs.read_field_from_common(common, 'trigger_left'),
                         triggers.effect_off())
        self.assertEqual(cs.read_field_from_common(common, 'trigger_right'),
                         bytes(range(11)))
        self.assertEqual(cs.read_field_from_common(common, 'lightbar_rgb'),
                         (1, 2, 3))
        self.assertEqual(
            cs.read_field_from_common(common, 'led_brightness'), 9)
        self.assertEqual(cs.read_field_from_common(common, 'player_leds'), 7)
        self.assertEqual(
            cs.read_field_from_common(common, 'lightbar_setup'), 5)

        # Releasing the multi-field task only writes owned sides/fields.
        scheduler.tick(now=0.04)
        release_records = [r for r in sink.writes if r['release']]
        self.assertEqual(len(release_records), 2)
        self.assertEqual(release_records[0]['fields'],
                         ['trigger_left', 'trigger_right'])
        self.assertEqual(release_records[0]['values'], {
            'trigger_left': triggers.effect_off(),
            'trigger_right': triggers.effect_off(),
        })
        self.assertEqual(release_records[0]['valid_flags'], {
            'valid_flag0': 0x0C, 'valid_flag1': 0, 'valid_flag2': 0})
        self.assertEqual(release_records[1]['fields'], [])
        self.assertEqual(release_records[1]['valid_flags'], {
            'valid_flag0': 0,
            'valid_flag1': hidproto.VALID_FLAG1_RELEASE_LEDS,
            'valid_flag2': 0,
        })

        # Passing LightState directly as step values is also normalized.
        scheduler2, _coord2, sink2 = _scheduler(clock=FakeClock(0.0))
        led_fields = ('lightbar_rgb', 'led_brightness', 'player_leds',
                      'lightbar_setup')
        spec2 = _spec('ledstate', led_fields,
                      [(0, cs.LightState(
                          lightbar_rgb=(4, 5, 6), led_brightness=8,
                          player_leds=9, lightbar_setup=1))],
                      duration_ms=20)
        self.assertTrue(scheduler2.start(spec2).ok)
        scheduler2.tick(now=0.0)
        self.assertEqual(len(sink2.writes), 1)
        record2 = sink2.writes[0]
        self.assertEqual(record2['values'], {
            'lightbar_rgb': (4, 5, 6),
            'led_brightness': 8,
            'player_leds': 9,
            'lightbar_setup': 1,
        })
        self.assertEqual(record2['valid_flags'], {
            'valid_flag0': 0,
            'valid_flag1': (hidproto.VALID_FLAG1_LIGHTBAR_CONTROL
                            | hidproto.VALID_FLAG1_PLAYER_LEDS),
            'valid_flag2': hidproto.VALID_FLAG2_LIGHTBAR_SETUP,
        })

    def test_tick_without_now_uses_injected_clock_and_catches_up_steps(self):
        clock = FakeClock(0.0)
        scheduler, _coord, sink = _scheduler(clock=clock)
        spec = _spec('led', ('player_leds',),
                     [(0, {'player_leds': 1}),
                      (20, {'player_leds': 2})],
                     duration_ms=40)
        self.assertTrue(scheduler.start(spec).ok)
        clock.advance_ms(20)
        self.assertEqual(sink.writes, [])
        scheduler.tick()
        self.assertEqual([r['values'] for r in sink.writes],
                         [{'player_leds': 1}, {'player_leds': 2}])
        self.assertEqual(len(scheduler.snapshot()['active_tasks']), 1)
        clock.advance_ms(20)
        scheduler.tick()
        self.assertEqual(len(sink.writes), 3)
        self.assertTrue(sink.writes[-1]['release'])
        self.assertEqual(scheduler.snapshot()['active_tasks'], [])

    def test_overlap_rejected_without_half_state(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        first = _spec(
            'first', ('trigger_left', 'player_leds'),
            [(0, {'trigger_left': triggers.effect_off(),
                  'player_leds': 1})])
        self.assertTrue(scheduler.start(first).ok)
        second = _spec(
            'second', ('player_leds', 'lightbar_rgb'),
            [(0, {'player_leds': 2})])
        result = scheduler.start(second)
        self.assertFalse(result)
        self.assertEqual(result.error_code, 'control_task_conflict')
        self.assertEqual(sink.writes, [])
        claims = coordinator.snapshot()['claims']
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]['fields'],
                         ['player_leds', 'trigger_left'])
        snap = scheduler.snapshot()
        self.assertEqual([t['task_id'] for t in snap['active_tasks']],
                         ['first'])
        self.assertEqual(snap['counters']['started'], 1)
        self.assertEqual(snap['errors'], 1)
        self.assertEqual(snap['last_error_code'], 'control_task_conflict')

    def test_release_on_end_false_holds_claim_until_cancel(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        spec = _spec('held', ('player_leds',),
                     [(0, {'player_leds': 1})],
                     duration_ms=20, release_on_end=False)
        self.assertTrue(scheduler.start(spec).ok)
        scheduler.tick(now=0.0)
        self.assertEqual(len(sink.writes), 1)
        scheduler.tick(now=0.02)
        self.assertEqual(len(sink.writes), 1)
        self.assertEqual(len(coordinator.snapshot()['claims']), 1)
        snap = scheduler.snapshot()
        self.assertEqual([t['task_id'] for t in snap['active_tasks']],
                         ['held'])
        self.assertEqual(snap['pending_release'], [])
        self.assertEqual(snap['counters']['finished'], 1)
        scheduler.tick(now=0.04)
        self.assertEqual(len(sink.writes), 1)

        self.assertTrue(scheduler.cancel('held'))
        scheduler.tick(now=0.06)
        self.assertEqual(len(sink.writes), 2)
        self.assertTrue(sink.writes[-1]['release'])
        self.assertEqual(coordinator.snapshot()['claims'], [])
        self.assertEqual(scheduler.snapshot()['active_tasks'], [])

    def test_task_limit_duplicate_id_and_reuse_after_release(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(
            clock=clock, max_tasks=2)
        t1 = _spec('t1', ('trigger_left',),
                   [(0, {'trigger_left': triggers.effect_off()})])
        t2 = _spec('t2', ('trigger_right',),
                   [(0, {'trigger_right': triggers.effect_off()})])
        t3 = _spec('t3', ('player_leds',),
                   [(0, {'player_leds': 1})])
        self.assertTrue(scheduler.start(t1).ok)
        self.assertTrue(scheduler.start(t2).ok)
        limited = scheduler.start(t3)
        self.assertFalse(limited)
        self.assertEqual(limited.error_code, 'control_task_limit')
        duplicate = scheduler.start(_spec(
            't1', ('player_leds',), [(0, {'player_leds': 2})]))
        self.assertFalse(duplicate)
        self.assertEqual(duplicate.error_code, 'control_task_duplicate')
        self.assertEqual(len(coordinator.snapshot()['claims']), 2)
        self.assertEqual(scheduler.snapshot()['counters']['started'], 2)
        self.assertEqual(sink.writes, [])

        scheduler.cancel_all()
        self.assertEqual(coordinator.snapshot()['claims'], [])
        self.assertEqual(len(coordinator.sink.release_calls), 2)
        writes_after_release = len(sink.writes)
        self.assertTrue(scheduler.start(t1).ok)
        self.assertEqual(scheduler.snapshot()['counters']['started'], 3)
        self.assertEqual(len(coordinator.snapshot()['claims']), 1)
        self.assertEqual(len(sink.writes), writes_after_release)


class CancelAndReleaseTests(unittest.TestCase):
    def test_cancel_idempotent_and_releases_on_next_tick_without_steps(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        spec = _spec('led', ('player_leds',),
                     [(0, {'player_leds': 1}),
                      (40, {'player_leds': 2}),
                      (80, {'player_leds': 3})],
                     duration_ms=100)
        self.assertTrue(scheduler.start(spec).ok)
        scheduler.tick(now=0.0)
        self.assertEqual(len(sink.writes), 1)
        writes_before = len(sink.writes)

        self.assertTrue(scheduler.cancel('led'))
        self.assertFalse(scheduler.cancel('led'))
        self.assertFalse(scheduler.cancel('unknown'))
        self.assertEqual(len(sink.writes), writes_before)
        self.assertEqual(len(coordinator.snapshot()['claims']), 1)
        self.assertEqual(scheduler.snapshot()['counters']['cancelled'], 1)

        scheduler.tick(now=0.04)
        self.assertEqual(len(sink.writes), writes_before + 1)
        self.assertTrue(sink.writes[-1]['release'])
        self.assertEqual(sink.writes[-1]['valid_flags']['valid_flag1'],
                         hidproto.VALID_FLAG1_RELEASE_LEDS)
        self.assertEqual(coordinator.snapshot()['claims'], [])
        snap = scheduler.snapshot()
        self.assertEqual(snap['active_tasks'], [])
        self.assertEqual(snap['pending_release'], [])
        self.assertEqual(snap['counters'], {
            'started': 1, 'cancelled': 1, 'finished': 0,
            'writes': 1, 'releases': 1, 'release_failures': 0,
            'stale_claims': 0,
        })
        self.assertFalse(scheduler.cancel('led'))
        scheduler.tick(now=0.08)
        self.assertEqual(len(sink.writes), writes_before + 1)

    def test_cancel_before_first_tick_skips_all_steps_and_releases(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        spec = _spec('trig', ('trigger_left',),
                     [(0, {'trigger_left': bytes(range(11))})],
                     duration_ms=100)
        self.assertTrue(scheduler.start(spec).ok)
        self.assertTrue(scheduler.cancel('trig'))
        self.assertEqual(sink.writes, [])
        scheduler.tick(now=0.0)
        self.assertEqual(len(sink.writes), 1)
        release = sink.writes[0]
        self.assertTrue(release['release'])
        self.assertEqual(release['fields'], ['trigger_left'])
        self.assertEqual(release['values'], {
            'trigger_left': triggers.effect_off()})
        self.assertEqual(release['valid_flags'], {
            'valid_flag0': hidproto.VALID_FLAG0_LEFT_TRIGGER,
            'valid_flag1': 0, 'valid_flag2': 0})
        self.assertEqual(coordinator.snapshot()['claims'], [])
        self.assertEqual(scheduler.snapshot()['counters']['cancelled'], 1)
        self.assertEqual(scheduler.snapshot()['counters']['writes'], 0)

    def test_lifo_release_order_when_tasks_finish_same_tick(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        first = _spec('first', ('trigger_left',),
                      [(0, {'trigger_left': triggers.effect_off()})],
                      duration_ms=20)
        second = _spec('second', ('player_leds',),
                       [(0, {'player_leds': 1})], duration_ms=20)
        self.assertTrue(scheduler.start(first).ok)
        self.assertTrue(scheduler.start(second).ok)
        scheduler.tick(now=0.0)
        self.assertEqual(len(sink.writes), 2)
        self.assertEqual(sink.release_calls, [])

        scheduler.tick(now=0.02)
        self.assertEqual(len(sink.release_calls), 2)
        self.assertEqual(sink.release_calls[0]['fields'], ['player_leds'])
        self.assertEqual(sink.release_calls[1]['fields'], ['trigger_left'])
        self.assertTrue(all(call['ok'] for call in sink.release_calls))
        snap = scheduler.snapshot()
        self.assertEqual(snap['active_tasks'], [])
        self.assertEqual(snap['pending_release'], [])
        self.assertEqual(snap['counters']['finished'], 2)
        self.assertEqual(snap['counters']['releases'], 2)
        self.assertEqual(coordinator.snapshot()['claims'], [])

    def test_cancel_all_and_shutdown_lifo_idempotent_own_claims_only(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        speaker = coordinator.claim({'speaker_volume'}, owner='engine')
        self.assertTrue(coordinator.write(speaker, {'speaker_volume': 42}))

        def forbidden(*_args, **_kwargs):
            raise AssertionError('scheduler called a global release method')

        coordinator.release_all = forbidden
        coordinator.release_pending = forbidden

        first = _spec('first', ('trigger_left',),
                      [(0, {'trigger_left': triggers.effect_off()})])
        second = _spec('second', ('player_leds',),
                       [(0, {'player_leds': 1})])
        self.assertTrue(scheduler.start(first).ok)
        self.assertTrue(scheduler.start(second).ok)
        self.assertEqual(sink.release_calls, [])

        scheduler.cancel_all()
        self.assertEqual(len(sink.release_calls), 2)
        self.assertEqual(sink.release_calls[0]['fields'], ['player_leds'])
        self.assertEqual(sink.release_calls[1]['fields'], ['trigger_left'])
        self.assertNotIn(['speaker_volume'],
                         [call['fields'] for call in sink.release_calls])
        self.assertEqual(coordinator.snapshot()['claims'], [{
            'fields': ['speaker_volume'], 'owner': 'engine'}])
        self.assertEqual(sink.snapshot()['overlay'],
                         {'speaker_volume': 42})
        snap = scheduler.snapshot()
        self.assertEqual(snap['active_tasks'], [])
        self.assertEqual(snap['pending_release'], [])
        self.assertEqual(snap['counters'], {
            'started': 2, 'cancelled': 2, 'finished': 0,
            'writes': 0, 'releases': 2, 'release_failures': 0,
            'stale_claims': 0,
        })
        writes_after = len(sink.writes)

        scheduler.cancel_all()
        scheduler.shutdown()
        scheduler.shutdown()
        self.assertEqual(len(sink.release_calls), 2)
        self.assertEqual(len(sink.writes), writes_after)
        self.assertEqual(scheduler.snapshot()['counters']['releases'], 2)


class FailureAndStaleTests(unittest.TestCase):
    def test_write_failure_records_error_and_releases_task(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        sink.fail_next_write(error_code='io_fail', message='boom')
        spec = _spec('trig', ('trigger_left',),
                     [(0, {'trigger_left': bytes(range(11))})],
                     duration_ms=100)
        self.assertTrue(scheduler.start(spec).ok)

        scheduler.tick(now=0.0)
        self.assertEqual(len(sink.writes), 1)
        release = sink.writes[0]
        self.assertTrue(release['release'])
        self.assertEqual(release['fields'], ['trigger_left'])
        self.assertEqual(release['values'], {
            'trigger_left': triggers.effect_off()})
        snap = scheduler.snapshot()
        self.assertEqual(snap['active_tasks'], [])
        self.assertEqual(snap['pending_release'], [])
        self.assertEqual(snap['errors'], 1)
        self.assertEqual(snap['last_error_code'], 'io_fail')
        self.assertEqual(snap['counters'], {
            'started': 1, 'cancelled': 0, 'finished': 1,
            'writes': 0, 'releases': 1, 'release_failures': 0,
            'stale_claims': 0,
        })
        self.assertEqual(scheduler.last_error_code, 'io_fail')
        self.assertEqual(scheduler.last_error_message, 'boom')
        self.assertEqual(coordinator.snapshot()['claims'], [])

    def test_write_failure_release_failure_stays_pending_then_retries(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        sink.fail_next_write(error_code='io_fail', message='boom')
        sink.fail_next_release(error_code='rel_fail', message='rel boom')
        spec = _spec('trig', ('trigger_left',),
                     [(0, {'trigger_left': bytes(range(11))})],
                     duration_ms=100)
        self.assertTrue(scheduler.start(spec).ok)

        scheduler.tick(now=0.0)
        snap = scheduler.snapshot()
        self.assertEqual(snap['active_tasks'], [])
        self.assertEqual(snap['pending_release'], [{
            'task_id': 'trig',
            'fields': ['trigger_left'],
            'owner': 'tasks',
        }])
        self.assertEqual(snap['errors'], 2)
        self.assertEqual(snap['last_error_code'], 'rel_fail')
        self.assertEqual(snap['counters']['writes'], 0)
        self.assertEqual(snap['counters']['releases'], 0)
        self.assertEqual(snap['counters']['release_failures'], 1)
        self.assertEqual(snap['counters']['finished'], 1)
        self.assertEqual(len(coordinator.snapshot()['claims']), 1)
        self.assertEqual(len(sink.release_calls), 1)
        self.assertFalse(sink.release_calls[0]['ok'])

        duplicate = scheduler.start(_spec(
            'trig', ('player_leds',), [(0, {'player_leds': 1})]))
        self.assertFalse(duplicate)
        self.assertEqual(duplicate.error_code, 'control_task_duplicate')

        scheduler.tick(now=0.02)
        snap2 = scheduler.snapshot()
        self.assertEqual(snap2['pending_release'], [])
        self.assertEqual(snap2['counters']['releases'], 1)
        self.assertEqual(snap2['counters']['release_failures'], 1)
        self.assertEqual(coordinator.snapshot()['claims'], [])
        self.assertEqual(len(sink.releases), 1)
        self.assertEqual(len(sink.release_calls), 2)
        self.assertTrue(sink.release_calls[1]['ok'])

    def test_release_failure_retries_only_own_claim_not_speaker(self):
        clock = FakeClock(0.0)
        scheduler, coordinator, sink = _scheduler(clock=clock)
        speaker = coordinator.claim({'speaker_volume'}, owner='engine')
        self.assertTrue(coordinator.write(speaker, {'speaker_volume': 42}))

        def forbidden(*_args, **_kwargs):
            raise AssertionError('scheduler called a global release method')

        coordinator.release_all = forbidden
        coordinator.release_pending = forbidden
        sink.fail_next_release(error_code='rel_fail', message='rel boom')

        spec = _spec('trig', ('trigger_left',),
                     [(0, {'trigger_left': triggers.effect_off()})],
                     duration_ms=0)
        self.assertTrue(scheduler.start(spec).ok)
        scheduler.tick(now=0.0)

        snap = scheduler.snapshot()
        self.assertEqual(snap['pending_release'], [{
            'task_id': 'trig',
            'fields': ['trigger_left'],
            'owner': 'tasks',
        }])
        self.assertEqual(snap['counters']['release_failures'], 1)
        self.assertEqual(snap['counters']['releases'], 0)
        self.assertEqual(snap['counters']['writes'], 1)
        self.assertEqual(len(sink.release_calls), 1)
        self.assertEqual(sink.release_calls[0]['fields'], ['trigger_left'])
        self.assertFalse(sink.release_calls[0]['ok'])
        self.assertEqual(coordinator.snapshot()['claims'], [
            {'fields': ['speaker_volume'], 'owner': 'engine'},
            {'fields': ['trigger_left'], 'owner': 'tasks'},
        ])
        self.assertEqual(sink.snapshot()['overlay'], {
            'speaker_volume': 42,
            'trigger_left': triggers.effect_off().hex(),
        })

        scheduler.tick(now=0.02)
        snap2 = scheduler.snapshot()
        self.assertEqual(snap2['pending_release'], [])
        self.assertEqual(snap2['counters']['releases'], 1)
        self.assertEqual(snap2['counters']['release_failures'], 1)
        self.assertEqual(len(sink.release_calls), 2)
        self.assertEqual([c['fields'] for c in sink.release_calls],
                         [['trigger_left'], ['trigger_left']])
        self.assertNotIn(['speaker_volume'],
                         [c['fields'] for c in sink.release_calls])
        self.assertEqual(coordinator.snapshot()['claims'], [{
            'fields': ['speaker_volume'], 'owner': 'engine'}])
        self.assertEqual(sink.snapshot()['overlay'],
                         {'speaker_volume': 42})

    def test_external_release_via_bridge_stop_all_is_stale_no_write(self):
        clock = FakeClock(0.0)
        bt = _FakeBt()
        backend = BridgeBackend(bt, control_arbiter_mode='enforce')
        backend.mic = _FakeMic()
        coordinator = backend.control_coordinator
        scheduler = ControlTaskScheduler(coordinator, clock=clock)
        spec = _spec('led', ('player_leds',),
                     [(0, {'player_leds': 3})], duration_ms=100)
        self.assertTrue(scheduler.start(spec).ok)
        scheduler.tick(now=0.0)
        self.assertEqual(len([w for w in bt.writes if w[0] == 0x31]), 1)

        backend.stop_all()
        self.assertTrue(backend.stop.is_set())
        self.assertTrue(backend._resources_closed)
        attempts_before = len(bt.attempts)
        writes_before = len(bt.writes)

        scheduler.tick(now=0.02)
        self.assertEqual(len(bt.attempts), attempts_before)
        self.assertEqual(len(bt.writes), writes_before)
        snap = scheduler.snapshot()
        self.assertEqual(snap['active_tasks'], [])
        self.assertEqual(snap['pending_release'], [])
        self.assertEqual(snap['counters']['stale_claims'], 1)
        self.assertEqual(snap['counters']['releases'], 0)
        self.assertEqual(snap['counters']['release_failures'], 0)
        self.assertEqual(snap['last_error_code'],
                         'control_task_stale_claim')
        self.assertEqual(coordinator.snapshot()['claims'], [])


class SnapshotSchemaTests(unittest.TestCase):
    def test_coordinator_claim_active_helper_is_read_only(self):
        sink = cs.MemoryControlSink()
        coordinator = cs.ControlCoordinator(sink, mode='enforce')
        snapshot_before = coordinator.snapshot()
        claim = coordinator.claim({'player_leds'})
        self.assertTrue(coordinator.claim_active(claim))
        equal_copy = cs.ControlClaim(
            token=claim.token, fields=claim.fields, owner=claim.owner)
        self.assertTrue(coordinator.claim_active(equal_copy))
        self.assertFalse(coordinator.claim_active(object()))
        snapshot_with_claim = coordinator.snapshot()
        self.assertTrue(coordinator.claim_active(claim))
        self.assertEqual(coordinator.snapshot(), snapshot_with_claim)
        self.assertTrue(coordinator.release(claim))
        self.assertFalse(coordinator.claim_active(claim))
        self.assertFalse(coordinator.claim_active(equal_copy))
        self.assertEqual(coordinator.snapshot()['claims'], [])
        self.assertEqual(snapshot_before['claims'], [])

    def test_snapshot_fixed_schema_and_status_alias(self):
        clock = FakeClock(0.0)
        scheduler, _coordinator, sink = _scheduler(clock=clock)
        snap = scheduler.snapshot()
        self.assertEqual(set(snap), {
            'enabled', 'mode', 'active_tasks', 'pending_release',
            'errors', 'last_error_code', 'counters'})
        self.assertTrue(snap['enabled'])
        self.assertEqual(snap['mode'], 'enforce')
        self.assertEqual(snap['active_tasks'], [])
        self.assertEqual(snap['pending_release'], [])
        self.assertEqual(snap['errors'], 0)
        self.assertEqual(snap['last_error_code'], '')
        self.assertEqual(snap['counters'], {
            'started': 0, 'cancelled': 0, 'finished': 0,
            'writes': 0, 'releases': 0, 'release_failures': 0,
            'stale_claims': 0,
        })
        self.assertEqual(scheduler.status(), snap)

        spec = _spec('t1', ('trigger_left',),
                     [(0, {'trigger_left': triggers.effect_off()})])
        self.assertTrue(scheduler.start(spec).ok)
        snap2 = scheduler.snapshot()
        self.assertEqual(set(snap2['active_tasks'][0]),
                         {'task_id', 'fields', 'owner'})
        self.assertEqual(snap2['active_tasks'], [{
            'task_id': 't1',
            'fields': ['trigger_left'],
            'owner': 'tasks',
        }])
        snap2['active_tasks'].clear()
        snap2['counters']['started'] = 99
        snap3 = scheduler.snapshot()
        self.assertEqual(len(snap3['active_tasks']), 1)
        self.assertEqual(snap3['counters']['started'], 1)
        self.assertEqual(sink.writes, [])

        observe_snap = _scheduler(mode='observe')[0].snapshot()
        self.assertFalse(observe_snap['enabled'])
        self.assertEqual(observe_snap['mode'], 'observe')


if __name__ == '__main__':
    unittest.main()
