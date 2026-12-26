"""Tests for the MonitorSession module contract."""
from __future__ import annotations

import os
import sys
import threading
import time
import types
import unittest
from dataclasses import FrozenInstanceError
from unittest import mock

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import audio_capture  # noqa: E402
from ds5.audio import AudioTuning, PwSinkLayout  # noqa: E402
from ds5.monitor_session import (  # noqa: E402
    CAPABILITY_RETRY_DELAY,
    OPEN_FAILURE_RETRY_DELAY,
    MonitorSession,
    MonitorSnapshot,
)


class FakeClock:
    def __init__(self, now=100.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class FakeTap:
    def __init__(self, channels=2, active=True, *, capture_mode=None,
                 target=None, read_error=None, read_result=None):
        self.channels = channels
        self.active = active
        self.capture_mode = capture_mode
        self.target = target
        self.closed = 0
        self.telemetry = None
        self.read_error = read_error
        self.read_result = read_result
        self.read_calls = []
        self.on_read = None

    def set_telemetry(self, telemetry):
        self.telemetry = telemetry

    def read(self, frames, timeout=0.012):
        self.read_calls.append((frames, timeout))
        if self.on_read is not None:
            self.on_read()
        if self.read_error is not None:
            raise self.read_error
        return self.read_result

    def close(self):
        self.active = False
        self.closed += 1


class FakeMonitorTap(FakeTap):
    """Fake accepted by ds5.audio_capture open helpers."""

    def __init__(self, **kwargs):
        super().__init__(
            channels=kwargs.get('channels', 2), active=False,
            capture_mode=None, target=None)
        self.kwargs = dict(kwargs)
        self.source = kwargs.get('source')
        self.pure_pipewire = bool(kwargs.get('pure_pipewire', False))
        self.started = 0

    def start(self):
        self.started += 1
        self.active = True
        return self


class FakeRouting:
    def __init__(self, default_sink='builtin-sink', fresh=True):
        self.default_sink = default_sink
        self.fresh = fresh
        self.calls = []

    def __call__(self, backend, wait=False):
        self.calls.append(wait)
        return types.SimpleNamespace(
            default_sink=self.default_sink, fresh=self.fresh)


class LegacyBackend:
    name = 'pulse'

    def __init__(self, *, cap_ok=True, reason='', channels=2,
                 taps=None, open_error=None):
        self.cap_ok = cap_ok
        self.reason = reason
        self.channels = channels
        self._taps = list(taps or [])
        self.open_error = open_error
        self.capability_calls = []
        self.open_calls = []
        self.sink_channels_calls = []

    def capability(self, name):
        self.capability_calls.append(name)
        return types.SimpleNamespace(ok=bool(self.cap_ok),
                                     reason=self.reason)

    def open_monitor(self, sink=None):
        self.open_calls.append(sink)
        if self.open_error is not None:
            raise self.open_error
        if self._taps:
            return self._taps.pop(0)
        return FakeTap(channels=self.channels)

    def sink_channels(self, sink):
        self.sink_channels_calls.append(sink)
        return self.channels


class PolicyBackend:
    name = 'pipewire'

    def __init__(self, *, handler=None, cap_ok=True, reason='',
                 caps=None, reasons=None, open_error=None):
        self.handler = handler
        self.cap_ok = cap_ok
        self.reason = reason
        self.caps = dict(caps or {})
        self.reasons = dict(reasons or {})
        self.open_error = open_error
        self.cap_calls = []
        self.open_calls = []

    def monitor_policy_capability(self, policy='legacy'):
        self.cap_calls.append(policy)
        ok = self.caps.get(policy, self.cap_ok)
        reason = self.reasons.get(policy, self.reason)
        return types.SimpleNamespace(ok=bool(ok), reason=reason)

    def open_monitor_policy(self, sink=None, *, policy='legacy', tuning=None,
                            default_sink=''):
        self.open_calls.append({
            'sink': sink, 'policy': policy, 'tuning': tuning,
            'default_sink': default_sink,
        })
        if self.open_error is not None:
            raise self.open_error
        if self.handler is None:
            raise AssertionError('handler required')
        return self.handler(sink, policy, tuning, default_sink)


class MonitorSessionTestBase(unittest.TestCase):
    def _make(self, backend, *, tuning=None, sink='engine-sink',
              routing=None, clock=None, status=None, telemetry=None,
              audio_ready=True, current_default=None, status_sink=None):
        box = {'sink': sink}
        routing = routing or FakeRouting()
        clock = clock or FakeClock()
        if status is None:
            status = {'monitor': False, 'monitor_error': None, 'error': None}
        session = MonitorSession(
            backend_provider=lambda: backend,
            sink_provider=lambda: box['sink'],
            routing_default_observer=routing,
            current_default_provider=current_default,
            telemetry=telemetry,
            tuning_provider=lambda: tuning if tuning is not None
            else AudioTuning(),
            clock=clock,
            audio_running_predicate=(
                (lambda: audio_ready) if callable(audio_ready)
                else (lambda: audio_ready)),
            status_sink=status_sink if status_sink is not None else status,
        )
        return session, box, status, clock, routing


class LegacyBranchTests(MonitorSessionTestBase):
    def test_legacy_open_uses_old_path_and_sets_single_snapshot(self):
        tap = FakeTap(channels=4)
        backend = LegacyBackend(taps=[tap])
        routing = FakeRouting(default_sink='builtin-sink')
        status = {'monitor': False, 'monitor_error': None,
                  'error': 'tap: stale'}
        telemetry = object()
        clock = FakeClock(10.0)
        session, _box, status, _clock, routing = self._make(
            backend, routing=routing, clock=clock, status=status,
            telemetry=telemetry)

        self.assertTrue(session.ensure(force=True))
        self.assertEqual(backend.capability_calls, ['monitor'])
        self.assertEqual(backend.open_calls, ['engine-sink'])
        self.assertIs(session.tap_snapshot(), tap)
        self.assertIs(tap.telemetry, telemetry)
        snap = session.status()
        self.assertIsInstance(snap, MonitorSnapshot)
        self.assertTrue(snap.active)
        self.assertEqual(snap.mode, 'legacy')
        self.assertEqual(snap.target, 'builtin-sink')
        self.assertEqual(snap.captured_default, 'builtin-sink')
        self.assertEqual(snap.channels, 4)
        self.assertEqual(snap.retry_at, 0.0)
        self.assertIsNone(snap.error)
        self.assertTrue(status['monitor'])
        self.assertIsNone(status['monitor_error'])
        self.assertIsNone(status['error'])
        self.assertEqual(routing.calls, [False])
        with self.assertRaises(FrozenInstanceError):
            snap.active = False

    def test_legacy_ignores_nonlegacy_config_when_backend_has_no_policy(self):
        tap = FakeTap(channels=2)
        backend = LegacyBackend(taps=[tap])
        tuning = AudioTuning(
            capture_policy='pipewire', capture_sink='configured')
        session, _box, _status, _clock, _routing = self._make(
            backend, tuning=tuning)

        self.assertTrue(session.ensure(force=True))
        self.assertEqual(backend.capability_calls, ['monitor'])
        self.assertEqual(backend.open_calls, ['engine-sink'])
        snap = session.status()
        self.assertEqual(snap.mode, 'legacy')
        self.assertEqual(snap.channels, 2)

    def test_status_sink_accepts_callable_provider(self):
        status = {}
        backend = None
        session = MonitorSession(
            backend_provider=lambda: backend,
            sink_provider=lambda: 'engine-sink',
            status_sink=lambda: status,
        )
        self.assertFalse(session.ensure(force=True))
        self.assertFalse(status['monitor'])
        self.assertEqual(status['monitor_error'], '音频后端未就绪')


class PolicyBranchTests(MonitorSessionTestBase):
    def test_pulse_policy_open_and_snapshot(self):
        tap = FakeTap(channels=4)
        tap.capture_mode = 'pulse'
        tap.target = 'pulse-target'
        backend = PolicyBackend(
            handler=lambda sink, policy, tuning, default_sink: tap)
        tuning = AudioTuning(capture_policy='pulse')
        routing = FakeRouting(default_sink='routing-default')
        telemetry = object()
        session, _box, status, _clock, routing = self._make(
            backend, tuning=tuning, routing=routing, telemetry=telemetry)

        self.assertTrue(session.ensure(force=True))
        self.assertEqual(backend.cap_calls, ['pulse'])
        self.assertEqual(len(backend.open_calls), 1)
        call = backend.open_calls[0]
        self.assertEqual(call['sink'], 'engine-sink')
        self.assertEqual(call['policy'], 'pulse')
        self.assertIs(call['tuning'], tuning)
        self.assertEqual(call['default_sink'], 'routing-default')
        self.assertEqual(routing.calls, [True])
        self.assertIs(session.tap_snapshot(), tap)
        self.assertIs(tap.telemetry, telemetry)
        snap = session.status()
        self.assertTrue(snap.active)
        self.assertEqual(snap.mode, 'pulse')
        self.assertEqual(snap.target, 'pulse-target')
        self.assertEqual(snap.channels, 4)
        self.assertEqual(snap.captured_default, '')
        self.assertEqual(snap.retry_at, 0.0)
        self.assertIsNone(snap.error)
        self.assertTrue(status['monitor'])

    def test_pipewire_policy_open_does_not_observe_pulse_default(self):
        tap = FakeTap(channels=2)
        tap.capture_mode = 'pipewire'
        tap.target = 'pw-node'
        backend = PolicyBackend(
            handler=lambda sink, policy, tuning, default_sink: tap)
        tuning = AudioTuning(capture_policy='pipewire')
        routing = FakeRouting(default_sink='pulse-default')
        session, _box, _status, _clock, routing = self._make(
            backend, tuning=tuning, routing=routing)

        self.assertTrue(session.ensure(force=True))
        self.assertEqual(backend.cap_calls, ['pipewire'])
        self.assertEqual(backend.open_calls[0]['default_sink'], '')
        self.assertEqual(routing.calls, [])
        snap = session.status()
        self.assertEqual(snap.mode, 'pipewire')
        self.assertEqual(snap.target, 'pw-node')
        self.assertEqual(snap.channels, 2)
        self.assertEqual(snap.captured_default, '')

    def test_auto_policy_saves_actual_mode_and_refreshes_without_reopen(self):
        tap = FakeTap(channels=2)
        tap.capture_mode = 'pipewire'
        tap.target = 'pw-fallback'
        seen = []

        def handler(sink, policy, tuning, default_sink):
            seen.append((sink, policy, default_sink))
            return tap

        backend = PolicyBackend(handler=handler)
        routing = FakeRouting(default_sink='routing-default')
        tuning = AudioTuning(capture_policy='auto')
        session, _box, _status, _clock, _routing = self._make(
            backend, tuning=tuning, sink=None, routing=routing)
        layout = PwSinkLayout(
            node_name='pw-fallback', channels=2, channel_map='FL,FR',
            source='pw-dump')
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-fallback'), \
                mock.patch.object(audio, 'pw_sink_layout',
                                  return_value=layout):
            self.assertTrue(session.ensure(force=True))
            self.assertEqual(seen, [(None, 'auto', 'routing-default')])
            snap = session.status()
            self.assertEqual(snap.mode, 'pipewire')
            self.assertEqual(snap.target, 'pw-fallback')
            self.assertEqual(snap.channels, 2)
            for _ in range(3):
                session.refresh()
        self.assertEqual(len(backend.open_calls), 1)
        self.assertEqual(backend.open_calls[0]['default_sink'],
                         'routing-default')
        snap = session.status()
        self.assertEqual(snap.mode, 'pipewire')
        self.assertEqual(snap.target, 'pw-fallback')

    def test_capability_unavailable_policy_failure_clears_state(self):
        backend = PolicyBackend(
            caps={'pipewire': False}, reasons={'pipewire': 'pw unavailable'})
        tuning = AudioTuning(capture_policy='pipewire')
        clock = FakeClock(20.0)
        status = {'monitor': True, 'monitor_error': None, 'error': None}
        session, _box, status, _clock, _routing = self._make(
            backend, tuning=tuning, clock=clock, status=status)
        old = FakeTap()
        session.swap_tap(old)

        self.assertFalse(session.ensure(force=True))
        self.assertEqual(backend.cap_calls, ['pipewire'])
        self.assertEqual(backend.open_calls, [])
        self.assertEqual(old.closed, 1)
        self.assertIsNone(session.tap_snapshot())
        snap = session.status()
        self.assertFalse(snap.active)
        self.assertEqual(snap.mode, '')
        self.assertEqual(snap.target, '')
        self.assertEqual(snap.channels, 2)
        self.assertEqual(snap.captured_default, '')
        self.assertEqual(snap.error, 'pw unavailable')
        self.assertEqual(snap.retry_at,
                         clock.now + CAPABILITY_RETRY_DELAY)
        self.assertFalse(status['monitor'])
        self.assertEqual(status['monitor_error'], 'pw unavailable')


