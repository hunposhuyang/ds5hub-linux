"""Performance and boundary tests for the DS5Hub Linux userspace stack.

The suite is intentionally hardware-free: it uses unit-level fakes, loopback
servers and deterministic numpy inputs.  It covers audio DSP hot-path bounds,
memory growth, queue/buffer limits, protocol validation and lifecycle cleanup.

Run with:
    python -m unittest discover -s tests -p 'test_performance_boundaries.py' -v
    python tests/test_performance_boundaries.py -v
    DS5_PERF_STRICT=1 python tests/test_performance_boundaries.py -v
"""
from __future__ import annotations

import gc
import json
import math
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import config as config_mod  # noqa: E402
from ds5 import hidproto  # noqa: E402
from ds5 import mic as mic_mod  # noqa: E402
from ds5.audio import (  # noqa: E402
    AudioError,
    validate_sink_target,
    validate_virtual_sink_name,
    validate_virtual_sink_spec,
)
from ds5.bridge import BridgeBackend  # noqa: E402
from ds5.btstream import BtStreamPipeline  # noqa: E402
from ds5.btcodec import (  # noqa: E402
    HapticDownsampler,
    OPUS_FRAME_SAMPLES,
    OPUS_PAYLOAD_BYTES,
    SpeakerReservoir,
)
from ds5.config import Config, DEFAULTS  # noqa: E402
from ds5.dsp import HOP as DSP_HOP, NFFT, RATE as DSP_RATE, HapticEngine  # noqa: E402
from ds5.engine import Engine  # noqa: E402
from ds5.event_proto import (  # noqa: E402
    Event,
    Layer,
    MAX_LINE_BYTES,
    PROTOCOL_VERSION,
    ProtocolError,
    SessionClosed,
    decode_json_line,
    parse_command,
)
from ds5.event_server import EventInbox, EventServer  # noqa: E402
from ds5.event_synth import (  # noqa: E402
    HOP as SYNTH_HOP,
    MAX_LAYERS,
    MAX_LAYERS_PER_SESSION,
    MAX_VOICES,
    HapticSynth,
)
from ds5.mic import MicBridge, MicDenoise  # noqa: E402
from ds5.usbip import protocol as usbip_proto  # noqa: E402
from ds5.usbip.server import (  # noqa: E402
    DeviceBackend,
    ISO_MAX_TRANSFER,
    UsbipServer,
)

_DS_THREAD_PREFIXES = (
    'ds5-engine',
    'ds5-bridge',
    'ds5-usbip-',
    'event-server-',
    'event-client-',
)


# ---------------------------------------------------------------------------
# Shared helpers


def _perf_strict() -> bool:
    return os.environ.get('DS5_PERF_STRICT', '').strip().lower() in (
        '1', 'true', 'yes', 'on'
    )


def _limit(loose: float, strict: float) -> float:
    """Return strict or CI-safe loose threshold based on DS5_PERF_STRICT."""
    return strict if _perf_strict() else loose


def _metric_value(value) -> str:
    if isinstance(value, float):
        return f'{value:.4f}'
    return str(value)


def _emit_metric(label: str, **values) -> None:
    rendered = ' '.join(
        f'{key}={_metric_value(value)}' for key, value in values.items()
    )
    print(f'\n[PERF] {label}: {rendered}')


def _wait_until(predicate, timeout: float = 2.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    try:
        return bool(predicate())
    except Exception:
        return False


def _ds_thread_count() -> int:
    current = threading.current_thread()
    return sum(
        1 for thread in threading.enumerate()
        if thread is not current
        and any(thread.name.startswith(prefix)
                for prefix in _DS_THREAD_PREFIXES)
    )


def _assert_port_free(port: int) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('127.0.0.1', int(port)))
    finally:
        sock.close()


def _make_config(testcase: unittest.TestCase, values=None):
    tmp = tempfile.TemporaryDirectory(prefix='ds5-perf-')
    testcase.addCleanup(tmp.cleanup)
    path = os.path.join(tmp.name, 'config.json')
    if values is not None:
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(values, handle)
    return Config(path=path), tmp.name


def _make_mix(seconds: float, seed: int = 7):
    rng = np.random.default_rng(seed)
    n = int(round(seconds * DSP_RATE))
    t = np.arange(n, dtype=np.float64) / DSP_RATE
    left = (0.16 * np.sin(2 * np.pi * 440 * t)
            + 0.09 * np.sin(2 * np.pi * 1320 * t)
            + 0.05 * np.sin(2 * np.pi * 90 * t)).astype(np.float32)
    right = (0.16 * np.sin(2 * np.pi * 660 * t)
             + 0.09 * np.sin(2 * np.pi * 1760 * t)
             + 0.05 * np.sin(2 * np.pi * 110 * t)).astype(np.float32)
    burst_n = int(0.03 * DSP_RATE)
    if n > burst_n:
        decay = np.exp(-np.arange(burst_n) / (0.006 * DSP_RATE))
        step = int(0.25 * DSP_RATE)
        for start in range(int(0.08 * DSP_RATE), n - burst_n + 1, step):
            hit = (0.55 * rng.standard_normal(burst_n) * decay).astype(np.float32)
            left[start:start + burst_n] += hit
            right[start:start + burst_n] += 0.8 * hit
    return (np.clip(left, -1.0, 1.0).astype(np.float32),
            np.clip(right, -1.0, 1.0).astype(np.float32))


