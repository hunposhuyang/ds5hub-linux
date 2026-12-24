"""GTK/Engine adapters for the calibration workflow.

``EngineCalibrationHost`` adapts an Engine instance to the workflow's host
contract using the lightweight runtime-status input projection (ADR-0006);
``GtkCalibrationScheduler`` provides daemon workers, GLib idle wakeups and
one-shot timeout debounce timers.
"""
from __future__ import annotations

import copy
import threading

from gi.repository import GLib

from ds5.runtime_status import RuntimeStatus


class EngineCalibrationHost:
    """Host adapter over an Engine-like object for calibration."""

    def __init__(self, engine):
        self.engine = engine

    def open_session(self):
        return self.engine.create_calibration_session()

    def release_session(self, session):
        fn = getattr(self.engine, 'release_calibration_session', None)
        if not callable(fn):
            return
        try:
            fn(session)
        except Exception:
            pass

    def availability(self):
        engine = self.engine
        avail = None
        getter = getattr(engine, 'calibration_availability', None)
        if callable(getter):
            try:
                avail = getter()
            except Exception:
                avail = None
        if not isinstance(avail, dict):
            rs_getter = getattr(engine, 'runtime_status', None)
            if callable(rs_getter):
                try:
                    view = rs_getter()
                    cal = getattr(view, 'calibration', None)
                    if callable(cal):
                        avail = cal()
                except Exception:
                    avail = None
        if not isinstance(avail, dict):
            try:
                avail = RuntimeStatus.from_engine_like(engine).calibration()
            except Exception:
                avail = None
        if isinstance(avail, dict):
            return copy.deepcopy(avail)
        return {}

    def read_input(self):
        """Lightweight input snapshot; never calls debug_snapshot()."""
        engine = self.engine
        rs_getter = getattr(engine, 'runtime_status', None)
        if callable(rs_getter):
            try:
                view = rs_getter()
                input_fn = getattr(view, 'input', None)
                if callable(input_fn):
                    snapshot = input_fn()
                    if snapshot is not None:
                        return snapshot
            except Exception:
                pass
        debug_input = getattr(engine, 'debug_input', None)
        if callable(debug_input):
            try:
                snapshot = debug_input()
                if snapshot is not None:
                    return snapshot
            except Exception:
                pass
        try:
            return RuntimeStatus.from_engine_like(engine).input()
        except Exception:
            return {'input': None, 'device': {'connected': False},
                    'time': 0.0}


class GtkCalibrationScheduler:
    """GLib/thread scheduler implementation for the calibration workflow."""

    def __init__(self, on_wake=None, *, wake=None):
        if on_wake is None:
            on_wake = wake
        self._on_wake = on_wake

    def set_on_wake(self, on_wake):
        self._on_wake = on_wake

    def spawn(self, task, on_complete):
        def runner():
            try:
                result = task()
            except Exception as exc:
                try:
                    on_complete(False, exc)
                except Exception:
                    pass
            else:
                try:
                    on_complete(True, result)
                except Exception:
                    pass

        try:
            thread = threading.Thread(target=runner, daemon=True)
            thread.start()
        except Exception:
            return False
        return True

    def wake(self):
        try:
            def wrapper():
                try:
                    callback = self._on_wake
                    if callable(callback):
                        callback()
                except Exception:
                    pass
                return False
            GLib.idle_add(wrapper)
            return True
        except Exception:
            return False

    def schedule(self, delay_seconds, callback):
        try:
            def wrapper():
                try:
                    callback()
                except Exception:
                    pass
                return False
            msec = int(float(delay_seconds) * 1000)
            return GLib.timeout_add(msec, wrapper)
        except Exception:
            return None

    def cancel(self, handle):
        if handle is None:
            return False
        try:
            GLib.source_remove(handle)
            return True
        except Exception:
            return False
