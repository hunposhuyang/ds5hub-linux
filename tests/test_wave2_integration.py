"""Wave2 integration tests: Engine wiring, telemetry hooks and clock origin."""
import json
import os
import socket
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

from ds5 import engine as engine_mod  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402
from ds5.event_proto import (  # noqa: E402
    LEASE_MS,
    MAX_CLIENTS,
    MAX_LINE_BYTES,
    PROTOCOL_VERSION,
    Event,
)
from ds5.haptic_mixer import HapticMixer  # noqa: E402
from ds5.latency_telemetry import (  # noqa: E402
    SNAPSHOT_FIELDS,
    LatencyTelemetry,
    default_snapshot,
)

OLD_MIXER_STATUS_KEYS = {
    'events', 'layers', 'dropped_events', 'inbox_dropped',
    'sessions_cleared', 'duck', 'synth', 'latency_p50_ms',
    'latency_p95_ms', 'latency_samples', 'sample_pos',
    'timeline_pending', 'timeline_late', 'timeline_late_samples',
    'timeline_rejected_capacity', 'timeline_cancelled',
}
DUE_SCHEDULER_KEYS = {
    'inbox_due_rejected', 'timeline_rejected_capacity',
    'late', 'late_samples', 'dropped',
}
EVENT_SERVER_STATUS_KEYS = {
    'running', 'port', 'clients', 'received', 'drops', 'queue_drops',
    'rate_limited', 'errors', 'error',
}
SNAPSHOT_KEYS = {'schema', 'enabled', *SNAPSHOT_FIELDS}


def _config(values=None):
    tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
    try:
        json.dump(values or {}, tmp)
        tmp.close()
        return Config(tmp.name)
    finally:
        os.unlink(tmp.name)


def _engine(values=None):
    eng = Engine(_config(values), manage_bridge=False)
    eng._engine = _FakeDsp()
    eng._out = _FakeOut()
    eng.link = types.SimpleNamespace()
    return eng


class _FakeDsp:
    def process(self, left, right):
        return ((left * 0.5).astype(np.float32),
                (right * 0.5).astype(np.float32))


class _FakeOut:
    def __init__(self):
        self.buf = None
        self.sink = 'ds-sink'
        self.closed = False

    def write_floats(self, frames):
        self.buf = np.array(frames, copy=True)

    def close(self):
        self.closed = True


class _FakeInbox:
    def __init__(self, items=None):
        self._items = list(items or [])
        self.dropped = 0

    def push(self, session_id, cmd):
        self._items.append((session_id, cmd))

    def put(self, session_id, cmd):
        self.push(session_id, cmd)
        return True

    def drain(self, max_items=64):
        batch = self._items[:max_items]
        del self._items[:max_items]
        return batch

    def clear(self):
        self._items.clear()

    def __len__(self):
        return len(self._items)


class _RecordingSynth:
    rate = 48000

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


class _CaptureServer:
    def __init__(self, inbox, **kwargs):
        self.inbox = inbox
        self.kwargs = kwargs
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True
        return True

    def status(self):
        return {
            'running': self.started and not self.stopped,
            'port': 40001,
            'clients': 0,
            'received': 0,
            'drops': 0,
            'queue_drops': 0,
            'rate_limited': 0,
            'errors': 0,
            'error': None,
        }

    def stop(self):
        self.stopped = True