def _tone(seconds: float, freq: float = 1000.0, amp: float = 0.3):
    n = int(round(seconds * DSP_RATE))
    t = np.arange(n, dtype=np.float64) / DSP_RATE
    return (amp * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


def _assert_engine_state_finite(testcase: unittest.TestCase, engine: HapticEngine):
    for attr in ('gl', 'gr'):
        side = getattr(engine, attr)
        if side.H is not None:
            testcase.assertTrue(np.isfinite(side.H).all(), f'{attr}.H not finite')
    testcase.assertTrue(math.isfinite(engine.agc.gain_db))
    testcase.assertTrue(math.isfinite(engine.agc._gain))
    testcase.assertTrue(math.isfinite(engine.agc._peak))
    testcase.assertTrue(np.isfinite(engine.prev_amp_l).all())
    testcase.assertTrue(np.isfinite(engine.prev_amp_r).all())
    testcase.assertTrue(np.isfinite(engine.phase).all())


class _EventClient:
    def __init__(self, port: int, timeout: float = 2.0):
        self.sock = socket.create_connection(('127.0.0.1', int(port)),
                                             timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = bytearray()

    def close(self) -> None:
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def send_raw(self, data) -> None:
        if isinstance(data, str):
            data = data.encode('utf-8')
        assert self.sock is not None
        self.sock.sendall(data)

    def send_obj(self, obj) -> None:
        raw = json.dumps(obj, separators=(',', ':')).encode('utf-8') + b'\n'
        self.send_raw(raw)

    def recv_line(self, timeout: float = 2.0):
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
            assert self.sock is not None
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout as exc:
                raise TimeoutError('timed out waiting for JSON line') from exc
            except (ConnectionResetError, BrokenPipeError,
                    ConnectionAbortedError) as exc:
                raise EOFError('connection closed') from exc
            if not chunk:
                raise EOFError('connection closed')
            self._buf.extend(chunk)


def _hello_event_client(client: _EventClient, name: str = 'perf-client'):
    client.send_obj({'type': 'hello', 'v': PROTOCOL_VERSION, 'client': name})
    welcome = client.recv_line()
    if welcome.get('type') != 'welcome':
        raise AssertionError(f'unexpected handshake reply: {welcome!r}')
    return welcome


class _FakeBt:
    def __init__(self, reads=None, features=None, raise_when_empty=False):
        self.reads = list(reads or [])
        self.features = dict(features or {})
        self.writes = []
        self.uniq = 'd4:2f:4b:5c:48:3f'
        self.closed = False
        self.lock = threading.Lock()
        self.raise_when_empty = raise_when_empty

    def write_report(self, data):
        with self.lock:
            self.writes.append(bytes(data))
        return len(data)

    def read_report(self, size=78, timeout_ms=50):
        with self.lock:
            if self.reads:
                return self.reads.pop(0)
        if self.raise_when_empty:
            raise OSError('script exhausted')
        time.sleep(0.002)
        return None

    def get_feature(self, report_id, size=64):
        raw = self.features.get(report_id)
        if raw is None:
            raise OSError('no feature')
        return raw[:size]

    def close(self):
        self.closed = True


class _BlockingReadBt(_FakeBt):
    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def read_report(self, size=78, timeout_ms=50):
        self.entered.set()
        self.release.wait(2.0)
        return None


def _new_bridge_backend(testcase: unittest.TestCase, bt=None, **kwargs) -> BridgeBackend:
    bt = bt if bt is not None else _FakeBt()
    try:
        backend = BridgeBackend(bt, **kwargs)
    except RuntimeError as exc:
        if 'libopus' in str(exc).lower():
            testcase.skipTest(str(exc))
        raise
    testcase.addCleanup(backend.stop_all)
    return backend


class _FakeEncoder:
    def __init__(self, packet=None, size=OPUS_PAYLOAD_BYTES, factory=None):
        self.packet = packet
        self.size = int(size)
        self.factory = factory
        self.calls = []
        self.closed = False

    def encode(self, pcm):
        arr = np.asarray(pcm)
        if arr.shape != (2, OPUS_FRAME_SAMPLES):
            raise AssertionError(f'unexpected encoder frame shape {arr.shape}')
        self.calls.append(arr.shape)
        index = len(self.calls)
        if self.factory is not None:
            return self.factory(index, arr)
        if self.packet is not None:
            return self.packet
        return bytes([index % 256]) * self.size

    def close(self):
        self.closed = True


class _PumpProc:
    def __init__(self, stdout=None, stdin=None, rc=None):
        self.stdout = stdout
        self.stdin = stdin
        self.returncode = rc
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if self.returncode is None:
            self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode if self.returncode is not None else 0


def _run_mic_pump_bytes(cap_data: bytes):
    bridge = MicBridge(source='fake-src', threshold_db=-80.0)
    bridge._sink_node_id = 55
    cap_r, cap_w = os.pipe()
    play_r, play_w = os.pipe()
    cap_file = os.fdopen(cap_r, 'rb', buffering=0)
    play_file = os.fdopen(play_w, 'wb', buffering=0)
    try:
        if cap_data:
            os.write(cap_w, cap_data)
        os.close(cap_w)
        cap_w = None
        cap = _PumpProc(stdout=cap_file)
        play = _PumpProc(stdin=play_file)
        bridge._cap = cap
        bridge._play = play
        bridge._thread = threading.current_thread()
        with mock.patch.object(mic_mod, 'destroy_pw_node'):
            bridge._pump()
        os.set_blocking(play_r, False)
        chunks = []
        while True:
            try:
                chunk = os.read(play_r, 65536)
            except BlockingIOError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b''.join(chunks), bridge.status()
    finally:
        if cap_w is not None:
            try:
                os.close(cap_w)
            except OSError:
                pass
        try:
            os.close(play_r)
        except OSError:
            pass
        for stream in (cap_file, play_file):
            if not stream.closed:
                try:
                    stream.close()
                except Exception:
                    pass


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError(f'socket closed after {len(data)}/{size} bytes')
        data.extend(chunk)
    return bytes(data)


def _usbip_open_import(server: UsbipServer, busid: str = '1-1') -> socket.socket:
    sock = socket.create_connection(('127.0.0.1', int(server.port)), timeout=5.0)
    sock.settimeout(5.0)
    try:
        sock.sendall(usbip_proto.encode_op_req_import(busid))
        header = _recv_exact(sock, 8)
        version, code, status = usbip_proto.decode_op_header(header)
        if (version, code, status) != (
                usbip_proto.USBIP_VERSION, usbip_proto.OP_REP_IMPORT, 0):
            raise AssertionError(
                f'unexpected import header: {(version, code, status)}')
        body = _recv_exact(sock, 312)
        status2, device = usbip_proto.decode_op_rep_import(header + body)
        if status2 != 0 or device is None:
            raise AssertionError(f'import failed: status={status2}')
        return sock
    except BaseException:
        sock.close()
        raise


def _usbip_recv_ret_submit(sock: socket.socket, direction: int):
    header = _recv_exact(sock, usbip_proto.HEADER_SIZE)
    fields = struct.unpack('>IIIIIiiiiiII', header)
    if fields[0] != usbip_proto.RET_SUBMIT:
        raise AssertionError(f'expected RET_SUBMIT, got {fields[0]}')
    status, actual = fields[5], fields[6]
    payload = b''
    if (direction == usbip_proto.USBIP_DIR_IN and status == 0 and actual > 0):
        payload = _recv_exact(sock, actual)
    packets = fields[8]
    iso_count = 0 if usbip_proto.is_non_iso(packets) else packets
    iso_raw = (_recv_exact(sock, iso_count * usbip_proto.ISO_DESCRIPTOR_SIZE)
               if iso_count else b'')
    return usbip_proto.decode_ret_submit(
        header + payload + iso_raw, payload_length=len(payload))


def _usbip_iso_out_packet(seqnum: int, n_packets: int = 8,
                          start_frame: int = 0) -> bytes:
    payload = bytes(n_packets * 48)
    iso = [usbip_proto.IsoPacket(i * 48, 48) for i in range(n_packets)]
    return usbip_proto.encode_cmd_submit(
        seqnum, usbip_proto.USBIP_DIR_OUT, 1, b'\x00' * 8, payload, iso,
        transfer_buffer_length=len(payload), start_frame=start_frame,
        number_of_packets=n_packets)


def _closed_read(sock: socket.socket) -> bytes:
    chunks = []
    while True:
        try:
            chunk = sock.recv(4096)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            break
        if not chunk:
            break
        chunks.append(chunk)
        if sum(len(part) for part in chunks) >= 65536:
            break
    return b''.join(chunks)


def _layer_on(ident: str, event: str = 'ambience.weather',
              variant: str = 'rain', intensity: float = 0.4,
              pan: float = 0.0) -> Layer:
    return Layer(ident, True, event, variant, intensity, pan)


def _layer_off(ident: str) -> Layer:
    return Layer(ident, False, None, 'default', 0.0, 0.0)


def _event_cmd(event: str = 'ui.tick', variant: str = 'move',
               intensity: float = 1.0, pan: float = 0.0,
               seq: int | None = None) -> Event:
    return Event(event, variant, intensity, pan, seq)


# ---------------------------------------------------------------------------
# 1. Audio DSP hot-path boundaries


class DspHotPathBoundaryTests(unittest.TestCase):
    def test_block_size_boundaries_shape_finite_and_deterministic(self):
        sizes = [0, 1, 479, 480, 481, 960, 1024]
        for size in sizes:
            with self.subTest(size=size):
                if size == 0:
                    left = np.zeros(0, dtype=np.float32)
                    right = np.zeros(0, dtype=np.float32)
                else:
                    t = np.arange(size, dtype=np.float64) / DSP_RATE
                    rng = np.random.default_rng(100 + size)
                    left = (0.25 * np.sin(2 * np.pi * 440 * t)
                            + 0.08 * rng.standard_normal(size)).astype(np.float32)
                    right = (0.22 * np.sin(2 * np.pi * 660 * t)
                             + 0.07 * rng.standard_normal(size)).astype(np.float32)
                left_before = left.copy()
                right_before = right.copy()
                a = HapticEngine()
                b = HapticEngine()
                awl, awr = a.process(left, right)
                bwl, bwr = b.process(left, right)
                for out in (awl, awr, bwl, bwr):
                    self.assertIsInstance(out, np.ndarray)
                    self.assertEqual(out.shape, (DSP_HOP,))
                    self.assertEqual(out.dtype, np.float32)
                    self.assertTrue(np.isfinite(out).all())
                    self.assertLessEqual(float(np.max(np.abs(out))), 1.0 + 1e-6)
                self.assertTrue(np.array_equal(awl, bwl))
                self.assertTrue(np.array_equal(awr, bwr))
                self.assertEqual(left.tobytes(), left_before.tobytes())
                self.assertEqual(right.tobytes(), right_before.tobytes())
                _assert_engine_state_finite(self, a)
                if size == 0:
                    self.assertEqual(float(np.max(np.abs(awl))), 0.0)
                    self.assertTrue(a._idle)

    def test_extreme_signals_are_sanitized_bounded_and_recover(self):
        rng = np.random.default_rng(23)
        noise = (0.3 * rng.standard_normal(DSP_HOP)).astype(np.float32)
        extreme_pairs = [
            (np.zeros(DSP_HOP, dtype=np.float32),
             np.zeros(DSP_HOP, dtype=np.float32)),
            (noise, np.zeros(DSP_HOP, dtype=np.float32)),
            (np.ones(DSP_HOP, dtype=np.float32),
             -np.ones(DSP_HOP, dtype=np.float32)),
            (np.full(DSP_HOP, 5.0, dtype=np.float32),
             np.full(DSP_HOP, -7.0, dtype=np.float32)),
            (np.tile(np.array([100.0, -100.0], dtype=np.float32),
                     DSP_HOP // 2),
             np.full(DSP_HOP, np.nan, dtype=np.float32)),
            (np.full(DSP_HOP, np.inf, dtype=np.float32),
             np.full(DSP_HOP, -np.inf, dtype=np.float32)),
        ]
        mixed_left = noise.copy()
        mixed_right = (0.5 * noise).astype(np.float32)
        mixed_left[10] = np.nan
        mixed_left[11] = np.inf
        mixed_left[12] = -np.inf
        mixed_right[20] = np.nan
        extreme_pairs.append((mixed_left, mixed_right))

        engine = HapticEngine()
        for index, (left, right) in enumerate(extreme_pairs):
            with self.subTest(case=index):
                left_before = left.copy()
                right_before = right.copy()
                wl, wr = engine.process(left, right)
                for out in (wl, wr):
                    self.assertEqual(out.shape, (DSP_HOP,))
                    self.assertEqual(out.dtype, np.float32)
                    self.assertTrue(np.isfinite(out).all())
                    self.assertLessEqual(float(np.max(np.abs(out))),
                                         1.0 + 1e-6)
                self.assertEqual(left.tobytes(), left_before.tobytes())
                self.assertEqual(right.tobytes(), right_before.tobytes())
                _assert_engine_state_finite(self, engine)

        # The engine recovers from extreme/nonfinite state and produces output.
        left, right = _make_mix(0.8, seed=19)
        peak = 0.0
        for i in range(0, len(left) - DSP_HOP + 1, DSP_HOP):
            wl, wr = engine.process(left[i:i + DSP_HOP],
                                    right[i:i + DSP_HOP])
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
            peak = max(peak, float(np.max(np.abs(wl))),
                       float(np.max(np.abs(wr))))
        self.assertGreater(peak, 0.01)
        _assert_engine_state_finite(self, engine)

    def test_long_silence_enters_idle_without_state_growth(self):
        engine = HapticEngine()
        left, right = _make_mix(0.35, seed=33)
        for i in range(0, len(left) - DSP_HOP + 1, DSP_HOP):
            wl, wr = engine.process(left[i:i + DSP_HOP],
                                    right[i:i + DSP_HOP])
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
        zero = np.zeros(DSP_HOP, dtype=np.float32)
        entered_idle = None
        for index in range(400):
            wl, wr = engine.process(zero, zero)
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
            self.assertLessEqual(float(np.max(np.abs(wl))), 1.0 + 1e-6)
            self.assertLessEqual(float(np.max(np.abs(wr))), 1.0 + 1e-6)
            if engine._idle:
                entered_idle = index
                self.assertEqual(float(np.max(np.abs(wl))), 0.0)
                self.assertEqual(float(np.max(np.abs(wr))), 0.0)
                break
        self.assertIsNotNone(entered_idle, 'engine did not become idle')
        for _ in range(20):
            wl, wr = engine.process(zero, zero)
            self.assertEqual(float(np.max(np.abs(wl))), 0.0)
            self.assertEqual(float(np.max(np.abs(wr))), 0.0)
            self.assertTrue(engine._idle)
        # Bounded history containers must not grow without limit.
        self.assertLessEqual(len(engine.gl.flux_hist), 200)
        self.assertLessEqual(len(engine.gr.flux_hist), 200)
        self.assertLessEqual(len(engine.agc.hist), engine.agc._maxlen)
        self.assertEqual(engine.sl_fft.buf.shape, (NFFT,))
        self.assertEqual(engine.sr_fft.buf.shape, (NFFT,))
        _assert_engine_state_finite(self, engine)

    def test_variable_block_mix_is_deterministic_and_settles(self):
        sizes = [0, 1, 479, 480, 481, 960, 1024]
        left, right = _make_mix(3.0, seed=41)
        outputs = []
        for _engine in (HapticEngine(), HapticEngine()):
            engine = _engine
            engine_outputs = []
            index = 0
            for step in range(30 * len(sizes)):
                size = sizes[step % len(sizes)]
                if size == 0:
                    wl, wr = engine.process(np.zeros(0, dtype=np.float32),
                                            np.zeros(0, dtype=np.float32))
                else:
                    if index + size > len(left):
                        index = 0
                    bl = left[index:index + size]
                    br = right[index:index + size]
                    index += size
                    wl, wr = engine.process(bl, br)
                self.assertEqual(wl.shape, (DSP_HOP,))
                self.assertEqual(wr.shape, (DSP_HOP,))
                self.assertTrue(np.isfinite(wl).all())
                self.assertTrue(np.isfinite(wr).all())
                self.assertLessEqual(float(np.max(np.abs(wl))), 1.0 + 1e-6)
                self.assertLessEqual(float(np.max(np.abs(wr))), 1.0 + 1e-6)
                engine_outputs.append((wl.copy(), wr.copy()))
            # Long silence must settle even after mixed-size feeding.
            zero = np.zeros(DSP_HOP, dtype=np.float32)
            idle = False
            for _ in range(400):
                wl, wr = engine.process(zero, zero)
                if engine._idle:
                    idle = True
                    self.assertEqual(float(np.max(np.abs(wl))), 0.0)
                    self.assertEqual(float(np.max(np.abs(wr))), 0.0)
                    break
            self.assertTrue(idle, 'mixed block sequence did not settle')
            self.assertLessEqual(len(engine.gl.flux_hist), 200)
            self.assertLessEqual(len(engine.agc.hist), engine.agc._maxlen)
            outputs.append(engine_outputs)
        self.assertEqual(len(outputs[0]), len(outputs[1]))
        for (a_l, a_r), (b_l, b_r) in zip(outputs[0], outputs[1]):
            self.assertTrue(np.array_equal(a_l, b_l))
            self.assertTrue(np.array_equal(a_r, b_r))

    def test_realtime_budget_and_metrics(self):
        warm = HapticEngine()
        wl, wr = _make_mix(0.1, seed=51)
        for i in range(0, len(wl) - DSP_HOP + 1, DSP_HOP):
            warm.process(wl[i:i + DSP_HOP], wr[i:i + DSP_HOP])

        def run_timed(seconds, seed):
            left, right = _make_mix(seconds, seed=seed)
            engine = HapticEngine()
            block_ms = []
            start = time.perf_counter()
            max_peak = 0.0
            for i in range(0, len(left) - DSP_HOP + 1, DSP_HOP):
                t0 = time.perf_counter()
                ol, or_ = engine.process(left[i:i + DSP_HOP],
                                         right[i:i + DSP_HOP])
                block_ms.append((time.perf_counter() - t0) * 1000.0)
                self.assertEqual(ol.shape, (DSP_HOP,))
                self.assertTrue(np.isfinite(ol).all())
                self.assertTrue(np.isfinite(or_).all())
                max_peak = max(max_peak, float(np.max(np.abs(ol))),
                               float(np.max(np.abs(or_))))
            elapsed = time.perf_counter() - start
            self.assertLessEqual(max_peak, 1.0 + 1e-6)
            return elapsed, np.asarray(block_ms, dtype=np.float64)

        elapsed_1s, _ = run_timed(1.0, 61)
        elapsed_2s, block_ms = run_timed(2.0, 67)
        p50, p95, p99 = [float(v) for v in np.percentile(
            block_ms, [50.0, 95.0, 99.0])]
        _emit_metric(
            'dsp',
            block_p50_ms=p50,
            block_p95_ms=p95,
            block_p99_ms=p99,
            total_1s_s=elapsed_1s,
            total_2s_s=elapsed_2s,
            blocks=int(block_ms.size),
        )
        # One hop is 10 ms of audio.  Default limits leave CI headroom while
        # still enforcing the real-time budget; DS5_PERF_STRICT tightens them.
        self.assertLessEqual(p95, _limit(9.5, 4.0))
        self.assertLessEqual(p99, _limit(20.0, 10.0))
        self.assertLessEqual(elapsed_1s, _limit(1.5, 0.8))
        self.assertLessEqual(elapsed_2s, _limit(3.0, 1.5))


# ---------------------------------------------------------------------------
# 2. Memory boundaries


class MemoryBoundaryTests(unittest.TestCase):
    def test_fresh_import_rss_and_no_scipy_on_no_event_path(self):
        script = r"""
import json, os, sys
root = sys.argv[1]
sys.path.insert(0, root)

def rss_kb():
    try:
        with open('/proc/self/status', 'r', encoding='utf-8') as handle:
            for line in handle:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1])
    except OSError:
        pass
    try:
        import resource
        value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        return value
    except Exception:
        return None

before = rss_kb()
import ds5.dsp as dsp
import ds5.event_synth as event_synth
import ds5.engine as engine_mod

engine = dsp.HapticEngine()
zero = [0.0] * dsp.HOP
engine.process(zero, zero)
synth = event_synth.HapticSynth()
synth.process(event_synth.HOP)
after = rss_kb()
forbidden = sorted(
    name for name in sys.modules
    if name == 'scipy.signal' or name.startswith('scipy.signal.')
    or name == 'scipy.ndimage' or name.startswith('scipy.ndimage.')
)
delta = (after - before) if before is not None and after is not None else None
print('DS5_MEM_RESULT=' + json.dumps({
    'rss_before_kb': before,
    'rss_after_kb': after,
    'rss_delta_kb': delta,
    'forbidden': forbidden,
}))
"""
        env = os.environ.copy()
        old_pythonpath = env.get('PYTHONPATH', '')
        env['PYTHONPATH'] = (
            _ROOT + (os.pathsep + old_pythonpath if old_pythonpath else '')
        )
        proc = subprocess.run(
            [sys.executable, '-c', script, _ROOT],
            cwd=_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(proc.returncode, 0,
                         f'child failed:\nstdout={proc.stdout}\nstderr={proc.stderr}')
        result_lines = [
            line for line in proc.stdout.splitlines()
            if line.startswith('DS5_MEM_RESULT=')
        ]
        self.assertTrue(result_lines,
                        f'missing child result: {proc.stdout!r} {proc.stderr!r}')
        result = json.loads(result_lines[-1].split('=', 1)[1])
        self.assertEqual(result['forbidden'], [],
                         'no-event path must not import scipy.signal/ndimage')
        self.assertIsInstance(result['rss_before_kb'], int)
        self.assertIsInstance(result['rss_after_kb'], int)
        delta_kb = result['rss_delta_kb']
        self.assertIsInstance(delta_kb, int)
        _emit_metric(
            'import_memory',
            rss_before_kb=result['rss_before_kb'],
            rss_after_kb=result['rss_after_kb'],
            rss_delta_kb=delta_kb,
        )
        self.assertLessEqual(delta_kb, _limit(256 * 1024, 160 * 1024))

    def test_haptic_engine_long_loop_memory_bounded(self):
        left, right = _make_mix(0.5, seed=71)
        engine = HapticEngine()
        for i in range(0, min(len(left), 10 * DSP_HOP) - DSP_HOP + 1,
                       DSP_HOP):
            engine.process(left[i:i + DSP_HOP], right[i:i + DSP_HOP])
        del left, right
        left, right = _make_mix(0.5, seed=72)
        gc.collect()
        tracemalloc.start()
        try:
            gc.collect()
            base, _ = tracemalloc.get_traced_memory()
            for _ in range(4):
                for i in range(0, len(left) - DSP_HOP + 1, DSP_HOP):
                    wl, wr = engine.process(left[i:i + DSP_HOP],
                                            right[i:i + DSP_HOP])
                del wl, wr
            gc.collect()
            current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        growth = max(0, current - base)
        peak_growth = max(0, peak - base)
        _emit_metric('haptic_engine_memory',
                     tracemalloc_growth_kb=growth / 1024.0,
                     peak_kb=peak / 1024.0,
                     peak_growth_kb=peak_growth / 1024.0)
        self.assertLessEqual(growth, int(_limit(4 * 1024 * 1024,
                                                1 * 1024 * 1024)))
        # Peak bound for 4x 0.5 s HapticEngine processing rounds.
        self.assertLessEqual(peak_growth, int(_limit(8 * 1024 * 1024,
                                                     2 * 1024 * 1024)))
        self.assertLessEqual(len(engine.agc.hist), engine.agc._maxlen)
        self.assertLessEqual(len(engine.gl.flux_hist), 200)

    def test_haptic_synth_long_loop_memory_bounded(self):
        warm = HapticSynth()
        warm.handle_event(1, _event_cmd())
        warm.handle_layer(1, _layer_on('warm'), lease_ms=1000)
        warm.process(SYNTH_HOP)
        warm.clear_all()
        del warm
        gc.collect()
        tracemalloc.start()
        try:
            gc.collect()
            base, _ = tracemalloc.get_traced_memory()
            synth = HapticSynth()
            for i in range(60):
                synth.handle_event(1, _event_cmd(intensity=0.5))
                if i % 5 == 0:
                    synth.handle_layer(
                        1, _layer_on('bed', 'ambience.weather', 'rain', 0.4),
                        lease_ms=1000)
                wl, wr = synth.process(SYNTH_HOP)
                del wl, wr
            synth.clear_all()
            self.assertFalse(synth.active())
            del synth
            gc.collect()
            current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        growth = max(0, current - base)
        peak_growth = max(0, peak - base)
        _emit_metric('haptic_synth_memory',
                     tracemalloc_growth_kb=growth / 1024.0,
                     peak_kb=peak / 1024.0,
                     peak_growth_kb=peak_growth / 1024.0)
        self.assertLessEqual(growth, int(_limit(8 * 1024 * 1024,
                                                2 * 1024 * 1024)))
        # Peak bound for 60 HapticSynth event+layer process rounds.
        self.assertLessEqual(peak_growth, int(_limit(16 * 1024 * 1024,
                                                     4 * 1024 * 1024)))

    def test_mic_denoise_long_loop_memory_bounded(self):
        rng = np.random.default_rng(81)
        block = (0.15 * rng.standard_normal(480)).astype(np.float32)
        dn = MicDenoise(strength=0.5, threshold_db=-45.0)
        self.addCleanup(dn.close)
        for _ in range(100):
            dn.process(block)
        gc.collect()
        tracemalloc.start()
        try:
            gc.collect()
            base, _ = tracemalloc.get_traced_memory()
            for _ in range(200):
                out = dn.process(block)
                del out
            gc.collect()
            current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        growth = max(0, current - base)
        peak_growth = max(0, peak - base)
        _emit_metric('mic_denoise_memory',
                     tracemalloc_growth_kb=growth / 1024.0,
                     peak_kb=peak / 1024.0,
                     peak_growth_kb=peak_growth / 1024.0)
        self.assertLessEqual(growth, int(_limit(4 * 1024 * 1024,
                                                1 * 1024 * 1024)))
        # Peak bound for 200 MicDenoise 480-sample blocks.
        self.assertLessEqual(peak_growth, int(_limit(8 * 1024 * 1024,
                                                     2 * 1024 * 1024)))


# ---------------------------------------------------------------------------
# 3. Audio/config parameter boundaries


class AudioConfigBoundaryTests(unittest.TestCase):
    def test_config_sanitize_audio_parameter_boundaries(self):
        for value, expected in (
                ('auto', 'auto'), ('usb', 'usb'), ('bt', 'bt'),
                ('', 'auto'), ('AUTO', 'auto'), (None, 'auto'), (0, 'auto')):
            with self.subTest(key='connection', value=value):
                self.assertEqual(config_mod._sanitize_value(
                    'connection', value), expected)

        for key in ('bridge_auto', 'haptics_enabled', 'speaker_enabled',
                    'mic_denoise', 'mic_rnnoise', 'minimize_to_tray'):
            self.assertIs(config_mod._sanitize_value(key, True), True)
            self.assertIs(config_mod._sanitize_value(key, False), False)
            for bad in (0, 1, 'true', None, []):
                with self.subTest(key=key, bad=bad):
                    self.assertIs(config_mod._sanitize_value(key, bad),
                                  DEFAULTS[key])

        volume_cases = [
            (0, 0), (100, 100), (-1, 0), (101, 100), (100.6, 100),
            (50.4, 50), (50.6, 51),
        ]
        for value, expected in volume_cases:
            with self.subTest(key='speaker_volume', value=value):
                self.assertEqual(config_mod._sanitize_value(
                    'speaker_volume', value), expected)
        for bad in (float('nan'), float('inf'), float('-inf'), True,
                    None, '70', 10 ** 400):
            with self.subTest(key='speaker_volume', bad=bad):
                self.assertEqual(config_mod._sanitize_value(
                    'speaker_volume', bad), DEFAULTS['speaker_volume'])

        preamp_cases = [(0, 0), (7, 7), (-1, 0), (8, 7), (7.6, 7)]
        for value, expected in preamp_cases:
            with self.subTest(key='speaker_preamp', value=value):
                self.assertEqual(config_mod._sanitize_value(
                    'speaker_preamp', value), expected)
        for bad in (float('nan'), float('inf'), float('-inf'), True,
                    None, '6', 10 ** 400):
            with self.subTest(key='speaker_preamp', bad=bad):
                self.assertEqual(config_mod._sanitize_value(
                    'speaker_preamp', bad), DEFAULTS['speaker_preamp'])

        for value, expected in (('扬声器', '扬声器'), ('耳机', '耳机'),
                                ('蓝牙', '扬声器'), (3, '扬声器'),
                                (None, '扬声器')):
            with self.subTest(key='speaker_output', value=value):
                self.assertEqual(config_mod._sanitize_value(
                    'speaker_output', value), expected)

        strength_cases = [
            (0.0, 0.0), (0.3, 0.3), (1.0, 1.0), (-0.1, 0.0), (1.1, 1.0),
        ]
        for value, expected in strength_cases:
            with self.subTest(key='mic_denoise_strength', value=value):
                self.assertAlmostEqual(config_mod._sanitize_value(
                    'mic_denoise_strength', value), expected)
        for bad in (float('nan'), float('inf'), float('-inf'), True,
                    None, '0.5', 10 ** 400):
            with self.subTest(key='mic_denoise_strength', bad=bad):
                self.assertEqual(config_mod._sanitize_value(
                    'mic_denoise_strength', bad),
                    DEFAULTS['mic_denoise_strength'])

        threshold_cases = [
            (-80.0, -80.0), (-55.0, -55.0), (-10.0, -10.0),
            (-200.0, -80.0), (-9.9, -10.0),
        ]
        for value, expected in threshold_cases:
            with self.subTest(key='mic_gate_threshold_db', value=value):
                self.assertAlmostEqual(config_mod._sanitize_value(
                    'mic_gate_threshold_db', value), expected)
        for bad in (float('nan'), float('inf'), float('-inf'), True,
                    None, 'x', 10 ** 400):
            with self.subTest(key='mic_gate_threshold_db', bad=bad):
                self.assertEqual(config_mod._sanitize_value(
                    'mic_gate_threshold_db', bad),
                    DEFAULTS['mic_gate_threshold_db'])

    def test_config_load_clamps_and_persists_without_temp_leftovers(self):
        tmp = tempfile.TemporaryDirectory(prefix='ds5-config-')
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, 'config.json')
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump({
                'connection': 'usb',
                'speaker_volume': -5,
                'speaker_preamp': 99,
                'speaker_output': '耳机',
                'mic_denoise_strength': 5,
                'mic_gate_threshold_db': 12,
                'unknown_key': 'ignored',
            }, handle)
        cfg = Config(path=path)
        self.assertEqual(cfg.get('connection'), 'usb')
        self.assertEqual(cfg.get('speaker_volume'), 0)
        self.assertEqual(cfg.get('speaker_preamp'), 7)
        self.assertEqual(cfg.get('speaker_output'), '耳机')
        self.assertEqual(cfg.get('mic_denoise_strength'), 1.0)
        self.assertEqual(cfg.get('mic_gate_threshold_db'), -10.0)
        self.assertNotIn('unknown_key', cfg.data)

        # Invalid JSON / nonfinite JSON falls back to defaults without crashing.
        for text in ('{"speaker_volume": NaN}',
                     '{"speaker_volume": Infinity}',
                     '{"speaker_volume": -Infinity}',
                     '{not-json}', '[]'):
            with self.subTest(text=text):
                bad_path = os.path.join(tmp.name, 'bad.json')
                with open(bad_path, 'w', encoding='utf-8') as handle:
                    handle.write(text)
                bad_cfg = Config(path=bad_path)
                self.assertEqual(bad_cfg.get('speaker_volume'),
                                 DEFAULTS['speaker_volume'])
                self.assertEqual(bad_cfg.get('connection'),
                                 DEFAULTS['connection'])

        # Boundary values round-trip through the atomic save path.
        cfg.set('speaker_volume', 100)
        cfg.set('speaker_preamp', 0)
        cfg.set('mic_denoise_strength', 0.0)
        cfg.set('mic_gate_threshold_db', -80.0)
        reloaded = Config(path=path)
        self.assertEqual(reloaded.get('speaker_volume'), 100)
        self.assertEqual(reloaded.get('speaker_preamp'), 0)
        self.assertEqual(reloaded.get('mic_denoise_strength'), 0.0)
        self.assertEqual(reloaded.get('mic_gate_threshold_db'), -80.0)
        names = os.listdir(tmp.name)
        self.assertIn('config.json', names)
        self.assertFalse(any(name.endswith('.tmp') for name in names),
                         f'stale temp files left: {names}')

    def test_engine_speaker_fields_boundaries_and_nonfinite(self):
        cfg, _tmp = _make_config(self)
        eng = Engine(cfg, manage_bridge=False)
        eng.config.data['speaker_enabled'] = True
        eng.config.data['speaker_output'] = '扬声器'
        for volume, expected_vol, expected_hp in (
                (0, 0, 0), (50, 50, 64), (100, 100, 0x7F),
                (-1, 0, 0), (101, 100, 0x7F)):
            with self.subTest(volume=volume):
                eng.config.data['speaker_volume'] = volume
                fields = eng._speaker_fields()
                self.assertEqual(fields['speaker_volume'], expected_vol)
                self.assertEqual(fields['headphone_volume'], expected_hp)
                self.assertEqual(fields['audio_control'], 3 << 4)
        for bad in (None, 'loud', float('nan'), float('inf'),
                    float('-inf'), [], True, 10 ** 400):
            with self.subTest(bad=bad):
                eng.config.data['speaker_volume'] = bad
                eng.config.data['speaker_preamp'] = bad
                fields = eng._speaker_fields()
                self.assertEqual(fields['speaker_volume'], 70)
                self.assertEqual(fields['headphone_volume'], 89)
                self.assertEqual(fields['audio_control2'], 6)
        for preamp, expected in ((0, 0), (7, 7), (-1, 0), (8, 7)):
            with self.subTest(preamp=preamp):
                eng.config.data['speaker_volume'] = 70
                eng.config.data['speaker_preamp'] = preamp
                self.assertEqual(
                    eng._speaker_fields()['audio_control2'], expected)
        eng.config.data['speaker_enabled'] = False
        eng.config.data['speaker_volume'] = float('nan')
        fields = eng._speaker_fields()
        self.assertEqual(fields['speaker_volume'], 0)
        self.assertEqual(fields['headphone_volume'], 0)
        eng.config.data['speaker_enabled'] = True
        eng.config.data['speaker_output'] = '耳机'
        eng.config.data['speaker_preamp'] = 7
        self.assertEqual(eng._speaker_fields()['audio_control'], 0)

    def test_mic_denoise_and_bridge_parameter_boundaries(self):
        for invalid in (float('nan'), float('inf'), float('-inf'),
                        'loud', None):
            with self.subTest(strength=invalid):
                with self.assertRaises(ValueError):
                    MicDenoise(strength=invalid)
        for invalid in (float('nan'), float('inf'), float('-inf'), 'loud'):
            with self.subTest(threshold=invalid):
                with self.assertRaises(ValueError):
                    MicDenoise(threshold_db=invalid)
        for invalid in (0, -480, 7, 9):
            with self.subTest(frame_size=invalid):
                with self.assertRaises(ValueError):
                    MicDenoise(frame_size=invalid, sample_rate=48000)
        with self.assertRaises(ValueError):
            MicDenoise(sample_rate=0)
        with self.assertRaises(ValueError):
            MicDenoise(sample_rate=48000, frame_size=480, hop_size=241)

        dn = MicDenoise(strength=0.5, threshold_db=-45.0)
        self.addCleanup(dn.close)
        self.assertEqual(dn.set_strength(0.0).strength, 0.0)
        self.assertEqual(dn.set_strength(1.0).strength, 1.0)
        self.assertEqual(dn.set_strength(-0.5).strength, 0.0)
        self.assertEqual(dn.set_strength(1.5).strength, 1.0)
        for bad in (float('nan'), float('inf'), float('-inf'), 'x', None):
            with self.assertRaises(ValueError):
                dn.set_strength(bad)
        self.assertEqual(dn.set_threshold_db(-80.0).threshold_db, -80.0)
        self.assertFalse(dn.gate_enabled)
        self.assertEqual(dn.set_threshold_db(-79.0).threshold_db, -79.0)
        self.assertTrue(dn.gate_enabled)
        self.assertEqual(dn.set_threshold_db(-10.0).threshold_db, -10.0)
        self.assertEqual(dn.set_threshold_db(-200.0).threshold_db, -80.0)
        self.assertFalse(dn.gate_enabled)
        self.assertEqual(dn.set_threshold_db(50.0).threshold_db, -10.0)
        self.assertTrue(dn.gate_enabled)
        for bad in (float('nan'), float('inf'), float('-inf'), 'loud'):
            with self.assertRaises((ValueError, TypeError)):
                dn.set_threshold_db(bad)

        bridge = MicBridge(source='fake-src', strength=0.0, threshold_db=-80.0)
        self.addCleanup(bridge.stop)
        self.assertEqual(bridge.strength, 0.0)
        self.assertEqual(bridge.threshold_db, -80.0)
        bridge.set_strength(2.0)
        self.assertEqual(bridge.strength, 1.0)
        bridge.set_threshold_db(-999.0)
        self.assertEqual(bridge.threshold_db, -80.0)
        with self.assertRaises(ValueError):
            bridge.set_strength(float('nan'))
        with self.assertRaises(ValueError):
            bridge.set_threshold_db(float('nan'))
        bridge.stop()
        bridge.stop()

    def test_audio_sink_validation_boundaries(self):
        self.assertEqual(validate_sink_target('a' * 512), 'a' * 512)
        for invalid in ('', 'a' * 513, None, 5, 'bad sink', 'bad\nname'):
            with self.subTest(target=invalid):
                with self.assertRaises(AudioError):
                    validate_sink_target(invalid)
        for valid in ('ds5-mic-dn', '_sink', 'a.b-c_1'):
            self.assertEqual(validate_virtual_sink_name(valid), valid)
        for invalid in ('', '.hidden', '-leading', 'bad name',
                        'bad/slash', None, 3):
            with self.subTest(name=invalid):
                with self.assertRaises(AudioError):
                    validate_virtual_sink_name(invalid)
        self.assertEqual(validate_virtual_sink_spec('ds5-mic-dn', 1), 1)
        self.assertEqual(validate_virtual_sink_spec('ds5-mic-dn', 8), 8)
        for channels in (0, 9, -1, 'x', None):
            with self.subTest(channels=channels):
                with self.assertRaises(AudioError):
                    validate_virtual_sink_spec('ds5-mic-dn', channels)


# ---------------------------------------------------------------------------
# 4. Queue and buffer boundaries


class QueueBufferBoundaryTests(unittest.TestCase):
    def test_bridge_backend_queue_constants_and_iso_out_drop_oldest(self):
        backend = _new_bridge_backend(self)
        self.assertEqual(backend.ISO_OUT_QUEUE_MAX, 4)
        self.assertEqual(backend.HID_IN_QUEUE_MAX, 4)
        self.assertEqual(BtStreamPipeline.MAX_PENDING_PACKETS, 3)
        limit = backend.ISO_OUT_QUEUE_MAX
        frames = [bytes([i]) * 16 for i in range(limit + 3)]
        backend.submit_iso_out(b'')  # Empty input is ignored.
        self.assertEqual(len(backend.iso_out_queue), 0)
        for frame in frames:
            backend.submit_iso_out(frame)
        self.assertEqual(len(backend.iso_out_queue), limit)
        self.assertEqual(
            backend.pipeline.metrics()['iso_out_drops'], 3)
        self.assertEqual(list(backend.iso_out_queue), frames[3:])
        # Draining preserves FIFO order of the surviving items.
        popped = [backend.iso_out_queue.popleft() for _ in range(limit)]
        self.assertEqual(popped, frames[3:])

    def test_bridge_backend_downstream_pending_queues_and_limits(self):
        class FakeReservoir:
            def feed(self, left, right):
                return [bytes([0x40, i]) + bytes(198) for i in range(10)]

        class FakeDownsampler:
            def feed(self, left, right):
                return [bytes([0x80, i]) + bytes(62) for i in range(10)]

        backend = _new_bridge_backend(
            self, reservoir=FakeReservoir(), downsampler=FakeDownsampler())
        frames = np.full((48, 4), 1000, dtype=np.int16).tobytes()
        backend.on_iso_out(frames)
        snapshot = backend.pipeline.snapshot()
        metrics = backend.pipeline.metrics()
        limit = backend.pipeline.MAX_PENDING_PACKETS
        self.assertEqual(limit, 3)
        self.assertEqual(len(snapshot['opus_pending']), limit)
        self.assertEqual(len(snapshot['haptic_pending']), limit)
        self.assertEqual(metrics['opus_drops'], 10 - limit)
        self.assertEqual(metrics['haptic_drops'], 10 - limit)
        self.assertEqual(
            snapshot['opus_pending'],
            [bytes([0x40, i]) + bytes(198) for i in range(10 - limit, 10)])
        self.assertEqual(
            snapshot['haptic_pending'],
            [bytes([0x80, i]) + bytes(62) for i in range(10 - limit, 10)])
        self.assertTrue(math.isfinite(snapshot['spk_peak']))
        self.assertTrue(math.isfinite(snapshot['hap_in_peak']))
        self.assertLessEqual(snapshot['spk_peak'], 1.0)
        self.assertLessEqual(snapshot['hap_in_peak'], 1.0)

    def test_bridge_backend_on_iso_out_abnormal_lengths(self):
        backend = _new_bridge_backend(self)
        backend.on_iso_out(b'')
        backend.on_iso_out(b'\x00\x00')
        backend.on_iso_out(b'\x00\x00\x00\x00')
        metrics = backend.pipeline.metrics()
        snapshot = backend.pipeline.snapshot()
        self.assertEqual(metrics['iso_out_errors'], 0)
        self.assertEqual(len(snapshot['opus_pending']), 0)
        self.assertEqual(len(snapshot['haptic_pending']), 0)
        # 10 bytes = 5 int16 = one truncated 4-int16 frame; trailing sample is
        # dropped without error.
        backend.on_iso_out(bytes(10))
        self.assertEqual(
            backend.pipeline.metrics()['iso_out_errors'], 0)
        # Odd byte counts cannot be viewed as int16 and are recorded as errors.
        backend.on_iso_out(b'\x00\x01\x02')
        self.assertEqual(
            backend.pipeline.metrics()['iso_out_errors'], 1)
        self.assertTrue(backend.stop.is_set())
        self.assertIsNotNone(backend.error)
        self.assertIn('iso out', backend.error)

    def test_bridge_backend_hid_in_queue_drop_oldest_and_take_limits(self):
        total = 4 + 3
        reports = []
        for marker in range(total):
            report = bytearray(78)
            report[0] = hidproto.BT_INPUT_ID
            report[1] = 0x01
            report[2] = marker
            report[3:65] = bytes((marker,)) * 62
            reports.append(bytes(report))
        # An ignored non-input report type and a short report must not count.
        ignored = bytearray(78)
        ignored[0] = hidproto.BT_INPUT_ID
        ignored[1] = 0x04
        short = bytes([hidproto.BT_INPUT_ID, 0x01]) + bytes(10)
        script = reports[:2] + [bytes(ignored), short] + reports[2:]
        bt = _FakeBt(reads=script, raise_when_empty=True)
        backend = _new_bridge_backend(self, bt)
        backend._rx_loop()
        self.assertEqual(backend.rx_bt, total)
        self.assertEqual(backend.rx_errors, 1)
        self.assertTrue(backend.stop.is_set())
        limit = backend.HID_IN_QUEUE_MAX
        self.assertEqual(len(backend.hid_in_queue), limit)
        self.assertEqual(backend.hid_in_drops, total - limit)
        # Newest report is mirrored in hid_in.
        self.assertEqual(backend.hid_in[1], total - 1)
        first = backend.take_hid_in(8)
        self.assertIsNotNone(first)
        self.assertEqual(len(first), 8)
        self.assertEqual(first[1], total - limit)
        full = backend.take_hid_in(0)
        self.assertIsNotNone(full)
        self.assertEqual(len(full), 64)
        self.assertEqual(full[1], total - limit + 1)
        rest = []
        for _ in range(limit):
            item = backend.take_hid_in(64)
            if item is not None:
                rest.append(item)
        self.assertEqual([r[1] for r in rest],
                         list(range(total - limit + 2, total)))
        self.assertIsNone(backend.take_hid_in(64))

    def test_mic_denoise_input_length_and_shape_boundaries(self):
        dn = MicDenoise(strength=0.5, threshold_db=-80.0)
        self.addCleanup(dn.close)
        rng = np.random.default_rng(91)
        for size in (0, 1, 479, 480, 481, 960, 1024, 48000):
            with self.subTest(size=size):
                x = (0.2 * rng.standard_normal(size)).astype(np.float32)
                y = dn.process(x)
                self.assertEqual(y.shape, (size,))
                self.assertEqual(y.dtype, np.float32)
                self.assertTrue(np.isfinite(y).all())
                if size:
                    self.assertGreaterEqual(float(np.min(y)), -1.0)
                    self.assertLessEqual(float(np.max(y)), 1.0)
        mono_2d = np.zeros((480, 1), dtype=np.float32)
        y2d = dn.process(mono_2d)
        self.assertEqual(y2d.shape, (480,))
        with self.assertRaises(ValueError):
            dn.process(np.zeros((480, 2), dtype=np.float32))
        with self.assertRaises(ValueError):
            dn.process(np.float32(0.1))
        with self.assertRaises(ValueError):
            dn.process(['not', 'audio'])

    def test_mic_bridge_fragmented_capture_lengths(self):
        cases = [
            (0, 0), (1, 0), (2, 0), (3, 0),
            (4, 8), (5, 8), (7, 8), (8, 16),
            (480 * 4 + 3, 480 * 8),
        ]
        for nbytes, expected_out in cases:
            with self.subTest(nbytes=nbytes):
                data = bytes((index % 251 for index in range(nbytes)))
                received, status = _run_mic_pump_bytes(data)
                self.assertEqual(len(received), expected_out)
                self.assertIn('active', status)
                self.assertFalse(status['active'])

    def test_haptic_downsampler_chunk_and_flush_boundaries(self):
        for kwargs in (
                {'input_rate': 44100},
                {'reservoir_rate': 48000},
                {'output_rate': 48000},
        ):
            with self.subTest(**kwargs):
                with self.assertRaises(ValueError):
                    HapticDownsampler(**kwargs)
        ds = HapticDownsampler()
        empty = np.zeros(0, dtype=np.float32)
        self.assertEqual(ds.feed(empty, empty), [])
        self.assertEqual(ds.flush(), [])
        # A single sample is retained in the ring and emitted by flush().
        one = np.zeros(1, dtype=np.float32)
        self.assertEqual(ds.feed(one, one), [])
        flushed = ds.flush()
        self.assertEqual(len(flushed), 1)
        self.assertEqual(len(flushed[0]), 64)
        self.assertEqual(flushed[0], bytes(64))
        self.assertEqual(ds.flush(), [])
        # Huge single call: 1 s = 45000 frames @45 kHz -> 93 full blocks
        # plus one remainder payload on flush.
        left = _tone(1.0)
        right = _tone(1.0, freq=1000.0, amp=0.2)
        payloads = ds.feed(left, right)
        self.assertEqual(len(payloads), 93)
        self.assertTrue(all(len(p) == 64 for p in payloads))
        tail = ds.flush()
        self.assertEqual(len(tail), 1)
        self.assertEqual(len(tail[0]), 64)
        self.assertEqual(ds.flush(), [])
        # Input validation boundaries.
        with self.assertRaises(ValueError):
            ds.feed(np.zeros(10, dtype=np.float32),
                    np.zeros(11, dtype=np.float32))
        with self.assertRaises(ValueError):
            ds.feed(np.zeros((10, 1), dtype=np.float32),
                    np.zeros((10, 1), dtype=np.float32))
        with self.assertRaises(TypeError):
            ds.feed(np.array(['x'], dtype=object), np.array(['x'], dtype=object))

    def test_speaker_reservoir_chunk_and_flush_boundaries(self):
        encoder = _FakeEncoder()
        reservoir = SpeakerReservoir(encoder=encoder)
        self.assertEqual(reservoir.feed(np.zeros(0, dtype=np.float32),
                                         np.zeros(0, dtype=np.float32)), [])
        one = np.zeros(1, dtype=np.float32)
        self.assertEqual(reservoir.feed(one, one), [])
        with self.assertRaises(ValueError):
            reservoir.feed(np.zeros(10, dtype=np.float32),
                           np.zeros(11, dtype=np.float32))
        with self.assertRaises(ValueError):
            reservoir.feed(np.zeros((10, 1), dtype=np.float32),
                           np.zeros((10, 1), dtype=np.float32))
        with self.assertRaises(TypeError):
            reservoir.feed(np.array(['x'], dtype=object),
                           np.array(['x'], dtype=object))
        self.assertEqual(reservoir.flush(count=0), [])
        self.assertEqual(reservoir.flush(count=-3), [])
        flushed = reservoir.flush(count=2)
        self.assertEqual(len(flushed), 2)
        self.assertTrue(all(len(p) == 200 for p in flushed))

        # Huge single call: 1 s -> 93 blocks of 480 frames @45 kHz.
        calls_before = len(encoder.calls)
        packets = reservoir.feed(_tone(1.0), _tone(1.0, amp=0.2))
        self.assertEqual(len(packets), 93)
        self.assertTrue(all(len(p) == 200 for p in packets))
        self.assertEqual(len(encoder.calls) - calls_before, 93)
        self.assertTrue(all(shape == (2, OPUS_FRAME_SAMPLES)
                            for shape in encoder.calls))
        reservoir.flush(count=1)
        reservoir.close()
        reservoir.close()  # idempotent
        with self.assertRaises(RuntimeError):
            reservoir.feed(np.zeros(480, dtype=np.float32),
                           np.zeros(480, dtype=np.float32))
        with self.assertRaises(RuntimeError):
            reservoir.flush()

        # Short packets are padded to exactly 200 bytes; oversized fail.
        pad_encoder = _FakeEncoder(factory=lambda idx, arr: b'\x01\x02')
        with SpeakerReservoir(encoder=pad_encoder) as pad_res:
            out = pad_res.feed(np.zeros(1024, dtype=np.float32),
                               np.zeros(1024, dtype=np.float32))
            self.assertEqual(len(out), 2)
            self.assertEqual(out[0][:2], b'\x01\x02')
            self.assertEqual(out[0][2:], bytes(198))
        big_encoder = _FakeEncoder(factory=lambda idx, arr: b'x' * 201)
        with SpeakerReservoir(encoder=big_encoder) as big_res:
            with self.assertRaises(RuntimeError):
                big_res.feed(np.zeros(1024, dtype=np.float32),
                             np.zeros(1024, dtype=np.float32))

    def test_stream_report_size_crc_layout_and_field_length_errors(self):
        rep = hidproto.stream_report()
        self.assertEqual(len(rep), 398)
        self.assertEqual(rep[0], hidproto.BT_STREAM_ID)
        self.assertEqual(rep[2], 0x91)
        self.assertEqual(rep[3], 0x07)
        self.assertEqual(rep[4], 0xFE)
        self.assertEqual(rep[11], 0x90)
        self.assertEqual(rep[12], 0x3F)
        self.assertEqual(bytes(rep[394:398]),
                         hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, rep))
        self.assertEqual(len(bytes(hidproto.stream_report())), 398)

        haptics = bytes(range(64))
        opus = bytes((index % 251 for index in range(200)))
        common = bytes((index % 251 for index in range(47)))
        built = hidproto.stream_report(
            common47=common, latency=0x10, audio_seq=254,
            haptics64=haptics, opus200=opus, seq=15, mic=True)
        self.assertEqual(len(built), 398)
        self.assertEqual(built[1], 0xF0)
        self.assertEqual(built[4], 0xFF)
        self.assertEqual(built[9], 0x10)
        self.assertEqual(built[10], 254)
        self.assertEqual(bytes(built[13:60]), common)
        self.assertEqual(built[76], 0x92)
        self.assertEqual(built[77], 0x40)
        self.assertEqual(bytes(built[78:142]), haptics)
        self.assertEqual(built[142], 0x93)
        self.assertEqual(built[143], 0xC8)
        self.assertEqual(bytes(built[144:344]), opus)
        self.assertEqual(bytes(built[394:398]),
                         hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, built))
        following = hidproto.stream_report(
            common47=common, latency=0x10, audio_seq=255, seq=0)
        self.assertEqual(following[1], 0x00)
        self.assertEqual(following[10], 255)
        after_wrap = hidproto.stream_report(
            common47=common, latency=0x10, audio_seq=0, seq=1)
        self.assertEqual(after_wrap[10], 0x00)

        for kwargs in (
                {'common47': bytes(46)},
                {'common47': bytes(48)},
                {'haptics64': bytes(63)},
                {'haptics64': bytes(65)},
                {'opus200': bytes(199)},
                {'opus200': bytes(201)},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    hidproto.stream_report(**kwargs)

    def test_stream_report_parameter_bounds_and_sequences(self):
        built = hidproto.stream_report(latency=0, audio_seq=255,
                                       haptics64=bytes(64),
                                       opus200=bytes(200))
        self.assertEqual(built[9], 0)
        self.assertEqual(built[10], 255)
        next_built = hidproto.stream_report(latency=255, audio_seq=0,
                                            haptics64=bytes(64),
                                            opus200=bytes(200))
        self.assertEqual(next_built[9], 255)
        self.assertEqual(next_built[10], 0)
        for kwargs in (
                {'latency': -1}, {'latency': 256},
                {'audio_seq': -1}, {'audio_seq': 256},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    hidproto.stream_report(**kwargs)
        with self.assertRaises(ValueError):
            hidproto.stream_report(latency='bad')
        self.assertEqual(hidproto.stream_report(seq=31)[1], 0xF0)
        self.assertEqual(hidproto.stream_report(seq=-1)[1], 0xF0)

    def test_hidproto_output_report_validation_boundaries(self):
        usb = hidproto.usb_output(speaker_volume=0, headphone_volume=0)
        self.assertEqual(len(usb), hidproto.USB_OUTPUT_SIZE)
        self.assertEqual(usb[0], hidproto.USB_OUTPUT_ID)
        usb_max = hidproto.usb_output(speaker_volume=255,
                                      headphone_volume=255,
                                      audio_control2=255)
        self.assertEqual(len(usb_max), 63)
        with self.assertRaises(ValueError):
            hidproto.usb_output(speaker_volume=256)
        with self.assertRaises(ValueError):
            hidproto.usb_output(speaker_volume=-1)
        with self.assertRaises(TypeError):
            hidproto.usb_output(no_such_field=1)
        with self.assertRaises(ValueError):
            hidproto.usb_output(left_effect=b'\x00' * 10)
        bt = hidproto.bt_output(7, left_effect=b'\x05' + b'\x00' * 10)
        self.assertEqual(len(bt), hidproto.BT_OUTPUT_SIZE)
        self.assertEqual(bt[0], hidproto.BT_OUTPUT_ID)
        self.assertEqual(bt[1], 7 << 4)
        self.assertEqual(bytes(bt[74:78]),
                         hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, bt))

    def test_event_inbox_overflow_order_and_thread_safety(self):
        for invalid in (0, -1):
            with self.assertRaises(ValueError):
                EventInbox(maxsize=invalid)
        inbox = EventInbox(maxsize=2)
        items = [
            (1, _event_cmd(seq=0)),
            (1, _event_cmd(seq=1)),
            (2, _event_cmd(seq=2)),
            (2, _event_cmd(seq=3)),
        ]
        self.assertFalse(inbox.put_detailed(*items[0]))
        self.assertFalse(inbox.put_detailed(*items[1]))
        self.assertTrue(inbox.put_detailed(*items[2]))
        self.assertTrue(inbox.put_detailed(*items[3]))
        self.assertEqual(inbox.qsize(), 2)
        self.assertEqual(inbox.dropped, 2)
        self.assertTrue(inbox.put_close(9))
        self.assertEqual(inbox.qsize(), 2)
        self.assertEqual(inbox.dropped, 3)
        self.assertEqual(inbox.drain(0), [])
        self.assertEqual(inbox.drain(-1), [])
        self.assertEqual(inbox.drain('bad'), [])
        self.assertEqual(inbox.qsize(), 2)
        first = inbox.drain(1)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0][0], 2)
        self.assertEqual(first[0][1].seq, 3)
        rest = inbox.drain(10)
        self.assertEqual(len(rest), 1)
        self.assertEqual(rest[0][0], 9)
        self.assertIsInstance(rest[0][1], SessionClosed)
        self.assertTrue(inbox.empty())

        concurrent = EventInbox(maxsize=16)
        errors = []
        barrier = threading.Barrier(4)

        def producer(worker):
            try:
                barrier.wait()
                for index in range(100):
                    concurrent.put(worker, _event_cmd(seq=index))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=producer, args=(w,), daemon=True)
                   for w in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(concurrent.qsize(), 16)
        self.assertEqual(concurrent.dropped, 400 - 16)
        drained = concurrent.drain(100)
        self.assertEqual(len(drained), 16)
        self.assertTrue(concurrent.empty())

    def test_event_server_queue_full_drops_oldest(self):
        inbox = EventInbox(maxsize=2)
        server = EventServer(
            inbox, port=0, event_burst=64, global_event_burst=64,
        )
        self.assertTrue(server.start(), server.status())
        self.addCleanup(server.stop)
        client = _EventClient(server.port)
        self.addCleanup(client.close)
        _hello_event_client(client)
        for seq in range(5):
            client.send_obj({
                'type': 'event', 'event': 'ui.tick', 'variant': 'move',
                'intensity': 0.5, 'pan': 0.0, 'seq': seq,
            })
        self.assertTrue(_wait_until(
            lambda: server.status()['received'] >= 5, timeout=2.0))
        self.assertEqual(server.status()['queue_drops'], 3)
        self.assertEqual(inbox.dropped, 3)
        self.assertEqual(inbox.qsize(), 2)
        kept = inbox.drain(10)
        self.assertEqual([cmd.seq for _sid, cmd in kept], [3, 4])

    def test_event_server_lease_ms_boundaries(self):
        for lease_ms in (0, 1, 60000):
            with self.subTest(lease_ms=lease_ms):
                server = EventServer(EventInbox(), port=0, lease_ms=lease_ms)
                self.assertTrue(server.start(), server.status())
                client = None
                try:
                    client = _EventClient(server.port)
                    welcome = _hello_event_client(client)
                    self.assertEqual(welcome['lease_ms'], lease_ms)
                finally:
                    if client is not None:
                        client.close()
                    server.stop()

    def test_event_protocol_numeric_and_line_boundaries(self):
        for intensity in (0, 0.0, 0.5, 1, 1.0):
            cmd = parse_command({'type': 'event', 'event': 'impact',
                                 'intensity': intensity, 'pan': 0})
            self.assertEqual(cmd.intensity, float(intensity))
        for pan in (-1, -1.0, 0, 0.5, 1, 1.0):
            cmd = parse_command({'type': 'event', 'event': 'impact',
                                 'pan': pan})
            self.assertEqual(cmd.pan, float(pan))
        cmd = parse_command({'type': 'event', 'event': 'impact',
                             'intensity': -5, 'pan': 5})
        self.assertEqual((cmd.intensity, cmd.pan), (0.0, 1.0))
        cmd = parse_command({'type': 'event', 'event': 'impact',
                             'intensity': 5, 'pan': -5})
        self.assertEqual((cmd.intensity, cmd.pan), (1.0, -1.0))
        for field, bad in (
                ('intensity', float('nan')), ('intensity', float('inf')),
                ('intensity', -float('inf')), ('intensity', True),
                ('intensity', '0.5'), ('intensity', 10 ** 400),
                ('pan', float('nan')), ('pan', float('inf')),
                ('pan', False), ('pan', None), ('pan', '0'),
        ):
            with self.subTest(field=field, bad=bad):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command({'type': 'event', 'event': 'impact',
                                   field: bad})
                self.assertEqual(ctx.exception.code, 'bad_request')
        max_seq = (1 << 53) - 1
        self.assertEqual(parse_command({
            'type': 'event', 'event': 'impact', 'seq': 0}).seq, 0)
        self.assertEqual(parse_command({
            'type': 'event', 'event': 'impact', 'seq': max_seq}).seq, max_seq)
        for bad in (-1, max_seq + 1, True, False, 1.0, '1', None):
            with self.subTest(seq=bad):
                with self.assertRaises(ProtocolError):
                    parse_command({'type': 'event', 'event': 'impact',
                                   'seq': bad})
        self.assertEqual(parse_command({
            'type': 'layer', 'id': 'a' * 32,
            'event': 'ambience.weather'}).id, 'a' * 32)
        for ident in ('', 'a' * 33, 'bad id', 'bad/id', None):
            with self.assertRaises(ProtocolError):
                parse_command({'type': 'layer', 'id': ident,
                               'event': 'ambience.weather'})
        base = b'{"type":"ping"}'
        exact = base + b' ' * (MAX_LINE_BYTES - len(base))
        self.assertEqual(len(exact), MAX_LINE_BYTES)
        self.assertEqual(decode_json_line(exact), {'type': 'ping'})
        with self.assertRaises(ProtocolError) as ctx:
            decode_json_line(exact + b' ')
        self.assertEqual(ctx.exception.code, 'too_large')
        self.assertTrue(ctx.exception.fatal)

    def test_haptic_synth_limits_and_ttl_boundaries(self):
        synth = HapticSynth()
        for index in range(MAX_VOICES + 12):
            synth.handle_event(1, _event_cmd('weapon.fire', 'pistol',
                                             1.0, 0.0, seq=index))
        status = synth.status()
        self.assertEqual(status['voices'], MAX_VOICES)
        self.assertEqual(status['dropped'], 12)
        wl, wr = synth.process(SYNTH_HOP)
        self.assertEqual(wl.shape, (SYNTH_HOP,))
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        self.assertLessEqual(float(np.max(np.abs(wl))), MAX_VOICES + 1e-6)
        self.assertLessEqual(float(np.max(np.abs(wr))), MAX_VOICES + 1e-6)
        synth.clear_all()
        self.assertFalse(synth.active())

        per_session = HapticSynth()
        for index in range(MAX_LAYERS_PER_SESSION + 3):
            per_session.handle_layer(
                1, _layer_on(f's{index}', intensity=0.5), lease_ms=5000)
        self.assertEqual(per_session.layer_count, MAX_LAYERS_PER_SESSION)
        self.assertEqual(per_session.status()['layers'],
                         MAX_LAYERS_PER_SESSION)
        self.assertEqual(per_session.status()['dropped'], 3)

        # Turning a layer off frees its slot for a replacement even before the
        # fade finishes; an active layer is never evicted.
        before = per_session.status()['dropped']
        per_session.handle_layer(1, _layer_off('s0'))
        per_session.handle_layer(
            1, _layer_on('replacement', intensity=0.5), lease_ms=5000)
        st = per_session.status()
        self.assertEqual(st['layers'], MAX_LAYERS_PER_SESSION)
        self.assertEqual(st['dropped'], before)

        global_layers = HapticSynth()
        attempts = 0
        for session in (1, 2, 3):
            for index in range(MAX_LAYERS_PER_SESSION + 1):
                attempts += 1
                global_layers.handle_layer(
                    session, _layer_on(f's{session}-{index}', intensity=0.4),
                    lease_ms=5000)
        self.assertEqual(global_layers.layer_count, MAX_LAYERS)
        self.assertEqual(global_layers.status()['layers'], MAX_LAYERS)
        self.assertEqual(global_layers.status()['dropped'],
                         attempts - MAX_LAYERS)

        # TTL / lease boundaries: 0, negative, NaN and Inf expire immediately;
        # a very large lease stays active.  clear_session frees only that
        # session.
        for lease in (0, -10, float('nan'), float('inf'), float('-inf')):
            with self.subTest(lease=lease):
                ttl = HapticSynth()
                ttl.handle_layer(1, _layer_on('l'), lease_ms=lease)
                self.assertTrue(ttl.has_active_layers())
                wl, wr = ttl.process(SYNTH_HOP)
                self.assertEqual(wl.shape, (SYNTH_HOP,))
                self.assertFalse(ttl.has_active_layers())
                self.assertEqual(ttl.layer_count, 0)
                self.assertFalse(ttl.active())
        huge = HapticSynth()
        huge.handle_layer(1, _layer_on('long'), lease_ms=10 ** 9)
        for _ in range(100):
            huge.process(SYNTH_HOP)
        self.assertTrue(huge.has_active_layers())
        huge.clear_session(999)
        self.assertTrue(huge.has_active_layers())
        huge.clear_session(1)
        self.assertFalse(huge.active())
        self.assertEqual(huge.layer_count, 0)

    def test_haptic_synth_process_and_param_boundaries(self):
        synth = HapticSynth()
        synth.handle_layer(1, _layer_on('bed', intensity=0.5), lease_ms=5000)
        synth.handle_event(1, _event_cmd('ui.tick', 'move', 1.0, 0.0))
        for size in (0, 1, 479, 480, 481, 1024):
            with self.subTest(size=size):
                wl, wr = synth.process(size)
                self.assertEqual(wl.shape, (size,))
                self.assertEqual(wr.shape, (size,))
                self.assertEqual(wl.dtype, np.float32)
                self.assertTrue(np.isfinite(wl).all())
                self.assertTrue(np.isfinite(wr).all())
                if size:
                    self.assertLessEqual(float(np.max(np.abs(wl))),
                                         float(MAX_VOICES) + 1.0)
        for bad in (-1, -480):
            with self.assertRaises(ValueError):
                synth.process(bad)
        with self.assertRaises(ValueError):
            synth.process('bad')
        synth.clear_all()
        wl, wr = synth.process(0)
        self.assertEqual(wl.shape, (0,))
        self.assertFalse(synth.active())

        # Boundary event parameters: intensity is clamped, 0/NaN drop, >1
        # matches 1.0, and hard pan silences the opposite channel.
        for invalid in (0, -1, float('nan')):
            s = HapticSynth()
            s.handle_event(1, _event_cmd(intensity=invalid))
            self.assertFalse(s.active())
            self.assertEqual(s.status()['dropped'], 0)
        one = HapticSynth()
        over = HapticSynth()
        one.handle_event(1, _event_cmd(intensity=1.0, pan=-1.0))
        over.handle_event(1, _event_cmd(intensity=5.0, pan=-5.0))
        l1, r1 = one.process(5120)
        l2, r2 = over.process(5120)
        self.assertTrue(np.array_equal(l1, l2))
        self.assertTrue(np.array_equal(r1, r2))
        self.assertGreater(float(np.max(np.abs(l1))), 0.0)
        self.assertEqual(float(np.max(np.abs(r1))), 0.0)
        self.assertFalse(one.active())

        # Deterministic event+layer sequence.
        def render():
            s = HapticSynth()
            s.handle_layer(3, _layer_on('bed', intensity=0.6, pan=0.2),
                           lease_ms=300)
            s.handle_event(4, _event_cmd('weapon.fire', 'pistol', 0.8, 0.4))
            out_l, out_r = [], []
            for _ in range(20):
                wl, wr = s.process(SYNTH_HOP)
                out_l.append(wl)
                out_r.append(wr)
            return np.concatenate(out_l), np.concatenate(out_r)

        a_l, a_r = render()
        b_l, b_r = render()
        self.assertTrue(np.array_equal(a_l, b_l))
        self.assertTrue(np.array_equal(a_r, b_r))

    def test_usbip_server_iso_submit_limits(self):
        server = UsbipServer(DeviceBackend(), host='127.0.0.1', port=0,
                             client_timeout=5.0)
        server.start()
        self.addCleanup(server.stop)

        # ISO packet count above USBIP_MAX_ISO_PACKETS closes the connection.
        sock = _usbip_open_import(server)
        self.addCleanup(sock.close)
        header = usbip_proto.encode_submit_header(
            1, usbip_proto.USBIP_DIR_IN, 0x02,
            transfer_buffer_length=0,
            number_of_packets=usbip_proto.USBIP_MAX_ISO_PACKETS + 1,
        )
        sock.sendall(header)
        self.assertEqual(_closed_read(sock), b'')
        self.assertTrue(_wait_until(
            lambda: server._active_session is None, timeout=2.0))
        sock.close()

        # Generic transfer_buffer_length above USBIP_MAX_TRANSFER closes too.
        sock = _usbip_open_import(server)
        self.addCleanup(sock.close)
        header = usbip_proto.encode_submit_header(
            2, usbip_proto.USBIP_DIR_IN, 0,
            transfer_buffer_length=usbip_proto.USBIP_MAX_TRANSFER + 1,
            number_of_packets=0,
        )
        sock.sendall(header)
        self.assertEqual(_closed_read(sock), b'')
        self.assertTrue(_wait_until(
            lambda: server._active_session is None, timeout=2.0))
        sock.close()

        # ISO-specific transfer cap is rejected with a STALL completion.
        sock = _usbip_open_import(server)
        self.addCleanup(sock.close)
        iso = [usbip_proto.IsoPacket(0, 24), usbip_proto.IsoPacket(24, 24)]
        header = usbip_proto.encode_submit_header(
            3, usbip_proto.USBIP_DIR_IN, 0x02,
            transfer_buffer_length=ISO_MAX_TRANSFER + 1,
            number_of_packets=2,
        )
        sock.sendall(header + usbip_proto.encode_iso_packets(iso))
        ret = _usbip_recv_ret_submit(sock, usbip_proto.USBIP_DIR_IN)
        self.assertEqual(ret.seqnum, 3)
        self.assertEqual(ret.status, usbip_proto.STATUS_STALL)
        self.assertEqual(ret.actual_length, 0)
        self.assertEqual(len(ret.iso_packets), 2)
        self.assertTrue(all(p.status == usbip_proto.STATUS_STALL
                            for p in ret.iso_packets))

    def test_usbip_pacing_queue_limits_and_stall_cleanup(self):
        server = UsbipServer(
            DeviceBackend(), host='127.0.0.1', port=0,
            iso_pace_max_per_endpoint=2, iso_pace_max_global=3,
        )
        client = object()
        self.assertTrue(server._enqueue_iso(
            client, (1, 0), 1, 1, b'x' * 200, 0))
        self.assertTrue(server._enqueue_iso(
            client, (1, 0), 1, 2, b'x' * 200, 0))
        self.assertFalse(server._enqueue_iso(
            client, (1, 0), 1, 3, b'x' * 200, 0))
        self.assertTrue(server._enqueue_iso(
            client, (2, 0), 1, 4, b'x' * 200, 0))
        self.assertFalse(server._enqueue_iso(
            client, (2, 0), 1, 5, b'x' * 200, 0))

        byte_limited = UsbipServer(
            DeviceBackend(), host='127.0.0.1', port=0,
            iso_pace_max_per_endpoint=10, iso_pace_max_global=10,
            iso_pace_max_bytes_per_endpoint=500,
        )
        self.assertTrue(byte_limited._enqueue_iso(
            client, (1, 0), 1, 6, b'x' * 300, 0))
        self.assertFalse(byte_limited._enqueue_iso(
            client, (1, 0), 1, 7, b'x' * 300, 0))
        self.assertTrue(byte_limited._enqueue_iso(
            client, (2, 0), 1, 8, b'x' * 300, 0))

        global_bytes = UsbipServer(
            DeviceBackend(), host='127.0.0.1', port=0,
            iso_pace_max_per_endpoint=10, iso_pace_max_global=10,
            iso_pace_max_bytes_global=500,
        )
        self.assertTrue(global_bytes._enqueue_iso(
            client, (1, 0), 1, 9, b'x' * 300, 0))
        self.assertFalse(global_bytes._enqueue_iso(
            client, (2, 0), 1, 10, b'x' * 300, 0))
        for limited in (server, byte_limited, global_bytes):
            limited.stop()
            limited.stop()
            self.assertEqual(limited._pace_entries, {})
            self.assertEqual(limited._pace_heap, [])
            self.assertEqual(limited._pace_by_key, {})
            self.assertEqual(limited._iso_clock, {})
            self.assertEqual(limited._iso_frames, {})

        zero_limits = UsbipServer(
            DeviceBackend(), host='127.0.0.1', port=0,
            iso_pace_max_per_endpoint=0,
        )
        self.assertFalse(zero_limits._enqueue_iso(
            object(), (1, 0), 1, 11, b'reply', 0))
        zero_limits.stop()

        # Loopback server: one blocked paced send fills the endpoint quota;
        # the next ISO URB receives an immediate STALL and cleanup leaves no
        # pacing state behind.
        loop = UsbipServer(
            DeviceBackend(), host='127.0.0.1', port=0, client_timeout=5.0,
            iso_pace_max_per_endpoint=1, iso_pace_max_global=4,
        )
        loop.start()
        self.addCleanup(loop.stop)
        original_send = loop._send
        entered = threading.Event()
        release = threading.Event()

        def hooked_send(client_sock, data):
            if (threading.current_thread().name == 'ds5-usbip-pacer'
                    and not entered.is_set()):
                entered.set()
                release.wait(3.0)
            return original_send(client_sock, data)

        loop._send = hooked_send
        sock = None
        try:
            sock = _usbip_open_import(loop)
            sock.settimeout(5.0)
            sock.sendall(_usbip_iso_out_packet(1, 8))
            self.assertTrue(entered.wait(2.0))
            sock.sendall(_usbip_iso_out_packet(2, 8))
            stall = _usbip_recv_ret_submit(sock, usbip_proto.USBIP_DIR_OUT)
            self.assertEqual(stall.seqnum, 2)
            self.assertEqual(stall.status, usbip_proto.STATUS_STALL)
            self.assertEqual(len(stall.iso_packets), 8)
            self.assertTrue(all(p.status == usbip_proto.STATUS_STALL
                                for p in stall.iso_packets))
            self.assertGreaterEqual(loop.iso_pace_rejected, 1)
            release.set()
            first = _usbip_recv_ret_submit(sock, usbip_proto.USBIP_DIR_OUT)
            self.assertEqual(first.seqnum, 1)
            self.assertEqual(first.status, 0)
            sock.close()
            sock = None
            self.assertTrue(_wait_until(
                lambda: not loop._clients and not loop._client_threads,
                timeout=2.0))
            self.assertTrue(_wait_until(
                lambda: (not loop._pace_entries and not loop._pace_heap
                         and not loop._pace_by_key
                         and not loop._iso_clock and not loop._iso_frames
                         and not loop._pace_senders
                         and not loop._sender_threads),
                timeout=2.0))
        finally:
            release.set()
            loop._send = original_send
            if sock is not None:
                sock.close()


