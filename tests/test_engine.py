"""Engine routing and monitor-tap tests (no hardware)."""
import fcntl
import json
import os
import stat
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

from ds5 import audio  # noqa: E402
from ds5.audio import MonitorTap, PwOut  # noqa: E402
from ds5.audio_routing import (  # noqa: E402
    BackendSinkCommands,
    WARNING_DUALSENSE,
)
from ds5.config import Config  # noqa: E402
from ds5 import engine as engine_mod  # noqa: E402
from ds5.engine import Engine, HOP, PadLink, _thread_alive  # noqa: E402


class _FakeDsp:
    def process(self, left, right):
        return (left * 0.5).astype(np.float32), (right * 0.5).astype(np.float32)


def _seed_baseline(eng, default_sink):
    class _Commands:
        def default_sink(self):
            return default_sink

        def list_sinks(self):
            return [default_sink] if default_sink else []

        def set_default_sink(self, name):
            return False

    eng._routing.capture_baseline(_Commands(), wait=True)


class _FakeOut:
    def __init__(self):
        self.buf = None

    def write_floats(self, frames):
        self.buf = np.array(frames, copy=True)

    def close(self):
        pass


class EngineRoutingTests(unittest.TestCase):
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

    def test_speaker_channels_stay_silent_with_legacy_speaker_mode(self):
        eng = self._engine({'speaker_mode': '全部游戏声', 'haptics_enabled': True})
        self.assertIsNone(eng.config.get('speaker_mode'))
        block = np.full((HOP, 2), 0.4, dtype=np.float32)
        eng._process_block(block)
        buf = eng._out.buf
        self.assertIsNotNone(buf)
        self.assertEqual(buf.shape, (HOP, 4))
        np.testing.assert_array_equal(buf[:, 0], np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(buf[:, 1], np.zeros(HOP, dtype=np.float32))
        self.assertGreater(float(np.max(np.abs(buf[:, 2]))), 0.0)
        self.assertGreater(float(np.max(np.abs(buf[:, 3]))), 0.0)

    def test_dsp_receives_only_front_channels_from_four_channel_monitor(self):
        class RecordingDsp:
            def __init__(self):
                self.calls = []

            def process(self, left, right):
                self.calls.append((np.array(left, copy=True),
                                   np.array(right, copy=True)))
                return left, right

        eng = self._engine({'haptics_enabled': True})
        dsp = RecordingDsp()
        eng._engine = dsp
        block = np.zeros((HOP, 4), dtype=np.float32)
        block[:, 0] = 0.25
        block[:, 1] = -0.5
        block[:, 2] = 0.9
        block[:, 3] = -0.99
        eng._process_block(block)
        left, right = dsp.calls[0]
        np.testing.assert_allclose(left, 0.25, rtol=0, atol=0)
        np.testing.assert_allclose(right, -0.5, rtol=0, atol=0)
        # The large rear-channel injection never reaches the DSP or output.
        np.testing.assert_allclose(eng._out.buf[:, 2], 0.25, rtol=0, atol=1e-6)
        np.testing.assert_allclose(eng._out.buf[:, 3], -0.5, rtol=0, atol=1e-6)

    def test_legacy_config_key_is_ignored_on_load(self):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump({'speaker_mode': '全部游戏声', 'speaker_enabled': False}, tmp)
            tmp.close()
            cfg = Config(tmp.name)
        finally:
            os.unlink(tmp.name)
        self.assertIsNone(cfg.get('speaker_mode'))
        self.assertFalse(cfg.get('speaker_enabled'))


class FakeLink:
    def __init__(self, order=None):
        self.stop = threading.Event()
        self.sent = []
        self.closed = False
        self.order = order if order is not None else []
        self.dev = types.SimpleNamespace(path='/dev/hidraw0', bus='usb', virtual=True)

    def send_output(self, **fields):
        self.sent.append(fields)
        return True

    def close(self):
        self.closed = True
        self.stop.set()
        self.order.append('link.close')


class FakeMic:
    def __init__(self, order=None, active=True):
        self.stopped = False
        self.order = order if order is not None else []
        self.active = active

    def stop(self):
        self.stopped = True
        self.order.append('mic.stop')

    def status(self):
        return {'active': self.active}

    def denoise(self):
        return types.SimpleNamespace(set_strength=lambda v: None)


class FakeBridge:
    instances = []

    def __init__(self, order=None, start_result=True, start_error=None):
        self.order = order if order is not None else []
        self.start_result = start_result
        self.start_error = start_error
        self.started = 0
        self.stop_calls = 0
        self.running = False
        self.backend = None
        self.error = None
        self.port = 3240
        FakeBridge.instances.append(self)

    def start(self):
        self.started += 1
        if self.start_result:
            self.running = True
        else:
            self.error = self.start_error or 'bridge start failed'
        return self.start_result

    def stop(self):
        self.stop_calls += 1
        self.order.append('bridge.stop')
        self.running = False

    def observe(self, include_metrics=True):
        backend = self.backend
        metrics = {}
        if include_metrics and backend is not None:
            getter = getattr(backend, 'debug_metrics', None)
            if callable(getter):
                try:
                    value = getter()
                    if isinstance(value, dict):
                        metrics = value
                except Exception:
                    metrics = {}
        mic = None
        if backend is not None:
            getter = getattr(backend, 'mic_summary', None)
            if callable(getter):
                try:
                    value = getter()
                    if isinstance(value, dict):
                        mic = dict(value)
                except Exception:
                    mic = None
        return {
            'running': bool(self.running),
            'backend_present': backend is not None,
            'mic_status_available': bool(
                backend is not None
                and callable(getattr(backend, 'mic_status', None))),
            'error': self.error,
            'driver_state': getattr(self, 'driver_state', None),
            'driver_error': getattr(self, 'driver_error', None),
            'cleanup_errors': list(
                getattr(self, 'cleanup_errors', None) or []),
            'metrics': metrics,
            'mic': mic,
        }

    def mic_status(self):
        backend = self.backend
        if backend is None:
            return None
        getter = getattr(backend, 'mic_status', None)
        if not callable(getter):
            return None
        return getter()

    def mic_summary(self):
        backend = self.backend
        if backend is None:
            return None
        getter = getattr(backend, 'mic_summary', None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception:
            return None
        return dict(value) if isinstance(value, dict) else None


class EngineStopAndFallbackTests(unittest.TestCase):
    def _config(self, values=None):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump(values or {}, tmp)
            tmp.close()
            return Config(tmp.name)
        finally:
            os.unlink(tmp.name)

    def test_speaker_fields_zeroes_headphone_when_disabled(self):
        eng = Engine(self._config({'speaker_enabled': False, 'speaker_volume': 70}),
                     manage_bridge=False)
        fields = eng._speaker_fields()
        self.assertEqual(fields['speaker_volume'], 0)
        self.assertEqual(fields['headphone_volume'], 0)
        eng2 = Engine(self._config({'speaker_enabled': True, 'speaker_volume': 70}),
                      manage_bridge=False)
        fields2 = eng2._speaker_fields()
        self.assertEqual(fields2['speaker_volume'], 70)
        self.assertEqual(fields2['headphone_volume'], 89)
        self.assertEqual(fields2['audio_control'], 3 << 4)
        eng3 = Engine(self._config({
            'speaker_enabled': True,
            'speaker_volume': 100,
            'speaker_output': '耳机',
            'speaker_preamp': 7,
        }), manage_bridge=False)
        fields3 = eng3._speaker_fields()
        self.assertEqual(fields3['speaker_volume'], 100)
        self.assertEqual(fields3['headphone_volume'], 0x7F)
        self.assertEqual(fields3['audio_control'], 0)
        self.assertEqual(fields3['audio_control2'], 7)

    def test_start_refuses_and_closes_fd_when_flock_fails_with_oserror(self):
        eng = Engine(self._config({'mic_denoise': False}), manage_bridge=False)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp},
                                 clear=False), \
                mock.patch.object(engine_mod.os, 'open', return_value=123) as open_mock, \
                mock.patch.object(engine_mod.os, 'close') as close_mock, \
                mock.patch.object(engine_mod.fcntl, 'flock',
                                  side_effect=OSError('flock unavailable')):
            self.assertFalse(eng.start())
        open_mock.assert_called_once()
        close_mock.assert_called_once_with(123)
        self.assertIsNone(eng._lock_fd)
        self.assertFalse(eng.running.is_set())
        self.assertIn('flock unavailable', eng.status['error'] or '')
        self.assertIsNone(eng._run_thread)

    def test_stop_joins_run_and_audio_before_teardown_and_blocks_rebuild(self):
        class OrderEngine(Engine):
            def __init__(self, config):
                super().__init__(config, manage_bridge=False)
                self.order = []

            def _teardown_pipeline(self):
                self.order.append('teardown')
                super()._teardown_pipeline()

        eng = OrderEngine(self._config({'mic_denoise': False}))
        eng.running.set()
        link = FakeLink(eng.order)
        eng.link = link

        def run_waiter():
            while eng.running.is_set():
                time.sleep(0.001)
            time.sleep(0.02)
            eng.order.append('run.exit')

        def audio_waiter():
            while eng.running.is_set():
                time.sleep(0.001)
            time.sleep(0.02)
            eng.order.append('audio.exit')

        run_thread = threading.Thread(target=run_waiter, daemon=True)
        audio_thread = threading.Thread(target=audio_waiter, daemon=True)
        run_thread.start()
        audio_thread.start()
        eng._run_thread = run_thread
        eng._audio_thread = audio_thread

        eng.stop()
        self.assertFalse(run_thread.is_alive())
        self.assertFalse(audio_thread.is_alive())
        self.assertEqual(set(eng.order[:2]), {'run.exit', 'audio.exit'})
        self.assertEqual(eng.order[2], 'teardown')
        self.assertIsNone(eng._run_thread)
        self.assertFalse(eng._audio_thread)
        self.assertIsNone(eng.link)
        self.assertTrue(link.closed)

        # With running cleared, pipeline setup and audio open must not recreate work.
        dev = types.SimpleNamespace(path='/dev/hidraw0', bus='usb', virtual=True)
        self.assertFalse(eng._open_audio(dev))
        self.assertIsNone(eng._out)
        self.assertIsNone(eng._audio_thread)
        eng._sync_mic()
        self.assertIsNone(eng._mic)

    def test_stop_closes_trigger_mic_link_before_bridge_and_joins_threads(self):
        eng = Engine(self._config({'mic_denoise': False}), manage_bridge=True)
        order = []
        eng.running.set()
        link = FakeLink(order)
        mic = FakeMic(order)
        bridge_ = FakeBridge(order)
        eng.link = link
        eng._mic = mic
        eng._out = types.SimpleNamespace(close=lambda: order.append('out.close'))
        eng._monitor_session.swap_tap(None)
        eng._bridge_lifecycle.set_current(bridge_)
        threads = []

        def waiter():
            while eng.running.is_set():
                time.sleep(0.005)

        for attr in ('_run_thread', '_bridge_thread', '_audio_thread'):
            t = threading.Thread(target=waiter, daemon=True)
            t.start()
            setattr(eng, attr, t)
            threads.append(t)
        eng.stop()
        self.assertFalse(eng.running.is_set())
        self.assertIn('mic.stop', order)
        self.assertIn('link.close', order)
        self.assertIn('bridge.stop', order)
        self.assertLess(order.index('mic.stop'), order.index('bridge.stop'))
        self.assertLess(order.index('link.close'), order.index('bridge.stop'))
        self.assertTrue(any('right_effect' in f and 'left_effect' in f for f in link.sent))
        for t in threads:
            self.assertFalse(t.is_alive())

    def test_stop_waits_for_inflight_bridge_start_and_tears_it_down(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        started = threading.Event()
        release = threading.Event()

        class BlockingBridge:
            def __init__(self):
                self.running = False
                self.error = None
                self.stop_calls = 0

            def start(self):
                self.started_at = time.monotonic()
                started.set()
                release.wait(2.0)
                self.running = True
                return True

            def stop(self):
                self.stop_calls += 1
                self.running = False

        bridge_ = BlockingBridge()
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[]), \
                mock.patch.object(engine_mod, 'find_device', return_value=raw), \
                mock.patch('ds5.bridge.Bridge', return_value=bridge_):
            step_thread = threading.Thread(target=eng._bridge_step, daemon=True)
            step_thread.start()
            self.assertTrue(started.wait(1.0))
            stop_thread = threading.Thread(target=eng.stop, daemon=True)
            stop_thread.start()
            time.sleep(0.05)
            self.assertTrue(stop_thread.is_alive(),
                            'stop returned while bridge start was in flight')
            release.set()
            step_thread.join(2.0)
            stop_thread.join(2.0)
        self.assertFalse(step_thread.is_alive())
        self.assertFalse(stop_thread.is_alive())
        self.assertGreaterEqual(bridge_.stop_calls, 1)
        self.assertFalse(bridge_.running)
        self.assertIsNone(eng._bridge_lifecycle.current())
        self.assertEqual(eng.status['bridge'], 'off')

    def test_bridge_step_after_stop_does_not_start_bridge(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[]), \
                mock.patch.object(engine_mod, 'find_device', return_value=raw), \
                mock.patch('ds5.bridge.Bridge') as bridge_cls:
            eng._bridge_step()
        bridge_cls.assert_not_called()
        self.assertIsNone(eng._bridge_lifecycle.current())

    def test_stop_reports_bridge_error_from_stop_failure(self):
        eng = Engine(self._config({'mic_denoise': False}), manage_bridge=True)
        eng.running.set()
        order = []

        class ErrorBridge:
            error = None

            def stop(self):
                order.append('stop')
                raise RuntimeError('bridge stop boom')

        eng._bridge_lifecycle.set_current(ErrorBridge())
        eng.stop()
        self.assertIsNone(eng._bridge_lifecycle.current())
        self.assertEqual(eng.status['bridge'], 'off')
        self.assertIn('bridge stop boom', eng.status['bridge_error'] or '')
        self.assertEqual(order, ['stop'])

    def test_stop_keeps_cleanup_and_driver_diagnostics_in_status(self):
        eng = Engine(self._config({'mic_denoise': False}), manage_bridge=True)
        eng.running.set()

        class CleanupErrorBridge:
            error = ('start failed; 恢复 playstation 驱动失败: 权限不足')
            driver_state = 'restore_failed'
            driver_error = '恢复 playstation 驱动失败: 权限不足'
            cleanup_errors = ['恢复 playstation 驱动失败: 权限不足']

            def stop(self):
                pass

        eng._bridge_lifecycle.set_current(CleanupErrorBridge())
        eng.stop()
        self.assertEqual(eng.status['bridge'], 'off')
        self.assertIn('start failed', eng.status['bridge_error'] or '')
        self.assertIn('playstation', eng.status['bridge_error'] or '')
        self.assertEqual(eng.status['bridge_driver_state'], 'restore_failed')
        self.assertIn('playstation',
                      eng.status['bridge_driver_error'] or '')
        self.assertEqual(eng.status['bridge_cleanup_errors'],
                         ['恢复 playstation 驱动失败: 权限不足'])

    def test_failed_bridge_cleanup_is_retained_and_retried(self):
        eng = Engine(self._config({'mic_denoise': False}), manage_bridge=True)
        eng.running.set()

        class CleanupRetryBridge:
            error = 'cleanup failed'
            driver_state = 'restore_failed'
            driver_error = 'restore failed'
            cleanup_errors = ['restore failed']
            hidden_modes = {'/dev/input/event9': 0o600}
            running = True

            def __init__(self):
                self.stop_calls = 0

            def stop(self):
                self.stop_calls += 1
                self.running = False
                if self.stop_calls >= 2:
                    self.error = None
                    self.driver_state = 'restored'
                    self.driver_error = None
                    self.cleanup_errors = []
                    self.hidden_modes = {}

        bridge = CleanupRetryBridge()
        lifecycle = eng._bridge_lifecycle
        eng._bridge_lifecycle.set_current(bridge)
        lifecycle.stop()
        self.assertEqual(bridge.stop_calls, 1)
        self.assertIs(lifecycle.cleanup_retry, bridge)
        self.assertEqual(eng.status['bridge_driver_state'], 'restore_failed')
        self.assertGreater(lifecycle.cleanup_retry_at, 0.0)
        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=[]), \
                mock.patch.object(engine_mod, 'find_device',
                                  return_value=None):
            # Backoff defers the retry until the scheduled time.
            eng._bridge_step()
            self.assertEqual(bridge.stop_calls, 1)
            lifecycle.retry_cleanup_now()
        self.assertEqual(bridge.stop_calls, 2)
        self.assertIsNone(lifecycle.cleanup_retry)
        self.assertEqual(eng.status['bridge_driver_state'], 'restored')
        self.assertEqual(eng.status['bridge_cleanup_errors'], [])

    def test_bridge_cleanup_retry_blocks_new_bridge_start(self):
        eng = Engine(self._config({'mic_denoise': False}), manage_bridge=True)
        eng.running.set()

        class StuckCleanupBridge:
            error = 'cleanup failed'
            driver_state = 'restore_failed'
            driver_error = 'restore failed'
            cleanup_errors = ['restore failed']
            hidden_modes = {'/dev/input/event9': 0o600}
            running = True

            def stop(self):
                self.running = False

        bridge = StuckCleanupBridge()
        lifecycle = eng._bridge_lifecycle
        eng._bridge_lifecycle.set_current(bridge)
        lifecycle.stop()
        self.assertIs(lifecycle.cleanup_retry, bridge)
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=[]), \
                mock.patch.object(engine_mod, 'find_device', return_value=raw), \
                mock.patch('ds5.bridge.Bridge',
                           side_effect=AssertionError('must not start')):
            eng._bridge_step()
        self.assertIs(lifecycle.cleanup_retry, bridge)
        self.assertIsNone(eng._bridge_lifecycle.current())

    def test_bridge_start_failure_merges_original_and_cleanup_errors(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')

        class FailingBridge(FakeBridge):
            def __init__(self):
                super().__init__(start_result=False,
                                 start_error='original start failure')
                self.driver_state = 'restore_failed'
                self.driver_error = '恢复 playstation 驱动失败: denied'
                self.cleanup_errors = ['恢复 playstation 驱动失败: denied']

            def start(self):
                self.started += 1
                self.error = ('original start failure; '
                              '恢复 playstation 驱动失败: denied')
                return False

        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[]), \
                mock.patch.object(engine_mod, 'find_device', return_value=raw), \
                mock.patch('ds5.bridge.Bridge', side_effect=lambda: FailingBridge()):
            eng._bridge_step()
        self.assertEqual(eng.status['bridge'], 'error')
        err = eng.status['bridge_error'] or ''
        self.assertIn('original start failure', err)
        self.assertIn('playstation', err)
        self.assertEqual(eng.status['bridge_driver_state'], 'restore_failed')
        self.assertIn('playstation',
                      eng.status['bridge_driver_error'] or '')
        self.assertTrue(any('playstation' in e
                            for e in eng.status['bridge_cleanup_errors']))
        self.assertIsNone(eng._bridge_lifecycle.current())

    def test_pick_device_bt_uses_virtual_usb_when_bridge_running(self):
        eng = Engine(self._config({'connection': 'bt'}), manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        virt = types.SimpleNamespace(bus='usb', virtual=True, path='/dev/virt')
        bridge_ = FakeBridge()
        bridge_.running = True
        eng._bridge_lifecycle.set_current(bridge_)
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[raw, virt]):
            pick = eng._pick_device(timeout=0.5)
        self.assertIs(pick, virt)

    def test_pick_device_bt_uses_raw_when_bridge_not_running(self):
        eng = Engine(self._config({'connection': 'bt'}), manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        eng._bridge_lifecycle.set_current(None)
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[raw]):
            pick = eng._pick_device(timeout=0.5)
        self.assertIs(pick, raw)

    def test_pick_device_auto_falls_back_to_raw_bt_after_bridge_failure(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        eng._bridge_lifecycle.set_current(None)
        eng.status['bridge'] = 'error'
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[raw]):
            pick = eng._pick_device(timeout=0.5)
        self.assertIs(pick, raw)

    def test_pick_device_auto_prefers_virtual_when_bridge_running(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        virt = types.SimpleNamespace(bus='usb', virtual=True, path='/dev/virt')
        bridge_ = FakeBridge()
        bridge_.running = True
        eng._bridge_lifecycle.set_current(bridge_)
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[raw, virt]):
            pick = eng._pick_device(timeout=0.5)
        self.assertIs(pick, virt)

    def test_bridge_step_rebuilds_when_backend_died(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        dead = types.SimpleNamespace(running=False, error='bt link lost', stop_calls=0)
        def dead_stop():
            dead.stop_calls += 1
        dead.stop = dead_stop
        eng._bridge_lifecycle.set_current(dead)
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        new_bridge = FakeBridge()
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[]), \
                mock.patch.object(engine_mod, 'find_device', return_value=raw), \
                mock.patch('ds5.bridge.Bridge', return_value=new_bridge):
            eng._bridge_step()
        self.assertEqual(dead.stop_calls, 1)
        self.assertIs(eng._bridge_lifecycle.current(), new_bridge)
        self.assertEqual(new_bridge.started, 1)
        self.assertEqual(eng.status['bridge'], 'running')
        self.assertIsNone(eng.status['bridge_error'])

    def test_bridge_step_does_not_stop_running_bridge_when_bt_not_enumerated(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        running = FakeBridge()
        running.running = True
        eng._bridge_lifecycle.set_current(running)
        eng.status['bridge'] = 'running'
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[]), \
                mock.patch.object(engine_mod, 'find_device', return_value=None):
            eng._bridge_step()
        self.assertEqual(running.stop_calls, 0)
        self.assertIs(eng._bridge_lifecycle.current(), running)
        self.assertEqual(eng.status['bridge'], 'running')

    def test_bridge_start_failure_reports_error_and_allows_raw_bt_pick(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        failing = []
        def make_bridge():
            b = FakeBridge(start_result=False, start_error='permission denied')
            failing.append(b)
            return b
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[]), \
                mock.patch.object(engine_mod, 'find_device', return_value=raw), \
                mock.patch('ds5.bridge.Bridge', side_effect=make_bridge):
            eng._bridge_step()
        self.assertEqual(eng.status['bridge'], 'error')
        self.assertIn('permission denied', eng.status['bridge_error'])
        self.assertIsNone(eng._bridge_lifecycle.current())
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[raw]):
            pick = eng._pick_device(timeout=0.5)
        self.assertIs(pick, raw)

    def test_should_switch_raw_bt_link_to_virtual_after_bridge_recovers(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        virt = types.SimpleNamespace(bus='usb', virtual=True, path='/dev/virt')
        bridge_ = FakeBridge()
        bridge_.running = True
        eng._bridge_lifecycle.set_current(bridge_)
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[raw, virt]):
            self.assertTrue(eng._should_switch_to_virtual(raw))
            self.assertFalse(eng._should_switch_to_virtual(virt))

    def test_teardown_signals_audio_stop_and_joins_quickly(self):
        eng = Engine(self._config({'mic_denoise': False}), manage_bridge=False)
        eng.running.set()
        eng._engine = _FakeDsp()
        link = FakeLink()
        eng.link = link
        eng._out = _FakeOut()
        stop_event = threading.Event()
        eng._audio_stop = stop_event
        thread = threading.Thread(
            target=eng._audio_loop, kwargs={'stop_event': stop_event},
            daemon=True)
        eng._audio_thread = thread
        thread.start()
        time.sleep(0.03)
        self.assertTrue(thread.is_alive())
        started = time.monotonic()
        eng._teardown_pipeline()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5)
        self.assertTrue(stop_event.is_set())
        self.assertFalse(thread.is_alive())
        self.assertIsNone(eng._audio_thread)

    def test_tick_records_ensure_target_error_and_drops_output(self):
        eng = Engine(self._config({'mic_denoise': False}), manage_bridge=False)
        eng.running.set()
        eng.link = FakeLink()
        eng.link.battery = None
        closed = []
        out = types.SimpleNamespace(
            ensure_target=mock.Mock(side_effect=RuntimeError('pw-cat gone')),
            close=lambda: closed.append(True),
            is_open=True,
        )
        eng._out = out
        eng._using_pw = True
        eng._tap_check_at = 0.0
        eng._vol_check_at = time.monotonic() + 1000
        with mock.patch('ds5.audio.pactl_default_sink', return_value=None):
            eng._tick()
        self.assertIsNone(eng._out)
        self.assertTrue(closed)
        self.assertIn('pw-cat gone', eng.status['error'] or '')

    def test_bridge_step_owned_uses_observe_error_text_exactly(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()

        class DeadBridge:
            running = False
            error = None
            detach_error = None
            driver_state = None
            driver_error = None
            cleanup_errors = []
            hidden_modes = {}

            def observe(self, include_metrics=True):
                return {
                    'running': False,
                    'backend_present': True,
                    'mic_status_available': True,
                    'error': 'observed exact bridge error',
                    'driver_state': None,
                    'driver_error': None,
                    'cleanup_errors': [],
                    'metrics': {},
                    'mic': None,
                }

            def stop(self):
                self.running = False

        eng._bridge_lifecycle.set_current(DeadBridge())
        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=[]), \
                mock.patch.object(engine_mod, 'find_device',
                                  return_value=None):
            eng._bridge_step()
        self.assertIsNone(eng._bridge_lifecycle.current())
        self.assertEqual(eng.status['bridge'], 'error')
        self.assertEqual(eng.status['bridge_error'],
                         'observed exact bridge error')

    def test_bridge_start_stop_race_observes_error_without_state_lock(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        created = []

        class RaceBridge:
            def __init__(self):
                self.running = False
                self.error = None
                self.stop_calls = 0
                self.observe_lock_free = None
                created.append(self)

            def start(self):
                # Simulate stop() clearing running while start() is in flight.
                eng.running.clear()
                return True

            def stop(self):
                self.stop_calls += 1
                self.running = False

            def observe(self, include_metrics=True):
                probe_done = threading.Event()

                def probe():
                    with eng._bridge_lifecycle.cond:
                        probe_done.set()

                thread = threading.Thread(target=probe, daemon=True)
                thread.start()
                self.observe_lock_free = probe_done.wait(1.0)
                thread.join(1.0)
                return {
                    'running': False,
                    'backend_present': False,
                    'mic_status_available': False,
                    'error': 'race observed exact error',
                    'driver_state': None,
                    'driver_error': None,
                    'cleanup_errors': [],
                    'metrics': {},
                    'mic': None,
                }

        lifecycle = eng._bridge_lifecycle
        lifecycle.factory = RaceBridge
        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=[]), \
                mock.patch.object(engine_mod, 'find_device',
                                  return_value=raw):
            lifecycle.tick()
        bridge = created[0]
        self.assertTrue(bridge.observe_lock_free,
                        'observe() was called while holding cond')
        self.assertEqual(bridge.stop_calls, 1)
        self.assertIsNone(eng._bridge_lifecycle.current())
        self.assertEqual(eng.status['bridge'], 'off')
        self.assertEqual(eng.status['bridge_error'],
                         'race observed exact error')

    def test_bridge_step_owned_legacy_backend_error_text_exactly(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()

        class LegacyBackend:
            error = 'legacy backend exact error'

            def mic_status(self):
                return {'active': False}

        class LegacyBridge:
            running = False
            error = None
            backend = LegacyBackend()
            detach_error = None
            driver_state = None
            driver_error = None
            cleanup_errors = []
            hidden_modes = {}

            def stop(self):
                self.running = False

        eng._bridge_lifecycle.set_current(LegacyBridge())
        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=[]), \
                mock.patch.object(engine_mod, 'find_device',
                                  return_value=None):
            eng._bridge_step()
        self.assertIsNone(eng._bridge_lifecycle.current())
        self.assertEqual(eng.status['bridge'], 'error')
        self.assertEqual(eng.status['bridge_error'],
                         'legacy backend exact error')

    def test_observe_public_bridge_legacy_public_backend_fields(self):
        class LegacyBackend:
            error = 'legacy backend error'

            def mic_status(self):
                return {'active': True, 'level': 0.25}

            def mic_summary(self):
                return {
                    'packets': 2, 'enabled': True, 'stream_active': True}

        class LegacyBridge:
            running = True
            error = None
            backend = LegacyBackend()
            driver_state = 'detached'
            driver_error = None
            cleanup_errors = ['cleanup']

            def debug_metrics(self):
                return {'stream_mode': 'full'}

        bridge = LegacyBridge()
        from ds5.bridge_lifecycle import BridgeLifecycle
        lifecycle = BridgeLifecycle()
        observation = lifecycle.observe(bridge, include_metrics=True)
        self.assertEqual(set(observation), {
            'running', 'backend_present', 'mic_status_available', 'error',
            'driver_state', 'driver_error', 'cleanup_errors', 'metrics',
            'mic'})
        self.assertTrue(observation['running'])
        self.assertTrue(observation['backend_present'])
        self.assertTrue(observation['mic_status_available'])
        self.assertEqual(observation['error'], 'legacy backend error')
        self.assertEqual(lifecycle.public_error(bridge),
                         'legacy backend error')
        self.assertEqual(observation['metrics'],
                         {'stream_mode': 'full'})
        self.assertEqual(observation['mic'], {
            'packets': 2, 'enabled': True, 'stream_active': True})
        self.assertEqual(observation['driver_state'], 'detached')
        self.assertEqual(observation['cleanup_errors'], ['cleanup'])

        bridge.error = 'bridge exact error'
        self.assertEqual(lifecycle.public_error(bridge),
                         'bridge exact error')

        class HostileBackend:
            @property
            def error(self):
                raise RuntimeError('backend error boom')

            @property
            def mic_status(self):
                raise RuntimeError('backend mic boom')

        class HostileLegacyBridge:
            running = True
            error = None
            backend = HostileBackend()

        observation = lifecycle.observe(
            HostileLegacyBridge(), include_metrics=False)
        self.assertTrue(observation['running'])
        self.assertTrue(observation['backend_present'])
        self.assertFalse(observation['mic_status_available'])
        self.assertIsNone(observation['error'])

    def test_hostile_backend_observe_does_not_stop_running_bridge(self):
        from ds5.bridge import Bridge

        class HostileBackend:
            @property
            def stop(self):
                raise RuntimeError('stop boom')

            @property
            def error(self):
                raise RuntimeError('error boom')

            @property
            def feature_error(self):
                raise RuntimeError('feature boom')

            @property
            def bt_write_error(self):
                raise RuntimeError('write boom')

            @property
            def mic_status(self):
                raise RuntimeError('mic boom')

            def debug_metrics(self):
                raise RuntimeError('metrics boom')

            def mic_summary(self):
                raise RuntimeError('summary boom')

        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        bridge = Bridge()
        bridge.backend = HostileBackend()
        bridge._running = True
        bridge.stop = mock.Mock()
        eng._bridge_lifecycle.set_current(bridge)
        observation = eng._bridge_lifecycle.observe(
            bridge, include_metrics=False)
        self.assertTrue(observation['running'])
        self.assertTrue(bridge.running)
        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=[]), \
                mock.patch.object(engine_mod, 'find_device',
                                  return_value=None):
            eng._bridge_step()
        bridge.stop.assert_not_called()
        self.assertIs(eng._bridge_lifecycle.current(), bridge)

    def test_sync_mic_cleans_up_inactive_bridge_and_retries(self):
        eng = Engine(self._config({'mic_denoise': True}), manage_bridge=False)
        eng.running.set()
        mic = FakeMic(active=False)
        eng._mic = mic
        eng._mic_retry_at = 0.0
        with mock.patch('ds5.mic.MicBridge', side_effect=RuntimeError('no source')):
            eng._sync_mic()
        self.assertTrue(mic.stopped)
        self.assertIsNone(eng._mic)
        self.assertFalse(eng.status['mic'])