class TargetPriorityTests(MonitorSessionTestBase):
    def test_pipewire_target_priority_config_engine_default(self):
        def fake_layout(name):
            return PwSinkLayout(
                node_name=name, channels=2, channel_map='FL,FR',
                source='pw-dump')

        def run(tuning, sink):
            backend = PolicyBackend(
                handler=lambda s, p, t, d:
                audio_capture.open_pure_pipewire_monitor(None, s, t))
            session, _box, _status, _clock, _routing = self._make(
                backend, tuning=tuning, sink=sink)
            with mock.patch.object(audio, 'pw_default_sink',
                                   return_value='pw-default'), \
                    mock.patch.object(audio, 'pw_sink_layout',
                                      side_effect=fake_layout), \
                    mock.patch.object(audio, 'MonitorTap',
                                      FakeMonitorTap):
                self.assertTrue(session.ensure(force=True))
            return session.status(), session.tap_snapshot()

        snap, tap = run(AudioTuning(capture_policy='pipewire',
                                    capture_sink='config-node'),
                        'engine-node')
        self.assertEqual(snap.target, 'config-node')
        self.assertEqual(tap.target, 'config-node')
        snap, tap = run(AudioTuning(capture_policy='pipewire'),
                        'engine-node')
        self.assertEqual(snap.target, 'engine-node')
        self.assertEqual(tap.target, 'engine-node')
        snap, tap = run(AudioTuning(capture_policy='pipewire'), None)
        self.assertEqual(snap.target, 'pw-default')
        self.assertEqual(tap.target, 'pw-default')

    def test_pulse_target_priority_config_engine_routing_default(self):
        def fake_channels(_name):
            return 2

        def run(tuning, sink, routing_default):
            backend = PolicyBackend(
                handler=lambda s, p, t, d:
                audio_capture.open_pulse_monitor_policy(
                    None, s, t, default_sink=d))
            routing = FakeRouting(default_sink=routing_default)
            session, _box, _status, _clock, _routing = self._make(
                backend, tuning=tuning, sink=sink, routing=routing)
            with mock.patch.object(audio, 'pulse_sink_channels',
                                   side_effect=fake_channels), \
                    mock.patch.object(audio, 'MonitorTap',
                                      FakeMonitorTap):
                self.assertTrue(session.ensure(force=True))
            return session.status(), session.tap_snapshot()

        snap, tap = run(
            AudioTuning(capture_policy='pulse', capture_sink='config-sink'),
            'engine-sink', 'routing-default')
        self.assertEqual(snap.target, 'config-sink')
        self.assertEqual(tap.target, 'config-sink')
        snap, tap = run(
            AudioTuning(capture_policy='pulse'),
            'engine-sink', 'routing-default')
        self.assertEqual(snap.target, 'engine-sink')
        self.assertEqual(tap.target, 'engine-sink')
        snap, tap = run(
            AudioTuning(capture_policy='pulse'), None, 'routing-default')
        self.assertEqual(snap.target, 'routing-default')
        self.assertEqual(tap.target, 'routing-default')