class _ClientConn:
    def __init__(self, port, timeout=2.0):
        self.sock = socket.create_connection(('127.0.0.1', port),
                                             timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = bytearray()

    def close(self):
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def send_obj(self, obj):
        raw = json.dumps(obj, separators=(',', ':')).encode('utf-8') + b'\n'
        self.sock.sendall(raw)

    def recv_line(self, timeout=2.0):
        deadline = time.monotonic() + timeout
        while True:
            newline = self._buf.find(b'\n')
            if newline >= 0:
                raw = bytes(self._buf[:newline])
                del self._buf[:newline + 1]
                return json.loads(raw.decode('utf-8'))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('timed out waiting for JSON line')
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout as exc:
                raise TimeoutError('timed out waiting for JSON line') from exc
            except (ConnectionResetError, BrokenPipeError) as exc:
                raise EOFError('connection closed') from exc
            if not chunk:
                raise EOFError('connection closed')
            self._buf.extend(chunk)


class _FakeAudioBackend:
    name = 'pulse'

    def __init__(self, out, default_sink='ds-sink'):
        self.out = out
        self.default_sink_value = default_sink
        self.sinks = [default_sink] if default_sink else []
        self.sink_volume_result = (1.0, False)
        self.monitor_cap = False
        self.probe = types.SimpleNamespace(capabilities={})

    def capability(self, name):
        if name == 'monitor':
            return types.SimpleNamespace(
                ok=self.monitor_cap, reason='monitor disabled')
        return types.SimpleNamespace(ok=False, reason='')

    def find_sink(self, card):
        return 'ds-sink'

    def open_output(self, card, sink=None):
        return self.out

    def open_monitor(self, sink=None):
        raise AssertionError('monitor disabled')

    def default_sink(self):
        return self.default_sink_value

    def list_sinks(self):
        return list(self.sinks)

    def set_default_sink(self, name):
        return False

    def sink_channels(self, sink):
        return 4

    def set_sink_volume(self, sink, percent=100):
        return True

    def sink_volume(self, sink):
        return self.sink_volume_result


def _event(seq, due=None):
    return Event(event='weapon.fire', variant='pistol', intensity=1.0,
                 pan=0.0, seq=seq, due_sample=due)


def _zeros(frames=HOP):
    return np.zeros(frames, dtype=np.float32)


def _make_mixer(telemetry=None, scheduler_enabled=True):
    inbox = _FakeInbox()
    synth = _RecordingSynth()
    mixer = HapticMixer(inbox, synth=synth,
                        scheduler_enabled=scheduler_enabled,
                        telemetry=telemetry)
    return mixer, inbox, synth


def _process_block(mixer):
    return mixer.process(_zeros(), _zeros(), enabled=True)


class EngineSchedulerWiringTests(unittest.TestCase):
    def test_default_config_wires_disabled_scheduler_without_new_keys(self):
        eng = _engine()
        with mock.patch('ds5.event_server.EventServer') as server_cls:
            server_cls.side_effect = _CaptureServer
            eng._start_event_server()
            try:
                self.assertIsNotNone(eng._event_server)
                self.assertEqual(server_cls.call_count, 1)
                args, kwargs = server_cls.call_args
                self.assertEqual(len(args), 1)
                self.assertIs(args[0], eng._event_inbox)
                self.assertEqual(kwargs, {'scheduler_enabled': False})
                mixer = eng._haptic_mixer
                self.assertIsInstance(mixer, HapticMixer)
                self.assertIs(mixer._clock, eng._sample_clock)
                self.assertIs(mixer._telemetry, eng._telemetry)
                self.assertFalse(mixer._scheduler_enabled)
                self.assertEqual(set(mixer.status()), OLD_MIXER_STATUS_KEYS)
                self.assertNotIn('due_scheduler', mixer.status())
                self.assertNotIn('inbox_due_rejected', mixer.status())
                self.assertEqual(eng.status['event_port'], 40001)
                haptics = eng.runtime_status().haptics()
                self.assertEqual(haptics['port'], 40001)
                self.assertEqual(set(haptics['mixer']),
                                 OLD_MIXER_STATUS_KEYS)
                self.assertEqual(set(haptics['server']),
                                 EVENT_SERVER_STATUS_KEYS)
                self.assertEqual(eng.status['event_error'], None)
            finally:
                eng._stop_event_server()

    def test_enabled_config_wires_scheduler_and_telemetry(self):
        eng = _engine({'event_scheduler_enabled': True,
                       'latency_telemetry_enabled': True})
        with mock.patch('ds5.event_server.EventServer') as server_cls:
            server_cls.side_effect = _CaptureServer
            eng._start_event_server()
            try:
                _, kwargs = server_cls.call_args
                self.assertEqual(kwargs, {'scheduler_enabled': True})
                mixer = eng._haptic_mixer
                self.assertTrue(mixer._scheduler_enabled)
                self.assertIs(mixer._telemetry, eng._telemetry)
                self.assertTrue(eng._telemetry.enabled)
                status = mixer.status()
                self.assertEqual(set(status),
                                 OLD_MIXER_STATUS_KEYS | {'due_scheduler'})
                self.assertEqual(set(status['due_scheduler']),
                                 DUE_SCHEDULER_KEYS)
                self.assertEqual(status['due_scheduler'], {
                    'inbox_due_rejected': 0,
                    'timeline_rejected_capacity': 0,
                    'late': 0,
                    'late_samples': 0,
                    'dropped': 0,
                })
            finally:
                eng._stop_event_server()

    def test_invalid_scheduler_config_value_falls_back_to_disabled(self):
        eng = _engine()
        eng.config.data['event_scheduler_enabled'] = 'yes'
        with mock.patch('ds5.event_server.EventServer') as server_cls:
            server_cls.side_effect = _CaptureServer
            eng._start_event_server()
            try:
                _, kwargs = server_cls.call_args
                self.assertEqual(kwargs, {'scheduler_enabled': False})
                self.assertFalse(eng._haptic_mixer._scheduler_enabled)
            finally:
                eng._stop_event_server()

    def test_engine_event_server_advertises_and_accepts_due_when_enabled(self):
        eng = _engine({'event_scheduler_enabled': True})
        with mock.patch.dict(os.environ, {'DUALSENSE_EVENT_PORT': '0'},
                             clear=False):
            eng._start_event_server()
        try:
            self.assertIsNotNone(eng._event_server)
            self.assertIsNone(eng.status['event_error'])
            port = eng.status['event_port']
            self.assertGreater(port, 0)
            with _ClientConn(port) as conn:
                conn.send_obj({
                    'type': 'hello', 'v': PROTOCOL_VERSION,
                    'client': 'wave2-due-client',
                    'capabilities': ['due_sample'],
                })
                welcome = conn.recv_line()
                self.assertEqual(welcome.get('type'), 'welcome')
                self.assertEqual(welcome.get('capabilities'),
                                 ['due_sample'])
                conn.send_obj({
                    'type': 'event', 'event': 'ui.tick',
                    'variant': 'move', 'intensity': 0.5, 'seq': 5,
                    'due_sample': 1234,
                })
                deadline = time.monotonic() + 2.0
                items = []
                while time.monotonic() < deadline and not items:
                    items = eng._event_inbox.drain(64)
                    if not items:
                        time.sleep(0.01)
                self.assertEqual(len(items), 1)
                cmd = items[0][1]
                self.assertIsInstance(cmd, Event)
                self.assertEqual(cmd.seq, 5)
                self.assertEqual(cmd.due_sample, 1234)
            self.assertEqual(set(eng.runtime_status().haptics()['server']),
                             EVENT_SERVER_STATUS_KEYS)
        finally:
            eng._stop_event_server()

    def test_engine_event_server_disabled_keeps_legacy_shape_and_rejects_due(self):
        eng = _engine()
        with mock.patch.dict(os.environ, {'DUALSENSE_EVENT_PORT': '0'},
                             clear=False):
            eng._start_event_server()
        try:
            port = eng.status['event_port']
            self.assertGreater(port, 0)
            legacy_welcome = {
                'type': 'welcome', 'v': PROTOCOL_VERSION, 'sid': 1,
                'lease_ms': LEASE_MS,
                'limits': {'max_clients': MAX_CLIENTS,
                           'max_line': MAX_LINE_BYTES},
            }
            with _ClientConn(port) as conn:
                conn.send_obj({
                    'type': 'hello', 'v': PROTOCOL_VERSION,
                    'client': 'wave2-disabled-client',
                    'capabilities': ['due_sample'],
                })
                welcome = conn.recv_line()
                self.assertEqual(welcome, legacy_welcome)
                self.assertNotIn('capabilities', welcome)
                conn.send_obj({
                    'type': 'event', 'event': 'ui.tick',
                    'variant': 'move', 'intensity': 0.5,
                    'due_sample': 0,
                })
                error = conn.recv_line()
                self.assertEqual(error, {
                    'type': 'error', 'code': 'bad_request',
                    'msg': 'due_sample is not enabled',
                })
                self.assertEqual(eng._event_inbox.drain(64), [])
                conn.send_obj({
                    'type': 'event', 'event': 'ui.tick',
                    'variant': 'move', 'intensity': 0.5, 'seq': 7,
                })
                deadline = time.monotonic() + 2.0
                items = []
                while time.monotonic() < deadline and not items:
                    items = eng._event_inbox.drain(64)
                    if not items:
                        time.sleep(0.01)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0][1].seq, 7)
                self.assertIsNone(items[0][1].due_sample)
            self.assertEqual(set(eng._haptic_mixer.status()),
                             OLD_MIXER_STATUS_KEYS)
        finally:
            eng._stop_event_server()


