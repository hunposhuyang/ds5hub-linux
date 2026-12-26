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
from ds5 import engine as engine_mod  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402
from ds5.event_proto import Event  # noqa: E402
from ds5.event_synth import HapticSynth  # noqa: E402
from ds5.event_server import EventInbox  # noqa: E402
from ds5.haptic_mixer import HapticMixer  # noqa: E402
from ds5.sample_clock import SampleClock  # noqa: E402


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


    # -- shared sample clock, audio tokens and per-block advance ----------
    def test_process_block_advances_shared_clock_once_per_path(self):
        eng = self._engine({'haptics_enabled': True})
        mixer = _FakeMixer()
        eng._haptic_mixer = mixer
        block = np.full((HOP, 2), 0.2, dtype=np.float32)

        self.assertEqual(eng._sample_clock.position, 0)
        eng._process_block(block)
        self.assertEqual(eng._sample_clock.position, HOP)
        self.assertTrue(mixer.calls[-1][2])

        # Disabled path: silent zeros, mixer enabled=False, clock +HOP.
        eng.config.set('haptics_enabled', False, save=False)
        dsp_calls = eng._engine.calls
        eng._process_block(block)
        self.assertEqual(eng._engine.calls, dsp_calls)
        self.assertEqual(eng._sample_clock.position, 2 * HOP)
        self.assertFalse(mixer.calls[-1][2])
        self.assertEqual(float(np.max(np.abs(eng._out.buf))), 0.0)

        # Calibration hold: silent zeros, mixer enabled=False, clock +HOP.
        eng.config.set('haptics_enabled', True, save=False)
        eng._calibration_hold = True
        eng._process_block(block)
        self.assertEqual(eng._sample_clock.position, 3 * HOP)
        self.assertEqual(eng._engine.calls, dsp_calls)
        self.assertFalse(mixer.calls[-1][2])
        self.assertEqual(float(np.max(np.abs(eng._out.buf))), 0.0)
        eng._calibration_hold = False

        # No mixer: DSP path still advances once.
        eng._haptic_mixer = None
        eng._process_block(block)
        self.assertEqual(eng._sample_clock.position, 4 * HOP)
        np.testing.assert_allclose(eng._out.buf[:, 2], 0.1,
                                   rtol=0, atol=1e-6)

        # Mixer exception: DSP fallback written, error recorded, cleanup
        # attempted, clock advances exactly once.
        bad_mixer = _FakeMixer()
        bad_mixer.error = RuntimeError('synth failed')
        eng._haptic_mixer = bad_mixer
        eng._process_block(block)
        self.assertEqual(eng._sample_clock.position, 5 * HOP)
        self.assertEqual(bad_mixer.discards, 1)
        self.assertIn('synth failed', eng.status['event_error'] or '')
        np.testing.assert_allclose(eng._out.buf[:, 2], 0.1,
                                   rtol=0, atol=1e-6)
        np.testing.assert_allclose(eng._out.buf[:, 3], 0.1,
                                   rtol=0, atol=1e-6)

    def test_process_block_disabled_ignores_polluting_mixer_output(self):
        eng = self._engine({'haptics_enabled': True})
        calls = []

        class PollutingMixer:
            def __init__(self):
                self.discards = 0

            def process(self, left, right, enabled=True):
                calls.append(enabled)
                if enabled:
                    return ((np.asarray(left) + 0.05).astype(np.float32),
                            (np.asarray(right) + 0.05).astype(np.float32))
                return (np.full(17, 0.9, dtype=np.float32),
                        np.full(17, 0.9, dtype=np.float32))

            def discard_pending(self):
                self.discards += 1

        mixer = PollutingMixer()
        eng._haptic_mixer = mixer
        block = np.full((HOP, 2), 0.4, dtype=np.float32)

        eng._calibration_hold = True
        eng._process_block(block)
        self.assertEqual(calls, [False])
        self.assertIsNotNone(eng._out.buf)
        self.assertEqual(eng._out.buf.shape, (HOP, 4))
        self.assertEqual(float(np.max(np.abs(eng._out.buf))), 0.0)
        self.assertEqual(eng._sample_clock.position, HOP)

        eng._calibration_hold = False
        eng.config.set('haptics_enabled', False, save=False)
        eng._process_block(block)
        self.assertEqual(calls, [False, False])
        self.assertEqual(eng._out.buf.shape, (HOP, 4))
        self.assertEqual(float(np.max(np.abs(eng._out.buf))), 0.0)
        self.assertEqual(eng._sample_clock.position, 2 * HOP)
        self.assertEqual(mixer.discards, 0)

    def test_process_block_disabled_or_hold_mixer_error_falls_back(self):
        eng = self._engine({'haptics_enabled': False})
        mixer = _FakeMixer()
        mixer.error = RuntimeError('off boom')
        eng._haptic_mixer = mixer
        block = np.full((HOP, 2), 0.5, dtype=np.float32)
        eng._process_block(block)
        self.assertEqual(eng._sample_clock.position, HOP)
        self.assertEqual(mixer.discards, 1)
        self.assertIn('off boom', eng.status['event_error'] or '')
        self.assertEqual(float(np.max(np.abs(eng._out.buf))), 0.0)

        eng.config.set('haptics_enabled', True, save=False)
        eng._calibration_hold = True
        mixer2 = _FakeMixer()
        mixer2.error = RuntimeError('hold boom')
        eng._haptic_mixer = mixer2
        eng._process_block(block)
        self.assertEqual(eng._sample_clock.position, 2 * HOP)
        self.assertEqual(mixer2.discards, 1)
        self.assertEqual(float(np.max(np.abs(eng._out.buf))), 0.0)

    def test_dsp_exception_cleans_up_advances_once_and_propagates(self):
        eng = self._engine({'haptics_enabled': True})

        class BadDsp:
            def process(self, left, right):
                raise RuntimeError('dsp exploded')

        eng._engine = BadDsp()
        mixer = _FakeMixer()
        eng._haptic_mixer = mixer
        eng._out = _FakeOut()
        block = np.full((HOP, 2), 0.2, dtype=np.float32)
        with self.assertRaises(RuntimeError) as ctx:
            eng._process_block(block)
        self.assertIn('dsp exploded', str(ctx.exception))
        self.assertEqual(eng._sample_clock.position, HOP)
        self.assertEqual(mixer.discards, 1)
        self.assertIsNone(eng._out.buf)

    def test_dsp_output_length_is_authoritative_not_input_length(self):
        eng = self._engine({'haptics_enabled': True})

        class HopDsp:
            def process(self, left, right):
                return (np.zeros(HOP, np.float32),
                        np.zeros(HOP, np.float32))

        eng._engine = HopDsp()
        eng._haptic_mixer = None
        short_block = np.full((100, 2), 0.4, dtype=np.float32)
        eng._process_block(short_block)
        self.assertEqual(eng._sample_clock.position, HOP)
        self.assertEqual(eng._out.buf.shape, (HOP, 4))

        # The real DSP also emits HOP output for arbitrary input lengths.
        from ds5.dsp import HapticEngine
        dsp = HapticEngine()
        for n in (0, 1, 100, 481, 960):
            with self.subTest(n=n):
                z = np.zeros(n, dtype=np.float32)
                wl, wr = dsp.process(z, z)
                self.assertEqual(wl.shape, (HOP,))
                self.assertEqual(wr.shape, (HOP,))

    def test_process_block_explicit_params_and_stale_token_no_side_effects(self):
        eng = self._engine({'haptics_enabled': True})
        mixer = _FakeMixer()
        eng._haptic_mixer = mixer
        block = np.full((HOP, 2), 0.2, dtype=np.float32)
        clock = SampleClock(48000)

        # Explicit mixer=None must not fall back to self._haptic_mixer, and
        # explicit clock is the only clock advanced.
        eng._process_block(
            block, token=eng._render_session.current_token(),
            clock=clock, mixer=None)
        self.assertEqual(mixer.calls, [])
        self.assertEqual(clock.position, HOP)
        self.assertEqual(eng._sample_clock.position, 0)
        self.assertIsNotNone(eng._out.buf)

        # Stale token: no clock, mixer, or output side effects.
        out_before = eng._out.buf
        eng._out = _FakeOut()
        stale_before = eng._render_session.stale_blocks
        eng._process_block(
            block, token=eng._render_session.current_token() + 7,
            clock=clock, mixer=None)
        self.assertEqual(clock.position, HOP)
        self.assertEqual(mixer.calls, [])
        self.assertIsNone(eng._out.buf)
        self.assertEqual(eng._render_session.stale_blocks, stale_before + 1)
        self.assertIsNot(out_before, None)

        # Direct legacy call (no explicit params) uses self instances and
        # skips token validation regardless of the current generation.
        eng._render_session.set_token(99)
        eng._process_block(block)
        self.assertEqual(len(mixer.calls), 1)
        self.assertEqual(eng._sample_clock.position, HOP)
        self.assertIsNotNone(eng._out.buf)

    def test_write_audio_token_validation(self):
        eng = self._engine({'haptics_enabled': True})
        out = _FakeOut()
        eng._out = out
        eng._render_session.set_token(3)
        wl = np.ones(HOP, dtype=np.float32)
        wr = np.ones(HOP, dtype=np.float32)
        stale_before = eng._render_session.stale_blocks
        eng._write_audio(wl, wr, token=2)
        self.assertIsNone(out.buf)
        self.assertEqual(eng._render_session.stale_blocks, stale_before + 1)
        eng._write_audio(wl, wr, token=3)
        self.assertIsNotNone(out.buf)
        out2 = _FakeOut()
        eng._out = out2
        eng._write_audio(wl, wr)  # legacy direct call: no token check
        self.assertIsNotNone(out2.buf)

    def test_overlapping_old_and_new_generation_blocks(self):
        eng = self._engine({'haptics_enabled': True})
        old_out = _FakeOut()
        new_out = _FakeOut()
        eng._out = old_out
        eng._render_session.set_token(1)
        clock = SampleClock(48000)
        inbox = EventInbox()
        inbox.put(1, Event(event='ui.tick', variant='move',
                           intensity=1.0, pan=0.0, seq=1))
        mixer = HapticMixer(inbox, clock=clock)
        block = np.full((HOP, 2), 0.2, dtype=np.float32)

        entered = threading.Event()
        release = threading.Event()
        calls = {'n': 0}

        class BlockingDsp:
            def process(self, left, right):
                calls['n'] += 1
                if calls['n'] == 1:
                    entered.set()
                    release.wait(2.0)
                return (left * 0.5).astype(np.float32), (right * 0.5).astype(np.float32)

        eng._engine = BlockingDsp()
        old_result = {}

        def old_worker():
            try:
                eng._process_block(block, token=1, clock=clock, mixer=mixer)
                old_result['ok'] = True
            except Exception as exc:  # pragma: no cover - failure detail
                old_result['error'] = exc

        old_thread = threading.Thread(target=old_worker, daemon=True)
        old_thread.start()
        self.assertTrue(entered.wait(1.0))

        # Publish a new generation/output while the old block is in flight.
        with eng._audio_io_lock:
            eng._render_session.set_token(2)
            eng._out = new_out

        new_result = {}

        def new_worker():
            try:
                eng._process_block(block, token=2, clock=clock, mixer=mixer)
                new_result['ok'] = True
            except Exception as exc:  # pragma: no cover - failure detail
                new_result['error'] = exc

        new_thread = threading.Thread(target=new_worker, daemon=True)
        new_thread.start()
        time.sleep(0.02)
        self.assertTrue(new_thread.is_alive())
        self.assertIsNone(new_out.buf)
        release.set()
        old_thread.join(2.0)
        new_thread.join(2.0)
        self.assertFalse(old_thread.is_alive())
        self.assertFalse(new_thread.is_alive())
        self.assertEqual(old_result, {'ok': True})
        self.assertEqual(new_result, {'ok': True})
        self.assertIsNone(old_out.buf)
        self.assertIsNotNone(new_out.buf)
        self.assertEqual(new_out.buf.shape, (HOP, 4))
        self.assertEqual(eng._render_session.stale_blocks, 1)
        # The in-flight old block was discarded after DSP before shared
        # mixer/clock advancement; only the new generation advanced the clock.
        self.assertEqual(clock.position, HOP)
        st = mixer.status()
        self.assertEqual(st['events'], 1)
        self.assertEqual(st['sample_pos'], HOP)
        self.assertEqual(mixer.synth.sample_pos, HOP)

    def test_start_rebuilds_clock_and_stop_clears_timeline(self):
        eng = self._engine()
        old_clock = eng._sample_clock
        old_clock.advance(123)

        class FakeThread:
            def __init__(self, *args, **kwargs):
                self.ident = None

            def start(self):
                pass

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        mixer = None
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                {'XDG_RUNTIME_DIR': tmp,
                                 'DUALSENSE_EVENT_PORT': '0'},
                                clear=False), \
                mock.patch.object(eng, '_capture_default_sink_baseline'), \
                mock.patch.object(engine_mod.threading, 'Thread', FakeThread):
            self.assertTrue(eng.start())
            try:
                self.assertIsNot(eng._sample_clock, old_clock)
                self.assertEqual(eng._sample_clock.position, 0)
                mixer = eng._haptic_mixer
                self.assertIsNotNone(mixer)
                self.assertIs(mixer._clock, eng._sample_clock)
                self.assertTrue(mixer.schedule(
                    1, Event(event='ui.tick', variant='move',
                             intensity=1.0, pan=0.0), due_sample=1000))
                self.assertEqual(mixer.status()['timeline_pending'], 1)
            finally:
                eng.stop()
        self.assertIsNotNone(mixer)
        self.assertEqual(mixer.status()['timeline_pending'], 0)
        self.assertFalse(mixer.synth.active())

    def test_audio_loop_accepts_explicit_token_clock_mixer_kwargs(self):
        eng = self._engine({'haptics_enabled': True})
        eng.running.set()
        out = _FakeOut()
        eng._out = out
        eng.link = types.SimpleNamespace(
            stop=threading.Event(), battery=None, dev=types.SimpleNamespace())
        clock = SampleClock(48000)
        token = eng._render_session.current_token()
        mixer = _FakeMixer()
        stop_event = threading.Event()
        eng._audio_stop = stop_event
        thread = threading.Thread(
            target=eng._audio_loop,
            kwargs={'stop_event': stop_event, 'token': token,
                    'clock': clock, 'mixer': mixer},
            daemon=True)
        thread.start()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and out.buf is None:
            time.sleep(0.005)
        stop_event.set()
        thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(out.buf)
        self.assertGreaterEqual(len(mixer.calls), 1)
        self.assertGreaterEqual(clock.position, HOP)
        self.assertEqual(clock.position % HOP, 0)
        eng.running.clear()


if __name__ == '__main__':
    unittest.main()
