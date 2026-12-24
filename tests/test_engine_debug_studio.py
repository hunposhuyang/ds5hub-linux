"""Engine integration tests for the haptic studio API, debug snapshot and calibration gate."""
from __future__ import annotations

import gc
import json
import os
import sys
import tempfile
import threading
import types
import unittest
import weakref
import zipfile
from pathlib import Path
from unittest import mock

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.config import Config  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402
from ds5.event_proto import Control, Event, Layer  # noqa: E402
from ds5.event_server import EventInbox  # noqa: E402
from ds5.haptic_mixer import HapticMixer  # noqa: E402
from ds5.sample_clock import SampleClock  # noqa: E402


class EngineStudioTests(unittest.TestCase):
    def _engine(self, values=None):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            import json
            json.dump(values or {}, tmp)
            tmp.close()
            cfg = Config(tmp.name)
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
        return Engine(cfg, manage_bridge=False)

    def test_studio_api_uses_session_zero(self):
        eng = self._engine()
        inbox = EventInbox()
        mixer = HapticMixer(inbox)
        eng._event_inbox = inbox
        eng._haptic_mixer = mixer
        self.assertTrue(eng.studio_event('weapon.fire', 'pistol', 0.8, 0.1))
        self.assertTrue(eng.studio_layer(
            'rain', event='ambience.weather', variant='rain',
            intensity=0.4, pan=-0.2, on=True))
        zl = np.zeros(480, dtype=np.float32)
        zr = np.zeros(480, dtype=np.float32)
        wl, wr = mixer.process(zl, zr, enabled=True)
        self.assertGreater(float(np.max(np.abs(wl))), 0.001)
        st = mixer.status()
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['layers'], 1)
        self.assertTrue(eng.studio_layer('rain', on=False))
        self.assertTrue(eng.studio_clear())
        hs = eng.haptic_status()
        self.assertIsNone(hs['port'])
        self.assertEqual(hs['mixer']['events'], 1)
        self.assertFalse(eng.studio_event('', 'x'))
        self.assertFalse(eng.studio_layer('', on=True))
        self.assertFalse(eng.studio_event('not.an.event'))
        self.assertFalse(eng.studio_event('weapon.fire', 'not-a-variant'))
        self.assertFalse(eng.studio_layer(
            'bad', event='ambience.weather', variant='not-a-variant', on=True))

    def test_studio_api_returns_false_without_event_server(self):
        eng = self._engine()
        self.assertFalse(eng.studio_event('weapon.fire'))
        self.assertFalse(eng.studio_clear())
        # No inbox returns False before validation/builder coercion, even for
        # inputs that would otherwise overflow or be rejected.
        self.assertFalse(eng.studio_event('no.event', 'bad', 10 ** 400))
        self.assertFalse(eng.studio_event('impact', intensity=10 ** 400))
        self.assertFalse(eng.studio_layer('', event='nope', on=True))
        self.assertFalse(eng.studio_layer('x', event='nope', on=False))
        hs = eng.haptic_status()
        self.assertIsNone(hs['mixer'])

    class _RecordingInbox:
        def __init__(self, exc=None):
            self.items = []
            self.exc = exc

        def put(self, session_id, command):
            if self.exc is not None:
                raise self.exc
            self.items.append((session_id, command))
            return True

    def test_studio_event_full_matrix_session_zero(self):
        eng = self._engine()
        inbox = self._RecordingInbox()
        eng._event_inbox = inbox
        self.assertTrue(eng.studio_event('weapon.fire'))
        self.assertEqual(inbox.items[-1],
                         (0, Event('weapon.fire', 'default', 1.0, 0.0)))
        cases = (
            (('impact', 'blunt', True, False),
             Event('impact', 'blunt', 1.0, 0.0)),
            (('impact', 'blunt', '0.5', '-0.25'),
             Event('impact', 'blunt', 0.5, -0.25)),
            (('impact', 'blunt', 'nan', 'inf'),
             Event('impact', 'blunt', 1.0, 1.0)),
            (('impact', 'blunt', '1e400', '-1e400'),
             Event('impact', 'blunt', 1.0, -1.0)),
            (('impact', 'blunt', '-1e400', '-1e400'),
             Event('impact', 'blunt', 0.0, -1.0)),
            (('impact', 'blunt', float('-inf'), float('-inf')),
             Event('impact', 'blunt', 0.0, -1.0)),
            (('impact', None, -5, 5),
             Event('impact', 'default', 0.0, 1.0)),
        )
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertTrue(eng.studio_event(*args))
                self.assertEqual(inbox.items[-1], (0, expected))
        # Invalid names return False before numeric coercion.
        before = len(inbox.items)
        for args, kwargs in (
            (('no.event',), {}),
            (('impact', 'bad'), {}),
            (('impact', 'bad'), {'intensity': 10 ** 400}),
            (('no.event', 'bad'), {'intensity': 10 ** 400}),
            (('impact',), {'intensity': None}),
            (('impact',), {'intensity': 'bad'}),
            (('impact',), {'pan': None}),
            (('impact',), {'pan': object()}),
            ((None,), {}),
            ((5,), {}),
        ):
            with self.subTest(args=args, kwargs=kwargs):
                self.assertFalse(eng.studio_event(*args, **kwargs))
        self.assertEqual(len(inbox.items), before)
        # Valid event + float(10**400) OverflowError escapes the engine.
        with self.assertRaises(OverflowError):
            eng.studio_event('impact', intensity=10 ** 400)
        with self.assertRaises(OverflowError):
            eng.studio_event('impact', pan=10 ** 400)
        self.assertEqual(len(inbox.items), before)

    def test_studio_layer_full_matrix_session_zero(self):
        eng = self._engine()
        inbox = self._RecordingInbox()
        eng._event_inbox = inbox
        self.assertTrue(eng.studio_layer(
            ' rain! ', event='ambience.weather', variant='rain',
            intensity=True, pan='-inf'))
        self.assertEqual(inbox.items[-1],
                         (0, Layer('rain', True, 'ambience.weather', 'rain',
                                   1.0, -1.0)))
        self.assertTrue(eng.studio_layer(
            'a' * 40, event='ambience.weather', variant='rain'))
        self.assertEqual(inbox.items[-1][1].id, 'a' * 32)
        self.assertTrue(eng.studio_layer(
            ' 手柄 / rain! ', event='ambience.weather', variant='rain'))
        self.assertEqual(inbox.items[-1][1].id, '手柄rain')
        self.assertTrue(eng.studio_layer(
            'x', event='ambience.weather', variant=None,
            intensity='nan', pan='1e400'))
        self.assertEqual(inbox.items[-1][1],
                         Layer('x', True, 'ambience.weather', 'default',
                               1.0, 1.0))
        # on=False ignores invalid event/variant/numeric fields completely.
        before = len(inbox.items)
        self.assertTrue(eng.studio_layer(
            ' off/id ', event='nope', variant='bad', intensity=10 ** 400,
            pan=object(), on=False))
        self.assertEqual(inbox.items[-1],
                         (0, Layer('offid', False, None, 'default', 0.0, 0.0)))
        before = len(inbox.items)
        # Empty sanitized ids and invalid live fields return False.
        for ident in ('', None, 0, '!!!', 5 * ' '):
            with self.subTest(ident=ident):
                self.assertFalse(eng.studio_layer(
                    ident, event='ambience.weather', on=True))
                self.assertFalse(eng.studio_layer(
                    ident, event='nope', on=False))
        for kwargs in (
            {'event': 'nope'}, {'event': None}, {'event': 0},
            {'event': 'ambience.weather', 'variant': 'bad'},
            {'event': 'ambience.weather', 'intensity': None},
            {'event': 'ambience.weather', 'intensity': 'bad'},
            {'event': 'ambience.weather', 'pan': None},
            {'event': 'ambience.weather', 'pan': object()},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(eng.studio_layer('x', on=True, **kwargs))
        self.assertEqual(len(inbox.items), before)
        for event, variant in (('nope', 'bad'), ('ambience.weather', 'bad')):
            with self.subTest(event=event, variant=variant):
                self.assertFalse(eng.studio_layer(
                    'x', event=event, variant=variant,
                    intensity=10 ** 400, on=True))
        with self.assertRaises(OverflowError):
            eng.studio_layer('x', event='ambience.weather',
                             intensity=10 ** 400)
        with self.assertRaises(OverflowError):
            eng.studio_layer('x', event='ambience.weather',
                             pan=10 ** 400)
        self.assertEqual(len(inbox.items), before)

    def test_studio_inbox_put_exceptions_and_clear(self):
        eng = self._engine()
        for exc in (TypeError('put type'), ValueError('put value')):
            with self.subTest(exc=type(exc).__name__):
                eng._event_inbox = self._RecordingInbox(exc)
                self.assertFalse(eng.studio_event('impact'))
                self.assertFalse(eng.studio_layer(
                    'x', event='ambience.weather', on=True))
                self.assertFalse(eng.studio_layer('x', on=False))
        for exc in (OverflowError('put overflow'), RuntimeError('other')):
            with self.subTest(exc=type(exc).__name__):
                eng._event_inbox = self._RecordingInbox(exc)
                with self.assertRaises(type(exc)):
                    eng.studio_event('impact')
                with self.assertRaises(type(exc)):
                    eng.studio_layer('x', event='ambience.weather', on=True)
        inbox = self._RecordingInbox()
        eng._event_inbox = inbox
        self.assertTrue(eng.studio_clear())
        self.assertEqual(inbox.items, [(0, Control('clear'))])

    def test_debug_snapshot_and_capture_helpers(self):
        eng = self._engine()
        snap = eng.debug_snapshot()
        for key in ('input', 'output', 'counters', 'rates', 'capture',
                    'device', 'bridge', 'audio', 'events', 'haptics',
                    'calibration'):
            self.assertIn(key, snap)
        self.assertFalse(snap['device']['connected'])
        self.assertFalse(snap['calibration']['available'])
        st = eng.start_capture(5.0)
        self.assertTrue(st['recording'])
        self.assertTrue(eng.capture_status()['recording'])
        raw = bytearray(64)
        raw[0] = 0x01
        eng._debug.record_input(bytes(raw), bus='usb')
        payload = eng.capture_payload()
        self.assertEqual(payload['count'], 1)
        eng.stop_capture()
        self.assertFalse(eng.capture_status()['recording'])
        eng.reset_debug_stats()
        self.assertEqual(eng.debug_snapshot()['counters']['in_packets'], 0)
        eng.clear_capture()

    def test_calibration_gate(self):
        eng = self._engine()
        self.assertEqual(eng.calibration_availability()['reason'], 'no_device')
        dev_usb = types.SimpleNamespace(
            bus='usb', virtual=False, is_edge=False, product=0x0CE6,
            uniq='aa:bb:cc:dd:ee:ff', path='/dev/hidrawX', name='DualSense')
        eng.link = types.SimpleNamespace(dev=dev_usb)
        avail = eng.calibration_availability()
        self.assertTrue(avail['available'])
        session = eng.create_calibration_session()
        self.assertIsNotNone(session)
        self.assertTrue(eng._calibration_hold)
        with self.assertRaises(Exception):
            eng.create_calibration_session()
        eng.release_calibration_session(session)
        self.assertFalse(eng._calibration_hold)
        self.assertIsNone(eng._calibration_session)

        for dev, reason in (
                (types.SimpleNamespace(bus='bt', virtual=False), 'bluetooth'),
                (types.SimpleNamespace(bus='usb', virtual=True), 'virtual')):
            eng.link = types.SimpleNamespace(dev=dev)
            self.assertEqual(eng.calibration_availability()['reason'], reason)
            with self.assertRaises(Exception) as ctx:
                eng.create_calibration_session()
            self.assertEqual(getattr(ctx.exception, 'code', None), reason)

    def test_calibration_hold_silences_output(self):
        eng = self._engine()

        class FakeDsp:
            def process(self, left, right):
                return (left * 0.5).astype(np.float32), (right * 0.5).astype(np.float32)

        class FakeOut:
            def __init__(self):
                self.buf = None

            def write_floats(self, frames):
                self.buf = np.array(frames, copy=True)

        eng._engine = FakeDsp()
        eng._out = FakeOut()
        block = np.full((480, 2), 0.4, dtype=np.float32)
        eng._process_block(block)
        self.assertGreater(float(np.max(np.abs(eng._out.buf[:, 2]))), 0.0)
        eng._calibration_hold = True
        eng._process_block(block)
        np.testing.assert_array_equal(eng._out.buf[:, 2], np.zeros(480))
        np.testing.assert_array_equal(eng._out.buf[:, 3], np.zeros(480))
        eng._calibration_hold = False
        eng._process_block(block)
        self.assertGreater(float(np.max(np.abs(eng._out.buf[:, 2]))), 0.0)

    def test_close_link_cancels_calibration_before_closing_device(self):
        eng = self._engine()
        order = []

        class Session:
            def close(self):
                order.append('session_close')

        link = types.SimpleNamespace(
            close=lambda: order.append('link_close'),
            send_output=lambda **kwargs: order.append('triggers_off'),
            error=None)
        eng.link = link
        eng._calibration_session = Session()
        eng._calibration_hold = True
        eng._close_link(link)
        self.assertEqual(order, ['session_close', 'triggers_off', 'link_close'])
        self.assertFalse(eng._calibration_hold)
        self.assertIsNone(eng.link)

    def test_profile_change_rebuilds_dsp_knobs(self):
        eng = self._engine({'haptics_enabled': True})
        eng._apply_live = None
        eng._make_dsp()
        self.assertIsNotNone(eng._engine)
        old = eng._engine
        self.assertEqual(old.output_gain, 1.0)
        eng.config.set('haptic_intensity', 1.25, save=False)
        eng.config.set('haptic_low_boost', 1.5, save=False)
        eng._maybe_refresh_dsp_profile()
        self.assertIsNot(eng._engine, old)
        self.assertEqual(eng._engine.output_gain, 1.25)
        self.assertGreater(eng._engine.profile['bands'][0][3], 9.0)
        # same signature is a no-op
        current = eng._engine
        eng._maybe_refresh_dsp_profile()
        self.assertIs(eng._engine, current)

    def test_haptic_status_and_debug_snapshot_expose_sample_pos(self):
        eng = self._engine()
        eng._sample_clock.advance(321)
        hs = eng.haptic_status()
        self.assertEqual(hs['sample_pos'], 321)
        self.assertIsInstance(hs['stale_blocks'], int)
        snap = eng.debug_snapshot()
        self.assertEqual(snap['events']['sample_pos'], 321)
        self.assertIsInstance(snap['events']['stale_blocks'], int)

        class FakeDsp:
            def process(self, left, right):
                return left, right

        eng._engine = FakeDsp()
        eng._out = types.SimpleNamespace(
            write_floats=lambda frames: None)
        block = np.zeros((HOP, 2), dtype=np.float32)
        eng._process_block(block)
        self.assertEqual(eng.haptic_status()['sample_pos'], 321 + HOP)
        self.assertEqual(eng.debug_snapshot()['events']['sample_pos'],
                         321 + HOP)

    def test_runtime_status_views_never_call_legacy_methods(self):
        eng = self._engine()
        legacy = {}
        for name in ('haptic_status', 'debug_snapshot', 'debug_input',
                     'calibration_availability'):
            fake = mock.Mock(side_effect=AssertionError(
                f'legacy {name} called'))
            setattr(eng, name, fake)
            legacy[name] = fake
        status = eng.runtime_status()
        status.overview()
        status.haptics()
        status.debug()
        status.live()
        status.input()
        status.calibration()
        for fake in legacy.values():
            fake.assert_not_called()

    def test_runtime_status_dynamic_binding_fresh_object_no_cycle(self):
        eng = self._engine({'haptics_enabled': True})
        first = eng.runtime_status()
        second = eng.runtime_status()
        self.assertIsNot(first, second)
        ref = weakref.ref(first)
        del first
        gc.collect()
        self.assertIsNone(ref())
        projection = second

        # Direct status mutations are visible through an older projection.
        eng.status['battery'] = 33
        eng.status['error'] = 'direct error'
        overview = projection.overview()
        self.assertEqual(overview['device']['battery'], 33)
        self.assertEqual(overview['health'], 'error')
        self.assertEqual(overview['error'], 'direct error')
        eng.status['error'] = None
        self.assertEqual(projection.overview()['health'], 'disconnected')

        # A restarted engine replaces the sample clock; projections follow.
        eng._sample_clock.advance(100)
        self.assertEqual(projection.haptics()['sample_pos'], 100)
        self.assertEqual(projection.debug()['events']['sample_pos'], 100)
        new_clock = SampleClock(48000)
        new_clock.advance(7)
        eng._sample_clock = new_clock
        self.assertEqual(projection.haptics()['sample_pos'], 7)
        self.assertEqual(projection.debug()['events']['sample_pos'], 7)

        eng._stale_blocks = 5
        self.assertEqual(projection.haptics()['stale_blocks'], 5)

        dev = types.SimpleNamespace(
            name='DualSense', path='/dev/hidraw2', bus='usb',
            virtual=False, is_edge=False, product=0x0CE6,
            uniq='aa:bb:cc:dd:ee:ff')
        eng.link = types.SimpleNamespace(dev=dev)
        overview = projection.overview()
        self.assertTrue(overview['device']['connected'])
        self.assertEqual(overview['device']['path'], '/dev/hidraw2')
        self.assertEqual(overview['device']['kind'], 'usb')
        self.assertNotIn('aa:bb:cc:dd:ee:ff', json.dumps(overview))
        self.assertTrue(projection.calibration()['available'])

        session = object()
        eng._calibration_session = session
        cal = projection.calibration()
        self.assertTrue(cal['available'])
        self.assertTrue(cal['session_active'])
        eng._calibration_session = None
        self.assertFalse(projection.calibration()['session_active'])

    def test_debug_snapshot_types_json_and_deep_copy(self):
        eng = self._engine()
        parsed = {
            'seq': 1,
            'sticks': {'lx': 128, 'ly': 128, 'rx': 128, 'ry': 128},
            'l2': 0, 'r2': 0, 'buttons': {}, 'dpad': 0,
            'touchpad': [], 'gyro': (1, 2, 3), 'accel': (4, 5, 6),
            'timestamp': 1, 'battery': 80, 'battery_raw': 5,
            'headphone': False, 'mic_detected': True, 'mute': False,
            'status2': 0,
        }
        eng._debug.record_input(bytes(64), parsed=parsed, bus='usb')
        snap = eng.debug_snapshot()
        self.assertIsInstance(snap['input']['gyro'], tuple)
        self.assertIsInstance(snap['input']['accel'], tuple)
        self.assertEqual(snap['input']['gyro'], (1, 2, 3))
        json.dumps(snap)
        self.assertEqual(set(snap), {
            'input', 'output', 'counters', 'rates', 'capture', 'time',
            'device', 'bridge', 'audio', 'events', 'haptics',
            'calibration'})
        snap['input']['sticks']['lx'] = 0
        snap['counters']['in_packets'] = 999
        self.assertEqual(eng.debug_snapshot()['input']['sticks']['lx'], 128)
        self.assertEqual(eng.debug_snapshot()['counters']['in_packets'], 1)

    def test_legacy_haptic_status_and_input_shapes_are_lightweight(self):
        eng = self._engine()
        eng._sample_clock.advance(77)
        eng._stale_blocks = 4
        hs = eng.haptic_status()
        self.assertEqual(set(hs), {
            'port', 'error', 'sample_pos', 'stale_blocks', 'server',
            'mixer'})
        self.assertEqual(hs['sample_pos'], 77)
        self.assertEqual(hs['stale_blocks'], 4)
        self.assertIsNone(hs['port'])
        self.assertIsNone(hs['server'])
        self.assertIsNone(hs['mixer'])

        ip = eng.debug_input()
        self.assertEqual(set(ip), {'input', 'device', 'time'})
        self.assertEqual(ip['device'], {'connected': False})
        self.assertIsNone(ip['input'])
        self.assertIsInstance(ip['time'], float)

        # The lightweight live/input paths never call the full snapshot.
        with mock.patch.object(
                eng._debug, 'snapshot',
                side_effect=AssertionError('full snapshot called')):
            self.assertIsNone(eng.debug_input()['input'])
            live = eng.runtime_status().live()
            self.assertIsNone(live['input'])
            self.assertEqual(set(live['device']), {'connected', 'battery'})

    def test_debug_snapshot_events_include_server_mixer_and_flattened_fields(
            self):
        eng = self._engine()
        inbox = EventInbox()
        mixer = HapticMixer(inbox)
        server = types.SimpleNamespace(status=lambda: {
            'running': True, 'port': 27832, 'clients': 1,
            'error': None, 'extra_server': 'keep'})
        eng._event_inbox = inbox
        eng._haptic_mixer = mixer
        eng._event_server = server
        self.assertTrue(eng.studio_event('weapon.fire', 'pistol', 0.8, 0.1))
        snap = eng.debug_snapshot()
        events = snap['events']
        self.assertEqual(events['server'], server.status())
        self.assertIn('mixer', events)
        mixer_status = mixer.status()
        self.assertEqual(events['events'], mixer_status['events'])
        self.assertEqual(events['layers'], mixer_status['layers'])
        self.assertEqual(events['dropped'], mixer_status['dropped_events'])
        self.assertAlmostEqual(events['duck'], mixer_status['duck'])
        self.assertEqual(events['latency_p50_ms'],
                         mixer_status['latency_p50_ms'])
        self.assertEqual(events['latency_p95_ms'],
                         mixer_status['latency_p95_ms'])
        self.assertIn('sample_pos', events)
        self.assertIn('stale_blocks', events)
        self.assertTrue(json.dumps(snap))

    def test_debug_snapshot_bridge_observation_and_fallback(self):
        eng = self._engine()

        class ObservedBridge:
            def __init__(self, metrics):
                self.metrics = metrics
                self.calls = []

            def observe(self, include_metrics=True):
                self.calls.append(include_metrics)
                return {
                    'running': True,
                    'error': None,
                    'metrics': self.metrics if include_metrics else {},
                    'mic': {'packets': 5, 'enabled': True,
                            'stream_active': True},
                }

        bridge = ObservedBridge({'stream_mode': 'full'})
        eng._bridge = bridge
        snap = eng.debug_snapshot()
        self.assertEqual(snap['bridge'], {'stream_mode': 'full'})
        self.assertEqual(bridge.calls, [True])
        overview = eng.runtime_status().overview()
        self.assertEqual(overview['bridge']['mic'], {
            'packets': 5, 'enabled': True, 'stream_active': True})
        self.assertEqual(bridge.calls, [True, False])

        empty = ObservedBridge({})
        eng._bridge = empty
        self.assertEqual(eng.debug_snapshot()['bridge'], {
            'stream_mode': None, 'packets_full': 0,
            'packets_haptics_only': 0, 'fallbacks': 0,
            'stream_errors': 0})

        class LegacyBridge:
            running = False
            error = None

            def debug_metrics(self):
                return {'legacy_partial': 7}

        eng._bridge = LegacyBridge()
        self.assertEqual(eng.debug_snapshot()['bridge'],
                         {'legacy_partial': 7})

    def test_calibration_projection_bridge_running_without_property_side_effect(
            self):
        from ds5.bridge import Bridge

        eng = self._engine()
        dev = types.SimpleNamespace(bus='usb', virtual=False)
        eng.link = types.SimpleNamespace(dev=dev)
        self.assertTrue(eng.calibration_availability()['available'])

        bridge = Bridge()
        backend = types.SimpleNamespace(
            stop=threading.Event(), error='bt link lost')
        backend.stop.set()
        bridge.backend = backend
        bridge._running = True
        eng._bridge = bridge
        result = eng.calibration_availability()
        self.assertTrue(result['available'])
        self.assertIsNone(result['reason'])
        # Projection observation never triggers Bridge.running's side effect.
        self.assertIsNone(bridge._error)

        backend.stop.clear()
        result = eng.calibration_availability()
        self.assertFalse(result['available'])
        self.assertEqual(result['reason'], 'bridge')
        self.assertEqual(result['message'], '蓝牙桥接运行中，请先改用 USB 直连')
        self.assertIsNone(bridge._error)

    def test_diagnostics_bundle_roundtrip_with_real_engine(self):
        eng = self._engine()
        eng.status.update(battery=64, audio=True, haptics=True)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch('ds5.diagnostics.collect_diagnostics',
                           side_effect=RuntimeError('skip diagnostics')):
            path = os.path.join(tmp, 'bundle.zip')
            out = eng.export_diagnostics_bundle(path)
            self.assertEqual(out, path)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with zipfile.ZipFile(path) as zf:
                names = set(zf.namelist())
                self.assertIn('summary.txt', names)
                self.assertIn('debug_snapshot.json', names)
                self.assertIn('config.json', names)
                snap = json.loads(
                    zf.read('debug_snapshot.json').decode('utf-8'))
                self.assertEqual(set(snap), {
                    'input', 'output', 'counters', 'rates', 'capture',
                    'time', 'device', 'bridge', 'audio', 'events',
                    'haptics', 'calibration'})
                self.assertEqual(snap['device']['battery'], 64)
                self.assertEqual(snap['haptics']['profile'],
                                 ['default', 1.0, 1.0, 1.0])
                self.assertEqual(snap['calibration']['reason'], 'no_device')
                self.assertIsInstance(snap['input'], (dict, type(None)))
                summary = zf.read('summary.txt').decode('utf-8')
                self.assertIn('DS5Hub Linux debug summary', summary)
                self.assertIn('battery: 64', summary)
                self.assertIn('counters:', summary)
                config = json.loads(
                    zf.read('config.json').decode('utf-8'))
                self.assertIsInstance(config, dict)



if __name__ == '__main__':
    unittest.main()
