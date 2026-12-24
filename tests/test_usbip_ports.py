"""Characterization tests for USB/IP backend ports, UAC state and boundaries."""

from __future__ import annotations

import ast
import logging
import math
import socket
import struct
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5.bridge import BridgeBackend  # noqa: E402
from ds5.usbip import ports as ports_module  # noqa: E402
from ds5.usbip import protocol as proto  # noqa: E402
from ds5.usbip import server as server_module  # noqa: E402
from ds5.usbip import uac as uac_module  # noqa: E402
from ds5.usbip.ports import (  # noqa: E402
    BackendHookError,
    DeviceBackend,
    HidPort,
    IsoPort,
    UacPort,
    _DuckBackendAdapter,
)
from ds5.usbip.server import UsbipServer  # noqa: E402
from ds5.usbip.uac import UacControlState  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers


def recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise AssertionError(f"socket closed after {len(data)}/{size} bytes")
        data += chunk
    return bytes(data)


def wait_until(predicate, timeout: float = 2.0, interval: float = 0.01) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _setup(bm: int, req: int, value: int, index: int, length: int) -> bytes:
    return struct.pack("<BBHHH", bm, req, value, index, length)


def _recv_ret_submit(sock: socket.socket, request_direction: int) -> proto.RetSubmit:
    header = recv_exact(sock, proto.HEADER_SIZE)
    fields = struct.unpack(">IIIIIiiiiiII", header)
    if fields[0] != proto.RET_SUBMIT:
        raise AssertionError(f"expected RET_SUBMIT, got {fields[0]}")
    status = fields[5]
    actual_length = fields[6]
    packets = fields[8]
    payload_length = 0
    if request_direction == proto.USBIP_DIR_IN and status == 0:
        payload_length = max(0, actual_length)
    iso_count = 0 if proto.is_non_iso(packets) else packets
    payload = recv_exact(sock, payload_length) if payload_length else b""
    iso_raw = (
        recv_exact(sock, iso_count * proto.ISO_DESCRIPTOR_SIZE)
        if iso_count
        else b""
    )
    return proto.decode_ret_submit(
        header + payload + iso_raw, payload_length=payload_length
    )


class PortServerBase(unittest.TestCase):
    def start_server(self, backend=None, **kwargs):
        backend = backend if backend is not None else DeviceBackend()
        server = UsbipServer(backend, host="127.0.0.1", port=0, **kwargs)
        server.start()
        self.addCleanup(server.stop)
        return server

    def open_import(self, server, busid="1-1"):
        sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(proto.encode_op_req_import(busid))
        header = recv_exact(sock, 8)
        version, code, status = proto.decode_op_header(header)
        self.assertEqual(version, proto.USBIP_VERSION)
        self.assertEqual(code, proto.OP_REP_IMPORT)
        self.assertEqual(status, 0)
        body = recv_exact(sock, 312)
        status2, device = proto.decode_op_rep_import(header + body)
        self.assertEqual(status2, 0)
        self.assertIsNotNone(device)
        return sock

    def submit(
        self,
        sock,
        seqnum,
        direction,
        ep,
        setup=b"\x00" * 8,
        out_data=b"",
        transfer_length=None,
        iso_packets=None,
        start_frame=0,
    ):
        if transfer_length is None:
            transfer_length = len(out_data) if direction == proto.USBIP_DIR_OUT else 0
        number_of_packets = (
            len(iso_packets) if iso_packets is not None else proto.NON_ISO_PACKETS
        )
        packet = proto.encode_cmd_submit(
            seqnum,
            direction,
            ep,
            setup,
            out_data,
            iso_packets,
            transfer_buffer_length=transfer_length,
            start_frame=start_frame,
            number_of_packets=number_of_packets,
        )
        sock.sendall(packet)
        return _recv_ret_submit(sock, direction)

    def control_in(self, sock, seqnum, bm, req, value, index, length):
        return self.submit(
            sock,
            seqnum,
            proto.USBIP_DIR_IN,
            0,
            _setup(bm, req, value, index, length),
            transfer_length=length,
        )

    def control_out(
        self, sock, seqnum, bm, req, value, index, data=b"", w_length=None
    ):
        length = len(data) if w_length is None else w_length
        return self.submit(
            sock,
            seqnum,
            proto.USBIP_DIR_OUT,
            0,
            _setup(bm, req, value, index, length),
            out_data=data,
            transfer_length=len(data),
        )

    def uac_set(
        self,
        sock,
        seqnum,
        unit,
        selector,
        channel,
        raw,
        w_length=None,
    ):
        return self.control_out(
            sock,
            seqnum,
            0x21,
            0x01,
            (selector << 8) | channel,
            (unit << 8) | 0,
            raw,
            w_length=w_length,
        )

    def uac_get(self, sock, seqnum, unit, selector, channel, w_length):
        return self.control_in(
            sock,
            seqnum,
            0xA1,
            0x81,
            (selector << 8) | channel,
            (unit << 8) | 0,
            w_length,
        )

    def hid_out(self, sock, seqnum, report=b"\x02" + bytes(63)):
        return self.submit(
            sock,
            seqnum,
            proto.USBIP_DIR_OUT,
            0x03,
            out_data=report,
            transfer_length=len(report),
        )

    def hid_in(self, sock, seqnum, length=64):
        return self.submit(
            sock,
            seqnum,
            proto.USBIP_DIR_IN,
            0x04,
            transfer_length=length,
        )

    def feature_get(self, sock, seqnum, report_id, length=64):
        return self.control_in(
            sock,
            seqnum,
            0xA1,
            0x01,
            (0x03 << 8) | report_id,
            3,
            length,
        )

    def feature_set(self, sock, seqnum, report_id, data):
        return self.control_out(
            sock,
            seqnum,
            0x21,
            0x09,
            (0x03 << 8) | report_id,
            3,
            data,
        )

    def set_interface(self, sock, seqnum, interface, alternate):
        return self.control_out(
            sock,
            seqnum,
            0x01,
            0x0B,
            alternate,
            interface,
        )


class HookBackend(DeviceBackend):
    """Configurable backend used by the hook failure matrix tests."""

    def __init__(self):
        super().__init__()
        self.fail: set[str] = set()
        self.calls: list[tuple] = []
        self.hid_in_value = None
        self.feature_get: dict[int, bytes] = {}
        self.feature_set_ok = True
        self.audio_get_value = None
        self.audio_ret_value = None
        self.chunks = None
        self.fill_in_value = None

    def _check(self, name):
        self.calls.append((name,))
        if name in self.fail:
            raise RuntimeError(f"{name} boom")

    def on_hid_out(self, report):
        self.calls.append(("on_hid_out", bytes(report)))
        if "on_hid_out" in self.fail:
            raise RuntimeError("on_hid_out boom")

    def take_hid_in(self, maxlen):
        self.calls.append(("take_hid_in", maxlen))
        if "take_hid_in" in self.fail:
            raise RuntimeError("take_hid_in boom")
        return self.hid_in_value

    def get_feature_report(self, report_id, length):
        self.calls.append(("get_feature_report", report_id, length))
        if "get_feature_report" in self.fail:
            raise RuntimeError("get_feature_report boom")
        value = self.feature_get.get(report_id)
        if value is None or not isinstance(value, (bytes, bytearray)):
            return value
        return value[:length]

    def set_feature_report(self, report_id, data):
        self.calls.append(("set_feature_report", report_id, bytes(data)))
        if "set_feature_report" in self.fail:
            raise RuntimeError("set_feature_report boom")
        return self.feature_set_ok

    def on_alt_setting(self, interface, alternate):
        self.calls.append(("on_alt_setting", interface, alternate))
        if "on_alt_setting" in self.fail:
            raise RuntimeError("on_alt_setting boom")

    def on_audio_control(self, unit, selector, channel, value):
        self.calls.append(("on_audio_control", unit, selector, channel, value))
        if "on_audio_control" in self.fail:
            raise RuntimeError("on_audio_control boom")
        return self.audio_ret_value

    def get_audio_control(self, unit, selector, channel):
        self.calls.append(("get_audio_control", unit, selector, channel))
        if "get_audio_control" in self.fail:
            raise RuntimeError("get_audio_control boom")
        return self.audio_get_value

    def on_iso_out(self, frames):
        self.calls.append(("on_iso_out", len(frames)))
        if "on_iso_out" in self.fail:
            raise RuntimeError("on_iso_out boom")

    def submit_iso_out(self, frames):
        self.calls.append(("submit_iso_out", len(frames)))
        if "submit_iso_out" in self.fail:
            raise RuntimeError("submit_iso_out boom")
        return super().submit_iso_out(frames)

    def fill_iso_in(self, max_bytes):
        self.calls.append(("fill_iso_in", max_bytes))
        if "fill_iso_in" in self.fail:
            raise RuntimeError("fill_iso_in boom")
        return self.fill_in_value

    def fill_iso_in_packets(self, sizes):
        self.calls.append(("fill_iso_in_packets", tuple(sizes)))
        if "fill_iso_in_packets" in self.fail:
            raise RuntimeError("fill_iso_in_packets boom")
        return self.chunks