class _FakeAudioBackend:
    name = 'pulse'

    def __init__(self, sink='ds-sink', out=None, monitor=None,
                 monitor_cap=True, monitor_reason='', open_error=None,
                 monitor_error=None, sink_volume=(1.0, False),
                 default_sink=None, sinks=None, set_default_result=True):
        self.sink = sink
        self.out = out
        self.sink_volume_result = sink_volume
        self.default_sink_value = (sink if default_sink is None
                                   else default_sink)
        if sinks is None:
            sinks = ([self.default_sink_value]
                     if self.default_sink_value else [])
        self.sinks = list(sinks)
        self.set_default_result = set_default_result
        self.monitor = monitor or mock.Mock(channels=2, active=True)
        self.monitor_cap = monitor_cap
        self.monitor_reason = monitor_reason
        self.open_error = open_error
        self.monitor_error = monitor_error
        self.calls = []
        self.probe = types.SimpleNamespace(capabilities={})

    def capability(self, name):
        if name == 'monitor':
            return types.SimpleNamespace(
                ok=bool(self.monitor_cap), reason=self.monitor_reason)
        return types.SimpleNamespace(ok=False, reason='')

    def find_sink(self, card):
        self.calls.append(('find_sink', card))
        return self.sink

    def open_output(self, card, sink=None):
        self.calls.append(('open_output', card, sink))
        if self.open_error is not None:
            raise self.open_error
        return self.out

    def open_monitor(self, sink=None):
        self.calls.append(('open_monitor', sink))
        if self.monitor_error is not None:
            raise self.monitor_error
        return self.monitor

    def default_sink(self):
        self.calls.append(('default_sink',))
        return self.default_sink_value

    def list_sinks(self):
        self.calls.append(('list_sinks',))
        return list(self.sinks)

    def set_default_sink(self, name):
        self.calls.append(('set_default_sink', name))
        if not self.set_default_result or name not in self.sinks:
            return False
        self.default_sink_value = name
        return True

    def sink_channels(self, sink):
        return 4

    def set_sink_volume(self, sink, percent=100):
        self.calls.append(('set_sink_volume', sink, percent))
        return True

    def sink_volume(self, sink):
        self.calls.append(('sink_volume', sink))
        return self.sink_volume_result


