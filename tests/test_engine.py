"""Engine routing and monitor-tap tests (no hardware)."""
import json
import os
import sys
import tempfile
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
from ds5.engine import Engine, HOP  # noqa: E402


class _FakeDsp:
    impact = 0.0

    def process(self, left, right, trigger_pressed=(0.0, 0.0)):
        return (left * 0.5).astype(np.float32), (right * 0.5).astype(np.float32), (0.5, 0.5)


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
        eng._gate = None
        eng.link = types.SimpleNamespace(l2=0.0, r2=0.0)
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
