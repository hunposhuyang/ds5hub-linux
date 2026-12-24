"""GTK-free tests for ds5.calibration_workflow (state machine, workers, protocol)."""
from __future__ import annotations

import copy
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import calibrate  # noqa: E402
from ds5.calibration_workflow import (  # noqa: E402
    CalibrationWorkflow, WorkflowEvent, WorkflowSnapshot,
)
from ui import calibration_presenter as P  # noqa: E402


def default_info(*, is_edge=False, serial='A12305TEST000001',
                 finetune=None, battery=80):
    values = list(finetune if finetune is not None else [1000] * 12)
    return {
        'is_edge': is_edge,
        'serial': serial,
        'firmware_date': 'Jan 29 2024',
        'color': '',
        'board': 'CFI-ZCP1' if is_edge else 'BDM-030',
        'genuine': True,
        'clone_reason': '',
        'old_firmware': False,
        'nvs': {'status': 'locked'},
        'finetune': values,
        'battery': {'percent': battery},
        'battery_ok': battery is not None and battery >= 30,
    }


class FakeHistory:
    def __init__(self, data=None):
        self.data = copy.deepcopy(data) if data is not None else {}
        self.get_calls = []
        self.set_calls = []
        self.add_calls = []
        self.clear_calls = []
        self.fail_get = None
        self.fail_clear = None
        self.fail_set = None
        self.fail_add = None

    def get(self, key):
        self.get_calls.append(key)
        if self.fail_get is not None:
            raise self.fail_get
        return copy.deepcopy(self.data.get(key))

    def set_saved_values(self, key, values):
        self.set_calls.append((key, list(values)))
        if self.fail_set is not None:
            raise self.fail_set
        container = self.data.setdefault(key, {
            'serial': key, 'original': None, 'entries': [],
            'saved_values': None})
        container['saved_values'] = [int(v) for v in values]

    def add_entry(self, key, entry):
        self.add_calls.append((key, copy.deepcopy(entry)))
        if self.fail_add is not None:
            raise self.fail_add
        container = self.data.setdefault(key, {
            'serial': key, 'original': None, 'entries': [],
            'saved_values': None})
        entries = container.setdefault('entries', [])
        if entry.get('id'):
            entries[:] = [e for e in entries if e.get('id') != entry['id']]
        entries.append(copy.deepcopy(entry))
        if entry.get('saved'):
            container['saved_values'] = [int(v) for v in entry['values']]
        return copy.deepcopy(entry)

    def clear(self, key):
        self.clear_calls.append(key)
        if self.fail_clear is not None:
            raise self.fail_clear
        container = self.data.get(key)
        if container is not None:
            container['entries'] = []


class FakeSession:
    def __init__(self, *, info=None, baseline='default', history=None,
                 trace=None):
        self.info = copy.deepcopy(info) if info is not None else default_info()
        if baseline == 'default':
            baseline = list(self.info.get('finetune') or [1000] * 12)
        self._saved_baseline = (None if baseline is None
                                else list(baseline))
        self.history = history
        self.trace = trace
        self.calls = []
        self.writes = []
        self.sleeps = []
        self.reload_values = None
        self.fail_preflight = None
        self.fail_write = None
        self.fail_undo = None
        self.fail_reload = None
        self.fail_start_range = None
        self.fail_finish_range = None
        self.fail_quick_center = None
        self.fail_center_begin = None
        self.fail_center_sample = None
        self.fail_center_end = None
        self.fail_cancel_in_progress = None
        self.fail_save = None
        self.save_result = {
            'success': True, 'pending_reboot': False,
            'nvs': {'status': 'locked'}, 'history_error': None,
        }
        self.update_baseline_on_save = False
        self.save_expected = None
        self.save_entry = None
        self.undo_expect = None
        self.history_write_on_write = False
        self.write_started = None
        self.closed = False

    @property
    def saved_baseline(self):
        if self._saved_baseline is None:
            return None
        return list(self._saved_baseline)

    @saved_baseline.setter
    def saved_baseline(self, value):
        self._saved_baseline = (None if value is None else list(value))

    def _log(self, name, *args):
        self.calls.append((name,) + args)
        if self.trace is not None:
            self.trace.append((name,) + args)

    def preflight(self, *, save_baseline=True):
        self._log('preflight', save_baseline)
        if self.fail_preflight is not None:
            raise self.fail_preflight
        return copy.deepcopy(self.info)

    def write_finetune(self, values):
        values = list(values)
        self._log('write', values)
        self.writes.append(values)
        if self.fail_write is not None:
            raise self.fail_write

    def sleep(self, seconds):
        self._log('sleep', seconds)
        self.sleeps.append(seconds)

    def quick_center_calibration(self):
        self._log('quick_center')
        if self.fail_quick_center is not None:
            raise self.fail_quick_center
        return {'samples': 5}

    def ensure_locked(self):
        self._log('ensure_locked')
        return True

    def center_begin(self):
        self._log('center_begin')
        if self.fail_center_begin is not None:
            raise self.fail_center_begin

    def center_sample(self):
        self._log('center_sample')
        if self.fail_center_sample is not None:
            raise self.fail_center_sample

    def center_end(self):
        self._log('center_end')
        if self.fail_center_end is not None:
            raise self.fail_center_end

    def start_range(self):
        self._log('start_range')
        if self.fail_start_range is not None:
            raise self.fail_start_range
        return calibrate.RangeTracker(('L', 'R'))

    def finish_range(self):
        self._log('finish_range')
        if self.fail_finish_range is not None:
            raise self.fail_finish_range

    def cancel_range_best_effort(self):
        self._log('cancel_range_best_effort')

    def cancel_in_progress(self):
        self._log('cancel_in_progress')
        if self.fail_cancel_in_progress is not None:
            raise self.fail_cancel_in_progress

    def undo_temporary(self, *, expect_values=None):
        self._log('undo', expect_values)
        self.undo_expect = (None if expect_values is None
                            else list(expect_values))
        if self.fail_undo is not None:
            raise self.fail_undo
        return True

    def reload_finetune(self):
        self._log('reload')
        if self.fail_reload is not None:
            raise self.fail_reload
        values = (list(self.reload_values) if self.reload_values is not None
                  else list(self.info.get('finetune') or [1000] * 12))
        self.info['finetune'] = list(values)
        return list(values)

    def save_permanent(self, expected_values=None, *, history_entry=None):
        values = (list(expected_values) if expected_values is not None
                  else None)
        self._log('save', values, history_entry)
        self.save_expected = values
        self.save_entry = copy.deepcopy(history_entry)
        if self.fail_save is not None:
            raise self.fail_save
        if self.update_baseline_on_save and values is not None:
            self._saved_baseline = list(values)
            if self.history is not None and history_entry is not None:
                serial = self.info.get('serial') or ''
                key = calibrate.history_key(serial) if serial else ''
                if key:
                    self.history.set_saved_values(key, values)
                    self.history.add_entry(key, history_entry)
        return copy.deepcopy(self.save_result)


class FakeHost:
    def __init__(self, session=None, sessions=None, *, availability=None,
                 trace=None):
        self.session = session
        self.sessions = list(sessions) if sessions is not None else None
        self.availability_data = availability or {
            'available': True, 'reason': None, 'message': 'USB 直连',
            'session_active': True,
        }
        self.trace = trace
        self.open_calls = 0
        self.avail_calls = 0
        self.read_calls = 0
        self.released = []
        self.open_error = None
        self.release_error = None
        self.inputs = []
        self.default_input = {
            'input': {'sticks_norm': {'lx': 0.0, 'ly': 0.0,
                                      'rx': 0.0, 'ry': 0.0},
                      'ts': 0.0, 'battery': None},
            'device': {'connected': True},
            'time': 0.0,
        }
        self.read_error = None

    def _log(self, name, *args):
        if self.trace is not None:
            self.trace.append((name,) + args)

    def open_session(self):
        self.open_calls += 1
        self._log('open')
        if self.open_error is not None:
            raise self.open_error
        if self.sessions is not None:
            return self.sessions.pop(0)
        return self.session

    def release_session(self, session):
        self._log('release')
        self.released.append(session)
        if self.release_error is not None:
            raise self.release_error

    def availability(self):
        self.avail_calls += 1
        self._log('availability')
        return copy.deepcopy(self.availability_data)

    def read_input(self):
        self.read_calls += 1
        self._log('input')
        if self.read_error is not None:
            raise self.read_error
        if self.inputs:
            if len(self.inputs) > 1:
                return copy.deepcopy(self.inputs.pop(0))
            return copy.deepcopy(self.inputs[0])
        return copy.deepcopy(self.default_input)


