"""Deterministic due-sample command timeline (ADR-0002, internal scheduling).

``Timeline`` holds commands submitted with an optional absolute sample
position (``due_sample``).  Entries without one keep the legacy "as soon as
possible" semantics and are resolved at the start of the next block.

The timeline itself is deliberately lock-free: the caller (``HapticMixer``
under its ``_lock``) serializes all access.  It never reads wall-clock time
and imports only the standard library; all ordering is derived from the
monotonic ``admission_seq`` assigned by :meth:`submit`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_non_negative_int(value, name: str) -> int:
    if not _is_int(value) or value < 0:
        raise ValueError(f'{name} must be a non-negative integer')
    return int(value)


@dataclass(frozen=True)
class DueOp:
    """One command resolved into the current processing block."""

    offset: int
    session_id: Any
    command: Any
    effective_due: int
    late_samples: int
    admission_seq: int


@dataclass
class _Pending:
    session_id: Any
    command: Any
    requested_due: Optional[int]
    admission_seq: int


class Timeline:
    """Bounded pending-command queue resolved against sample block bounds.

    Not thread-safe by design: callers must hold their own lock (the mixer's
    ``_lock``) around every method.
    """

    def __init__(self, max_pending: int = 512):
        if not _is_int(max_pending) or max_pending <= 0:
            raise ValueError('max_pending must be a positive integer')
        self._max_pending = int(max_pending)
        self._pending: List[_Pending] = []
        self._admission_seq = 0
        self._submitted = 0
        self._taken = 0
        self._late = 0
        self._late_samples = 0
        self._rejected_capacity = 0
        self._cancelled_pending = 0

    @property
    def max_pending(self) -> int:
        return self._max_pending

    @property
    def admission_seq(self) -> int:
        """Last admission sequence number assigned (monotonic)."""
        return self._admission_seq

    def pending_count(self) -> int:
        return len(self._pending)

    def submit(self, session_id, command, due_sample=None) -> bool:
        """Admit a command, returning False when the pending queue is full.

        ``due_sample=None`` is stored as an ASAP sentinel and resolved by
        :meth:`take_due`; an explicit due must be a non-negative integer.
        Every legal submit increments ``admission_seq`` even if rejected for
        capacity, so later session cutoffs keep a consistent ordering.
        """
        if due_sample is not None:
            due_sample = _check_non_negative_int(due_sample, 'due_sample')
        self._admission_seq += 1
        seq = self._admission_seq
        if len(self._pending) >= self._max_pending:
            self._rejected_capacity += 1
            return False
        self._pending.append(
            _Pending(session_id, command, due_sample, seq))
        self._submitted += 1
        return True

    def take_due(self, block_start: int, block_end: int) -> List[DueOp]:
        """Resolve and remove all entries due in ``[block_start, block_end)``.

        Entries due before the block start are returned as late operations
        starting at the block start; entries with no requested due resolve to
        the block start.  For an empty block (``start == end``) every entry
        whose effective due equals the block start is returned with offset 0,
        so it cannot get stuck waiting for a non-empty block.
        """
        block_start = _check_non_negative_int(block_start, 'block_start')
        block_end = _check_non_negative_int(block_end, 'block_end')
        if block_start > block_end:
            raise ValueError('block_start must be <= block_end')

        due: List[DueOp] = []
        remaining: List[_Pending] = []
        for item in self._pending:
            requested = item.requested_due
            if requested is None:
                effective = block_start
                late = 0
                resolved = True
            elif requested < block_start:
                effective = block_start
                late = block_start - requested
                resolved = True
            elif requested < block_end:
                effective = requested
                late = 0
                resolved = True
            elif block_start == block_end and requested == block_start:
                effective = requested
                late = 0
                resolved = True
            else:
                resolved = False
            if not resolved:
                remaining.append(item)
                continue
            due.append(DueOp(
                offset=effective - block_start,
                session_id=item.session_id,
                command=item.command,
                effective_due=effective,
                late_samples=late,
                admission_seq=item.admission_seq,
            ))
        self._pending = remaining
        due.sort(key=lambda op: (op.effective_due, op.admission_seq))
        self._taken += len(due)
        for op in due:
            if op.late_samples > 0:
                self._late += 1
                self._late_samples += op.late_samples
        return due

    def cancel_session_before(self, session_id, admission_seq: int) -> int:
        """Drop pending entries of ``session_id`` admitted before the cutoff."""
        cutoff = _check_non_negative_int(admission_seq, 'admission_seq')
        if not self._pending:
            return 0
        kept: List[_Pending] = []
        removed = 0
        for item in self._pending:
            if item.session_id == session_id and item.admission_seq < cutoff:
                removed += 1
            else:
                kept.append(item)
        if removed:
            self._pending = kept
            self._cancelled_pending += removed
        return removed

    def clear_session(self, session_id) -> int:
        """Drop all pending entries belonging to ``session_id``."""
        if not self._pending:
            return 0
        kept = [item for item in self._pending
                if item.session_id != session_id]
        removed = len(self._pending) - len(kept)
        if removed:
            self._pending = kept
            self._cancelled_pending += removed
        return removed

    def clear(self) -> int:
        """Drop all pending entries without resetting cumulative counters."""
        removed = len(self._pending)
        if removed:
            self._pending.clear()
            self._cancelled_pending += removed
        return removed

    def stats(self) -> dict:
        return {
            'pending': len(self._pending),
            'submitted': self._submitted,
            'taken': self._taken,
            'late': self._late,
            'late_samples': self._late_samples,
            'rejected_capacity': self._rejected_capacity,
            'cancelled_pending': self._cancelled_pending,
        }


__all__ = ['Timeline', 'DueOp']
