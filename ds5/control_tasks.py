"""Host-tick control task scheduler for P2-09 (ADR-0013 section 5).

The scheduler drives small control sequences (LED states, raw 11-byte trigger
payloads, and the verifiable ``triggers.effect_off()`` payload) by claiming
all declared fields once and writing each due step strictly through
``ControlCoordinator``.  This module is standard-library only and does not
create threads or a watchdog.

Timing is a **host control tick** (nominally 20 ms when driven by
``Engine._tick``).  Each tick receives an explicit clock value; task starts,
step transitions and releases take effect on the tick where they are due,
never at sample level.  Process exit relies on OS handle closure and the
existing cleanup paths.

No external wire, CLI or event-server protocol is added here.  Caller
supplied trigger payloads are passed through unchanged after
``control_sink`` validation; only ``triggers.effect_off()`` is built in.
"""
from __future__ import annotations

import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from . import control_sink

MAX_TASK_ID_LEN = 64
TASK_ID_PATTERN = r'[A-Za-z0-9_.:-]{1,64}'
_TASK_ID_RE = re.compile(TASK_ID_PATTERN)

__all__ = [
    'MAX_TASK_ID_LEN',
    'TASK_ID_PATTERN',
    'ControlTaskError',
    'TaskStep',
    'ControlTaskSpec',
    'TaskStartResult',
    'ControlTaskScheduler',
]