class SyncScheduler:
    def __init__(self, trace=None):
        self.trace = trace
        self.spawned = 0
        self.wakes = 0
        self.scheduled = []
        self.cancelled = []
        self._next_handle = 0
        self.fail_spawn = False
        self.spawn_exception = None
        self.wake_exception = None
        self.fail_schedule = False
        self.schedule_exception = None
        self._log_spawn = True

    def spawn(self, task, on_complete):
        self.spawned += 1
        if self.trace is not None:
            self.trace.append(('spawn',))
        if self.spawn_exception is not None:
            raise self.spawn_exception
        if self.fail_spawn:
            return False
        try:
            result = task()
        except Exception as exc:
            ok, payload = False, exc
        else:
            ok, payload = True, result
        on_complete(ok, payload)
        return True

    def wake(self):
        self.wakes += 1
        if self.wake_exception is not None:
            raise self.wake_exception
        return True

    def schedule(self, delay_seconds, callback):
        if self.schedule_exception is not None:
            raise self.schedule_exception
        if self.fail_schedule:
            return None
        self._next_handle += 1
        handle = self._next_handle
        self.scheduled.append({
            'handle': handle, 'delay': delay_seconds,
            'callback': callback, 'fired': False, 'cancelled': False,
        })
        return handle

    def cancel(self, handle):
        self.cancelled.append(handle)
        for entry in self.scheduled:
            if entry['handle'] == handle:
                entry['cancelled'] = True
                return True
        return True

    def pending_timers(self):
        return [e for e in self.scheduled if not e['fired']
                and not e['cancelled']]

    def fire_next(self):
        pending = self.pending_timers()
        if not pending:
            raise AssertionError('no armed timer')
        entry = pending[0]
        entry['fired'] = True
        return entry['callback']()


class ManualScheduler(SyncScheduler):
    def __init__(self, trace=None):
        super().__init__(trace)
        self.pending_jobs = []

    def spawn(self, task, on_complete):
        self.spawned += 1
        if self.trace is not None:
            self.trace.append(('spawn',))
        if self.spawn_exception is not None:
            raise self.spawn_exception
        if self.fail_spawn:
            return False
        self.pending_jobs.append((task, on_complete))
        return True

    def run_next(self):
        task, on_complete = self.pending_jobs.pop(0)
        try:
            result = task()
        except Exception as exc:
            ok, payload = False, exc
        else:
            ok, payload = True, result
        on_complete(ok, payload)
        return ok

    def run_all(self):
        results = []
        while self.pending_jobs:
            results.append(self.run_next())
        return results


def input_snap(*, time=0.0, ts=None, lx=0.0, ly=0.0, rx=0.0, ry=0.0,
               battery=None, connected=True, dpad=None, l2=0, r2=0):
    inp = {
        'sticks_norm': {'lx': lx, 'ly': ly, 'rx': rx, 'ry': ry},
        'ts': time if ts is None else ts,
        'battery': battery,
        'dpad': dpad if dpad is not None else 8,
        'l2': l2, 'r2': r2,
    }
    return {
        'input': inp,
        'device': {'connected': connected},
        'time': time,
    }


def make_ready(*, session=None, host=None, scheduler=None, clock=None,
               wall_clock=None, trace=None, **session_kw):
    if session is None:
        session = FakeSession(trace=trace, **session_kw)
    if host is None:
        host = FakeHost(session=session, trace=trace)
    if scheduler is None:
        scheduler = SyncScheduler(trace=trace)
    wf = CalibrationWorkflow(host, scheduler, clock=clock,
                             wall_clock=wall_clock)
    if not wf.start_preflight():
        raise AssertionError('preflight failed')
    if hasattr(scheduler, 'run_all'):
        scheduler.run_all()
    wf.drain_completions()
    events = wf.drain_events()
    if not events or events[-1].type != 'preflight_ok':
        raise AssertionError(f'preflight events: {events}')
    return wf, host, session, scheduler


class ImportIsolationTests(unittest.TestCase):
    def test_workflow_import_has_no_gtk_or_heavy_deps(self):
        code = (
            'import sys, ds5.calibration_workflow;'
            'bad=[n for n in ("gi","ui","ds5.ui","ds5.engine","ds5.bridge",'
            '"ds5.audio","ds5.mic","numpy","scipy") if n in sys.modules];'
            'print(",".join(bad))'
        )
        out = subprocess.check_output(
            [sys.executable, '-c', code], cwd=str(_ROOT), text=True).strip()
        self.assertEqual(out, '')


class PreflightTests(unittest.TestCase):
    def test_preflight_success_info_model_and_baseline_four_states(self):
        cases = [
            ('valid', [2000] * 12, [2000] * 12),
            ('none', None, None),
            ('empty', [], None),
            ('invalid', [70000] + [0] * 11, None),
        ]
        for name, baseline, expected_saved in cases:
            with self.subTest(name=name):
                session = FakeSession(baseline=baseline)
                trace = []
                wf, host, session, sched = make_ready(
                    session=session, trace=trace)
                snap = wf.snapshot()
                self.assertEqual(snap.phase, 'ready')
                self.assertFalse(snap.busy)
                self.assertIsNone(snap.busy_kind)
                self.assertEqual(snap.info['serial'], 'A12305TEST000001')
                self.assertEqual(snap.model['values'], [1000] * 12)
                expected = expected_saved or [1000] * 12
                self.assertEqual(snap.model['saved'], expected)
                self.assertEqual(snap.sent, [1000] * 12)
                self.assertEqual(session.calls[0][0], 'preflight')
                self.assertEqual(host.open_calls, 1)
                self.assertEqual(wf.drain_events(), [])
                # availability cached only on explicit refresh.
                self.assertEqual(host.avail_calls, 0)

    def test_preflight_open_session_error(self):
        session = FakeSession()
        trace = []
        host = FakeHost(session=session, trace=trace)
        host.open_error = RuntimeError('no device')
        sched = SyncScheduler(trace=trace)
        wf = CalibrationWorkflow(host, sched)
        self.assertFalse(wf.start_preflight())
        snap = wf.snapshot()
        self.assertEqual(snap.phase, 'error')
        self.assertEqual(snap.preflight_error, 'no device')
        self.assertFalse(snap.busy)
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['preflight_failed'])
        self.assertIsInstance(events[0].exc, RuntimeError)
        self.assertEqual(host.released, [])
        # availability not touched until presenter refresh flag.
        state = P.initial_state()
        flags = P.apply_event(state, events[0])
        self.assertIn('availability', flags)
        wf.refresh_availability()
        self.assertEqual(host.avail_calls, 1)

    def test_preflight_spawn_false_releases_before_event_and_availability(self):
        session = FakeSession()
        trace = []
        host = FakeHost(session=session, trace=trace)
        host.open_error = None
        sched = SyncScheduler(trace=trace)
        sched.fail_spawn = True
        wf = CalibrationWorkflow(host, sched)
        self.assertFalse(wf.start_preflight())
        snap = wf.snapshot()
        self.assertEqual(snap.phase, 'error')
        self.assertFalse(snap.busy)
        self.assertEqual(host.released, [session])
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['preflight_failed'])
        self.assertIsInstance(events[0].exc, RuntimeError)
        state = P.initial_state()
        flags = P.apply_event(state, events[0])
        if 'availability' in flags:
            wf.refresh_availability()
        # release happened before availability refresh.
        self.assertEqual(trace[-2:], [('release',), ('availability',)])

    def test_preflight_worker_exception_releases_session(self):
        session = FakeSession()
        session.fail_preflight = calibrate.CalibrationError('clone', 'bad')
        trace = []
        host = FakeHost(session=session, trace=trace)
        sched = SyncScheduler(trace=trace)
        wf = CalibrationWorkflow(host, sched)
        self.assertTrue(wf.start_preflight())
        self.assertTrue(wf.snapshot().busy)
        self.assertEqual(wf.snapshot().busy_kind, 'preflight')
        # completion already queued by sync scheduler; still busy until drain.
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertEqual(snap.phase, 'error')
        self.assertFalse(snap.busy)
        self.assertIsNone(snap.busy_kind)
        self.assertEqual(host.released, [session])
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['preflight_failed'])
        self.assertEqual(events[0].exc.code, 'clone')
        self.assertEqual(trace[:2], [('open',), ('spawn',)])

    def test_preflight_reentry_clears_state_and_guards(self):
        trace = []
        session1 = FakeSession()
        session2 = FakeSession(baseline=[1500] * 12)
        host = FakeHost(sessions=[session1, session2], trace=trace)
        sched = SyncScheduler(trace=trace)
        wf = CalibrationWorkflow(host, sched, clock=lambda: 1.0)
        self.assertTrue(wf.start_preflight())
        wf.drain_completions()
        wf.drain_events()
        # Create state that must be cleared on re-entry.
        wf.record_before()
        wf.record_after()
        wf.set_save_confirm('save')
        wf.nudge(0, 5)
        timer_handle = sched.scheduled[-1]['handle']
        wf.quick_center(True)
        wf.drain_completions()
        wf.drain_events()
        self.assertTrue(wf.snapshot().temp_active)
        self.assertIsNotNone(wf.snapshot().before)
        wf.record_after()
        self.assertIsNotNone(wf.snapshot().after)
        wf._ft_error = 'old error'
        self.assertTrue(wf.start_preflight())
        # released old session before opening new one; timer canceled.
        self.assertEqual(host.released, [session1])
        self.assertIn(timer_handle, sched.cancelled)
        snap = wf.snapshot()
        self.assertEqual(snap.phase, 'preflighting')
        self.assertTrue(snap.busy)
        self.assertEqual(snap.busy_kind, 'preflight')
        self.assertIsNone(snap.info)
        self.assertIsNone(snap.model)
        self.assertEqual(snap.sent, [])
        self.assertFalse(snap.temp_active)
        self.assertEqual(snap.ft_error, '')
        self.assertIsNone(snap.before)
        self.assertIsNone(snap.after)
        self.assertFalse(snap.four_active)
        self.assertFalse(snap.range_active)
        self.assertEqual(snap.history_state, 'uninitialized')
        self.assertFalse(snap.debounce_scheduled)
        self.assertFalse(snap.ft_pending)
        wf.drain_completions()
        self.assertEqual(wf.snapshot().phase, 'ready')
        self.assertEqual(wf.snapshot().model['saved'], [1500] * 12)

        # Guard rejects when busy/auto/writing with no side effect.
        manual = ManualScheduler()
        wf2, host2, session2, sched2 = make_ready(scheduler=manual)
        wf2.quick_center(True)
        self.assertTrue(wf2.snapshot().busy)
        gen = wf2._generation
        self.assertFalse(wf2.start_preflight())
        self.assertEqual(wf2._generation, gen)
        self.assertEqual(host2.open_calls, 1)
        self.assertEqual(host2.released, [])
        manual.run_next()
        wf2.drain_completions()
        self.assertFalse(wf2.snapshot().busy)

    def test_close_late_preflight_completion_is_discarded(self):
        session = FakeSession()
        trace = []
        host = FakeHost(session=session, trace=trace)
        manual = ManualScheduler(trace=trace)
        wf = CalibrationWorkflow(host, manual)
        self.assertTrue(wf.start_preflight())
        self.assertTrue(wf.snapshot().busy)
        self.assertTrue(wf.close())
        self.assertEqual(host.released, [session])
        self.assertTrue(wf.snapshot().closed)
        self.assertEqual(wf.snapshot().phase, 'closed')
        closed_events = wf.drain_events()
        self.assertEqual([e.type for e in closed_events], ['closed'])
        # Late worker completion after close must be discarded.
        manual.run_all()
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertTrue(snap.closed)
        self.assertEqual(snap.phase, 'closed')
        self.assertFalse(snap.busy)
        self.assertIsNone(snap.model)
        self.assertEqual(wf.drain_events(), [])
        self.assertEqual(host.released, [session])

    def test_closed_workflow_rejects_preflight_and_tick_drains_without_input(self):
        host = FakeHost(session=FakeSession())
        wf = CalibrationWorkflow(host, SyncScheduler())
        wf.close()
        wf.drain_events()
        self.assertFalse(wf.start_preflight())
        self.assertFalse(wf.tick())
        self.assertEqual(host.read_calls, 0)