class RefreshTests(MonitorSessionTestBase):
    def test_legacy_refresh_no_reopen_when_target_and_channels_unchanged(self):
        taps = [FakeTap(channels=4), FakeTap(channels=4)]
        backend = LegacyBackend(taps=taps, channels=4)
        routing = FakeRouting(default_sink='usb-DualSense', fresh=True)
        session, _box, _status, _clock, _routing = self._make(
            backend, routing=routing)

        self.assertTrue(session.ensure(force=True))
        for _ in range(3):
            session.refresh()
        self.assertEqual(len(backend.open_calls), 1)
        self.assertEqual(taps[0].closed, 0)
        self.assertIs(session.tap_snapshot(), taps[0])
        self.assertGreaterEqual(len(backend.sink_channels_calls), 3)

    def test_legacy_refresh_skips_nonfresh_observe_without_calls(self):
        taps = [FakeTap(channels=2), FakeTap(channels=4)]
        backend = LegacyBackend(taps=taps)
        routing = FakeRouting(default_sink='builtin-sink', fresh=True)
        session, box, _status, _clock, routing = self._make(
            backend, routing=routing)
        self.assertTrue(session.ensure(force=True))
        calls = len(backend.open_calls)
        routing.fresh = False
        routing.default_sink = 'usb-DualSense'
        box['sink'] = 'usb-DualSense'
        session.refresh()
        self.assertEqual(len(backend.open_calls), calls)
        self.assertIs(session.tap_snapshot(), taps[0])

    def test_legacy_refresh_reopens_on_default_change_and_closes_old(self):
        tap1 = FakeTap(channels=2)
        tap2 = FakeTap(channels=4)
        backend = LegacyBackend(taps=[tap1, tap2], channels=2)
        routing = FakeRouting(default_sink='builtin-sink')
        session, _box, _status, _clock, _routing = self._make(
            backend, routing=routing)
        self.assertTrue(session.ensure(force=True))
        self.assertEqual(session.status().captured_default, 'builtin-sink')

        routing.default_sink = 'usb-DualSense'
        backend.channels = 4
        session.refresh()
        self.assertEqual(len(backend.open_calls), 2)
        self.assertEqual(tap1.closed, 1)
        self.assertIs(session.tap_snapshot(), tap2)
        snap = session.status()
        self.assertEqual(snap.captured_default, 'usb-DualSense')
        self.assertEqual(snap.target, 'usb-DualSense')
        self.assertEqual(snap.channels, 4)
        self.assertTrue(snap.active)

    def test_legacy_refresh_reopens_on_channel_change_same_default(self):
        tap1 = FakeTap(channels=4)
        tap2 = FakeTap(channels=2)
        routing = FakeRouting(default_sink='usb-DualSense')
        # sink_channels raises below 4 for DualSense, which yields
        # want_channels=0 and forces a reopen; open_monitor itself is a
        # fake so it can return the 2-channel tap for the session state.
        backend = LegacyBackend(taps=[tap1, tap2], channels=4)
        session, _box, _status, _clock, _routing = self._make(
            backend, routing=routing)
        self.assertTrue(session.ensure(force=True))
        self.assertEqual(session.status().channels, 4)

        backend.channels = 2
        session.refresh()
        self.assertEqual(len(backend.open_calls), 2)
        self.assertEqual(tap1.closed, 1)
        self.assertEqual(session.status().channels, 2)
        self.assertEqual(session.status().captured_default, 'usb-DualSense')

    def test_policy_refresh_no_reopen_then_target_and_channels_change(self):
        taps = [FakeTap(channels=4), FakeTap(channels=4),
                FakeTap(channels=2)]
        tap_iter = iter(taps)

        def handler(sink, policy, tuning, default_sink):
            tap = next(tap_iter)
            tap.capture_mode = 'pipewire'
            target = audio_capture.resolve_monitor_target(
                'pipewire', tuning, engine_sink=sink,
                pw_default='pw-default')
            tap.target = target
            return tap

        layouts = {
            'usb-DualSense-a': PwSinkLayout(
                'usb-DualSense-a', channels=4,
                channel_map='FL,FR,RL,RR', source='pw-dump'),
            'usb-DualSense-b': PwSinkLayout(
                'usb-DualSense-b', channels=4,
                channel_map='FL,FR,RL,RR', source='pw-dump'),
        }
        backend = PolicyBackend(handler=handler)
        tuning = AudioTuning(capture_policy='pipewire')
        session, box, _status, _clock, _routing = self._make(
            backend, tuning=tuning, sink='usb-DualSense-a')
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-default'), \
                mock.patch.object(
                    audio, 'pw_sink_layout',
                    side_effect=lambda name: layouts.get(
                        name, PwSinkLayout(name, None, None, ''))):
            self.assertTrue(session.ensure(force=True))
            for _ in range(3):
                session.refresh()
            self.assertEqual(len(backend.open_calls), 1)
            self.assertIs(session.tap_snapshot(), taps[0])

            box['sink'] = 'usb-DualSense-b'
            session.refresh()
            self.assertEqual(len(backend.open_calls), 2)
            self.assertEqual(taps[0].closed, 1)
            self.assertIs(session.tap_snapshot(), taps[1])
            snap = session.status()
            self.assertEqual(snap.target, 'usb-DualSense-b')
            self.assertEqual(snap.channels, 4)

            layouts['usb-DualSense-b'] = PwSinkLayout(
                'usb-DualSense-b', channels=None, channel_map=None,
                source='pw-dump')
            session.refresh()
            self.assertEqual(len(backend.open_calls), 3)
            self.assertEqual(taps[1].closed, 1)
            self.assertIs(session.tap_snapshot(), taps[2])
            self.assertEqual(session.status().channels, 2)
            self.assertEqual(session.status().target, 'usb-DualSense-b')


