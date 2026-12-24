"""Engine integration tests for the haptic studio API, debug snapshot and calibration gate."""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.config import Config  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402
from ds5.event_server import EventInbox  # noqa: E402
from ds5.haptic_mixer import HapticMixer  # noqa: E402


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
        hs = eng.haptic_status()
        self.assertIsNone(hs['mixer'])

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



if __name__ == '__main__':
    unittest.main()