class DebounceTests(unittest.TestCase):
    def test_debounce_90ms_single_continuous_edits_and_no_change(self):
        trace = []
        wf, host, session, sched = make_ready(trace=trace)
        self.assertTrue(wf.nudge(0, 5))
        self.assertEqual(len(sched.pending_timers()), 1)
        entry = sched.pending_timers()[0]
        self.assertEqual(entry['delay'], 0.09)
        self.assertTrue(wf.snapshot().debounce_scheduled)
        # Continuous edits do not reset/duplicate the armed timer.
        wf.nudge(0, 5)
        self.assertEqual(len(sched.pending_timers()), 1)
        self.assertEqual(len(sched.scheduled), 1)
        sched.fire_next()
        self.assertEqual(session.writes, [[1010] + [1000] * 11])
        self.assertFalse(wf.snapshot().debounce_scheduled)
        self.assertTrue(wf.snapshot().ft_writing)
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertFalse(snap.ft_writing)
        self.assertEqual(snap.sent, [1010] + [1000] * 11)
        self.assertEqual(snap.model['values'], [1010] + [1000] * 11)
        self.assertEqual(snap.ft_error, '')
        self.assertEqual(wf.drain_events(), [])
        self.assertIsNone(session.history)
        # No-change flush does not write.
        wf.nudge(0, 0)
        self.assertEqual(len(sched.pending_timers()), 1)
        sched.fire_next()
        self.assertEqual(len(session.writes), 1)
        wf.drain_completions()
        self.assertFalse(wf.snapshot().ft_pending)

    def test_debounce_success_writes_history_finetune(self):
        hist = FakeHistory()
        session = FakeSession(history=hist)
        wf, host, session, sched = make_ready(session=session,
                                               wall_clock=lambda: 10.5)
        wf.nudge(0, 5)
        sched.fire_next()
        wf.drain_completions()
        self.assertEqual(len(hist.add_calls), 1)
        key, entry = hist.add_calls[0]
        self.assertEqual(key, 'A12305TEST000001')
        self.assertTrue(entry['id'].startswith('ft-'))
        self.assertEqual(entry['ts'], 10.5)
        self.assertEqual(entry['type'], 'finetune')
        self.assertEqual(entry['values'], [1005] + [1000] * 11)
        self.assertFalse(entry['saved'])
        self.assertEqual(len(session.writes), 1)

    def test_pending_when_busy_and_rescheduled_after_operation(self):
        manual = ManualScheduler()
        wf, host, session, sched = make_ready(scheduler=manual)
        wf.nudge(0, 5)
        fire = sched.pending_timers()[0]
        fire['fired'] = True
        # Start a busy operation before the timer fires.
        wf.quick_center(True)
        self.assertTrue(wf.snapshot().busy)
        fire['callback']()
        self.assertTrue(wf.snapshot().ft_pending)
        self.assertEqual(session.writes, [])
        # Complete operation -> _finish_op reschedules 90 ms write.
        manual.run_next()
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertFalse(snap.busy)
        self.assertFalse(snap.ft_pending)
        self.assertTrue(snap.debounce_scheduled)
        self.assertEqual(len(sched.pending_timers()), 1)
        self.assertEqual(len(session.writes), 0)
        sched.fire_next()
        # Timer fired -> flush spawned a manual worker; run and commit it.
        manual.run_next()
        wf.drain_completions()
        self.assertEqual(session.writes, [[1005] + [1000] * 11])

    def test_write_failure_reverts_only_matching_values_and_keeps_undo_redo(self):
        session = FakeSession()
        wf, host, session, sched = make_ready(session=session)
        wf.nudge(0, 5)
        wf.nudge(0, 5)
        self.assertTrue(wf.snapshot().model['can_undo'])
        session.fail_write = OSError('write failed')
        sched.fire_next()
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertEqual(snap.ft_error, 'write failed')
        self.assertFalse(snap.ft_writing)
        self.assertFalse(snap.ft_pending)
        self.assertFalse(snap.debounce_scheduled)
        self.assertEqual(snap.model['values'], [1000] * 12)
        self.assertEqual(snap.sent, [1000] * 12)
        self.assertTrue(snap.model['can_undo'])
        self.assertTrue(snap.model['can_redo'] is not None)
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['ft_write_failed'])
        self.assertEqual(str(events[0].exc), 'write failed')
        # no automatic retry scheduled
        self.assertEqual(sched.pending_timers(), [])

    def test_write_failure_keeps_newer_values_and_spawn_failure(self):
        manual = ManualScheduler()
        wf, host, session, sched = make_ready(scheduler=manual)
        wf.nudge(0, 5)
        timer = sched.pending_timers()[0]
        timer['fired'] = True
        timer['callback']()  # spawns pending write
        self.assertTrue(wf.snapshot().ft_writing)
        # Simulate a newer edit value before the worker result arrives.
        wf._model.set_values([1050] + [1000] * 11, record=True)
        session.fail_write = OSError('nope')
        manual.run_next()
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertEqual(snap.ft_error, 'nope')
        self.assertEqual(snap.model['values'], [1050] + [1000] * 11)
        wf.drain_events()

        # Spawn failure for ft write reports ft_write_failed and does not
        # revert when values match attempt? It reverts matching values.
        session2 = FakeSession()
        manual2 = ManualScheduler()
        wf2, host2, session2, sched2 = make_ready(
            session=session2, scheduler=manual2)
        wf2.nudge(0, 5)
        manual2.fail_spawn = True
        sched2.fire_next()
        snap2 = wf2.snapshot()
        self.assertFalse(snap2.ft_writing)
        self.assertEqual(snap2.ft_error, 'thread start failed')
        self.assertEqual(snap2.model['values'], [1000] * 12)
        events2 = wf2.drain_events()
        self.assertEqual([e.type for e in events2], ['ft_write_failed'])

    def test_schedule_failure_executes_flush_synchronously(self):
        session = FakeSession()
        sched = SyncScheduler()
        wf, host, session, sched = make_ready(
            session=session, scheduler=sched)
        sched.fail_schedule = True
        wf.nudge(0, 5)
        self.assertEqual(session.writes, [[1005] + [1000] * 11])
        wf.drain_completions()
        self.assertEqual(wf.snapshot().sent, [1005] + [1000] * 11)
        # schedule raise also falls back immediately.
        session2 = FakeSession()
        sched2 = SyncScheduler()
        wf2, host2, session2, sched2 = make_ready(
            session=session2, scheduler=sched2)
        sched2.schedule_exception = RuntimeError('timer fail')
        wf2.nudge(1, 5)
        self.assertEqual(len(session2.writes), 1)
        wf2.drain_completions()
        self.assertEqual(wf2.snapshot().sent[1], 1005)