# ---------------------------------------------------------------------------
# Ports, defaults and pure UAC helpers


class PortDefaultTests(unittest.TestCase):
    def test_new_modules_import_only_stdlib(self):
        uac_path = Path(uac_module.__file__)
        ports_path = Path(ports_module.__file__)
        for path in (uac_path, ports_path):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(top, sys.stdlib_module_names, f"{path}: {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        self.assertIn(node.module, (None, "uac"), f"{path}")
                    else:
                        top = (node.module or "").split(".", 1)[0]
                        self.assertIn(top, sys.stdlib_module_names, f"{path}: {node.module}")

    def test_device_backend_mro_and_all_eleven_hooks_defaults(self):
        backend = DeviceBackend()
        self.assertTrue(issubclass(DeviceBackend, HidPort))
        self.assertTrue(issubclass(DeviceBackend, UacPort))
        self.assertTrue(issubclass(DeviceBackend, IsoPort))
        self.assertEqual(
            DeviceBackend.__mro__[:4],
            (DeviceBackend, HidPort, UacPort, IsoPort),
        )
        self.assertIs(server_module.DeviceBackend, DeviceBackend)
        self.assertIs(ports_module.DeviceBackend, DeviceBackend)
        hooks = (
            "on_hid_out",
            "take_hid_in",
            "get_feature_report",
            "set_feature_report",
            "on_alt_setting",
            "on_audio_control",
            "get_audio_control",
            "on_iso_out",
            "submit_iso_out",
            "fill_iso_in",
            "fill_iso_in_packets",
        )
        for name in hooks:
            self.assertTrue(callable(getattr(backend, name)), name)

        self.assertIsNone(backend.on_hid_out(b"report"))
        self.assertIsNone(backend.take_hid_in(64))
        self.assertIsNone(backend.get_feature_report(0x05, 41))
        self.assertIs(backend.set_feature_report(0x05, b"x"), False)
        self.assertIsNone(backend.on_alt_setting(2, 1))
        self.assertIsNone(backend.on_audio_control(2, 1, 0, 1))
        self.assertIsNone(backend.get_audio_control(2, 1, 0))
        self.assertIsNone(backend.on_iso_out(b"frames"))
        self.assertEqual(backend.fill_iso_in(7), bytes(7))
        self.assertEqual(backend.fill_iso_in(-5), b"")
        self.assertEqual(backend.fill_iso_in(0), b"")
        self.assertIsNone(backend.fill_iso_in_packets([4, 8]))

        seen = []
        backend.on_iso_out = lambda frames: seen.append(bytes(frames))
        self.assertIsNone(backend.submit_iso_out(b"abc"))
        self.assertEqual(seen, [b"abc"])

    def test_base_audio_hooks_do_not_touch_state_or_call_each_other(self):
        backend = DeviceBackend()
        self.assertEqual(backend.uac_state.snapshot(), {})
        self.assertIsNone(backend.on_audio_control(2, 1, 0, 1))
        self.assertIsNone(backend.get_audio_control(2, 2, 0))
        self.assertEqual(backend.uac_state.snapshot(), {})
        self.assertIsNone(backend.uac_set_cur(2, 2, 0, -2560))
        self.assertEqual(backend.uac_state.snapshot(), {(2, 2, 0): -2560})
        self.assertEqual(backend.uac_get_cur(2, 2, 0), -2560)

    def test_uac_constants_reexported_with_isolated_mutable_ranges(self):
        from ds5 import bridge as bridge_module

        self.assertEqual(uac_module.UAC_MUTE, 0x01)
        self.assertEqual(uac_module.UAC_VOLUME, 0x02)
        self.assertEqual(uac_module.UAC_AUDIO_UNITS, (2, 5))
        self.assertEqual(uac_module.UAC_SAMPLING_FREQ, 48000)
        self.assertEqual(
            uac_module.UAC_VOLUME_RANGES,
            {2: (-25600, 0, 256), 5: (0, 12288, 122)},
        )
        for module in (server_module, bridge_module):
            self.assertEqual(module.UAC_MUTE, uac_module.UAC_MUTE)
            self.assertEqual(module.UAC_VOLUME, uac_module.UAC_VOLUME)
            self.assertEqual(module.UAC_PLAYBACK_UNIT, 2)
            self.assertEqual(module.UAC_MIC_UNIT, 5)
            self.assertEqual(module.UAC_AUDIO_UNITS, uac_module.UAC_AUDIO_UNITS)
            self.assertEqual(module.UAC_SAMPLING_FREQ, 48000)
            self.assertEqual(module.UAC_VOLUME_RANGES, uac_module.UAC_VOLUME_RANGES)
            self.assertIsNot(module.UAC_VOLUME_RANGES, uac_module.UAC_VOLUME_RANGES)
        original = dict(uac_module.UAC_VOLUME_RANGES)
        try:
            server_module.UAC_VOLUME_RANGES[2] = (999, 999, 999)
            bridge_module.UAC_VOLUME_RANGES[5] = (1, 2, 3)
            self.assertEqual(uac_module.UAC_VOLUME_RANGES, original)
        finally:
            server_module.UAC_VOLUME_RANGES.clear()
            server_module.UAC_VOLUME_RANGES.update(original)
            bridge_module.UAC_VOLUME_RANGES.clear()
            bridge_module.UAC_VOLUME_RANGES.update(original)

    def test_trivial_subclass_without_super_gets_lazy_default_ports(self):
        class Bare(DeviceBackend):
            def __init__(self):
                pass

        backend = Bare()
        self.assertIsInstance(backend.uac_state, UacControlState)
        self.assertIs(backend._uac_state, backend.uac_state)
        self.assertIsNone(backend.take_hid_in(4))
        self.assertEqual(backend.fill_iso_in(3), bytes(3))
        backend.on_hid_out = lambda report: None
        self.assertIsNone(backend.submit_iso_out(b"x"))


class UacStateTests(unittest.TestCase):
    def test_state_api_snapshot_copy_and_no_validation(self):
        state = UacControlState()
        self.assertEqual(state.snapshot(), {})
        self.assertEqual(state.get((2, 1, 0)), 0)
        self.assertEqual(state.get((2, 1, 0), 9), 9)
        self.assertEqual(state.get(2, 1, 0, 9), 9)
        self.assertIsNone(state.get_optional((2, 1, 0)))
        state.set((2, 1, 0), 1)
        state.set(5, 2, 0, -2560)
        self.assertEqual(state.get((2, 1, 0)), 1)
        self.assertEqual(state.get_optional((2, 1, 0)), 1)
        self.assertEqual(state.get_optional(5, 2, 0), -2560)
        # No range validation is performed by the state itself.
        state.set((2, 2, 0), 999999)
        self.assertEqual(state.get((2, 2, 0)), 999999)
        snap = state.snapshot()
        self.assertEqual(snap, {(2, 1, 0): 1, (5, 2, 0): -2560, (2, 2, 0): 999999})
        snap[(2, 1, 0)] = 42
        snap[(9, 9, 9)] = 1
        self.assertEqual(state.get((2, 1, 0)), 1)
        self.assertIsNone(state.get_optional((9, 9, 9)))
        self.assertFalse(hasattr(state, "version"))
        self.assertFalse(hasattr(state, "listeners"))

    def test_lazy_state_single_instance_multithreaded_and_isolated(self):
        class Bare(DeviceBackend):
            def __init__(self):
                pass

        created = []
        original_cls = ports_module.UacControlState

        class SlowState(original_cls):
            def __init__(self):
                time.sleep(0.01)
                super().__init__()
                created.append(self)

        backend = Bare()
        barrier = threading.Barrier(8)
        results = []
        errors = []

        def worker():
            try:
                barrier.wait(timeout=2.0)
                results.append(backend.uac_state)
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        with mock.patch.object(ports_module, "UacControlState", SlowState):
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(created), 1)
        self.assertEqual(len(results), 8)
        self.assertTrue(all(result is results[0] for result in results))
        self.assertIs(backend.uac_state, results[0])
        self.assertIs(backend._uac_state, results[0])

        second = Bare()
        self.assertIsInstance(second.uac_state, UacControlState)
        self.assertIsNot(second.uac_state, backend.uac_state)
        backend.uac_state.set((2, 1, 0), 1)
        self.assertIsNone(second.uac_state.get_optional((2, 1, 0)))
        self.assertEqual(second.uac_state.snapshot(), {})

    def test_device_backend_init_eager_and_bridgeback_super_init(self):
        backend = DeviceBackend()
        self.assertIn("_uac_state", backend.__dict__)
        self.assertIsInstance(backend.__dict__["_uac_state"], UacControlState)

        bt = types.SimpleNamespace(uniq="")
        bridge_backend = BridgeBackend(bt)
        self.addCleanup(bridge_backend.close)
        self.assertIn("_uac_state", bridge_backend.__dict__)
        self.assertIsInstance(bridge_backend.uac_state, UacControlState)
        self.assertFalse(hasattr(bridge_backend, "audio_values"))
        self.assertFalse(hasattr(bridge_backend, "audio_lock"))
        self.assertFalse(hasattr(bridge_backend, "_audio_value"))

    def test_state_lock_single_acquisition_for_gain(self):
        class CountingLock:
            def __init__(self):
                self.enters = 0
                self._lock = threading.Lock()

            def __enter__(self):
                self.enters += 1
                return self._lock.__enter__()

            def __exit__(self, *args):
                return self._lock.__exit__(*args)

        state = UacControlState()
        state.set((2, 1, 0), 0)
        state.set((2, 2, 0), -2560)
        state.set((5, 1, 0), 0)
        state.set((5, 2, 0), 6 * 256)
        counting = CountingLock()
        state._lock = counting
        self.assertAlmostEqual(state.speaker_gain(), 10 ** (-10.0 / 20.0), places=6)
        self.assertEqual(counting.enters, 1)
        self.assertAlmostEqual(state.mic_gain(), 10 ** (6.0 / 20.0), places=6)
        self.assertEqual(counting.enters, 2)

        bt = types.SimpleNamespace(uniq="")
        backend = BridgeBackend(bt)
        self.addCleanup(backend.close)
        backend.on_audio_control(2, 1, 0, 0)
        backend.on_audio_control(2, 2, 0, -2560)
        backend.on_audio_control(5, 1, 0, 0)
        backend.on_audio_control(5, 2, 0, 6 * 256)
        bridge_lock = CountingLock()
        backend.uac_state._lock = bridge_lock
        self.assertAlmostEqual(backend._speaker_gain(), 10 ** (-10.0 / 20.0), places=6)
        self.assertEqual(bridge_lock.enters, 1)
        self.assertAlmostEqual(backend._mic_gain(), 10 ** (6.0 / 20.0), places=6)
        self.assertEqual(bridge_lock.enters, 2)

    def test_pure_gain_math_boundaries_and_channel_zero_only(self):
        self.assertEqual(uac_module.speaker_gain(0, 0), 1.0)
        self.assertEqual(uac_module.speaker_gain(1, 0), 0.0)
        self.assertEqual(uac_module.speaker_gain(7, -2560), 0.0)
        self.assertEqual(uac_module.speaker_gain(0, 2560), 1.0)
        self.assertEqual(uac_module.speaker_gain(0, -25600), 10 ** (-100.0 / 20.0))
        self.assertEqual(uac_module.speaker_gain(0, -100000), 10 ** (-100.0 / 20.0))
        self.assertAlmostEqual(
            uac_module.speaker_gain(0, -2560), 10 ** (-10.0 / 20.0), places=9
        )
        self.assertEqual(uac_module.mic_gain(0, 0), 1.0)
        self.assertEqual(uac_module.mic_gain(1, 0), 0.0)
        self.assertEqual(uac_module.mic_gain(0, -2560), 1.0)
        self.assertAlmostEqual(
            uac_module.mic_gain(0, 6 * 256), 10 ** (6.0 / 20.0), places=9
        )
        self.assertAlmostEqual(
            uac_module.mic_gain(0, 48 * 256), 10 ** (48.0 / 20.0), places=9
        )
        self.assertEqual(uac_module.mic_gain(0, 100 * 256), 10 ** (48.0 / 20.0))

        state = UacControlState()
        self.assertEqual(state.speaker_gain(), 1.0)
        self.assertEqual(state.mic_gain(), 1.0)
        state.set((2, 1, 1), 1)  # channel-specific entry must not mute channel 0
        state.set((5, 2, 1), 999999)
        self.assertEqual(state.speaker_gain(), 1.0)
        self.assertEqual(state.mic_gain(), 1.0)
        state.set((2, 1, 0), 1)
        state.set((2, 2, 0), -2560)
        self.assertEqual(state.speaker_gain(), 0.0)
        state.set((2, 1, 0), 0)
        self.assertAlmostEqual(state.speaker_gain(), 10 ** (-10.0 / 20.0), places=9)
        self.assertEqual(state.mic_gain(), 1.0)
        state.set((5, 2, 0), 48 * 256)
        self.assertAlmostEqual(state.mic_gain(), 10 ** (48.0 / 20.0), places=9)

    def test_bridge_gain_private_primary_public_delegation_and_audio_hooks(self):
        bt = types.SimpleNamespace(uniq="")
        backend = BridgeBackend(bt)
        self.addCleanup(backend.close)
        self.assertEqual(backend._speaker_gain(), 1.0)
        self.assertEqual(backend._mic_gain(), 1.0)
        self.assertEqual(backend.speaker_gain(), 1.0)
        self.assertEqual(backend.mic_gain(), 1.0)
        self.assertEqual(backend.gain(), 1.0)
        self.assertEqual(backend.gain(5), 1.0)
        self.assertIsNone(backend.get_audio_control(2, 2, 0))

        self.assertIsNone(backend.on_audio_control(2, 1, 0, 1))
        self.assertEqual(backend.get_audio_control(2, 1, 0), 1)
        self.assertEqual(backend._speaker_gain(), 0.0)
        self.assertEqual(backend.speaker_gain(), 0.0)
        self.assertEqual(backend.gain(), 0.0)
        self.assertIsNone(backend.on_audio_control(2, 1, 0, 0))
        backend.uac_set_cur(2, 2, 0, -2560)
        self.assertEqual(backend.get_audio_control(2, 2, 0), -2560)
        self.assertAlmostEqual(backend._speaker_gain(), 10 ** (-10.0 / 20.0), places=6)
        backend.on_audio_control(5, 1, 0, 1)
        self.assertEqual(backend._mic_gain(), 0.0)
        self.assertEqual(backend.mic_gain(), 0.0)
        self.assertEqual(backend.gain(5), 0.0)
        backend.on_audio_control(5, 1, 0, 0)
        backend.on_audio_control(5, 2, 0, 6 * 256)
        self.assertAlmostEqual(backend._mic_gain(), 10 ** (6.0 / 20.0), places=6)
        self.assertAlmostEqual(backend.mic_gain(), 10 ** (6.0 / 20.0), places=6)
        self.assertAlmostEqual(backend.gain(5), 10 ** (6.0 / 20.0), places=6)

        # Public methods reverse-delegate to the patchable private names.
        backend._speaker_gain = lambda: 0.25
        backend._mic_gain = lambda: 0.5
        self.assertEqual(backend.speaker_gain(), 0.25)
        self.assertEqual(backend.mic_gain(), 0.5)
        self.assertEqual(backend.gain(), 0.25)
        self.assertEqual(backend.gain(5), 0.5)

    def test_coerce_decode_encode_exact_boundaries(self):
        self.assertEqual(uac_module.decode_audio_value(1, b"\x00"), 0)
        self.assertEqual(uac_module.decode_audio_value(1, b"\x01"), 1)
        self.assertEqual(uac_module.decode_audio_value(1, b"\x7f"), 1)
        with self.assertRaises(ValueError):
            uac_module.decode_audio_value(1, b"")
        self.assertEqual(uac_module.decode_audio_value(2, b"\x00\xf6"), -2560)
        with self.assertRaises(ValueError):
            uac_module.decode_audio_value(2, b"\x00")
        with self.assertRaises(ValueError):
            uac_module.decode_audio_value(9, b"\x00\x00")
        self.assertEqual(uac_module.encode_audio_value(1, 0), b"\x00")
        self.assertEqual(uac_module.encode_audio_value(1, 2), b"\x01")
        self.assertEqual(uac_module.encode_audio_value(2, -2560), b"\x00\xf6")
        with self.assertRaises(OverflowError):
            uac_module.encode_audio_value(2, 40000)
        with self.assertRaises(ValueError):
            uac_module.encode_audio_value(9, 0)
        self.assertEqual(uac_module.coerce_audio_value(1, b"\x01"), 1)
        self.assertEqual(uac_module.coerce_audio_value(1, bytearray(b"\x00")), 0)
        self.assertEqual(uac_module.coerce_audio_value(1, True), 1)
        self.assertEqual(uac_module.coerce_audio_value(2, "-2560"), -2560)
        with self.assertRaises(ValueError):
            uac_module.coerce_audio_value(2, "invalid")
        with self.assertRaises(TypeError):
            uac_module.coerce_audio_value(2, object())
        with self.assertRaises(OverflowError):
            uac_module.coerce_audio_value(2, float("inf"))
        self.assertIs(uac_module._decode_audio_value, uac_module.decode_audio_value)
        self.assertIs(uac_module._encode_audio_value, uac_module.encode_audio_value)
        self.assertIs(uac_module._coerce_audio_value, uac_module.coerce_audio_value)