class EngineAudioOpenCleanupTests(unittest.TestCase):
    def _config(self, values=None):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump(values or {}, tmp)
            tmp.close()
            return Config(tmp.name)
        finally:
            os.unlink(tmp.name)

    def _engine(self):
        eng = Engine(self._config({'mic_denoise': False}), manage_bridge=False)
        eng.running.set()
        return eng

    def _dev(self, virtual=True):
        return types.SimpleNamespace(path='/dev/hidraw0', bus='usb',
                                    virtual=virtual)

    def _card(self, virtual=True):
        path = '/sys/devices/vhci/card4' if virtual else '/sys/devices/usb/card4'
        return {'id': 'Controller', 'index': 4, 'device_path': path}

    def test_tap_failure_keeps_output_and_event_clock(self):
        eng = self._engine()
        out = mock.Mock()
        out.sink = 'ds-sink'
        backend = _FakeAudioBackend(
            out=out, monitor_error=RuntimeError('tap boom'))
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card()]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend):
            self.assertTrue(eng._open_audio(self._dev()))
        self.assertIs(eng._out, out)
        self.assertIsNone(eng._monitor_session.tap_snapshot())
        self.assertTrue(eng.status['audio'])
        self.assertTrue(eng.status['haptics'])
        self.assertFalse(eng.status['monitor'])
        self.assertIn('tap boom', eng.status['monitor_error'])
        self.assertIsNone(eng.status['error'])
        out.close.assert_not_called()
        self.assertIn(('open_output', self._card(), 'ds-sink'), backend.calls)
        self.assertIn(('open_monitor', 'ds-sink'), backend.calls)

    def test_four_channel_monitor_error_disables_monitor_without_fallback(self):
        eng = self._engine()
        out = _FakeOut()
        out.sink = 'ds-sink'
        backend = _FakeAudioBackend(
            out=out, default_sink='ds-sink',
            sinks=['builtin-sink', 'ds-sink'],
            monitor_error=audio.AudioError(
                '无法以 4 声道采集系统监听 ds-sink（检测到 2 声道）'))
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card()]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend):
            self.assertTrue(eng._open_audio(self._dev()))
        self.assertIs(eng._out, out)
        self.assertTrue(eng.status['audio'])
        self.assertFalse(eng.status['monitor'])
        self.assertIn('4 声道', eng.status['monitor_error'])
        self.assertGreater(
            eng._monitor_session.status().retry_at, time.monotonic())
        self.assertEqual(
            len([c for c in backend.calls if c[0] == 'open_monitor']), 1)

    def test_monitor_capability_unavailable_is_nonfatal(self):
        eng = self._engine()
        out = mock.Mock()
        out.sink = 'ds-sink'
        backend = _FakeAudioBackend(
            out=out, monitor_cap=False,
            monitor_reason='未连接到 PulseAudio/PipeWire-Pulse')
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card()]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend):
            self.assertTrue(eng._open_audio(self._dev()))
        self.assertIs(eng._out, out)
        self.assertTrue(eng.status['audio'])
        self.assertTrue(eng.status['haptics'])
        self.assertFalse(eng.status['monitor'])
        self.assertIn('未连接', eng.status['monitor_error'])
        self.assertNotIn(('open_monitor', 'ds-sink'), backend.calls)

    def test_output_failure_reports_audio_error_and_leaves_no_output(self):
        eng = self._engine()
        backend = _FakeAudioBackend(open_error=audio.AudioError('alsa busy'))
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(virtual=False)]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend):
            self.assertFalse(eng._open_audio(self._dev(virtual=False)))
        self.assertIsNone(eng._out)
        self.assertIsNone(eng._backend)
        self.assertFalse(eng.status['audio'])
        self.assertFalse(eng.status['haptics'])
        self.assertFalse(eng.status['monitor'])
        self.assertIn('alsa busy', eng.status['error'])
        calls_before = len(backend.calls)
        eng._monitor_session.refresh()
        self.assertEqual(len(backend.calls), calls_before)
        self.assertIsNone(eng._monitor_session.tap_snapshot())

    def test_open_audio_never_forces_sink_volume_or_mute(self):
        eng = self._engine()
        out = _FakeOut()
        out.sink = 'ds-sink'
        backend = _FakeAudioBackend(out=out, sink_volume=(0.35, True))
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card()]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend):
            self.assertTrue(eng._open_audio(self._dev()))
        self.assertFalse(any(call[0] == 'set_sink_volume'
                             for call in backend.calls))
        self.assertIn(('sink_volume', 'ds-sink'), backend.calls)
        self.assertAlmostEqual(eng.status['sink_volume'], 0.35)
        self.assertTrue(eng.status['sink_muted'])
        self.assertEqual(eng._haptic_comp, 1.0)
        # Muted sink: project outputs zero on haptic channels, no unmute.
        eng._engine = _FakeDsp()
        eng._process_block(np.full((HOP, 2), 0.6, dtype=np.float32))
        self.assertIsNotNone(out.buf)
        np.testing.assert_array_equal(out.buf, np.zeros((HOP, 4), dtype=np.float32))
        self.assertFalse(any(call[0] == 'set_sink_volume'
                             for call in backend.calls))

    def test_low_sink_volume_is_not_boosted_or_saturated(self):
        eng = self._engine()
        backend = _FakeAudioBackend(sink_volume=(0.25, False))
        eng._backend = backend
        eng._sink = 'ds-sink'
        eng._using_pw = True
        eng._engine = _FakeDsp()
        eng._out = _FakeOut()
        eng._refresh_sink_volume()
        self.assertEqual(eng._haptic_comp, 1.0)
        self.assertAlmostEqual(eng.status['sink_volume'], 0.25)
        self.assertFalse(eng.status['sink_muted'])
        eng._process_block(np.full((HOP, 2), 0.8, dtype=np.float32))
        # _FakeDsp halves the input: no inverse-cubic boost, no tanh.
        np.testing.assert_allclose(eng._out.buf[:, 2], 0.4, rtol=0, atol=1e-6)
        np.testing.assert_allclose(eng._out.buf[:, 3], 0.4, rtol=0, atol=1e-6)

    def test_runtime_mute_zeroes_haptics_until_unmuted_by_user(self):
        eng = self._engine()
        backend = _FakeAudioBackend(sink_volume=(1.0, False))
        eng._backend = backend
        eng._sink = 'ds-sink'
        eng._using_pw = True
        eng._engine = _FakeDsp()
        eng._out = _FakeOut()
        eng._refresh_sink_volume()
        self.assertFalse(eng.status['sink_muted'])
        eng._process_block(np.full((HOP, 2), 0.5, dtype=np.float32))
        self.assertGreater(float(np.max(np.abs(eng._out.buf[:, 2]))), 0.0)

        backend.sink_volume_result = (0.05, True)
        eng._refresh_sink_volume()
        self.assertEqual(eng._haptic_comp, 1.0)
        self.assertTrue(eng.status['sink_muted'])
        self.assertAlmostEqual(eng.status['sink_volume'], 0.05)
        eng._process_block(np.full((HOP, 2), 0.5, dtype=np.float32))
        np.testing.assert_array_equal(
            eng._out.buf[:, 2:4],
            np.zeros((HOP, 2), dtype=np.float32))
        backend.sink_volume_result = (0.05, False)
        eng._refresh_sink_volume()
        eng._process_block(np.full((HOP, 2), 0.5, dtype=np.float32))
        self.assertGreater(float(np.max(np.abs(eng._out.buf[:, 2]))), 0.0)
    def test_open_audio_publishes_generation_without_resetting_clock(self):
        eng = self._engine()
        eng._sample_clock.advance(1234)
        clock = eng._sample_clock
        mixer = types.SimpleNamespace(discard_pending=lambda: None,
                                      clear=lambda: None)
        eng._haptic_mixer = mixer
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

        out1 = _FakeOut()
        out1.sink = 'ds-sink'
        backend = _FakeAudioBackend(out=out1, monitor_cap=False)
        with mock.patch.object(engine_mod.threading, 'Thread', CaptureThread), \
                mock.patch('ds5.audio.list_dualsense_cards',
                           return_value=[self._card()]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend):
            self.assertTrue(eng._open_audio(self._dev()))
            gen1 = eng._render_session.current_token()
            self.assertEqual(len(created), 1)
            kw1 = created[0].kwargs
            self.assertEqual(kw1['token'], gen1)
            self.assertIs(kw1['clock'], clock)
            self.assertIs(kw1['mixer'], mixer)
            self.assertTrue(kw1['stop_event'] is eng._audio_stop)
            self.assertIs(eng._render_session.out, out1)
            self.assertIs(eng._out, out1)
            self.assertIs(eng._sample_clock, clock)
            self.assertEqual(clock.position, 1234)

            out2 = _FakeOut()
            out2.sink = 'ds-sink'
            backend.out = out2
            self.assertTrue(eng._open_audio(self._dev()))
            self.assertEqual(eng._render_session.current_token(), gen1 + 1)
            self.assertEqual(len(created), 2)
            kw2 = created[1].kwargs
            self.assertEqual(kw2['token'], gen1 + 1)
            self.assertIs(kw2['clock'], clock)
            self.assertIs(kw2['mixer'], mixer)
            self.assertIs(eng._render_session.out, out2)
            self.assertIs(eng._out, out2)
            self.assertEqual(clock.position, 1234)

            # The old generation's write is discarded; the new token writes.
            wl = np.ones(HOP, dtype=np.float32)
            wr = np.ones(HOP, dtype=np.float32)
            eng._write_audio(wl, wr, token=gen1)
            self.assertIsNone(out2.buf)
            eng._write_audio(wl, wr, token=gen1 + 1)
            self.assertIsNotNone(out2.buf)

    def test_teardown_and_drop_invalidate_audio_generation(self):
        eng = self._engine()
        eng._out = _FakeOut()
        gen = eng._render_session.current_token()
        eng._teardown_pipeline()
        self.assertGreater(eng._render_session.current_token(), gen)
        self.assertIsNone(eng._render_session.out)
        self.assertIsNone(eng._out)
        top = eng._render_session.current_token()
        eng._out = _FakeOut()
        eng._drop_audio_output()
        self.assertGreater(eng._render_session.current_token(), top)
        self.assertIsNone(eng._render_session.out)
        self.assertIsNone(eng._out)