class UndoTests(unittest.TestCase):
    def test_undo_captures_baseline_and_worker_sequence(self):
        manual = ManualScheduler()
        session = FakeSession(baseline=[2000] * 12)
        wf, host, session, sched = make_ready(
            session=session, scheduler=manual)
        wf.nudge(0, 5)
        timer = sched.pending_timers()[0]
        timer['fired'] = True
        timer['callback']()  # pending ft write spawn? No: busy false -> flush
        # flush didn't spawn because manual timer fired outside busy -> it
        # did spawn ft write into pending_jobs; clear it for this test.
        manual.pending_jobs.clear()
        wf._ft_writing = False
        wf._ft_pending = True
        wf.undo_temporary()
        # baseline captured before worker; mutate session afterwards.
        session.saved_baseline = [3000] * 12
        self.assertTrue(wf.snapshot().busy)
        manual.run_next()
        wf.drain_completions()
        self.assertEqual(session.undo_expect, [2000] * 12)
        names = [c[0] for c in session.calls]
        self.assertIn('undo', names)
        self.assertEqual(names.index('undo') + 1, names.index('reload'))
        # Only session.undo_temporary cancels range; workflow adds no extra.
        self.assertEqual(names.count('cancel_range_best_effort'), 0)
        self.assertFalse(wf.snapshot().busy)
        self.assertFalse(wf.snapshot().debounce_scheduled)
        self.assertFalse(wf.snapshot().ft_pending)
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['undone'])
        snap = wf.snapshot()
        self.assertEqual(snap.model['values'], [1000] * 12)
        self.assertEqual(snap.model['saved'], [2000] * 12)
        self.assertEqual(snap.sent, [1000] * 12)
        self.assertFalse(snap.temp_active)
        self.assertIsNone(snap.after)
        self.assertFalse(snap.four_active)
        self.assertFalse(snap.range_active)

    def test_undo_success_state_reset_invalid_baseline(self):
        session = FakeSession(baseline=[70000] + [0] * 11)
        wf, host, session, sched = make_ready(session=session)
        wf.record_after()
        wf.quick_center(True)
        wf.drain_completions()
        wf.drain_events()
        self.assertTrue(wf.snapshot().temp_active)
        wf.undo_temporary()
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertEqual(snap.model['saved'], snap.model['values'])
        self.assertFalse(snap.temp_active)
        self.assertIsNone(snap.after)
        self.assertFalse(snap.range_active)
        self.assertFalse(snap.four_active)
        self.assertEqual([e.type for e in wf.drain_events()], ['undone'])

    def test_undo_failure_preserves_state_and_reschedules_pending(self):
        manual = ManualScheduler()
        session = FakeSession()
        wf, host, session, sched = make_ready(
            session=session, scheduler=manual)
        wf.quick_center(True)
        manual.run_next()
        wf.drain_completions()
        wf.drain_events()
        self.assertTrue(wf.snapshot().temp_active)
        # Arm a debounce timer, then use it while undo is busy to set pending.
        wf.nudge(0, 5)
        model_before = wf.snapshot().model
        timer = sched.pending_timers()[0]
        timer['fired'] = True
        session.fail_undo = RuntimeError('undo failed')
        wf.undo_temporary()
        self.assertTrue(wf.snapshot().busy)
        timer['callback']()
        self.assertTrue(wf.snapshot().ft_pending)
        manual.run_next()
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertEqual(snap.model['values'], model_before['values'])
        self.assertTrue(snap.temp_active)
        self.assertFalse(snap.busy)
        # Failure re-schedules pending write instead of sticking.
        self.assertFalse(snap.ft_pending)
        self.assertTrue(snap.debounce_scheduled)
        self.assertEqual(len(sched.pending_timers()), 1)
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['operation_failed'])
        self.assertEqual(str(events[0].exc), 'undo failed')


class AutoOuterTests(unittest.TestCase):
    def test_auto_worker_order_sleep_and_input(self):
        trace = []
        session = FakeSession(trace=trace)
        host = FakeHost(session=session, trace=trace)
        sched = SyncScheduler(trace=trace)
        wf, host, session, sched = make_ready(
            session=session, host=host, scheduler=sched, trace=trace)
        wf.set_edit_context('circularity', 5, True)
        host.inputs = [
            input_snap(time=1.0, ts=1.0, lx=0.99, ly=0.1, l2=200),
        ]
        wf.tick(input_snap(time=0.5, ts=0.5, lx=0.99, ly=0.1, l2=200))
        # Sync scheduler ran the auto task inside the tick; drain completion.
        wf.drain_completions()
        self.assertFalse(wf.snapshot().auto_running)
        self.assertEqual(len(session.writes), 1)
        # Locate write -> sleep -> input ordering from shared trace.
        idx_write = next(i for i, e in enumerate(trace)
                         if e and e[0] == 'write')
        self.assertEqual(trace[idx_write + 1], ('sleep', 0.06))
        self.assertEqual(trace[idx_write + 2], ('input',))
        self.assertEqual(session.sleeps, [0.06])
        self.assertEqual(host.read_calls, 1)
        self.assertFalse(wf.snapshot().model['dirty'])
        self.assertEqual(wf.drain_events(), [])

    def test_auto_partial_success_on_exception(self):
        session = FakeSession()
        host = FakeHost(session=session)
        sched = SyncScheduler()
        wf, host, session, sched = make_ready(
            session=session, host=host, scheduler=sched)
        wf.set_edit_context('circularity', 5, True)
        # First host.read_input called by worker raises -> last_success is
        # the first written candidate.
        host.read_error = OSError('link lost')
        wf.tick(input_snap(time=0.5, ts=0.5, lx=0.99, ly=0.1, l2=200))
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertFalse(snap.auto_running)
        self.assertEqual(len(session.writes), 1)
        self.assertEqual(snap.model['values'], session.writes[-1])
        self.assertEqual(snap.sent, session.writes[-1])
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['operation_failed'])
        self.assertEqual(str(events[0].exc), 'link lost')

    def test_auto_spawn_failure_clears_running_emits_and_keeps_latch(self):
        wf, host, session, sched = make_ready()
        wf.set_edit_context('circularity', 5, True)
        sched.fail_spawn = True
        wf.tick(input_snap(time=0.5, ts=0.5, lx=0.99, ly=0.1, l2=200))
        snap = wf.snapshot()
        self.assertFalse(snap.auto_running)
        self.assertTrue(snap.auto_latched)
        self.assertEqual(session.writes, [])
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['operation_failed'])
        self.assertEqual(str(events[0].exc), 'thread start failed')
        # Old latch behavior: holding the trigger does not retry while latched.
        spawned = sched.spawned
        wf.tick(input_snap(time=0.6, ts=0.6, lx=0.99, ly=0.1, l2=200))
        self.assertTrue(wf.snapshot().auto_latched)
        self.assertFalse(wf.snapshot().auto_running)
        self.assertEqual(sched.spawned, spawned)
        self.assertEqual(wf.drain_events(), [])

    def test_auto_worker_20_round_upper_bound_trajectory(self):
        class CappedSearch:
            def __init__(self, model, stick, x, y):
                self.model = model
                self.stick = stick
                self.idx = 4
                self.suffix = 'LR'
                self.active = True
                self.calls = 0

            def candidate(self, values):
                if self.calls >= 20:
                    return None
                self.calls += 1
                return 1000 + self.calls

            def observe(self, axis):
                return False

        session = FakeSession()
        host = FakeHost(session=session)
        sched = SyncScheduler()
        wf, host, session, sched = make_ready(
            session=session, host=host, scheduler=sched)
        wf.set_edit_context('circularity', 5, True)
        import unittest.mock as mock_mod
        with mock_mod.patch.object(calibrate, 'AutoOuterSearch',
                                   CappedSearch):
            wf.tick(input_snap(time=0.5, ts=0.5, lx=0.99, ly=0.1, l2=200))
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertFalse(snap.auto_running)
        self.assertEqual(len(session.writes), 20)
        self.assertEqual([w[4] for w in session.writes],
                         list(range(1001, 1021)))
        self.assertEqual(host.read_calls, 20)
        self.assertEqual(snap.model['values'][4], 1020)
        self.assertEqual(wf.drain_events(), [])

    def test_auto_trigger_conditions_latch_and_auto_running_early_return(self):
        manual = ManualScheduler()
        wf, host, session, sched = make_ready(scheduler=manual)
        # Page inactive => no auto.
        wf.set_edit_context('circularity', 5, False)
        wf.tick(input_snap(time=0.5, ts=0.5, lx=0.99, ly=0.1, l2=200))
        self.assertFalse(wf.snapshot().auto_running)
        self.assertFalse(wf.snapshot().auto_latched)
        # Center mode => no auto.
        wf.set_edit_context('center', 5, True)
        wf.tick(input_snap(time=0.5, ts=0.5, lx=0.99, ly=0.1, l2=200))
        self.assertFalse(wf.snapshot().auto_running)
        # Circularity mode but trigger below threshold.
        wf.set_edit_context('circularity', 5, True)
        wf.tick(input_snap(time=0.5, ts=0.5, lx=0.99, ly=0.1, l2=128))
        self.assertFalse(wf.snapshot().auto_running)
        # Trigger starts auto; latch becomes true.
        wf.tick(input_snap(time=0.6, ts=0.6, lx=0.99, ly=0.1, l2=200))
        self.assertTrue(wf.snapshot().auto_running)
        self.assertTrue(wf.snapshot().auto_latched)
        # auto_running early return resets latch on following tick.
        wf.tick(input_snap(time=0.7, ts=0.7, lx=0.99, ly=0.1, l2=200))
        snap = wf.snapshot()
        self.assertTrue(snap.auto_running)
        self.assertFalse(snap.auto_latched)
        # Low trigger also resets latch.
        wf.tick(input_snap(time=0.8, ts=0.8, lx=0.99, ly=0.1, l2=0))
        self.assertFalse(wf.snapshot().auto_latched)

    def test_auto_close_cancels_token_and_discards_stale_completion(self):
        trace = []
        manual = ManualScheduler(trace=trace)
        session = FakeSession(trace=trace)
        host = FakeHost(session=session, trace=trace)
        wf, host, session, sched = make_ready(
            session=session, host=host, scheduler=manual, trace=trace)
        wf.set_edit_context('circularity', 5, True)
        wf.tick(input_snap(time=0.5, ts=0.5, lx=0.99, ly=0.1, l2=200))
        self.assertTrue(wf.snapshot().auto_running)
        self.assertEqual(manual.pending_jobs and len(manual.pending_jobs), 1)
        wf.close()
        wf.drain_events()
        self.assertFalse(wf.snapshot().auto_running)
        # Worker queued before close runs later; token/closed stops writes and
        # stale completion is discarded.
        manual.run_all()
        wf.drain_completions()
        self.assertEqual(session.writes, [])
        self.assertEqual(host.read_calls, 0)
        self.assertEqual(wf.drain_events(), [])
        self.assertEqual(wf.snapshot().phase, 'closed')


