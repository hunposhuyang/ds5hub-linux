"""Engine routing and monitor-tap tests (no hardware)."""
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

from ds5 import audio  # noqa: E402
from ds5.audio import MonitorTap, PwOut  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5 import engine as engine_mod  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402


class _FakeDsp:
    def process(self, left, right):
        return (left * 0.5).astype(np.float32), (right * 0.5).astype(np.float32)


class _FakeOut:
    def __init__(self):
        self.buf = None

    def write_floats(self, frames):
        self.buf = np.array(frames, copy=True)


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
        with mock.patch.object(engine_mod.os, 'open', return_value=123) as open_mock, \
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
        self.assertEqual(eng.order[:2], ['run.exit', 'audio.exit'])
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
        eng._tap = None
        eng._bridge = bridge_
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

    def test_pick_device_bt_uses_virtual_usb_when_bridge_running(self):
        eng = Engine(self._config({'connection': 'bt'}), manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        virt = types.SimpleNamespace(bus='usb', virtual=True, path='/dev/virt')
        bridge_ = FakeBridge()
        bridge_.running = True
        eng._bridge = bridge_
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[raw, virt]):
            pick = eng._pick_device(timeout=0.5)
        self.assertIs(pick, virt)

    def test_pick_device_bt_uses_raw_when_bridge_not_running(self):
        eng = Engine(self._config({'connection': 'bt'}), manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        eng._bridge = None
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[raw]):
            pick = eng._pick_device(timeout=0.5)
        self.assertIs(pick, raw)

    def test_pick_device_auto_falls_back_to_raw_bt_after_bridge_failure(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        eng._bridge = None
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
        eng._bridge = bridge_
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
        eng._bridge = dead
        raw = types.SimpleNamespace(bus='bt', virtual=False, path='/dev/bt')
        new_bridge = FakeBridge()
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[]), \
                mock.patch.object(engine_mod, 'find_device', return_value=raw), \
                mock.patch('ds5.bridge.Bridge', return_value=new_bridge):
            eng._bridge_step()
        self.assertEqual(dead.stop_calls, 1)
        self.assertIs(eng._bridge, new_bridge)
        self.assertEqual(new_bridge.started, 1)
        self.assertEqual(eng.status['bridge'], 'running')
        self.assertIsNone(eng.status['bridge_error'])

    def test_bridge_step_does_not_stop_running_bridge_when_bt_not_enumerated(self):
        eng = Engine(self._config({'connection': 'auto', 'bridge_auto': True}),
                     manage_bridge=True)
        eng.running.set()
        running = FakeBridge()
        running.running = True
        eng._bridge = running
        eng.status['bridge'] = 'running'
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[]), \
                mock.patch.object(engine_mod, 'find_device', return_value=None):
            eng._bridge_step()
        self.assertEqual(running.stop_calls, 0)
        self.assertIs(eng._bridge, running)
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
        self.assertIsNone(eng._bridge)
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
        eng._bridge = bridge_
        with mock.patch.object(engine_mod, 'enumerate_devices', return_value=[raw, virt]):
            self.assertTrue(eng._should_switch_to_virtual(raw))
            self.assertFalse(eng._should_switch_to_virtual(virt))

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

    def test_tap_failure_closes_pwout_and_passes_card_dict(self):
        eng = self._engine()
        dev = types.SimpleNamespace(path='/dev/hidraw0', bus='usb',
                                    virtual=True)
        card = {'id': 'Controller', 'index': 4,
                'device_path': '/sys/devices/vhci/card4'}
        out = mock.Mock()
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[card]), \
                mock.patch('ds5.audio.find_sink_for_card',
                           return_value='ds-sink') as find_sink, \
                mock.patch('ds5.audio.PwOut', return_value=out) as pwout, \
                mock.patch('ds5.audio._run_cmd', return_value=(0, '', '')), \
                mock.patch.object(eng, '_build_tap',
                                  side_effect=RuntimeError('tap boom')):
            self.assertFalse(eng._open_audio(dev))
        find_sink.assert_called_once_with(card)
        pwout.assert_called_once_with('ds-sink')
        out.open.assert_called_once_with()
        out.close.assert_called_once_with()
        self.assertIsNone(eng._out)
        self.assertFalse(eng.status['audio'])
        self.assertFalse(eng.status['haptics'])
        self.assertIn('tap boom', eng.status['error'] or '')
        self.assertGreater(eng._audio_retry_at, 0.0)

    def test_tap_failure_closes_alsaout_fallback(self):
        eng = self._engine()
        dev = types.SimpleNamespace(path='/dev/hidraw0', bus='usb',
                                    virtual=False)
        card = {'id': 'Controller', 'index': 4,
                'device_path': '/sys/devices/usb/card4'}
        out = mock.Mock()
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[card]), \
                mock.patch('ds5.audio.find_sink_for_card',
                           return_value=None), \
                mock.patch('ds5.audio.AlsaOut', return_value=out) as alsa, \
                mock.patch.object(eng, '_build_tap',
                                  side_effect=RuntimeError('tap boom')):
            self.assertFalse(eng._open_audio(dev))
        alsa.assert_called_once_with(card=4)
        out.open.assert_called_once_with()
        out.close.assert_called_once_with()
        self.assertIsNone(eng._out)

    def test_failure_after_tap_swap_closes_out_and_tap(self):
        eng = self._engine()
        dev = types.SimpleNamespace(path='/dev/hidraw0', bus='usb',
                                    virtual=True)
        card = {'id': 'Controller', 'index': 4,
                'device_path': '/sys/devices/vhci/card4'}
        out = mock.Mock()
        tap = mock.Mock()
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[card]), \
                mock.patch('ds5.audio.find_sink_for_card',
                           return_value='ds-sink'), \
                mock.patch('ds5.audio.PwOut', return_value=out), \
                mock.patch('ds5.audio._run_cmd', return_value=(0, '', '')), \
                mock.patch.object(eng, '_build_tap', return_value=tap), \
                mock.patch.object(eng, '_discard_pending_events',
                                  side_effect=RuntimeError('post tap boom')):
            self.assertFalse(eng._open_audio(dev))
        tap.close.assert_called_once_with()
        out.close.assert_called_once_with()
        self.assertIsNone(eng._out)
        self.assertIsNone(eng._tap)
        self.assertFalse(eng.status['audio'])
        self.assertIn('post tap boom', eng.status['error'] or '')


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
                    'properties': {'application.name': 'dualsense-linux'},
                }]), ''
            if cmd[:3] == ['pactl', 'list', 'short']:
                return 0, '1\thdmi-stereo\n2\tdualsense-sink\n', ''
            if cmd[:2] == ['pactl', 'move-sink-input']:
                return 0, '', ''
            return 1, '', 'unexpected'

        with mock.patch.object(audio, '_run_cmd', side_effect=fake_run):
            self.assertTrue(out.ensure_target())
        self.assertIn(['pactl', 'move-sink-input', '7', '2'], calls)


if __name__ == '__main__':
    unittest.main()
