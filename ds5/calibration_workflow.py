"""GTK-free calibration workflow state machine.

This module owns the interactive calibration flow formerly embedded in
``ui/calibration_window.py``: preflight, center/four-step/range wizards,
fine-tune editing with 90 ms debounced writes, automatic outer-boundary
search, undo/save/history commands and the 50 ms input tracking tick.

Only the Python standard library and :mod:`ds5.calibrate` are imported here.
Host access (engine sessions/input/availability) and worker scheduling are
injected through :class:`CalibrationHost` / :class:`CalibrationScheduler`, so
the whole workflow is testable without GTK or an Engine.
"""
from __future__ import annotations

import copy
import math
import queue
import time
from dataclasses import dataclass, field

from . import calibrate
from .calibrate import (
    CENTER_END_DELAY, CENTER_END_SETTLE,
    CIRCULARITY_INNER, CIRCULARITY_OUTER, MIN_SAVE_BATTERY,
    RANGE_TICK_SECONDS,
)

TICK_SECONDS = 0.05
DEBOUNCE_SECONDS = 0.09
AUTO_SLEEP_SECONDS = 0.06
AUTO_MAX_ITERATIONS = 21
FOUR_STEP_LAST = 3

DPAD_HATS = {
    0: ('up',), 1: ('up', 'right'), 2: ('right',),
    3: ('down', 'right'), 4: ('down',), 5: ('down', 'left'),
    6: ('left',), 7: ('up', 'left'),
}

LATCH_DURATION = 0.4
LATCH_REPEAT = 0.15
STICK_ACTIVE_RADIUS = 0.35
FRESHNESS_SECONDS = 1.0
AUTO_TRIGGER_THRESHOLD = 128
SAVE_CONFIRM_TOKEN = 'SAVE'

# Notice codes used by the workflow event queue (presenter maps to copy).
NOTICE_CENTER_NOT_STILL = 'center_not_still'
NOTICE_FOUR_NOT_STILL = 'four_not_still'
NOTICE_FOUR_CANCEL_PENDING = 'four_cancel_pending'
NOTICE_INVALID_RECORD = 'invalid_record'
NOTICE_DISCONNECTED = 'disconnected'

# Events that require the UI to refresh cached host projections.
AVAILABILITY_REFRESH_EVENTS = frozenset({
    'preflight_ok', 'preflight_failed', 'undone', 'saved',
    'history_restored', 'history_cleared', 'closed',
})
HISTORY_REFRESH_EVENTS = frozenset({
    'preflight_ok', 'undone', 'saved', 'history_restored',
    'history_cleared',
})


class CalibrationScheduler:
    """Worker scheduling/wakeup contract injected into the workflow.

    ``spawn(task, on_complete)`` runs *task* on a worker and calls
    ``on_complete(ok, result_or_exc)`` from that worker.  ``wake()`` asks the
    owner loop to drain completions.  ``schedule(delay, callback)`` arms a
    one-shot timer and returns a handle or None (workflow falls back to an
    immediate synchronous callback).  ``cancel(handle)`` is always safe.
    """

    def spawn(self, task, on_complete):
        raise NotImplementedError

    def wake(self):
        return False

    def schedule(self, delay_seconds, callback):
        return None

    def cancel(self, handle):
        pass


class CalibrationHost:
    """Engine-facing adapter contract injected into the workflow."""

    def open_session(self):
        raise NotImplementedError

    def release_session(self, session):
        pass

    def read_input(self):
        raise NotImplementedError

    def availability(self):
        raise NotImplementedError


@dataclass(frozen=True)
class WorkflowEvent:
    """Pure-data event queued for the presenter/UI owner."""

    type: str
    payload: dict = field(default_factory=dict)

    @property
    def name(self):
        return self.type

    @property
    def event_type(self):
        return self.type

    @property
    def data(self):
        return self.payload

    @property
    def kind(self):
        payload = object.__getattribute__(self, 'payload')
        if isinstance(payload, dict) and 'kind' in payload:
            return payload['kind']
        return object.__getattribute__(self, 'type')

    def __getitem__(self, key):
        return self.payload[key]

    def __getattr__(self, name):
        payload = object.__getattribute__(self, 'payload')
        if isinstance(payload, dict):
            if name in payload:
                return payload[name]
            if name == 'code' and 'reason' in payload:
                return payload['reason']
            if name == 'reason' and 'code' in payload:
                return payload['code']
        raise AttributeError(name)


@dataclass(frozen=True)
class WorkflowSnapshot:
    """Frozen, deep-copied view of the workflow state (no locks/IO/copy)."""

    phase: str
    closed: bool
    preflight_error: str | None
    availability: dict
    info: dict | None
    busy: bool
    busy_kind: str | None
    model: dict | None
    sent: list
    temp_active: bool
    ft_error: str
    ft_writing: bool
    ft_pending: bool
    debounce_scheduled: bool
    connected: bool
    input_ok: bool
    both_still: bool
    both_ready: bool
    active_stick: str
    metrics: dict
    battery_pct: object
    battery_ok: bool
    auto_running: bool
    auto_latched: bool
    four_active: bool
    four_idx: int
    range_active: bool
    range_can_finish: bool
    range_raw: dict | None
    before: dict | None
    after: dict | None
    mode: str
    step: int
    page_active: bool
    history_state: str
    save_confirm_text: str
    has_unsaved: bool

    @property
    def latched(self):
        return self.auto_latched


