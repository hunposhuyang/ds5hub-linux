"""Wave 4 P2-09 ControlTaskScheduler Engine integration tests."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import control_sink as cs  # noqa: E402
from ds5 import engine as engine_mod  # noqa: E402
from ds5 import hidproto, triggers  # noqa: E402
from ds5.bridge import BridgeBackend  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.control_tasks import (  # noqa: E402
    ControlTaskScheduler,
    ControlTaskSpec,
    TaskStep,
)
from ds5.engine import Engine  # noqa: E402

TASK_RESULT_KEYS = ('ok', 'task_id', 'error', 'message')
STATUS_KEYS = (
    'available', 'enabled', 'mode', 'active_tasks', 'pending_release',
    'errors', 'last_error_code', 'counters',
)
COUNTER_KEYS = (
    'started', 'cancelled', 'finished', 'writes', 'releases',
    'release_failures', 'stale_claims',
)
ZERO_COUNTERS = {key: 0 for key in COUNTER_KEYS}
TRIGGER_FIELDS = (
    'trigger_left', 'trigger_right', 'lightbar_rgb', 'led_brightness',
    'player_leds', 'lightbar_setup',
)


class _FakeClock:
    def __init__(self, now=0.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance_ms(self, ms):
        self.now += float(ms) / 1000.0


class _FakeOut:
    def __init__(self):
        self.sink = 'ds-sink'
        self.closed = 0

    def write_floats(self, frames):
        return None

    def close(self):
        self.closed += 1


class _RawLink:
    def __init__(self, dev):
        self.dev = dev
        self.stop = threading.Event()
        self.error = None
        self.battery = None
        self._closed = False
        self.closed = 0
        self.sent = []
        self.writes = []

    def send_output(self, **fields):
        self.sent.append(dict(fields))
        return True

    def write(self, data):
        self.writes.append(bytes(data))
        return True

    def close(self):
        self.closed += 1
        self._closed = True
        self.stop.set()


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
        release_on_end=release_on_end,
    )


def _release_records(sink):
    return [record for record in sink.writes if record['release']]


def _assert_zero_status(testcase, status, mode):
    testcase.assertEqual(tuple(status.keys()), STATUS_KEYS)
    testcase.assertIs(status['available'], False)
    testcase.assertIs(status['enabled'], False)
    testcase.assertEqual(status['mode'], mode)
    testcase.assertEqual(status['active_tasks'], [])
    testcase.assertEqual(status['pending_release'], [])
    testcase.assertEqual(status['errors'], 0)
    testcase.assertEqual(status['last_error_code'], '')
    testcase.assertEqual(status['counters'], ZERO_COUNTERS)


class _ControlEngineTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._config_index = 0

    def _config(self, values=None):
        self._config_index += 1
        path = Path(self._tmp.name) / f'config-{self._config_index}.json'
        path.write_text(json.dumps(values or {}), encoding='utf-8')
        return Config(str(path))

    def _engine(self, mode='enforce', *, clock=None):
        values = {k: v for k, v in (
            ('control_arbiter_mode', mode),) if v is not None}
        eng = Engine(self._config(values), manage_bridge=False, clock=clock)
        eng._engine = types.SimpleNamespace(
            process=lambda left, right: (left, right))
        return eng

    def _dev(self, *, virtual=False):
        return types.SimpleNamespace(
            path='/dev/hidraw0', bus='usb', virtual=virtual,
            product=0x0CE6, vendor=0x054C)

    def _attach_link(self, eng, *, virtual=False):
        dev = self._dev(virtual=virtual)
        link = _RawLink(dev)
        eng.link = link
        eng._out = _FakeOut()
        eng.running.set()
        return link

    def _attach_memory(self, eng, mode='enforce'):
        sink = cs.MemoryControlSink()
        coordinator = cs.ControlCoordinator(sink, mode=mode)
        eng._control_session.install_usb_coordinator(coordinator)
        return coordinator, sink

    @staticmethod
    def _patch_tick(eng):
        return mock.patch.multiple(
            eng,
            _refresh_bt_stream_mode=mock.DEFAULT,
            _discard_pending_events=mock.DEFAULT,
            _apply_speaker=mock.DEFAULT,
            _refresh_tap_if_needed=mock.DEFAULT,
            _ensure_audio_target=mock.DEFAULT,
            _refresh_sink_volume=mock.DEFAULT,
            _sync_mic=mock.DEFAULT,
            _refresh_virtual_capabilities=mock.DEFAULT,
        )

    def _tick(self, eng):
        with mock.patch.object(
                eng.compensation_controller, 'reconcile'), \
                self._patch_tick(eng):
            eng._tick()


class OffObserveNoSchedulerTests(_ControlEngineTestCase):
    def test_off_and_observe_create_no_scheduler_no_writes_legacy_close(self):
        for mode in ('off', 'observe'):
            with self.subTest(mode=mode):
                eng = self._engine(mode)
                link = self._attach_link(eng)
                observe_sink = None
                if mode == 'observe':
                    observe_sink = cs.MemoryControlSink()
                    observe_coord = cs.ControlCoordinator(
                        observe_sink, mode='observe')
                    eng._bridge = types.SimpleNamespace(
                        control_coordinator=observe_coord,
                        control_snapshot=None)
                spec = _spec(
                    'legacy-blocked', ('player_leds',),
                    [(0, {'player_leds': 3})], duration_ms=20)
                with mock.patch.object(
                        engine_mod.control_tasks, 'ControlTaskScheduler',
                        side_effect=AssertionError(
                            'scheduler must not be created')):
                    result = eng.control_task_start(spec)
                    self.assertEqual(tuple(result.keys()), TASK_RESULT_KEYS)
                    self.assertIs(result['ok'], False)
                    self.assertEqual(
                        result['error'], 'control_mode_not_enforce')
                    self.assertIsInstance(result['message'], str)
                    self.assertIsNone(eng._control_session.scheduler)
                    status = eng.control_task_status()
                    _assert_zero_status(self, status, mode)
                    self.assertFalse(eng.control_task_cancel('legacy'))
                    self.assertIsNone(eng.control_task_cancel_all())
                    self._tick(eng)
                    self.assertIsNone(eng._control_session.scheduler)
                    if observe_sink is not None:
                        self.assertEqual(observe_sink.writes, [])
                    self.assertEqual(link.sent, [])
                    eng._close_link(link)
                    self.assertEqual(link.closed, 1)
                    self.assertIsNone(eng._control_session.scheduler)
                    if observe_sink is not None:
                        self.assertEqual(observe_sink.writes, [])
                off = bytes(triggers.effect_off())
                self.assertEqual(
                    link.sent,
                    [{'right_effect': off, 'left_effect': off}])
                self.assertIsNone(eng.link)
                eng.running.clear()


class ControlTaskApiTests(_ControlEngineTestCase):
    def test_start_result_schema_mode_and_unavailable_errors(self):
        for mode in ('off', 'observe'):
            with self.subTest(mode=mode):
                eng = self._engine(mode)
                spec = _spec(
                    'blocked', ('player_leds',),
                    [(0, {'player_leds': 1})], duration_ms=20)
                with mock.patch.object(
                        engine_mod.control_tasks, 'ControlTaskScheduler',
                        side_effect=AssertionError('no scheduler')):
                    result = eng.control_task_start(spec)
                self.assertEqual(tuple(result.keys()), TASK_RESULT_KEYS)
                self.assertIs(result['ok'], False)
                self.assertEqual(result['task_id'], 'blocked')
                self.assertEqual(
                    result['error'], 'control_mode_not_enforce')
                self.assertIsInstance(result['message'], str)
                self.assertIsNone(eng._control_session.scheduler)

        eng = self._engine('enforce')
        spec = _spec(
            'unavailable', ('player_leds',),
            [(0, {'player_leds': 1})], duration_ms=20)
        with mock.patch.object(
                engine_mod.control_tasks, 'ControlTaskScheduler',
                side_effect=AssertionError('no coordinator')):
            result = eng.control_task_start(spec)
        self.assertEqual(tuple(result.keys()), TASK_RESULT_KEYS)
        self.assertIs(result['ok'], False)
        self.assertEqual(result['task_id'], 'unavailable')
        self.assertEqual(result['error'], 'control_task_unavailable')
        self.assertIsInstance(result['message'], str)
        self.assertIsNone(eng._control_session.scheduler)
        self.assertFalse(eng.control_task_cancel('unavailable'))
        self.assertIsNone(eng.control_task_cancel_all())

    def test_status_fixed_schema_without_scheduler_and_after_start(self):
        for mode in ('off', 'observe', 'enforce'):
            with self.subTest(mode=mode):
                eng = self._engine(mode)
                status = eng.control_task_status()
                _assert_zero_status(self, status, mode)
                status['counters']['started'] = 9
                status['active_tasks'].append({'task_id': 'leak'})
                fresh = eng.control_task_status()
                self.assertEqual(fresh['counters'], ZERO_COUNTERS)
                self.assertEqual(fresh['active_tasks'], [])
                self.assertIsNone(eng._control_session.scheduler)

        eng = self._engine('enforce')
        self._attach_link(eng)
        coordinator, sink = self._attach_memory(eng)
        spec = _spec(
            'leds', ('player_leds',),
            [(0, {'player_leds': 4})], duration_ms=40)
        result = eng.control_task_start(spec)
        self.assertEqual(tuple(result.keys()), TASK_RESULT_KEYS)
        self.assertEqual(result, {
            'ok': True,
            'task_id': 'leds',
            'error': None,
            'message': '',
        })
        self.assertIsInstance(
            eng._control_session.scheduler, ControlTaskScheduler)
        self.assertIs(
            eng._control_session.scheduler.coordinator, coordinator)
        self.assertEqual(sink.writes, [])
        status = eng.control_task_status()
        self.assertEqual(tuple(status.keys()), STATUS_KEYS)
        self.assertIs(status['available'], True)
        self.assertIs(status['enabled'], True)
        self.assertEqual(status['mode'], 'enforce')
        self.assertEqual(
            status['active_tasks'],
            [{'task_id': 'leds', 'fields': ['player_leds'],
              'owner': 'tasks'}])
        self.assertEqual(status['pending_release'], [])
        self.assertEqual(status['errors'], 0)
        self.assertEqual(status['last_error_code'], '')
        self.assertEqual(status['counters'], {
            **ZERO_COUNTERS, 'started': 1})
        self.assertEqual(coordinator.snapshot()['claims'], [{
            'fields': ['player_leds'], 'owner': 'tasks'}])

        # Scheduler.start error codes pass through unchanged.
        conflict = eng.control_task_start(_spec(
            'overlap', ('player_leds', 'lightbar_rgb'),
            [(0, {'player_leds': 9})], duration_ms=20))
        self.assertEqual(conflict['task_id'], 'overlap')
        self.assertEqual(conflict['error'], 'control_task_conflict')
        self.assertIs(conflict['ok'], False)
        self.assertTrue(conflict['message'])
        duplicate = eng.control_task_start(_spec(
            'leds', ('trigger_left',),
            [(0, {'trigger_left': triggers.effect_off()})],
            duration_ms=20))
        self.assertEqual(duplicate['error'], 'control_task_duplicate')
        invalid = eng.control_task_start({'task_id': 'bad'})
        self.assertEqual(invalid['error'], 'control_task_invalid')
        self.assertIsNone(invalid['task_id'])
        self.assertEqual(sink.writes, [])
        status = eng.control_task_status()
        self.assertEqual(status['counters']['started'], 1)
        self.assertEqual(status['errors'], 3)
        self.assertEqual(status['last_error_code'], 'control_task_invalid')
        self.assertIs(eng.control_task_cancel('missing'), False)
        self.assertIs(eng.control_task_cancel('leds'), True)
        self.assertIs(eng.control_task_cancel('leds'), False)
        eng.control_task_cancel_all()
        self.assertEqual(coordinator.snapshot()['claims'], [])
        eng.running.clear()

    def test_status_with_scheduler_snapshot_error_degrades_fixed_schema(self):
        eng = self._engine('enforce')
        self._attach_link(eng)
        self._attach_memory(eng)
        spec = _spec(
            'leds', ('player_leds',),
            [(0, {'player_leds': 1})], duration_ms=20)
        self.assertTrue(eng.control_task_start(spec)['ok'])
        scheduler = eng._control_session.scheduler
        scheduler.snapshot = mock.Mock(side_effect=RuntimeError('boom'))
        status = eng.control_task_status()
        _assert_zero_status(self, status, 'enforce')
        eng.running.clear()


class ControlTaskTickIntegrationTests(_ControlEngineTestCase):
    def test_tick_writes_initial_due_steps_and_lightstate_raw_fields(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        link = self._attach_link(eng)
        coordinator, sink = self._attach_memory(eng)
        raw_left = bytes(range(11))
        raw_next = bytes(range(10, -1, -1))
        light = cs.LightState(
            lightbar_rgb=(1, 2, 3), led_brightness=9, player_leds=7,
            lightbar_setup=5)
        initial = dict(light.as_dict())
        initial['trigger_left'] = raw_left
        initial['trigger_right'] = cs.TriggerPayload.effect_off()
        spec = _spec(
            'multi', TRIGGER_FIELDS,
            [(0, initial),
             (40, {'trigger_left': raw_next, 'player_leds': 2})],
            duration_ms=80)
        result = eng.control_task_start(spec)
        self.assertTrue(result['ok'])
        self.assertEqual(sink.writes, [])
        self.assertEqual(link.sent, [])

        self._tick(eng)
        self.assertEqual(len(sink.writes), 1)
        record = sink.writes[0]
        self.assertEqual(record['fields'], sorted(TRIGGER_FIELDS))
        self.assertEqual(record['valid_flags'], {
            'valid_flag0': (hidproto.VALID_FLAG0_LEFT_TRIGGER
                            | hidproto.VALID_FLAG0_RIGHT_TRIGGER),
            'valid_flag1': (hidproto.VALID_FLAG1_LIGHTBAR_CONTROL
                            | hidproto.VALID_FLAG1_PLAYER_LEDS),
            'valid_flag2': hidproto.VALID_FLAG2_LIGHTBAR_SETUP,
        })
        self.assertEqual(record['values']['trigger_left'], raw_left)
        self.assertEqual(
            record['values']['trigger_right'], bytes(triggers.effect_off()))
        self.assertEqual(record['values']['lightbar_rgb'], (1, 2, 3))
        self.assertEqual(record['values']['led_brightness'], 9)
        self.assertEqual(record['values']['player_leds'], 7)
        self.assertEqual(record['values']['lightbar_setup'], 5)
        report = record['report']
        self.assertEqual(report[0], 0x31)
        common = report[3:50]
        self.assertEqual(
            cs.read_field_from_common(common, 'trigger_left'), raw_left)
        self.assertEqual(
            cs.read_field_from_common(common, 'trigger_right'),
            bytes(triggers.effect_off()))
        self.assertEqual(
            cs.read_field_from_common(common, 'lightbar_rgb'), (1, 2, 3))
        self.assertEqual(link.sent, [])
        self.assertEqual(len(coordinator.snapshot()['claims']), 1)

        clock.advance_ms(39)
        self._tick(eng)
        self.assertEqual(len(sink.writes), 1)
        clock.advance_ms(1)
        self._tick(eng)
        self.assertEqual(len(sink.writes), 2)
        second = sink.writes[1]
        self.assertEqual(
            second['fields'], ['player_leds', 'trigger_left'])
        self.assertEqual(second['values'], {
            'trigger_left': raw_next, 'player_leds': 2})
        self.assertEqual(second['valid_flags'], {
            'valid_flag0': hidproto.VALID_FLAG0_LEFT_TRIGGER,
            'valid_flag1': hidproto.VALID_FLAG1_PLAYER_LEDS,
            'valid_flag2': 0,
        })

        clock.advance_ms(39)
        self._tick(eng)
        self.assertEqual(len(sink.writes), 2)
        clock.advance_ms(1)
        self._tick(eng)
        self.assertEqual(len(sink.releases), 2)
        trigger_release, led_release = _release_records(sink)
        self.assertEqual(trigger_release['values'], {
            'trigger_left': bytes(triggers.effect_off()),
            'trigger_right': bytes(triggers.effect_off()),
        })
        self.assertEqual(trigger_release['valid_flags'], {
            'valid_flag0': (hidproto.VALID_FLAG0_LEFT_TRIGGER
                            | hidproto.VALID_FLAG0_RIGHT_TRIGGER),
            'valid_flag1': 0,
            'valid_flag2': 0,
        })
        self.assertEqual(led_release['values'], {})
        self.assertEqual(led_release['valid_flags'], {
            'valid_flag0': 0,
            'valid_flag1': hidproto.VALID_FLAG1_RELEASE_LEDS,
            'valid_flag2': 0,
        })
        self.assertEqual(coordinator.snapshot()['claims'], [])
        status = eng.control_task_status()
        self.assertEqual(status['active_tasks'], [])
        self.assertEqual(status['pending_release'], [])
        self.assertEqual(status['counters'], {
            'started': 1, 'cancelled': 0, 'finished': 1, 'writes': 2,
            'releases': 1, 'release_failures': 0, 'stale_claims': 0,
        })
        eng.running.clear()

    def test_natural_end_releases_lifo_order(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        self._attach_link(eng)
        _coordinator, sink = self._attach_memory(eng)
        effect_off = bytes(triggers.effect_off())
        self.assertTrue(eng.control_task_start(_spec(
            'first', ('trigger_left',),
            [(0, {'trigger_left': effect_off})],
            duration_ms=20))['ok'])
        self.assertTrue(eng.control_task_start(_spec(
            'second', ('trigger_right',),
            [(0, {'trigger_right': effect_off})],
            duration_ms=20))['ok'])
        self._tick(eng)
        self.assertEqual(len(sink.writes), 2)
        clock.advance_ms(20)
        self._tick(eng)
        releases = _release_records(sink)
        self.assertEqual(len(releases), 2)
        # LIFO: second (right trigger) releases before first (left trigger).
        self.assertEqual(releases[0]['fields'], ['trigger_right'])
        self.assertEqual(releases[0]['valid_flags'], {
            'valid_flag0': hidproto.VALID_FLAG0_RIGHT_TRIGGER,
            'valid_flag1': 0,
            'valid_flag2': 0,
        })
        self.assertEqual(releases[1]['fields'], ['trigger_left'])
        self.assertEqual(releases[1]['valid_flags'], {
            'valid_flag0': hidproto.VALID_FLAG0_LEFT_TRIGGER,
            'valid_flag1': 0,
            'valid_flag2': 0,
        })
        status = eng.control_task_status()
        self.assertEqual(status['active_tasks'], [])
        self.assertEqual(status['pending_release'], [])
        self.assertEqual(status['counters']['releases'], 2)
        eng.running.clear()

    def test_cancel_releases_on_next_tick_and_is_idempotent(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        link = self._attach_link(eng)
        coordinator, sink = self._attach_memory(eng)
        self.assertTrue(eng.control_task_start(_spec(
            'led', ('player_leds',),
            [(0, {'player_leds': 1}), (20, {'player_leds': 2})],
            duration_ms=100))['ok'])
        self._tick(eng)
        self.assertEqual(len(sink.writes), 1)
        self.assertIs(eng.control_task_cancel('led'), True)
        self.assertIs(eng.control_task_cancel('led'), False)
        self.assertEqual(len(sink.writes), 1)
        self._tick(eng)
        self.assertEqual(len(sink.writes), 2)
        self.assertEqual(len(sink.releases), 1)
        release = sink.releases[0]
        self.assertEqual(release['values'], {})
        self.assertEqual(release['valid_flags'], {
            'valid_flag0': 0,
            'valid_flag1': hidproto.VALID_FLAG1_RELEASE_LEDS,
            'valid_flag2': 0,
        })
        self.assertEqual(coordinator.snapshot()['claims'], [])
        status = eng.control_task_status()
        self.assertEqual(status['active_tasks'], [])
        self.assertEqual(status['pending_release'], [])
        self.assertEqual(status['counters'], {
            'started': 1, 'cancelled': 1, 'finished': 0, 'writes': 1,
            'releases': 1, 'release_failures': 0, 'stale_claims': 0,
        })
        clock.advance_ms(50)
        self._tick(eng)
        self.assertEqual(len(sink.writes), 2)
        self.assertEqual(link.sent, [])
        eng.running.clear()

    def test_overlap_rejected_without_half_state_via_engine(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        self._attach_link(eng)
        coordinator, sink = self._attach_memory(eng)
        effect_off = bytes(triggers.effect_off())
        first = _spec(
            'first', ('trigger_left', 'player_leds'),
            [(0, {'trigger_left': effect_off, 'player_leds': 1})])
        self.assertTrue(eng.control_task_start(first)['ok'])
        self._tick(eng)
        self.assertEqual(len(sink.writes), 1)
        second = _spec(
            'second', ('player_leds', 'lightbar_rgb'),
            [(0, {'player_leds': 2})])
        result = eng.control_task_start(second)
        self.assertIs(result['ok'], False)
        self.assertEqual(result['error'], 'control_task_conflict')
        self.assertEqual(len(sink.writes), 1)
        claims = coordinator.snapshot()['claims']
        self.assertEqual(claims, [{
            'fields': ['player_leds', 'trigger_left'],
            'owner': 'tasks',
        }])
        status = eng.control_task_status()
        self.assertEqual(
            [task['task_id'] for task in status['active_tasks']],
            ['first'])
        self.assertEqual(status['counters']['started'], 1)
        self.assertEqual(status['errors'], 1)
        self.assertEqual(status['last_error_code'], 'control_task_conflict')
        eng.running.clear()

    def test_tick_uses_engine_clock_and_invokes_scheduler_tick(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        self._attach_link(eng)
        _coordinator, sink = self._attach_memory(eng)
        self.assertTrue(eng.control_task_start(_spec(
            'tick-driven', ('player_leds',),
            [(0, {'player_leds': 3})], duration_ms=20))['ok'])
        scheduler = eng._control_session.scheduler
        self.assertIs(scheduler.clock, clock)
        with mock.patch.object(
                scheduler, 'tick', wraps=scheduler.tick) as tick_spy:
            self._tick(eng)
            self.assertEqual(tick_spy.call_count, 1)
            self.assertEqual(len(sink.writes), 1)
            clock.advance_ms(20)
            self._tick(eng)
            self.assertEqual(tick_spy.call_count, 2)
            self.assertEqual(len(sink.releases), 1)
        eng.running.clear()

    def test_scheduler_tick_exception_is_isolated(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        link = self._attach_link(eng)
        _coordinator, sink = self._attach_memory(eng)
        self.assertTrue(eng.control_task_start(_spec(
            'boom', ('player_leds',),
            [(0, {'player_leds': 3})], duration_ms=20))['ok'])
        scheduler = eng._control_session.scheduler
        original_tick = scheduler.tick
        boom = mock.Mock(side_effect=RuntimeError('scheduler tick boom'))
        scheduler.tick = boom
        try:
            self._tick(eng)
            self._tick(eng)
        finally:
            scheduler.tick = original_tick
        self.assertEqual(boom.call_count, 2)
        self.assertTrue(eng.running.is_set())
        self.assertEqual(link.closed, 0)
        self.assertEqual(sink.writes, [])
        # Restoring the tick resumes normal operation on the next engine tick.
        self._tick(eng)
        self.assertEqual(len(sink.writes), 1)
        self.assertEqual(sink.writes[0]['values'], {'player_leds': 3})
        eng.running.clear()


class ControlTaskReleaseLifecycleTests(_ControlEngineTestCase):
    def test_cancel_all_and_shutdown_release_only_own_claims(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        self._attach_link(eng)
        coordinator, sink = self._attach_memory(eng)
        speaker = coordinator.claim(['speaker_volume'], owner='speaker')
        self.assertIs(eng.control_task_cancel_all(), None)
        self.assertTrue(coordinator.claim_active(speaker))
        self.assertEqual(sink.writes, [])
        self.assertIsNone(eng._control_session.scheduler)

        self.assertTrue(eng.control_task_start(_spec(
            'task-a', ('trigger_left',),
            [(0, {'trigger_left': triggers.effect_off()})],
            duration_ms=100))['ok'])
        self.assertTrue(eng.control_task_start(_spec(
            'task-b', ('player_leds',),
            [(0, {'player_leds': 5})], duration_ms=100))['ok'])
        self._tick(eng)
        self.assertEqual(len(sink.writes), 2)
        self.assertTrue(coordinator.claim_active(speaker))
        writes_before_cancel_all = len(sink.writes)
        calls_before_cancel_all = len(sink.release_calls)

        eng.control_task_cancel_all()
        self.assertTrue(coordinator.claim_active(speaker))
        self.assertEqual(coordinator.snapshot()['claims'], [{
            'fields': ['speaker_volume'], 'owner': 'speaker'}])
        released_fields = [
            call['fields'] for call in sink.release_calls[
                calls_before_cancel_all:]
        ]
        self.assertEqual(
            released_fields, [['player_leds'], ['trigger_left']])
        self.assertGreater(len(sink.writes), writes_before_cancel_all)
        snap = coordinator.snapshot()
        self.assertEqual(snap['claims'], [{
            'fields': ['speaker_volume'], 'owner': 'speaker'}])
        status = eng.control_task_status()
        self.assertEqual(status['active_tasks'], [])
        self.assertEqual(status['pending_release'], [])

        writes_after = len(sink.writes)
        releases_after = len(sink.release_calls)
        eng.control_task_cancel_all()
        self.assertEqual(len(sink.writes), writes_after)
        self.assertEqual(len(sink.release_calls), releases_after)
        self.assertTrue(coordinator.claim_active(speaker))

        self.assertTrue(eng.control_task_start(_spec(
            'task-c', ('trigger_right',),
            [(0, {'trigger_right': triggers.effect_off()})],
            duration_ms=100))['ok'])
        self._tick(eng)
        scheduler = eng._control_session.scheduler
        scheduler.shutdown()
        self.assertTrue(coordinator.claim_active(speaker))
        self.assertEqual(coordinator.snapshot()['claims'], [{
            'fields': ['speaker_volume'], 'owner': 'speaker'}])
        scheduler.shutdown()
        self.assertTrue(coordinator.claim_active(speaker))
        eng.running.clear()

    def test_release_failure_retries_only_own_claim(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        self._attach_link(eng)
        coordinator, sink = self._attach_memory(eng)
        speaker = coordinator.claim(['speaker_volume'], owner='speaker')
        self.assertTrue(eng.control_task_start(_spec(
            'retry', ('trigger_left',),
            [(0, {'trigger_left': triggers.effect_off()})],
            duration_ms=100))['ok'])
        self._tick(eng)
        self.assertEqual(len(sink.writes), 1)
        sink.fail_next_release(1)
        calls_before = len(sink.release_calls)
        writes_before = len(sink.writes)
        with mock.patch.object(
                coordinator, 'release_all',
                side_effect=AssertionError('global release_all')), \
                mock.patch.object(
                    coordinator, 'release_pending',
                    side_effect=AssertionError('global release_pending')):
            self.assertIs(eng.control_task_cancel('retry'), True)
            self._tick(eng)
            self.assertEqual(len(sink.writes), writes_before)
            self.assertEqual(len(sink.release_calls), calls_before + 1)
            failed_call = sink.release_calls[-1]
            self.assertIs(failed_call['ok'], False)
            self.assertEqual(failed_call['fields'], ['trigger_left'])
            self.assertTrue(coordinator.claim_active(speaker))
            status = eng.control_task_status()
            self.assertEqual(status['active_tasks'], [])
            self.assertEqual(
                [task['task_id'] for task in status['pending_release']],
                ['retry'])
            self.assertEqual(status['counters']['release_failures'], 1)
            self.assertEqual(status['counters']['releases'], 0)
            self.assertEqual(status['errors'], 1)

            self._tick(eng)
            self.assertEqual(len(sink.writes), writes_before + 1)
            self.assertEqual(len(sink.release_calls), calls_before + 2)
            success_call = sink.release_calls[-1]
            self.assertIs(success_call['ok'], True)
            self.assertEqual(success_call['fields'], ['trigger_left'])
            self.assertEqual(
                sink.writes[-1]['valid_flags'],
                {'valid_flag0': hidproto.VALID_FLAG0_LEFT_TRIGGER,
                 'valid_flag1': 0, 'valid_flag2': 0})
        self.assertTrue(coordinator.claim_active(speaker))
        self.assertEqual(coordinator.snapshot()['claims'], [{
            'fields': ['speaker_volume'], 'owner': 'speaker'}])
        status = eng.control_task_status()
        self.assertEqual(status['active_tasks'], [])
        self.assertEqual(status['pending_release'], [])
        self.assertEqual(status['counters']['release_failures'], 1)
        self.assertEqual(status['counters']['releases'], 1)
        eng.running.clear()

    def test_bridge_first_external_release_then_tick_cleans_stale_zero_write(
            self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        self._attach_link(eng)
        coordinator, sink = self._attach_memory(eng)
        self.assertTrue(eng.control_task_start(_spec(
            'stale-led', ('player_leds',),
            [(0, {'player_leds': 1}), (20, {'player_leds': 2})],
            duration_ms=100))['ok'])
        self.assertTrue(eng.control_task_start(_spec(
            'stale-trigger', ('trigger_left',),
            [(0, {'trigger_left': triggers.effect_off()})],
            duration_ms=100))['ok'])
        self._tick(eng)
        self.assertEqual(len(sink.writes), 2)
        # Bridge.stop_all() releases every claim first.
        report = coordinator.release_all(max_attempts=2, retry_delay_ms=0)
        self.assertEqual(report.succeeded, 2)
        self.assertEqual(coordinator.snapshot()['claims'], [])
        writes_after_external = len(sink.writes)
        release_calls_after_external = len(sink.release_calls)
        clock.advance_ms(25)
        with mock.patch.object(
                coordinator, 'release',
                side_effect=AssertionError('must not release stale claim')):
            self._tick(eng)
            clock.advance_ms(100)
            self._tick(eng)
        self.assertEqual(len(sink.writes), writes_after_external)
        self.assertEqual(
            len(sink.release_calls), release_calls_after_external)
        status = eng.control_task_status()
        self.assertEqual(status['active_tasks'], [])
        self.assertEqual(status['pending_release'], [])
        self.assertEqual(status['counters']['stale_claims'], 2)
        self.assertEqual(status['counters']['writes'], 2)
        self.assertEqual(status['errors'], 2)
        self.assertEqual(status['last_error_code'],
                         'control_task_stale_claim')
        # Engine close after external release adds zero writes.
        eng._close_link(eng.link)
        self.assertEqual(len(sink.writes), writes_after_external)
        self.assertIsNone(eng._control_session.scheduler)
        _assert_zero_status(
            self, eng.control_task_status(), 'enforce')
        eng.running.clear()

    def test_bridge_backend_stop_all_first_then_tick_zero_bt_writes(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        link = self._attach_link(eng, virtual=True)
        bt = _FakeBt()
        backend = BridgeBackend(bt, control_arbiter_mode='enforce')
        backend.mic = _FakeMic()
        eng._bridge = backend
        eng._control_session.install_usb_coordinator(None)
        effect_off = bytes(triggers.effect_off())
        self.assertTrue(eng.control_task_start(_spec(
            'bridge-task', ('trigger_left',),
            [(0, {'trigger_left': effect_off})],
            duration_ms=100))['ok'])
        self.assertIs(
            eng._control_session.scheduler.coordinator,
            backend.control_coordinator)
        self._tick(eng)
        self.assertEqual(len(bt.writes), 1)
        self.assertEqual(bt.writes[0][0], hidproto.BT_OUTPUT_ID)
        common = bt.writes[0][3:3 + hidproto.COMMON_SIZE]
        self.assertEqual(
            cs.read_field_from_common(common, 'trigger_left'), effect_off)
        backend.stop_all()
        self.assertTrue(backend._resources_closed)
        attempts_after_stop = len(bt.attempts)
        writes_after_stop = len(bt.writes)
        self.assertTrue(any(
            raw[0] == hidproto.BT_OUTPUT_ID
            and cs.read_field_from_common(
                raw[3:3 + hidproto.COMMON_SIZE], 'trigger_left')
            == effect_off
            for raw in bt.writes))
        clock.advance_ms(25)
        self._tick(eng)
        self.assertEqual(len(bt.attempts), attempts_after_stop)
        self.assertEqual(len(bt.writes), writes_after_stop)
        status = eng.control_task_status()
        self.assertEqual(status['active_tasks'], [])
        self.assertEqual(status['pending_release'], [])
        self.assertEqual(status['counters']['stale_claims'], 1)
        eng._close_link(link)
        self.assertEqual(len(bt.attempts), attempts_after_stop)
        self.assertEqual(link.closed, 1)
        self.assertIsNone(eng._control_session.scheduler)
        eng.running.clear()

    def test_engine_first_close_shutdown_then_release_all_no_duplicate(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        link = self._attach_link(eng)
        coordinator, sink = self._attach_memory(eng)
        self.assertTrue(eng.control_task_start(_spec(
            'close-task', ('trigger_left', 'player_leds'),
            [(0, {'trigger_left': triggers.effect_off(),
                  'player_leds': 4})],
            duration_ms=100))['ok'])
        self._tick(eng)
        self.assertEqual(len(sink.writes), 1)
        with mock.patch.object(
                coordinator, 'release_all',
                wraps=coordinator.release_all) as release_all_spy:
            eng._close_link(link)
        self.assertEqual(release_all_spy.call_count, 1)
        report = release_all_spy.call_args
        self.assertEqual(report.args, ())
        self.assertEqual(report.kwargs, {
            'max_attempts': 2, 'retry_delay_ms': 5})
        self.assertEqual(len(sink.writes), 3)
        self.assertEqual(len(sink.releases), 2)
        self.assertEqual(len(sink.release_calls), 1)
        self.assertTrue(sink.release_calls[0]['ok'])
        self.assertEqual(coordinator.snapshot()['claims'], [])
        self.assertIsNone(eng._control_session.scheduler)
        self.assertIsNone(eng._control_session.usb_coordinator)
        self.assertEqual(link.closed, 1)
        self.assertEqual(link.sent, [])
        self.assertIsNone(eng.status['control_error'])
        _assert_zero_status(self, eng.control_task_status(), 'enforce')
        eng.running.clear()

    def test_engine_first_close_failed_shutdown_release_uses_bounded_fallback(
            self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        link = self._attach_link(eng)
        coordinator, sink = self._attach_memory(eng)
        self.assertTrue(eng.control_task_start(_spec(
            'fallback', ('trigger_left',),
            [(0, {'trigger_left': triggers.effect_off()})],
            duration_ms=100))['ok'])
        self._tick(eng)
        self.assertEqual(len(sink.writes), 1)
        sink.fail_next_release(1)
        with mock.patch.object(
                coordinator, 'release_all',
                wraps=coordinator.release_all) as release_all_spy:
            eng._close_link(link)
        self.assertEqual(release_all_spy.call_count, 1)
        self.assertEqual(len(sink.release_calls), 2)
        self.assertIs(sink.release_calls[0]['ok'], False)
        self.assertIs(sink.release_calls[1]['ok'], True)
        self.assertEqual(len(sink.writes), 2)
        self.assertEqual(len(sink.releases), 1)
        self.assertEqual(coordinator.snapshot()['claims'], [])
        self.assertIsNone(eng._control_session.scheduler)
        self.assertIsNone(eng.status['control_error'])
        eng.running.clear()

    def test_coordinator_change_discards_old_tasks_without_migration(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        self._attach_link(eng)
        coord_a, sink_a = self._attach_memory(eng)
        effect_off = bytes(triggers.effect_off())
        self.assertTrue(eng.control_task_start(_spec(
            'old-task', ('trigger_left',),
            [(0, {'trigger_left': effect_off})],
            duration_ms=100))['ok'])
        old_scheduler = eng._control_session.scheduler
        self._tick(eng)
        self.assertEqual(len(sink_a.writes), 1)

        coord_b = cs.ControlCoordinator(
            cs.MemoryControlSink(), mode='enforce')
        sink_b = coord_b.sink
        eng._control_session.install_usb_coordinator(coord_b)
        clock.advance_ms(20)
        self._tick(eng)
        self.assertEqual(len(sink_a.writes), 2)
        self.assertEqual(len(sink_a.releases), 1)
        self.assertEqual(coord_a.snapshot()['claims'], [])
        self.assertEqual(sink_b.writes, [])
        self.assertEqual(coord_b.snapshot()['claims'], [])
        self.assertIsNone(eng._control_session.scheduler)
        self.assertIsNot(eng._control_session.scheduler, old_scheduler)
        _assert_zero_status(self, eng.control_task_status(), 'enforce')

        result = eng.control_task_start(_spec(
            'new-task', ('trigger_right',),
            [(0, {'trigger_right': effect_off})],
            duration_ms=100))
        self.assertTrue(result['ok'])
        new_scheduler = eng._control_session.scheduler
        self.assertIsNot(new_scheduler, old_scheduler)
        self.assertIs(new_scheduler.coordinator, coord_b)
        status = eng.control_task_status()
        self.assertEqual(
            [task['task_id'] for task in status['active_tasks']],
            ['new-task'])
        self.assertEqual(status['counters'], {
            **ZERO_COUNTERS, 'started': 1})
        self.assertEqual(coord_b.snapshot()['claims'], [{
            'fields': ['trigger_right'], 'owner': 'tasks'}])
        self._tick(eng)
        self.assertEqual(len(sink_b.writes), 1)
        self.assertEqual(len(sink_a.writes), 2)
        eng.running.clear()

    def test_bridge_coordinator_reopen_uses_new_coordinator_no_stale_tasks(
            self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        self._attach_link(eng, virtual=True)
        sink_a = cs.MemoryControlSink()
        coord_a = cs.ControlCoordinator(sink_a, mode='enforce')
        eng._bridge = types.SimpleNamespace(
            control_coordinator=coord_a, control_snapshot=None)
        eng._control_session.install_usb_coordinator(None)
        effect_off = bytes(triggers.effect_off())
        self.assertTrue(eng.control_task_start(_spec(
            'bridge-old', ('trigger_left',),
            [(0, {'trigger_left': effect_off})],
            duration_ms=100))['ok'])
        old_scheduler = eng._control_session.scheduler
        self._tick(eng)
        self.assertEqual(len(sink_a.writes), 1)

        sink_b = cs.MemoryControlSink()
        coord_b = cs.ControlCoordinator(sink_b, mode='enforce')
        eng._bridge = types.SimpleNamespace(
            control_coordinator=coord_b, control_snapshot=None)
        clock.advance_ms(20)
        self._tick(eng)
        self.assertEqual(len(sink_a.writes), 2)
        self.assertEqual(len(sink_a.releases), 1)
        self.assertEqual(coord_a.snapshot()['claims'], [])
        self.assertEqual(sink_b.writes, [])
        self.assertIsNone(eng._control_session.scheduler)
        _assert_zero_status(self, eng.control_task_status(), 'enforce')

        self.assertTrue(eng.control_task_start(_spec(
            'bridge-new', ('trigger_right',),
            [(0, {'trigger_right': effect_off})],
            duration_ms=100))['ok'])
        new_scheduler = eng._control_session.scheduler
        self.assertIsNot(new_scheduler, old_scheduler)
        self.assertIs(new_scheduler.coordinator, coord_b)
        status = eng.control_task_status()
        self.assertEqual(
            [task['task_id'] for task in status['active_tasks']],
            ['bridge-new'])
        self.assertEqual(status['counters']['started'], 1)
        self._tick(eng)
        self.assertEqual(len(sink_b.writes), 1)
        self.assertEqual(eng.control_status()['claims'], [{
            'fields': ['trigger_right'], 'owner': 'tasks'}])
        eng.running.clear()

    def test_link_none_early_return_and_close_no_stale_state(self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        link = self._attach_link(eng)
        coordinator, sink = self._attach_memory(eng)
        self.assertTrue(eng.control_task_start(_spec(
            'held', ('player_leds',),
            [(0, {'player_leds': 1}), (40, {'player_leds': 2})],
            duration_ms=80))['ok'])
        scheduler = eng._control_session.scheduler
        self._tick(eng)
        self.assertEqual(len(sink.writes), 1)

        eng.link = None
        clock.advance_ms(50)
        with mock.patch.object(
                scheduler, 'tick', wraps=scheduler.tick) as tick_spy:
            with mock.patch.object(
                    eng.compensation_controller, 'reconcile'):
                eng._tick()
            tick_spy.assert_not_called()
        self.assertEqual(len(sink.writes), 1)
        status = eng.control_task_status()
        self.assertEqual(
            [task['task_id'] for task in status['active_tasks']],
            ['held'])
        self.assertIs(eng._control_session.scheduler, scheduler)

        eng.link = link
        eng._close_link(link)
        self.assertEqual(link.closed, 1)
        self.assertEqual(link.sent, [])
        self.assertEqual(len(sink.releases), 1)
        self.assertEqual(coordinator.snapshot()['claims'], [])
        self.assertIsNone(eng._control_session.scheduler)
        self.assertIsNone(eng._control_session.usb_coordinator)
        _assert_zero_status(self, eng.control_task_status(), 'enforce')

        writes_after_close = len(sink.writes)
        with mock.patch.object(
                scheduler, 'tick',
                side_effect=AssertionError('must not tick after close')):
            with mock.patch.object(
                    eng.compensation_controller, 'reconcile'):
                eng._tick()
                eng._tick()
        self.assertEqual(len(sink.writes), writes_after_close)
        # Repeated close with link None is idempotent.
        eng._close_link()
        self.assertEqual(len(sink.writes), writes_after_close)
        eng.running.clear()

    def test_close_then_reopen_creates_fresh_scheduler_and_cancel_idempotent(
            self):
        clock = _FakeClock(0.0)
        eng = self._engine('enforce', clock=clock)
        link1 = self._attach_link(eng)
        coord1, sink1 = self._attach_memory(eng)
        self.assertTrue(eng.control_task_start(_spec(
            'first-session', ('player_leds',),
            [(0, {'player_leds': 1})], duration_ms=100))['ok'])
        old_scheduler = eng._control_session.scheduler
        self._tick(eng)
        eng._close_link(link1)
        self.assertIsNone(eng._control_session.scheduler)
        self.assertEqual(coord1.snapshot()['claims'], [])
        _assert_zero_status(self, eng.control_task_status(), 'enforce')

        link2 = self._attach_link(eng)
        coord2, sink2 = self._attach_memory(eng)
        self.assertTrue(eng.control_task_start(_spec(
            'second-session', ('trigger_right',),
            [(0, {'trigger_right': triggers.effect_off()})],
            duration_ms=100))['ok'])
        new_scheduler = eng._control_session.scheduler
        self.assertIsNot(new_scheduler, old_scheduler)
        self.assertIs(new_scheduler.coordinator, coord2)
        status = eng.control_task_status()
        self.assertEqual(
            [task['task_id'] for task in status['active_tasks']],
            ['second-session'])
        self.assertEqual(status['counters'], {
            **ZERO_COUNTERS, 'started': 1})
        self._tick(eng)
        self.assertEqual(len(sink2.writes), 1)
        self.assertEqual(len(sink1.writes), 2)
        writes_before = len(sink2.writes)
        eng.control_task_cancel_all()
        eng.control_task_cancel_all()
        self.assertEqual(
            len(sink2.writes), writes_before + 1)
        self.assertEqual(coord2.snapshot()['claims'], [])
        status = eng.control_task_status()
        self.assertEqual(status['active_tasks'], [])
        self.assertEqual(status['pending_release'], [])
        self.assertEqual(status['counters']['cancelled'], 1)
        self.assertEqual(status['counters']['releases'], 1)
        eng.running.clear()


if __name__ == '__main__':
    unittest.main()