class _PlanMonitorBackend(_FakeAudioBackend):
    def __init__(self, *args, channel_map=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.channel_map = dict(channel_map or {})
        self.taps = []

    def sink_channels(self, sink):
        return self.channel_map.get(sink, 4)

    def open_monitor(self, sink=None):
        self.calls.append(('open_monitor', sink))
        if self.monitor_error is not None:
            raise self.monitor_error
        plan = audio.resolve_monitor_plan(
            sink, self.default_sink_value, self.sink_channels)
        tap = mock.Mock(channels=plan.channels, active=True)
        self.taps.append(tap)
        return tap


class EngineMonitorPlanTests(unittest.TestCase):
    def _engine(self):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump({'mic_denoise': False}, tmp)
            tmp.close()
            cfg = Config(tmp.name)
        finally:
            os.unlink(tmp.name)
        eng = Engine(cfg, manage_bridge=False)
        eng.running.set()
        eng._out = _FakeOut()
        return eng

    def _open_calls(self, backend):
        return [c for c in backend.calls if c[0] == 'open_monitor']

    def test_non_dualsense_high_channel_default_stays_two_channel_without_reopen(
            self):
        for channels in (4, 6):
            for sink in ('ds-sink', None):
                eng = self._engine()
                eng._sink = sink
                backend = _PlanMonitorBackend(
                    default_sink='hdmi-sink',
                    sinks=['hdmi-sink', 'ds-sink'],
                    channel_map={'hdmi-sink': channels, 'ds-sink': 4})
                eng._backend = backend
                self.assertTrue(eng._monitor_session.ensure(force=True))
                self.assertEqual(
                    eng._monitor_session.status().channels, 2)
                self.assertEqual(len(backend.taps), 1)
                for _ in range(3):
                    eng._monitor_session.refresh()
                self.assertEqual(len(self._open_calls(backend)), 1)
                self.assertEqual(len(backend.taps), 1)
                self.assertEqual(
                    eng._monitor_session.status().channels, 2)

    def test_sink_none_with_dualsense_looking_default_does_not_loop(self):
        eng = self._engine()
        eng._sink = None
        backend = _PlanMonitorBackend(
            default_sink='dualsense-usb',
            sinks=['dualsense-usb'],
            channel_map={'dualsense-usb': 4})
        eng._backend = backend
        self.assertTrue(eng._monitor_session.ensure(force=True))
        self.assertEqual(eng._monitor_session.status().channels, 4)
        self.assertEqual(len(backend.taps), 1)
        for _ in range(3):
            eng._monitor_session.refresh()
        self.assertEqual(len(self._open_calls(backend)), 1)
        self.assertEqual(eng._monitor_session.status().channels, 4)

    def test_default_sink_switches_builtin_dualsense_builtin(self):
        eng = self._engine()
        eng._sink = 'dualsense-sink'
        backend = _PlanMonitorBackend(
            default_sink='builtin-sink',
            sinks=['builtin-sink', 'dualsense-sink'],
            channel_map={'builtin-sink': 2, 'dualsense-sink': 4})
        eng._backend = backend
        self.assertTrue(eng._monitor_session.ensure(force=True))
        self.assertEqual([t.channels for t in backend.taps], [2])
        self.assertEqual(
            eng._monitor_session.status().captured_default, 'builtin-sink')

        backend.default_sink_value = 'dualsense-sink'
        eng._monitor_session.refresh()
        self.assertEqual([t.channels for t in backend.taps], [2, 4])
        snap = eng._monitor_session.status()
        self.assertEqual(snap.channels, 4)
        self.assertEqual(snap.captured_default, 'dualsense-sink')

        backend.default_sink_value = 'builtin-sink'
        eng._monitor_session.refresh()
        self.assertEqual([t.channels for t in backend.taps], [2, 4, 2])
        snap = eng._monitor_session.status()
        self.assertEqual(snap.channels, 2)
        self.assertEqual(snap.captured_default, 'builtin-sink')


class EngineDefaultSinkTests(unittest.TestCase):
    def _engine(self):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump({'mic_denoise': False}, tmp)
            tmp.close()
            cfg = Config(tmp.name)
        finally:
            os.unlink(tmp.name)
        eng = Engine(cfg, manage_bridge=False)
        eng.running.set()
        return eng

    def _open(self, eng, backend):
        out = _FakeOut()
        out.sink = 'ds-sink'
        backend.out = out
        card = {'id': 'Controller', 'index': 4,
                'device_path': '/sys/devices/vhci/card4'}
        dev = types.SimpleNamespace(path='/dev/hidraw0', bus='usb',
                                    virtual=True)
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[card]),                 mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend):
            return eng._open_audio(dev)

    def test_baseline_default_sink_is_captured_before_device(self):
        eng = self._engine()
        with mock.patch('ds5.audio.pactl_default_sink',
                        return_value='builtin-sink'):
            eng._capture_default_sink_baseline()
        self.assertEqual(eng._routing.snapshot().baseline, 'builtin-sink')
        self.assertEqual(eng.status['default_sink'], 'builtin-sink')

    def test_auto_restores_previous_default_after_card_switch(self):
        eng = self._engine()
        _seed_baseline(eng, 'builtin-sink')
        backend = _FakeAudioBackend(
            default_sink='ds-sink', sinks=['builtin-sink', 'ds-sink'])
        self.assertTrue(self._open(eng, backend))
        self.assertEqual(backend.default_sink_value, 'builtin-sink')
        self.assertIn(('set_default_sink', 'builtin-sink'), backend.calls)
        self.assertTrue(eng.status['default_sink_restored'])
        self.assertEqual(eng.status['default_sink'], 'builtin-sink')
        self.assertFalse(eng.status['default_sink_is_dualsense'])
        self.assertIsNone(eng.status['default_sink_warning'])
        self.assertFalse(eng.status['can_switch_default_sink'])
        calls = len(backend.calls)
        eng._observe_default_sink()
        self.assertEqual(len(backend.calls), calls + 1)  # only default_sink
        self.assertFalse(eng.status['default_sink_restored'])

    def test_delayed_switch_on_connect_within_window_is_restored(self):
        eng = self._engine()
        _seed_baseline(eng, 'builtin-sink')
        backend = _FakeAudioBackend(
            default_sink='builtin-sink', sinks=['builtin-sink', 'ds-sink'])
        self.assertTrue(self._open(eng, backend))
        self.assertFalse(any(c[0] == 'set_default_sink'
                             for c in backend.calls))
        # switch-on-connect runs only after _open_audio completed.
        backend.default_sink_value = 'ds-sink'
        eng._observe_default_sink()
        self.assertEqual(backend.default_sink_value, 'builtin-sink')
        self.assertIn(('set_default_sink', 'builtin-sink'), backend.calls)
        self.assertTrue(eng.status['default_sink_restored'])
        self.assertEqual(eng.status['default_sink'], 'builtin-sink')
        self.assertFalse(eng.status['default_sink_is_dualsense'])
        self.assertIsNone(eng.status['default_sink_warning'])
        self.assertFalse(eng.status['can_switch_default_sink'])

    def test_manual_dualsense_selection_then_pipeline_reopen_is_not_overridden(
            self):
        eng = self._engine()
        _seed_baseline(eng, 'builtin-sink')
        backend = _FakeAudioBackend(
            default_sink='ds-sink', sinks=['builtin-sink', 'ds-sink'])
        self.assertTrue(self._open(eng, backend))
        self.assertEqual(backend.default_sink_value, 'builtin-sink')
        set_calls = [c for c in backend.calls if c[0] == 'set_default_sink']
        self.assertEqual(set_calls, [('set_default_sink', 'builtin-sink')])
        # User deliberately picks the DualSense sink for controller output.
        backend.default_sink_value = 'ds-sink'
        eng._observe_default_sink()
        self.assertEqual(backend.default_sink_value, 'ds-sink')
        # Reopening the audio pipeline for the same device instance must not
        # re-arm the one-shot restore and override the user's choice.
        eng._drop_audio_output()
        self.assertTrue(self._open(eng, backend))
        self.assertEqual(backend.default_sink_value, 'ds-sink')
        set_calls = [c for c in backend.calls if c[0] == 'set_default_sink']
        self.assertEqual(set_calls, [('set_default_sink', 'builtin-sink')])
        self.assertTrue(eng.status['default_sink_is_dualsense'])
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertFalse(eng.status['default_sink_restored'])

    def test_teardown_and_restart_clear_stale_output_sink(self):
        eng = self._engine()
        try:
            backend = _FakeAudioBackend(
                default_sink='builtin-sink', sinks=['builtin-sink', 'ds-sink'])
            self.assertTrue(self._open(eng, backend))
            self.assertEqual(eng._sink, 'ds-sink')
            self.assertEqual(eng._routing._output_sink, 'ds-sink')

            eng._teardown_pipeline()
            self.assertIsNone(eng._sink)
            self.assertEqual(eng._routing._output_sink, '')

            # Same Engine object restarts: baseline capture runs before audio
            # opens, with Engine._sink still None.  The stale 'ds-sink' must
            # not classify that ordinary sink as DualSense and refuse to
            # adopt it as the baseline.
            restarted = _FakeAudioBackend(
                default_sink='ds-sink', sinks=['ds-sink'])
            eng._backend = restarted
            eng._capture_default_sink_baseline()
            snap = eng._routing.snapshot()
            self.assertEqual(snap.default_sink, 'ds-sink')
            self.assertEqual(snap.baseline, 'ds-sink')
            self.assertFalse(snap.is_dualsense)
            self.assertEqual(eng.status['default_sink'], 'ds-sink')
        finally:
            eng._teardown_pipeline()

    def test_manual_dualsense_selection_survives_teardown_and_reconnect(self):
        eng = self._engine()
        _seed_baseline(eng, 'builtin-sink')
        backend = _FakeAudioBackend(
            default_sink='ds-sink', sinks=['builtin-sink', 'ds-sink'])
        self.assertTrue(self._open(eng, backend))
        self.assertEqual(backend.default_sink_value, 'builtin-sink')
        # User deliberately chooses DualSense after the automatic restore.
        backend.default_sink_value = 'ds-sink'
        eng._observe_default_sink()
        self.assertTrue(eng._routing.snapshot().manual_dualsense)
        backend.calls.clear()
        # Full teardown + reopen (e.g. device reconnect) must not re-arm the
        # old baseline restore and override the user's choice.
        eng._teardown_pipeline()
        self.assertTrue(self._open(eng, backend))
        self.assertEqual(backend.default_sink_value, 'ds-sink')
        self.assertFalse(any(c[0] == 'set_default_sink'
                             for c in backend.calls))
        self.assertTrue(eng.status['default_sink_is_dualsense'])
        self.assertIsNotNone(eng.status['default_sink_warning'])

    def test_failed_automatic_restore_warns_and_keeps_switch_available(self):
        eng = self._engine()
        _seed_baseline(eng, 'builtin-sink')
        backend = _FakeAudioBackend(
            default_sink='ds-sink', sinks=['builtin-sink', 'ds-sink'],
            set_default_result=False)
        self.assertTrue(self._open(eng, backend))
        self.assertEqual(backend.default_sink_value, 'ds-sink')
        self.assertIn(('set_default_sink', 'builtin-sink'), backend.calls)
        self.assertTrue(eng.status['default_sink_is_dualsense'])
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertTrue(eng.status['can_switch_default_sink'])
        self.assertFalse(eng.status['default_sink_restored'])

    def test_later_manual_dualsense_selection_is_not_overridden(self):
        eng = self._engine()
        backend = _FakeAudioBackend(
            default_sink='builtin-sink', sinks=['builtin-sink', 'ds-sink'])
        self.assertTrue(self._open(eng, backend))
        self.assertNotIn(('set_default_sink', 'builtin-sink'), backend.calls)
        self.assertFalse(eng.status['default_sink_is_dualsense'])
        # The card was already ready without switching default; a later
        # selection of DualSense after the restore window is a manual choice.
        backend.default_sink_value = 'ds-sink'
        eng._observe_default_sink()
        self.assertEqual(backend.default_sink_value, 'ds-sink')
        self.assertFalse(any(c[0] == 'set_default_sink'
                             for c in backend.calls))
        self.assertTrue(eng.status['default_sink_is_dualsense'])
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertTrue(eng.status['can_switch_default_sink'])

    def test_existing_dualsense_default_warns_and_user_can_switch(self):
        eng = self._engine()
        backend = _FakeAudioBackend(
            default_sink='ds-sink', sinks=['builtin-sink', 'ds-sink'])
        self.assertTrue(self._open(eng, backend))
        self.assertFalse(any(c[0] == 'set_default_sink'
                             for c in backend.calls))
        self.assertEqual(backend.default_sink_value, 'ds-sink')
        self.assertTrue(eng.status['default_sink_is_dualsense'])
        self.assertIn('触觉', eng.status['default_sink_warning'] or '')
        self.assertLessEqual(len(eng.status['default_sink_warning']), 40)
        self.assertTrue(eng.status['can_switch_default_sink'])

        target = eng.switch_default_sink()
        self.assertEqual(target, 'builtin-sink')
        self.assertEqual(backend.default_sink_value, 'builtin-sink')
        self.assertIn(('set_default_sink', 'builtin-sink'), backend.calls)
        self.assertIsNone(eng.status['default_sink_warning'])
        self.assertFalse(eng.status['default_sink_is_dualsense'])
        self.assertFalse(eng.status['can_switch_default_sink'])

    def test_unavailable_previous_sink_keeps_dualsense_default_with_warning(self):
        eng = self._engine()
        _seed_baseline(eng, 'gone-sink')
        backend = _FakeAudioBackend(default_sink='ds-sink', sinks=['ds-sink'])
        self.assertTrue(self._open(eng, backend))
        self.assertEqual(backend.default_sink_value, 'ds-sink')
        self.assertFalse(any(c[0] == 'set_default_sink'
                             for c in backend.calls))
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertFalse(eng.status['can_switch_default_sink'])

    def test_manual_dualsense_selection_after_restore_is_not_overridden(self):
        eng = self._engine()
        _seed_baseline(eng, 'builtin-sink')
        backend = _FakeAudioBackend(
            default_sink='ds-sink', sinks=['builtin-sink', 'ds-sink'])
        self.assertTrue(self._open(eng, backend))
        self.assertEqual(backend.default_sink_value, 'builtin-sink')
        set_calls = [c for c in backend.calls if c[0] == 'set_default_sink']
        self.assertEqual(set_calls, [('set_default_sink', 'builtin-sink')])
        # User manually selects the DualSense sink later.
        backend.default_sink_value = 'ds-sink'
        eng._observe_default_sink()
        set_calls = [c for c in backend.calls if c[0] == 'set_default_sink']
        self.assertEqual(set_calls, [('set_default_sink', 'builtin-sink')])
        self.assertEqual(backend.default_sink_value, 'ds-sink')
        self.assertTrue(eng.status['default_sink_is_dualsense'])
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertFalse(eng.status['default_sink_restored'])

    def test_user_selected_other_sink_is_updated_as_switch_target(self):
        eng = self._engine()
        backend = _FakeAudioBackend(
            default_sink='builtin-sink',
            sinks=['builtin-sink', 'hdmi-sink', 'ds-sink'])
        self.assertTrue(self._open(eng, backend))
        backend.default_sink_value = 'hdmi-sink'
        eng._observe_default_sink()
        self.assertEqual(eng._routing.snapshot().baseline, 'hdmi-sink')
        backend.default_sink_value = 'ds-sink'
        eng._observe_default_sink()
        self.assertEqual(backend.default_sink_value, 'ds-sink')
        self.assertTrue(eng.status['default_sink_is_dualsense'])
        self.assertEqual(eng.switch_default_sink(), 'hdmi-sink')
        self.assertEqual(backend.default_sink_value, 'hdmi-sink')

    def test_virtual_mic_default_restores_prior_non_virtual_sink(self):
        eng = self._engine()
        _seed_baseline(eng, 'builtin-sink')
        backend = _FakeAudioBackend(
            default_sink='ds5-mic-dn',
            sinks=['builtin-sink', 'ds5-mic-dn', 'ds-sink'])
        eng._backend = backend
        eng._observe_default_sink()
        self.assertEqual(backend.default_sink_value, 'builtin-sink')
        self.assertIn(('set_default_sink', 'builtin-sink'), backend.calls)
        self.assertEqual(eng.status['default_sink'], 'builtin-sink')
        self.assertTrue(eng.status['default_sink_restored'])
        self.assertIsNone(eng.status['default_sink_warning'])
        self.assertFalse(eng.status['default_sink_is_dualsense'])
        self.assertFalse(eng.status['can_switch_default_sink'])

    def test_virtual_mic_default_ignores_virtual_prior_and_warns(self):
        eng = self._engine()
        _seed_baseline(eng, 'ds5-mic-dn')
        backend = _FakeAudioBackend(
            default_sink='ds5-mic-dn',
            sinks=['builtin-sink', 'ds5-mic-dn', 'ds-sink'])
        eng._backend = backend
        eng._observe_default_sink()
        self.assertEqual(backend.default_sink_value, 'ds5-mic-dn')
        self.assertFalse(any(c[0] == 'set_default_sink'
                             for c in backend.calls))
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertLessEqual(len(eng.status['default_sink_warning']), 40)
        self.assertTrue(eng.status['can_switch_default_sink'])
        self.assertFalse(eng.status['default_sink_restored'])
        self.assertEqual(eng.switch_default_sink(), 'builtin-sink')
        self.assertEqual(backend.default_sink_value, 'builtin-sink')

    def test_virtual_mic_default_restore_failure_warns_with_switch(self):
        eng = self._engine()
        _seed_baseline(eng, 'gone-sink')
        backend = _FakeAudioBackend(
            default_sink='ds5-mic-dn',
            sinks=['builtin-sink', 'ds5-mic-dn'],
            set_default_result=False)
        eng._backend = backend
        eng._observe_default_sink()
        self.assertEqual(backend.default_sink_value, 'ds5-mic-dn')
        self.assertFalse(any(c[0] == 'set_default_sink'
                             for c in backend.calls))
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertLessEqual(len(eng.status['default_sink_warning']), 40)
        self.assertTrue(eng.status['can_switch_default_sink'])
        self.assertFalse(eng.status['default_sink_restored'])

    def test_virtual_mic_default_restore_set_failure_warns_with_switch(self):
        eng = self._engine()
        _seed_baseline(eng, 'builtin-sink')
        backend = _FakeAudioBackend(
            default_sink='ds5-mic-dn',
            sinks=['builtin-sink', 'ds5-mic-dn', 'ds-sink'],
            set_default_result=False)
        eng._backend = backend
        eng._observe_default_sink()
        self.assertEqual(backend.default_sink_value, 'ds5-mic-dn')
        self.assertIn(('set_default_sink', 'builtin-sink'), backend.calls)
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertEqual(len(eng.status['default_sink_warning']) <= 40, True)
        self.assertTrue(eng.status['can_switch_default_sink'])
        self.assertFalse(eng.status['default_sink_restored'])

    def test_virtual_mic_default_only_sink_warns_without_switch(self):
        eng = self._engine()
        backend = _FakeAudioBackend(
            default_sink='ds5-mic-dn', sinks=['ds5-mic-dn'])
        eng._backend = backend
        eng._observe_default_sink()
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertLessEqual(len(eng.status['default_sink_warning']), 40)
        self.assertFalse(eng.status['can_switch_default_sink'])
        self.assertIsNone(eng.switch_default_sink())

    def test_virtual_mic_default_falls_back_to_known_controller_sink(self):
        class AnySinkBackend(_FakeAudioBackend):
            def set_default_sink(self, name):
                self.calls.append(('set_default_sink', name))
                if not self.set_default_result:
                    return False
                self.default_sink_value = name
                return True

        eng = self._engine()
        eng._sink = 'ds-sink'
        backend = AnySinkBackend(
            default_sink='ds5-mic-dn', sinks=['ds5-mic-dn'])
        eng._backend = backend
        eng._observe_default_sink()
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertTrue(eng.status['can_switch_default_sink'])
        self.assertEqual(eng.switch_default_sink(), 'ds-sink')
        self.assertEqual(backend.default_sink_value, 'ds-sink')

    def test_virtual_mic_default_detects_known_micbridge_sink_name(self):
        eng = self._engine()
        eng._mic = types.SimpleNamespace(sink_name='custom-mic-sink')
        _seed_baseline(eng, 'builtin-sink')
        backend = _FakeAudioBackend(
            default_sink='custom-mic-sink',
            sinks=['builtin-sink', 'custom-mic-sink'])
        eng._backend = backend
        eng._observe_default_sink()
        self.assertEqual(backend.default_sink_value, 'builtin-sink')
        self.assertTrue(eng.status['default_sink_restored'])

    def test_audio_loop_runs_fixed_clock_without_monitor_tap(self):
        eng = self._engine()
        eng._engine = _FakeDsp()

        class FakeMixer:
            def __init__(self):
                self.calls = 0

            def process(self, left, right, enabled=True):
                self.calls += 1
                out = np.full_like(left, 0.1)
                return out, out

        mixer = FakeMixer()
        eng._haptic_mixer = mixer
        link = FakeLink()
        link.dev = types.SimpleNamespace(bus='usb', virtual=False)
        out = _FakeOut()
        eng.link = link
        eng._out = out
        eng._using_pw = False
        stop_event = threading.Event()
        eng._audio_stop = stop_event
        thread = threading.Thread(target=eng._audio_loop,
                                  kwargs={'stop_event': stop_event},
                                  daemon=True)
        thread.start()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and out.buf is None:
            time.sleep(0.005)
        stop_event.set()
        thread.join(timeout=1.0)
        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(out.buf)
        self.assertEqual(out.buf.shape, (HOP, 4))
        self.assertGreaterEqual(mixer.calls, 1)
        self.assertGreater(float(np.max(np.abs(out.buf[:, 2]))), 0.0)
        self.assertGreater(float(np.max(np.abs(out.buf[:, 3]))), 0.0)


class MonitorTapCommandTests(unittest.TestCase):
    def test_four_channel_parec_gets_explicit_channel_map(self):
        tap = MonitorTap(source='ds.monitor', channels=4)
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            tap._spawn_parec('ds.monitor')
        cmd = popen.call_args.args[0]
        self.assertIn('--channel-map=front-left,front-right,rear-left,rear-right', cmd)

    def test_four_channel_pwcat_gets_explicit_channel_map(self):
        tap = MonitorTap(source='ds.monitor', channels=4)
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            tap._spawn_pwcat('ds.monitor')
        cmd = popen.call_args.args[0]
        self.assertIn('--channel-map=FL,FR,RL,RR', cmd)

    def test_two_channel_tap_keeps_default_map(self):
        tap = MonitorTap(source='desk.monitor')
        self.assertIsNone(tap.channel_map)