class CalibrationWorkflow:
    """Deep module owning calibration state, commands and worker results."""

    def __init__(self, host, scheduler, *, clock=None, wall_clock=None):
        self.host = host
        self.scheduler = scheduler
        self._clock = clock if clock is not None else time.monotonic
        self._wall_clock = wall_clock if wall_clock is not None else time.time
        self._completions = queue.Queue()
        self._events = []

        self._phase = 'idle'
        self._closed = False
        self._preflight_error = None
        self._availability = {
            'available': False,
            'reason': None,
            'message': '',
            'session_active': False,
        }
        self._generation = 0
        self._auto_token = 0
        self._session = None
        self._info = None
        self._model = None
        self._sent = []
        self._temp_active = False
        self._ft_error = ''
        self._ft_writing = False
        self._ft_pending = False
        self._ft_timer = None
        self._busy = False
        self._busy_kind = None

        self._connected = True
        self._last_snap = None
        self._last_now = None
        self._drift = {'L': calibrate.DriftEstimator(),
                       'R': calibrate.DriftEstimator()}
        self._reach = {'L': calibrate.ReachTracker(),
                       'R': calibrate.ReachTracker()}
        self._still = {'L': calibrate.CenterStillMonitor(),
                       'R': calibrate.CenterStillMonitor()}
        self._before = None
        self._after = None
        self._active_stick = 'left'
        self._dpad_prev = {}
        self._dpad_hold = None
        self._dpad_repeat = 0.0
        self._battery_pct = None

        self._auto_running = False
        self._auto_latched = False

        self._four = None
        self._range_tracker = None
        self._range_started_at = 0.0
        self._last_range_tick = 0.0
        self._range_elapsed = 0.0

        self._mode = 'center'
        self._step = 5
        self._page_active = False
        self._history_state = 'uninitialized'
        self._history_view_cache = {
            'available': False,
            'key': '',
            'entry': None,
            'entries': [],
        }
        self._save_confirm_text = ''
        self._save_ids = set()

    # ------------------------------------------------------------------
    # Small helpers
    @property
    def session(self):
        return self._session

    @property
    def info(self):
        return copy.deepcopy(self._info) if isinstance(self._info, dict) else self._info

    def _emit(self, etype, **payload):
        self._events.append(WorkflowEvent(etype, payload))

    def _release_host_session(self, session):
        if session is None:
            return
        try:
            self.host.release_session(session)
        except Exception:
            pass

    @staticmethod
    def _saved_baseline_of(session):
        if session is None:
            return None
        try:
            value = session.saved_baseline
        except Exception:
            try:
                value = getattr(session, '_saved_ft_baseline', None)
            except Exception:
                return None
        if value is None:
            return None
        try:
            return list(value)
        except Exception:
            return None

    @staticmethod
    def _session_sleep(session, seconds):
        fn = getattr(session, 'sleep', None)
        if callable(fn):
            fn(seconds)
            return
        fn = getattr(session, '_sleep', None)
        if callable(fn):
            fn(seconds)
            return
        try:
            time.sleep(seconds)
        except Exception:
            pass

    def _clock_now(self):
        if self._last_now is not None:
            return self._last_now
        try:
            return self._clock()
        except Exception:
            return 0.0

    def _battery_ok_value(self):
        pct = self._battery_pct
        if pct is None:
            return False
        try:
            return pct >= MIN_SAVE_BATTERY
        except Exception:
            return False

    def _reset_trackers(self):
        for side in ('L', 'R'):
            self._drift[side].reset()
            self._reach[side].reset()
            self._still[side].reset()

    def _metrics_for(self, side):
        raw = calibrate.measure_sticks(self._drift[side], self._reach[side])
        data = {
            'drift': raw.get('drift'),
            'min': raw.get('min'),
            'covered': raw.get('covered', 0),
            'ready': bool(raw.get('ready', False)),
            'short': raw.get('short', 0),
        }
        if 'shape' in raw:
            data['shape'] = raw.get('shape')
        return data

    def _all_metrics(self):
        return {'L': self._metrics_for('L'), 'R': self._metrics_for('R')}

    def _input_ok(self, snap=None, now=None):
        if not self._connected:
            return False
        if snap is None:
            snap = self._last_snap
        if not snap or not snap.get('input'):
            return False
        inp = snap.get('input') or {}
        ts = inp.get('ts')
        if now is None:
            now = self._last_now
            if now is None:
                now = snap.get('time')
        if (isinstance(ts, (int, float))
                and isinstance(now, (int, float))
                and now - ts > FRESHNESS_SECONDS):
            return False
        return True

    def _both_still_now(self, input_ok=None):
        if input_ok is None:
            input_ok = self._input_ok(now=self._last_now)
        if not input_ok:
            return False
        return bool(self._still['L'].still and self._still['R'].still)

    def _both_ready_now(self, metrics=None, input_ok=None):
        if input_ok is None:
            input_ok = self._input_ok(now=self._last_now)
        if not input_ok:
            return False
        if metrics is None:
            metrics = self._all_metrics()
        return bool(metrics['L']['ready'] and metrics['R']['ready'])

    def _range_can_finish_now(self):
        tracker = self._range_tracker
        if tracker is None:
            return False
        try:
            return bool(tracker.can_finish(self._range_elapsed))
        except Exception:
            return False

    def _range_raw(self):
        tracker = self._range_tracker
        if tracker is None:
            return None
        return {
            'circles': {s: int(tracker.circles.get(s, 0)) for s in ('L', 'R')},
            'cover': {s: float(tracker.cover.get(s, 0.0)) for s in ('L', 'R')},
            'lacking': list(tracker.lacking()),
            'elapsed': float(self._range_elapsed),
        }

    def _model_summary(self):
        model = self._model
        if model is None:
            return None
        return {
            'values': list(model.values),
            'saved': list(model.saved),
            'start': list(model.start),
            'max_value': int(model.max_value),
            'can_undo': bool(model.can_undo()),
            'can_redo': bool(model.can_redo()),
            'dirty': bool(model.is_dirty()),
        }

    def _has_unsaved(self):
        dirty = self._model is not None and self._model.is_dirty()
        return bool(
            self._temp_active or dirty or self._range_tracker is not None
            or self._four is not None or self._auto_running
        )

    def _cancel_ft_timer(self):
        handle = self._ft_timer
        self._ft_timer = None
        if handle is not None:
            try:
                self.scheduler.cancel(handle)
            except Exception:
                pass

    def _dispatch_scheduler(self, kind, task, ctx):
        """Spawn *task*; completion enqueues + wakes. Returns (ok, exc)."""
        def on_complete(ok, result):
            try:
                self._completions.put((kind, ctx, ok, result))
            finally:
                try:
                    self.scheduler.wake()
                except Exception:
                    pass

        try:
            started = self.scheduler.spawn(task, on_complete)
        except Exception as exc:
            return False, exc
        if not started:
            return False, RuntimeError('thread start failed')
        return True, None

    # ------------------------------------------------------------------
    # Host availability / history projections
    def refresh_availability(self):
        raw = None
        try:
            raw = self.host.availability()
        except Exception:
            raw = None
        out = {
            'available': False,
            'reason': None,
            'message': '',
            'session_active': False,
        }
        if isinstance(raw, dict):
            for key in out:
                if key in raw:
                    out[key] = copy.deepcopy(raw[key])
        self._availability = out
        return copy.deepcopy(out)

    def _compute_history_view(self):
        view = {
            'available': False,
            'key': '',
            'entry': None,
            'entries': [],
        }
        session = self._session
        if session is None:
            return view, 'unavailable'
        try:
            history = session.history
        except Exception:
            history = None
        if not history:
            return view, 'unavailable'
        view['available'] = True
        serial = ''
        if isinstance(self._info, dict):
            serial = self._info.get('serial') or ''
        try:
            key = calibrate.history_key(serial) if serial else ''
        except Exception:
            key = ''
        view['key'] = key
        if not key:
            return view, 'no_serial'
        try:
            entry = history.get(key)
        except Exception:
            entry = None
        if not entry:
            return view, 'empty'
        entry_copy = copy.deepcopy(entry)
        view['entry'] = entry_copy
        entries = []
        raw_entries = entry_copy.get('entries') if isinstance(entry_copy, dict) else None
        for item in reversed(raw_entries or []):
            if isinstance(item, dict) and item.get('type') == 'finetune':
                continue
            entries.append(copy.deepcopy(item))
        view['entries'] = entries
        return view, 'ready'

    def refresh_history(self):
        view, state = self._compute_history_view()
        self._history_view_cache = copy.deepcopy(view)
        self._history_state = state
        return copy.deepcopy(view)

    def history_view(self):
        return copy.deepcopy(self._history_view_cache)

    # ------------------------------------------------------------------
    # Snapshot
    def snapshot(self):
        input_ok = self._input_ok(now=self._last_now)
        metrics = self._all_metrics()
        both_still = self._both_still_now(input_ok=input_ok)
        both_ready = self._both_ready_now(metrics=metrics, input_ok=input_ok)
        range_tracker = self._range_tracker
        range_active = range_tracker is not None
        range_can_finish = self._range_can_finish_now()
        range_raw = self._range_raw()
        four_active = self._four is not None
        try:
            four_idx = int(self._four.get('idx', 0)) if four_active else 0
        except Exception:
            four_idx = 0
        model = self._model_summary()
        return WorkflowSnapshot(
            phase=self._phase,
            closed=bool(self._closed),
            preflight_error=self._preflight_error,
            availability=copy.deepcopy(self._availability),
            info=copy.deepcopy(self._info) if isinstance(self._info, dict)
            else self._info,
            busy=bool(self._busy),
            busy_kind=self._busy_kind,
            model=model,
            sent=list(self._sent),
            temp_active=bool(self._temp_active),
            ft_error=str(self._ft_error or ''),
            ft_writing=bool(self._ft_writing),
            ft_pending=bool(self._ft_pending),
            debounce_scheduled=self._ft_timer is not None,
            connected=bool(self._connected),
            input_ok=bool(input_ok),
            both_still=bool(both_still),
            both_ready=bool(both_ready),
            active_stick=self._active_stick,
            metrics=metrics,
            battery_pct=self._battery_pct,
            battery_ok=bool(self._battery_ok_value()),
            auto_running=bool(self._auto_running),
            auto_latched=bool(self._auto_latched),
            four_active=four_active,
            four_idx=four_idx,
            range_active=range_active,
            range_can_finish=bool(range_can_finish),
            range_raw=range_raw,
            before=copy.deepcopy(self._before),
            after=copy.deepcopy(self._after),
            mode=self._mode,
            step=int(self._step),
            page_active=bool(self._page_active),
            history_state=self._history_state,
            save_confirm_text=self._save_confirm_text,
            has_unsaved=bool(self._has_unsaved()),
        )

    def drain_events(self):
        events = self._events
        self._events = []
        return events

    # ------------------------------------------------------------------
    # Input / edit context commands
    def set_edit_context(self, mode, step, page_active):
        self._mode = 'circularity' if mode == 'circularity' else 'center'
        try:
            self._step = int(step)
        except Exception:
            self._step = 5
        self._page_active = bool(page_active)
        return True

    def set_save_confirm(self, text):
        normalized = str(text or '').strip().upper()
        self._save_confirm_text = normalized
        return normalized

    # ------------------------------------------------------------------
    # Preflight
    def start_preflight(self):
        if self._closed or self._busy or self._auto_running or self._ft_writing:
            return False
        self._generation += 1
        generation = self._generation
        self._auto_token += 1
        self._cancel_ft_timer()
        self._ft_pending = False
        self._auto_running = False
        # host.release_session -> session.close() only calls
        # cancel_in_progress(); completed center/range temporary device state
        # is intentionally left untouched here (old visible behavior).
        old_session = self._session
        self._session = None
        if old_session is not None:
            self._release_host_session(old_session)
        self._info = None
        self._model = None
        self._sent = []
        self._temp_active = False
        self._ft_error = ''
        self._ft_writing = False
        self._four = None
        self._range_tracker = None
        self._range_started_at = 0.0
        self._last_range_tick = 0.0
        self._range_elapsed = 0.0
        self._before = None
        self._after = None
        self._reset_trackers()
        self._history_state = 'uninitialized'
        self._preflight_error = None
        self._phase = 'preflighting'
        try:
            session = self.host.open_session()
        except Exception as exc:
            self._phase = 'error'
            self._preflight_error = str(exc)
            self._busy = False
            self._busy_kind = None
            self._emit('preflight_failed', exc=exc)
            return False
        self._session = session
        self._busy = True
        self._busy_kind = 'preflight'

        def task():
            info = session.preflight(save_baseline=True)
            baseline = self._saved_baseline_of(session)
            return info, baseline

        ctx = {
            'generation': generation,
            'session': session,
        }
        started, exc = self._dispatch_scheduler('preflight', task, ctx)
        if not started:
            self._session = None
            self._release_host_session(session)
            self._busy = False
            self._busy_kind = None
            self._phase = 'error'
            self._preflight_error = str(exc)
            self._emit('preflight_failed', exc=exc)
            return False
        return True

    def _handle_preflight_completion(self, ctx, ok, payload):
        generation = ctx.get('generation')
        session = ctx.get('session')
        if (self._closed or generation != self._generation
                or session is not self._session):
            if (not self._closed and session is not None
                    and session is not self._session):
                self._release_host_session(session)
            return
        self._busy = False
        self._busy_kind = None
        if not ok:
            self._session = None
            self._release_host_session(session)
            self._phase = 'error'
            exc = payload
            self._preflight_error = str(exc)
            self._emit('preflight_failed', exc=exc)
            return
        try:
            info, baseline = payload
        except Exception as exc:
            self._session = None
            self._release_host_session(session)
            self._phase = 'error'
            self._preflight_error = str(exc)
            self._emit('preflight_failed', exc=exc)
            return
        info_copy = copy.deepcopy(info) if isinstance(info, dict) else info
        try:
            if not isinstance(info_copy, dict):
                raise calibrate.CalibrationError('unreadable', 'invalid info')
            values = info_copy.get('finetune')
            is_edge = bool(info_copy.get('is_edge'))
            model = calibrate.FinetuneModel(values, is_edge=is_edge)
        except Exception as exc:
            self._session = None
            self._release_host_session(session)
            self._phase = 'error'
            self._preflight_error = str(exc)
            self._emit('preflight_failed', exc=exc)
            return
        if baseline and calibrate.validate_finetune(baseline, is_edge):
            try:
                model.set_saved(baseline)
            except Exception:
                pass
        self._info = info_copy
        self._model = model
        self._sent = list(model.values)
        self._temp_active = False
        self._ft_error = ''
        self._phase = 'ready'
        self._preflight_error = None
        self._emit('preflight_ok', info=copy.deepcopy(info_copy))

    # ------------------------------------------------------------------
    # Debounced fine-tune writes
    def _schedule_ft_write(self):
        if self._ft_timer is not None or self._closed:
            return False
        handle = None
        try:
            handle = self.scheduler.schedule(DEBOUNCE_SECONDS,
                                             self._flush_ft_write)
        except Exception:
            handle = None
        if handle is not None:
            self._ft_timer = handle
            return True
        # Scheduler unavailable: execute the callback synchronously.
        self._flush_ft_write()
        return True

    def _flush_ft_write(self):
        self._ft_timer = None
        if self._closed or self._session is None or self._model is None:
            return False
        if self._busy or self._auto_running:
            self._ft_pending = True
            return False
        if self._ft_writing:
            self._ft_pending = True
            return False
        values = list(self._model.values)
        if values == self._sent:
            self._ft_pending = False
            return False
        self._ft_writing = True
        self._ft_error = ''
        session = self._session
        serial = ''
        if isinstance(self._info, dict):
            serial = self._info.get('serial') or ''
        ctx = {
            'generation': self._generation,
            'session': session,
            'values': values,
        }

        def task():
            session.write_finetune(values)
            history = getattr(session, 'history', None)
            if history and serial:
                try:
                    now = float(self._wall_clock())
                    key = calibrate.history_key(serial)
                    history.add_entry(key, {
                        'id': f'ft-{int(now * 1000)}',
                        'ts': now,
                        'type': 'finetune',
                        'values': list(values),
                        'saved': False,
                        'note': '',
                    })
                except Exception:
                    pass
            return list(values)

        started, exc = self._dispatch_scheduler('ft_write', task, ctx)
        if not started:
            self._ft_writing = False
            self._handle_ft_write_failure(values, exc)
            return False
        return False

    def _handle_ft_write_failure(self, values, exc):
        self._ft_error = str(exc) or type(exc).__name__
        self._ft_pending = False
        if (self._model is not None
                and list(self._model.values) == list(values)):
            try:
                self._model.set_values(self._sent, record=False)
            except Exception:
                pass
        self._emit('ft_write_failed', exc=exc)

    def _handle_ft_write_completion(self, ctx, ok, payload):
        if (self._closed or ctx.get('generation') != self._generation
                or ctx.get('session') is not self._session):
            self._ft_writing = False
            return
        self._ft_writing = False
        if ok:
            self._sent = list(ctx.get('values') or [])
            self._maybe_schedule_pending()
        else:
            self._handle_ft_write_failure(ctx.get('values') or [], payload)

    def _maybe_schedule_pending(self):
        if (self._ft_pending and not self._busy and not self._auto_running
                and not self._ft_writing and self._ft_timer is None):
            self._ft_pending = False
            self._schedule_ft_write()

    def _ft_changed(self):
        self._schedule_ft_write()

    # ------------------------------------------------------------------
    # Operations framework
    def _begin_operation(self, kind, task, ctx):
        if self._busy or self._closed or self._auto_running or self._ft_writing:
            return False
        self._busy = True
        self._busy_kind = kind
        full_ctx = dict(ctx or {})
        full_ctx['generation'] = self._generation
        full_ctx.setdefault('session', self._session)
        started, exc = self._dispatch_scheduler(kind, task, full_ctx)
        if not started:
            self._busy = False
            self._busy_kind = None
            self._emit('operation_failed', exc=exc)
            self._maybe_schedule_pending()
            return False
        return True

    def _calibrated_commit(self, kind, lacking=None):
        self._temp_active = True
        self._after = None
        self._reset_trackers()
        self._emit('calibrated', kind=kind, lacking=lacking)

    # ------------------------------------------------------------------
    # Center / four-step / range commands
    def quick_center(self, force=False):
        if self._session is None or self._info is None:
            return False
        if not force and not self._both_still_now():
            self._emit('notice', code=NOTICE_CENTER_NOT_STILL)
            return False
        session = self._session

        def task():
            session.quick_center_calibration()
            return True

        return self._begin_operation('center', task, {})

    def four_begin(self):
        if self._session is None or self._info is None:
            return False
        session = self._session

        def task():
            session.ensure_locked()
            session.center_begin()
            return True

        return self._begin_operation('four', task, {'four_op': 'begin'})

    def four_sample(self):
        if self._session is None or self._four is None:
            return False
        if not self._both_still_now():
            self._emit('notice', code=NOTICE_FOUR_NOT_STILL)
            return False
        session = self._session
        idx = int(self._four.get('idx', 0))
        last = idx >= FOUR_STEP_LAST

        def task():
            session.center_sample()
            if last:
                self._session_sleep(session, CENTER_END_DELAY)
                self._session_sleep(session, CENTER_END_SETTLE)
                session.center_end()
            return True

        return self._begin_operation(
            'four', task, {'four_op': 'sample', 'idx': idx, 'last': last})

    def four_cancel(self):
        if self._four is None:
            return False
        self._four = None
        self._emit('notice', code=NOTICE_FOUR_CANCEL_PENDING)
        session = self._session
        if session is None:
            return False

        def task():
            session.cancel_in_progress()
            return True

        return self._begin_operation(
            'four', task, {'four_op': 'cancel'})

    def range_start(self):
        if self._session is None or self._info is None:
            return False
        session = self._session

        def task():
            return session.start_range()

        return self._begin_operation(
            'range', task, {'range_op': 'start'})

    def range_finish(self):
        if self._session is None or self._range_tracker is None:
            return False
        if not self._range_can_finish_now():
            return False
        lacking = bool(self._range_tracker.lacking())
        session = self._session

        def task():
            session.finish_range()
            return True

        return self._begin_operation(
            'range', task, {'range_op': 'finish', 'lacking': lacking})

    # ------------------------------------------------------------------
    # Fine-tune editing commands
    def nudge(self, index, delta):
        if (self._model is None or self._ft_writing or self._auto_running
                or self._busy):
            return False
        try:
            self._model.adjust(index, delta)
        except Exception:
            return False
        self._ft_changed()
        return True

    def finetune_op(self, op):
        model = self._model
        if (model is None or self._ft_writing or self._auto_running
                or self._busy):
            return False
        changed = False
        if op == 'undo':
            changed = model.undo()
        elif op == 'redo':
            changed = model.redo()
        elif op == 'start':
            changed = model.to_start()
        elif op == 'saved':
            changed = model.to_saved()
        if changed:
            self._ft_changed()
        return bool(changed)

    def record_before(self):
        self._before = {'L': self._metrics_for('L'),
                        'R': self._metrics_for('R')}
        return True

    def record_after(self):
        self._after = {'L': self._metrics_for('L'),
                       'R': self._metrics_for('R')}
        return True

    # ------------------------------------------------------------------
    # Undo / save / history commands
    def undo_temporary(self):
        if self._session is None:
            return False
        session = self._session
        baseline = self._saved_baseline_of(session)

        def task():
            session.undo_temporary(expect_values=baseline)
            values = session.reload_finetune()
            return values

        return self._begin_operation(
            'undo', task, {'baseline': baseline})

    def save_permanent(self):
        session = self._session
        info = self._info
        model = self._model
        if session is None or info is None or model is None:
            return 'unavailable'
        if not self._battery_ok_value():
            self._emit('save_rejected', reason='battery')
            return 'battery'
        if self._save_confirm_text != SAVE_CONFIRM_TOKEN:
            self._emit('save_rejected', reason='confirm')
            return 'confirm'
        if self._busy:
            return 'busy'
        if self._closed:
            return 'closed'
        if self._auto_running:
            return 'auto'
        if self._ft_writing:
            return 'writing'
        values = list(model.values)
        serial = info.get('serial') or ''
        is_edge = bool(info.get('is_edge'))
        before = copy.deepcopy(self._before)
        after = copy.deepcopy(self._after)
        try:
            wall_time = float(self._wall_clock())
        except Exception:
            wall_time = time.time()
        if not math.isfinite(wall_time):
            wall_time = time.time()
        base_id = f'flash-{int(wall_time * 1000)}'
        save_id = base_id
        if save_id in self._save_ids:
            seq = 1
            while f'{base_id}-{seq}' in self._save_ids:
                seq += 1
            save_id = f'{base_id}-{seq}'
        self._save_ids.add(save_id)
        history_entry = {
            'id': save_id,
            'ts': float(wall_time),
            'type': 'save',
            'values': list(values),
            'saved': True,
            'note': 'Edge 保存后需重启' if is_edge else '',
            'before': before,
            'after': after,
        }
        self._cancel_ft_timer()
        self._ft_pending = False

        def task():
            return session.save_permanent(
                expected_values=values, history_entry=history_entry)

        if not self._begin_operation(
                'save', task, {'values': values, 'is_edge': is_edge,
                               'serial': serial}):
            return False
        return True

    def restore_history(self, values):
        if self._session is None or self._model is None:
            return False
        is_edge = bool(self._info.get('is_edge')) if isinstance(self._info, dict) else False
        if not calibrate.validate_finetune(values, is_edge):
            self._emit('notice', code=NOTICE_INVALID_RECORD)
            return False
        session = self._session
        vals = list(values)

        def task():
            session.write_finetune(vals)
            return True

        return self._begin_operation(
            'restore', task, {'values': vals})

    def clear_history(self):
        session = self._session
        if session is None:
            return False
        try:
            history = session.history
        except Exception:
            history = None
        if not history:
            return False
        serial = ''
        if isinstance(self._info, dict):
            serial = self._info.get('serial') or ''
        key = calibrate.history_key(serial) if serial else ''
        if not key:
            return False
        try:
            history.clear(key)
        except Exception as exc:
            self._emit('history_clear_failed', message=str(exc))
            return False
        self._emit('history_cleared')
        return True

    # ------------------------------------------------------------------
    # Completion handlers for operations
    def _handle_operation_completion(self, kind, ctx, ok, payload):
        session = ctx.get('session')
        if self._closed or ctx.get('generation') != self._generation:
            return
        if session is not None and session is not self._session:
            return
        # Old _run.finish cleared busy before invoking on_done/on_error.
        self._busy = False
        self._busy_kind = None
        try:
            if kind == 'center':
                if ok:
                    self._calibrated_commit('center', None)
                else:
                    self._emit('operation_failed', exc=payload)
            elif kind == 'four':
                four_op = ctx.get('four_op')
                if ok:
                    if four_op == 'begin':
                        self._four = {'idx': 0}
                    elif four_op == 'sample':
                        if ctx.get('last'):
                            self._four = None
                            self._calibrated_commit('four', None)
                        else:
                            self._four = {'idx': int(ctx.get('idx', 0)) + 1}
                    elif four_op == 'cancel':
                        self._temp_active = False
                        self._reset_trackers()
                        self._emit('four_cancelled')
                else:
                    self._emit('operation_failed', exc=payload)
            elif kind == 'range':
                range_op = ctx.get('range_op')
                if ok:
                    if range_op == 'start':
                        tracker = payload
                        self._range_tracker = tracker
                        self._range_started_at = self._clock_now()
                        self._last_range_tick = 0.0
                        self._range_elapsed = 0.0
                    elif range_op == 'finish':
                        self._range_tracker = None
                        self._range_started_at = 0.0
                        self._range_elapsed = 0.0
                        self._calibrated_commit(
                            'range', bool(ctx.get('lacking')))
                else:
                    self._emit('operation_failed', exc=payload)
            elif kind == 'undo':
                if ok:
                    values = payload
                    self._range_tracker = None
                    self._range_started_at = 0.0
                    self._range_elapsed = 0.0
                    self._four = None
                    self._temp_active = False
                    self._after = None
                    self._reset_trackers()
                    if self._model is not None and values:
                        is_edge = (bool(self._info.get('is_edge'))
                                   if isinstance(self._info, dict) else False)
                        try:
                            model = calibrate.FinetuneModel(
                                values, is_edge=is_edge)
                        except Exception:
                            model = None
                        if model is not None:
                            baseline = ctx.get('baseline')
                            if (baseline
                                    and calibrate.validate_finetune(
                                        baseline, is_edge)):
                                try:
                                    model.set_saved(baseline)
                                except Exception:
                                    pass
                            self._model = model
                            self._sent = list(values)
                    self._cancel_ft_timer()
                    self._ft_pending = False
                    self._emit('undone')
                else:
                    self._emit('operation_failed', exc=payload)
            elif kind == 'restore':
                if ok:
                    values = list(ctx.get('values') or [])
                    if self._model is not None and values:
                        try:
                            self._model.set_values(values, record=True)
                        except Exception:
                            pass
                    self._sent = list(values)
                    self._emit('history_restored')
                else:
                    self._emit('operation_failed', exc=payload)
            elif kind == 'save':
                if ok:
                    result = payload
                    pending = (bool(result.get('pending_reboot'))
                               if isinstance(result, dict) else False)
                    history_error = (result.get('history_error')
                                     if isinstance(result, dict) else None)
                    values = list(ctx.get('values') or [])
                    if self._model is not None:
                        try:
                            if calibrate.validate_finetune(
                                    values, bool(self._model.is_edge)):
                                self._model.set_saved(values)
                            else:
                                self._model.saved = list(values)
                        except Exception:
                            pass
                        if list(self._model.values) != values:
                            try:
                                self._model.set_values(values, record=False)
                            except Exception:
                                pass
                    self._sent = list(values)
                    self._temp_active = False
                    if (isinstance(result, dict) and result.get('nvs')
                            and isinstance(self._info, dict)):
                        self._info['nvs'] = copy.deepcopy(result['nvs'])
                    self._save_confirm_text = ''
                    self._ft_error = ''
                    self._cancel_ft_timer()
                    self._ft_pending = False
                    self._emit(
                        'saved',
                        result=copy.deepcopy(result)
                        if isinstance(result, dict) else result,
                        pending_reboot=pending,
                        is_edge=bool(ctx.get('is_edge')),
                        history_error=history_error,
                    )
                else:
                    self._emit('operation_failed', exc=payload)
            else:
                if not ok:
                    self._emit('operation_failed', exc=payload)
        finally:
            self._maybe_schedule_pending()

    # ------------------------------------------------------------------
    # Auto outer search
    def _start_auto_outer(self, stick, x, y):
        if (self._session is None or self._model is None
                or self._busy or self._ft_writing):
            return False
        search = calibrate.AutoOuterSearch(self._model, stick, x, y)
        if not search.active:
            return False
        self._cancel_ft_timer()
        self._ft_pending = False
        self._auto_running = True
        self._auto_token += 1
        token = self._auto_token
        generation = self._generation
        values = list(self._model.values)
        session = self._session
        horizontal = (search.suffix.endswith('L')
                      or search.suffix.endswith('R'))
        ctx = {
            'generation': generation,
            'session': session,
            'auto_token': token,
            'values': values,
        }

        def cancelled():
            return (self._closed or token != self._auto_token
                    or generation != self._generation)

        def task():
            last_success = None
            try:
                for _ in range(AUTO_MAX_ITERATIONS):
                    if cancelled():
                        return {'ok': True, 'values': list(values),
                                'cancelled': True}
                    value = search.candidate(values)
                    if value is None:
                        break
                    values[search.idx] = int(value)
                    session.write_finetune(values)
                    last_success = list(values)
                    if cancelled():
                        return {'ok': True, 'values': list(values),
                                'cancelled': True}
                    self._session_sleep(session, AUTO_SLEEP_SECONDS)
                    if cancelled():
                        return {'ok': True, 'values': list(values),
                                'cancelled': True}
                    snap = self.host.read_input()
                    inp = (snap or {}).get('input') or {}
                    norm = inp.get('sticks_norm') or {}
                    if stick == 'left':
                        axis = norm.get('lx' if horizontal else 'ly', 0.0)
                    else:
                        axis = norm.get('rx' if horizontal else 'ry', 0.0)
                    if cancelled():
                        return {'ok': True, 'values': list(values),
                                'cancelled': True}
                    if search.observe(abs(float(axis))):
                        break
                return {'ok': True, 'values': list(values)}
            except Exception as exc:
                return {'ok': False, 'error': exc,
                        'partial': last_success}

        started, exc = self._dispatch_scheduler('auto', task, ctx)
        if not started:
            self._auto_running = False
            self._emit('operation_failed', exc=exc)
            return False
        return True

    def _handle_auto_completion(self, ctx, ok, payload):
        token = ctx.get('auto_token')
        generation = ctx.get('generation')
        if (self._closed or token != self._auto_token
                or generation != self._generation
                or ctx.get('session') is not self._session):
            return
        self._auto_running = False
        if not ok:
            error = payload
            partial = None
        elif isinstance(payload, dict) and not payload.get('ok', True):
            error = payload.get('error')
            partial = payload.get('partial')
        else:
            error = None
            partial = None
            final_values = (payload.get('values')
                            if isinstance(payload, dict) else payload)
            if self._model is not None and final_values:
                try:
                    self._model.set_values(final_values, record=True)
                except Exception:
                    pass
                self._sent = list(final_values)
            self._maybe_schedule_pending()
            return
        if (self._model is not None and partial is not None
                and list(partial) != list(self._sent)):
            try:
                self._model.set_values(partial, record=True)
            except Exception:
                pass
            self._sent = list(partial)
        self._maybe_schedule_pending()
        if error is not None:
            self._emit('operation_failed', exc=error)
        else:
            self._emit('operation_failed', exc=RuntimeError('auto outer failed'))

    # ------------------------------------------------------------------
    # Completion dispatch / drain
    def _handle_completion(self, kind, ctx, ok, payload):
        if kind == 'preflight':
            self._handle_preflight_completion(ctx, ok, payload)
        elif kind == 'ft_write':
            self._handle_ft_write_completion(ctx, ok, payload)
        elif kind == 'auto':
            self._handle_auto_completion(ctx, ok, payload)
        else:
            self._handle_operation_completion(kind, ctx, ok, payload)

    def drain_completions(self):
        while True:
            try:
                kind, ctx, ok, payload = self._completions.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_completion(kind, ctx, ok, payload)
            except Exception:
                # Never leave an owner-thread flag stuck on a malformed
                # completion.
                self._busy = False
                self._busy_kind = None
                if kind == 'ft_write':
                    self._ft_writing = False
                if kind == 'auto':
                    self._auto_running = False

    # ------------------------------------------------------------------
    # 50 ms tick and finetune controller input
    def tick(self, input_snapshot=None):
        if self._closed:
            self.drain_completions()
            return False
        if input_snapshot is None:
            try:
                input_snapshot = self.host.read_input()
            except Exception:
                input_snapshot = {
                    'input': None,
                    'device': {'connected': False},
                    'time': None,
                }
        snap = input_snapshot if isinstance(input_snapshot, dict) else {}
        time_value = snap.get('time')
        if time_value is not None:
            now = time_value
        else:
            try:
                now = self._clock()
            except Exception:
                now = 0.0
        self._last_now = now
        # Owner-thread completion commit uses the same now for range start.
        self.drain_completions()
        try:
            self._tick_body(snap, now)
        except Exception:
            pass
        return True

    def _tick_body(self, snap, now):
        self._last_snap = snap
        connected = bool((snap.get('device') or {}).get('connected', True))
        if connected != self._connected:
            self._connected = connected
            if not connected and self._info is not None:
                self._emit('notice', code=NOTICE_DISCONNECTED)
                self._reset_trackers()
        if self._range_tracker is not None:
            self._range_elapsed = now - self._range_started_at
        if not self._connected:
            return
        inp = snap.get('input')
        if not inp:
            return
        norm = inp.get('sticks_norm') or {}
        lx = norm.get('lx', 0.0)
        ly = norm.get('ly', 0.0)
        rx = norm.get('rx', 0.0)
        ry = norm.get('ry', 0.0)
        for side, (x, y) in (('L', (lx, ly)), ('R', (rx, ry))):
            self._drift[side].push(now, x, y)
            self._reach[side].push(x, y)
            self._still[side].push(now, x, y)
        if self._range_tracker is not None:
            self._range_tracker.feed('L', lx, ly)
            self._range_tracker.feed('R', rx, ry)
            if now - self._last_range_tick >= RANGE_TICK_SECONDS:
                self._last_range_tick = now
                self._range_tracker.tick()
            self._range_elapsed = now - self._range_started_at
        self._handle_controller_finetune(inp, now)
        bat = inp.get('battery')
        if bat is not None:
            self._battery_pct = bat

    def _handle_controller_finetune(self, inp, now):
        if self._model is None or self._info is None:
            return
        if (self._busy or self._ft_writing or self._auto_running
                or not self._input_ok(now=now)):
            self._dpad_prev = {}
            self._dpad_hold = None
            self._auto_latched = False
            return
        if not self._page_active:
            self._dpad_prev = {}
            self._dpad_hold = None
            self._auto_latched = False
            return
        norm = inp.get('sticks_norm') or {}
        try:
            lx = float(norm.get('lx', 0.0))
            ly = float(norm.get('ly', 0.0))
            rx = float(norm.get('rx', 0.0))
            ry = float(norm.get('ry', 0.0))
        except Exception:
            return
        if math.hypot(lx, ly) > STICK_ACTIVE_RADIUS:
            self._active_stick = 'left'
        elif math.hypot(rx, ry) > STICK_ACTIVE_RADIUS:
            self._active_stick = 'right'
        stick = self._active_stick
        x, y = (lx, ly) if stick == 'left' else (rx, ry)
        hat = inp.get('dpad')
        pressed = ({d: True for d in DPAD_HATS.get(hat, ())}
                   if isinstance(hat, int) else {})
        new_dirs = [d for d in pressed if not self._dpad_prev.get(d)]
        if pressed:
            if self._dpad_hold is None:
                self._dpad_hold = now
            held = now - self._dpad_hold
            if (not new_dirs and held >= LATCH_DURATION
                    and now - self._dpad_repeat >= LATCH_REPEAT):
                new_dirs = list(pressed.keys())
                self._dpad_repeat = now
        else:
            self._dpad_hold = None
        self._dpad_prev = pressed
        if new_dirs:
            press = {d: True for d in new_dirs}
            if self._mode == 'center':
                result = self._model.apply_center(
                    stick, press, self._step, x, y)
            else:
                result = self._model.apply_circularity(
                    stick, press, self._step, x, y)
            if result is not None:
                self._ft_changed()
        try:
            l2 = int(inp.get('l2') or 0)
            r2 = int(inp.get('r2') or 0)
        except Exception:
            l2 = r2 = 0
        triggered = l2 > AUTO_TRIGGER_THRESHOLD or r2 > AUTO_TRIGGER_THRESHOLD
        if not triggered:
            self._auto_latched = False
        if (triggered and not self._auto_latched and not self._auto_running
                and self._mode == 'circularity'
                and max(abs(x), abs(y)) > CIRCULARITY_OUTER
                and min(abs(x), abs(y)) <= CIRCULARITY_INNER):
            self._auto_latched = True
            self._start_auto_outer(stick, x, y)

    # ------------------------------------------------------------------
    # Close
    def close(self):
        if self._closed:
            return True
        self._closed = True
        self._phase = 'closed'
        self._generation += 1
        self._auto_token += 1
        self._cancel_ft_timer()
        self._ft_pending = False
        self._ft_writing = False
        self._auto_running = False
        self._busy = False
        self._busy_kind = None
        session = self._session
        self._session = None
        if session is not None:
            self._release_host_session(session)
        self._emit('closed')
        return True