# ---------------------------------------------------------------------------
# UAC orchestration (direct)


class UacOrchestrationTests(unittest.TestCase):
    def test_uac_set_cur_calls_hook_commits_value_and_never_gets(self):
        class HookBackend(DeviceBackend):
            def __init__(self):
                super().__init__()
                self.events = []

            def on_audio_control(self, unit, selector, channel, value):
                self.events.append(("on", unit, selector, channel, value))
                self.uac_state.set((unit, selector, channel), 999)
                return 123

            def get_audio_control(self, unit, selector, channel):
                self.events.append(("get", unit, selector, channel))
                return 5

        backend = HookBackend()
        backend.uac_state.set((2, 2, 0), 1234)
        self.assertIsNone(backend.uac_set_cur(2, 2, 0, -2560))
        self.assertEqual(
            backend.events, [("on", 2, 2, 0, -2560)]
        )
        self.assertEqual(backend.uac_state.snapshot(), {(2, 2, 0): -2560})

    def test_uac_set_cur_hook_failure_wrapped_without_commit(self):
        class FailSet(DeviceBackend):
            def on_audio_control(self, unit, selector, channel, value):
                raise ValueError("set bad")

        backend = FailSet()
        with self.assertRaises(BackendHookError) as ctx:
            backend.uac_set_cur(2, 1, 0, 1)
        self.assertEqual(ctx.exception.hook, "on_audio_control")
        self.assertEqual(str(ctx.exception), "set bad")
        self.assertIsInstance(ctx.exception.cause, ValueError)
        self.assertEqual(backend.uac_state.snapshot(), {})

    def test_uac_get_cur_order_overrides_and_state_semantics(self):
        class HookBackend(DeviceBackend):
            def __init__(self):
                super().__init__()
                self.events = []
                self.get_value = None
                self.get_error = None
                self.on_value = None
                self.on_error = None

            def get_audio_control(self, unit, selector, channel):
                self.events.append(("get", unit, selector, channel))
                if self.get_error is not None:
                    raise self.get_error
                return self.get_value

            def on_audio_control(self, unit, selector, channel, value):
                self.events.append(("on", unit, selector, channel, value))
                if self.on_error is not None:
                    raise self.on_error
                return self.on_value

        backend = HookBackend()
        # Base default 0, get hook overrides, on hook observes and overrides.
        backend.get_value = 7
        backend.on_value = 9
        self.assertEqual(backend.uac_get_cur(2, 2, 0), 9)
        self.assertEqual(
            backend.events,
            [("get", 2, 2, 0), ("on", 2, 2, 0, 7)],
        )
        self.assertEqual(backend.uac_state.snapshot(), {(2, 2, 0): 9})

        # get override without on return does not commit (old cache semantics).
        backend.events.clear()
        backend.uac_state.set((2, 2, 0), 3)
        backend.get_value = 7
        backend.on_value = None
        self.assertEqual(backend.uac_get_cur(2, 2, 0), 7)
        self.assertEqual(
            backend.events,
            [("get", 2, 2, 0), ("on", 2, 2, 0, 7)],
        )
        self.assertEqual(backend.uac_state.snapshot(), {(2, 2, 0): 3})

        # Falsey values are valid overrides (None is the only sentinel).
        backend.events.clear()
        backend.get_value = 0
        backend.on_value = 0
        backend.uac_state.set((2, 2, 0), 50)
        self.assertEqual(backend.uac_get_cur(2, 2, 0), 0)
        self.assertEqual(backend.events[-1], ("on", 2, 2, 0, 0))
        self.assertEqual(backend.uac_state.get((2, 2, 0)), 0)

        # bytes/bytearray values are decoded through the selector codec.
        backend.events.clear()
        backend.get_value = b"\x00\xf6"
        backend.on_value = bytearray(b"\x00\x01")
        self.assertEqual(backend.uac_get_cur(2, 2, 0), 256)
        self.assertEqual(backend.uac_state.get((2, 2, 0)), 256)

        # Invalid coercions are silently ignored (TypeError/ValueError only).
        backend.events.clear()
        backend.uac_state.set((2, 2, 0), 11)
        backend.get_value = "bad"
        backend.on_value = object()
        self.assertEqual(backend.uac_get_cur(2, 2, 0), 11)
        self.assertEqual(
            backend.events,
            [("get", 2, 2, 0), ("on", 2, 2, 0, 11)],
        )
        self.assertEqual(backend.uac_state.get((2, 2, 0)), 11)

        # Unset state defaults to 0 and get-only backends never write state.
        fresh = HookBackend()
        fresh.get_value = 3
        fresh.on_value = None
        self.assertEqual(fresh.uac_get_cur(2, 1, 0), 3)
        self.assertEqual(
            fresh.events,
            [("get", 2, 1, 0), ("on", 2, 1, 0, 3)],
        )
        self.assertEqual(fresh.uac_state.snapshot(), {})
        empty = HookBackend()
        empty.get_value = None
        empty.on_value = None
        self.assertEqual(empty.uac_get_cur(2, 1, 0), 0)
        self.assertEqual(
            empty.events,
            [("get", 2, 1, 0), ("on", 2, 1, 0, 0)],
        )
        self.assertEqual(empty.uac_state.snapshot(), {})

    def test_uac_get_cur_hook_failures_wrapped(self):
        class FailBackend(DeviceBackend):
            def __init__(self):
                super().__init__()
                self.on_calls = 0

            def get_audio_control(self, unit, selector, channel):
                raise RuntimeError("get bad")

            def on_audio_control(self, unit, selector, channel, value):
                self.on_calls += 1
                return None

        backend = FailBackend()
        with self.assertRaises(BackendHookError) as ctx:
            backend.uac_get_cur(2, 1, 0)
        self.assertEqual(ctx.exception.hook, "get_audio_control")
        self.assertEqual(str(ctx.exception), "get bad")
        self.assertIsInstance(ctx.exception.cause, RuntimeError)
        self.assertEqual(backend.on_calls, 0)

        class FailOn(DeviceBackend):
            def __init__(self):
                super().__init__()
                self.get_calls = 0

            def get_audio_control(self, unit, selector, channel):
                self.get_calls += 1
                return 5

            def on_audio_control(self, unit, selector, channel, value):
                raise TypeError("on bad")

        backend2 = FailOn()
        with self.assertRaises(BackendHookError) as ctx2:
            backend2.uac_get_cur(2, 2, 0)
        self.assertEqual(ctx2.exception.hook, "on_audio_control")
        self.assertEqual(str(ctx2.exception), "on bad")
        self.assertEqual(backend2.get_calls, 1)
        self.assertEqual(backend2.uac_state.snapshot(), {})

    def test_uac_get_cur_overflowerror_escapes_old_boundary(self):
        class GetInf(DeviceBackend):
            def __init__(self):
                super().__init__()
                self.on_calls = 0

            def get_audio_control(self, unit, selector, channel):
                return float("inf")

            def on_audio_control(self, unit, selector, channel, value):
                self.on_calls += 1
                return None

        backend = GetInf()
        with self.assertRaises(OverflowError):
            backend.uac_get_cur(2, 2, 0)
        self.assertEqual(backend.on_calls, 0)
        self.assertEqual(backend.uac_state.snapshot(), {})

        class RetInf(DeviceBackend):
            def get_audio_control(self, unit, selector, channel):
                return None

            def on_audio_control(self, unit, selector, channel, value):
                return float("inf")

        backend2 = RetInf()
        with self.assertRaises(OverflowError):
            backend2.uac_get_cur(2, 2, 0)
        self.assertEqual(backend2.uac_state.snapshot(), {})

    def test_uac_get_cur_commits_before_server_encoding(self):
        class BigReturn(DeviceBackend):
            def get_audio_control(self, unit, selector, channel):
                return None

            def on_audio_control(self, unit, selector, channel, value):
                return 40000

        backend = BigReturn()
        self.assertEqual(backend.uac_get_cur(2, 2, 0), 40000)
        self.assertEqual(backend.uac_state.get((2, 2, 0)), 40000)
        with self.assertRaises(OverflowError):
            uac_module.encode_audio_value(2, 40000)