class RetryAndFailureTests(MonitorSessionTestBase):
    def test_capability_failure_uses_5s_throttle_and_clears_state(self):
        backend = LegacyBackend(cap_ok=False, reason='')
        clock = FakeClock(10.0)
        status = {'monitor': True, 'monitor_error': None, 'error': None}
        session, _box, status, _clock, _routing = self._make(
            backend, clock=clock, status=status)
        old = FakeTap()
        session.swap_tap(old)

        self.assertFalse(session.ensure(force=True))
        self.assertEqual(old.closed, 1)
        snap = session.status()
        self.assertFalse(snap.active)
        self.assertEqual(snap.mode, '')
        self.assertEqual(snap.target, '')
        self.assertEqual(snap.captured_default, '')
        self.assertEqual(snap.channels, 2)
        self.assertEqual(snap.error, '系统音频监听不可用')
        self.assertEqual(snap.retry_at, clock.now + CAPABILITY_RETRY_DELAY)
        self.assertFalse(status['monitor'])
        self.assertEqual(status['monitor_error'], '系统音频监听不可用')

        backend.cap_ok = True
        clock.advance(CAPABILITY_RETRY_DELAY - 0.1)
        self.assertFalse(session.ensure())
        self.assertEqual(backend.capability_calls, ['monitor'])
        self.assertEqual(backend.open_calls, [])
        clock.advance(0.1)
        self.assertTrue(session.ensure())
        self.assertEqual(len(backend.open_calls), 1)
        snap = session.status()
        self.assertTrue(snap.active)
        self.assertEqual(snap.retry_at, 0.0)
        self.assertIsNone(snap.error)

    def test_policy_capability_failure_uses_reason_and_5s_throttle(self):
        backend = PolicyBackend(
            caps={'pulse': False}, reasons={'pulse': 'no pulse monitor'})
        tuning = AudioTuning(capture_policy='pulse')
        clock = FakeClock(50.0)
        session, _box, _status, _clock, _routing = self._make(
            backend, tuning=tuning, clock=clock)
        self.assertFalse(session.ensure(force=True))
        snap = session.status()
        self.assertEqual(snap.error, 'no pulse monitor')
        self.assertEqual(snap.retry_at, 50.0 + CAPABILITY_RETRY_DELAY)
        self.assertEqual(backend.cap_calls, ['pulse'])
        self.assertEqual(backend.open_calls, [])

    def test_open_failure_uses_3s_throttle_and_clears_when_no_tap(self):
        backend = LegacyBackend(open_error=RuntimeError('open boom'))
        clock = FakeClock(30.0)
        status = {'monitor': True, 'monitor_error': None, 'error': None}
        session, _box, status, _clock, _routing = self._make(
            backend, clock=clock, status=status)

        self.assertFalse(session.ensure(force=True))
        self.assertEqual(len(backend.open_calls), 1)
        snap = session.status()
        self.assertFalse(snap.active)
        self.assertEqual(snap.mode, '')
        self.assertEqual(snap.target, '')
        self.assertEqual(snap.captured_default, '')
        self.assertEqual(snap.channels, 2)
        self.assertEqual(snap.error, 'open boom')
        self.assertEqual(snap.retry_at, clock.now + OPEN_FAILURE_RETRY_DELAY)
        self.assertFalse(status['monitor'])
        self.assertEqual(status['monitor_error'], 'open boom')

        clock.advance(OPEN_FAILURE_RETRY_DELAY - 0.1)
        self.assertFalse(session.ensure())
        self.assertEqual(len(backend.open_calls), 1)
        backend.open_error = None
        clock.advance(0.1)
        self.assertTrue(session.ensure())
        self.assertEqual(len(backend.open_calls), 2)
        self.assertTrue(session.status().active)

    def test_open_failure_with_alive_tap_keeps_state_and_sets_error_only(self):
        tap = FakeTap(channels=4)
        backend = LegacyBackend(taps=[tap])
        routing = FakeRouting(default_sink='builtin-sink')
        clock = FakeClock(40.0)
        session, _box, status, _clock, _routing = self._make(
            backend, routing=routing, clock=clock)
        self.assertTrue(session.ensure(force=True))
        before = session.status()

        backend.open_error = RuntimeError('reopen boom')
        self.assertFalse(session.ensure(force=True))
        self.assertIs(session.tap_snapshot(), tap)
        self.assertEqual(tap.closed, 0)
        snap = session.status()
        self.assertTrue(snap.active)
        self.assertEqual(snap.mode, before.mode)
        self.assertEqual(snap.target, before.target)
        self.assertEqual(snap.captured_default, before.captured_default)
        self.assertEqual(snap.channels, before.channels)
        self.assertEqual(snap.error, 'reopen boom')
        self.assertEqual(snap.retry_at, clock.now + OPEN_FAILURE_RETRY_DELAY)
        self.assertTrue(status['monitor'])
        self.assertEqual(status['monitor_error'], 'reopen boom')

    def test_force_bypasses_retry_throttle(self):
        backend = LegacyBackend(open_error=RuntimeError('boom'))
        clock = FakeClock(60.0)
        session, _box, _status, _clock, _routing = self._make(
            backend, clock=clock)
        self.assertFalse(session.ensure(force=True))
        backend.open_error = None
        clock.advance(0.1)
        self.assertFalse(session.ensure())
        self.assertEqual(len(backend.open_calls), 1)
        self.assertTrue(session.ensure(force=True))
        self.assertEqual(len(backend.open_calls), 2)
        self.assertEqual(session.status().retry_at, 0.0)

    def test_backend_none_reports_unready_without_touching_retry(self):
        session = MonitorSession(
            backend_provider=lambda: None,
            sink_provider=lambda: 'engine-sink',
            clock=FakeClock(70.0),
            status_sink=None,
        )
        self.assertFalse(session.ensure(force=True))
        snap = session.status()
        self.assertFalse(snap.active)
        self.assertEqual(snap.error, '音频后端未就绪')
        self.assertEqual(snap.retry_at, 0.0)

    def test_success_clears_only_tap_prefixed_error_status(self):
        for initial, expected in (('tap: broken', None),
                                  ('audio: other', 'audio: other')):
            with self.subTest(initial=initial):
                backend = LegacyBackend(taps=[FakeTap()])
                status = {'monitor': False, 'monitor_error': None,
                          'error': initial}
                session, _box, status, _clock, _routing = self._make(
                    backend, status=status)
                self.assertTrue(session.ensure(force=True))
                self.assertEqual(status['error'], expected)


