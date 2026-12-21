"""Engine integration tests for the local haptic event layer."""
import json
import os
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

from ds5.config import Config  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402


class _FakeDsp:
    def __init__(self):
        self.calls = 0

    def process(self, left, right):
        self.calls += 1
        return (left * 0.5).astype(np.float32), (right * 0.5).astype(np.float32)


class _FakeOut:
    def __init__(self):
        self.buf = None

    def write_floats(self, frames):
        self.buf = np.array(frames, copy=True)


class _FakeMixer:
    def __init__(self):
        self.calls = []
        self.discards = 0
        self.clears = 0
        self.error = None
        self.output = None

    def process(self, left, right, enabled=True):
        self.calls.append((np.array(left, copy=True), np.array(right, copy=True), enabled))
        if self.error is not None:
            raise self.error
        if not enabled:
            return np.zeros_like(left), np.zeros_like(right)
        if self.output is not None:
            return self.output
        return ((np.asarray(left) + 0.05).astype(np.float32),
                (np.asarray(right) + 0.05).astype(np.float32))

    def discard_pending(self):
        self.discards += 1

    def clear(self):
        self.clears += 1


class EngineEventIntegrationTests(unittest.TestCase):
    def _engine(self, values=None):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump(values or {}, tmp)
            tmp.close()
            cfg = Config(tmp.name)
        finally:
            os.unlink(tmp.name)
        eng = Engine(cfg, manage_bridge=False)
        eng._engine = _FakeDsp()
        eng.link = types.SimpleNamespace()
        eng._out = _FakeOut()
        return eng

    def test_process_block_mixes_event_layer_and_respects_switch(self):
        eng = self._engine({'haptics_enabled': True})
        mixer = _FakeMixer()
        eng._haptic_mixer = mixer
        block = np.full((HOP, 2), 0.2, dtype=np.float32)

        eng._process_block(block)
        self.assertEqual(len(mixer.calls), 1)
        self.assertTrue(mixer.calls[0][2])
        self.assertEqual(float(np.min(mixer.calls[0][0])), np.float32(0.1))
        np.testing.assert_allclose(eng._out.buf[:, 2], 0.15, rtol=0, atol=1e-6)
        np.testing.assert_allclose(eng._out.buf[:, 3], 0.15, rtol=0, atol=1e-6)

        eng.config.set('haptics_enabled', False, save=False)
        dsp_calls = eng._engine.calls
        eng._process_block(block)
        self.assertEqual(eng._engine.calls, dsp_calls)
        self.assertEqual(len(mixer.calls), 2)
        self.assertFalse(mixer.calls[1][2])
        self.assertEqual(float(np.max(np.abs(eng._out.buf))), 0.0)

    def test_mixer_error_falls_back_to_audio_layer(self):
        eng = self._engine({'haptics_enabled': True})
        mixer = _FakeMixer()
        mixer.error = RuntimeError('synth failed')
        eng._haptic_mixer = mixer
        block = np.full((HOP, 2), 0.2, dtype=np.float32)

        eng._process_block(block)
        np.testing.assert_allclose(eng._out.buf[:, 2], 0.1, rtol=0, atol=1e-6)
        np.testing.assert_allclose(eng._out.buf[:, 3], 0.1, rtol=0, atol=1e-6)
        self.assertIn('synth failed', eng.status['event_error'] or '')

    def test_tick_discards_pending_events_without_output(self):
        eng = self._engine()
        eng.running.set()
        eng._out = None
        eng.link = types.SimpleNamespace(battery=None, stop=types.SimpleNamespace(is_set=lambda: False))
        mixer = _FakeMixer()
        eng._haptic_mixer = mixer
        now = time.monotonic()
        eng._audio_retry_at = now + 1000
        eng._tap_check_at = now + 1000
        eng._vol_check_at = now + 1000
        with mock.patch.object(eng, '_apply_speaker'), mock.patch.object(eng, '_sync_mic'):
            eng._tick()
        self.assertEqual(mixer.discards, 1)

    def test_run_with_no_device_discards_pending_events(self):
        eng = self._engine()
        eng.running.set()
        mixer = _FakeMixer()
        eng._haptic_mixer = mixer
        calls = []

        def pick(timeout):
            calls.append(timeout)
            eng.running.clear()
            return None

        with mock.patch.object(eng, '_pick_device', side_effect=pick):
            eng._run()
        self.assertEqual(len(calls), 1)
        self.assertEqual(mixer.discards, 1)

    def test_start_event_server_failure_is_not_retained(self):
        eng = self._engine()
        with mock.patch.dict(os.environ, {'DUALSENSE_EVENT_PORT': '0'}, clear=False), \
                mock.patch('ds5.event_server.EventServer.start', return_value=False), \
                mock.patch('ds5.event_server.EventServer.status',
                           return_value={'error': 'port busy'}):
            eng._start_event_server()
        self.assertIsNone(eng._event_server)
        self.assertIsNone(eng._haptic_mixer)
        self.assertIsNone(eng.status['event_port'])
        self.assertEqual(eng.status['event_error'], 'port busy')

    def test_start_and_stop_event_server_lifecycle(self):
        eng = self._engine()
        with mock.patch.dict(os.environ, {'DUALSENSE_EVENT_PORT': '0'}, clear=False):
            eng._start_event_server()
            try:
                self.assertIsNotNone(eng._event_server)
                self.assertIsNotNone(eng._haptic_mixer)
                port = eng.status['event_port']
                self.assertIsInstance(port, int)
                self.assertGreater(port, 0)
                server = eng._event_server
                eng._start_event_server()
                self.assertIs(eng._event_server, server)
            finally:
                eng._stop_event_server()
            self.assertIsNone(eng._event_server)
            self.assertIsNone(eng._haptic_mixer)
            self.assertIsNone(eng.status['event_port'])

    def test_stop_cleans_event_server_even_if_link_close_raises(self):
        eng = self._engine()
        eng.running.set()
        server = mock.Mock()
        eng._event_server = server
        eng.status['event_port'] = 4567

        class BadLink:
            def __init__(self):
                self.stop = threading.Event()
                self.sent = []

            def send_output(self, **fields):
                self.sent.append(fields)
                return True

            def close(self):
                raise OSError('link close boom')

        eng.link = BadLink()
        eng.stop()
        server.stop.assert_called_once_with()
        self.assertIsNone(eng._event_server)
        self.assertIsNone(eng._haptic_mixer)
        self.assertIsNone(eng.status['event_port'])
        self.assertIsNone(eng.link)
        self.assertIn('close boom', eng.status['error'] or '')


if __name__ == '__main__':
    unittest.main()