# ---------------------------------------------------------------------------
# 5. Performance benchmarks (DSP benchmark lives with DSP tests above)


class PerformanceBenchmarkTests(unittest.TestCase):
    def test_mic_denoise_1s_budget(self):
        rng = np.random.default_rng(101)
        signal = (0.25 * rng.standard_normal(DSP_RATE)
                  + 0.15 * np.sin(2 * np.pi * 1000.0
                                  * np.arange(DSP_RATE) / DSP_RATE)
                  ).astype(np.float32)
        dn = MicDenoise(strength=0.5, threshold_db=-45.0)
        self.addCleanup(dn.close)
        start = time.perf_counter()
        peak = 0.0
        blocks = 0
        for i in range(0, len(signal) - 480 + 1, 480):
            out = dn.process(signal[i:i + 480])
            self.assertEqual(out.shape, (480,))
            self.assertTrue(np.isfinite(out).all())
            peak = max(peak, float(np.max(np.abs(out))))
            blocks += 1
        elapsed = time.perf_counter() - start
        self.assertEqual(blocks, 100)
        self.assertLessEqual(peak, 1.0)
        _emit_metric('mic_denoise_1s', elapsed_s=elapsed, blocks=blocks,
                     peak=peak)
        self.assertLessEqual(elapsed, _limit(2.0, 1.0))

    def test_haptic_downsampler_1s_budget(self):
        left = _tone(1.0, amp=0.4)
        right = _tone(1.0, freq=660.0, amp=0.3)
        ds = HapticDownsampler()
        payloads = []
        start = time.perf_counter()
        for i in range(0, len(left) - 480 + 1, 480):
            payloads.extend(ds.feed(left[i:i + 480], right[i:i + 480]))
        elapsed = time.perf_counter() - start
        self.assertEqual(len(payloads), 93)
        self.assertTrue(all(len(p) == 64 for p in payloads))
        _emit_metric('btcodec_haptics_1s', elapsed_s=elapsed,
                     payloads=len(payloads))
        self.assertLessEqual(elapsed, _limit(1.5, 0.6))

    def test_speaker_reservoir_opus_1s_budget(self):
        try:
            reservoir = SpeakerReservoir()
        except RuntimeError as exc:
            if 'libopus' in str(exc).lower():
                self.skipTest(str(exc))
            raise
        try:
            left = _tone(1.0, amp=0.4)
            right = _tone(1.0, freq=660.0, amp=0.3)
            packets = []
            start = time.perf_counter()
            for i in range(0, len(left) - 480 + 1, 480):
                packets.extend(reservoir.feed(left[i:i + 480],
                                              right[i:i + 480]))
            elapsed = time.perf_counter() - start
            self.assertEqual(len(packets), 93)
            self.assertTrue(all(len(p) == OPUS_PAYLOAD_BYTES
                                for p in packets))
            _emit_metric('btcodec_opus_1s', elapsed_s=elapsed,
                         packets=len(packets))
            self.assertLessEqual(elapsed, _limit(2.5, 1.2))
        finally:
            reservoir.close()

    def test_on_iso_out_queue_pressure_budget(self):
        opus_packets = [bytes([0x40, i]) + bytes(198) for i in range(2)]
        haptic_packets = [bytes([0x80, i]) + bytes(62) for i in range(2)]

        class FakeReservoir:
            def feed(self, left, right):
                return opus_packets

        class FakeDownsampler:
            def feed(self, left, right):
                return haptic_packets

        backend = _new_bridge_backend(
            self, reservoir=FakeReservoir(), downsampler=FakeDownsampler())
        frames = np.full((48, 4), 500, dtype=np.int16).tobytes()
        calls = 500
        start = time.perf_counter()
        for _ in range(calls):
            backend.on_iso_out(frames)
        elapsed = time.perf_counter() - start
        generated = calls * 2
        snapshot = backend.pipeline.snapshot()
        metrics = backend.pipeline.metrics()
        limit = backend.pipeline.MAX_PENDING_PACKETS
        self.assertEqual(len(snapshot['opus_pending']), limit)
        self.assertEqual(len(snapshot['haptic_pending']), limit)
        self.assertEqual(metrics['opus_drops'], generated - limit)
        self.assertEqual(metrics['haptic_drops'], generated - limit)
        self.assertTrue(math.isfinite(snapshot['spk_peak']))
        self.assertTrue(math.isfinite(snapshot['hap_in_peak']))
        _emit_metric('on_iso_out_queue_pressure', elapsed_s=elapsed,
                     calls=calls, max_pending=limit,
                     drops=metrics['opus_drops'])
        self.assertLessEqual(elapsed, _limit(2.0, 0.8))