class StaleTapTests(MonitorSessionTestBase):
    def test_ensure_open_failure_detaches_dead_current_and_closes(self):
        backend = LegacyBackend(open_error=RuntimeError('open boom'))
        dead = FakeTap(active=False)
        session, _box, status, _clock, _routing = self._make(backend)
        status['monitor'] = True
        session.swap_tap(dead)

        self.assertFalse(session.ensure(force=True))
        self.assertEqual(dead.closed, 1)
        self.assertIsNone(session.tap_snapshot())
        snap = session.status()
        self.assertFalse(snap.active)
        self.assertEqual(snap.error, 'open boom')
        self.assertEqual(snap.channels, 2)
        self.assertFalse(status['monitor'])

    def test_refresh_legacy_stale_tap_detaches_closes_and_reopens(self):
        tap1 = FakeTap(channels=2, active=True)
        tap2 = FakeTap(channels=2, active=True)
        backend = LegacyBackend(taps=[tap1, tap2])
        routing = FakeRouting(default_sink='builtin-sink', fresh=True)
        session, _box, _status, _clock, _routing = self._make(
            backend, routing=routing)
        self.assertTrue(session.ensure(force=True))
        tap1.active = False

        session.refresh()
        self.assertEqual(tap1.closed, 1)
        self.assertIs(session.tap_snapshot(), tap2)
        self.assertEqual(tap2.closed, 0)
        self.assertEqual(len(backend.open_calls), 2)
        self.assertTrue(session.status().active)

    def test_refresh_policy_stale_tap_detaches_closes_and_reopens(self):
        tap1 = FakeTap(channels=2, active=True, capture_mode='pipewire',
                       target='node-a')
        tap2 = FakeTap(channels=2, active=True, capture_mode='pipewire',
                       target='node-a')
        taps = [tap1, tap2]
        backend = PolicyBackend(handler=lambda s, p, t, d: taps.pop(0))
        tuning = AudioTuning(capture_policy='pipewire')
        routing = FakeRouting()
        session, _box, _status, _clock, _routing = self._make(
            backend, tuning=tuning, sink='node-a', routing=routing)
        layout = PwSinkLayout(
            node_name='node-a', channels=2, channel_map='FL,FR',
            source='pw-dump')
        with mock.patch.object(audio, 'pw_default_sink',
                               return_value='pw-default'), \
                mock.patch.object(audio, 'pw_sink_layout',
                                  return_value=layout):
            self.assertTrue(session.ensure(force=True))
            tap1.active = False
            session.refresh()
        self.assertEqual(tap1.closed, 1)
        self.assertIs(session.tap_snapshot(), tap2)
        self.assertEqual(tap2.closed, 0)
        self.assertEqual(len(backend.open_calls), 2)
        self.assertTrue(session.status().active)

    def test_refresh_stale_tap_reopen_failure_leaves_status_error(self):
        tap1 = FakeTap(channels=2, active=True)
        backend = LegacyBackend(taps=[tap1])
        routing = FakeRouting(default_sink='builtin-sink', fresh=True)
        session, _box, status, _clock, _routing = self._make(
            backend, routing=routing)
        self.assertTrue(session.ensure(force=True))
        tap1.active = False
        backend.open_error = RuntimeError('reopen boom')
        session.refresh()
        self.assertEqual(tap1.closed, 1)
        self.assertIsNone(session.tap_snapshot())
        snap = session.status()
        self.assertFalse(snap.active)
        self.assertEqual(snap.error, 'reopen boom')
        self.assertFalse(status['monitor'])
        self.assertEqual(status['monitor_error'], 'reopen boom')

    def test_read_block_success_and_missing_tap(self):
        block = np.ones((480, 2), dtype=np.float32)
        tap = FakeTap(read_result=block)
        session, _box, _status, _clock, _routing = self._make(
            LegacyBackend())
        session.swap_tap(tap)
        with session.audio_io_lock:
            got = session.read_block(480, timeout=0.02)
        self.assertIs(got, block)
        self.assertEqual(tap.read_calls, [(480, 0.02)])
        self.assertEqual(tap.closed, 0)

        empty, _box, _status, _clock, _routing = self._make(
            LegacyBackend())
        with empty.audio_io_lock:
            self.assertIsNone(empty.read_block(480, timeout=0.01))

    def test_read_block_error_detaches_queues_close_and_updates_status(self):
        tap = FakeTap(read_error=RuntimeError('read boom'))
        status = {'monitor': True, 'monitor_error': None, 'error': None}
        session, _box, status, _clock, _routing = self._make(
            LegacyBackend(), status=status)
        session.swap_tap(tap)

        with session.audio_io_lock:
            block = session.read_block(480, timeout=0.012)
        self.assertIsNone(block)
        self.assertEqual(tap.read_calls, [(480, 0.012)])
        self.assertIsNone(session.tap_snapshot())
        self.assertEqual(tap.closed, 0)
        snap = session.status()
        self.assertFalse(snap.active)
        self.assertEqual(snap.error, 'read boom')
        self.assertFalse(status['monitor'])
        self.assertEqual(status['monitor_error'], 'read boom')

        session.close_pending()
        self.assertEqual(tap.closed, 1)
        session.close_pending()
        self.assertEqual(tap.closed, 1)

    def test_read_block_error_for_replaced_tap_does_not_change_state(self):
        tap2 = FakeTap(active=True)
        tap1 = FakeTap(active=True)

        def swap_then_raise():
            session.swap_tap(tap2)
            raise RuntimeError('old tap failed')

        tap1.on_read = swap_then_raise
        status = {'monitor': True, 'monitor_error': None, 'error': None}
        session, _box, status, _clock, _routing = self._make(
            LegacyBackend(), status=status)
        session.swap_tap(tap1)

        with session.audio_io_lock:
            self.assertIsNone(session.read_block(480, timeout=0.012))
        session.close_pending()
        self.assertIs(session.tap_snapshot(), tap2)
        self.assertEqual(tap1.closed, 1)
        self.assertEqual(tap2.closed, 0)
        self.assertEqual(status['monitor'], True)
        self.assertIsNone(status['monitor_error'])
        self.assertTrue(status['monitor'])