class SaveTests(unittest.TestCase):
    def _ready(self, **kwargs):
        session = FakeSession(**kwargs)
        hist = session.history
        wf, host, session, sched = make_ready(
            session=session, wall_clock=lambda: 1700000000.123)
        return wf, host, session, sched

    def test_save_precondition_order_and_rejection_codes(self):
        # Missing session/info/model => silent unavailable code.
        bare = CalibrationWorkflow(FakeHost(session=FakeSession()),
                                   SyncScheduler())
        self.assertEqual(bare.save_permanent(), 'unavailable')
        self.assertEqual(bare.drain_events(), [])
        wf, host, session, sched = self._ready()
        # Battery before confirm and busy.
        wf.set_save_confirm('bad')
        self.assertEqual(wf.save_permanent(), 'battery')
        ev = wf.drain_events()
        self.assertEqual([e.type for e in ev], ['save_rejected'])
        self.assertEqual(ev[0].reason, 'battery')
        # Set battery via tick.
        wf.tick(input_snap(time=0.0, ts=0.0, battery=29))
        self.assertEqual(wf.save_permanent(), 'battery')
        wf.drain_events()
        wf.tick(input_snap(time=0.1, ts=0.1, battery=50))
        self.assertEqual(wf.save_permanent(), 'confirm')
        ev = wf.drain_events()
        self.assertEqual(ev[0].type, 'save_rejected')
        self.assertEqual(ev[0].reason, 'confirm')

        # Bad confirm + busy returns confirm and preserves pending/timer.
        manual = ManualScheduler()
        wf2, host2, session2, sched2 = make_ready(scheduler=manual)
        wf2.tick(input_snap(time=0.0, ts=0.0, battery=50))
        wf2.set_save_confirm('bad')
        wf2.quick_center(True)
        self.assertTrue(wf2.snapshot().busy)
        self.assertEqual(wf2.save_permanent(), 'confirm')
        wf2.drain_completions()
        # Valid values + busy returns busy and keeps timer/pending.
        wf3, host3, session3, sched3 = make_ready(scheduler=manual)
        wf3.tick(input_snap(time=0.0, ts=0.0, battery=50))
        wf3.set_save_confirm('save ')
        wf3.nudge(0, 5)
        timer = sched3.pending_timers()[0]
        wf3.quick_center(True)
        self.assertEqual(wf3.save_permanent(), 'busy')
        self.assertEqual(wf3.drain_events(), [])
        self.assertFalse(timer['cancelled'])
        self.assertFalse(session3.save_expected)
        # Complete busy op and cleanup timer.
        manual.run_next()
        wf3.drain_completions()
        wf3.drain_events()

    def test_save_guard_matrix_silent_and_preserves_pending(self):
        manual = ManualScheduler()
        wf, host, session, sched = make_ready(scheduler=manual)
        wf.tick(input_snap(time=0.0, ts=0.0, battery=80))
        wf.set_save_confirm('SAVE')
        wf.quick_center(True)
        self.assertTrue(wf.snapshot().busy)
        # low battery + busy => battery wins.
        wf.tick(input_snap(time=0.1, ts=0.1, battery=20))
        self.assertEqual(wf.save_permanent(), 'battery')
        self.assertEqual([e.type for e in wf.drain_events()],
                         ['save_rejected'])
        # bad confirm + busy => confirm wins.
        wf.tick(input_snap(time=0.15, ts=0.15, battery=80))
        wf.set_save_confirm('bad')
        self.assertEqual(wf.save_permanent(), 'confirm')
        self.assertEqual([e.type for e in wf.drain_events()],
                         ['save_rejected'])
        # valid + busy => busy, silent, pending/timer preserved.
        wf.set_save_confirm('SAVE')
        wf._ft_pending = True
        self.assertEqual(wf.save_permanent(), 'busy')
        self.assertEqual(wf.drain_events(), [])
        self.assertTrue(wf.snapshot().ft_pending)
        self.assertEqual(wf.snapshot().save_confirm_text, 'SAVE')
        # clear pending/busy for next guards.
        wf._ft_pending = False
        manual.fail_spawn = False
        manual.run_next()
        wf.drain_completions()
        wf.drain_events()
        # closed => silent code (session still present to reach the guard).
        wf._closed = True
        self.assertEqual(wf.save_permanent(), 'closed')
        self.assertEqual(wf.drain_events(), [])
        wf._closed = False
        # auto_running / ft_writing guards on a separate ready workflow.
        wf2, host2, session2, sched2 = make_ready()
        wf2.tick(input_snap(time=0.0, ts=0.0, battery=80))
        wf2.set_save_confirm('SAVE')
        wf2._auto_running = True
        self.assertEqual(wf2.save_permanent(), 'auto')
        self.assertEqual(wf2.drain_events(), [])
        wf2._auto_running = False
        wf2._ft_writing = True
        self.assertEqual(wf2.save_permanent(), 'writing')
        self.assertEqual(wf2.drain_events(), [])
        self.assertIsNone(session2.save_entry)


    def test_save_spawn_failure_handles_pending_and_timer(self):
        manual = ManualScheduler()
        wf, host, session, sched = make_ready(scheduler=manual)
        wf.set_save_confirm('SAVE')
        wf.tick(input_snap(time=0.0, ts=0.0, battery=80))
        wf.nudge(0, 5)
        timer = sched.pending_timers()[0]
        manual.fail_spawn = True
        self.assertFalse(wf.save_permanent())
        snap = wf.snapshot()
        self.assertTrue(timer['cancelled'])
        self.assertFalse(snap.debounce_scheduled)
        self.assertFalse(snap.ft_pending)
        self.assertFalse(snap.busy)
        self.assertIsNone(snap.busy_kind)
        self.assertEqual(snap.save_confirm_text, 'SAVE')
        self.assertEqual(snap.model['values'], [1005] + [1000] * 11)
        self.assertEqual(snap.model['saved'], [1000] * 12)
        self.assertEqual(sched.pending_timers(), [])
        self.assertIsNone(session.save_entry)
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['operation_failed'])
        self.assertEqual(str(events[0].exc), 'thread start failed')

    def test_save_success_entry_event_and_state_convergence(self):
        session = FakeSession()
        wf, host, session, sched = make_ready(
            session=session, wall_clock=lambda: 1700000000.123)
        wf.set_save_confirm(' save ')
        wf.tick(input_snap(time=0.0, ts=0.0, battery=80))
        wf.record_before()
        wf.record_after()
        wf.nudge(0, 5)
        timer = sched.pending_timers()[0]
        self.assertTrue(wf.save_permanent())
        # timer canceled and pending cleared before spawn; sync worker done
        # is queued until drain_completions.
        self.assertTrue(timer['cancelled'])
        self.assertFalse(wf.snapshot().debounce_scheduled)
        self.assertFalse(wf.snapshot().ft_pending)
        self.assertTrue(wf.snapshot().busy)
        self.assertEqual(wf.snapshot().busy_kind, 'save')
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertFalse(snap.busy)
        self.assertEqual(session.save_expected, [1005] + [1000] * 11)
        entry = session.save_entry
        self.assertEqual(entry['id'], 'flash-1700000000123')
        self.assertEqual(entry['ts'], 1700000000.123)
        self.assertEqual(entry['type'], 'save')
        self.assertEqual(entry['values'], [1005] + [1000] * 11)
        self.assertTrue(entry['saved'])
        self.assertEqual(entry['note'], '')
        self.assertEqual(entry['before'], {'L': wf.snapshot().before['L'],
                                           'R': wf.snapshot().before['R']})
        self.assertEqual(entry['after']['L']['covered'], 0)
        self.assertEqual(snap.model['values'], [1005] + [1000] * 11)
        self.assertEqual(snap.model['saved'], [1005] + [1000] * 11)
        self.assertEqual(snap.sent, [1005] + [1000] * 11)
        self.assertFalse(snap.temp_active)
        self.assertEqual(snap.save_confirm_text, '')
        self.assertEqual(snap.info['nvs'], {'status': 'locked'})
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['saved'])
        ev = events[0]
        self.assertFalse(ev.pending_reboot)
        self.assertFalse(ev.is_edge)
        self.assertIsNone(ev.history_error)

        # Save success clears a previous ft_error.
        wf._ft_error = 'old'
        wf.set_save_confirm('SAVE')
        wf.tick(input_snap(time=0.2, ts=0.2, battery=80))
        wf.save_permanent()
        wf.drain_completions()
        wf.drain_events()
        self.assertEqual(wf.snapshot().ft_error, '')

    def test_save_edge_pending_reboot_note_and_history_error(self):
        session = FakeSession(info=default_info(is_edge=True,
                                                finetune=[4000] * 12))
        session.save_result = {
            'success': True, 'pending_reboot': True,
            'nvs': {'status': 'pending_reboot'}, 'history_error': 'disk',
        }
        wf, host, session, sched = make_ready(
            session=session, wall_clock=lambda: 1234.5)
        wf.set_save_confirm('SAVE')
        wf.tick(input_snap(time=0.0, ts=0.0, battery=90))
        self.assertTrue(wf.save_permanent())
        wf.drain_completions()
        entry = session.save_entry
        self.assertEqual(entry['note'], 'Edge 保存后需重启')
        self.assertEqual(entry['id'], 'flash-1234500')
        self.assertEqual(wf.snapshot().info['nvs'],
                         {'status': 'pending_reboot'})
        ev = wf.drain_events()[0]
        self.assertTrue(ev.pending_reboot)
        self.assertTrue(ev.is_edge)
        self.assertEqual(ev.history_error, 'disk')

    def test_save_failure_preserves_state_and_emits_operation_failed(self):
        session = FakeSession()
        session.fail_save = OSError('flash failed')
        wf, host, session, sched = make_ready(session=session)
        wf.set_save_confirm('SAVE')
        wf.tick(input_snap(time=0.0, ts=0.0, battery=80))
        wf.nudge(0, 5)
        timer = sched.pending_timers()[0]
        wf.save_permanent()
        self.assertTrue(timer['cancelled'])
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertFalse(snap.busy)
        self.assertEqual(snap.model['values'], [1005] + [1000] * 11)
        self.assertEqual(snap.model['saved'], [1000] * 12)
        self.assertEqual(snap.save_confirm_text, 'SAVE')
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['operation_failed'])
        self.assertEqual(str(events[0].exc), 'flash failed')

    def test_save_real_session_close_then_new_preflight_reads_new_values(self):
        proto = _load_protocol_helpers()
        emu = proto.FakeDualSense()
        factory = proto.SessionFactory(emu)
        try:
            session = factory.session()
            host = FakeHost(session=session)
            wf = CalibrationWorkflow(
                host, SyncScheduler(), wall_clock=lambda: 1700000000.5)
            self.assertTrue(wf.start_preflight())
            wf.drain_completions()
            wf.drain_events()
            wf.set_save_confirm('save')
            wf.tick(input_snap(time=0.0, ts=0.0, battery=85))
            wf.nudge(0, 7)
            values = list(wf.snapshot().model['values'])
            self.assertEqual(values[0], emu.finetune[0] + 7)
            self.assertTrue(wf.save_permanent())
            wf.drain_completions()
            events = wf.drain_events()
            self.assertEqual([e.type for e in events], ['saved'])
            self.assertEqual(session.saved_baseline, values)
            key = calibrate.history_key(emu.serial)
            self.assertEqual(factory.history.get_saved_values(key), values)
            wf.close()
            # New session/preflight after close reads the saved baseline from
            # history and the device.
            emu.finetune = list(values)
            emu.saved_finetune = list(values)
            session2 = factory.session()
            host2 = FakeHost(session=session2)
            wf2 = CalibrationWorkflow(host2, SyncScheduler())
            self.assertTrue(wf2.start_preflight())
            wf2.drain_completions()
            self.assertEqual(wf2.snapshot().model['saved'], values)
        finally:
            factory.close()

    def test_save_real_session_history_write_failure_memory_first(self):
        proto = _load_protocol_helpers()
        emu = proto.FakeDualSense()
        factory = proto.SessionFactory(emu)
        try:
            # Make disk persistence fail inside history while still updating
            # memory; save must succeed and report history_error.
            session = factory.session()
            host = FakeHost(session=session)
            wf = CalibrationWorkflow(host, SyncScheduler())
            self.assertTrue(wf.start_preflight())
            wf.drain_completions()
            wf.drain_events()
            wf.set_save_confirm('SAVE')
            wf.tick(input_snap(time=0.0, ts=0.0, battery=85))
            import unittest.mock as mock_mod
            with mock_mod.patch.object(
                    factory.history, '_save_locked',
                    side_effect=OSError('disk full')):
                wf.nudge(0, 4)
                sched = wf.scheduler
                expected = list(wf.snapshot().model['values'])
                sched.fire_next()
                wf.drain_completions()
                wf.drain_events()
                self.assertTrue(wf.save_permanent())
                wf.drain_completions()
            events = wf.drain_events()
            self.assertEqual([e.type for e in events], ['saved'])
            self.assertEqual(events[0].history_error, 'disk full')
            key = calibrate.history_key(emu.serial)
            # Memory saved_values updated despite failed disk write.
            self.assertEqual(factory.history.get_saved_values(key), expected)
            self.assertEqual(session.saved_baseline, expected)
        finally:
            factory.close()


