"""Wave 1 integration tests: audio tuning, BT config, latency telemetry.

Covers ADR-0015 host-side config forwarding (AudioTuning path, pipeline
options, ISO queue telemetry, Engine hooks) without hardware or an audio
server.
"""
from __future__ import annotations

from collections import deque
import dataclasses
import json
import os
import sys
from pathlib import Path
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
from ds5 import audio_backend  # noqa: E402
from ds5 import bridge as bridge_mod  # noqa: E402
from ds5 import engine as engine_mod  # noqa: E402
from ds5 import hidproto  # noqa: E402
from ds5 import mic as mic_mod  # noqa: E402
from ds5.audio import AudioTuning, MonitorTap, PwOut  # noqa: E402
from ds5.audio_backend import (  # noqa: E402
    AlsaBackend,
    AudioBackend,
    PipeWireBackend,
    PulseBackend,
    select_backend,
)
from ds5.bridge import Bridge, BridgeBackend  # noqa: E402
from ds5.btcodec import QualityHapticDownsampler  # noqa: E402
from ds5.btstream import (  # noqa: E402
    STREAM_MODE_FULL,
    STREAM_MODE_HAPTICS,
    STREAM_MODE_IDLE,
    BtStreamPipeline,
    StreamWriteResult,
)
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402
from ds5.latency_telemetry import (  # noqa: E402
    LatencyTelemetry,
    SNAPSHOT_FIELDS,
)
from ds5.mic import MicBridge  # noqa: E402
from ds5.runtime_status import SCHEMA_VERSION  # noqa: E402


class _FakeDsp:
    def process(self, left, right):
        return ((left * 0.5).astype(np.float32),
                (right * 0.5).astype(np.float32))


class _FakeOut:
    def __init__(self):
        self.buf = None
        self.closed = 0

    def write_floats(self, frames):
        self.buf = np.array(frames, copy=True)

    def close(self):
        self.closed += 1


class _FakeReservoir:
    def feed(self, left, right):
        return []

    def reset(self):
        pass

    def close(self):
        pass


class _FakeDownsampler:
    def feed(self, left, right):
        return []

    def reset(self):
        pass

    def close(self):
        pass


class _FakeBt:
    def __init__(self):
        self.writes = []
        self.reads = []

    def write_report(self, data):
        self.writes.append(bytes(data))
        return len(data)

    def read_report(self, size=78, timeout_ms=50):
        return None

    def get_feature(self, report_id, size=64):
        raise OSError('no feature')

    def close(self):
        pass


class _FakeProc:
    def __init__(self, rc=None):
        self.returncode = rc

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode if self.returncode is not None else 0


class _Probe:
    def __init__(self, *, tools=('pactl', 'pacat', 'parec', 'pw-cat',
                                 'pw-dump', 'pw-cli'),
                 pulse=True, pulse_local=True, pulse_list=True,
                 pipewire=True, raw=True):
        self.tools = set(tools)
        self.pulse_connected = bool(pulse)
        self.pulse_local = bool(pulse_local)
        self.pulse_list_ok = bool(pulse_list)
        self.pipewire_connected = bool(pipewire)
        self.pw_cat_raw = bool(raw)

    def has_tool(self, name):
        return name in self.tools

    def capability(self, name):
        return types.SimpleNamespace(ok=True, reason='')


class _NoThread:
    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.started = False

    def start(self):
        self.started = True

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


class _AudioBackendStub:
    name = 'pulse'

    def __init__(self, tap, out):
        self.tap = tap
        self.out = out
        self.calls = []

    def capability(self, name):
        return types.SimpleNamespace(ok=True, reason='')

    def find_sink(self, card):
        return 'ds-sink'

    def open_output(self, card, sink=None):
        self.calls.append(('open_output', card, sink))
        return self.out

    def open_monitor(self, sink=None):
        self.calls.append(('open_monitor', sink))
        return self.tap

    def default_sink(self):
        return 'builtin-sink'

    def list_sinks(self):
        return ['builtin-sink', 'ds-sink']

    def sink_channels(self, sink):
        return 2

    def sink_volume(self, sink):
        return (1.0, False)

    def set_default_sink(self, name):
        return True


class _MicBackendStub:
    def capability(self, name):
        return types.SimpleNamespace(ok=True, reason='')

    def find_source(self, card):
        return 'fake-src'


class _FakeMic:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.denoise = None

    def set_strength(self, value):
        pass

    def set_denoise_enabled(self, value):
        pass

    def set_threshold_db(self, value):
        pass

    def set_rnnoise_enabled(self, value):
        pass

    def start(self):
        return self

    def stop(self):
        pass

    def status(self):
        return {'active': True, 'error': None}