class LifecycleAndLockingTests(MonitorSessionTestBase):
    def test_detach_returns_tap_and_reset_clears_state_and_status(self):
        tap = FakeTap(channels=4)
        backend = LegacyBackend(taps=[tap])
        routing = FakeRouting(default_sink='builtin-sink')
        status = {'monitor': False, 'monitor_error': None, 'error': None}
        session, _box, status, _clock, _routing = self._make(
            backend, routing=routing, status=status)
        self.assertTrue(session.ensure(force=True))

        detached = session.detach()
        self.assertIs(detached, tap)
        self.assertEqual(tap.closed, 0)
        self.assertIsNone(session.tap_snapshot())
        self.assertFalse(session.status().active)
        self.assertFalse(status['monitor'])

        session.reset()
        snap = session.status()
        self.assertFalse(snap.active)
        self.assertEqual(snap.mode, '')
        self.assertEqual(snap.target, '')
        self.assertEqual(snap.captured_default, '')
        self.assertEqual(snap.channels, 2)
        self.assertEqual(snap.retry_at, 0.0)
        self.assertIsNone(snap.error)
        self.assertFalse(status['monitor'])
        self.assertIsNone(status['monitor_error'])
        self.assertEqual(tap.closed, 0)

    def test_reset_clears_failure_retry_and_error(self):
        backend = PolicyBackend(
            caps={'pulse': False}, reasons={'pulse': 'nope'})
        session, _box, status, _clock, _routing = self._make(
            backend, tuning=AudioTuning(capture_policy='pulse'))
        self.assertFalse(session.ensure(force=True))
        self.assertGreater(session.status().retry_at, 0.0)
        session.reset()
        snap = session.status()
        self.assertEqual(snap.retry_at, 0.0)
        self.assertIsNone(snap.error)
        self.assertFalse(status['monitor'])
        self.assertIsNone(status['monitor_error'])

    def test_swap_tap_closes_outside_audio_io_and_state_locks(self):
        session = MonitorSession(
            backend_provider=lambda: None,
            sink_provider=lambda: None,
        )
        probe_results = []
        tap = FakeTap()

        def close():
            io_ok = []
            io_thread = threading.Thread(
                target=lambda: (session.audio_io_lock.acquire(),
                                session.audio_io_lock.release(),
                                io_ok.append(True)),
                daemon=True)
            io_thread.start()
            io_thread.join(0.5)
            probe_results.append((
                bool(io_ok), not io_thread.is_alive()))
            state_ok = []
            state_thread = threading.Thread(
                target=lambda: (session.status(), state_ok.append(True)),
                daemon=True)
            state_thread.start()
            state_thread.join(0.5)
            probe_results.append((
                bool(state_ok), not state_thread.is_alive()))
            tap.closed += 1

        tap.close = close
        session.swap_tap(tap)
        session.swap_tap(None)
        self.assertEqual(tap.closed, 1)
        self.assertEqual(probe_results, [(True, True), (True, True)])

    def test_ensure_open_failure_stale_close_runs_outside_locks(self):
        session = MonitorSession(
            backend_provider=lambda: backend,
            sink_provider=lambda: 'engine-sink',
            tuning_provider=lambda: AudioTuning(),
            clock=FakeClock(),
        )
        backend = LegacyBackend(open_error=RuntimeError('open boom'))
        dead = FakeTap(active=False)
        probe_results = []

        def close():
            io_ok = []
            io_thread = threading.Thread(
                target=lambda: (session.audio_io_lock.acquire(),
                                session.audio_io_lock.release(),
                                io_ok.append(True)),
                daemon=True)
            io_thread.start()
            io_thread.join(0.5)
            probe_results.append(bool(io_ok) and not io_thread.is_alive())
            state_ok = []
            state_thread = threading.Thread(
                target=lambda: (session.status(), state_ok.append(True)),
                daemon=True)
            state_thread.start()
            state_thread.join(0.5)
            probe_results.append(
                bool(state_ok) and not state_thread.is_alive())
            dead.closed += 1

        dead.close = close
        session.swap_tap(dead)
        self.assertFalse(session.ensure(force=True))
        self.assertEqual(dead.closed, 1)
        self.assertEqual(probe_results, [True, True])

    def test_ensure_does_not_hold_locks_during_backend_io(self):
        entered = threading.Event()
        release = threading.Event()
        tap = FakeTap()

        def handler(sink, policy, tuning, default_sink):
            entered.set()
            release.wait(1.0)
            return tap

        backend = PolicyBackend(handler=handler)
        session, _box, _status, _clock, _routing = self._make(
            backend, tuning=AudioTuning(capture_policy='pipewire'))
        results = []
        worker = threading.Thread(
            target=lambda: results.append(session.ensure(force=True)),
            daemon=True)
        worker.start()
        self.assertTrue(entered.wait(1.0))
        acquired = session.audio_io_lock.acquire(timeout=0.2)
        self.assertTrue(acquired)
        session.audio_io_lock.release()
        self.assertFalse(session.status().active)
        release.set()
        worker.join(timeout=2.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results, [True])

    def test_read_block_close_pending_runs_outside_locks(self):
        session = MonitorSession(
            backend_provider=lambda: None,
            sink_provider=lambda: None,
        )
        tap = FakeTap(read_error=RuntimeError('read boom'))
        probe_results = []

        def close():
            io_ok = []
            io_thread = threading.Thread(
                target=lambda: (session.audio_io_lock.acquire(),
                                session.audio_io_lock.release(),
                                io_ok.append(True)),
                daemon=True)
            io_thread.start()
            io_thread.join(0.5)
            probe_results.append(bool(io_ok) and not io_thread.is_alive())
            state_ok = []
            state_thread = threading.Thread(
                target=lambda: (session.status(), state_ok.append(True)),
                daemon=True)
            state_thread.start()
            state_thread.join(0.5)
            probe_results.append(
                bool(state_ok) and not state_thread.is_alive())
            tap.closed += 1

        tap.close = close
        session.swap_tap(tap)
        with session.audio_io_lock:
            self.assertIsNone(session.read_block(480, timeout=0.012))
        # Close is deferred until the Engine releases audio_io_lock.
        self.assertEqual(tap.closed, 0)
        session.close_pending()
        self.assertEqual(tap.closed, 1)
        self.assertEqual(probe_results, [True, True])

    def test_read_block_holds_audio_io_lock_and_swaps_do_not_deadlock(self):
        entered = threading.Event()
        release = threading.Event()
        block = np.zeros((480, 2), dtype=np.float32)

        def slow_read():
            entered.set()
            release.wait(1.0)
            return block

        tap = FakeTap()
        tap.read = lambda frames, timeout=0.012: slow_read()
        new_tap = FakeTap()
        session, _box, _status, _clock, _routing = self._make(
            LegacyBackend())
        session.swap_tap(tap)

        read_results = []
        reader = threading.Thread(
            target=lambda: read_results.append(
                _read_under_lock(session)),
            daemon=True)
        reader.start()
        self.assertTrue(entered.wait(1.0))
        swap_done = threading.Event()

        def swap():
            session.swap_tap(new_tap)
            swap_done.set()

        swapper = threading.Thread(target=swap, daemon=True)
        swapper.start()
        # swap waits for the audio thread's io lock, not the other way.
        time.sleep(0.05)
        self.assertFalse(swap_done.is_set())
        release.set()
        reader.join(1.0)
        swapper.join(1.0)
        self.assertFalse(reader.is_alive())
        self.assertFalse(swapper.is_alive())
        self.assertTrue(swap_done.is_set())
        self.assertEqual(read_results, [block])
        self.assertIs(session.tap_snapshot(), new_tap)
        self.assertEqual(tap.closed, 1)


def _read_under_lock(session):
    with session.audio_io_lock:
        return session.read_block(480, timeout=0.012)


if __name__ == '__main__':
    unittest.main()