class MixerTelemetryHookTests(unittest.TestCase):
    def test_enabled_telemetry_tracks_late_due_samples_and_ignores_on_time(self):
        telemetry = LatencyTelemetry(enabled=True)
        mixer, inbox, _ = _make_mixer(telemetry, scheduler_enabled=True)
        _process_block(mixer)  # idle block: position 0 -> 480

        # Phase 1 timeline late op (due 100, start 480): late 380.
        self.assertTrue(mixer.schedule(1, _event(1, due=100)))
        _process_block(mixer)
        snapshot = telemetry.snapshot()
        self.assertEqual(snapshot['due_events_late'], 1)
        self.assertEqual(snapshot['due_latency_samples']['last'], 380.0)
        self.assertEqual(mixer.status()['timeline_late'], 1)
        self.assertEqual(mixer.status()['timeline_late_samples'], 380)

        # Phase 2 batch late op (due 900, start 960): late 60; on-time due 960.
        inbox.push(2, _event(2, due=900))
        inbox.push(3, _event(3, due=960))
        _process_block(mixer)
        status = mixer.status()
        snapshot = telemetry.snapshot()
        self.assertEqual(status['events'], 3)
        self.assertEqual(status['due_scheduler']['late'], 2)
        self.assertEqual(status['due_scheduler']['late_samples'], 440)
        self.assertEqual(status['timeline_late'], 2)
        self.assertEqual(status['timeline_late_samples'], 440)
        self.assertEqual(snapshot['due_events_late'], 2)
        due = snapshot['due_latency_samples']
        self.assertEqual(due['last'], 60.0)
        self.assertAlmostEqual(due['p50'], 220.0, places=6)
        self.assertAlmostEqual(due['p95'], 364.0, places=6)
        self.assertEqual(set(snapshot), SNAPSHOT_KEYS)

    def test_enabled_telemetry_tracks_capacity_rejections_and_cap_drops_once(self):
        telemetry = LatencyTelemetry(enabled=True)
        mixer, inbox, _ = _make_mixer(telemetry, scheduler_enabled=True)
        for i in range(512):
            self.assertTrue(mixer.schedule(
                0, _event(1000 + i, due=100000 + i)))
        inbox.push(1, _event(1, due=1000))  # future due rejected (full)
        for seq in (2, 3, 4, 5):            # 2 applied, 2 dropped by cap
            inbox.push(1, _event(seq))
        _process_block(mixer)
        status = mixer.status()
        snapshot = telemetry.snapshot()
        self.assertEqual(status['events'], 2)
        self.assertEqual(status['dropped_events'], 2)
        self.assertEqual(status['timeline_pending'], 512)
        self.assertEqual(status['timeline_rejected_capacity'], 1)
        self.assertEqual(status['due_scheduler']['inbox_due_rejected'], 1)
        self.assertEqual(status['due_scheduler']['dropped'], 2)
        self.assertEqual(snapshot['inbox_due_rejected'], 1)
        self.assertEqual(snapshot['dropped_events'], 2)
        self.assertEqual(snapshot['due_events_late'], 0)
        self.assertEqual(mixer._dropped_events, 2)

    def test_engine_runtime_status_telemetry_matches_mixer_status(self):
        eng = _engine({'event_scheduler_enabled': True,
                       'latency_telemetry_enabled': True})
        with mock.patch('ds5.event_server.EventServer') as server_cls:
            server_cls.side_effect = _CaptureServer
            eng._start_event_server()
            try:
                mixer = eng._haptic_mixer
                inbox = eng._event_inbox
                self.assertTrue(eng._telemetry.enabled)

                def engine_block():
                    _process_block(mixer)
                    # Mirror Engine._process_block: advance the shared clock
                    # once after the mixer processed the block at start.
                    eng._sample_clock.advance(HOP)

                engine_block()  # idle block: 0 -> 480
                # Timeline late op: due 100 at start 480 -> late 380.
                self.assertTrue(mixer.schedule(1, _event(1, due=100)))
                engine_block()
                # Fill timeline capacity for the next block's inbox submission.
                for i in range(512):
                    self.assertTrue(mixer.schedule(
                        0, _event(2000 + i, due=200000 + i)))
                inbox.put(2, _event(2, due=5000))  # future due rejected
                inbox.put(3, _event(3, due=900))   # batch late: 60
                inbox.put(4, _event(4, due=960))   # on-time
                inbox.put(5, _event(5))            # cap drop
                engine_block()

                status = mixer.status()
                snapshot = eng.runtime_status().telemetry()
                self.assertEqual(set(snapshot), SNAPSHOT_KEYS | {'control'})
                self.assertEqual(snapshot.pop('control'), {
                    'mode': 'off',
                    'claims': [],
                    'foreign_write_conflicts': {},
                    'pending_unreleased': [],
                    'release_failures': [],
                })
                self.assertEqual(snapshot['schema'], 1)
                self.assertTrue(snapshot['enabled'])
                self.assertEqual(status['events'], 3)
                self.assertEqual(status['timeline_late'], 2)
                self.assertEqual(status['timeline_late_samples'], 440)
                self.assertEqual(status['due_scheduler']['late'], 2)
                self.assertEqual(status['due_scheduler']['late_samples'], 440)
                self.assertEqual(status['due_scheduler']['inbox_due_rejected'], 1)
                self.assertEqual(status['due_scheduler']['dropped'], 1)
                self.assertEqual(status['timeline_rejected_capacity'], 1)
                self.assertEqual(snapshot['due_events_late'], 2)
                due = snapshot['due_latency_samples']
                self.assertEqual(due['last'], 60.0)
                self.assertAlmostEqual(due['p50'], 220.0, places=6)
                self.assertAlmostEqual(due['p95'], 364.0, places=6)
                self.assertEqual(snapshot['inbox_due_rejected'], 1)
                self.assertEqual(snapshot['dropped_events'], 1)
                self.assertEqual(snapshot['inbox_due_rejected'],
                                 status['due_scheduler']['inbox_due_rejected'])
                self.assertEqual(snapshot['dropped_events'],
                                 status['due_scheduler']['dropped'])
                self.assertEqual(snapshot['due_events_late'],
                                 status['due_scheduler']['late'])
                self.assertEqual(snapshot, eng._telemetry.snapshot())
            finally:
                eng._stop_event_server()

    def test_disabled_telemetry_not_called_and_stays_zero_without_allocating(self):
        telemetry = LatencyTelemetry(enabled=False)
        mixer, inbox, _ = _make_mixer(telemetry, scheduler_enabled=True)
        with mock.patch.object(
                LatencyTelemetry, 'record_due') as record_due, \
                mock.patch.object(
                    LatencyTelemetry, 'record_scheduler') as record_scheduler:
            _process_block(mixer)  # idle block: 0 -> 480
            self.assertTrue(mixer.schedule(1, _event(1, due=100)))
            _process_block(mixer)  # timeline late path
            for i in range(512):
                self.assertTrue(mixer.schedule(
                    0, _event(1000 + i, due=200000 + i)))
            inbox.push(2, _event(2, due=5000))  # rejected future due
            inbox.push(3, _event(3, due=900))   # batch late
            inbox.push(4, _event(4))
            inbox.push(5, _event(5))
            inbox.push(6, _event(6))            # cap drop
            _process_block(mixer)
            self.assertEqual(record_due.call_count, 0)
            self.assertEqual(record_scheduler.call_count, 0)
        self.assertIsNone(telemetry._block_process_ring)
        self.assertIsNone(telemetry._due_ring)
        self.assertEqual(telemetry.snapshot(), default_snapshot(False))
        # Direct calls on a disabled collector are also no-ops and never
        # allocate the percentile rings.
        telemetry.record_due(10)
        telemetry.record_scheduler(inbox_due_rejected=3, dropped_events=4)
        self.assertIsNone(telemetry._block_process_ring)
        self.assertIsNone(telemetry._due_ring)
        self.assertEqual(telemetry.snapshot(), default_snapshot(False))

    def test_record_scheduler_accumulates_only_when_enabled(self):
        telemetry = LatencyTelemetry(enabled=False)
        telemetry.record_scheduler(inbox_due_rejected=2, dropped_events=3)
        self.assertEqual(telemetry.snapshot(), default_snapshot(False))
        telemetry.enabled = True
        telemetry.record_scheduler(inbox_due_rejected=2, dropped_events=3)
        telemetry.record_scheduler()
        snapshot = telemetry.snapshot()
        self.assertEqual(snapshot['inbox_due_rejected'], 2)
        self.assertEqual(snapshot['dropped_events'], 3)
        self.assertEqual(set(snapshot), SNAPSHOT_KEYS)
        self.assertEqual(telemetry.snapshot()['schema'], 1)