class TickAndWizardTests(unittest.TestCase):
    def test_tick_snapshot_no_host_or_history_calls_and_single_read(self):
        hist = FakeHistory()
        session = FakeSession(history=hist)
        host = FakeHost(session=session)
        trace = []
        sched = SyncScheduler()
        wf, host, session, sched = make_ready(
            session=session, host=host, scheduler=sched, trace=trace)
        session.calls.clear()
        host.avail_calls = 0
        host.read_calls = 0
        hist.get_calls.clear()
        # Provided snapshot: workflow must not read host.
        snap_in = input_snap(time=0.0, ts=0.0, lx=0.6, ly=0.0,
                             battery=77)
        self.assertTrue(wf.tick(snap_in))
        self.assertEqual(host.read_calls, 0)
        self.assertEqual(host.avail_calls, 0)
        self.assertEqual(hist.get_calls, [])
        snap = wf.snapshot()
        self.assertTrue(snap.input_ok)
        self.assertEqual(snap.battery_pct, 77)
        self.assertTrue(snap.battery_ok)
        self.assertEqual(snap.metrics['L']['covered'], 1)
        # Drain/snapshot/history_view never touch host/history.
        host.read_calls = 0
        host.avail_calls = 0
        hist.get_calls.clear()
        wf.drain_completions()
        wf.drain_events()
        wf.snapshot()
        wf.history_view()
        self.assertEqual(host.read_calls, 0)
        self.assertEqual(host.avail_calls, 0)
        self.assertEqual(hist.get_calls, [])
        # tick(None) falls back to exactly one host read.
        host.inputs = [input_snap(time=0.05, ts=0.05)]
        self.assertTrue(wf.tick())
        self.assertEqual(host.read_calls, 1)
        self.assertEqual(host.avail_calls, 0)
        self.assertEqual(hist.get_calls, [])

    def test_tick_time_zero_is_valid_and_freshness(self):
        wf, host, session, sched = make_ready(clock=lambda: 999.0)
        # time=0.0 must be used as-is (not replaced by clock 999).
        wf.tick(input_snap(time=0.0, ts=0.0, lx=0.0, ly=0.0))
        self.assertTrue(wf.snapshot().input_ok)
        # Stale timestamp (> 1s) invalidates input freshness.
        wf.tick(input_snap(time=0.0, ts=-2.0))
        self.assertFalse(wf.snapshot().input_ok)
        # ts=0 now=0.5 is fresh.
        wf.tick(input_snap(time=0.5, ts=0.0))
        self.assertTrue(wf.snapshot().input_ok)
        # Missing time falls back to clock once (999.0) and uses it for dpad.
        wf.tick({'input': {'sticks_norm': {'lx': 0.05, 'ly': 0.0,
                                           'rx': 0.0, 'ry': 0.0},
                           'ts': 998.5, 'dpad': 8, 'l2': 0, 'r2': 0},
                 'device': {'connected': True}, 'time': None})
        self.assertTrue(wf.snapshot().input_ok)

    def test_metrics_for_includes_legacy_shape_key_in_before_after(self):
        wf, host, session, sched = make_ready()
        est = wf._drift['L']
        reach = wf._reach['L']
        t = 0.0
        for _ in range(40):
            t += 0.05
            est.push(t, 0.03, 0.04)
        for angle in range(0, 360, 10):
            rad = math.radians(angle)
            for _ in range(3):
                reach.push(math.cos(rad) * 0.97, math.sin(rad) * 0.97)
        wf.record_before()
        wf.record_after()
        before = wf.snapshot().before
        after = wf.snapshot().after
        raw_left = calibrate.measure_sticks(est, reach)
        raw_right = calibrate.measure_sticks(
            wf._drift['R'], wf._reach['R'])
        self.assertEqual(before['L'], raw_left)
        self.assertEqual(before['R'], raw_right)
        self.assertEqual(after['L'], raw_left)
        self.assertTrue(before['L']['ready'])
        self.assertEqual(before['L']['shape'], 'circle')
        self.assertIn('shape', before['R'])
        self.assertIsNone(before['R']['shape'])
        self.assertEqual(set(before['L']),
                         {'drift', 'min', 'covered', 'ready', 'short',
                          'shape'})
        # A measure_sticks result without shape keeps the old minimal keys.
        import unittest.mock as mock_mod
        with mock_mod.patch.object(
                calibrate, 'measure_sticks',
                return_value={'drift': None, 'min': None, 'covered': 0,
                              'ready': False, 'short': 0}):
            legacy = wf._metrics_for('L')
        self.assertNotIn('shape', legacy)
        self.assertEqual(set(legacy),
                         {'drift', 'min', 'covered', 'ready', 'short'})

    def test_trackers_still_and_disconnect_transition(self):
        wf, host, session, sched = make_ready()
        # 0.05s ticks from 0.0 through 0.4s near center.
        t = 0.0
        for _ in range(13):
            wf.tick(input_snap(time=t, ts=t, lx=0.01, ly=-0.01))
            t += 0.05
        snap = wf.snapshot()
        self.assertTrue(snap.both_still)
        self.assertTrue(snap.input_ok)
        self.assertIsNotNone(snap.metrics['L']['drift'])
        # Disconnect transition emits one notice and resets trackers.
        wf.tick(input_snap(time=1.0, ts=1.0, connected=False))
        snap = wf.snapshot()
        self.assertFalse(snap.connected)
        self.assertFalse(snap.input_ok)
        self.assertFalse(snap.both_still)
        self.assertFalse(snap.both_ready)
        events = wf.drain_events()
        self.assertEqual([(e.type, e.code) for e in events],
                         [('notice', 'disconnected')])
        # Repeated disconnected tick is silent and keeps state.
        wf.tick(input_snap(time=1.1, ts=1.1, connected=False))
        self.assertEqual(wf.drain_events(), [])
        # Reconnect resumes input without an event.
        wf.tick(input_snap(time=1.2, ts=1.2, lx=0.0, ly=0.0))
        self.assertTrue(wf.snapshot().connected)
        self.assertTrue(wf.snapshot().input_ok)
        self.assertEqual(wf.drain_events(), [])

    def test_dpad_center_and_circularity_edits_and_debounce(self):
        wf, host, session, sched = make_ready()
        wf.set_edit_context('center', 5, True)
        wf.tick(input_snap(time=0.0, ts=0.0, dpad=2))  # right
        snap = wf.snapshot()
        self.assertEqual(snap.model['values'][8], 1005)
        self.assertTrue(snap.model['dirty'])
        self.assertTrue(snap.debounce_scheduled)
        self.assertEqual(len(sched.pending_timers()), 1)
        # Circularity with stick held at edge; same direction nudges edge.
        wf2, host2, session2, sched2 = make_ready()
        wf2.set_edit_context('circularity', 5, True)
        wf2.tick(input_snap(time=0.0, ts=0.0, lx=0.9, ly=0.1, dpad=2))
        snap2 = wf2.snapshot()
        self.assertEqual(snap2.model['values'][4], 1005)
        self.assertEqual(snap2.active_stick, 'left')

    def test_quick_center_not_still_and_force_and_four_overlap(self):
        wf, host, session, sched = make_ready()
        # Not still => notice no device work.
        self.assertFalse(wf.quick_center(False))
        events = wf.drain_events()
        self.assertEqual([(e.type, e.code) for e in events],
                         [('notice', 'center_not_still')])
        self.assertEqual(session.calls[-1][0], 'preflight')
        # Force works.
        self.assertTrue(wf.quick_center(True))
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertTrue(snap.temp_active)
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['calibrated'])
        self.assertEqual(events[0].kind, 'center')
        self.assertIsNone(events[0].lacking)
        # Build still state so quick can start; four active overlap is not
        # rejected by quick_center method (only buttons disable it).
        for i in range(10):
            t = i * 0.05
            wf.tick(input_snap(time=t, ts=t, lx=0.0, ly=0.0))
        self.assertTrue(wf.snapshot().both_still)
        self.assertTrue(wf.four_begin())
        wf.drain_completions()
        self.assertTrue(wf.snapshot().four_active)
        self.assertTrue(wf.quick_center(False))
        wf.drain_completions()
        self.assertEqual(wf.snapshot().busy, False)

    def test_four_step_flow_and_cancel(self):
        wf, host, session, sched = make_ready()
        # Establish still.
        t = 0.0
        for _ in range(10):
            wf.tick(input_snap(time=t, ts=t, lx=0.0, ly=0.0))
            t += 0.05
        self.assertTrue(wf.snapshot().both_still)
        self.assertTrue(wf.four_begin())
        wf.drain_completions()
        self.assertEqual(wf.snapshot().four_active, True)
        self.assertEqual(wf.snapshot().four_idx, 0)
        self.assertEqual(session.calls[-2:], [('ensure_locked',),
                                              ('center_begin',)])
        # Sample advances through four steps and completes with sleeps.
        session.calls.clear()
        session.sleeps.clear()
        for idx in range(3):
            self.assertTrue(wf.four_sample())
            wf.drain_completions()
            self.assertEqual(wf.snapshot().four_idx, idx + 1)
        self.assertEqual([c[0] for c in session.calls].count('center_sample'), 3)
        wf.drain_events()
        self.assertTrue(wf.four_sample())
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertFalse(snap.four_active)
        self.assertTrue(snap.temp_active)
        self.assertEqual(session.sleeps[-2:], [0.2, 0.5])
        self.assertEqual(session.calls[-1][0], 'center_end')
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['calibrated'])
        self.assertEqual(events[0].kind, 'four')

        # Not-still sample notice; cancel pending notice then completion.
        wf2, host2, session2, sched2 = make_ready()
        self.assertTrue(wf2.four_begin())
        wf2.drain_completions()
        wf2.drain_events()
        self.assertFalse(wf2.four_sample())
        events = wf2.drain_events()
        self.assertEqual([(e.type, e.code) for e in events],
                         [('notice', 'four_not_still')])
        self.assertTrue(wf2.four_cancel())
        events = wf2.drain_events()
        self.assertEqual([(e.type, getattr(e, 'code', None)) for e in events],
                         [('notice', 'four_cancel_pending')])
        self.assertFalse(wf2.snapshot().four_active)
        wf2.drain_completions()
        snap2 = wf2.snapshot()
        self.assertFalse(snap2.four_active)
        self.assertFalse(snap2.temp_active)
        events = wf2.drain_events()
        self.assertEqual([e.type for e in events], ['four_cancelled'])
        self.assertIn(('cancel_in_progress',), session2.calls)

    def test_four_cancel_without_session_still_clears_and_notices(self):
        wf, host, session, sched = make_ready()
        wf.four_begin()
        wf.drain_completions()
        wf.drain_events()
        wf._session = None
        self.assertFalse(wf.four_cancel())
        self.assertFalse(wf.snapshot().four_active)
        events = wf.drain_events()
        self.assertEqual([(e.type, e.code) for e in events],
                         [('notice', 'four_cancel_pending')])

    def test_range_start_tick_elapsed_finish_and_labels(self):
        wf, host, session, sched = make_ready(clock=lambda: 100.0)
        wf.tick(input_snap(time=0.0, ts=0.0))
        self.assertTrue(wf.range_start())
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertTrue(snap.range_active)
        self.assertFalse(snap.range_can_finish)
        self.assertEqual(snap.range_raw['elapsed'], 0.0)
        # range_start does not reject four overlap (method layer).
        # Feed input for range tracking; not enough time/circles.
        wf.tick(input_snap(time=1.0, ts=1.0, lx=0.9, ly=0.0))
        snap = wf.snapshot()
        self.assertAlmostEqual(snap.range_raw['elapsed'], 1.0)
        self.assertFalse(snap.range_can_finish)
        self.assertFalse(wf.range_finish())  # silent precondition failure
        self.assertEqual(wf.drain_events(), [])
        # 15 s elapsed allows finish even with no circles (lacking true).
        wf.tick(input_snap(time=15.0, ts=15.0, lx=0.9, ly=0.0))
        self.assertTrue(wf.snapshot().range_can_finish)
        self.assertEqual(wf.snapshot().range_raw['lacking'], ['L', 'R'])
        self.assertTrue(wf.range_finish())
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertFalse(snap.range_active)
        self.assertTrue(snap.temp_active)
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['calibrated'])
        self.assertEqual(events[0].kind, 'range')
        self.assertTrue(events[0].lacking)
        self.assertIn(('finish_range',), session.calls)

    def test_range_start_added_with_four_active_and_undo_does_not_clear_labels(self):
        wf, host, session, sched = make_ready()
        self.assertTrue(wf.four_begin())
        wf.drain_completions()
        self.assertTrue(wf.range_start())
        wf.drain_completions()
        self.assertTrue(wf.snapshot().range_active)
        self.assertTrue(wf.snapshot().four_active)
        wf.drain_events()
        wf.undo_temporary()
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertFalse(snap.range_active)
        self.assertFalse(snap.four_active)
        self.assertFalse(snap.temp_active)
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['undone'])


    def test_undo_real_session_protocol_trace_single_range_end(self):
        proto = _load_protocol_helpers()
        emu = proto.FakeDualSense()
        factory = proto.SessionFactory(emu)
        try:
            session = factory.session()
            host = FakeHost(session=session)
            wf = CalibrationWorkflow(host, SyncScheduler())
            self.assertTrue(wf.start_preflight())
            wf.drain_completions()
            wf.drain_events()
            self.assertTrue(wf.range_start())
            wf.drain_completions()
            wf.drain_events()
            self.assertTrue(wf.snapshot().range_active)
            emu.calls.clear()
            emu.sleeps.clear()
            self.assertTrue(wf.undo_temporary())
            wf.drain_completions()
            snap = wf.snapshot()
            self.assertFalse(snap.range_active)
            self.assertFalse(snap.temp_active)
            self.assertEqual(snap.model['values'], emu.finetune)
            events = wf.drain_events()
            self.assertEqual([e.type for e in events], ['undone'])
            calib = [c[2] for c in emu.calls
                     if c[0] == 'set' and c[1] == 0x82]
            self.assertEqual(calib.count('020102'), 1)
            self.assertEqual(calib, ['020102'])
            test_sets = [c[2] for c in emu.calls
                         if c[0] == 'set' and c[1] == 0x80]
            self.assertIn('0101', test_sets)
            self.assertIn('0c02', test_sets)
            self.assertEqual(emu.sleeps.count(1.5), 1)
        finally:
            factory.close()