# ---------------------------------------------------------------------------
# Server boundary: failures, logging, validation


class HookBoundaryTests(PortServerBase):
    def test_eleven_hook_failure_matrix(self):
        backend = HookBackend()
        server = self.start_server(backend)
        sock = self.open_import(server)
        seq = 0

        def next_seq():
            nonlocal seq
            seq += 1
            return seq

        def expect_failure(fail_hook, action, name, expect_stall=True):
            backend.fail.clear()
            backend.fail.add(fail_hook)
            backend.calls.clear()
            with self.assertLogs("ds5.usbip.server", level="WARNING") as logged:
                ret = action(next_seq())
            if expect_stall:
                self.assertEqual(ret.status, proto.STATUS_STALL, fail_hook)
            else:
                self.assertEqual(ret.status, proto.STATUS_OK, fail_hook)
            self.assertEqual(
                server.last_error,
                f"backend.{name} failed: {fail_hook} boom",
                fail_hook,
            )
            self.assertTrue(
                any(
                    f"backend.{name} failed: {fail_hook} boom" in line
                    for line in logged.output
                ),
                (fail_hook, logged.output),
            )

        expect_failure(
            "on_hid_out",
            lambda s: self.hid_out(sock, s),
            "on_hid_out",
        )
        expect_failure(
            "take_hid_in",
            lambda s: self.hid_in(sock, s),
            "take_hid_in",
        )
        expect_failure(
            "get_feature_report",
            lambda s: self.feature_get(sock, s, 0x05, 64),
            "get_feature_report",
        )
        expect_failure(
            "set_feature_report",
            lambda s: self.feature_set(sock, s, 0x05, b"\x05" + bytes(63)),
            "set_feature_report",
        )
        expect_failure(
            "on_alt_setting",
            lambda s: self.set_interface(sock, s, 1, 1),
            "on_alt_setting",
        )
        expect_failure(
            "on_audio_control",
            lambda s: self.uac_set(sock, s, 2, 1, 0, b"\x01"),
            "on_audio_control",
        )
        backend.audio_get_value = None
        expect_failure(
            "get_audio_control",
            lambda s: self.uac_get(sock, s, 2, 1, 0, 1),
            "get_audio_control",
        )
        # GET_CUR invocation of on_audio_control: get succeeds, on fails.
        backend.fail.clear()
        backend.fail.add("on_audio_control")
        backend.audio_get_value = 1
        backend.calls.clear()
        with self.assertLogs("ds5.usbip.server", level="WARNING") as logged:
            ret = self.uac_get(sock, next_seq(), 2, 1, 0, 1)
        self.assertEqual(ret.status, proto.STATUS_STALL)
        self.assertEqual(
            server.last_error,
            "backend.on_audio_control failed: on_audio_control boom",
        )
        self.assertTrue(any("get_audio_control" in repr(c) for c in backend.calls))
        self.assertTrue(
            any("backend.on_audio_control failed: on_audio_control boom" in line
                for line in logged.output)
        )

        # Default submit_iso_out -> on_iso_out exception is named submit_iso_out.
        expect_failure(
            "on_iso_out",
            lambda s: self.submit(
                sock,
                s,
                proto.USBIP_DIR_OUT,
                0x01,
                out_data=bytes(384),
                transfer_length=384,
                iso_packets=[proto.IsoPacket(i * 48, 48) for i in range(8)],
            ),
            "submit_iso_out",
            expect_stall=False,
        )
        expect_failure(
            "submit_iso_out",
            lambda s: self.submit(
                sock,
                s,
                proto.USBIP_DIR_OUT,
                0x01,
                out_data=bytes(384),
                transfer_length=384,
                iso_packets=[proto.IsoPacket(i * 48, 48) for i in range(8)],
            ),
            "submit_iso_out",
            expect_stall=False,
        )
        expect_failure(
            "fill_iso_in_packets",
            lambda s: self.submit(
                sock,
                s,
                proto.USBIP_DIR_IN,
                0x02,
                transfer_length=48,
                iso_packets=[proto.IsoPacket(0, 48)],
            ),
            "fill_iso_in_packets",
            expect_stall=False,
        )
        expect_failure(
            "fill_iso_in",
            lambda s: self.submit(
                sock,
                s,
                proto.USBIP_DIR_IN,
                0x02,
                transfer_length=48,
                iso_packets=[proto.IsoPacket(0, 48)],
            ),
            "fill_iso_in",
            expect_stall=False,
        )

    def test_trace_and_non_trace_logging_shapes(self):
        backend = HookBackend()
        server = self.start_server(backend)
        sock = self.open_import(server)
        backend.fail.add("on_hid_out")
        with self.assertLogs("ds5.usbip.server", level="WARNING") as logged:
            ret = self.hid_out(sock, 1)
        self.assertEqual(ret.status, proto.STATUS_STALL)
        records = [r for r in logged.records if "on_hid_out" in r.getMessage()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].levelno, logging.WARNING)
        self.assertIsNone(records[0].exc_info)
        self.assertEqual(
            records[0].getMessage(),
            "backend.on_hid_out failed: on_hid_out boom",
        )
        self.assertEqual(
            server.last_error, "backend.on_hid_out failed: on_hid_out boom"
        )

        # Trace mode uses log.exception (ERROR with traceback).
        trace_server = UsbipServer(
            HookBackend(), host="127.0.0.1", port=0, trace=True
        )
        trace_server.start()
        self.addCleanup(trace_server.stop)
        trace_backend = trace_server.backend
        trace_backend.fail.add("on_audio_control")
        trace_sock = self.open_import(trace_server)
        with self.assertLogs("ds5.usbip.server", level="ERROR") as logged2:
            ret2 = self.uac_set(trace_sock, 1, 2, 1, 0, b"\x01")
        self.assertEqual(ret2.status, proto.STATUS_STALL)
        trace_records = [
            r for r in logged2.records if "on_audio_control" in r.getMessage()
        ]
        self.assertEqual(len(trace_records), 1)
        self.assertGreaterEqual(trace_records[0].levelno, logging.ERROR)
        self.assertIsNotNone(trace_records[0].exc_info)
        self.assertEqual(
            trace_server.last_error,
            "backend.on_audio_control failed: on_audio_control boom",
        )
        self.assertIn("on_audio_control boom", "\n".join(logged2.output))

    def test_double_failure_fill_packets_then_fill_iso_in_two_logs(self):
        backend = HookBackend()
        backend.fail.update({"fill_iso_in_packets", "fill_iso_in"})
        backend.fill_in_value = None
        server = self.start_server(backend)
        sock = self.open_import(server)
        with self.assertLogs("ds5.usbip.server", level="WARNING") as logged:
            ret = self.submit(
                sock,
                1,
                proto.USBIP_DIR_IN,
                0x02,
                transfer_length=96,
                iso_packets=[
                    proto.IsoPacket(0, 48),
                    proto.IsoPacket(48, 48),
                ],
            )
        self.assertEqual(ret.status, proto.STATUS_OK)
        self.assertEqual(ret.actual_length, 96)
        self.assertEqual(ret.payload, bytes(96))
        self.assertEqual(
            server.last_error, "backend.fill_iso_in failed: fill_iso_in boom"
        )
        matching = [r for r in logged.records if r.getMessage().startswith("backend.")]
        self.assertEqual(len(matching), 2)
        self.assertEqual(
            matching[0].getMessage(),
            "backend.fill_iso_in_packets failed: fill_iso_in_packets boom",
        )
        self.assertEqual(
            matching[1].getMessage(),
            "backend.fill_iso_in failed: fill_iso_in boom",
        )

    def test_double_failure_get_hook_failure_skips_on_hook(self):
        backend = HookBackend()
        backend.fail.update({"get_audio_control", "on_audio_control"})
        server = self.start_server(backend)
        sock = self.open_import(server)
        with self.assertLogs("ds5.usbip.server", level="WARNING") as logged:
            ret = self.uac_get(sock, 1, 2, 2, 0, 2)
        self.assertEqual(ret.status, proto.STATUS_STALL)
        self.assertEqual(
            server.last_error,
            "backend.get_audio_control failed: get_audio_control boom",
        )
        self.assertFalse(
            any(call[0] == "on_audio_control" for call in backend.calls)
        )
        self.assertEqual(len(logged.records), 1)

    def test_validation_decode_encode_coerce_do_not_log_or_record(self):
        backend = HookBackend()
        server = self.start_server(backend)
        sock = self.open_import(server)

        with self.assertNoLogs("ds5.usbip.server", level="WARNING"):
            # Decode failure: empty mute payload.
            ret = self.uac_set(sock, 1, 2, 1, 0, b"", w_length=0)
            self.assertEqual(ret.status, proto.STATUS_STALL)
            # Unknown unit/selector.
            ret = self.uac_set(sock, 2, 3, 1, 0, b"\x01")
            self.assertEqual(ret.status, proto.STATUS_STALL)
            ret = self.uac_get(sock, 3, 2, 9, 0, 1)
            self.assertEqual(ret.status, proto.STATUS_STALL)
            # Coerce TypeError/ValueError silently ignored -> base value.
            backend.audio_get_value = "bad"
            backend.audio_ret_value = object()
            ret = self.uac_get(sock, 4, 2, 2, 0, 2)
            self.assertEqual(ret.status, proto.STATUS_OK)
            self.assertEqual(ret.payload, b"\x00\x00")
        self.assertIsNone(server.last_error)
        self.assertEqual(backend.uac_state.snapshot(), {})

        # Encode OverflowError stalls without log/last_error but state was
        # committed before encoding (old behavior).
        backend.fail.clear()
        backend.audio_get_value = None
        backend.audio_ret_value = 40000
        with self.assertNoLogs("ds5.usbip.server", level="WARNING"):
            ret = self.uac_get(sock, 5, 2, 2, 0, 2)
        self.assertEqual(ret.status, proto.STATUS_STALL)
        self.assertIsNone(server.last_error)
        self.assertEqual(backend.uac_state.get((2, 2, 0)), 40000)

        # Coerce OverflowError keeps its old escape boundary: no hook log and
        # no last_error update.
        backend.audio_ret_value = None
        backend.audio_get_value = float("inf")
        with mock.patch.object(server_module.log, "warning") as warn, \
                mock.patch.object(server_module.log, "exception") as exc:
            with self.assertRaises(OverflowError):
                server._handle_uac_ac(0x81, 0x0200, 0x0200, 2, True, b"", 2)
            warn.assert_not_called()
            exc.assert_not_called()
        self.assertIsNone(server.last_error)
        self.assertEqual(backend.uac_state.get((2, 2, 0)), 40000)

    def test_set_get_order_network_and_limit_w_length_zero(self):
        backend = HookBackend()
        server = self.start_server(backend)
        sock = self.open_import(server)

        # SET_CUR: hook observes value, return ignored, state committed.
        ret = self.uac_set(sock, 1, 2, 2, 0, (-2560).to_bytes(2, "little", signed=True))
        self.assertEqual(ret.status, proto.STATUS_OK)
        self.assertEqual(
            backend.calls[-1], ("on_audio_control", 2, 2, 0, -2560)
        )
        self.assertEqual(backend.uac_state.get((2, 2, 0)), -2560)
        self.assertNotIn(
            "get_audio_control", [call[0] for call in backend.calls]
        )

        # GET_CUR calls get then on and encodes before limit slicing.
        backend.calls.clear()
        backend.audio_get_value = 7
        backend.audio_ret_value = None
        ret = self.uac_get(sock, 2, 2, 2, 0, 2)
        self.assertEqual(ret.status, proto.STATUS_OK)
        self.assertEqual(ret.payload, (7).to_bytes(2, "little", signed=True))
        self.assertEqual(
            [call[0] for call in backend.calls],
            ["get_audio_control", "on_audio_control"],
        )
        self.assertEqual(backend.calls[-1], ("on_audio_control", 2, 2, 0, 7))
        self.assertEqual(backend.uac_state.get((2, 2, 0)), -2560)

        # w_length=0 GET_CUR: hooks still run and limit 0 returns empty OK.
        backend.calls.clear()
        ret = self.uac_get(sock, 3, 2, 2, 0, 0)
        self.assertEqual(ret.status, proto.STATUS_OK)
        self.assertEqual(ret.payload, b"")
        self.assertEqual(ret.actual_length, 0)
        self.assertEqual(
            [call[0] for call in backend.calls],
            ["get_audio_control", "on_audio_control"],
        )

        # limit slices the encoded value.
        ret = self.uac_get(sock, 4, 2, 2, 0, 1)
        self.assertEqual(ret.status, proto.STATUS_OK)
        self.assertEqual(ret.actual_length, 1)
        self.assertEqual(ret.payload, (7).to_bytes(2, "little", signed=True)[:1])

        # SET_CUR truncates out_data to w_length when nonzero.
        ret = self.uac_set(sock, 5, 2, 1, 0, b"\x01\x00", w_length=1)
        self.assertEqual(ret.status, proto.STATUS_OK)
        self.assertEqual(backend.uac_state.get((2, 1, 0)), 1)
        # w_length=0 preserves the legacy no-truncation behavior.
        ret = self.uac_set(sock, 6, 2, 1, 0, b"\x00", w_length=0)
        self.assertEqual(ret.status, proto.STATUS_OK)
        self.assertEqual(backend.uac_state.get((2, 1, 0)), 0)
        ret = self.uac_set(sock, 7, 2, 1, 0, b"", w_length=0)
        self.assertEqual(ret.status, proto.STATUS_STALL)

    def test_hid_boundaries_defaults_overrides_and_truncation(self):
        backend = HookBackend()
        server = self.start_server(backend)
        sock = self.open_import(server)

        # Default HID feature GET/SET stall.
        backend.feature_get.clear()
        self.assertEqual(self.feature_get(sock, 1, 0x05, 64).status, -32)
        backend.feature_set_ok = False
        self.assertEqual(
            self.feature_set(sock, 2, 0x05, b"\x05" + bytes(63)).status, -32
        )
        # Feature get returns bytes truncated to length; non-bytes -> stall.
        backend.feature_get[0x05] = b"\x05" + bytes(99)
        ret = self.feature_get(sock, 3, 0x05, 41)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, (b"\x05" + bytes(99))[:41])
        backend.feature_get[0x05] = object()
        self.assertEqual(self.feature_get(sock, 4, 0x05, 41).status, -32)
        # set_feature_report True ACKs.
        backend.feature_set_ok = True
        self.assertEqual(
            self.feature_set(sock, 5, 0x05, b"\x05" + bytes(63)).status, 0
        )

        # HID interrupt IN: None -> zero-length OK; bytes truncated.
        backend.hid_in_value = None
        ret = self.hid_in(sock, 6, 64)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 0)
        backend.hid_in_value = bytes(range(64))
        ret = self.hid_in(sock, 7, 10)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, bytes(range(10)))
        backend.hid_in_value = object()
        self.assertEqual(self.hid_in(sock, 8, 10).status, 0)
        self.assertEqual(self.hid_in(sock, 9, 10).actual_length, 0)

        # HID interrupt OUT and control SET_REPORT type 0x02 on_hid_out path.
        backend.fail.clear()
        ret = self.hid_out(sock, 10, b"\x02" + bytes(63))
        self.assertEqual(ret.status, 0)
        self.assertEqual(
            backend.calls[-1], ("on_hid_out", b"\x02" + bytes(63))
        )
        backend.fail.add("on_hid_out")
        with self.assertLogs("ds5.usbip.server", level="WARNING"):
            ret = self.control_out(
                sock, 11, 0x21, 0x09, 0x0200, 3, b"\x02" + bytes(63)
            )
        self.assertEqual(ret.status, proto.STATUS_STALL)

        # Instance monkeypatch takes effect on the next request.
        backend.fail.clear()
        seen = []
        backend.on_hid_out = lambda report: seen.append(("patched", bytes(report)))
        ret = self.hid_out(sock, 12, b"\x02" + bytes(63))
        self.assertEqual(ret.status, 0)
        self.assertEqual(seen[0][0], "patched")
        backend.on_hid_out = lambda report: seen.append(("patched2", bytes(report)))
        ret = self.hid_out(sock, 13, b"\x02" + bytes(63))
        self.assertEqual(ret.status, 0)
        self.assertEqual([item[0] for item in seen], ["patched", "patched2"])

    def test_mro_overrides_on_iso_out_only_and_submit_only(self):
        class OnIsoOnly(DeviceBackend):
            def __init__(self):
                super().__init__()
                self.frames = []

            def on_iso_out(self, frames):
                self.frames.append(bytes(frames))

        backend = OnIsoOnly()
        server = self.start_server(backend)
        sock = self.open_import(server)
        ret = self.submit(
            sock,
            1,
            proto.USBIP_DIR_OUT,
            0x01,
            out_data=bytes(384),
            transfer_length=384,
            iso_packets=[proto.IsoPacket(i * 48, 48) for i in range(8)],
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(backend.frames, [bytes(384)])

        class SubmitOnly(DeviceBackend):
            def __init__(self):
                super().__init__()
                self.submitted = []
                self.on_iso_calls = 0

            def submit_iso_out(self, frames):
                self.submitted.append(bytes(frames))

            def on_iso_out(self, frames):
                self.on_iso_calls += 1

        backend2 = SubmitOnly()
        server.backend = backend2
        ret = self.submit(
            sock,
            2,
            proto.USBIP_DIR_OUT,
            0x01,
            out_data=bytes(384),
            transfer_length=384,
            iso_packets=[proto.IsoPacket(i * 48, 48) for i in range(8)],
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(backend2.submitted, [bytes(384)])
        self.assertEqual(backend2.on_iso_calls, 0)


# ---------------------------------------------------------------------------
# Duck adapter


class DuckAdapterTests(PortServerBase):
    def test_duck_adapter_forwards_all_hooks_and_defaults_for_missing_none(self):
        class Duck:
            def __init__(self):
                self.events = []

            def on_hid_out(self, report):
                self.events.append(("on_hid_out", bytes(report)))

            def take_hid_in(self, maxlen):
                self.events.append(("take_hid_in", maxlen))
                return b"\x01\x02"

            def get_feature_report(self, report_id, length):
                self.events.append(("get_feature_report", report_id, length))
                return b"\x05\x06"

            def set_feature_report(self, report_id, data):
                self.events.append(("set_feature_report", report_id, bytes(data)))
                return True

            def on_alt_setting(self, interface, alternate):
                self.events.append(("on_alt_setting", interface, alternate))

            def on_audio_control(self, unit, selector, channel, value):
                self.events.append(
                    ("on_audio_control", unit, selector, channel, value)
                )

            def get_audio_control(self, unit, selector, channel):
                self.events.append(("get_audio_control", unit, selector, channel))
                return 7

            def on_iso_out(self, frames):
                self.events.append(("on_iso_out", bytes(frames)))

            def submit_iso_out(self, frames):
                self.events.append(("submit_iso_out", bytes(frames)))

            def fill_iso_in(self, max_bytes):
                self.events.append(("fill_iso_in", max_bytes))
                return bytes(max_bytes)

            def fill_iso_in_packets(self, sizes):
                self.events.append(("fill_iso_in_packets", list(sizes)))
                return [bytes(size) for size in sizes]

        duck = Duck()
        adapter = _DuckBackendAdapter(duck)
        adapter.on_hid_out(b"r")
        self.assertEqual(adapter.take_hid_in(5), b"\x01\x02")
        self.assertEqual(adapter.get_feature_report(5, 4), b"\x05\x06")
        self.assertIs(adapter.set_feature_report(5, b"x"), True)
        adapter.on_alt_setting(2, 1)
        adapter.on_audio_control(2, 1, 0, 1)
        self.assertEqual(adapter.get_audio_control(2, 1, 0), 7)
        adapter.on_iso_out(b"i")
        adapter.submit_iso_out(b"s")
        self.assertEqual(adapter.fill_iso_in(3), b"\x00\x00\x00")
        self.assertEqual(adapter.fill_iso_in_packets([1, 2]), [b"\x00", b"\x00\x00"])
        names = [event[0] for event in duck.events]
        self.assertEqual(
            names,
            [
                "on_hid_out",
                "take_hid_in",
                "get_feature_report",
                "set_feature_report",
                "on_alt_setting",
                "on_audio_control",
                "get_audio_control",
                "on_iso_out",
                "submit_iso_out",
                "fill_iso_in",
                "fill_iso_in_packets",
            ],
        )

        class Empty:
            pass

        class Nones:
            on_hid_out = None
            take_hid_in = None
            get_feature_report = None
            set_feature_report = None
            on_alt_setting = None
            on_audio_control = None
            get_audio_control = None
            on_iso_out = None
            submit_iso_out = None
            fill_iso_in = None
            fill_iso_in_packets = None

        for target in (Empty(), Nones()):
            other = _DuckBackendAdapter(target)
            self.assertIsNone(other.on_hid_out(b"r"))
            self.assertIsNone(other.take_hid_in(4))
            self.assertIsNone(other.get_feature_report(5, 4))
            self.assertIs(other.set_feature_report(5, b"x"), False)
            self.assertIsNone(other.on_alt_setting(2, 0))
            self.assertIsNone(other.on_audio_control(2, 1, 0, 1))
            self.assertIsNone(other.get_audio_control(2, 1, 0))
            self.assertIsNone(other.on_iso_out(b"i"))
            self.assertIsNone(other.submit_iso_out(b"s"))
            self.assertEqual(other.fill_iso_in(3), bytes(3))
            self.assertEqual(other.fill_iso_in(-1), b"")
            self.assertIsNone(other.fill_iso_in_packets([1]))

        # Non-None non-callable attributes raise TypeError when invoked.
        bad = Empty()
        bad.on_hid_out = 42
        with self.assertRaises(TypeError):
            _DuckBackendAdapter(bad).on_hid_out(b"r")

    def test_duck_only_on_iso_out_uses_default_submit_inline_convergence(self):
        class OnIsoOnly:
            def __init__(self):
                self.frames = []

            def on_iso_out(self, frames):
                self.frames.append(bytes(frames))

        duck = OnIsoOnly()
        server = self.start_server()
        server.backend = duck
        self.assertIs(server.backend, duck)
        self.assertIsInstance(server._backend_adapter, _DuckBackendAdapter)
        sock = self.open_import(server)
        ret = self.submit(
            sock,
            1,
            proto.USBIP_DIR_OUT,
            0x01,
            out_data=bytes(384),
            transfer_length=384,
            iso_packets=[proto.IsoPacket(i * 48, 48) for i in range(8)],
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(duck.frames, [bytes(384)])

        # submit_iso_out=None behaves the same as a missing attribute.
        duck.submit_iso_out = None
        ret = self.submit(
            sock,
            2,
            proto.USBIP_DIR_OUT,
            0x01,
            out_data=bytes(48),
            transfer_length=48,
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(duck.frames[-1], bytes(48))

        # A duck with neither submit_iso_out nor on_iso_out is a silent no-op.
        class Empty:
            pass

        server.backend = Empty()
        ret = self.submit(
            sock,
            3,
            proto.USBIP_DIR_OUT,
            0x01,
            out_data=bytes(48),
            transfer_length=48,
        )
        self.assertEqual(ret.status, 0)

    def test_duck_noncallable_attribute_boundary_and_dynamic_resolution(self):
        class Duck:
            def __init__(self):
                self.on_hid_out = object()
                self.received = []

        duck = Duck()
        server = self.start_server()
        server.backend = duck
        sock = self.open_import(server)
        with self.assertLogs("ds5.usbip.server", level="WARNING") as logged:
            ret = self.hid_out(sock, 1)
        self.assertEqual(ret.status, proto.STATUS_STALL)
        self.assertIn("backend.on_hid_out failed", server.last_error or "")
        self.assertIn("not callable", server.last_error or "")
        self.assertTrue(any("on_hid_out" in line for line in logged.output))

        duck.on_hid_out = lambda report: duck.received.append(bytes(report))
        ret = self.hid_out(sock, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(duck.received, [b"\x02" + bytes(63)])

        duck.on_hid_out = None
        ret = self.hid_out(sock, 3)
        self.assertEqual(ret.status, 0)
        self.assertEqual(len(duck.received), 1)

    def test_duck_uac_orchestration_not_forwarded_and_adapter_state_persists(self):
        class Duck:
            def __init__(self):
                self.events = []
                self.uac_set_calls = 0
                self.uac_get_calls = 0

            def uac_set_cur(self, *args):
                self.uac_set_calls += 1
                raise AssertionError("duck uac_set_cur must not be called")

            def uac_get_cur(self, *args):
                self.uac_get_calls += 1
                raise AssertionError("duck uac_get_cur must not be called")

            def on_audio_control(self, unit, selector, channel, value):
                self.events.append(("on", unit, selector, channel, value))

            def get_audio_control(self, unit, selector, channel):
                self.events.append(("get", unit, selector, channel))

        duck = Duck()
        server = self.start_server()
        server.backend = duck
        adapter = server._backend_adapter
        sock = self.open_import(server)
        ret = self.uac_set(sock, 1, 2, 2, 0, (-1280).to_bytes(2, "little", signed=True))
        self.assertEqual(ret.status, 0)
        self.assertEqual(duck.uac_set_calls, 0)
        self.assertEqual(adapter.uac_state.get((2, 2, 0)), -1280)
        ret = self.uac_get(sock, 2, 2, 2, 0, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, (-1280).to_bytes(2, "little", signed=True))
        self.assertEqual(duck.uac_get_calls, 0)
        self.assertEqual(
            duck.events,
            [
                ("on", 2, 2, 0, -1280),
                ("get", 2, 2, 0),
                ("on", 2, 2, 0, -1280),
            ],
        )
        self.assertIsNone(getattr(duck, "uac_state", None))

        # Replacing the backend with the same duck creates a fresh adapter
        # state (the adapter, not the duck, owns the state).
        server.backend = duck
        self.assertIsNot(server._backend_adapter, adapter)
        ret = self.uac_get(sock, 3, 2, 2, 0, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, b"\x00\x00")

    def test_duck_replacement_takes_effect_next_request(self):
        class Duck:
            def __init__(self, label):
                self.label = label
                self.hid_reports = []

            def on_hid_out(self, report):
                self.hid_reports.append(bytes(report))

        first = Duck("a")
        second = Duck("b")
        server = self.start_server()
        server.backend = first
        sock = self.open_import(server)
        self.assertEqual(self.hid_out(sock, 1).status, 0)
        self.assertEqual(len(first.hid_reports), 1)
        server.backend = second
        self.assertIs(server.backend, second)
        self.assertEqual(self.hid_out(sock, 2).status, 0)
        self.assertEqual(len(first.hid_reports), 1)
        self.assertEqual(len(second.hid_reports), 1)

    def test_duck_disconnect_reset_resolves_current_adapter(self):
        class AltDuck:
            def __init__(self, label):
                self.label = label
                self.alt_calls = []

            def on_alt_setting(self, interface, alternate):
                self.alt_calls.append((interface, alternate))

        first = AltDuck("a")
        second = AltDuck("b")
        server = self.start_server()
        server.backend = first
        sock = self.open_import(server)
        self.assertEqual(self.hid_out(sock, 1).status, 0)
        server.backend = second
        sock.close()
        self.assertTrue(
            wait_until(lambda: (2, 0) in second.alt_calls, timeout=2.0)
        )
        self.assertEqual(first.alt_calls, [])
        self.assertTrue(wait_until(lambda: not server._clients, timeout=2.0))

    def test_per_request_capture_during_hook_backend_swap(self):
        class SwapBackend(DeviceBackend):
            def __init__(self, label, server, replacement=None):
                super().__init__()
                self.label = label
                self.server = server
                self.replacement = replacement
                self.get_calls = []
                self.on_calls = []

            def get_audio_control(self, unit, selector, channel):
                self.get_calls.append((unit, selector, channel))
                if self.replacement is not None:
                    self.server.backend = self.replacement
                return 9 if self.label == "a" else None

            def on_audio_control(self, unit, selector, channel, value):
                self.on_calls.append((unit, selector, channel, value))
                return None

        server = self.start_server()
        backend_b = SwapBackend("b", server)
        backend_a = SwapBackend("a", server, replacement=backend_b)
        server.backend = backend_a
        sock = self.open_import(server)

        # Request starts on A; A.get_audio_control swaps in B, but the
        # in-flight request still uses A for its on_audio_control hook.
        ret = self.uac_get(sock, 1, 2, 2, 0, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, (9).to_bytes(2, "little", signed=True))
        self.assertEqual(backend_a.get_calls, [(2, 2, 0)])
        self.assertEqual(backend_a.on_calls, [(2, 2, 0, 9)])
        self.assertEqual(backend_b.get_calls, [])
        self.assertEqual(backend_b.on_calls, [])

        # The next request captures B.
        ret = self.uac_get(sock, 2, 2, 2, 0, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, b"\x00\x00")
        self.assertEqual(backend_b.get_calls, [(2, 2, 0)])
        self.assertEqual(backend_b.on_calls, [(2, 2, 0, 0)])


# ---------------------------------------------------------------------------
# State lifecycle and disconnect robustness


class StateLifecycleTests(PortServerBase):
    def test_same_backend_new_server_inherits_state(self):
        backend = DeviceBackend()
        server1 = self.start_server(backend)
        sock1 = self.open_import(server1)
        raw = (-2560).to_bytes(2, "little", signed=True)
        ret = self.uac_set(sock1, 1, 2, 2, 0, raw)
        self.assertEqual(ret.status, 0)
        self.assertEqual(backend.uac_state.get((2, 2, 0)), -2560)
        sock1.close()
        server1.stop()

        server2 = self.start_server(backend)
        sock2 = self.open_import(server2)
        ret = self.uac_get(sock2, 1, 2, 2, 0, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, raw)

    def test_reconnect_does_not_clear_state(self):
        backend = DeviceBackend()
        server = self.start_server(backend)
        sock1 = self.open_import(server)
        ret = self.uac_set(sock1, 1, 2, 1, 0, b"\x01")
        self.assertEqual(ret.status, 0)
        sock1.close()
        self.assertTrue(wait_until(lambda: server._active_session is None))
        sock2 = self.open_import(server)
        ret = self.uac_get(sock2, 2, 2, 1, 0, 1)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, b"\x01")

    def test_backend_replacement_uses_new_state_and_old_backend_isolated(self):
        first = DeviceBackend()
        second = DeviceBackend()
        server = self.start_server(first)
        sock = self.open_import(server)
        raw = (-1280).to_bytes(2, "little", signed=True)
        self.assertEqual(self.uac_set(sock, 1, 5, 2, 0, raw).status, 0)
        self.assertEqual(first.uac_state.get((5, 2, 0)), -1280)

        server.backend = second
        self.assertIs(server.backend, second)
        ret = self.uac_get(sock, 2, 5, 2, 0, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, b"\x00\x00")
        self.assertEqual(first.uac_state.get((5, 2, 0)), -1280)
        self.assertEqual(second.uac_state.snapshot(), {})
        self.assertEqual(
            self.uac_set(sock, 3, 5, 2, 0, raw).status, 0
        )
        self.assertEqual(second.uac_state.get((5, 2, 0)), -1280)
        self.assertEqual(first.uac_state.get((5, 2, 0)), -1280)

    def test_disconnect_reset_failure_is_recorded_and_does_not_escape(self):
        class FailingAlt(DeviceBackend):
            def __init__(self):
                super().__init__()
                self.calls = []

            def on_alt_setting(self, interface, alternate):
                self.calls.append((interface, alternate))
                raise RuntimeError("alt boom")

        backend = FailingAlt()
        server = self.start_server(backend)
        sock = self.open_import(server)
        with self.assertLogs("ds5.usbip.server", level="WARNING") as logged:
            sock.close()
            self.assertTrue(
                wait_until(lambda: (2, 0) in backend.calls, timeout=2.0)
            )
        self.assertTrue(wait_until(lambda: not server._clients, timeout=2.0))
        self.assertEqual(
            server.last_error, "backend.on_alt_setting failed: alt boom"
        )
        self.assertTrue(
            any("backend.on_alt_setting failed: alt boom" in line
                for line in logged.output)
        )

    def test_disconnect_reset_failure_does_not_mask_original_exception(self):
        class FailingAlt(DeviceBackend):
            def on_alt_setting(self, interface, alternate):
                raise RuntimeError("alt boom")

        server = UsbipServer(FailingAlt(), host="127.0.0.1", port=0)
        with mock.patch.object(
            server, "_urb_loop_body", side_effect=RuntimeError("body boom")
        ):
            with self.assertLogs("ds5.usbip.server", level="WARNING") as logged:
                with self.assertRaises(RuntimeError) as ctx:
                    server._urb_loop(object())
        self.assertEqual(str(ctx.exception), "body boom")
        self.assertEqual(
            server.last_error, "backend.on_alt_setting failed: alt boom"
        )
        self.assertTrue(
            any("on_alt_setting" in line for line in logged.output)
        )


if __name__ == "__main__":
    unittest.main()