class ClockOriginIntegrationTests(unittest.TestCase):
    def test_engine_audio_reopen_keeps_clock_position_and_discards_pending(self):
        eng = _engine({'event_scheduler_enabled': True})
        eng.running.set()
        with mock.patch('ds5.event_server.EventServer') as server_cls:
            server_cls.side_effect = _CaptureServer
            eng._start_event_server()
        try:
            mixer = eng._haptic_mixer
            inbox = eng._event_inbox
            clock = eng._sample_clock
            clock.advance(4 * HOP)
            self.assertTrue(mixer.schedule(1, _event(1, due=5000)))
            inbox.put(2, _event(2))
            self.assertEqual(mixer.status()['timeline_pending'], 1)
            inbox_before = inbox.qsize()
            self.assertEqual(inbox_before, 1)

            out = _FakeOut()
            middle = _FakeAudioBackend(out)
            created = []

            class CaptureThread:
                def __init__(self, *args, **kwargs):
                    self.ident = None
                    self.kwargs = kwargs.get('kwargs', {})
                    created.append(self)

                def start(self):
                    pass

                def is_alive(self):
                    return False

                def join(self, timeout=None):
                    return None

            dev = types.SimpleNamespace(
                path='/dev/hidraw0', bus='usb', virtual=False)
            card = {'id': 'Controller', 'index': 4,
                    'device_path': '/sys/devices/usb/card4'}
            with mock.patch.object(engine_mod.threading, 'Thread',
                                   CaptureThread), \
                    mock.patch('ds5.audio.list_dualsense_cards',
                               return_value=[card]), \
                    mock.patch('ds5.audio_backend.select_backend',
                               return_value=middle):
                self.assertTrue(eng._open_audio(dev))
            self.assertEqual(len(created), 1)
            self.assertIs(created[0].kwargs['clock'], clock)
            self.assertIs(created[0].kwargs['mixer'], mixer)
            self.assertIs(eng._sample_clock, clock)
            self.assertEqual(clock.position, 4 * HOP)
            self.assertIs(mixer._clock, clock)
            status = mixer.status()
            self.assertEqual(status['sample_pos'], 4 * HOP)
            self.assertEqual(status['timeline_pending'], 0)
            self.assertEqual(status['timeline_cancelled'], 1)
            self.assertEqual(status['events'], 0)
            self.assertEqual(inbox.qsize(), 0)

            # Crossing the old due sample on the preserved clock fires nothing.
            for _ in range(8):
                _process_block(mixer)
                clock.advance(HOP)
            self.assertEqual(clock.position, 12 * HOP)
            self.assertGreater(clock.position, 5000)
            status = mixer.status()
            self.assertEqual(status['events'], 0)
            self.assertEqual(status['timeline_pending'], 0)

            # A new due is still interpreted against the preserved origin.
            self.assertTrue(mixer.schedule(
                3, _event(3, due=clock.position + 100)))
            _process_block(mixer)
            clock.advance(HOP)
            self.assertEqual(mixer.status()['events'], 1)
        finally:
            eng._stop_event_server()
            eng.running.clear()

    def test_engine_without_audio_does_not_advance_clock_and_discards_pending(self):
        eng = _engine({'event_scheduler_enabled': True})
        eng.running.set()
        with mock.patch('ds5.event_server.EventServer') as server_cls:
            server_cls.side_effect = _CaptureServer
            eng._start_event_server()
        try:
            eng._out = None
            eng.link = types.SimpleNamespace(
                battery=None, dev=None, stop=threading.Event())
            clock = eng._sample_clock
            clock.advance(123)
            mixer = eng._haptic_mixer
            inbox = eng._event_inbox
            self.assertTrue(mixer.schedule(1, _event(1, due=500)))
            inbox.put(2, _event(2))
            now = time.monotonic()
            eng._audio_retry_at = now + 1000
            eng._tap_check_at = now + 1000
            eng._vol_check_at = now + 1000
            with mock.patch.object(eng, '_apply_speaker'), \
                    mock.patch.object(eng, '_sync_mic'):
                eng._tick()
            self.assertIs(eng._sample_clock, clock)
            self.assertEqual(clock.position, 123)
            status = mixer.status()
            self.assertEqual(status['sample_pos'], 123)
            self.assertEqual(status['timeline_pending'], 0)
            self.assertEqual(status['timeline_cancelled'], 1)
            self.assertEqual(status['events'], 0)
            self.assertEqual(inbox.qsize(), 0)
        finally:
            eng._stop_event_server()
            eng.running.clear()

    def test_engine_stop_start_new_clock_invalidates_old_due(self):
        eng = _engine({'event_scheduler_enabled': True})

        class FakeThread:
            def __init__(self, *args, **kwargs):
                self.ident = None

            def start(self):
                pass

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        old_mixer = None
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                {'XDG_RUNTIME_DIR': tmp,
                                 'DUALSENSE_EVENT_PORT': '0'},
                                clear=False), \
                mock.patch.object(eng, '_capture_default_sink_baseline'), \
                mock.patch.object(engine_mod.threading, 'Thread', FakeThread):
            self.assertTrue(eng.start())
            try:
                old_clock = eng._sample_clock
                old_mixer = eng._haptic_mixer
                self.assertIsNotNone(old_mixer)
                self.assertTrue(old_mixer.schedule(1, _event(1, due=1000)))
                _process_block(old_mixer)
                self.assertEqual(old_mixer.status()['timeline_pending'], 1)
                self.assertEqual(old_clock.position, 0)

                eng.stop()
                self.assertEqual(old_mixer.status()['timeline_pending'], 0)
                self.assertFalse(old_mixer.synth.active())

                self.assertTrue(eng.start())
                new_clock = eng._sample_clock
                new_mixer = eng._haptic_mixer
                self.assertIsNot(new_clock, old_clock)
                self.assertIsNot(new_mixer, old_mixer)
                self.assertIs(new_mixer._clock, new_clock)
                self.assertEqual(new_clock.position, 0)
                self.assertEqual(new_mixer.status()['sample_pos'], 0)
                self.assertEqual(new_mixer.status()['timeline_pending'], 0)

                # Cross the old due=1000 on the fresh clock without firing it.
                for _ in range(3):
                    _process_block(new_mixer)
                    new_clock.advance(HOP)
                self.assertEqual(new_clock.position, 3 * HOP)
                self.assertGreater(new_clock.position, 1000)
                self.assertEqual(new_mixer.status()['events'], 0)

                # New due values use the new run's origin.
                self.assertTrue(new_mixer.schedule(
                    2, _event(2, due=new_clock.position + 100)))
                _process_block(new_mixer)
                new_clock.advance(HOP)
                self.assertEqual(new_mixer.status()['events'], 1)
            finally:
                eng.stop()
        self.assertIsNotNone(old_mixer)
        self.assertEqual(old_mixer.status()['timeline_pending'], 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