class HistoryTests(unittest.TestCase):
    def _hist_entry(self):
        return {
            'original': {'ts': 1.0, 'values': [1000] * 12, 'note': ''},
            'entries': [
                {'id': 'ft1', 'ts': 2.0, 'type': 'finetune',
                 'values': [1100] * 12, 'saved': False},
                {'id': 'save1', 'ts': 3.0, 'type': 'save',
                 'values': [2000] * 12, 'saved': True},
                {'id': 'rec1', 'ts': 4.0, 'type': 'record',
                 'values': [1500] * 12, 'saved': False},
            ],
            'saved_values': [2000] * 12,
        }

    def test_history_view_states_filtering_and_deep_copy(self):
        hist = FakeHistory({'A12305TEST000001': self._hist_entry()})
        session = FakeSession(history=hist)
        wf, host, session, sched = make_ready(session=session)
        host.avail_calls = host.read_calls = 0
        hist.get_calls.clear()
        view = wf.refresh_history()
        self.assertTrue(view['available'])
        self.assertEqual(view['key'], 'A12305TEST000001')
        self.assertEqual(len(hist.get_calls), 1)
        self.assertEqual([e['id'] for e in view['entries']],
                         ['rec1', 'save1'])
        self.assertEqual(view['entry']['original']['values'],
                         [1000] * 12)
        self.assertEqual(wf.snapshot().history_state, 'ready')
        # Mutating returned view/cache copies does not affect workflow cache.
        view['entries'].clear()
        view['entry']['original']['values'][0] = 9
        cached = wf.history_view()
        self.assertEqual(len(cached['entries']), 2)
        self.assertEqual(cached['entry']['original']['values'][0], 1000)
        cached['entries'].clear()
        self.assertEqual(len(wf.history_view()['entries']), 2)
        # tick/snapshot/drain never call history.
        hist.get_calls.clear()
        wf.tick(input_snap(time=0.0, ts=0.0))
        wf.snapshot()
        wf.drain_completions()
        wf.drain_events()
        self.assertEqual(hist.get_calls, [])

        # unavailable / no_serial / empty states.
        s2 = FakeSession(history=None)
        wf2, h2, s2, sc2 = make_ready(session=s2)
        v2 = wf2.refresh_history()
        self.assertFalse(v2['available'])
        self.assertEqual(wf2.snapshot().history_state, 'unavailable')
        s3 = FakeSession(info=default_info(serial=''), history=hist)
        wf3, h3, s3, sc3 = make_ready(session=s3)
        v3 = wf3.refresh_history()
        self.assertTrue(v3['available'])
        self.assertEqual(v3['key'], '')
        self.assertEqual(wf3.snapshot().history_state, 'no_serial')
        s4 = FakeSession(history=FakeHistory({}))
        wf4, h4, s4, sc4 = make_ready(session=s4)
        v4 = wf4.refresh_history()
        self.assertFalse(v4['entry'])
        self.assertEqual(wf4.snapshot().history_state, 'empty')

    def test_restore_history_invalid_success_failure(self):
        hist = FakeHistory({'A12305TEST000001': self._hist_entry()})
        session = FakeSession(history=hist)
        wf, host, session, sched = make_ready(session=session)
        wf.drain_events()
        # Invalid values -> notice, no device write.
        self.assertFalse(wf.restore_history([1] * 11))
        events = wf.drain_events()
        self.assertEqual([(e.type, e.code) for e in events],
                         [('notice', 'invalid_record')])
        self.assertEqual(session.writes, [])
        # Success writes values, updates model/sent, emits history_restored.
        vals = [2222] * 12
        self.assertTrue(wf.restore_history(vals))
        wf.drain_completions()
        snap = wf.snapshot()
        self.assertEqual(session.writes, [vals])
        self.assertEqual(snap.model['values'], vals)
        self.assertEqual(snap.sent, vals)
        self.assertTrue(snap.model['can_undo'])
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['history_restored'])
        flags = P.apply_event(P.initial_state(), events[0])
        self.assertEqual(flags, {'availability', 'history'})
        # Failure -> operation_failed.
        session.fail_write = RuntimeError('write denied')
        self.assertTrue(wf.restore_history([2000] * 12))
        wf.drain_completions()
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['operation_failed'])
        self.assertEqual(str(events[0].exc), 'write denied')

    def test_clear_history_success_failure_and_silent(self):
        hist = FakeHistory({'A12305TEST000001': self._hist_entry()})
        session = FakeSession(history=hist)
        wf, host, session, sched = make_ready(session=session)
        wf.drain_events()
        self.assertTrue(wf.clear_history())
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['history_cleared'])
        self.assertEqual(hist.clear_calls, ['A12305TEST000001'])
        view = wf.refresh_history()
        self.assertEqual([r['id'] for r in view['entries']], [])
        self.assertIsNotNone(view['entry']['original'])
        # Failure only emits history_clear_failed (no refresh flag).
        hist.fail_clear = OSError('readonly')
        self.assertFalse(wf.clear_history())
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['history_clear_failed'])
        self.assertEqual(events[0].message, 'readonly')
        self.assertEqual(P.apply_event(P.initial_state(), events[0]), set())
        # Missing session/history/serial are silent.
        session.history = None
        self.assertFalse(wf.clear_history())
        self.assertEqual(wf.drain_events(), [])
        wf2, host2, session2, sched2 = make_ready(
            session=FakeSession(info=default_info(serial=''),
                                history=FakeHistory()))
        self.assertFalse(wf2.clear_history())
        self.assertEqual(wf2.drain_events(), [])