class PwOutPinTests(unittest.TestCase):
    def test_ensure_target_moves_stream_back_to_dualsense_sink(self):
        out = PwOut('dualsense-sink')
        out._proc = mock.Mock()
        out._proc.poll.return_value = None
        calls = []

        def fake_run(cmd, timeout=3.0, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ['pactl', '-f', 'json']:
                return 0, json.dumps([{
                    'index': 7,
                    'sink': 54,
                    'properties': {'application.name': 'ds5hub-linux'},
                }]), ''
            if cmd[:3] == ['pactl', 'list', 'short']:
                return 0, '1\thdmi-stereo\n2\tdualsense-sink\n', ''
            if cmd[:2] == ['pactl', 'move-sink-input']:
                return 0, '', ''
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            self.assertTrue(out.ensure_target())
        self.assertIn(['pactl', 'move-sink-input', '7', '2'], calls)


class _PadFakeDev:
    def __init__(self, read_error=None, close_error=None):
        self.bus = 'usb'
        self.path = '/dev/fake'
        self.read_error = read_error
        self.close_error = close_error
        self.close_calls = 0
        self.opened = False

    def open(self, nonblocking=False):
        self.opened = True
        return self

    def read_report(self, size=64, timeout_ms=40):
        if self.read_error is not None:
            raise self.read_error
        time.sleep(0.005)
        return None

    def close(self):
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


class EngineHardeningTests(unittest.TestCase):
    def _config(self, values=None):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump(values or {}, tmp)
            tmp.close()
            return Config(tmp.name)
        finally:
            os.unlink(tmp.name)

    def _engine(self, values=None, manage_bridge=False):
        eng = Engine(self._config(values), manage_bridge=manage_bridge)
        eng._engine = _FakeDsp()
        return eng

    def test_padlink_read_error_recorded_and_close_is_idempotent(self):
        dev = _PadFakeDev(read_error=OSError('read boom'))
        link = PadLink(dev)
        deadline = time.monotonic() + 1.0
        while not link.stop.is_set() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(link.stop.is_set())
        self.assertIn('read boom', link.error or '')
        link.close()
        link.close()
        self.assertEqual(dev.close_calls, 1)
        self.assertFalse(link.reader.is_alive())

    def test_padlink_close_isolates_dev_close_error(self):
        dev = _PadFakeDev(close_error=OSError('close boom'))
        link = PadLink(dev)
        link.close()
        link.close()
        self.assertEqual(dev.close_calls, 1)
        self.assertIn('close boom', link.error or '')
        self.assertFalse(link.reader.is_alive())

    def test_run_finally_isolates_cleanup_errors_and_resets_status(self):
        eng = self._engine()
        order = []

        class RaisingLink:
            def __init__(self):
                self.stop = threading.Event()
                self.error = None

            def send_output(self, **fields):
                order.append('trigger')
                return True

            def close(self):
                order.append('close')
                raise OSError('close boom')

        link = RaisingLink()
        dev = types.SimpleNamespace(path='/dev/fake', bus='usb',
                                    virtual=False)

        def setup_pipeline(_dev):
            eng.running.clear()
            eng.status.update(device='/dev/fake', bus='usb', haptics=True,
                              audio=True, monitor=True)
            raise RuntimeError('setup boom')

        def teardown_pipeline():
            order.append('teardown')
            raise RuntimeError('teardown boom')

        eng._pick_device = lambda timeout: dev
        eng._setup_pipeline = setup_pipeline
        eng._teardown_pipeline = teardown_pipeline
        eng.running.set()
        with mock.patch.object(engine_mod, 'PadLink', return_value=link), \
                mock.patch.object(engine_mod.time, 'sleep'):
            eng._run()
        self.assertEqual(order, ['teardown', 'trigger', 'close'])
        self.assertIsNone(eng.link)
        self.assertIsNone(eng.status['device'])
        self.assertIsNone(eng.status['bus'])
        self.assertFalse(eng.status['haptics'])
        self.assertFalse(eng.status['audio'])
        self.assertFalse(eng.status['monitor'])
        self.assertIn('setup boom', eng.status['error'] or '')
        self.assertIn('close boom', eng.status['error'] or '')

    def test_padlink_error_is_written_to_engine_status_after_run(self):
        eng = self._engine()

        class ErrorLink:
            def __init__(self):
                self.stop = threading.Event()
                self.error = 'reader exploded'

            def send_output(self, **fields):
                return True

            def close(self):
                pass

        link = ErrorLink()
        dev = types.SimpleNamespace(path='/dev/fake', bus='usb',
                                    virtual=False)

        def setup_pipeline(_dev):
            eng.running.clear()
            raise RuntimeError('pipeline broke')

        eng._pick_device = lambda timeout: dev
        eng._setup_pipeline = setup_pipeline
        eng.running.set()
        with mock.patch.object(engine_mod, 'PadLink', return_value=link), \
                mock.patch.object(engine_mod.time, 'sleep'):
            eng._run()
        self.assertIsNone(eng.link)
        self.assertIn('reader exploded', eng.status['error'] or '')

    def test_start_rolls_back_lock_event_server_and_running_on_thread_failure(
            self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine()
            fake_server = mock.Mock()
            lock_path = os.path.join(
                tmp, f'ds5hub-linux-engine-{os.getuid()}.lock')

            def fake_start_server():
                eng._event_server = fake_server
                eng.status['event_port'] = 4321

            class FailingThread:
                def __init__(self, *args, **kwargs):
                    self.ident = None

                def start(self):
                    raise RuntimeError('thread start boom')

                def is_alive(self):
                    return False

                def join(self, timeout=None):
                    return None

            with mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp},
                                 clear=False), \
                    mock.patch.object(eng, '_capture_default_sink_baseline'), \
                    mock.patch.object(eng, '_start_event_server',
                                      side_effect=fake_start_server), \
                    mock.patch.object(engine_mod.threading, 'Thread',
                                      FailingThread):
                self.assertFalse(eng.start())
            self.assertFalse(eng.running.is_set())
            self.assertIsNone(eng._lock_fd)
            self.assertIsNone(eng._run_thread)
            self.assertTrue(fake_server.stop.called)
            self.assertIsNone(eng._event_server)
            self.assertIsNone(eng.status['event_port'])
            self.assertIn('thread start boom', eng.status['error'] or '')
            # The single-instance lock is releasable after rollback.
            fd = os.open(lock_path, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)

    def test_start_blocks_when_legacy_engine_lock_is_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy_path = os.path.join(
                tmp, f'dualsense-linux-engine-{os.getuid()}.lock')
            legacy_fd = os.open(
                legacy_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(legacy_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                eng = self._engine()
                with mock.patch.dict(
                        os.environ, {'XDG_RUNTIME_DIR': tmp}, clear=False):
                    self.assertFalse(eng.start())
            finally:
                os.close(legacy_fd)
            self.assertIsNone(eng._lock_fd)
            self.assertEqual(eng._lock_extra_fds, [])
            self.assertIn('另一个 DualSense 引擎实例正在运行',
                          eng.status['error'] or '')
            new_path = os.path.join(
                tmp, f'ds5hub-linux-engine-{os.getuid()}.lock')
            probe = os.open(new_path, os.O_RDWR)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)

    def test_start_blocks_on_legacy_private_lock_without_runtime_dir(self):
        with tempfile.TemporaryDirectory() as home:
            legacy_dir = os.path.join(
                home, '.local', 'state', 'dualsense-linux')
            os.makedirs(legacy_dir)
            os.chmod(legacy_dir, 0o700)
            legacy_path = os.path.join(
                legacy_dir, f'dualsense-linux-engine-{os.getuid()}.lock')
            legacy_fd = os.open(
                legacy_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(legacy_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            eng = self._engine()
            env = {
                'HOME': home,
                'XDG_RUNTIME_DIR': '',
                'XDG_STATE_HOME': '',
                'XDG_CACHE_HOME': '',
            }
            try:
                with mock.patch.dict(os.environ, env, clear=False):
                    self.assertFalse(eng.start())
            finally:
                os.close(legacy_fd)
            self.assertIsNone(eng._lock_fd)
            self.assertEqual(eng._lock_extra_fds, [])
            self.assertIn('另一个 DualSense 引擎实例正在运行',
                          eng.status['error'] or '')
            self.assertTrue(os.path.isdir(os.path.join(
                home, '.local', 'state', 'ds5hub-linux')))

    def test_start_uses_nofollow_and_cloexec_lock_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine()
            real_open = os.open
            calls = []

            def recording_open(path, flags, mode=0o777):
                calls.append((path, flags, mode))
                return real_open(path, flags, mode)

            class FailingThread:
                def __init__(self, *args, **kwargs):
                    self.ident = None

                def start(self):
                    raise RuntimeError('no thread')

                def is_alive(self):
                    return False

                def join(self, timeout=None):
                    return None

            with mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp},
                                 clear=False), \
                    mock.patch.object(eng, '_capture_default_sink_baseline'), \
                    mock.patch.object(eng, '_start_event_server'), \
                    mock.patch.object(engine_mod.threading, 'Thread',
                                      FailingThread), \
                    mock.patch.object(engine_mod.os, 'open',
                                      side_effect=recording_open):
                self.assertFalse(eng.start())
            flags = calls[0][1]
            self.assertTrue(flags & getattr(os, 'O_NOFOLLOW', 0))
            self.assertTrue(flags & getattr(os, 'O_CLOEXEC', 0))

    def test_start_rejects_symlink_nonexistent_owner_and_non_regular_lock(
            self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = os.path.join(
                tmp, f'ds5hub-linux-engine-{os.getuid()}.lock')
            fd, target = tempfile.mkstemp(dir=tmp, prefix='target-')
            os.write(fd, b'x')
            os.close(fd)
            os.symlink(target, lock_path)
            eng = self._engine()
            with mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp},
                                 clear=False):
                self.assertFalse(eng.start())
            self.assertIsNone(eng._lock_fd)
            self.assertIn('无法获取引擎锁', eng.status['error'] or '')

        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine()
            dir_fd = os.open(tmp, os.O_RDONLY)
            with mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp},
                                 clear=False), \
                    mock.patch.object(eng, '_capture_default_sink_baseline'), \
                    mock.patch.object(eng, '_start_event_server'), \
                    mock.patch.object(engine_mod.os, 'open',
                                      return_value=dir_fd):
                self.assertFalse(eng.start())
            self.assertIsNone(eng._lock_fd)
            self.assertIn('普通文件', eng.status['error'] or '')
            try:
                os.close(dir_fd)
            except OSError:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            lock_path = os.path.join(
                tmp, f'ds5hub-linux-engine-{os.getuid()}.lock')
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            eng = self._engine()
            fake_stat = types.SimpleNamespace(
                st_mode=stat.S_IFREG | 0o600,
                st_uid=os.getuid() + 1)
            with mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': tmp},
                                 clear=False), \
                    mock.patch.object(eng, '_capture_default_sink_baseline'), \
                    mock.patch.object(eng, '_start_event_server'), \
                    mock.patch.object(engine_mod.os, 'open',
                                      return_value=fd), \
                    mock.patch.object(engine_mod.os, 'fstat',
                                      return_value=fake_stat):
                self.assertFalse(eng.start())
            self.assertIsNone(eng._lock_fd)
            self.assertIn('属主', eng.status['error'] or '')
            try:
                os.close(fd)
            except OSError:
                pass

    def test_stop_retains_lock_until_run_thread_exits_then_releases(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine()
            lock_path = os.path.join(
                tmp, f'ds5hub-linux-engine-{os.getuid()}.lock')
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            eng._lock_fd = fd
            eng.running.set()
            release = threading.Event()

            def slow_runner():
                release.wait(2.0)

            thread = threading.Thread(target=slow_runner, daemon=True)
            thread.start()
            eng._run_thread = thread
            eng._join_thread = lambda _thread, _timeout: None
            eng.stop()
            self.assertIs(eng._lock_fd, fd)
            self.assertIs(eng._run_thread, thread)
            self.assertTrue(thread.is_alive())
            self.assertIn('保留', eng.status['error'] or '')

            probe = os.open(lock_path, os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)

            release.set()
            thread.join(1.0)
            eng.stop()
            self.assertIsNone(eng._lock_fd)
            self.assertIsNone(eng._run_thread)
            probe = os.open(lock_path, os.O_RDWR)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)

    def test_stop_defers_pipeline_teardown_while_run_thread_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine({'mic_denoise': False})
            lock_path = os.path.join(
                tmp, f'ds5hub-linux-engine-{os.getuid()}.lock')
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            eng._lock_fd = fd
            eng.running.set()
            link = FakeLink()
            mic = FakeMic()
            out = _FakeOut()
            eng.link = link
            eng._mic = mic
            eng._out = out
            teardown_calls = []
            orig_teardown = eng._teardown_pipeline

            def recording_teardown():
                teardown_calls.append('teardown')
                orig_teardown()

            eng._teardown_pipeline = recording_teardown
            release = threading.Event()

            def slow_run():
                release.wait(2.0)

            run_thread = threading.Thread(target=slow_run, daemon=True)
            run_thread.start()
            eng._run_thread = run_thread
            try:
                with mock.patch.object(
                        eng, '_join_thread', lambda _thread, _timeout: None):
                    eng.stop()
                self.assertEqual(teardown_calls, [])
                self.assertFalse(link.closed)
                self.assertFalse(mic.stopped)
                self.assertIs(eng.link, link)
                self.assertIs(eng._mic, mic)
                self.assertIs(eng._out, out)
                self.assertIs(eng._run_thread, run_thread)
                self.assertIs(eng._lock_fd, fd)
                self.assertIn('保留', eng.status['error'] or '')
                release.set()
                run_thread.join(1.0)
                eng.stop()
                self.assertEqual(teardown_calls, ['teardown'])
                self.assertTrue(link.closed)
                self.assertTrue(mic.stopped)
                self.assertIsNone(eng.link)
                self.assertIsNone(eng._mic)
                self.assertIsNone(eng._out)
                self.assertIsNone(eng._run_thread)
                self.assertIsNone(eng._lock_fd)
            finally:
                release.set()
                run_thread.join(1.0)
                if eng._lock_fd is not None:
                    try:
                        os.close(eng._lock_fd)
                    except OSError:
                        pass

    def test_start_reclaims_deferred_cleanup_and_stale_lock(self):
        class FakeThread:
            def __init__(self, *args, **kwargs):
                self.ident = None

            def start(self):
                self.ident = 123

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine({'mic_denoise': False})
            lock_path = os.path.join(
                tmp, f'ds5hub-linux-engine-{os.getuid()}.lock')
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            eng._lock_fd = fd
            link = FakeLink()
            mic = FakeMic()
            out = _FakeOut()
            eng.link = link
            eng._mic = mic
            eng._out = out
            eng._deferred_cleanup = True
            dead = threading.Thread(target=lambda: None, daemon=True)
            dead.start()
            dead.join(1.0)
            eng._run_thread = dead
            try:
                with mock.patch.dict(
                        os.environ, {'XDG_RUNTIME_DIR': tmp}, clear=False), \
                        mock.patch.object(eng, '_capture_default_sink_baseline'), \
                        mock.patch.object(eng, '_start_event_server'), \
                        mock.patch.object(engine_mod.threading, 'Thread',
                                          FakeThread):
                    self.assertTrue(eng.start())
                self.assertFalse(eng._deferred_cleanup)
                self.assertTrue(link.closed)
                self.assertTrue(mic.stopped)
                self.assertIsNone(eng.link)
                self.assertIsNone(eng._mic)
                self.assertIsNone(eng._out)
                self.assertTrue(eng.running.is_set())
                self.assertIsNot(eng._run_thread, dead)
                self.assertIsNotNone(eng._lock_fd)
                eng.stop()
                self.assertIsNone(eng._lock_fd)
            finally:
                if eng._lock_fd is not None:
                    try:
                        os.close(eng._lock_fd)
                    except OSError:
                        pass

    def test_bridge_blocking_start_does_not_hold_locks(self):
        eng = self._engine({'connection': 'auto', 'bridge_auto': True},
                           manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        started = threading.Event()
        release = threading.Event()

        class BlockingBridge:
            def __init__(self):
                self.running = False
                self.error = None
                self.stop_calls = 0

            def start(self):
                started.set()
                release.wait(2.0)
                self.running = True
                return True

            def stop(self):
                self.stop_calls += 1
                self.running = False

        bridge_ = BlockingBridge()
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[]), \
                mock.patch.object(engine_mod, 'find_device', return_value=raw), \
                mock.patch('ds5.bridge.Bridge', return_value=bridge_):
            step_thread = threading.Thread(
                target=eng._bridge_step, daemon=True)
            step_thread.start()
            self.assertTrue(started.wait(1.0))
            # State lock must be free while Bridge.start() blocks.
            probe_ready = threading.Event()

            def probe_lock():
                with eng._bridge_lifecycle.lock:
                    probe_ready.set()

            probe = threading.Thread(target=probe_lock, daemon=True)
            probe.start()
            self.assertTrue(probe_ready.wait(0.5))
            probe.join(1.0)
            stop_thread = threading.Thread(target=eng.stop, daemon=True)
            stop_thread.start()
            deadline = time.monotonic() + 1.0
            while ((not eng._stopping or eng.running.is_set())
                   and time.monotonic() < deadline):
                time.sleep(0.005)
            self.assertTrue(eng._stopping)
            self.assertFalse(eng.running.is_set())
            time.sleep(0.02)
            self.assertTrue(stop_thread.is_alive())
            # stop() must wait for the in-flight start without holding
            # _lifecycle_lock.
            lifecycle_ready = threading.Event()

            def probe_lifecycle():
                with eng._lifecycle_lock:
                    lifecycle_ready.set()

            probe2 = threading.Thread(target=probe_lifecycle, daemon=True)
            probe2.start()
            self.assertTrue(lifecycle_ready.wait(0.5))
            probe2.join(1.0)
            release.set()
            step_thread.join(2.0)
            stop_thread.join(2.0)
        self.assertFalse(step_thread.is_alive())
        self.assertFalse(stop_thread.is_alive())
        self.assertGreaterEqual(bridge_.stop_calls, 1)
        self.assertFalse(bridge_.running)
        self.assertIsNone(eng._bridge_lifecycle.current())
        self.assertEqual(eng.status['bridge'], 'off')

    def test_bridge_blocking_stop_does_not_hold_state_lock(self):
        eng = self._engine({'connection': 'auto', 'bridge_auto': False},
                           manage_bridge=True)
        eng.running.set()
        started = threading.Event()
        release = threading.Event()

        class BlockingStopBridge:
            def __init__(self):
                self.running = True
                self.error = None
                self.stop_calls = 0
                self.driver_state = None
                self.driver_error = None
                self.detach_error = None
                self.cleanup_errors = []
                self._attached = False
                self.attached_port = None

            def stop(self):
                self.stop_calls += 1
                started.set()
                release.wait(2.0)
                self.running = False

        bridge_ = BlockingStopBridge()
        eng._bridge_lifecycle.set_current(bridge_)
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[]):
            step_thread = threading.Thread(
                target=eng._bridge_step, daemon=True)
            step_thread.start()
            self.assertTrue(started.wait(1.0))
            probe_ready = threading.Event()

            def probe_lock():
                with eng._bridge_lifecycle.lock:
                    probe_ready.set()

            probe = threading.Thread(target=probe_lock, daemon=True)
            probe.start()
            self.assertTrue(probe_ready.wait(0.5))
            probe.join(1.0)
            release.set()
            step_thread.join(2.0)
        self.assertFalse(step_thread.is_alive())
        self.assertGreaterEqual(bridge_.stop_calls, 1)
        self.assertIsNone(eng._bridge_lifecycle.current())
        self.assertEqual(eng.status['bridge'], 'off')

    def test_concurrent_stop_calls_are_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine()
            lock_path = os.path.join(
                tmp, f'ds5hub-linux-engine-{os.getuid()}.lock')
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            eng._lock_fd = fd
            eng.running.set()
            link = FakeLink()
            eng.link = link
            server = mock.Mock()
            eng._event_server = server
            eng.status['event_port'] = 1234
            errors = []
            barrier = threading.Barrier(2)

            def call_stop():
                barrier.wait()
                try:
                    eng.stop()
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=call_stop, daemon=True)
                       for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(2.0)
            self.assertFalse(errors)
            for thread in threads:
                self.assertFalse(thread.is_alive())
            self.assertEqual(server.stop.call_count, 1)
            self.assertIsNone(eng._event_server)
            self.assertIsNone(eng.status['event_port'])
            self.assertTrue(link.closed)
            self.assertIsNone(eng._lock_fd)

    def test_bridge_cleanup_needs_retry_covers_cleanup_states(self):
        eng = self._engine(manage_bridge=True)
        lifecycle = eng._bridge_lifecycle
        base = {'driver_state': 'restored', 'hidden_modes': {},
                'driver_error': None, 'detach_error': None,
                'cleanup_errors': [], '_attached': False,
                'attached_port': None}
        self.assertFalse(lifecycle.cleanup_needs_retry(
            types.SimpleNamespace(**base)))
        for extra in (
                {'detach_error': 'vhci detach failed'},
                {'_attached': True},
                {'attached_port': '1-1'},
                {'driver_state': 'restore_failed'},
                {'driver_error': 'restore failed'},
                {'hidden_modes': {'/dev/input/event9': 0o600}},
        ):
            values = dict(base)
            values.update(extra)
            self.assertTrue(lifecycle.cleanup_needs_retry(
                types.SimpleNamespace(**values)))
        one_shot = dict(base)
        one_shot['cleanup_errors'] = [
            'backend stop_all failed', 'dev.close failed']
        self.assertFalse(lifecycle.cleanup_needs_retry(
            types.SimpleNamespace(**one_shot)))

    def test_stop_retries_failed_cleanup_once_and_keeps_visible_errors(self):
        eng = self._engine(manage_bridge=True)
        eng.running.set()

        class DetachFailBridge:
            def __init__(self, recover=False):
                self.running = False
                self._attached = True
                self.detach_error = 'vhci detach failed (1-1)'
                self.cleanup_errors = ['vhci detach failed (1-1)']
                self.driver_state = 'bound'
                self.driver_error = None
                self.hidden_modes = {}
                self.error = 'vhci detach failed (1-1)'
                self.stop_calls = 0
                self.recover = recover

            def stop(self):
                self.stop_calls += 1
                self.running = False
                if self.recover and self.stop_calls >= 2:
                    self._attached = False
                    self.detach_error = None
                    self.cleanup_errors = []
                    self.error = None

        failing = DetachFailBridge()
        eng._bridge_lifecycle.set_current(failing)
        eng.stop()
        self.assertEqual(failing.stop_calls, 2)
        self.assertIn('vhci detach failed',
                      eng.status['bridge_error'] or '')
        self.assertTrue(any('vhci detach failed' in msg
                            for msg in eng.status['bridge_cleanup_errors']))
        self.assertIs(eng._bridge_lifecycle.cleanup_retry, failing)

        eng2 = self._engine(manage_bridge=True)
        eng2.running.set()
        recovering = DetachFailBridge(recover=True)
        eng2._bridge_lifecycle.set_current(recovering)
        eng2.stop()
        self.assertEqual(recovering.stop_calls, 2)
        self.assertEqual(eng2.status['bridge_cleanup_errors'], [])
        self.assertIsNone(eng2._bridge_lifecycle.cleanup_retry)

    def test_teardown_waits_for_audio_thread_before_closing_and_resets_state(
            self):
        eng = self._engine()
        eng.running.set()
        order = []

        class RaisingTap:
            def close(self):
                order.append('tap.close')
                raise RuntimeError('tap close boom')

        class Out:
            def close(self):
                order.append('out.close')

        stop_event = threading.Event()

        def audio_worker():
            stop_event.wait(1.0)
            order.append('audio.exit')

        thread = threading.Thread(target=audio_worker, daemon=True)
        thread.start()
        eng._audio_stop = stop_event
        eng._audio_thread = thread
        eng._monitor_session.swap_tap(RaisingTap())
        eng._out = Out()
        eng._backend = object()
        eng.status.update(audio=True, haptics=True, monitor=True,
                          monitor_error='bad', audio_backend='pulse')
        eng._teardown_pipeline()
        self.assertFalse(thread.is_alive())
        self.assertTrue(stop_event.is_set())
        self.assertEqual(order[0], 'audio.exit')
        self.assertEqual(order[1:], ['tap.close', 'out.close'])
        self.assertIsNone(eng._monitor_session.tap_snapshot())
        self.assertIsNone(eng._out)
        self.assertIsNone(eng._backend)
        snap = eng._monitor_session.status()
        self.assertEqual(snap.captured_default, '')
        self.assertEqual(snap.channels, 2)
        self.assertEqual(snap.target, '')
        self.assertEqual(snap.mode, '')
        self.assertFalse(eng.status['audio'])
        self.assertFalse(eng.status['haptics'])
        self.assertFalse(eng.status['monitor'])
        self.assertIsNone(eng.status['monitor_error'])
        self.assertIsNone(eng.status['audio_backend'])
        self.assertIsNone(eng._audio_thread)

    def test_write_audio_skips_new_output_when_thread_stop_event_is_set(self):
        eng = self._engine()
        out = _FakeOut()
        eng._out = out
        stop_event = threading.Event()
        stop_event.set()
        eng._audio_local.stop_event = stop_event
        eng._write_audio(np.ones(HOP, dtype=np.float32),
                         np.ones(HOP, dtype=np.float32))
        self.assertIsNone(out.buf)

    def test_teardown_timeout_prevents_old_audio_thread_touching_new_output(
            self):
        eng = self._engine()
        eng.running.set()
        link = FakeLink()
        eng.link = link
        entered = threading.Event()
        release = threading.Event()

        class SlowDsp:
            def process(self, left, right):
                entered.set()
                release.wait(2.0)
                return left, right

        eng._engine = SlowDsp()
        old_out = _FakeOut()
        eng._out = old_out
        stop_event = threading.Event()
        eng._audio_stop = stop_event
        old_thread = threading.Thread(
            target=eng._audio_loop, kwargs={'stop_event': stop_event},
            daemon=True)
        eng._audio_thread = old_thread
        old_thread.start()
        self.assertTrue(entered.wait(1.0))

        started = time.monotonic()
        eng._teardown_pipeline()
        self.assertLess(time.monotonic() - started, 1.8)
        self.assertTrue(old_thread.is_alive())
        self.assertIn(old_thread, eng._retiring_audio_threads)
        self.assertIsNone(eng._out)
        self.assertIsNone(eng._audio_thread)

        new_out = _FakeOut()
        eng._out = new_out
        release.set()
        old_thread.join(1.0)
        self.assertFalse(old_thread.is_alive())
        self.assertIsNone(new_out.buf)
        eng.running.clear()

    def test_open_audio_replaces_alive_old_audio_thread(self):
        eng = self._engine()
        eng.running.set()
        link = FakeLink()
        link.dev = types.SimpleNamespace(path='/dev/hidraw0', bus='usb',
                                         virtual=True)
        eng.link = link
        old_stop = threading.Event()
        old_stop.set()
        release = threading.Event()

        def stubborn_old():
            release.wait(2.0)

        old_thread = threading.Thread(target=stubborn_old, daemon=True)
        old_thread.start()
        eng._audio_stop = old_stop
        eng._audio_thread = old_thread
        out = _FakeOut()
        out.sink = 'ds-sink'
        backend = _FakeAudioBackend(out=out, monitor_cap=False)
        dev = types.SimpleNamespace(path='/dev/hidraw0', bus='usb',
                                    virtual=True)
        card = {'id': 'Controller', 'index': 4,
                'device_path': '/sys/devices/vhci/card4'}
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[card]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend):
            self.assertTrue(eng._open_audio(dev))
        new_thread = eng._audio_thread
        try:
            self.assertIsNot(new_thread, old_thread)
            self.assertIsNot(eng._audio_stop, old_stop)
            self.assertTrue(_thread_alive(new_thread))
            self.assertTrue(old_stop.is_set())
            self.assertFalse(eng._audio_stop.is_set())
            self.assertIn(old_thread, eng._retiring_audio_threads)
            release.set()
            old_thread.join(1.0)
            eng._reap_retiring_audio_threads(0.1)
            self.assertNotIn(old_thread, eng._retiring_audio_threads)
        finally:
            release.set()
            eng._audio_stop.set()
            eng.running.clear()
            new_thread.join(1.0)

    def _pick_device(self, eng, devices, timeout=0.02):
        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=devices), \
                mock.patch.object(engine_mod.time, 'sleep'):
            return eng._pick_device(timeout=timeout)

    def test_pick_device_avoids_raw_bt_while_bridge_exists_not_running(self):
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        virt = types.SimpleNamespace(bus='usb', virtual=True,
                                     path='/dev/virt')
        for connection in ('bt', 'auto'):
            for devs in ([raw], [raw, virt], [virt]):
                with self.subTest(connection=connection, devs=devs):
                    eng = self._engine({'connection': connection},
                                       manage_bridge=True)
                    eng.running.set()
                    bridge = FakeBridge()
                    bridge.running = False
                    eng._bridge_lifecycle.set_current(bridge)
                    self.assertIsNone(self._pick_device(eng, devs))

    def test_pick_device_ignores_stale_virtual_usb_without_running_bridge(self):
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        virt = types.SimpleNamespace(bus='usb', virtual=True,
                                     path='/dev/virt')
        eng = self._engine({'connection': 'auto'}, manage_bridge=True)
        eng.running.set()
        eng._bridge_lifecycle.set_current(None)
        self.assertIsNone(self._pick_device(eng, [virt]))
        self.assertIs(self._pick_device(eng, [virt, raw]), raw)

        eng.config.data['connection'] = 'usb'
        self.assertIsNone(self._pick_device(eng, [virt]))

        eng.config.data['connection'] = 'auto'

        class StuckCleanup:
            driver_state = 'restore_failed'

            def stop(self):
                pass

        lifecycle = eng._bridge_lifecycle
        lifecycle.set_current(StuckCleanup())
        lifecycle.stop()
        self.assertIsNotNone(lifecycle.cleanup_retry)
        self.assertGreater(lifecycle.cleanup_retry_at, time.monotonic())
        self.assertIs(self._pick_device(eng, [raw]), raw)

    def test_apply_speaker_caches_signature_only_after_successful_send(self):
        eng = self._engine()

        class Link:
            def __init__(self):
                self.ok = False
                self.calls = []

            def send_output(self, **fields):
                self.calls.append(fields)
                return self.ok

        link = Link()
        eng.link = link
        eng._apply_speaker()
        self.assertEqual(len(link.calls), 1)
        self.assertIsNone(eng._control_session.speaker_sig)
        link.ok = True
        eng._apply_speaker()
        self.assertEqual(len(link.calls), 2)
        self.assertIsNotNone(eng._control_session.speaker_sig)
        eng._apply_speaker()
        self.assertEqual(len(link.calls), 2)

        old_sig = eng._control_session.speaker_sig
        eng.config.data['speaker_volume'] = 40
        link.ok = False
        eng._apply_speaker()
        self.assertEqual(len(link.calls), 3)
        self.assertEqual(eng._control_session.speaker_sig, old_sig)
        link.ok = True
        eng._apply_speaker()
        self.assertEqual(len(link.calls), 4)
        self.assertNotEqual(eng._control_session.speaker_sig, old_sig)

    def test_speaker_fields_tolerate_corrupted_config_values(self):
        eng = self._engine()
        for bad in (None, 'loud', float('nan'), float('inf'), [], True,
                    10 ** 400):
            with self.subTest(bad=bad):
                eng.config.data['speaker_volume'] = bad
                eng.config.data['speaker_preamp'] = bad
                fields = eng._speaker_fields()
                self.assertEqual(fields['speaker_volume'], 70)
                self.assertEqual(fields['headphone_volume'], 89)
                self.assertEqual(fields['audio_control2'], 6)
                self.assertEqual(fields['audio_control'], 3 << 4)
        eng.config.data['speaker_volume'] = 999
        eng.config.data['speaker_preamp'] = 99
        fields = eng._speaker_fields()
        self.assertEqual(fields['speaker_volume'], 100)
        self.assertEqual(fields['headphone_volume'], 0x7F)
        self.assertEqual(fields['audio_control2'], 7)
        eng.config.data['speaker_volume'] = -20
        fields = eng._speaker_fields()
        self.assertEqual(fields['speaker_volume'], 0)
        self.assertEqual(fields['headphone_volume'], 0)

    def test_one_shot_cleanup_errors_do_not_block_new_bridge(self):
        eng = self._engine({'connection': 'auto', 'bridge_auto': True},
                           manage_bridge=True)
        eng.running.set()

        class OneShotCleanupBridge(FakeBridge):
            def __init__(self):
                super().__init__()
                self.running = True
                self.driver_state = 'restored'
                self.driver_error = None
                self.hidden_modes = {}
                self.cleanup_errors = ['backend stop_all failed']
                self._attached = False
                self.attached_port = None
                self.detach_error = None

            def stop(self):
                self.stop_calls += 1
                self.running = False

        old = OneShotCleanupBridge()
        eng._bridge_lifecycle.set_current(old)
        lifecycle = eng._bridge_lifecycle
        lifecycle.stop()
        self.assertIsNone(lifecycle.cleanup_retry)
        self.assertIn('backend stop_all failed',
                      ' '.join(eng.status['bridge_cleanup_errors']))
        self.assertIn('backend stop_all failed',
                      eng.status['bridge_error'] or '')
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        created = []

        def make_bridge():
            b = FakeBridge()
            created.append(b)
            return b

        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=[]), \
                mock.patch.object(engine_mod, 'find_device',
                                  return_value=raw), \
                mock.patch('ds5.bridge.Bridge', side_effect=make_bridge):
            eng._bridge_step()
        self.assertEqual(len(created), 1)
        self.assertIs(eng._bridge_lifecycle.current(), created[0])
        self.assertTrue(eng._bridge_lifecycle.running())
        self.assertEqual(eng.status['bridge'], 'running')

    def test_private_lock_dir_fallback_without_xdg_runtime_dir(self):
        class FailingThread:
            def __init__(self, *args, **kwargs):
                self.ident = None

            def start(self):
                raise RuntimeError('thread start boom')

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        with tempfile.TemporaryDirectory() as home:
            eng = self._engine()
            env = {
                'HOME': home,
                'XDG_RUNTIME_DIR': '',
                'XDG_STATE_HOME': '',
                'XDG_CACHE_HOME': '',
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(eng, '_capture_default_sink_baseline'), \
                    mock.patch.object(eng, '_start_event_server'), \
                    mock.patch.object(engine_mod.threading, 'Thread',
                                      FailingThread):
                self.assertFalse(eng.start())
            lock_dir = os.path.join(
                home, '.local', 'state', 'ds5hub-linux')
            lock_path = os.path.join(
                lock_dir, f'ds5hub-linux-engine-{os.getuid()}.lock')
            self.assertEqual(eng._lock_path, lock_path)
            self.assertEqual(stat.S_IMODE(os.stat(lock_dir).st_mode), 0o700)
            self.assertEqual(os.stat(lock_dir).st_uid, os.getuid())
            self.assertEqual(stat.S_IMODE(os.stat(lock_path).st_mode), 0o600)
            self.assertNotEqual(
                os.path.dirname(lock_path), '/tmp')

    def test_private_lock_dir_ignores_symlink_state_and_falls_back_to_cache(
            self):
        class FailingThread:
            def __init__(self, *args, **kwargs):
                self.ident = None

            def start(self):
                raise RuntimeError('thread start boom')

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as other:
            state_parent = os.path.join(home, '.local', 'state')
            os.makedirs(state_parent)
            os.symlink(other, os.path.join(state_parent, 'ds5hub-linux'))
            eng = self._engine()
            env = {
                'HOME': home,
                'XDG_RUNTIME_DIR': '',
                'XDG_STATE_HOME': '',
                'XDG_CACHE_HOME': '',
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(eng, '_capture_default_sink_baseline'), \
                    mock.patch.object(eng, '_start_event_server'), \
                    mock.patch.object(engine_mod.threading, 'Thread',
                                      FailingThread):
                self.assertFalse(eng.start())
            cache_dir = os.path.join(home, '.cache', 'ds5hub-linux')
            self.assertEqual(
                eng._lock_path,
                os.path.join(
                    cache_dir,
                    f'ds5hub-linux-engine-{os.getuid()}.lock'))
            self.assertEqual(
                stat.S_IMODE(os.stat(cache_dir).st_mode), 0o700)

    def test_private_lock_dir_uses_xdg_state_home_when_set(self):
        class FailingThread:
            def __init__(self, *args, **kwargs):
                self.ident = None

            def start(self):
                raise RuntimeError('thread start boom')

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as state_home:
            eng = self._engine()
            env = {
                'HOME': home,
                'XDG_RUNTIME_DIR': '',
                'XDG_STATE_HOME': state_home,
                'XDG_CACHE_HOME': '',
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(eng, '_capture_default_sink_baseline'), \
                    mock.patch.object(eng, '_start_event_server'), \
                    mock.patch.object(engine_mod.threading, 'Thread',
                                      FailingThread):
                self.assertFalse(eng.start())
            lock_dir = os.path.join(state_home, 'ds5hub-linux')
            self.assertEqual(
                eng._lock_path,
                os.path.join(
                    lock_dir,
                    f'ds5hub-linux-engine-{os.getuid()}.lock'))
            self.assertEqual(stat.S_IMODE(os.stat(lock_dir).st_mode), 0o700)

    def test_lock_uses_tmp_fallback_only_when_home_unavailable(self):
        eng = self._engine()
        env = {
            'HOME': '',
            'XDG_RUNTIME_DIR': '',
            'XDG_STATE_HOME': '',
            'XDG_CACHE_HOME': '',
        }
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(engine_mod.os, 'open',
                                  return_value=123) as open_mock, \
                mock.patch.object(engine_mod.os, 'close'), \
                mock.patch.object(engine_mod.fcntl, 'flock',
                                  side_effect=OSError('flock unavailable')):
            self.assertFalse(eng.start())
        open_mock.assert_called_once()
        self.assertEqual(
            eng._lock_path,
            f'/tmp/ds5hub-linux-engine-{os.getuid()}.lock')

    def test_private_lock_dir_rejects_insecure_mode_and_falls_back_to_cache(
            self):
        class FailingThread:
            def __init__(self, *args, **kwargs):
                self.ident = None

            def start(self):
                raise RuntimeError('thread start boom')

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        with tempfile.TemporaryDirectory() as home:
            state_dir = os.path.join(
                home, '.local', 'state', 'ds5hub-linux')
            os.makedirs(state_dir)
            os.chmod(state_dir, 0o755)
            eng = self._engine()
            env = {
                'HOME': home,
                'XDG_RUNTIME_DIR': '',
                'XDG_STATE_HOME': '',
                'XDG_CACHE_HOME': '',
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(eng, '_capture_default_sink_baseline'), \
                    mock.patch.object(eng, '_start_event_server'), \
                    mock.patch.object(engine_mod.threading, 'Thread',
                                      FailingThread):
                self.assertFalse(eng.start())
            cache_dir = os.path.join(home, '.cache', 'ds5hub-linux')
            self.assertEqual(
                eng._lock_path,
                os.path.join(
                    cache_dir,
                    f'ds5hub-linux-engine-{os.getuid()}.lock'))
            self.assertEqual(stat.S_IMODE(os.stat(state_dir).st_mode), 0o755)
            self.assertEqual(
                stat.S_IMODE(os.stat(cache_dir).st_mode), 0o700)

    def test_audio_close_operations_release_io_lock_before_close(self):
        def guarded_closer(eng):
            entered = threading.Event()
            acquired = threading.Event()
            result = []

            def probe():
                entered.wait(1.0)
                with eng._audio_io_lock:
                    acquired.set()

            thread = threading.Thread(target=probe, daemon=True)
            thread.start()

            def close():
                entered.set()
                result.append(acquired.wait(0.5))

            return (types.SimpleNamespace(close=close), result, thread)

        # MonitorSession.swap_tap
        eng = self._engine()
        closer, result, thread = guarded_closer(eng)
        eng._monitor_session.swap_tap(closer)
        eng._monitor_session.swap_tap(None)
        thread.join(1.0)
        self.assertIsNone(eng._monitor_session.tap_snapshot())
        self.assertEqual(result, [True])

        # _drop_audio_output
        eng = self._engine()
        closer, result, thread = guarded_closer(eng)
        eng._out = closer
        eng._drop_audio_output()
        thread.join(1.0)
        self.assertIsNone(eng._out)
        self.assertEqual(result, [True])

        # _teardown_pipeline
        eng = self._engine()
        tap_closer, tap_result, tap_thread = guarded_closer(eng)
        out_closer, out_result, out_thread = guarded_closer(eng)
        eng._monitor_session.swap_tap(tap_closer)
        eng._out = out_closer
        eng._teardown_pipeline()
        tap_thread.join(1.0)
        out_thread.join(1.0)
        self.assertIsNone(eng._monitor_session.tap_snapshot())
        self.assertIsNone(eng._out)
        self.assertEqual(tap_result, [True])
        self.assertEqual(out_result, [True])

    def test_ensure_audio_target_does_not_hold_io_lock_during_external_io(
            self):
        eng = self._engine()
        entered = threading.Event()
        release = threading.Event()
        wrote = threading.Event()

        class BlockingEnsureOut(_FakeOut):
            is_open = True

            def write_floats(self, frames):
                super().write_floats(frames)
                wrote.set()

            def ensure_target(self):
                entered.set()
                release.wait(1.0)
                return True

            def close(self):
                pass

        out = BlockingEnsureOut()
        eng._out = out
        eng._using_pw = True
        result = {}
        worker = threading.Thread(
            target=lambda: result.setdefault(
                'ok', eng._ensure_audio_target()),
            daemon=True)
        worker.start()
        self.assertTrue(entered.wait(1.0))
        # The 10 ms audio path must keep running while ensure_target blocks.
        eng._write_audio(np.ones(HOP, dtype=np.float32),
                         np.ones(HOP, dtype=np.float32))
        self.assertTrue(wrote.is_set())
        lock_free = threading.Event()

        def probe():
            with eng._audio_io_lock:
                lock_free.set()

        probe_thread = threading.Thread(target=probe, daemon=True)
        probe_thread.start()
        self.assertTrue(lock_free.wait(0.5))
        probe_thread.join(0.5)
        release.set()
        worker.join(1.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(result.get('ok'))
        self.assertIs(eng._out, out)

    def test_ensure_audio_target_ignores_stale_failure_after_output_dropped(
            self):
        eng = self._engine()
        entered = threading.Event()
        release = threading.Event()
        closed = []

        class BlockingFailureOut:
            is_open = True

            def ensure_target(self):
                entered.set()
                release.wait(1.0)
                raise RuntimeError('old stream closed')

            def close(self):
                closed.append(True)

        old = BlockingFailureOut()
        new = _FakeOut()
        eng._out = old
        eng._using_pw = True
        result = {}
        worker = threading.Thread(
            target=lambda: result.setdefault(
                'ok', eng._ensure_audio_target()),
            daemon=True)
        worker.start()
        self.assertTrue(entered.wait(1.0))
        self.assertTrue(eng._drop_audio_output(expected=old))
        self.assertEqual(closed, [True])
        with eng._audio_io_lock:
            eng._out = new
        release.set()
        worker.join(1.0)
        self.assertFalse(worker.is_alive())
        self.assertFalse(result.get('ok'))
        self.assertIs(eng._out, new)
        self.assertNotIn('old stream closed', eng.status['error'] or '')


class EngineRoutingIntegrationTests(unittest.TestCase):
    def _config(self):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump({'mic_denoise': False}, tmp)
            tmp.close()
            return Config(tmp.name)
        finally:
            os.unlink(tmp.name)

    def _engine(self, clock=None):
        eng = Engine(self._config(), manage_bridge=False, clock=clock)
        eng.running.set()
        return eng

    def _dev(self):
        return types.SimpleNamespace(path='/dev/hidraw0', bus='usb',
                                     virtual=True)

    def _cleanup(self, eng):
        try:
            eng._teardown_pipeline()
        except Exception:
            pass

    def test_drop_audio_output_resets_routing_outside_audio_io_lock(self):
        eng = self._engine()
        eng._out = _FakeOut()
        ownership = []
        original = eng._routing.reset_status_fields

        def reset():
            ownership.append(eng._audio_io_lock._is_owned())
            return original()

        eng._routing.reset_status_fields = reset
        self.assertTrue(eng._drop_audio_output())
        self.assertEqual(ownership, [False])
        self.assertEqual(eng.status['default_sink'], '')
        self.assertFalse(eng.status['default_sink_is_dualsense'])
        self.assertIsNone(eng.status['default_sink_warning'])
        self.assertFalse(eng.status['default_sink_restored'])
        self.assertFalse(eng.status['can_switch_default_sink'])

    def test_drop_and_inflight_observe_converges_to_cleared_state(self):
        eng = self._engine()
        eng._out = _FakeOut()
        gate = (threading.Event(), threading.Event())

        class BlockingBackend(_FakeAudioBackend):
            def default_sink(self):
                self.calls.append(('default_sink',))
                gate[0].set()
                gate[1].wait(2.0)
                return 'builtin-sink'

        backend = BlockingBackend(default_sink='builtin-sink')
        results = []

        def observe():
            results.append(eng._observe_default_snapshot(
                backend=backend, wait=False))

        thread = threading.Thread(target=observe, daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        try:
            self.assertTrue(eng._drop_audio_output())
        finally:
            gate[1].set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertFalse(results[0].fresh)
        self.assertEqual(eng.status['default_sink'], '')
        self.assertFalse(eng.status['default_sink_restored'])
        self.assertFalse(eng.status['can_switch_default_sink'])
        self.assertEqual(
            [c for c in backend.calls if c[0] == 'set_default_sink'], [])

    def test_refresh_tap_skips_nonfresh_observe_without_publishing(self):
        eng = self._engine()
        eng._out = _FakeOut()
        backend = _FakeAudioBackend(
            default_sink='builtin-sink', monitor_cap=False,
            monitor_reason='unavailable')
        eng._backend = backend
        eng.status['default_sink'] = 'kept'
        gate = (threading.Event(), threading.Event())

        class SlowCommands:
            def default_sink(self):
                gate[0].set()
                gate[1].wait(2.0)
                return 'usb-DualSense'

            def list_sinks(self):
                return ['builtin-sink', 'usb-DualSense']

            def set_default_sink(self, name):
                return True

        results = []
        thread = threading.Thread(
            target=lambda: results.append(eng._routing.observe(
                SlowCommands(), wait=True)),
            daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        try:
            eng._monitor_session.refresh()
            self.assertEqual(eng.status['default_sink'], 'kept')
            self.assertEqual(backend.calls, [])
        finally:
            gate[1].set()
            thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())

    def test_open_audio_nonfresh_observe_continues_without_publishing(self):
        eng = self._engine()
        out = _FakeOut()
        out.sink = 'ds-sink'
        backend = _FakeAudioBackend(
            out=out, default_sink='builtin-sink',
            sinks=['builtin-sink', 'ds-sink'], monitor_cap=False)
        card = {'id': 'Controller', 'index': 4,
                'device_path': '/sys/devices/vhci/card4'}
        stale = types.SimpleNamespace(fresh=False, default_sink='stale')
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[card]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend), \
                mock.patch.object(eng._routing, 'observe',
                                  return_value=stale):
            self.assertTrue(eng._open_audio(self._dev()))
        self.assertTrue(eng.status['audio'])
        self.assertTrue(eng.status['haptics'])
        self.assertEqual(eng.status['default_sink'], '')
        self.assertFalse(eng.status['default_sink_restored'])
        self._cleanup(eng)

    def test_switch_default_engine_epoch_change_not_published(self):
        eng = self._engine()
        gate = (threading.Event(), threading.Event())

        class BlockingSetBackend(_FakeAudioBackend):
            def set_default_sink(self, name):
                self.calls.append(('set_default_sink', name))
                gate[0].set()
                gate[1].wait(2.0)
                self.default_sink_value = name
                return True

        backend = BlockingSetBackend(
            default_sink='usb-DualSense',
            sinks=['builtin-sink', 'usb-DualSense'])
        eng._backend = backend
        results = []
        thread = threading.Thread(
            target=lambda: results.append(eng.switch_default_sink()),
            daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        try:
            eng._routing.reset_status_fields()
        finally:
            gate[1].set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0], 'builtin-sink')
        self.assertEqual(backend.default_sink_value, 'builtin-sink')
        self.assertEqual(eng.status['default_sink'], '')
        self.assertFalse(eng.status['default_sink_restored'])

    def test_observe_backend_none_returns_nonfresh_snapshot_no_publish(self):
        eng = self._engine()
        eng.status['default_sink'] = 'sentinel'
        snap = eng._observe_default_snapshot(backend=None)
        self.assertFalse(snap.fresh)
        self.assertEqual(eng.status['default_sink'], 'sentinel')
        self.assertEqual(eng._observe_default_sink(backend=None), '')
        self.assertEqual(eng.status['default_sink'], 'sentinel')

    def test_shared_routing_custom_virtual_claim_restores_baseline(self):
        eng = self._engine()
        eng._mic = types.SimpleNamespace(sink_name='custom-mic-sink')

        class Seed:
            def default_sink(self):
                return 'builtin-sink'

            def list_sinks(self):
                return []

            def set_default_sink(self, name):
                return False

        eng._routing.capture_baseline(Seed(), wait=True)
        token = eng._routing.claim_virtual_sink(
            'custom-mic-sink', 'builtin-sink')
        self.assertTrue(token)
        backend = _FakeAudioBackend(
            default_sink='custom-mic-sink',
            sinks=['builtin-sink', 'custom-mic-sink'])
        eng._backend = backend
        snap = eng._observe_default_snapshot(backend=backend, wait=True)
        self.assertTrue(snap.fresh)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertTrue(snap.restored)
        self.assertEqual(eng.status['default_sink'], 'builtin-sink')
        self.assertTrue(eng.status['default_sink_restored'])
        self.assertEqual(
            eng._routing.virtual_target('custom-mic-sink'), 'builtin-sink')
        self.assertIsNone(eng._routing.mic_error('custom-mic-sink'))

        # Mid-run takeover is restored through the shared routing ensure path.
        backend.default_sink_value = 'custom-mic-sink'
        self.assertTrue(eng._routing.ensure_virtual_sink(
            BackendSinkCommands(backend), 'custom-mic-sink',
            force=True, wait=True))
        self.assertEqual(backend.default_sink_value, 'builtin-sink')
        self.assertEqual(
            eng._routing.virtual_target('custom-mic-sink'), 'builtin-sink')
        self.assertIsNone(eng._routing.mic_error('custom-mic-sink'))

    def test_exact_output_sink_claim_restore_keeps_baseline_and_ds_manual(self):
        class FakeClock:
            def __init__(self, now=100.0):
                self.now = float(now)

            def __call__(self):
                return self.now

            def advance(self, delta):
                self.now += float(delta)

        clock = FakeClock(100.0)
        eng = self._engine(clock=clock)
        _seed_baseline(eng, 'builtin-sink')
        out = _FakeOut()
        out.sink = 'ds-sink'
        backend = _FakeAudioBackend(
            out=out, default_sink='builtin-sink',
            sinks=['builtin-sink', 'ds-sink'])
        card = {'id': 'Controller', 'index': 4,
                'device_path': '/sys/devices/vhci/card4'}
        try:
            with mock.patch('ds5.audio.list_dualsense_cards',
                            return_value=[card]), \
                    mock.patch('ds5.audio_backend.select_backend',
                               return_value=backend):
                self.assertTrue(eng._open_audio(self._dev()))
            self.assertEqual(eng._sink, 'ds-sink')
            self.assertEqual(eng._routing.snapshot().baseline, 'builtin-sink')
            clock.advance(4.0)  # restore window expired
            self.assertTrue(eng._routing.claim_virtual_sink(
                'ds5-mic-dn', 'ds-sink'))
            backend.default_sink_value = 'ds5-mic-dn'
            # MicBridge's ensure passes no output_sink; Engine stored it.
            self.assertTrue(eng._routing.ensure_virtual_sink(
                BackendSinkCommands(backend), 'ds5-mic-dn',
                force=True, wait=True))
            snap = eng._routing.snapshot()
            self.assertEqual(snap.default_sink, 'ds-sink')
            self.assertTrue(snap.is_dualsense)
            self.assertEqual(snap.warning, WARNING_DUALSENSE)
            self.assertFalse(snap.restored)
            self.assertTrue(snap.can_switch)
            self.assertEqual(snap.switch_target, 'builtin-sink')
            self.assertTrue(snap.manual_dualsense)
            self.assertEqual(snap.baseline, 'builtin-sink')

            observed = eng._observe_default_snapshot(
                backend=backend, wait=True)
            self.assertTrue(observed.fresh)
            self.assertEqual(observed.default_sink, 'ds-sink')
            self.assertTrue(observed.is_dualsense)
            self.assertEqual(observed.warning, WARNING_DUALSENSE)
            self.assertFalse(observed.restored)
            self.assertEqual(observed.baseline, 'builtin-sink')
            self.assertTrue(eng.status['default_sink_is_dualsense'])
            self.assertEqual(eng.status['default_sink'], 'ds-sink')
            self.assertIsNotNone(eng.status['default_sink_warning'])
            self.assertFalse(eng.status['default_sink_restored'])
            self.assertTrue(eng.status['can_switch_default_sink'])
        finally:
            self._cleanup(eng)

    def test_switch_default_to_dualsense_clears_routing_baseline(self):
        eng = self._engine()
        _seed_baseline(eng, 'builtin-sink')
        backend = _FakeAudioBackend(
            default_sink='ds5-mic-dn', sinks=['usb-DualSense'])
        eng._backend = backend
        eng._sink = 'usb-DualSense'
        self.assertEqual(eng.switch_default_sink(), 'usb-DualSense')
        snap = eng._routing.snapshot()
        self.assertEqual(snap.default_sink, 'usb-DualSense')
        self.assertTrue(snap.is_dualsense)
        self.assertEqual(snap.warning, WARNING_DUALSENSE)
        self.assertTrue(snap.manual_dualsense)
        self.assertEqual(snap.baseline, '')
        self.assertTrue(eng.status['default_sink_is_dualsense'])
        self.assertIsNotNone(eng.status['default_sink_warning'])
        self.assertFalse(eng.status['default_sink_restored'])
        self.assertFalse(eng.status['can_switch_default_sink'])



class _CapabilityFakeLink:
    def __init__(self, raw=None, error=None, with_get_feature=True):
        self.raw = raw
        self.error = error
        self.calls = []
        self.battery = None
        self.stop = threading.Event()
        self.sent = []
        self.closed = False
        if with_get_feature:
            self.get_feature = self._get_feature

    def _get_feature(self, report_id, size=64):
        self.calls.append((report_id, size))
        if self.error is not None:
            raise self.error
        if self.raw is None:
            raise OSError('no feature')
        return self.raw[:size]

    def send_output(self, **fields):
        self.sent.append(fields)
        return True

    def close(self):
        self.closed = True
        self.stop.set()


class _SnapshotBridge:
    def __init__(self, identity, firmware):
        self.identity = identity
        self.firmware = firmware

    def identity_snapshot(self):
        return self.identity

    def firmware_snapshot(self):
        return self.firmware


class EngineCapabilitiesTests(unittest.TestCase):
    def _config(self, values=None):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        try:
            json.dump(values or {}, tmp)
            tmp.close()
            return Config(tmp.name)
        finally:
            os.unlink(tmp.name)

    def _engine(self, values=None, identity_store=None):
        eng = Engine(self._config(values), manage_bridge=False,
                     identity_store=identity_store)
        eng._engine = _FakeDsp()
        return eng

    @staticmethod
    def _raw():
        data = bytearray(64)
        data[0] = 0x20
        data[1:12] = b'Jul  4 2025'
        data[12:20] = b'10:38:40'
        data[20:22] = (3).to_bytes(2, 'little')
        data[22:24] = (0x0B).to_bytes(2, 'little')
        data[24:28] = (0x0B00).to_bytes(4, 'little')
        data[28:32] = (0x011007).to_bytes(4, 'little')
        data[44:46] = (0x48).to_bytes(2, 'little')
        data[46] = 1
        return bytes(data)

    @staticmethod
    def _usb_dev(serial='SECRET-USB-SERIAL-123', product=0x0CE6):
        return types.SimpleNamespace(
            path='/dev/hidraw0', product=product, vendor=0x054C,
            bus='usb', virtual=False, uniq=serial, serial=serial)

    @staticmethod
    def _virtual_dev(uniq='aa:bb:cc:dd:ee:ff', product=0x0CE6):
        return types.SimpleNamespace(
            path='/dev/hidraw9', product=product, vendor=0x054C,
            bus='usb', virtual=True, uniq=uniq, serial='VIRTUAL-SERIAL')

    def test_usb_live_0x20_publishes_capabilities_privacy_safe(self):
        from ds5.capabilities import CAPABILITY_KEYS, LINK_USB_WIRED
        from ds5.device_identity import (
            FIRMWARE_SOURCE_USB_LIVE, IdentityStore,
        )
        from ds5.runtime_status import SCHEMA_VERSION
        with tempfile.TemporaryDirectory() as tmp:
            store = IdentityStore(os.path.join(tmp, 'identity'))
            eng = self._engine(
                {'device_capabilities_enabled': True},
                identity_store=store)
            dev = self._usb_dev()
            link = _CapabilityFakeLink(raw=self._raw())
            eng._collect_device_snapshots(dev, link)
            self.assertEqual(link.calls, [(0x20, 64)])
            caps = eng.device_capabilities()
            self.assertIsNotNone(caps)
            self.assertEqual(caps.schema, 1)
            self.assertEqual(caps.model, 'DualSense')
            self.assertEqual(caps.link_kind, LINK_USB_WIRED)
            self.assertEqual(caps.identity.source, 'usb_serial')
            self.assertRegex(caps.identity.device_key, r'^[0-9a-f]{32}$')
            self.assertEqual(caps.firmware.source, FIRMWARE_SOURCE_USB_LIVE)
            self.assertTrue(caps.firmware.usable_for_profile)
            self.assertRegex(caps.firmware.fingerprint, r'^[0-9a-f]{64}$')
            self.assertEqual(eng.device_identity().device_key,
                             caps.identity.device_key)

            rt = eng.runtime_status()
            overview = rt.overview()
            debug = rt.debug()
            self.assertEqual(SCHEMA_VERSION, 1)
            self.assertIn('capabilities', overview)
            self.assertIn('capabilities', debug)
            self.assertEqual(set(overview['capabilities']),
                             set(CAPABILITY_KEYS))
            self.assertEqual(overview['capabilities'], caps.as_dict())
            self.assertEqual(debug['capabilities'], caps.as_dict())
            for name in ('haptics', 'live', 'input', 'calibration'):
                self.assertNotIn('capabilities', getattr(rt, name)())
            text = (json.dumps(caps.as_dict()) + json.dumps(overview)
                    + json.dumps(debug) + repr(caps) + repr(eng.status))
            self.assertNotIn('SECRET-USB-SERIAL-123', text)

    def test_capabilities_switch_off_adds_no_runtime_status_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            from ds5.device_identity import IdentityStore
            store = IdentityStore(os.path.join(tmp, 'identity'))
            eng = self._engine({}, identity_store=store)
            dev = self._usb_dev()
            link = _CapabilityFakeLink(raw=self._raw())
            eng._collect_device_snapshots(dev, link)
            # Default disabled path performs no feature I/O and publishes none.
            self.assertEqual(link.calls, [])
            self.assertIsNone(eng.device_capabilities())
            self.assertIsNone(eng.device_identity())
            rt = eng.runtime_status()
            self.assertNotIn('capabilities', rt.overview())
            self.assertNotIn('capabilities', rt.debug())
            for name in ('haptics', 'live', 'input', 'calibration'):
                self.assertNotIn('capabilities', getattr(rt, name)())

    def test_haptic_compensation_generates_identity_with_caps_off(self):
        from ds5.device_identity import IdentityStore
        with tempfile.TemporaryDirectory() as tmp:
            store = IdentityStore(os.path.join(tmp, 'identity'))
            eng = self._engine({
                'device_capabilities_enabled': False,
                'haptic_compensation_enabled': True,
            }, identity_store=store)
            dev = self._usb_dev()
            link = _CapabilityFakeLink(raw=self._raw())
            eng._collect_device_snapshots(dev, link)
            identity = eng.device_identity()
            self.assertIsNotNone(identity)
            self.assertEqual(identity.source, 'usb_serial')
            self.assertRegex(identity.device_key, r'^[0-9a-f]{32}$')
            self.assertIsNone(eng.device_capabilities())
            self.assertNotIn('capabilities', eng.runtime_status().overview())
            self.assertNotIn('capabilities', eng.runtime_status().debug())

    def test_virtual_usb_uses_bridge_snapshot_without_padlink_feature_call(self):
        from ds5.device_identity import (
            BridgeIdentity, FIRMWARE_SOURCE_BRIDGE_LIVE, FirmwareSnapshot,
            IdentityStore,
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = IdentityStore(os.path.join(tmp, 'identity'))
            eng = self._engine(
                {'device_capabilities_enabled': True},
                identity_store=store)
            dev = self._virtual_dev()
            link = _CapabilityFakeLink(error=AssertionError('must not read'))
            fw = FirmwareSnapshot(
                source=FIRMWARE_SOURCE_BRIDGE_LIVE,
                build_date='Jul  4 2025', fingerprint='f' * 64,
                usable_for_profile=True)
            bridge_identity = BridgeIdentity(
                device_key='a' * 32, source='bt_bridge_virtual_usb',
                model='DualSense', transport='bt_bridge_virtual_usb',
                link_kind='bt_bridge_virtual_usb', virtual_busid='1-1',
                virtual_serial_present=False,
                firmware_fingerprint='f' * 64)
            eng._bridge_lifecycle.set_current(_SnapshotBridge(bridge_identity, fw))
            eng._collect_device_snapshots(dev, link)
            self.assertEqual(link.calls, [])
            caps = eng.device_capabilities()
            self.assertEqual(caps.link_kind, 'bt_bridge_virtual_usb')
            self.assertEqual(caps.identity.device_key, 'a' * 32)
            self.assertEqual(caps.identity.source, 'bt_bridge_virtual_usb')
            self.assertEqual(caps.firmware.source, FIRMWARE_SOURCE_BRIDGE_LIVE)
            self.assertTrue(caps.firmware.usable_for_profile)
            self.assertEqual(caps.firmware.fingerprint, 'f' * 64)
            self.assertNotIn('aa:bb:cc:dd:ee:ff',
                             json.dumps(caps.as_dict()))

            # No active bridge -> unknown identity/firmware, still no 0x20 I/O.
            eng._bridge_lifecycle.set_current(None)
            eng._collect_device_snapshots(dev, link)
            self.assertEqual(link.calls, [])
            caps2 = eng.device_capabilities()
            self.assertEqual(caps2.identity.source, 'unknown')
            self.assertEqual(caps2.identity.device_key, '')
            self.assertEqual(caps2.firmware.source, 'unknown')
            self.assertFalse(caps2.firmware.usable_for_profile)

    def test_virtual_bridge_snapshot_refreshes_on_tick_without_physical_io(self):
        from ds5.device_identity import (
            BridgeIdentity, FIRMWARE_SOURCE_BRIDGE_LIVE,
            FIRMWARE_SOURCE_UNKNOWN, FirmwareSnapshot,
        )
        eng = self._engine({'device_capabilities_enabled': True})
        dev = self._virtual_dev()
        link = _CapabilityFakeLink(error=AssertionError('must not read'))
        link.dev = dev
        bridge_identity = BridgeIdentity(
            device_key='b' * 32, source='bt_bridge_virtual_usb',
            model='DualSense', transport='bt_bridge_virtual_usb',
            link_kind='bt_bridge_virtual_usb', virtual_busid='1-1',
            firmware_fingerprint='')
        bridge = _SnapshotBridge(
            bridge_identity, FirmwareSnapshot.unknown_snapshot())
        eng.link = link
        eng._bridge_lifecycle.set_current(bridge)
        eng._collect_device_snapshots(dev, link)
        self.assertEqual(eng.device_capabilities().firmware.source,
                         FIRMWARE_SOURCE_UNKNOWN)
        bridge.firmware = FirmwareSnapshot(
            source=FIRMWARE_SOURCE_BRIDGE_LIVE,
            fingerprint='c' * 64, usable_for_profile=True)
        eng.running.set()
        with mock.patch.object(eng, '_discard_pending_events'), \
                mock.patch.object(eng, '_apply_speaker'), \
                mock.patch.object(eng, '_open_audio'), \
                mock.patch.object(eng, '_refresh_tap_if_needed'), \
                mock.patch.object(eng, '_ensure_audio_target'), \
                mock.patch.object(eng, '_refresh_sink_volume'), \
                mock.patch.object(eng, '_sync_mic'):
            eng._tick()
        caps = eng.device_capabilities()
        self.assertEqual(caps.firmware.source, FIRMWARE_SOURCE_BRIDGE_LIVE)
        self.assertEqual(caps.firmware.fingerprint, 'c' * 64)
        self.assertTrue(caps.firmware.usable_for_profile)
        self.assertEqual(link.calls, [])
        eng.running.clear()

    def test_usb_live_failure_short_and_exception_degrade_unknown(self):
        from ds5.device_identity import FIRMWARE_SOURCE_UNKNOWN
        cases = (
            {'error': OSError('read failed')},
            {'raw': self._raw()[:40]},
            {'raw': b'\x21' + bytes(63)},
            {'with_get_feature': False},
        )
        for index, kwargs in enumerate(cases):
            with self.subTest(case=index):
                eng = self._engine({'device_capabilities_enabled': True})
                dev = self._usb_dev(serial=f'SERIAL-{index:04d}')
                link = _CapabilityFakeLink(**kwargs)
                eng._collect_device_snapshots(dev, link)
                caps = eng.device_capabilities()
                self.assertEqual(caps.firmware.source,
                                 FIRMWARE_SOURCE_UNKNOWN)
                self.assertFalse(caps.firmware.usable_for_profile)
                self.assertEqual(caps.firmware.fingerprint, '')
                self.assertRegex(caps.identity.device_key, r'^[0-9a-f]{32}$')
                if kwargs.get('with_get_feature', True):
                    self.assertEqual(link.calls, [(0x20, 64)])
                else:
                    self.assertEqual(link.calls, [])

    def test_close_link_clears_published_snapshots(self):
        eng = self._engine({'device_capabilities_enabled': True})
        dev = self._usb_dev()
        link = _CapabilityFakeLink(raw=self._raw())
        eng.link = link
        eng._collect_device_snapshots(dev, link)
        self.assertIsNotNone(eng.device_capabilities())
        eng._close_link(link)
        self.assertIsNone(eng.device_capabilities())
        self.assertIsNone(eng.device_identity())
        self.assertNotIn('capabilities', eng.runtime_status().overview())
        self.assertNotIn('capabilities', eng.runtime_status().debug())

    def test_runtime_status_and_logs_do_not_leak_raw_serial_or_mac(self):
        import logging
        from io import StringIO
        from ds5.device_identity import IdentityStore
        raw_serial = 'SUPER-SECRET-USB-SERIAL'
        raw_mac = 'de:ad:be:ef:12:34'
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger('ds5.engine')
        logger.addHandler(handler)
        old_level = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = IdentityStore(os.path.join(tmp, 'identity'))
                eng = self._engine(
                    {'device_capabilities_enabled': True},
                    identity_store=store)
                dev = self._usb_dev(serial=raw_serial)
                link = _CapabilityFakeLink(raw=self._raw())
                eng._collect_device_snapshots(dev, link)
                text = (json.dumps(eng.device_capabilities().as_dict())
                        + json.dumps(eng.runtime_status().overview())
                        + json.dumps(eng.runtime_status().debug())
                        + repr(eng.device_identity()) + stream.getvalue())
                self.assertNotIn(raw_serial, text)
                self.assertNotIn(raw_mac, text)
                for root, _dirs, files in os.walk(os.path.join(tmp, 'identity')):
                    for name in files:
                        self.assertNotIn(raw_serial, name)
                        self.assertNotIn(raw_mac, name)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)

if __name__ == '__main__':
    unittest.main()