class _FakeClock:
    def __init__(self, now=1000.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def sleep(self, delay):
        self.now += float(delay)


class _FakeWriter:
    def __init__(self):
        self.writes = []

    def write_report(self, data):
        self.writes.append(bytes(data))
        return len(data)


class _BridgeDev:
    def __init__(self, path='/dev/hidraw-test0'):
        self.path = path
        self.hid_id = '0005:054C:0CE6.0001'
        self.uniq = 'd4:2f:4b:5c:48:3f'
        self.bus = 'bt'
        self.virtual = False
        self.opened = False
        self.closed = False
        self.writes = []

    def open(self, nonblocking=False, readonly=False):
        self.opened = True
        return self

    def close(self):
        self.closed = True

    def write_report(self, data):
        self.writes.append(bytes(data))
        return len(data)

    def read_report(self, size=78, timeout_ms=50):
        time.sleep(0.001)
        return None

    def get_feature(self, report_id, size=64):
        raise OSError('no feature')


class _BlockingTap:
    channels = 2
    active = True

    def __init__(self, sleep_s=0.0, sleeps=None):
        self.sleep_s = float(sleep_s)
        self.sleeps = list(sleeps or [])
        self.reads = 0

    def read(self, n_frames, timeout=0.1):
        index = self.reads
        self.reads += 1
        delay = (self.sleeps[index] if index < len(self.sleeps)
                 else self.sleep_s)
        if delay > 0:
            time.sleep(delay)
        return np.zeros((n_frames, 2), dtype=np.float32)

    def close(self):
        pass


class _StopOut(_FakeOut):
    def __init__(self, stop_event, writes=1):
        super().__init__()
        self.stop_event = stop_event
        self.writes = int(writes)
        self.write_count = 0

    def write_floats(self, frames):
        super().write_floats(frames)
        self.write_count += 1
        if self.write_count >= self.writes:
            self.stop_event.set()


def _make_bridge_sysfs(tmp):
    root = Path(tmp) / 'sys'
    devroot = Path(tmp) / 'dev'
    devroot.mkdir()
    hid_id = '0005:054C:0CE6.0001'
    bus_dev = root / 'bus/hid/devices' / hid_id
    bus_dev.mkdir(parents=True)
    (bus_dev / 'uevent').write_text(
        'HID_ID=0005:0000054C:00000CE6\nHID_NAME=DualSense\n'
        'HID_UNIQ=d4:2f:4b:5c:48:3f\n')
    drivers = root / 'bus/hid/drivers'
    for drv in ('playstation', 'hid-generic'):
        (drivers / drv).mkdir(parents=True)
        (drivers / drv / 'unbind').write_text('')
        (drivers / drv / 'bind').write_text('')
    (drivers / 'playstation' / hid_id).symlink_to(bus_dev)
    hidraw = root / 'class/hidraw/hidraw0'
    hidraw.mkdir(parents=True)
    (hidraw / 'device').symlink_to(bus_dev)
    (root / 'class/input').mkdir(parents=True)
    param_dir = root / 'module/hid/parameters'
    param_dir.mkdir(parents=True)
    (param_dir / 'ignore_special_drivers').write_text('0\n')
    return root, devroot, hid_id


class _Wave1TestCase(unittest.TestCase):
    def _config(self, values=None):
        tmp = tempfile.NamedTemporaryFile(
            'w', suffix='.json', delete=False)
        try:
            json.dump(values or {}, tmp)
            tmp.close()
            cfg = Config(tmp.name)
        finally:
            os.unlink(tmp.name)
        return cfg

    def _engine(self, values=None):
        eng = Engine(self._config(values), manage_bridge=False)
        eng._engine = _FakeDsp()
        return eng


class AudioTuningCommandTests(_Wave1TestCase):
    def test_audio_tuning_defaults_and_frozen(self):
        tuning = AudioTuning()
        self.assertEqual(tuning.output_latency_ms, 20)
        self.assertEqual(tuning.capture_latency_ms, 20)
        self.assertEqual(tuning.capture_process_time_ms, 10)
        self.assertEqual(tuning.capture_sink, '')
        self.assertEqual(tuning.capture_policy, 'legacy')
        self.assertTrue(dataclasses.is_dataclass(tuning))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            tuning.output_latency_ms = 40
        self.assertEqual(AudioTuning(), AudioTuning(20, 20, 10, '', 'legacy'))
        self.assertEqual(AudioTuning(output_latency_ms=0).output_latency_ms,
                         0)
        self.assertEqual(AudioTuning(capture_latency_ms=1,
                                     capture_process_time_ms=1),
                         AudioTuning(20, 1, 1, '', 'legacy'))

    def test_audio_tuning_direct_construction_validation(self):
        invalid = (
            {'output_latency_ms': True},
            {'output_latency_ms': -1},
            {'output_latency_ms': 10001},
            {'output_latency_ms': 1.5},
            {'capture_latency_ms': True},
            {'capture_latency_ms': 0},
            {'capture_latency_ms': 10001},
            {'capture_latency_ms': '20'},
            {'capture_process_time_ms': True},
            {'capture_process_time_ms': 0},
            {'capture_process_time_ms': 10001},
            {'capture_process_time_ms': 10.0},
        )
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    AudioTuning(**kwargs)
        clamped = AudioTuning(capture_latency_ms=10,
                              capture_process_time_ms=50)
        self.assertEqual(clamped.capture_latency_ms, 10)
        self.assertEqual(clamped.capture_process_time_ms, 10)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            clamped.capture_process_time_ms = 5
        maxed = AudioTuning(output_latency_ms=10000,
                            capture_latency_ms=10000,
                            capture_process_time_ms=10000)
        self.assertEqual(maxed.output_latency_ms, 10000)
        self.assertEqual(maxed.capture_process_time_ms, 10000)

    def test_pwout_default_and_nondefault_commands(self):
        out = PwOut('dualsense-sink')
        pacat = out._pacat_cmd()
        pwcat = out._pwcat_cmd()
        self.assertIn('--latency-msec=20', pacat)
        self.assertIn('--process-time-msec=10', pacat)
        self.assertEqual(
            pacat[pacat.index('--latency-msec=20') + 1],
            '--process-time-msec=10')
        self.assertIn('--latency=20ms', pwcat)

        custom = PwOut('dualsense-sink', latency_ms=40)
        custom_pacat = custom._pacat_cmd()
        custom_pwcat = custom._pwcat_cmd()
        self.assertIn('--latency-msec=40', custom_pacat)
        self.assertIn('--process-time-msec=20', custom_pacat)
        self.assertIn('--latency=40ms', custom_pwcat)
        with self.assertRaises(audio.AudioError):
            PwOut('dualsense-sink', latency_ms=True)
        with self.assertRaises(audio.AudioError):
            PwOut('dualsense-sink', latency_ms=-1)

    def test_monitor_tap_default_and_nondefault_commands(self):
        tap = MonitorTap(source='fake.monitor')
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            tap._spawn_parec('fake.monitor')
            parec = popen.call_args.args[0]
        self.assertEqual(
            parec[-3:],
            ['--device=fake.monitor', '--latency-msec=20',
             '--process-time-msec=10'])
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            tap._spawn_pwcat('fake.monitor')
            pwcat = popen.call_args.args[0]
        self.assertEqual(
            pwcat[-3:], ['--latency=20ms', '--target=fake.monitor', '-'])

        custom = MonitorTap(source='fake.monitor', latency_ms=40,
                            process_time_ms=15)
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            custom._spawn_parec('fake.monitor')
            parec = popen.call_args.args[0]
        self.assertEqual(
            parec[-3:],
            ['--device=fake.monitor', '--latency-msec=40',
             '--process-time-msec=15'])
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            custom._spawn_pwcat('fake.monitor')
            pwcat = popen.call_args.args[0]
        self.assertEqual(
            pwcat[-3:], ['--latency=40ms', '--target=fake.monitor', '-'])

    def test_monitor_tap_direct_construction_validation(self):
        invalid = (
            {'latency_ms': True},
            {'latency_ms': 0},
            {'latency_ms': -5},
            {'latency_ms': 20.0},
            {'process_time_ms': True},
            {'process_time_ms': 0},
            {'process_time_ms': -1},
            {'process_time_ms': 10.0},
        )
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    MonitorTap(source='fake.monitor', **kwargs)
        tap = MonitorTap(source='fake.monitor', latency_ms=10,
                         process_time_ms=50)
        self.assertEqual(tap.latency_ms, 10)
        self.assertEqual(tap.process_time_ms, 10)
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            tap._spawn_parec('fake.monitor')
            parec = popen.call_args.args[0]
        self.assertEqual(
            parec[-3:],
            ['--device=fake.monitor', '--latency-msec=10',
             '--process-time-msec=10'])
        with mock.patch.object(audio.subprocess, 'Popen') as popen:
            tap._spawn_pwcat('fake.monitor')
            pwcat = popen.call_args.args[0]
        self.assertEqual(
            pwcat[-3:], ['--latency=10ms', '--target=fake.monitor', '-'])

    def test_mic_bridge_capture_commands_and_validation(self):
        proc = _FakeProc()
        with mock.patch.object(mic_mod.subprocess, 'Popen',
                               return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            b = MicBridge(source='fake-src', capture_backend='parec')
            got, name = b._spawn_capture('fake-src')
        self.assertIs(got, proc)
        self.assertEqual(name, 'parec')
        cmd = popen.call_args.args[0]
        self.assertIn('--latency-msec=20', cmd)
        self.assertIn('--process-time-msec=10', cmd)

        with mock.patch.object(mic_mod.subprocess, 'Popen',
                               return_value=proc) as popen, \
                mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                                  return_value=True), \
                mock.patch.object(mic_mod.time, 'sleep'):
            b = MicBridge(source='fake-src', capture_backend='auto',
                          backend=types.SimpleNamespace(name='pipewire'))
            got, name = b._spawn_capture('fake-src')
        self.assertEqual(name, 'pwcat')
        cmd = popen.call_args.args[0]
        self.assertFalse(any(arg.startswith('--latency') for arg in cmd))
        self.assertEqual(cmd[-2:], ['--target=fake-src', '-'])

        with mock.patch.object(mic_mod.subprocess, 'Popen',
                               return_value=proc) as popen, \
                mock.patch.object(mic_mod.time, 'sleep'):
            b = MicBridge(source='fake-src', capture_backend='parec',
                          capture_latency_ms=40,
                          capture_process_time_ms=15)
            b._spawn_capture('fake-src')
        cmd = popen.call_args.args[0]
        self.assertIn('--latency-msec=40', cmd)
        self.assertIn('--process-time-msec=15', cmd)

        with mock.patch.object(mic_mod.subprocess, 'Popen',
                               return_value=proc) as popen, \
                mock.patch.object(mic_mod, 'pw_cat_supports_raw',
                                  return_value=True), \
                mock.patch.object(mic_mod.time, 'sleep'):
            b = MicBridge(source='fake-src', capture_backend='auto',
                          backend=types.SimpleNamespace(name='pipewire'),
                          capture_latency_ms=40,
                          capture_process_time_ms=15)
            b._spawn_capture('fake-src')
        cmd = popen.call_args.args[0]
        self.assertEqual(
            cmd[cmd.index('--latency=40ms'):],
            ['--latency=40ms', '--target=fake-src', '-'])

        bad = MicBridge(source='fake-src', capture_latency_ms=True,
                        capture_process_time_ms='bad')
        self.assertEqual(bad.capture_latency_ms, 20)
        self.assertEqual(bad.capture_process_time_ms, 10)
        clamped = MicBridge(source='fake-src', capture_latency_ms=5,
                            capture_process_time_ms=10)
        self.assertEqual(clamped.capture_latency_ms, 5)
        self.assertEqual(clamped.capture_process_time_ms, 5)
        clamped2 = MicBridge(source='fake-src', capture_latency_ms=10,
                             capture_process_time_ms=5)
        self.assertEqual(clamped2.capture_process_time_ms, 5)
        clamped_bad = MicBridge(source='fake-src', capture_latency_ms=True,
                                capture_process_time_ms=15)
        self.assertEqual(clamped_bad.capture_latency_ms, 20)
        self.assertEqual(clamped_bad.capture_process_time_ms, 15)

    def test_audio_backend_tuning_forwarding(self):
        tuning = AudioTuning(output_latency_ms=40,
                             capture_latency_ms=30,
                             capture_process_time_ms=15,
                             capture_sink='node',
                             capture_policy='pipewire')
        probe = _Probe()
        self.assertEqual(AudioBackend(probe).tuning, AudioTuning())
        backend = PulseBackend(probe, tuning=tuning)
        self.assertIs(backend.tuning, tuning)
        self.assertIsInstance(select_backend(probe=probe), PulseBackend)
        self.assertIs(select_backend(probe=probe, tuning=tuning).tuning,
                      tuning)
        pw_probe = _Probe(tools=('pw-cat', 'pw-dump'), pulse=False,
                          pipewire=True, raw=True)
        self.assertIsInstance(select_backend(probe=pw_probe), PipeWireBackend)
        self.assertIs(select_backend(probe=pw_probe, tuning=tuning).tuning,
                      tuning)
        alsa_probe = _Probe(tools=(), pulse=False, pipewire=False,
                            raw=False)
        self.assertIsInstance(select_backend(probe=alsa_probe), AlsaBackend)
        self.assertIs(select_backend(probe=alsa_probe, tuning=tuning).tuning,
                      tuning)

        out = mock.Mock()
        out.sink = 'ds-sink'
        with mock.patch.object(audio, 'PwOut', return_value=out) as pwout:
            PulseBackend(probe).open_output({'index': 4}, 'ds-sink')
        pwout.assert_called_once_with('ds-sink', transport='pulse')
        with mock.patch.object(audio, 'PwOut', return_value=out) as pwout:
            PulseBackend(probe, tuning=tuning).open_output(
                {'index': 4}, 'ds-sink')
        pwout.assert_called_once_with(
            'ds-sink', transport='pulse', latency_ms=40)

        tap = mock.Mock(channels=2)
        with mock.patch.object(audio, 'MonitorTap', return_value=tap) as ctor, \
                mock.patch.object(PulseBackend, 'default_sink',
                                  return_value='desk-sink'), \
                mock.patch.object(PulseBackend, 'sink_channels',
                                  return_value=2):
            PulseBackend(probe).open_monitor('ds-sink')
        ctor.assert_called_once_with(
            source='desk-sink.monitor', channels=2, backend='parec',
            fallback=False)
        tap.start.assert_called_once_with()

        tap2 = mock.Mock(channels=2)
        with mock.patch.object(audio, 'MonitorTap',
                               return_value=tap2) as ctor, \
                mock.patch.object(PulseBackend, 'default_sink',
                                  return_value='desk-sink'), \
                mock.patch.object(PulseBackend, 'sink_channels',
                                  return_value=2):
            PulseBackend(probe, tuning=tuning).open_monitor('ds-sink')
        ctor.assert_called_once_with(
            source='desk-sink.monitor', channels=2, backend='parec',
            fallback=False, latency_ms=30, process_time_ms=15)
        tap2.start.assert_called_once_with()

        with mock.patch.object(audio, 'PwOut', return_value=out) as pwout:
            PipeWireBackend(pw_probe).open_output({'index': 4}, 'pw-sink')
        pwout.assert_called_once_with('pw-sink', transport='pipewire')
        with mock.patch.object(audio, 'PwOut', return_value=out) as pwout:
            PipeWireBackend(pw_probe, tuning=tuning).open_output(
                {'index': 4}, 'pw-sink')
        pwout.assert_called_once_with(
            'pw-sink', transport='pipewire', latency_ms=40)

        delegate = mock.Mock()
        delegate.open_monitor.return_value = tap
        with mock.patch.object(audio_backend, 'PulseBackend',
                               return_value=delegate) as ctor:
            got = PipeWireBackend(probe, tuning=tuning).open_monitor(
                'ds-sink')
        self.assertIs(got, tap)
        ctor.assert_called_once_with(probe, tuning)
        delegate.open_monitor.assert_called_once_with('ds-sink')


class BridgePipelineConfigTests(_Wave1TestCase):
    def test_pipeline_defaults_and_old_metric_keys(self):
        pipeline = BtStreamPipeline(
            reservoir=_FakeReservoir(), downsampler=_FakeDownsampler())
        self.assertEqual(BtStreamPipeline.HAPTIC_SILENCE_LEVEL, 255)
        self.assertEqual(BtStreamPipeline.MAX_PENDING_PACKETS, 3)
        self.assertEqual(pipeline.HAPTIC_SILENCE_LEVEL, 255)
        self.assertEqual(pipeline.MAX_PENDING_PACKETS, 3)
        self.assertEqual(pipeline._haptic_silence_level, 255)
        self.assertEqual(pipeline._latency_byte, 0x20)
        expected_metrics = {
            'mode', 'generation', 'audio_seq', 'activity_started',
            'audio_active_until', 'speaker_active_until',
            'haptics_only_available', 'opus_pending_len',
            'haptic_pending_len', 'opus_count', 'haptic_count',
            'opus_discarded', 'opus_drops', 'haptic_drops',
            'stream_packets_full', 'stream_packets_haptics_only',
            'stream_idle_transitions', 'stream_errors',
            'haptics_only_write_errors', 'haptics_only_backoff',
            'haptics_only_retry_at', 'haptics_only_last_failure_at',
            'haptics_only_recovered_at', 'haptics_only_last_error',
            'haptics_only_recoveries', 'haptics_only_retries',
            'iso_out_drops', 'iso_out_errors', 'bt_write_errors',
            'spk_peak', 'hap_in_peak',
        }
        self.assertEqual(set(pipeline.metrics()), expected_metrics)
        self.assertEqual(
            set(pipeline.snapshot()),
            expected_metrics | {'opus_pending', 'haptic_pending'})

    def test_pipeline_custom_max_pending_packets(self):
        pipeline = BtStreamPipeline(
            reservoir=_FakeReservoir(), downsampler=_FakeDownsampler(),
            max_pending_packets=2)
        self.assertEqual(pipeline.MAX_PENDING_PACKETS, 2)
        self.assertEqual(BtStreamPipeline.MAX_PENDING_PACKETS, 3)
        for index in range(5):
            pipeline.enqueue_haptic(b'h' + bytes([index]) + bytes(62))
        metrics = pipeline.metrics()
        self.assertEqual(metrics['haptic_pending_len'], 2)
        self.assertEqual(metrics['haptic_drops'], 3)
        pending = pipeline.snapshot()['haptic_pending']
        self.assertEqual(
            pending,
            [b'h' + bytes([3]) + bytes(62),
             b'h' + bytes([4]) + bytes(62)])

    def test_pipeline_haptic_silence_level_gate(self):
        frames = np.zeros((4, 4), dtype=np.int16)
        frames[:, 2] = 150
        frames[:, 3] = 150

        def make(level=None):
            p = BtStreamPipeline(
                reservoir=_FakeReservoir(),
                downsampler=_FakeDownsampler(),
                haptic_silence_level=level)
            p.restore(activity_started=True, mode=STREAM_MODE_IDLE,
                      generation=1, audio_active_until=0.0,
                      speaker_active_until=0.0)
            return p

        custom = make(100)
        custom.observe_parsed_block(frames, 1.0, 10.0)
        self.assertEqual(custom.metrics()['mode'], STREAM_MODE_HAPTICS)

        default = make()
        default.observe_parsed_block(frames, 1.0, 10.0)
        self.assertEqual(default.metrics()['mode'], STREAM_MODE_IDLE)

    def test_pipeline_latency_byte_reports_and_fallback(self):
        for value in (16, 32, 64):
            with self.subTest(latency_byte=value):
                pipeline = BtStreamPipeline(
                    reservoir=_FakeReservoir(),
                    downsampler=_FakeDownsampler(),
                    latency_byte=value)
                self.assertEqual(pipeline._latency_byte, value)
                pipeline.restore(
                    activity_started=True, mode=STREAM_MODE_FULL,
                    generation=1, opus_pending=[b'o' * 200],
                    haptic_pending=[b'h' * 64])
                ticket = pipeline.reserve()
                plan = pipeline.prepare_write(
                    ticket, common47=bytes(47), mic=False)
                report, _ = pipeline.render(plan, seq=0)
                self.assertEqual(report[0], 0x36)
                self.assertEqual(report[9], value)

                h = BtStreamPipeline(
                    reservoir=_FakeReservoir(),
                    downsampler=_FakeDownsampler(),
                    latency_byte=value)
                h.restore(
                    activity_started=True, mode=STREAM_MODE_HAPTICS,
                    generation=1, haptics_only_available=True,
                    opus_pending=[], haptic_pending=[b'h' * 64])
                ticket = h.reserve()
                plan = h.prepare_write(
                    ticket, common47=bytes(47), mic=False)
                self.assertEqual(plan.kind, 'haptics_only')
                report, _ = h.render(plan, seq=0)
                self.assertEqual(report[0], 0x32)
                self.assertEqual(report[5], value)
                self.assertEqual(report[6], value)

                fallback = h.on_write_failure(
                    plan, StreamWriteResult(status='error', detail='x'),
                    now=1000.0)
                self.assertEqual(fallback.kind, 'full')
                report, _ = h.render(fallback, seq=1)
                self.assertEqual(report[0], 0x36)
                self.assertEqual(report[9], value)

    def test_pipeline_default_latency_accepts_old_signature_builders(self):
        def old_stream_builder(common47=None, haptics64=None, opus200=None,
                               seq=0, mic=False, audio_seq=0):
            return hidproto.stream_report(
                common47=common47, haptics64=haptics64, opus200=opus200,
                seq=seq, mic=mic, audio_seq=audio_seq)

        def old_haptics_only_builder(haptics64, seq=0, mic=False,
                                     audio_seq=0):
            return hidproto.haptics_only_report(
                haptics64, seq=seq, mic=mic, audio_seq=audio_seq)

        common = bytes(range(47))
        opus = bytes((index * 3) & 0xFF for index in range(200))
        haptic = bytes((index * 5 + 7) & 0xFF for index in range(64))

        full = BtStreamPipeline(
            reservoir=_FakeReservoir(), downsampler=_FakeDownsampler(),
            stream_builder=old_stream_builder,
            haptics_only_builder=old_haptics_only_builder)
        full.restore(activity_started=True, mode=STREAM_MODE_FULL,
                     generation=1, opus_pending=[opus],
                     haptic_pending=[haptic])
        ticket = full.reserve()
        plan = full.prepare_write(ticket, common47=common, mic=False)
        report, _ = full.render(plan, seq=0)
        self.assertEqual(
            bytes(report),
            bytes(hidproto.stream_report(
                common47=common, haptics64=haptic, opus200=opus,
                seq=0, mic=False, audio_seq=0)))

        only = BtStreamPipeline(
            reservoir=_FakeReservoir(), downsampler=_FakeDownsampler(),
            stream_builder=old_stream_builder,
            haptics_only_builder=old_haptics_only_builder)
        only.restore(activity_started=True, mode=STREAM_MODE_HAPTICS,
                     generation=1, haptics_only_available=True,
                     opus_pending=[], haptic_pending=[haptic])
        ticket = only.reserve()
        plan = only.prepare_write(ticket, common47=common, mic=False)
        self.assertEqual(plan.kind, 'haptics_only')
        report, plan = only.render(plan, seq=1)
        self.assertEqual(
            bytes(report),
            bytes(hidproto.haptics_only_report(
                haptic, seq=1, mic=False, audio_seq=0)))

        fallback = only.on_write_failure(
            plan, StreamWriteResult(status='error', detail='x'),
            now=1000.0)
        self.assertEqual(fallback.kind, 'full')
        report, _ = only.render(fallback, seq=1)
        self.assertEqual(
            bytes(report),
            bytes(hidproto.stream_report(
                common47=common, haptics64=haptic, opus200=None,
                seq=1, mic=False, audio_seq=0)))

        seen = []

        def modern_stream_builder(common47=None, haptics64=None, opus200=None,
                                  seq=0, mic=False, audio_seq=0, latency=None):
            seen.append(latency)
            return hidproto.stream_report(
                common47=common47, haptics64=haptics64, opus200=opus200,
                seq=seq, mic=mic, audio_seq=audio_seq, latency=latency)

        custom = BtStreamPipeline(
            reservoir=_FakeReservoir(), downsampler=_FakeDownsampler(),
            stream_builder=modern_stream_builder, latency_byte=16)
        custom.restore(activity_started=True, mode=STREAM_MODE_FULL,
                       generation=1, opus_pending=[opus],
                       haptic_pending=[haptic])
        ticket = custom.reserve()
        plan = custom.prepare_write(ticket, common47=common, mic=False)
        report, _ = custom.render(plan, seq=0)
        self.assertEqual(seen, [16])
        self.assertEqual(report[9], 16)

    def test_pipeline_and_bridge_option_boundaries(self):
        for kwargs in (
                {'max_pending_packets': 0},
                {'max_pending_packets': 9},
                {'max_pending_packets': -1},
                {'max_pending_packets': True},
                {'latency_byte': 0},
                {'latency_byte': 15},
                {'latency_byte': 17},
                {'latency_byte': 256},
                {'latency_byte': True},
                {'latency_byte': '32'},
                {'haptic_silence_level': -1},
                {'haptic_silence_level': 32768},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    BtStreamPipeline(
                        reservoir=_FakeReservoir(),
                        downsampler=_FakeDownsampler(), **kwargs)
        for value in (1, 8):
            pipeline = BtStreamPipeline(
                reservoir=_FakeReservoir(), downsampler=_FakeDownsampler(),
                max_pending_packets=value)
            self.assertEqual(pipeline.MAX_PENDING_PACKETS, value)
        for value in (16, 32, 64):
            pipeline = BtStreamPipeline(
                reservoir=_FakeReservoir(), downsampler=_FakeDownsampler(),
                latency_byte=value)
            self.assertEqual(pipeline._latency_byte, value)
        for value in (0, 17, -1, True):
            with self.subTest(iso_out_queue_max=value):
                with self.assertRaises(ValueError):
                    BridgeBackend(
                        _FakeBt(), reservoir=_FakeReservoir(),
                        downsampler=_FakeDownsampler(),
                        iso_out_queue_max=value)
        for value in (1, 16):
            backend = BridgeBackend(
                _FakeBt(), reservoir=_FakeReservoir(),
                downsampler=_FakeDownsampler(), iso_out_queue_max=value)
            self.assertEqual(backend.ISO_OUT_QUEUE_MAX, value)

    def test_bridge_backend_queue_defaults_custom_and_meta(self):
        telemetry = LatencyTelemetry(enabled=False)
        backend = BridgeBackend(
            _FakeBt(), reservoir=_FakeReservoir(),
            downsampler=_FakeDownsampler(), telemetry=telemetry)
        self.assertEqual(BridgeBackend.ISO_OUT_QUEUE_MAX, 4)
        self.assertEqual(backend.ISO_OUT_QUEUE_MAX, 4)
        self.assertIs(backend.telemetry, telemetry)
        self.assertIsInstance(backend.iso_out_queue, deque)
        self.assertEqual(len(backend._iso_out_meta), 0)
        backend.submit_iso_out(b'x' * 16)
        self.assertEqual(len(backend.iso_out_queue), 1)
        self.assertIsInstance(backend.iso_out_queue[0], bytes)

        custom = BridgeBackend(
            _FakeBt(), reservoir=_FakeReservoir(),
            downsampler=_FakeDownsampler(), iso_out_queue_max=2)
        self.assertEqual(custom.ISO_OUT_QUEUE_MAX, 2)
        for index in range(4):
            custom.submit_iso_out(bytes([index]) * 16)
        self.assertEqual(len(custom.iso_out_queue), 2)
        self.assertEqual(list(custom.iso_out_queue),
                         [bytes([2]) * 16, bytes([3]) * 16])
        self.assertEqual(custom.pipeline.metrics()['iso_out_drops'], 2)

    def test_bridge_start_forwards_backend_options(self):
        options = {
            'max_pending_packets': 2,
            'haptic_silence_level': 100,
            'latency_byte': 16,
            'iso_out_queue_max': 3,
            'telemetry': object(),
        }
        captured = {}

        def fake_backend(dev, **kwargs):
            captured['dev'] = dev
            captured['kwargs'] = kwargs
            raise RuntimeError('stop after capture')

        dev = _BridgeDev()
        bridge = Bridge(port=0, sysfs_root='', dev_root='',
                        backend_options=options)
        self.assertEqual(bridge.backend_options, options)
        with mock.patch.object(bridge_mod, 'find_device',
                               return_value=dev), \
                mock.patch.object(bridge, '_enumerate_all',
                                  return_value=[]), \
                mock.patch.object(bridge, '_prepare_driver_binding'), \
                mock.patch.object(bridge_mod, 'wait_hidraw',
                                  return_value=dev), \
                mock.patch.object(bridge_mod, 'wait_hidraw_node_ready'), \
                mock.patch.object(bridge_mod, 'wait_input_nodes_ready'), \
                mock.patch.object(bridge_mod, 'grab_duplicate_evdevs',
                                  return_value=[]), \
                mock.patch.object(bridge_mod, '_ensure_node_owner_access'), \
                mock.patch.object(bridge, '_hide_node',
                                  return_value=True), \
                mock.patch.object(bridge, '_restore_hidden_nodes'), \
                mock.patch.object(bridge, '_restore_driver_binding'), \
                mock.patch.object(bridge_mod, 'BridgeBackend',
                                  side_effect=fake_backend):
            self.assertFalse(bridge.start())
        self.assertIs(captured['dev'], dev)
        self.assertEqual(captured['kwargs'], options)

    def test_bridge_callable_options_quality_start_stop_start_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, devroot, _hid_id = _make_bridge_sysfs(tmp)
            dev = _BridgeDev(path='/dev/hidraw0')
            created = []

            def options_factory():
                codec = QualityHapticDownsampler()
                created.append(codec)
                return {
                    'downsampler': codec,
                    'haptic_silence_level': 100,
                    'max_pending_packets': 2,
                    'latency_byte': 16,
                    'iso_out_queue_max': 3,
                }

            bridge = Bridge(port=0, sysfs_root=str(root),
                            dev_root=str(devroot),
                            backend_options=options_factory)
            self.assertTrue(callable(bridge.backend_options))
            with mock.patch('ds5.bridge._run_hid_driver_helper',
                            return_value=None), \
                    mock.patch('ds5.bridge.find_device',
                               return_value=dev), \
                    mock.patch('ds5.bridge.vhci.attach',
                               return_value=None), \
                    mock.patch('ds5.bridge.vhci.resolve_attached_port',
                               return_value=None), \
                    mock.patch('ds5.bridge.vhci.detach'):
                try:
                    self.assertTrue(bridge.start(), bridge.error)
                    first_backend = bridge.backend
                    first_codec = first_backend.pipeline._downsampler
                    self.assertIs(first_codec, created[-1])
                    self.assertIsInstance(first_codec,
                                          QualityHapticDownsampler)
                    self.assertFalse(first_codec.closed)
                    self.assertEqual(
                        first_backend.pipeline.MAX_PENDING_PACKETS, 2)
                    self.assertEqual(
                        first_backend.pipeline._latency_byte, 16)
                    self.assertEqual(first_backend.ISO_OUT_QUEUE_MAX, 3)
                    bridge.stop()
                    self.assertTrue(first_codec.closed)

                    self.assertTrue(bridge.start(), bridge.error)
                    second_backend = bridge.backend
                    second_codec = second_backend.pipeline._downsampler
                    self.assertIsNot(second_backend, first_backend)
                    self.assertIsNot(second_codec, first_codec)
                    self.assertEqual(len(created), 2)
                    self.assertIs(second_codec, created[-1])
                    self.assertFalse(second_codec.closed)
                    self.assertEqual(
                        second_backend.pipeline.MAX_PENDING_PACKETS, 2)
                    payloads = second_codec.feed(
                        np.zeros(512, dtype=np.int16),
                        np.zeros(512, dtype=np.int16))
                    self.assertEqual(len(payloads), 1)
                    self.assertEqual(len(payloads[0]), 64)
                finally:
                    bridge.stop()

    def test_engine_bridge_backend_options_quality_and_fresh_objects(self):
        eng = self._engine()
        opts = eng._bridge_backend_options()
        self.assertIsNone(opts['downsampler'])
        self.assertEqual(opts['haptic_silence_level'], 255)
        self.assertEqual(opts['max_pending_packets'], 3)
        self.assertEqual(opts['latency_byte'], 32)
        self.assertEqual(opts['iso_out_queue_max'], 4)
        self.assertIs(opts['telemetry'], eng._telemetry)

        qeng = self._engine({
            'bt_haptics_downsampler': 'quality',
            'bt_haptics_dither': 'tpdf',
            'bt_haptics_noise_shaping': 'first_order',
            'bt_haptic_silence_level': 120,
            'bt_max_pending_packets': 5,
            'bt_stream_latency_byte': 64,
            'bt_iso_out_queue_max': 6,
            'latency_telemetry_enabled': True,
        })
        first = qeng._bridge_backend_options()
        second = qeng._bridge_backend_options()
        self.assertIsInstance(first['downsampler'],
                              QualityHapticDownsampler)
        self.assertEqual(first['downsampler'].dither, 'tpdf')
        self.assertEqual(first['downsampler'].noise_shaping, 'first_order')
        self.assertIsNot(first['downsampler'], second['downsampler'])
        self.assertEqual(first['haptic_silence_level'], 120)
        self.assertEqual(first['max_pending_packets'], 5)
        self.assertEqual(first['latency_byte'], 64)
        self.assertEqual(first['iso_out_queue_max'], 6)
        self.assertIs(first['telemetry'], qeng._telemetry)
        self.assertTrue(qeng._telemetry.enabled)


class TelemetryIntegrationTests(_Wave1TestCase):
    def _run_audio_loop_blocks(self, tap, writes, values=None):
        eng = self._engine(
            {'latency_telemetry_enabled': True} if values is None else values)
        eng.running.set()
        stop_event = threading.Event()
        eng._audio_stop = stop_event
        eng.link = types.SimpleNamespace(
            stop=threading.Event(),
            dev=types.SimpleNamespace(virtual=False))
        eng._monitor_session.swap_tap(tap)
        eng._out = _StopOut(stop_event, writes=writes)
        eng._audio_loop(stop_event=stop_event)
        return eng, stop_event

    def test_engine_default_disabled_zero_recording_and_no_timing(self):
        eng = self._engine()
        self.assertIsInstance(eng._telemetry, LatencyTelemetry)
        self.assertFalse(eng._telemetry.enabled)
        snapshot = eng.runtime_status().telemetry()
        self.assertFalse(snapshot['enabled'])
        self.assertEqual(snapshot['blocks'], 0)
        eng._out = _FakeOut()
        block = np.full((HOP, 2), 0.4, dtype=np.float32)
        with mock.patch.object(LatencyTelemetry, 'record_block') as record, \
                mock.patch.object(engine_mod.time, 'perf_counter',
                                  side_effect=AssertionError('timing')):
            eng._process_block(block)
        record.assert_not_called()
        self.assertIsNotNone(eng._out.buf)

    def test_engine_enabled_process_block_records_fields(self):
        eng = self._engine({'latency_telemetry_enabled': True})
        out = _FakeOut()
        eng._out = out
        eng._audio_local.deadline_late_ms = 12.5
        block = np.full((HOP, 2), 0.4, dtype=np.float32)
        eng._process_block(block)
        snap = eng._telemetry.snapshot()
        self.assertTrue(snap['enabled'])
        self.assertEqual(snap['blocks'], 1)
        self.assertEqual(snap['sample_pos'], HOP)
        self.assertIsNotNone(snap['block_process_ms']['last'])
        self.assertIsNotNone(snap['mixer_process_ms']['last'])
        self.assertIsNotNone(snap['write_ms'])
        self.assertEqual(snap['cue_drain_ms'], 0.0)
        self.assertEqual(snap['block_deadline_late'],
                         {'count': 1, 'max_ms': 12.5})
        self.assertEqual(snap['stale_blocks'], 0)
        self.assertIsNotNone(out.buf)

        rt = eng.runtime_status()
        self.assertEqual(
            rt.telemetry(),
            {**eng.telemetry_snapshot(), 'control': eng.control_status()})
        self.assertEqual(rt.telemetry()['schema'], 1)
        self.assertEqual(
            set(rt.telemetry()),
            set(SNAPSHOT_FIELDS) | {'schema', 'enabled', 'control'})

        self.assertEqual(SCHEMA_VERSION, 1)
        self.assertEqual(set(rt.overview()), {
            'device', 'health', 'error', 'audio', 'mic', 'sink',
            'bridge', 'events'})
        self.assertEqual(set(rt.haptics()), {
            'enabled', 'connected', 'path_kind', 'state', 'port', 'error',
            'sample_pos', 'stale_blocks', 'server', 'mixer'})
        self.assertEqual(set(rt.live()), {
            'input', 'counters', 'rates', 'capture', 'time', 'device'})
        self.assertEqual(set(rt.input()), {'input', 'device', 'time'})
        self.assertEqual(set(rt.debug()), {
            'input', 'output', 'counters', 'rates', 'capture', 'time',
            'device', 'bridge', 'audio', 'events', 'haptics'})

    def test_engine_enabled_stale_block_records_stale(self):
        eng = self._engine({'latency_telemetry_enabled': True})
        eng._out = _FakeOut()
        block = np.full((HOP, 2), 0.4, dtype=np.float32)
        eng._process_block(block, token=999)
        snap = eng._telemetry.snapshot()
        self.assertEqual(snap['blocks'], 1)
        self.assertEqual(snap['stale_blocks'], 1)
        self.assertEqual(snap['sample_pos'], 0)
        self.assertIsNone(eng._out.buf)

    def test_write_audio_sets_write_ms_on_all_return_paths(self):
        eng = self._engine({'latency_telemetry_enabled': True})
        local = eng._audio_local
        wl = np.zeros(HOP, dtype=np.float32)
        wr = np.zeros(HOP, dtype=np.float32)
        eng._out = None
        eng._write_audio(wl, wr)
        self.assertIsNotNone(local.write_ms)
        local.write_ms = None
        eng._out = _FakeOut()
        eng._write_audio(wl, wr, token=eng._audio_generation + 1)
        self.assertIsNotNone(local.write_ms)
        self.assertEqual(eng._render_session.stale_blocks, 1)
        local.write_ms = None
        stop_event = threading.Event()
        stop_event.set()
        local.stop_event = stop_event
        eng._write_audio(wl, wr)
        self.assertIsNotNone(local.write_ms)

    def test_engine_write_phase_stale_records_telemetry_once(self):
        eng = self._engine({'latency_telemetry_enabled': True})
        out = _FakeOut()
        eng._out = out
        target_gen = eng._audio_generation

        class _BumpGenerationDsp:
            def process(self, left, right):
                with eng._audio_io_lock:
                    eng._audio_generation += 1
                return ((left * 0.5).astype(np.float32),
                        (right * 0.5).astype(np.float32))

        eng._engine = _BumpGenerationDsp()
        block = np.full((HOP, 2), 0.4, dtype=np.float32)
        eng._process_block(block, token=target_gen)
        snap = eng._telemetry.snapshot()
        self.assertEqual(eng._render_session.stale_blocks, 1)
        self.assertEqual(eng.status['stale_blocks'], 1)
        self.assertEqual(snap['stale_blocks'], 1)
        self.assertEqual(snap['blocks'], 1)
        # Stale detection now happens after DSP and before mixer/stage/write
        # or SampleClock advancement, so neither clock nor write occurred.
        self.assertEqual(snap['sample_pos'], 0)
        self.assertEqual(eng._sample_clock.position, 0)
        self.assertIsNone(snap['write_ms'])
        self.assertIsNotNone(snap['block_process_ms']['last'])
        haptics = eng.runtime_status().haptics()
        self.assertEqual(haptics['stale_blocks'], 1)
        self.assertEqual(haptics['sample_pos'], 0)
        self.assertIsNone(out.buf)

        eng._engine = _FakeDsp()
        eng._process_block(block, token=eng._audio_generation)
        snap = eng._telemetry.snapshot()
        self.assertEqual(snap['blocks'], 2)
        self.assertEqual(snap['stale_blocks'], 1)
        self.assertEqual(eng._render_session.stale_blocks, 1)
        self.assertIsNotNone(out.buf)

    def test_engine_process_block_exception_records_telemetry(self):
        eng = self._engine({'latency_telemetry_enabled': True})
        eng._out = _FakeOut()

        class _BoomDsp:
            def process(self, left, right):
                raise RuntimeError('dsp boom')

        eng._engine = _BoomDsp()
        eng._audio_local.deadline_late_ms = 7.5
        block = np.full((HOP, 2), 0.4, dtype=np.float32)
        with self.assertRaises(RuntimeError):
            eng._process_block(block)
        snap = eng._telemetry.snapshot()
        self.assertEqual(snap['blocks'], 1)
        self.assertEqual(snap['sample_pos'], HOP)
        self.assertIsNotNone(snap['block_process_ms']['last'])
        self.assertEqual(snap['block_deadline_late'],
                         {'count': 1, 'max_ms': 7.5})
        self.assertEqual(snap['stale_blocks'], 0)

        class _BoomOut(_FakeOut):
            def write_floats(self, frames):
                raise OSError('write boom')

        write_eng = self._engine({'latency_telemetry_enabled': True})
        write_eng._out = _BoomOut()
        write_eng._engine = _FakeDsp()
        write_eng._audio_local.deadline_late_ms = 3.0
        write_eng._process_block(block)
        write_snap = write_eng._telemetry.snapshot()
        self.assertEqual(write_snap['blocks'], 1)
        self.assertEqual(write_snap['sample_pos'], HOP)
        self.assertIsNotNone(write_snap['block_process_ms']['last'])
        self.assertIsNotNone(write_snap['write_ms'])
        self.assertEqual(write_snap['block_deadline_late'],
                         {'count': 1, 'max_ms': 3.0})
        self.assertIsNone(write_eng._out)

    def test_audio_loop_deadline_late_blocking_tap_near_zero(self):
        eng, _stop = self._run_audio_loop_blocks(
            _BlockingTap(sleep_s=0.010), writes=5)
        snap = eng._telemetry.snapshot()
        self.assertEqual(snap['blocks'], 5)
        late = snap['block_deadline_late']
        self.assertLess(late['max_ms'], 2.0)

    def test_audio_loop_deadline_late_timeout_counts_late(self):
        eng, _stop = self._run_audio_loop_blocks(
            _BlockingTap(sleeps=[0.0, 0.035, 0.0]), writes=3)
        snap = eng._telemetry.snapshot()
        self.assertEqual(snap['blocks'], 3)
        late = snap['block_deadline_late']
        self.assertEqual(late['count'], 1)
        self.assertGreater(late['max_ms'], 15.0)

    def test_audio_loop_sets_and_clears_deadline_late(self):
        eng = self._engine({'latency_telemetry_enabled': True})
        eng.running.set()
        stop_event = threading.Event()
        eng._audio_stop = stop_event
        eng.link = types.SimpleNamespace(stop=threading.Event(),
                                         dev=types.SimpleNamespace(
                                             virtual=False))
        seen = []

        local = eng._render_session.audio_local

        def fake_process(block, token=None, clock=None, mixer=None):
            seen.append(getattr(local, 'deadline_late_ms', None))
            stop_event.set()

        # The audio loop still enters through the Engine delegate; patch the
        # RenderSession implementation contract instead of the Engine helper.
        eng._render_session.process_block = fake_process
        self.addCleanup(
            lambda: delattr(eng._render_session, 'process_block'))
        eng._audio_loop(stop_event=stop_event)
        self.assertEqual(len(seen), 1)
        self.assertIsInstance(seen[0], float)
        self.assertGreaterEqual(seen[0], 0.0)
        self.assertIsNone(getattr(local, 'deadline_late_ms', None))

    def test_engine_audio_tuning_defaults_and_clamp(self):
        eng = self._engine()
        self.assertEqual(eng._audio_tuning(), AudioTuning())
        custom = self._engine({
            'audio_output_latency_ms': 40,
            'audio_capture_latency_ms': 30,
            'audio_capture_process_time_ms': 25,
            'audio_capture_backend': 'pipewire',
            'audio_capture_sink': 'capture-node',
        })._audio_tuning()
        self.assertEqual(custom.output_latency_ms, 40)
        self.assertEqual(custom.capture_latency_ms, 30)
        self.assertEqual(custom.capture_process_time_ms, 25)
        self.assertEqual(custom.capture_sink, 'capture-node')
        self.assertEqual(custom.capture_policy, 'pipewire')

        clamped = self._engine({
            'audio_capture_latency_ms': 10,
            'audio_capture_process_time_ms': 99,
        })._audio_tuning()
        self.assertEqual(clamped.capture_process_time_ms, 10)
        low = self._engine({
            'audio_capture_latency_ms': 2,
            'audio_capture_process_time_ms': 1,
        })._audio_tuning()
        self.assertEqual(low.capture_process_time_ms, 1)

    def test_engine_open_audio_forwards_tuning_telemetry_and_monitor_tap(self):
        eng = self._engine({
            'audio_output_latency_ms': 40,
            'audio_capture_latency_ms': 30,
            'audio_capture_process_time_ms': 25,
            'audio_capture_backend': 'pipewire',
            'audio_capture_sink': 'capture-node',
            'latency_telemetry_enabled': True,
        })
        eng.running.set()
        eng.link = types.SimpleNamespace(
            stop=threading.Event(),
            dev=types.SimpleNamespace(path='/dev/hidraw0', bus='usb',
                                      virtual=True))
        out = _FakeOut()
        out.sink = 'ds-sink'
        tap = mock.Mock(channels=2, active=True)
        backend = _AudioBackendStub(tap, out)
        card = {'id': 'Controller', 'index': 4,
                'device_path': '/sys/devices/vhci/card4'}
        eng._telemetry._drift_start_now = 42.0
        try:
            with mock.patch('ds5.audio.list_dualsense_cards',
                            return_value=[card]), \
                    mock.patch('ds5.audio_backend.select_backend',
                               return_value=backend) as select, \
                    mock.patch.object(engine_mod.threading, 'Thread',
                                      _NoThread):
                self.assertTrue(eng._open_audio(eng.link.dev))
            self.assertTrue(select.called)
            kwargs = select.call_args.kwargs
            self.assertIn('tuning', kwargs)
            self.assertEqual(kwargs['tuning'], AudioTuning(
                output_latency_ms=40,
                capture_latency_ms=30,
                capture_process_time_ms=25,
                capture_sink='capture-node',
                capture_policy='pipewire'))
            self.assertTrue(eng._telemetry.enabled)
            self.assertIsNone(eng._telemetry._drift_start_now)
            tap.set_telemetry.assert_called_once_with(eng._telemetry)
            self.assertIs(eng._backend, backend)
            self.assertTrue(eng.status['audio'])
        finally:
            eng.running.clear()
            try:
                eng._teardown_pipeline()
            except Exception:
                pass

    def test_engine_open_audio_default_keeps_legacy_select_backend_call(self):
        eng = self._engine()
        eng.running.set()
        eng.link = types.SimpleNamespace(
            stop=threading.Event(),
            dev=types.SimpleNamespace(path='/dev/hidraw0', bus='usb',
                                      virtual=True))
        out = _FakeOut()
        out.sink = 'ds-sink'
        tap = mock.Mock(channels=2, active=True)
        backend = _AudioBackendStub(tap, out)
        card = {'id': 'Controller', 'index': 4,
                'device_path': '/sys/devices/vhci/card4'}
        calls = []

        def legacy_select_backend():
            calls.append(True)
            return backend

        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[card]), \
                mock.patch('ds5.audio_backend.select_backend',
                           side_effect=legacy_select_backend), \
                mock.patch.object(engine_mod.threading, 'Thread',
                                  _NoThread):
            try:
                self.assertTrue(eng._open_audio(eng.link.dev))
                self.assertEqual(calls, [True])
                self.assertIs(eng._backend, backend)
            finally:
                eng.running.clear()
                try:
                    eng._teardown_pipeline()
                except Exception:
                    pass

    def test_latency_telemetry_concurrent_lazy_ring_publication(self):
        for _attempt in range(5):
            telemetry = LatencyTelemetry(enabled=False)
            barrier = threading.Barrier(2)
            errors = []

            def worker(worker_id):
                try:
                    barrier.wait()
                    telemetry.enabled = True
                    for index in range(100):
                        telemetry.record_block(
                            worker_id * 1000 + index, 0.25,
                            mixer_ms=0.1, write_ms=0.05,
                            now=float(index) * 0.01)
                        telemetry.record_iso_queue(
                            index % 4 + 1, age_ms=1.0)
                except Exception as exc:  # pragma: no cover - regression
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(worker_id,))
                       for worker_id in (0, 1)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5.0)
                self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertIsNotNone(telemetry._block_process_ring)
            self.assertIsNotNone(telemetry._mixer_ring)
            self.assertIsNotNone(telemetry._due_ring)
            self.assertIsNotNone(telemetry._iso_age_ring)
            snap = telemetry.snapshot()
            self.assertGreater(snap['blocks'], 0)
            self.assertGreater(snap['iso_queue_len'], 0)

    def test_engine_sync_mic_default_and_nondefault_capture_latency(self):
        def run(values, source_latency=None):
            eng = self._engine(values)
            eng.running.set()
            eng._card = {'id': 'Controller', 'index': 4}
            eng.link = types.SimpleNamespace(
                stop=threading.Event(),
                dev=types.SimpleNamespace(virtual=False))
            eng._backend = _MicBackendStub()
            created = []

            def factory(**kwargs):
                mic = _FakeMic(**kwargs)
                created.append(mic)
                return mic

            with mock.patch('ds5.mic.MicBridge', side_effect=factory):
                eng._sync_mic()
            self.assertEqual(len(created), 1)
            return created[0].kwargs

        default_kwargs = run({'mic_denoise': False, 'mic_rnnoise': False})
        self.assertEqual(set(default_kwargs), {
            'source', 'strength', 'threshold_db', 'rnnoise', 'backend',
            'routing'})
        self.assertEqual(default_kwargs['source'], 'fake-src')

        custom_kwargs = run({
            'mic_denoise': False,
            'mic_rnnoise': False,
            'audio_capture_latency_ms': 40,
            'audio_capture_process_time_ms': 15,
        })
        self.assertEqual(custom_kwargs['capture_latency_ms'], 40)
        self.assertEqual(custom_kwargs['capture_process_time_ms'], 15)
        self.assertEqual(custom_kwargs['source'], 'fake-src')

    def test_monitor_tap_telemetry_counts_short_and_empty_reads(self):
        telemetry = LatencyTelemetry(enabled=True)
        tap = MonitorTap(source='fake.monitor')
        tap.set_telemetry(telemetry)
        frames = np.arange(200, dtype='<f4').reshape(100, 2)
        tap._proc = object()
        tap._out_fd = None
        tap._buf.extend(frames.tobytes())
        got = tap.read(480)
        self.assertEqual(got.shape, (480, 2))
        np.testing.assert_array_equal(got[:100], frames)
        self.assertTrue(np.all(got[100:] == 0.0))
        snap = telemetry.snapshot()
        self.assertEqual(snap['monitor_underrun_blocks'], 1)
        self.assertEqual(snap['monitor_short_samples'], 380)

        full = np.arange(960, dtype='<f4').reshape(480, 2)
        tap._buf.extend(full.tobytes())
        got = tap.read(480)
        np.testing.assert_array_equal(got, full)
        snap = telemetry.snapshot()
        self.assertEqual(snap['monitor_underrun_blocks'], 1)
        self.assertEqual(snap['monitor_short_samples'], 380)

        tap.set_telemetry(None)
        self.assertIsNone(tap._telemetry)
        tap._buf.extend(frames[:10].tobytes())
        got = tap.read(480)
        self.assertEqual(got.shape, (480, 2))
        np.testing.assert_array_equal(got[:10], frames[:10])
        self.assertTrue(np.all(got[10:] == 0.0))
        snap = telemetry.snapshot()
        self.assertEqual(snap['monitor_underrun_blocks'], 1)
        self.assertEqual(snap['monitor_short_samples'], 380)

    def test_bridge_iso_queue_normal_pop_and_external_mismatch(self):
        now = [100.0]

        def clock():
            return now[0]

        telemetry = LatencyTelemetry(enabled=True)
        backend = BridgeBackend(
            _FakeBt(), clock=clock, reservoir=_FakeReservoir(),
            downsampler=_FakeDownsampler(), telemetry=telemetry)
        processed = []
        done = threading.Event()

        def fake_on_iso_out(frames):
            processed.append(frames)
            done.set()

        backend.on_iso_out = fake_on_iso_out
        backend.submit_iso_out(b'a' * 16)
        now[0] = 100.025
        thread = threading.Thread(target=backend._iso_out_loop, daemon=True)
        thread.start()
        try:
            self.assertTrue(done.wait(1.0))
        finally:
            backend.stop.set()
            with backend._iso_out_cv:
                backend._iso_out_cv.notify_all()
            thread.join(timeout=1.0)
        self.assertEqual(processed, [b'a' * 16])
        snap = telemetry.snapshot()
        self.assertTrue(snap['iso_queue_age_available'])
        self.assertAlmostEqual(snap['iso_queue_age_ms']['max'], 25.0)
        self.assertEqual(snap['iso_queue_len'], 0)

        mismatch_tel = LatencyTelemetry(enabled=True)
        mismatch = BridgeBackend(
            _FakeBt(), reservoir=_FakeReservoir(),
            downsampler=_FakeDownsampler(),
            telemetry=mismatch_tel)
        mismatch.submit_iso_out(b'x' * 16)
        mismatch.iso_out_queue.append(b'extra')
        self.assertIsInstance(mismatch.iso_out_queue, deque)
        self.assertTrue(all(isinstance(item, bytes)
                            for item in mismatch.iso_out_queue))
        mismatch.refresh_telemetry()
        m_snap = mismatch_tel.snapshot()
        self.assertEqual(m_snap['iso_queue_len'], 2)
        self.assertFalse(m_snap['iso_queue_age_available'])

    def test_bridge_debug_metrics_and_observe_key_sets_unchanged(self):
        backend = BridgeBackend(
            _FakeBt(), reservoir=_FakeReservoir(),
            downsampler=_FakeDownsampler(),
            telemetry=LatencyTelemetry(enabled=True))
        self.assertEqual(set(backend.debug_metrics()), {
            'stream_mode', 'packets_full', 'packets_haptics_only',
            'fallbacks', 'stream_idle_transitions', 'stream_errors',
            'write_errors', 'rx_bt', 'rx_usb_out', 'rx_errors',
            'hid_in_drops', 'iso_in_packets', 'mic_packets',
            'opus_discarded', 'haptics_only_available',
            'haptics_only_backoff', 'haptics_only_retry_at',
            'haptics_only_last_failure_at', 'haptics_only_recovered_at',
            'haptics_only_last_error', 'haptics_only_recoveries',
            'haptics_only_retries', 'feature_error',
            'bt_write_error',
        })
        bridge = Bridge()
        self.assertEqual(set(bridge.observe()), {
            'running', 'backend_present', 'mic_status_available', 'error',
            'driver_state', 'driver_error', 'cleanup_errors', 'metrics',
            'mic'})

    def test_bridge_stream_step_records_bt_pending_and_mode(self):
        clock = _FakeClock(1000.0)
        writer = _FakeWriter()
        telemetry = LatencyTelemetry(enabled=True)
        pipeline = BtStreamPipeline(
            reservoir=_FakeReservoir(), downsampler=_FakeDownsampler())
        backend = BridgeBackend(
            writer, clock=clock, sleep=clock.sleep, pipeline=pipeline,
            telemetry=telemetry)
        pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL, generation=1,
            opus_pending=[b'o' * 200, b'o' * 200, b'o' * 200],
            haptic_pending=[])
        _next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        snap = telemetry.snapshot()
        self.assertEqual(snap['bt_stream_mode'], STREAM_MODE_FULL)
        self.assertEqual(snap['bt_pending_max'], 2)

    def test_engine_bridge_step_passes_fresh_options_to_bridge(self):
        created = []

        class _CapturingBridge:
            def __init__(self, backend_options=None, **kwargs):
                self.backend_options = backend_options
                self.running = False
                self.error = None
                self.started = 0
                self.stop_calls = 0
                self.driver_state = 'bound'
                self.driver_error = None
                self.cleanup_errors = []
                created.append(self)

            def start(self):
                self.started += 1
                self.running = True
                return True

            def stop(self):
                self.stop_calls += 1
                self.running = False

            def observe(self, include_metrics=True):
                return {
                    'running': bool(self.running),
                    'backend_present': False,
                    'mic_status_available': False,
                    'error': self.error,
                    'driver_state': self.driver_state,
                    'driver_error': self.driver_error,
                    'cleanup_errors': list(self.cleanup_errors),
                    'metrics': {},
                    'mic': None,
                }

            def set_mic_controls(self, *args):
                pass

            def mic_status(self):
                return None

        eng = Engine(self._config({
            'connection': 'auto',
            'bridge_auto': True,
            'bt_haptics_downsampler': 'quality',
            'bt_haptics_dither': 'tpdf',
            'bt_haptics_noise_shaping': 'first_order',
            'bt_haptic_silence_level': 120,
            'bt_max_pending_packets': 5,
            'bt_stream_latency_byte': 64,
            'bt_iso_out_queue_max': 6,
            'latency_telemetry_enabled': True,
        }), manage_bridge=True)
        eng.running.set()
        raw = types.SimpleNamespace(bus='bt', virtual=False,
                                    path='/dev/bt')
        with mock.patch.object(engine_mod, 'enumerate_devices',
                               return_value=[]), \
                mock.patch.object(engine_mod, 'find_device',
                                  return_value=raw), \
                mock.patch('ds5.bridge.Bridge', _CapturingBridge):
            eng._bridge_step()
        self.assertEqual(len(created), 1)
        options_factory = created[0].backend_options
        self.assertTrue(callable(options_factory))
        opts = options_factory()
        second = options_factory()
        self.assertIsInstance(opts['downsampler'],
                              QualityHapticDownsampler)
        self.assertIsInstance(second['downsampler'],
                              QualityHapticDownsampler)
        self.assertIsNot(opts['downsampler'], second['downsampler'])
        self.assertEqual(opts['haptic_silence_level'], 120)
        self.assertEqual(opts['max_pending_packets'], 5)
        self.assertEqual(opts['latency_byte'], 64)
        self.assertEqual(opts['iso_out_queue_max'], 6)
        self.assertIs(opts['telemetry'], eng._telemetry)
        self.assertEqual(eng._bridge, created[0])


if __name__ == '__main__':
    unittest.main()