class ControlTaskError(ValueError):
    """Validation error carrying a stable ``control_task_*`` error code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _validate_task_id(value: Any) -> str:
    """Validate a task id as a bounded, shell/JSON-safe ASCII token."""
    if not isinstance(value, str):
        raise ControlTaskError('control_task_invalid_id')
    if not (1 <= len(value) <= MAX_TASK_ID_LEN):
        raise ControlTaskError('control_task_invalid_id')
    if _TASK_ID_RE.fullmatch(value) is None:
        raise ControlTaskError('control_task_invalid_id')
    return value


def _validate_nonneg_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'{name} must be a non-negative int')
    if value < 0:
        raise ValueError(f'{name} must be a non-negative int')
    return int(value)


@dataclass(frozen=True)
class TaskStep:
    """One scheduled write step at ``at_ms`` after task start."""

    at_ms: int
    values: Mapping[str, Any]

    def __post_init__(self):
        at_ms = _validate_nonneg_int(self.at_ms, 'at_ms')
        raw_values = self.values
        if isinstance(raw_values, control_sink.LightState):
            raw_values = raw_values.as_dict()
        if not isinstance(raw_values, Mapping):
            raise ValueError('step values must be a mapping or LightState')
        object.__setattr__(self, 'at_ms', at_ms)
        object.__setattr__(
            self, 'values', MappingProxyType(dict(raw_values)))


@dataclass(frozen=True)
class ControlTaskSpec:
    """Immutable control task definition.

    ``fields`` must be non-empty with no duplicates.  Steps must be non-empty,
    ordered by non-decreasing ``at_ms``, start at ``at_ms == 0`` and never
    exceed ``duration_ms``.  Every step value key must be a claimed field and
    passes the same normalization rules as ``ControlSink.write``.

    With ``release_on_end=True`` the task releases its claim on the tick where
    ``duration_ms`` expires.  With ``release_on_end=False`` the claim remains
    held (and the task id stays allocated) until ``cancel``/``cancel_all`` or
    ``shutdown`` releases it.
    """

    task_id: str
    fields: tuple[str, ...]
    steps: tuple[TaskStep, ...]
    duration_ms: int
    release_on_end: bool = True

    def __post_init__(self):
        task_id = _validate_task_id(self.task_id)
        duration_ms = _validate_nonneg_int(self.duration_ms, 'duration_ms')
        if not isinstance(self.release_on_end, bool):
            raise ValueError('release_on_end must be a bool')

        raw_fields = self.fields
        if isinstance(raw_fields, (str, bytes, bytearray, Mapping)):
            raise ValueError('fields must be an iterable of field names')
        try:
            fields = tuple(raw_fields)
        except TypeError:
            raise ValueError(
                'fields must be an iterable of field names') from None
        if isinstance(raw_fields, (set, frozenset)):
            fields = tuple(sorted(fields))
        if not fields:
            raise ValueError('fields must not be empty')
        seen = set()
        for field in fields:
            if not isinstance(field, str):
                raise ValueError('control field names must be strings')
            if field in seen:
                raise ValueError(f'duplicate control field: {field}')
            seen.add(field)
        control_sink.validate_claim_fields(fields)

        raw_steps = self.steps
        if isinstance(raw_steps, (str, bytes, bytearray, Mapping)):
            raise ValueError('steps must be an iterable of TaskStep')
        try:
            steps = tuple(raw_steps)
        except TypeError:
            raise ValueError('steps must be an iterable of TaskStep') from None
        if not steps:
            raise ValueError('steps must contain at least one TaskStep')

        allowed_fields = frozenset(fields)
        normalized_steps = []
        last_at_ms = None
        for index, step in enumerate(steps):
            if not isinstance(step, TaskStep):
                raise ValueError('each step must be a TaskStep')
            if step.at_ms > duration_ms:
                raise ValueError('step at_ms exceeds duration_ms')
            if index == 0 and step.at_ms != 0:
                raise ValueError('first step must have at_ms == 0')
            if last_at_ms is not None and step.at_ms < last_at_ms:
                raise ValueError(
                    'steps must have non-decreasing at_ms values')
            last_at_ms = step.at_ms
            try:
                values = control_sink.normalize_write_values(
                    step.values, allowed_fields=allowed_fields)
            except ValueError as exc:
                raise ValueError(f'invalid step values: {exc}') from None
            normalized_steps.append(TaskStep(step.at_ms, values))

        object.__setattr__(self, 'task_id', task_id)
        object.__setattr__(self, 'fields', fields)
        object.__setattr__(self, 'steps', tuple(normalized_steps))
        object.__setattr__(self, 'duration_ms', duration_ms)


@dataclass(frozen=True)
class TaskStartResult:
    """Result returned by ``ControlTaskScheduler.start``."""

    ok: bool
    task_id: str = ''
    error_code: str = ''
    error_message: str = ''

    def __bool__(self) -> bool:
        return bool(self.ok)


class _Task:
    __slots__ = (
        'spec', 'claim', 'owner', 'started_at', 'next_step',
        'cancel_requested', 'ended', 'in_release_stack',
    )

    def __init__(self, spec: ControlTaskSpec,
                 claim: control_sink.ControlClaim, owner: str,
                 started_at: float):
        self.spec = spec
        self.claim = claim
        self.owner = owner
        self.started_at = started_at
        self.next_step = 0
        self.cancel_requested = False
        self.ended = False
        self.in_release_stack = False


class ControlTaskScheduler:
    """Serial control-task scheduler using ``ControlCoordinator`` claims.

    The scheduler is intended to be driven from the Engine control thread,
    one explicit clock value per host tick (about 20 ms).  A small internal
    lock protects snapshots and state transitions; it never acquires the
    audio lock and never calls ``release_all``/``release_pending`` on the
    coordinator.  Each task releases only its own claim.
    """

    def __init__(self, coordinator: Any, *, clock=time.monotonic,
                 max_tasks: int = 16, owner: str = 'tasks'):
        if coordinator is None:
            raise ValueError('coordinator is required')
        mode = getattr(coordinator, 'mode', None)
        if mode not in ('off', 'observe', 'enforce'):
            raise ValueError('coordinator has an invalid mode')
        if not callable(clock):
            raise ValueError('clock must be callable')
        if (isinstance(max_tasks, bool)
                or not isinstance(max_tasks, int) or max_tasks < 1):
            raise ValueError('max_tasks must be a positive int')
        if not isinstance(owner, str) or not owner:
            raise ValueError('owner must be a non-empty string')
        self.coordinator = coordinator
        self.clock = clock
        self.max_tasks = max_tasks
        self.owner = owner
        self._lock = threading.RLock()
        self._active: dict[str, _Task] = {}
        self._release_stack: list[_Task] = []
        self._tasks_by_id: dict[str, _Task] = {}
        self._errors = 0
        self.last_error_code = ''
        self.last_error_message = ''
        self._counters = {
            'started': 0,
            'cancelled': 0,
            'finished': 0,
            'writes': 0,
            'releases': 0,
            'release_failures': 0,
            'stale_claims': 0,
        }

    # -- internal helpers ------------------------------------------------
    def _record_error_locked(self, code: Any, message: Any = '') -> None:
        self._errors += 1
        self.last_error_code = control_sink.sanitize_error_code(
            code or 'control_task_error')
        if message:
            self.last_error_message = control_sink.sanitize_error_message(
                message)
        else:
            self.last_error_message = ''

    def _fail_locked(self, task_id: str, code: str,
                     message: Any = '') -> TaskStartResult:
        self._record_error_locked(code, message)
        safe_code = control_sink.sanitize_error_code(code)
        safe_message = (control_sink.sanitize_error_message(message)
                        if message else '')
        return TaskStartResult(
            ok=False, task_id=task_id, error_code=safe_code,
            error_message=safe_message)

    def _clock_value(self, now=None) -> float:
        if now is None:
            return float(self.clock())
        return float(now)

    def _claim_active(self, claim: control_sink.ControlClaim) -> bool:
        checker = getattr(self.coordinator, 'claim_active', None)
        if not callable(checker):
            # Coordinators without the read-only helper (legacy test fakes)
            # are assumed to still own their accepted claims.
            return True
        try:
            return bool(checker(claim))
        except Exception:
            return False

    def _push_release_locked(self, task: _Task) -> None:
        if task.in_release_stack:
            return
        task.in_release_stack = True
        self._release_stack.append(task)

    def _remove_task_id_locked(self, task: _Task) -> None:
        if self._tasks_by_id.get(task.spec.task_id) is task:
            self._tasks_by_id.pop(task.spec.task_id, None)

    def _drop_stale_task_locked(self, task: _Task) -> None:
        if self._active.get(task.spec.task_id) is task:
            self._active.pop(task.spec.task_id, None)
        if task.in_release_stack:
            try:
                self._release_stack.remove(task)
            except ValueError:
                pass
        task.in_release_stack = False
        task.cancel_requested = False
        task.ended = True
        self._remove_task_id_locked(task)
        self._counters['stale_claims'] += 1
        self._record_error_locked(
            'control_task_stale_claim', 'control claim is no longer active')

    def _finish_task_locked(self, task: _Task) -> None:
        if self._active.get(task.spec.task_id) is task:
            self._active.pop(task.spec.task_id, None)
            if not task.ended:
                self._counters['finished'] += 1
        task.ended = True
        self._push_release_locked(task)

    def _advance_task_locked(self, task: _Task, now: float) -> None:
        if task.cancel_requested:
            if self._active.get(task.spec.task_id) is task:
                self._active.pop(task.spec.task_id, None)
            task.ended = True
            self._push_release_locked(task)
            return
        if not self._claim_active(task.claim):
            self._drop_stale_task_locked(task)
            return
        if task.ended:
            return
        elapsed_ms = max(0.0, (now - task.started_at) * 1000.0)
        steps = task.spec.steps
        while (task.next_step < len(steps)
               and steps[task.next_step].at_ms <= elapsed_ms):
            step = steps[task.next_step]
            ok = False
            error_code = ''
            error_message = ''
            try:
                ok = bool(self.coordinator.write(
                    task.claim, dict(step.values)))
                if not ok:
                    sink = getattr(self.coordinator, 'sink', None)
                    error_code = (getattr(sink, 'last_error_code', '')
                                  or 'control_task_write_failed')
                    error_message = (getattr(sink, 'last_error_message', '')
                                     or 'control task write failed')
            except Exception as exc:
                if not self._claim_active(task.claim):
                    self._drop_stale_task_locked(task)
                    return
                ok = False
                error_code = (getattr(exc, 'code', None)
                              or type(exc).__name__)
                error_message = str(exc)
            if not ok:
                if not self._claim_active(task.claim):
                    self._drop_stale_task_locked(task)
                    return
                self._record_error_locked(error_code, error_message)
                self._finish_task_locked(task)
                return
            self._counters['writes'] += 1
            task.next_step += 1

        if elapsed_ms >= task.spec.duration_ms:
            if task.spec.release_on_end:
                self._finish_task_locked(task)
            else:
                task.ended = True
                self._counters['finished'] += 1

    def _release_pending_locked(self) -> None:
        index = len(self._release_stack) - 1
        while index >= 0:
            task = self._release_stack[index]
            if not self._claim_active(task.claim):
                self._release_stack.pop(index)
                task.in_release_stack = False
                task.ended = True
                self._remove_task_id_locked(task)
                self._counters['stale_claims'] += 1
                self._record_error_locked(
                    'control_task_stale_claim',
                    'control claim is no longer active')
                index -= 1
                continue
            released = False
            error_code = ''
            error_message = ''
            try:
                released = bool(self.coordinator.release(task.claim))
                if not released:
                    sink = getattr(self.coordinator, 'sink', None)
                    error_code = (getattr(sink, 'last_error_code', '')
                                  or 'control_task_release_failed')
                    error_message = (getattr(sink, 'last_error_message', '')
                                     or 'control task release failed')
            except Exception as exc:
                released = False
                error_code = (getattr(exc, 'code', None)
                              or type(exc).__name__)
                error_message = str(exc)
            if released:
                self._release_stack.pop(index)
                task.in_release_stack = False
                task.ended = True
                self._remove_task_id_locked(task)
                self._counters['releases'] += 1
            else:
                self._counters['release_failures'] += 1
                self._record_error_locked(error_code, error_message)
            index -= 1

    # -- public API ------------------------------------------------------
    def start(self, spec: ControlTaskSpec) -> TaskStartResult:
        """Claim all fields for *spec* and queue the task for the next tick.

        Starting never writes device fields.  Only ``mode == 'enforce'``
        accepts tasks; in ``off``/``observe`` the call fails cleanly without
        creating a task or claim.
        """
        with self._lock:
            try:
                if not isinstance(spec, ControlTaskSpec):
                    return self._fail_locked(
                        '', 'control_task_invalid',
                        'spec must be a ControlTaskSpec')
                try:
                    task_id = _validate_task_id(spec.task_id)
                except ControlTaskError:
                    return self._fail_locked(
                        '', 'control_task_invalid_id',
                        'control_task_invalid_id')
                mode = getattr(self.coordinator, 'mode', None)
                if mode != 'enforce':
                    return self._fail_locked(
                        task_id, 'control_mode_not_enforce',
                        f'control arbiter mode is {mode!r}')
                if task_id in self._tasks_by_id:
                    return self._fail_locked(
                        task_id, 'control_task_duplicate',
                        'control task_id is already active')
                if len(self._tasks_by_id) >= self.max_tasks:
                    return self._fail_locked(
                        task_id, 'control_task_limit',
                        'too many control tasks')
                try:
                    started_at = self._clock_value()
                except Exception as exc:
                    return self._fail_locked(
                        task_id, 'control_task_clock_error', str(exc))
                try:
                    claim = self.coordinator.claim(
                        spec.fields, owner=self.owner)
                except Exception as exc:
                    message = str(exc)
                    code = ('control_task_conflict'
                            if 'already claimed' in message.lower()
                            else 'control_task_claim_failed')
                    return self._fail_locked(task_id, code, message)
                if not isinstance(claim, control_sink.ControlClaim):
                    return self._fail_locked(
                        task_id, 'control_task_claim_failed',
                        'coordinator returned an invalid claim')
                task = _Task(
                    spec=spec, claim=claim, owner=self.owner,
                    started_at=started_at)
                self._active[task_id] = task
                self._tasks_by_id[task_id] = task
                self._counters['started'] += 1
                return TaskStartResult(ok=True, task_id=task_id)
            except Exception as exc:
                self._record_error_locked(
                    'control_task_start_error', str(exc))
                return TaskStartResult(
                    ok=False, error_code='control_task_start_error',
                    error_message=control_sink.sanitize_error_message(
                        str(exc)))

    schedule = start

    def tick(self, now=None) -> None:
        """Advance all tasks using one explicit host-tick clock value.

        All exceptions are isolated and recorded; this method never raises
        into ``Engine._tick``.
        """
        try:
            with self._lock:
                try:
                    tick_now = self._clock_value(now)
                except Exception as exc:
                    self._record_error_locked(
                        'control_task_clock_error', str(exc))
                    return
                for task in list(self._active.values()):
                    try:
                        self._advance_task_locked(task, tick_now)
                    except Exception as exc:
                        if not self._claim_active(task.claim):
                            self._drop_stale_task_locked(task)
                        else:
                            self._record_error_locked(
                                'control_task_tick_error', str(exc))
                            self._finish_task_locked(task)
                self._release_pending_locked()
        except Exception as exc:  # pragma: no cover - defensive
            try:
                with self._lock:
                    self._record_error_locked(
                        'control_task_tick_error', str(exc))
            except Exception:
                pass

    def cancel(self, task_id: Any) -> bool:
        """Mark a live task cancelled; release happens on the next tick.

        Unknown or already-finished tasks return ``False`` without raising.
        Repeated calls do not write to the device.
        """
        with self._lock:
            try:
                task = self._tasks_by_id.get(task_id)
                if task is None:
                    return False
                if task.in_release_stack:
                    return False
                if (self._active.get(task.spec.task_id) is task
                        and not task.cancel_requested):
                    task.cancel_requested = True
                    self._counters['cancelled'] += 1
                    return True
                return False
            except Exception as exc:
                self._record_error_locked(
                    'control_task_cancel_error', str(exc))
                return False

    def cancel_all(self) -> None:
        """Release every claim owned by this scheduler in LIFO order.

        Only the scheduler's own tasks are touched; coordinator-global
        release methods are never called.  Failed releases stay queued for a
        subsequent tick or call.  Repeated calls are idempotent.
        """
        with self._lock:
            try:
                for task in list(self._active.values()):
                    if not task.cancel_requested:
                        task.cancel_requested = True
                        self._counters['cancelled'] += 1
                for task in list(self._active.values()):
                    if self._active.get(task.spec.task_id) is task:
                        self._active.pop(task.spec.task_id, None)
                    task.ended = True
                    self._push_release_locked(task)
                self._release_pending_locked()
            except Exception as exc:
                self._record_error_locked(
                    'control_task_cancel_all_error', str(exc))

    shutdown = cancel_all

    def snapshot(self) -> dict:
        """Return the scheduler's independent fixed-schema status mapping."""
        with self._lock:
            mode = getattr(self.coordinator, 'mode', 'off')
            active_tasks = [
                {
                    'task_id': task.spec.task_id,
                    'fields': sorted(task.claim.fields),
                    'owner': task.claim.owner,
                }
                for task in self._active.values()
            ]
            pending_release = [
                {
                    'task_id': task.spec.task_id,
                    'fields': sorted(task.claim.fields),
                    'owner': task.claim.owner,
                }
                for task in reversed(self._release_stack)
            ]
            return {
                'enabled': mode == 'enforce',
                'mode': mode,
                'active_tasks': active_tasks,
                'pending_release': pending_release,
                'errors': int(self._errors),
                'last_error_code': str(self.last_error_code),
                'counters': dict(self._counters),
            }

    def status(self) -> dict:
        return self.snapshot()