# ---------------------------------------------------------------------------
# 6. Concurrency / stop boundaries


class LifecycleConcurrencyTests(unittest.TestCase):
    def test_engine_repeated_start_stop_no_leaks(self):
        cfg, tmpdir = _make_config(self)
        eng = Engine(cfg, manage_bridge=False)
        eng._capture_default_sink_baseline = lambda: None

        def fake_run():
            while eng.running.is_set():
                time.sleep(0.005)

        eng._run = fake_run
        baseline_threads = _ds_thread_count()
        ports = []
        env = {
            'XDG_RUNTIME_DIR': tmpdir,
            'DUALSENSE_EVENT_PORT': '0',
        }
        with mock.patch.dict(os.environ, env, clear=False):
            try:
                for _cycle in range(3):
                    self.assertTrue(eng.start(), eng.status)
                    self.assertTrue(_wait_until(
                        lambda: eng._run_thread is not None
                        and eng._run_thread.is_alive(), timeout=1.0))
                    self.assertTrue(_wait_until(
                        lambda: eng._event_server is not None
                        and eng.status['event_port'] is not None,
                        timeout=1.0))
                    self.assertTrue(eng._run_thread.daemon)
                    port = eng.status['event_port']
                    self.assertIsInstance(port, int)
                    self.assertGreater(port, 0)
                    ports.append(port)
                    server = eng._event_server
                    client = _EventClient(port)
                    try:
                        _hello_event_client(client)
                        self.assertEqual(server.status()['clients'], 1)
                    finally:
                        client.close()
                    t0 = time.monotonic()
                    eng.stop()
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, _limit(2.0, 1.0))
                    self.assertFalse(eng.running.is_set())
                    self.assertIsNone(eng._run_thread)
                    self.assertIsNone(eng._event_server)
                    self.assertIsNone(eng.status['event_port'])
                    self.assertIsNone(eng._lock_fd)
                    self.assertFalse(server.status()['running'])
                    self.assertEqual(server.status()['clients'], 0)
                    self.assertIsNone(server._accept_thread)
                    eng.stop()  # idempotent
                    self.assertTrue(_wait_until(
                        lambda: _ds_thread_count() <= baseline_threads,
                        timeout=2.0))
                    _assert_port_free(port)
                    self.assertFalse(any(
                        name.endswith('.tmp')
                        for name in os.listdir(tmpdir)))
            finally:
                eng.stop()
        self.assertEqual(len(ports), 3)

    def test_engine_stop_idempotent_and_concurrent(self):
        cfg, _tmpdir = _make_config(self)
        eng = Engine(cfg, manage_bridge=False)

        class FakeLink:
            def __init__(self):
                self.stop = threading.Event()
                self.closed = 0
                self.sent = []

            def send_output(self, **fields):
                self.sent.append(fields)
                return True

            def close(self):
                self.closed += 1
                self.stop.set()

        class SlowEventServer:
            def __init__(self):
                self.stop_calls = 0

            def stop(self):
                self.stop_calls += 1
                time.sleep(0.05)

        link = FakeLink()
        server = SlowEventServer()
        eng.link = link
        eng._event_server = server
        eng.status['event_port'] = 4321
        eng.running.set()
        errors = []
        barrier = threading.Barrier(3)

        def call_stop():
            try:
                barrier.wait()
                eng.stop()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=call_stop, daemon=True)
                   for _ in range(3)]
        t0 = time.monotonic()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3.0)
            self.assertFalse(thread.is_alive())
        elapsed = time.monotonic() - t0
        self.assertEqual(errors, [])
        self.assertLess(elapsed, _limit(2.0, 1.0))
        self.assertEqual(server.stop_calls, 1)
        self.assertEqual(link.closed, 1)
        self.assertFalse(eng.running.is_set())
        self.assertIsNone(eng.link)
        self.assertIsNone(eng._event_server)
        self.assertIsNone(eng.status['event_port'])
        for _ in range(3):
            eng.stop()
        self.assertEqual(server.stop_calls, 1)
        self.assertEqual(link.closed, 1)

    def test_event_server_restart_client_cleanup_and_slow_stop(self):
        inbox = EventInbox()
        server = EventServer(inbox, port=0)
        baseline_threads = _ds_thread_count()
        self.assertTrue(server.start(), server.status())
        self.addCleanup(server.stop)
        port = server.port
        client = _EventClient(port)
        idle_client = _EventClient(port)  # connected but never handshakes
        try:
            _hello_event_client(client)
            self.assertTrue(_wait_until(
                lambda: server.status()['clients'] == 2, timeout=2.0))
            t0 = time.monotonic()
            server.stop()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, _limit(2.0, 1.0))
            self.assertFalse(server.status()['running'])
            self.assertEqual(server.status()['clients'], 0)
            self.assertIsNone(server._accept_thread)
            self.assertEqual(server._clients, {})
            client.close()
            idle_client.close()
            self.assertTrue(_wait_until(
                lambda: _ds_thread_count() <= baseline_threads,
                timeout=2.0))
            _assert_port_free(port)
            server.stop()  # idempotent
        finally:
            client.close()
            idle_client.close()

        for _ in range(2):
            self.assertTrue(server.start(), server.status())
            restart_port = server.port
            self.assertGreater(restart_port, 0)
            self.assertTrue(_wait_until(
                lambda: server._clients == {}, timeout=1.0))
            t0 = time.monotonic()
            server.stop()
            self.assertLess(time.monotonic() - t0, _limit(2.0, 1.0))
            _assert_port_free(restart_port)
        # A separate server can bind the previously used fixed port.
        fixed = EventServer(EventInbox(), port=port)
        try:
            self.assertTrue(fixed.start(), fixed.status())
            self.assertEqual(fixed.port, port)
        finally:
            fixed.stop()
        self.assertTrue(_wait_until(
            lambda: _ds_thread_count() <= baseline_threads, timeout=2.0))

    def test_event_server_max_clients_boundary(self):
        inbox = EventInbox()
        server = EventServer(inbox, port=0, max_clients=2,
                             hello_timeout=5.0, heartbeat_timeout=5.0)
        self.assertTrue(server.start(), server.status())
        self.addCleanup(server.stop)
        raw = []
        third = None
        try:
            for _ in range(2):
                sock = socket.create_connection(('127.0.0.1', server.port),
                                                timeout=2.0)
                sock.settimeout(2.0)
                raw.append(sock)
            self.assertTrue(_wait_until(
                lambda: len(server._clients) == 2, timeout=2.0))
            self.assertEqual(len(server._clients), 2)
            extra = socket.create_connection(('127.0.0.1', server.port),
                                             timeout=2.0)
            extra.settimeout(2.0)
            try:
                data = _closed_read(extra)
            finally:
                extra.close()
            self.assertTrue(
                data, 'over-capacity client must receive a rate_limited error')
            reply = json.loads(data.split(b'\n', 1)[0].decode('utf-8'))
            self.assertEqual(reply.get('type'), 'error')
            self.assertEqual(reply.get('code'), 'rate_limited')
            self.assertEqual(len(server._clients), 2)
            raw.pop().close()
            self.assertTrue(_wait_until(
                lambda: len(server._clients) == 1, timeout=2.0))
            third = _EventClient(server.port)
            welcome = _hello_event_client(third, 'third-client')
            self.assertIsInstance(welcome.get('sid'), int)
            self.assertEqual(len(server._clients), 2)
        finally:
            for sock in raw:
                try:
                    sock.close()
                except OSError:
                    pass
            if third is not None:
                third.close()

    def test_bridge_backend_repeated_start_stop_no_thread_leaks(self):
        baseline_threads = threading.active_count()
        for cycle in range(3):
            with self.subTest(cycle=cycle):
                bt = _FakeBt()
                backend = _new_bridge_backend(self, bt)
                backend.start()
                self.assertTrue(_wait_until(
                    lambda: len(backend.threads) >= 3, timeout=1.0))
                threads = list(backend.threads)
                self.assertEqual(len(threads), 3)
                self.assertTrue(all(thread.daemon for thread in threads))
                backend.stop_all()
                self.assertTrue(_wait_until(
                    lambda: all(not thread.is_alive()
                                for thread in threads), timeout=2.0))
                self.assertEqual(backend.threads, [])
                backend.stop_all()
                self.assertTrue(backend._resources_closed)
                self.assertTrue(_wait_until(
                    lambda: threading.active_count() <= baseline_threads,
                    timeout=2.0))

    def test_bridge_backend_stop_prompt_with_blocked_read(self):
        bt = _BlockingReadBt()
        self.addCleanup(bt.release.set)
        backend = _new_bridge_backend(self, bt)
        backend.THREAD_JOIN_TIMEOUT = 0.05
        backend.start()
        self.assertTrue(bt.entered.wait(1.0))
        with backend.lock:
            for _ in range(backend.ISO_OUT_QUEUE_MAX):
                backend.iso_out_queue.append(b'x' * 16)
            for _ in range(backend.HID_IN_QUEUE_MAX):
                backend.hid_in_queue.append(b'y' * 64)
        for _ in range(BtStreamPipeline.MAX_PENDING_PACKETS):
            backend.pipeline.enqueue_opus(b'o' * 200)
            backend.pipeline.enqueue_haptic(b'h' * 64)
        t0 = time.monotonic()
        try:
            backend.stop_all()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, _limit(1.5, 0.6))
            self.assertTrue(backend.stop.is_set())
            self.assertTrue(any(thread.is_alive()
                                for thread in backend.threads))
            self.assertFalse(backend._resources_closed)
            self.assertFalse(backend.iso_out_queue)
            state = backend.pipeline.snapshot()
            self.assertFalse(state['opus_pending'])
            self.assertFalse(state['haptic_pending'])
            self.assertFalse(backend.hid_in_queue)
        finally:
            bt.release.set()
        self.assertTrue(_wait_until(
            lambda: all(not thread.is_alive()
                        for thread in backend.threads)
            and backend._resources_closed and backend._reaper is None,
            timeout=2.0))
        backend.stop_all()
        self.assertTrue(backend._resources_closed)

    def test_usbip_server_restart_releases_port_and_threads(self):
        server = UsbipServer(DeviceBackend(), host='127.0.0.1', port=0)
        baseline_threads = _ds_thread_count()
        self.addCleanup(server.stop)
        self.assertIs(server.start(), server)
        first_port = server.port
        self.assertGreater(first_port, 0)
        accept_thread = server._accept_thread
        pacer_thread = server._pacer
        self.assertIsNotNone(accept_thread)
        self.assertIsNotNone(pacer_thread)
        self.assertTrue(accept_thread.daemon)
        self.assertTrue(pacer_thread.daemon)
        server.stop()
        self.assertTrue(_wait_until(
            lambda: not accept_thread.is_alive() and not pacer_thread.is_alive(),
            timeout=2.0))
        self.assertIsNone(server._accept_thread)
        self.assertIsNone(server._pacer)
        self.assertFalse(server._clients)
        self.assertFalse(server._client_threads)
        self.assertTrue(
            server._pace_entries == {} and server._pace_heap == []
            and server._pace_by_key == {} and server._iso_clock == {}
            and server._iso_frames == {})
        _assert_port_free(first_port)
        self.assertTrue(_wait_until(
            lambda: _ds_thread_count() <= baseline_threads, timeout=2.0))

        self.assertIs(server.start(), server)
        self.assertEqual(server.port, first_port)
        server.stop()
        server.stop()  # idempotent
        _assert_port_free(first_port)
        # A fresh server can bind the same port after stop.
        fresh = UsbipServer(DeviceBackend(), host='127.0.0.1',
                            port=first_port)
        try:
            self.assertIs(fresh.start(), fresh)
            self.assertEqual(fresh.port, first_port)
        finally:
            fresh.stop()

    def test_usbip_server_stop_prompt_with_blocked_iso_callback(self):
        class BlockingIsoBackend(DeviceBackend):
            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()
                self.frames = []

            def submit_iso_out(self, frames):
                self.entered.set()
                self.release.wait(3.0)
                self.frames.append(bytes(frames))

        backend = BlockingIsoBackend()
        self.addCleanup(backend.release.set)
        server = UsbipServer(backend, host='127.0.0.1', port=0,
                             client_timeout=5.0)
        server.start()
        self.addCleanup(server.stop)
        sock = None
        old_threads = []
        try:
            sock = _usbip_open_import(server)
            sock.settimeout(5.0)
            sock.sendall(_usbip_iso_out_packet(1, 8))
            self.assertTrue(backend.entered.wait(2.0))
            with server._clients_lock:
                old_threads = list(server._client_threads)
            self.assertTrue(old_threads)
            t0 = time.monotonic()
            server.stop()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, _limit(2.5, 1.8))
            self.assertEqual(server._lifecycle_state, 'stopped')
            self.assertFalse(server._clients)
            self.assertTrue(any(thread.is_alive() for thread in old_threads))
            backend.release.set()
            for thread in old_threads:
                thread.join(timeout=2.0)
                self.assertFalse(thread.is_alive())
            self.assertTrue(_wait_until(
                lambda: not server._client_threads, timeout=2.0))
            self.assertEqual(server._pace_entries, {})
            self.assertEqual(server._pace_heap, [])
        finally:
            backend.release.set()
            if sock is not None:
                sock.close()
            server.stop()

    def test_usbip_server_max_clients_boundary(self):
        server = UsbipServer(DeviceBackend(), host='127.0.0.1', port=0,
                             max_clients=1, client_timeout=5.0)
        server.start()
        self.addCleanup(server.stop)
        first = None
        second = None
        third = None
        try:
            first = socket.create_connection(('127.0.0.1', server.port),
                                             timeout=2.0)
            first.settimeout(2.0)
            self.assertTrue(_wait_until(
                lambda: len(server._clients) == 1, timeout=2.0))
            second = socket.create_connection(('127.0.0.1', server.port),
                                              timeout=2.0)
            second.settimeout(2.0)
            self.assertEqual(_closed_read(second), b'')
            self.assertEqual(len(server._clients), 1)
            first.close()
            first = None
            self.assertTrue(_wait_until(
                lambda: not server._clients and not server._client_threads,
                timeout=2.0))
            third = socket.create_connection(('127.0.0.1', server.port),
                                             timeout=2.0)
            third.settimeout(2.0)
            third.sendall(usbip_proto.encode_op_req_devlist())
            header = _recv_exact(third, 8)
            version, code, status = usbip_proto.decode_op_header(header)
            self.assertEqual(version, usbip_proto.USBIP_VERSION)
            self.assertEqual(code, usbip_proto.OP_REP_DEVLIST)
            self.assertEqual(status, 0)
        finally:
            for sock in (first, second, third):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass


if __name__ == '__main__':
    unittest.main(verbosity=2)