class CompletionAndCloseTests(unittest.TestCase):
    def test_wake_failure_falls_back_to_tick_drain_no_stuck_busy(self):
        manual = ManualScheduler()
        session = FakeSession()
        host = FakeHost(session=session)
        wf = CalibrationWorkflow(host, manual)
        manual.wake_exception = RuntimeError('wake failed')
        self.assertTrue(wf.start_preflight())
        self.assertTrue(wf.snapshot().busy)
        manual.run_all()
        # Completion is queued even though wake raised.
        self.assertTrue(wf.snapshot().busy)
        self.assertTrue(wf.tick(input_snap(time=0.0, ts=0.0)))
        snap = wf.snapshot()
        self.assertFalse(snap.busy)
        self.assertEqual(snap.phase, 'ready')
        # Same for a normal operation.
        wf.drain_events()
        wf.quick_center(True)
        self.assertTrue(wf.snapshot().busy)
        manual.run_all()
        wf.tick(input_snap(time=0.1, ts=0.1))
        self.assertFalse(wf.snapshot().busy)
        self.assertEqual([e.type for e in wf.drain_events()],
                         ['calibrated'])

    def test_scheduler_spawn_exception_operation_failed(self):
        wf, host, session, sched = make_ready()
        sched.spawn_exception = RuntimeError('thread boom')
        self.assertFalse(wf.quick_center(True))
        snap = wf.snapshot()
        self.assertFalse(snap.busy)
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['operation_failed'])
        self.assertEqual(str(events[0].exc), 'thread boom')

    def test_has_unsaved_and_close_releases_and_cancels(self):
        wf, host, session, sched = make_ready()
        self.assertFalse(wf.snapshot().has_unsaved)
        # Dirty model counts.
        wf.nudge(0, 5)
        self.assertTrue(wf.snapshot().has_unsaved)
        wf.finetune_op('undo')
        self.assertFalse(wf.snapshot().has_unsaved)
        # temp_active from quick center counts.
        wf.quick_center(True)
        wf.drain_completions()
        wf.drain_events()
        self.assertTrue(wf.snapshot().has_unsaved)
        wf.undo_temporary()
        wf.drain_completions()
        wf.drain_events()
        self.assertFalse(wf.snapshot().has_unsaved)
        # range_active and four_active count.
        wf.range_start()
        wf.drain_completions()
        self.assertTrue(wf.snapshot().has_unsaved)
        wf.undo_temporary()
        wf.drain_completions()
        wf.drain_events()
        wf.four_begin()
        wf.drain_completions()
        self.assertTrue(wf.snapshot().has_unsaved)
        # Close cancels timer, releases session, marks closed, emits closed.
        wf.nudge(0, 5)
        self.assertTrue(wf.snapshot().debounce_scheduled)
        self.assertTrue(wf.close())
        snap = wf.snapshot()
        self.assertTrue(snap.closed)
        self.assertEqual(snap.phase, 'closed')
        self.assertFalse(snap.debounce_scheduled)
        self.assertFalse(snap.busy)
        self.assertFalse(snap.auto_running)
        self.assertEqual(host.released, [session])
        events = wf.drain_events()
        self.assertEqual([e.type for e in events], ['closed'])
        self.assertEqual(P.apply_event(P.initial_state(), events[0]),
                         {'availability'})
        # Second close is idempotent and releases no extra session.
        self.assertTrue(wf.close())
        self.assertEqual(host.released, [session])


def _load_protocol_helpers():
    import importlib.util
    path = Path(__file__).resolve().with_name('test_calibration_protocol.py')
    name = '_ds5_test_calibration_protocol_helpers'
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


if __name__ == '__main__':
    unittest.main()
