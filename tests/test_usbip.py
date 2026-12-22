"""Unit and loopback tests for the DualSense USB/IP toolkit.

No root privileges, sysfs writes or vhci-hcd module are required.
"""

from __future__ import annotations

import collections
import gc
import heapq
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5.usbip import descriptors as desc  # noqa: E402
from ds5.usbip import protocol as proto  # noqa: E402
from ds5.usbip import server as server_module  # noqa: E402
from ds5.usbip import vhci  # noqa: E402
from ds5.usbip.server import DeviceBackend, UsbipServer  # noqa: E402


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


def recv_ret_submit(sock: socket.socket, request_direction: int) -> proto.RetSubmit:
    header = recv_exact(sock, proto.HEADER_SIZE)
    (
        command,
        _seqnum,
        _devid,
        _direction,
        _ep,
        status,
        actual_length,
        _start_frame,
        packets,
        _error_count,
        _pad0,
        _pad1,
    ) = struct.unpack(">IIIIIiiiiiII", header)
    if command != proto.RET_SUBMIT:
        raise AssertionError(f"expected RET_SUBMIT, got {command}")
    # RET_SUBMIT carries payload bytes only for IN transfers; OUT completions
    # report actual_length but do not echo the OUT buffer.
    payload_length = 0
    if request_direction == proto.USBIP_DIR_IN and status == 0:
        payload_length = max(0, actual_length)
    iso_count = 0 if proto.is_non_iso(packets) else packets
    payload = recv_exact(sock, payload_length) if payload_length else b""
    iso_raw = recv_exact(sock, iso_count * proto.ISO_DESCRIPTOR_SIZE) if iso_count else b""
    full = header + payload + iso_raw
    return proto.decode_ret_submit(full, payload_length=payload_length)


class RecordingBackend(DeviceBackend):
    def __init__(self) -> None:
        super().__init__()
        self.hid_out: list[bytes] = []
        self.hid_in_queue: collections.deque[bytes] = collections.deque()
        self.iso_out: list[bytes] = []
        self.iso_in_fill = None
        self.iso_in_requests: list[int] = []
        self.audio_calls: list[tuple[int, int, int, int]] = []
        self.alt_calls: list[tuple[int, int]] = []
        self.audio_override: dict[tuple[int, int, int], int] = {}
        self.feature_get: dict[int, bytes] = {}
        self.feature_set_ok: set[int] = set()
        self.feature_set_calls: list[tuple[int, bytes]] = []

    def on_hid_out(self, report: bytes) -> None:
        self.hid_out.append(report)

    def take_hid_in(self, maxlen: int) -> bytes | None:
        if not self.hid_in_queue:
            return None
        return self.hid_in_queue.popleft()

    def on_iso_out(self, frames: bytes) -> None:
        self.iso_out.append(frames)

    def fill_iso_in(self, max_bytes: int) -> bytes:
        self.iso_in_requests.append(max_bytes)
        if self.iso_in_fill is None:
            return bytes(max_bytes)
        if callable(self.iso_in_fill):
            return self.iso_in_fill(max_bytes)
        return self.iso_in_fill[:max_bytes]

    def on_audio_control(self, unit, selector, channel, value):
        self.audio_calls.append((unit, selector, channel, value))
        return self.audio_override.get((unit, selector, channel))

    def on_alt_setting(self, interface: int, alternate: int) -> None:
        self.alt_calls.append((interface, alternate))

    def get_feature_report(self, report_id: int, length: int) -> bytes | None:
        value = self.feature_get.get(report_id)
        return value[:length] if value is not None else None

    def set_feature_report(self, report_id: int, data: bytes) -> bool:
        self.feature_set_calls.append((report_id, data))
        return report_id in self.feature_set_ok


class ChunkBackend(RecordingBackend):
    def __init__(self, chunks=None, error=None) -> None:
        super().__init__()
        self.chunks = chunks
        self.error = error
        self.chunk_calls: list[list[int]] = []

    def fill_iso_in_packets(self, sizes):
        self.chunk_calls.append(list(sizes))
        if self.error is not None:
            raise self.error
        return self.chunks


class FailingBackend(RecordingBackend):
    def __init__(self, fail=()) -> None:
        super().__init__()
        self.fail = set(fail)

    def _check(self, name: str) -> None:
        if name in self.fail:
            raise RuntimeError(f"{name} boom")

    def on_alt_setting(self, interface, alternate):
        self._check("on_alt_setting")
        return super().on_alt_setting(interface, alternate)

    def on_hid_out(self, report):
        self._check("on_hid_out")
        return super().on_hid_out(report)

    def on_audio_control(self, unit, selector, channel, value):
        self._check("on_audio_control")
        return super().on_audio_control(unit, selector, channel, value)

    def get_audio_control(self, unit, selector, channel):
        self._check("get_audio_control")
        return super().get_audio_control(unit, selector, channel)

    def set_feature_report(self, report_id, data):
        self._check("set_feature_report")
        return super().set_feature_report(report_id, data)

    def get_feature_report(self, report_id, length):
        self._check("get_feature_report")
        return super().get_feature_report(report_id, length)

    def take_hid_in(self, maxlen):
        self._check("take_hid_in")
        return super().take_hid_in(maxlen)

    def submit_iso_out(self, frames):
        self._check("submit_iso_out")
        return super().submit_iso_out(frames)

    def fill_iso_in(self, max_bytes):
        self._check("fill_iso_in")
        return super().fill_iso_in(max_bytes)


class BlockingIsoOutBackend(RecordingBackend):
    def __init__(self) -> None:
        super().__init__()
        self.iso_out_entered = threading.Event()
        self.iso_out_release = threading.Event()

    def submit_iso_out(self, frames: bytes) -> None:
        self.iso_out_entered.set()
        self.iso_out_release.wait(5.0)
        super().submit_iso_out(frames)


class UsbipTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = RecordingBackend()
        self.server = UsbipServer(self.backend, host="127.0.0.1", port=0)
        self.server.start()
        self.addCleanup(self.server.stop)

    def open_import(self, busid: str = "1-1") -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.server.port), timeout=5)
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
        self.assertEqual(device.busid, busid)
        return sock

    def submit(
        self,
        sock: socket.socket,
        seqnum: int,
        direction: int,
        ep: int,
        setup: bytes = b"\x00" * 8,
        out_data: bytes = b"",
        transfer_length: int | None = None,
        iso_packets: list[proto.IsoPacket] | None = None,
        start_frame: int = 0,
    ) -> proto.RetSubmit:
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
        return recv_ret_submit(sock, direction)

    @staticmethod
    def setup(
        bm_request_type: int,
        request: int,
        value: int,
        index: int,
        length: int,
    ) -> bytes:
        return struct.pack("<BBHHH", bm_request_type, request, value, index, length)

    def control_in(
        self,
        sock: socket.socket,
        seqnum: int,
        bm: int,
        req: int,
        value: int,
        index: int,
        length: int,
    ) -> proto.RetSubmit:
        return self.submit(
            sock,
            seqnum,
            proto.USBIP_DIR_IN,
            0,
            self.setup(bm, req, value, index, length),
            transfer_length=length,
        )

    def control_out(
        self,
        sock: socket.socket,
        seqnum: int,
        bm: int,
        req: int,
        value: int,
        index: int,
        data: bytes = b"",
    ) -> proto.RetSubmit:
        return self.submit(
            sock,
            seqnum,
            proto.USBIP_DIR_OUT,
            0,
            self.setup(bm, req, value, index, len(data)),
            out_data=data,
            transfer_length=len(data),
        )


class DescriptorTests(unittest.TestCase):
    def test_load_and_serve_descriptors(self) -> None:
        data = desc.load_descriptors()
        self.assertEqual(len(data["device_descriptor"]), 18)
        self.assertEqual(len(data["configuration_descriptor"]), 227)
        self.assertEqual(len(data["hid_report_descriptor"]), 289)
        parsed = desc.validate_layout(
            data["device_descriptor"],
            data["configuration_descriptor"],
            data["hid_report_descriptor"],
        )
        self.assertEqual(parsed.num_interfaces, 4)
        self.assertEqual(parsed.total_length, 227)

        if0 = parsed.interface(0)
        if1 = parsed.interface(1)
        if2 = parsed.interface(2)
        if3 = parsed.interface(3)
        assert if0 and if1 and if2 and if3
        self.assertEqual((if0.interface_class, if0.sub_class), (1, 1))
        ep01 = if1.alt(1).endpoints[0]  # type: ignore[union-attr]
        ep82 = if2.alt(1).endpoints[0]  # type: ignore[union-attr]
        self.assertEqual((ep01.address, ep01.max_packet_size, ep01.interval), (0x01, 392, 4))
        self.assertEqual((ep82.address, ep82.max_packet_size, ep82.interval), (0x82, 196, 4))
        eps3 = {ep.address: ep for ep in if3.alt(0).endpoints}  # type: ignore[union-attr]
        self.assertEqual(eps3[0x84].max_packet_size, 64)
        self.assertEqual(eps3[0x03].max_packet_size, 64)
        self.assertEqual(eps3[0x84].interval, 6)

        # Serving GET_DESCRIPTOR.
        self.assertEqual(desc.serve_get_descriptor(0x01), data["device_descriptor"])
        self.assertEqual(desc.serve_get_descriptor(0x02), data["configuration_descriptor"])
        self.assertEqual(
            desc.serve_get_descriptor(0x22, 0, interface=3),
            data["hid_report_descriptor"],
        )
        self.assertIsNone(desc.serve_get_descriptor(0x22, 0, interface=0))
        self.assertIsNone(desc.serve_get_descriptor(0x0F))  # BOS -> stall
        self.assertEqual(
            desc.serve_get_descriptor(0x21, 0, interface=3),
            bytes.fromhex("092111010001222101"),
        )

        # Strings: UTF-16LE USB string descriptors with real values.
        descriptors = desc.string_descriptors(data)
        self.assertEqual(descriptors[0], b"\x04\x03\x09\x04")
        self.assertEqual(descriptors[1][:2], bytes([len(descriptors[1]), 0x03]))
        self.assertEqual(
            descriptors[1][2:].decode("utf-16le"),
            "Sony Interactive Entertainment",
        )
        self.assertEqual(
            descriptors[2][2:].decode("utf-16le"),
            "DualSense Wireless Controller",
        )
        self.assertEqual(descriptors[3], b"\x02\x03")
        self.assertEqual(desc.serve_get_descriptor(0x03, 1), descriptors[1])
        self.assertEqual(desc.serve_get_descriptor(0x03, 2), descriptors[2])
        self.assertEqual(desc.serve_get_descriptor(0x03, 3), descriptors[3])
        self.assertIsNone(desc.serve_get_descriptor(0x03, 4))
        named = desc.strings(data)
        self.assertEqual(named["manufacturer"], descriptors[1])
        self.assertEqual(named["product"], descriptors[2])
        self.assertEqual(named["serial"], descriptors[3])

    def test_capture_fallback_without_sysfs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "no-usb"
            empty.mkdir()
            data = desc.capture_real(
                sysfs_root=empty, hid_root=empty, fallback=True
            )
        saved = desc.load_descriptors()
        self.assertEqual(data["device_descriptor"], saved["device_descriptor"])
        self.assertEqual(
            data["configuration_descriptor"], saved["configuration_descriptor"]
        )
        self.assertEqual(
            data["hid_report_descriptor"], saved["hid_report_descriptor"]
        )

    def test_truncated_configuration_descriptor_and_fallback(self) -> None:
        saved = desc.load_descriptors()
        device = saved["device_descriptor"]
        with self.assertRaises(ValueError):
            desc._extract_configuration_descriptor(device + b"\x09\x02")
        with self.assertRaises(ValueError):
            desc._extract_configuration_descriptor(device + b"\x09\x02\x09")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "usb"
            devdir = root / "1-1"
            devdir.mkdir(parents=True)
            (devdir / "idVendor").write_text("054c\n")
            (devdir / "idProduct").write_text("0ce6\n")
            (devdir / "descriptors").write_bytes(device + b"\x09\x02")
            hid_root = Path(tmp) / "hid"
            hid_root.mkdir()
            data = desc.capture_real(
                sysfs_root=root, hid_root=hid_root, fallback=True
            )
            self.assertEqual(data["configuration_descriptor"],
                             saved["configuration_descriptor"])
            with self.assertRaises(ValueError):
                desc.capture_real(
                    sysfs_root=root, hid_root=hid_root, fallback=False
                )

    def test_capture_fallback_on_invalid_descriptor_layout(self) -> None:
        saved = desc.load_descriptors()
        device = saved["device_descriptor"]
        bad_config = bytes.fromhex("090209000001008032")  # 9-byte header only
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "usb"
            devdir = root / "1-1"
            devdir.mkdir(parents=True)
            (devdir / "idVendor").write_text("054c\n")
            (devdir / "idProduct").write_text("0ce6\n")
            (devdir / "descriptors").write_bytes(device + bad_config)
            hid_dir = Path(tmp) / "hid" / "0003:054c:0ce6.0001"
            hid_dir.mkdir(parents=True)
            (hid_dir / "report_descriptor").write_bytes(
                saved["hid_report_descriptor"]
            )
            data = desc.capture_real(
                sysfs_root=root, hid_root=Path(tmp) / "hid", fallback=True
            )
            self.assertEqual(data["configuration_descriptor"],
                             saved["configuration_descriptor"])

    def test_usb_string_descriptor_length_boundary(self) -> None:
        text = "a" * 126
        encoded = desc.usb_string_descriptor(text)
        self.assertEqual(len(encoded), 254)
        self.assertEqual(encoded[0], 254)
        self.assertEqual(encoded[1], 0x03)
        self.assertEqual(encoded[2:].decode("utf-16le"), text)
        with self.assertRaises(ValueError) as ctx:
            desc.usb_string_descriptor("a" * 127)
        self.assertIn("126", str(ctx.exception))
        # Non-BMP characters occupy two UTF-16 code units (4 bytes).
        emoji = desc.usb_string_descriptor("\U0001f600" * 63)
        self.assertEqual(len(emoji), 254)
        with self.assertRaises(ValueError):
            desc.usb_string_descriptor("\U0001f600" * 64)


class ProtocolTests(unittest.TestCase):
    def test_op_roundtrips(self) -> None:
        req = proto.encode_op_req_devlist()
        header = proto.decode_op_req_devlist(req)
        self.assertEqual(header.version, 0x0111)
        self.assertEqual(header.code, proto.OP_REQ_DEVLIST)

        device = proto.UsbipDevice()
        self.assertEqual(device.idVendor, 0x054C)
        self.assertEqual(device.idProduct, 0x0CE6)
        self.assertEqual(device.bNumInterfaces, 4)
        self.assertEqual(
            device.interfaces,
            (
                (1, 1, 0),
                (1, 2, 0),
                (1, 2, 0),
                (3, 0, 0),
            ),
        )
        rep = proto.encode_op_rep_devlist([device])
        self.assertEqual(len(rep), 12 + 312 + 4 * 4)
        status, devices = proto.decode_op_rep_devlist(rep)
        self.assertEqual(status, 0)
        self.assertEqual(len(devices), 1)
        decoded = devices[0]
        self.assertEqual(decoded.path, device.path)
        self.assertEqual(decoded.busid, "1-1")
        self.assertEqual(decoded.busnum, 1)
        self.assertEqual(decoded.devnum, 2)
        self.assertEqual(decoded.speed, 3)
        self.assertEqual(decoded.idVendor, 0x054C)
        self.assertEqual(decoded.idProduct, 0x0CE6)
        self.assertEqual(decoded.bcdDevice, 0x0100)
        self.assertEqual(decoded.interfaces, device.interfaces)
        self.assertEqual(device.devid, proto.DEFAULT_DEVID)
        self.assertEqual(vhci.DEVID, proto.DEFAULT_DEVID)

        import_req = proto.encode_op_req_import("1-1")
        self.assertEqual(len(import_req), 40)
        _h, busid = proto.decode_op_req_import(import_req)
        self.assertEqual(busid, "1-1")

        import_rep = proto.encode_op_rep_import(device)
        self.assertEqual(len(import_rep), 8 + 312)
        status, imported = proto.decode_op_rep_import(import_rep)
        self.assertEqual(status, 0)
        self.assertIsNotNone(imported)
        self.assertEqual(imported.busid, "1-1")
        self.assertEqual(imported.idVendor, 0x054C)
        # OP_REP_IMPORT does not append interface descriptors.
        self.assertEqual(imported.interfaces, ())

        fail_rep = proto.encode_op_rep_import(None)
        status, imported = proto.decode_op_rep_import(fail_rep)
        self.assertEqual(status, 1)
        self.assertIsNone(imported)

    def test_submit_and_ret_roundtrips(self) -> None:
        setup = bytes.fromhex("8006000100001200")
        header = proto.encode_submit_header(
            0x12345678,
            proto.USBIP_DIR_IN,
            0,
            setup,
            transfer_buffer_length=18,
            devid=proto.DEFAULT_DEVID,
        )
        self.assertEqual(len(header), 48)
        self.assertEqual(header[:4], b"\x00\x00\x00\x01")
        parsed = proto.decode_submit_header(header)
        self.assertEqual(parsed.seqnum, 0x12345678)
        self.assertEqual(parsed.devid, 0x00010002)
        self.assertEqual(parsed.direction, proto.USBIP_DIR_IN)
        self.assertEqual(parsed.ep, 0)
        self.assertEqual(parsed.transfer_buffer_length, 18)
        self.assertEqual(parsed.number_of_packets, -1)
        self.assertEqual(parsed.setup, setup)

        out_data = bytes(range(64))
        packet = proto.encode_cmd_submit(
            7, proto.USBIP_DIR_OUT, 3, out_data=out_data
        )
        self.assertEqual(len(packet), 48 + 64)
        decoded = proto.decode_cmd_submit(packet)
        self.assertEqual(decoded.header.direction, proto.USBIP_DIR_OUT)
        self.assertEqual(decoded.header.ep, 3)
        self.assertEqual(decoded.header.transfer_buffer_length, 64)
        self.assertEqual(decoded.data, out_data)
        self.assertEqual(decoded.iso_packets, [])

        iso = [
            proto.IsoPacket(offset=i * 48, length=48) for i in range(8)
        ]
        audio = bytes((i * 7) & 0xFF for i in range(384))
        iso_packet = proto.encode_cmd_submit(
            9,
            proto.USBIP_DIR_OUT,
            1,
            out_data=audio,
            iso_packets=iso,
            number_of_packets=8,
            start_frame=123,
            interval=1,
        )
        self.assertEqual(len(iso_packet), 48 + 384 + 8 * 16)
        decoded_iso = proto.decode_cmd_submit(iso_packet)
        self.assertEqual(decoded_iso.data, audio)
        self.assertEqual(decoded_iso.header.number_of_packets, 8)
        self.assertEqual(decoded_iso.header.start_frame, 123)
        self.assertEqual(decoded_iso.iso_packets, iso)

        ret = proto.encode_ret_submit(
            11, 0, 5, payload=b"hello"
        )
        self.assertEqual(len(ret), 48 + 5)
        r = proto.decode_ret_submit(ret)
        self.assertEqual(r.seqnum, 11)
        self.assertEqual(r.status, 0)
        self.assertEqual(r.actual_length, 5)
        self.assertEqual(r.payload, b"hello")
        self.assertFalse(r.is_iso)

        stall = proto.encode_ret_submit(12, proto.STATUS_STALL, 0)
        r = proto.decode_ret_submit(stall, payload_length=0)
        self.assertEqual(r.status, -32)
        self.assertEqual(r.actual_length, 0)
        self.assertEqual(r.payload, b"")

        iso_reply = [
            proto.IsoPacket(offset=i * 24, length=24, actual_length=24)
            for i in range(8)
        ]
        mic = bytes((0x80 + i) & 0xFF for i in range(192))
        ret_iso = proto.encode_ret_submit(
            13,
            0,
            192,
            start_frame=5,
            number_of_packets=8,
            payload=mic,
            iso_packets=iso_reply,
        )
        self.assertEqual(len(ret_iso), 48 + 192 + 8 * 16)
        r_iso = proto.decode_ret_submit(ret_iso)
        self.assertEqual(r_iso.status, 0)
        self.assertEqual(r_iso.actual_length, 192)
        self.assertEqual(r_iso.payload, mic)
        self.assertEqual(r_iso.iso_packets, iso_reply)

        unlink = proto.encode_cmd_unlink(100, 7)
        self.assertEqual(len(unlink), 48)
        self.assertEqual(proto.decode_cmd_unlink(unlink), (100, 7))
        ret_unlink = proto.encode_ret_unlink(101, 0)
        self.assertEqual(len(ret_unlink), 48)
        self.assertEqual(proto.decode_ret_unlink(ret_unlink), (101, 0))

    def test_decode_submit_header_rejects_invalid_direction(self) -> None:
        for direction in (2, 3, 0xFFFFFFFF):
            header = proto.encode_submit_header(
                1, direction, 0, transfer_buffer_length=0
            )
            with self.assertRaises(ValueError):
                proto.decode_submit_header(header)

    def test_encode_cmd_submit_strict_consistency(self) -> None:
        with self.assertRaises(ValueError):
            proto.encode_cmd_submit(
                1, proto.USBIP_DIR_OUT, 3, out_data=b"",
                transfer_buffer_length=4,
            )
        with self.assertRaises(ValueError):
            proto.encode_cmd_submit(
                1, proto.USBIP_DIR_OUT, 3, out_data=b"abc",
                transfer_buffer_length=2,
            )
        with self.assertRaises(ValueError):
            proto.encode_cmd_submit(
                1, proto.USBIP_DIR_IN, 0, out_data=b"x"
            )
        with self.assertRaises(ValueError):
            proto.encode_cmd_submit(
                1, proto.USBIP_DIR_IN, 0, out_data=b"x",
                transfer_buffer_length=1,
            )
        with self.assertRaises(ValueError):
            proto.encode_cmd_submit(
                1, proto.USBIP_DIR_IN, 0, transfer_buffer_length=-1
            )
        iso = [proto.IsoPacket(0, 48), proto.IsoPacket(48, 48)]
        with self.assertRaises(ValueError):
            proto.encode_cmd_submit(
                1, proto.USBIP_DIR_OUT, 1, out_data=bytes(96),
                iso_packets=iso, number_of_packets=3,
            )
        with self.assertRaises(ValueError):
            proto.encode_cmd_submit(
                1, proto.USBIP_DIR_OUT, 1, out_data=b"",
                iso_packets=iso, number_of_packets=0,
            )
        with self.assertRaises(ValueError):
            proto.encode_cmd_submit(
                1, proto.USBIP_DIR_OUT, 1, out_data=bytes(96),
                number_of_packets=proto.USBIP_MAX_ISO_PACKETS + 1,
            )

        # Auto-derivation paths still work.
        in_packet = proto.encode_cmd_submit(
            2, proto.USBIP_DIR_IN, 0, transfer_buffer_length=8
        )
        decoded = proto.decode_cmd_submit(in_packet)
        self.assertEqual(decoded.header.direction, proto.USBIP_DIR_IN)
        self.assertEqual(decoded.header.transfer_buffer_length, 8)
        self.assertEqual(decoded.data, b"")
        auto_iso = proto.encode_cmd_submit(
            3, proto.USBIP_DIR_OUT, 1, out_data=bytes(96), iso_packets=iso
        )
        decoded_iso = proto.decode_cmd_submit(auto_iso)
        self.assertEqual(decoded_iso.header.number_of_packets, 2)
        self.assertEqual(decoded_iso.iso_packets, iso)

    def test_non_iso_zero_packets_supported(self) -> None:
        self.assertTrue(proto.is_non_iso(0))
        self.assertTrue(proto.is_non_iso(-1))
        self.assertTrue(proto.is_non_iso(0xFFFFFFFF))
        self.assertFalse(proto.is_non_iso(1))

        header = proto.decode_submit_header(proto.encode_submit_header(
            5, proto.USBIP_DIR_IN, 0, number_of_packets=0
        ))
        self.assertEqual(header.number_of_packets, 0)
        self.assertFalse(header.is_iso)

        packet = proto.encode_cmd_submit(
            5, proto.USBIP_DIR_IN, 0, transfer_buffer_length=1,
            number_of_packets=0,
        )
        decoded = proto.decode_cmd_submit(packet)
        self.assertEqual(decoded.header.number_of_packets, 0)
        self.assertEqual(decoded.iso_packets, [])

        ret = proto.decode_ret_submit(proto.encode_ret_submit(
            5, 0, 0, number_of_packets=0
        ))
        self.assertEqual(ret.number_of_packets, 0)
        self.assertFalse(ret.is_iso)

    def test_decode_length_boundaries(self) -> None:
        out_packet = proto.encode_cmd_submit(
            1, proto.USBIP_DIR_OUT, 3, out_data=b"abcd"
        )
        with self.assertRaises(ValueError):
            proto.decode_cmd_submit(out_packet[:-1])
        iso = [proto.IsoPacket(i * 24, 24) for i in range(2)]
        iso_packet = proto.encode_cmd_submit(
            2, proto.USBIP_DIR_IN, 2, iso_packets=iso
        )
        with self.assertRaises(ValueError):
            proto.decode_cmd_submit(iso_packet[:-1])
        with self.assertRaises(ValueError):
            proto.decode_cmd_submit(iso_packet[:proto.HEADER_SIZE])
        # Invalid negative number_of_packets other than the -1 sentinel.
        bad_header = proto.encode_submit_header(
            3, proto.USBIP_DIR_IN, 0, number_of_packets=-2
        )
        with self.assertRaises(ValueError):
            proto.decode_submit_header(bad_header)
        with self.assertRaises(ValueError):
            proto.decode_ret_submit(
                struct.pack(">IIIIIiiiiiII", proto.RET_SUBMIT, 1, 0, 0, 0,
                            0, 0, 0, -2, 0, 0, 0)
            )
        with self.assertRaises(ValueError):
            proto.decode_cmd_unlink(b"\x00" * 16)


class ServerTests(UsbipTestBase):
    def test_control_zero_length_and_direction_validation(self) -> None:
        sock = self.open_import()
        # GET_DESCRIPTOR with either wLength or transfer_buffer_length zero.
        setup = self.setup(0x80, 0x06, 0x0100, 0, 18)
        ret = self.submit(
            sock, 1, proto.USBIP_DIR_IN, 0, setup=setup, transfer_length=0
        )
        self.assertEqual(
            (ret.status, ret.actual_length, ret.payload), (0, 0, b"")
        )
        setup = self.setup(0x80, 0x06, 0x0100, 0, 0)
        ret = self.submit(
            sock, 2, proto.USBIP_DIR_IN, 0, setup=setup, transfer_length=18
        )
        self.assertEqual(
            (ret.status, ret.actual_length, ret.payload), (0, 0, b"")
        )

        # HID GET_REPORT with either length zero.
        self.backend.feature_get[0x05] = bytes([0x05]) + bytes(40)
        setup = self.setup(0xA1, 0x01, 0x0305, 3, 64)
        ret = self.submit(
            sock, 3, proto.USBIP_DIR_IN, 0, setup=setup, transfer_length=0
        )
        self.assertEqual(
            (ret.status, ret.actual_length, ret.payload), (0, 0, b"")
        )
        setup = self.setup(0xA1, 0x01, 0x0305, 3, 0)
        ret = self.submit(
            sock, 4, proto.USBIP_DIR_IN, 0, setup=setup, transfer_length=64
        )
        self.assertEqual(
            (ret.status, ret.actual_length, ret.payload), (0, 0, b"")
        )

        # setup direction bit must agree with CMD_SUBMIT direction.
        setup_in = self.setup(0x80, 0x06, 0x0100, 0, 18)
        ret = self.submit(
            sock, 5, proto.USBIP_DIR_OUT, 0, setup=setup_in,
            out_data=b"", transfer_length=0,
        )
        self.assertEqual((ret.status, ret.actual_length), (-32, 0))
        setup_out = self.setup(0x00, 0x09, 1, 0, 0)
        ret = self.submit(
            sock, 6, proto.USBIP_DIR_IN, 0, setup=setup_out,
            transfer_length=0,
        )
        self.assertEqual((ret.status, ret.actual_length), (-32, 0))
        setup_in_data = self.setup(0x80, 0x06, 0x0100, 0, 8)
        ret = self.submit(
            sock, 7, proto.USBIP_DIR_OUT, 0, setup=setup_in_data,
            out_data=b"\x00" * 8, transfer_length=8,
        )
        self.assertEqual((ret.status, ret.actual_length), (-32, 0))

        # The connection stays usable after rejected control requests.
        ret = self.control_in(sock, 8, 0x80, 0x06, 0x0100, 0, 18)
        self.assertEqual(ret.status, 0)
        self.assertEqual(len(ret.payload), 18)

    def test_live_devlist_and_import(self) -> None:
        sock = socket.create_connection(("127.0.0.1", self.server.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(proto.encode_op_req_devlist())
        # 8 header + 4 count + 312 device + 4 interfaces * 4 bytes
        reply = recv_exact(sock, 12 + 312 + 16)
        status, devices = proto.decode_op_rep_devlist(reply)
        self.assertEqual(status, 0)
        self.assertEqual(len(devices), 1)
        device = devices[0]
        self.assertEqual(device.path, f"/sys/devices/platform/dualsense-linux/usb1/1-1")
        self.assertEqual(device.busid, "1-1")
        self.assertEqual(device.busnum, 1)
        self.assertEqual(device.devnum, 2)
        self.assertEqual(device.devid, proto.DEFAULT_DEVID)
        self.assertEqual(self.server.device.devid, proto.DEFAULT_DEVID)
        self.assertEqual(device.speed, 3)
        self.assertEqual(device.idVendor, 0x054C)
        self.assertEqual(device.idProduct, 0x0CE6)
        self.assertEqual(device.bcdDevice, 0x0100)
        self.assertEqual(device.bNumInterfaces, 4)
        self.assertEqual(
            device.interfaces,
            (proto.UsbipInterface(1, 1, 0), proto.UsbipInterface(1, 2, 0),
             proto.UsbipInterface(1, 2, 0), proto.UsbipInterface(3, 0, 0)),
        )

        # Wrong busid -> IMPORT failure status (1), no device entry.
        bad = socket.create_connection(("127.0.0.1", self.server.port), timeout=5)
        self.addCleanup(bad.close)
        bad.sendall(proto.encode_op_req_import("9-9"))
        status, device = proto.decode_op_rep_import(recv_exact(bad, 8))
        self.assertNotEqual(status, 0)
        self.assertIsNone(device)

        # Right busid -> server enters the URB loop.
        import_sock = self.open_import("1-1")
        ret = self.control_in(
            import_sock, 1, 0x80, 0x06, 0x0100, 0, 18
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(len(ret.payload), 18)

    def test_control_descriptors_and_standard_requests(self) -> None:
        sock = self.open_import()
        data = desc.load_descriptors()
        seq = 0

        def next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        # Device descriptor, full and truncated to 8 bytes.
        ret = self.control_in(sock, next_seq(), 0x80, 0x06, 0x0100, 0, 18)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 18)
        self.assertEqual(ret.payload, data["device_descriptor"])
        ret = self.control_in(sock, next_seq(), 0x80, 0x06, 0x0100, 0, 8)
        self.assertEqual(ret.payload, data["device_descriptor"][:8])

        # Configuration descriptor set.
        ret = self.control_in(sock, next_seq(), 0x80, 0x06, 0x0200, 0, 227)
        self.assertEqual(ret.payload, data["configuration_descriptor"])
        ret = self.control_in(sock, next_seq(), 0x80, 0x06, 0x0200, 0, 9)
        self.assertEqual(ret.payload, data["configuration_descriptor"][:9])

        # Strings 0..3.
        strings = desc.string_descriptors(data)
        for idx in range(4):
            ret = self.control_in(
                sock, next_seq(), 0x80, 0x06, (0x03 << 8) | idx, 0x0409, 255
            )
            self.assertEqual(ret.status, 0)
            self.assertEqual(ret.payload, strings[idx])

        # BOS -> stall.
        ret = self.control_in(sock, next_seq(), 0x80, 0x06, 0x0F00, 0, 12)
        self.assertEqual(ret.status, -32)
        self.assertEqual(ret.payload, b"")

        # HID report descriptor, both standard interface and HID class forms.
        ret = self.control_in(sock, next_seq(), 0x81, 0x06, 0x2200, 3, 289)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, data["hid_report_descriptor"])
        ret = self.control_in(sock, next_seq(), 0x81, 0x06, 0x2200, 3, 289)
        self.assertEqual(ret.payload, data["hid_report_descriptor"])
        ret = self.control_in(sock, next_seq(), 0x81, 0x06, 0x2100, 3, 9)
        self.assertEqual(ret.payload, bytes.fromhex("092111010001222101"))

        # SET_CONFIGURATION / GET_CONFIGURATION.
        ret = self.control_out(sock, next_seq(), 0x00, 0x09, 1, 0)
        self.assertEqual(ret.status, 0)
        ret = self.control_in(sock, next_seq(), 0x80, 0x08, 0, 0, 1)
        self.assertEqual(ret.payload, b"\x01")

        # SET_INTERFACE / GET_INTERFACE for alt 0/1.
        ret = self.control_out(sock, next_seq(), 0x01, 0x0B, 1, 1)
        self.assertEqual(ret.status, 0)
        ret = self.control_in(sock, next_seq(), 0x81, 0x0A, 0, 1, 1)
        self.assertEqual(ret.payload, b"\x01")
        ret = self.control_out(sock, next_seq(), 0x01, 0x0B, 1, 2)
        self.assertEqual(ret.status, 0)
        ret = self.control_in(sock, next_seq(), 0x81, 0x0A, 0, 2, 1)
        self.assertEqual(ret.payload, b"\x01")
        # Invalid alternate stalls; alt 0 is valid.
        ret = self.control_out(sock, next_seq(), 0x01, 0x0B, 2, 1)
        self.assertEqual(ret.status, -32)
        ret = self.control_out(sock, next_seq(), 0x01, 0x0B, 0, 1)
        self.assertEqual(ret.status, 0)
        ret = self.control_in(sock, next_seq(), 0x81, 0x0A, 0, 1, 1)
        self.assertEqual(ret.payload, b"\x00")

        # GET_STATUS, SET_ADDRESS, CLEAR_FEATURE, SET_FEATURE.
        ret = self.control_in(sock, next_seq(), 0x80, 0x00, 0, 0, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(len(ret.payload), 2)
        ret = self.control_out(sock, next_seq(), 0x00, 0x05, 5, 0)
        self.assertEqual(ret.status, 0)
        ret = self.control_out(sock, next_seq(), 0x00, 0x01, 1, 0)
        self.assertEqual(ret.status, 0)
        ret = self.control_out(sock, next_seq(), 0x00, 0x03, 1, 0)
        self.assertEqual(ret.status, 0)
        # Unknown standard request stalls.
        ret = self.control_in(sock, next_seq(), 0x80, 0x07, 0, 0, 1)
        self.assertEqual(ret.status, -32)

    def test_hid_endpoints_and_feature_reports(self) -> None:
        sock = self.open_import()
        out_report = bytes([0x02]) + bytes(range(63))
        ret = self.submit(
            sock,
            1,
            proto.USBIP_DIR_OUT,
            0x03,
            out_data=out_report,
            transfer_length=64,
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 64)
        self.assertEqual(ret.payload, b"")
        self.assertEqual(self.backend.hid_out, [out_report])

        in_report = bytes([0x01]) + bytes(range(63))
        self.backend.hid_in_queue.append(in_report)
        ret = self.submit(
            sock, 2, proto.USBIP_DIR_IN, 0x04, transfer_length=64
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 64)
        self.assertEqual(ret.payload, in_report)
        # No queued report -> zero-length success, never hang.
        ret = self.submit(
            sock, 3, proto.USBIP_DIR_IN, 0x04, transfer_length=64
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 0)
        self.assertEqual(ret.payload, b"")
        # Truncation to transfer length.
        self.backend.hid_in_queue.append(bytes(range(100)))
        ret = self.submit(
            sock, 4, proto.USBIP_DIR_IN, 0x04, transfer_length=64
        )
        self.assertEqual(ret.actual_length, 64)
        self.assertEqual(ret.payload, bytes(range(64)))

        # Feature reports 0x05 (calibration), 0x09 (pairing), 0x20 (firmware).
        for report_id in (0x05, 0x09, 0x20):
            feature = bytes([report_id]) + bytes(
                (report_id + i) & 0xFF for i in range(63)
            )
            self.backend.feature_get[report_id] = feature
            ret = self.control_in(
                sock,
                10 + report_id,
                0xA1,
                0x01,
                (0x03 << 8) | report_id,
                3,
                64,
            )
            self.assertEqual(ret.status, 0)
            self.assertEqual(ret.payload, feature)

        # Missing feature GET fallback -> stall.
        ret = self.control_in(sock, 60, 0xA1, 0x01, 0x0305, 3, 64)
        self.backend.feature_get.clear()
        ret = self.control_in(sock, 61, 0xA1, 0x01, 0x0305, 3, 64)
        self.assertEqual(ret.status, -32)

        # SET_REPORT feature accepted when backend returns True.
        feature = bytes([0x05]) + bytes(range(63))
        self.backend.feature_set_ok.add(0x05)
        ret = self.control_out(sock, 70, 0x21, 0x09, 0x0305, 3, feature)
        self.assertEqual(ret.status, 0)
        self.assertEqual(self.backend.feature_set_calls[-1], (0x05, feature))
        # Unsupported SET_REPORT -> stall.
        ret = self.control_out(sock, 71, 0x21, 0x09, 0x0309, 3, feature)
        self.assertEqual(ret.status, -32)

    def test_iso_endpoints_and_uac_audio_control(self) -> None:
        sock = self.open_import()

        # ISO OUT: 4ch S16LE, 48 frames = 384 bytes over 8 iso packets.
        audio_out = bytes((i * 13) & 0xFF for i in range(384))
        iso_out_packets = [
            proto.IsoPacket(offset=i * 48, length=48) for i in range(8)
        ]
        ret = self.submit(
            sock,
            1,
            proto.USBIP_DIR_OUT,
            0x01,
            out_data=audio_out,
            transfer_length=384,
            iso_packets=iso_out_packets,
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 384)
        self.assertEqual(ret.payload, b"")
        self.assertEqual(len(ret.iso_packets), 8)
        for sent, got in zip(iso_out_packets, ret.iso_packets):
            self.assertEqual(got.offset, sent.offset)
            self.assertEqual(got.length, 48)
            self.assertEqual(got.actual_length, 48)
            self.assertEqual(got.status, 0)
        self.assertEqual(self.backend.iso_out, [audio_out])

        # ISO IN: 2ch S16LE, 192 bytes over 8 iso packets.
        mic = bytes((0x80 + i) & 0xFF for i in range(192))
        self.backend.iso_in_fill = lambda _max_bytes: mic
        iso_in_packets = [
            proto.IsoPacket(offset=i * 24, length=24) for i in range(8)
        ]
        ret = self.submit(
            sock,
            2,
            proto.USBIP_DIR_IN,
            0x02,
            transfer_length=192,
            iso_packets=iso_in_packets,
            start_frame=42,
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 192)
        self.assertEqual(ret.payload, mic)
        self.assertEqual(ret.start_frame, 42)
        self.assertEqual(self.backend.iso_in_requests[-1], 192)
        self.assertEqual(len(ret.iso_packets), 8)
        for sent, got in zip(iso_in_packets, ret.iso_packets):
            self.assertEqual(got.offset, sent.offset)
            self.assertEqual(got.length, 24)
            self.assertEqual(got.actual_length, 24)
            self.assertEqual(got.status, 0)

        # Default fill returns silence of requested length.
        self.backend.iso_in_fill = None
        ret = self.submit(
            sock,
            3,
            proto.USBIP_DIR_IN,
            0x02,
            transfer_length=192,
            iso_packets=iso_in_packets,
        )
        self.assertEqual(ret.payload, bytes(192))

        # UAC1 SET_CUR / GET_CUR mute on FU2 master channel.
        ret = self.control_out(sock, 4, 0x21, 0x01, 0x0100, 0x0200, b"\x01")
        self.assertEqual(ret.status, 0)
        self.assertEqual(self.backend.audio_calls[-1], (2, 1, 0, 1))
        ret = self.control_in(sock, 5, 0xA1, 0x81, 0x0100, 0x0200, 1)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, b"\x01")
        self.assertEqual(self.backend.audio_calls[-1], (2, 1, 0, 1))

        # Volume on FU5 (signed Q8.8 dB).
        volume = -1280
        raw_volume = volume.to_bytes(2, "little", signed=True)
        ret = self.control_out(
            sock, 6, 0x21, 0x01, 0x0200, 0x0500, raw_volume
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(self.backend.audio_calls[-1], (5, 2, 0, volume))
        ret = self.control_in(sock, 7, 0xA1, 0x81, 0x0200, 0x0500, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, raw_volume)
        self.assertEqual(self.backend.audio_calls[-1], (5, 2, 0, volume))

        # Volume range queries for FU2: -25600..0, step 0x0100.
        ret = self.control_in(sock, 8, 0xA1, 0x82, 0x0200, 0x0200, 2)
        self.assertEqual(ret.payload, (-25600).to_bytes(2, "little", signed=True))
        ret = self.control_in(sock, 9, 0xA1, 0x83, 0x0200, 0x0200, 2)
        self.assertEqual(ret.payload, (0).to_bytes(2, "little", signed=True))
        ret = self.control_in(sock, 10, 0xA1, 0x84, 0x0200, 0x0200, 2)
        self.assertEqual(ret.payload, (256).to_bytes(2, "little", signed=True))

        # Unknown UAC unit/selector/request -> stall.
        ret = self.control_out(sock, 11, 0x21, 0x01, 0x0100, 0x0300, b"\x01")
        self.assertEqual(ret.status, -32)
        ret = self.control_out(sock, 12, 0x21, 0x01, 0x0300, 0x0200, b"\x00")
        self.assertEqual(ret.status, -32)
        ret = self.control_in(sock, 13, 0xA1, 0x42, 0x0100, 0x0200, 1)
        self.assertEqual(ret.status, -32)

    def test_alt_setting_reset_on_set_configuration_and_disconnect(self) -> None:
        sock = self.open_import()
        ret = self.control_out(sock, 1, 0x01, 0x0B, 1, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(self.backend.alt_calls[-1], (2, 1))
        # SET_CONFIGURATION resets alt settings and turns the mic off.
        ret = self.control_out(sock, 2, 0x00, 0x09, 1, 0)
        self.assertEqual(ret.status, 0)
        self.assertEqual(self.backend.alt_calls[-1], (2, 0))
        # Client disconnect while IF2 alt1 is active also turns the mic off.
        ret = self.control_out(sock, 3, 0x01, 0x0B, 1, 2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(self.backend.alt_calls[-1], (2, 1))
        before = len(self.backend.alt_calls)
        sock.close()
        deadline = time.time() + 2.0
        while time.time() < deadline and len(self.backend.alt_calls) <= before:
            time.sleep(0.01)
        self.assertGreater(len(self.backend.alt_calls), before)
        self.assertEqual(self.backend.alt_calls[-1], (2, 0))

    def test_second_import_rejected_and_first_session_usable(self) -> None:
        sock1 = self.open_import()
        sock2 = socket.create_connection(("127.0.0.1", self.server.port), timeout=5)
        self.addCleanup(sock2.close)
        sock2.sendall(proto.encode_op_req_import("1-1"))
        header = recv_exact(sock2, 8)
        status, device = proto.decode_op_rep_import(header)
        self.assertNotEqual(status, 0)
        self.assertIsNone(device)

        ret = self.control_in(sock1, 1, 0x80, 0x06, 0x0100, 0, 18)
        self.assertEqual(ret.status, 0)
        self.assertEqual(len(ret.payload), 18)

        sock1.close()
        self.assertTrue(wait_until(lambda: self.server._active_session is None))
        sock3 = self.open_import()
        ret = self.control_in(sock3, 2, 0x80, 0x06, 0x0100, 0, 18)
        self.assertEqual(ret.status, 0)

    def test_concurrent_imports_only_one_succeeds(self) -> None:
        barrier = threading.Barrier(2)
        results: list[tuple[int, socket.socket]] = []
        errors: list[BaseException] = []

        def worker() -> None:
            sock = socket.create_connection(
                ("127.0.0.1", self.server.port), timeout=5
            )
            try:
                barrier.wait(timeout=2.0)
                sock.sendall(proto.encode_op_req_import("1-1"))
                header = recv_exact(sock, 8)
                version, code, status = proto.decode_op_header(header)
                if version != proto.USBIP_VERSION:
                    raise AssertionError(f"bad version {version}")
                if code != proto.OP_REP_IMPORT:
                    raise AssertionError(f"bad code {code}")
                if status == 0:
                    body = recv_exact(sock, 312)
                    status2, device = proto.decode_op_rep_import(header + body)
                    if status2 != 0 or device is None:
                        raise AssertionError("successful reply without device")
                results.append((status, sock))
            except BaseException as exc:
                errors.append(exc)
                try:
                    sock.close()
                except OSError:
                    pass

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)
        try:
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 2)
            self.assertEqual(sum(1 for status, _ in results if status == 0), 1)
            self.assertNotEqual(
                sorted(status for status, _ in results), [0, 0]
            )
            for _status, sock in results:
                sock.close()
            self.assertTrue(wait_until(lambda: not self.server._clients))
        finally:
            for _status, sock in results:
                try:
                    sock.close()
                except OSError:
                    pass

    def test_invalid_submit_direction_closes_connection(self) -> None:
        sock = self.open_import()
        header = proto.encode_submit_header(
            9, 2, 0, transfer_buffer_length=4
        )
        sock.sendall(header)
        sock.settimeout(1.0)
        try:
            data = sock.recv(1)
        except ConnectionResetError:
            data = b""
        self.assertEqual(data, b"")

    def test_uac_sampling_frequency_endpoint_recipient(self) -> None:
        sock = self.open_import()
        freq = (48000).to_bytes(3, "little")
        seq = 0

        def next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        for index in (0x01, 0x82):
            ret = self.control_out(
                sock, next_seq(), 0x22, 0x01, 0x0100, index, freq
            )
            self.assertEqual(ret.status, 0)
            ret = self.control_in(
                sock, next_seq(), 0xA2, 0x81, 0x0100, index, 3
            )
            self.assertEqual(ret.status, 0)
            self.assertEqual(ret.payload, freq)

        # Interface-recipient sampling-frequency requests still work.
        ret = self.control_out(sock, next_seq(), 0x21, 0x01, 0x0100, 0x02, freq)
        self.assertEqual(ret.status, 0)
        ret = self.control_in(sock, next_seq(), 0xA1, 0x81, 0x0100, 0x02, 3)
        self.assertEqual(ret.payload, freq)

        # SET_CUR must carry exactly 3 bytes.
        ret = self.control_out(
            sock, next_seq(), 0x22, 0x01, 0x0100, 0x82, freq[:2]
        )
        self.assertEqual(ret.status, -32)
        setup = self.setup(0x22, 0x01, 0x0100, 0x82, 3)
        ret = self.submit(
            sock, next_seq(), proto.USBIP_DIR_OUT, 0,
            setup=setup, out_data=freq[:2], transfer_length=2,
        )
        self.assertEqual(ret.status, -32)
        # Non-audio endpoint recipient stalls.
        ret = self.control_in(
            sock, next_seq(), 0xA2, 0x81, 0x0100, 0x84, 3
        )
        self.assertEqual(ret.status, -32)

    def test_unlink_and_unknown_endpoint(self) -> None:
        sock = self.open_import()
        sock.sendall(proto.encode_cmd_unlink(77, 1))
        reply = recv_exact(sock, 48)
        # Unknown/already-completed URBs are acknowledged with status 0.
        self.assertEqual(proto.decode_ret_unlink(reply), (77, proto.STATUS_OK))

        ret = self.submit(
            sock, 78, proto.USBIP_DIR_IN, 0x07, transfer_length=8
        )
        self.assertEqual(ret.status, -32)
        self.assertEqual(ret.actual_length, 0)


class ServerResourceTests(UsbipTestBase):
    def test_bind_failure_closes_socket_without_resource_warning(self) -> None:
        holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        port = holder.getsockname()[1]
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                server = UsbipServer(RecordingBackend(), host="127.0.0.1",
                                     port=port)
                with self.assertRaises(OSError):
                    server.start()
                gc.collect()
            resource = [w for w in caught
                        if issubclass(w.category, ResourceWarning)]
            self.assertEqual([str(w.message) for w in resource], [])
        finally:
            holder.close()

    def test_start_failure_after_accept_thread_rolls_back(self) -> None:
        server = UsbipServer(RecordingBackend(), host="127.0.0.1", port=0)
        orig_start = threading.Thread.start
        failed = {"port": None}

        def flaky_start(thread):
            if thread.name == "ds5-usbip-pacer" and failed["port"] is None:
                failed["port"] = server.port
                raise RuntimeError("pacer start failed")
            return orig_start(thread)

        with mock.patch.object(threading.Thread, "start", flaky_start):
            with self.assertRaises(RuntimeError):
                server.start()
        self.assertGreater(failed["port"], 0)
        self.assertIsNone(server._listen_sock)
        self.assertIsNone(server._accept_thread)
        self.assertIsNone(server._pacer)
        self.assertEqual(server._lifecycle_state, "stopped")
        self.assertEqual(server.port, 0)
        # The listening socket from the failed start is closed.
        with self.assertRaises(OSError):
            probe = socket.create_connection(
                ("127.0.0.1", failed["port"]), timeout=0.5
            )
            probe.close()
        # A subsequent start works normally.
        server.start()
        try:
            self.assertGreater(server.port, 0)
            sock = socket.create_connection(
                ("127.0.0.1", server.port), timeout=2
            )
            try:
                sock.sendall(proto.encode_op_req_devlist())
                reply = recv_exact(sock, 12 + 312 + 16)
                status, devices = proto.decode_op_rep_devlist(reply)
                self.assertEqual(status, 0)
                self.assertEqual(len(devices), 1)
            finally:
                sock.close()
        finally:
            server.stop()

    def test_stop_joins_pacer_and_clears_queue_for_restart(self) -> None:
        server = UsbipServer(RecordingBackend(), host="127.0.0.1", port=0)
        server.start()
        try:
            pacer = server._pacer
            self.assertIsNotNone(pacer)
            self.assertTrue(pacer.is_alive())
            with server._pace_cv:
                heapq.heappush(
                    server._pace_heap,
                    [time.monotonic() + 10.0, 999, None, 1, b"reply"],
                )
                server._pace_cv.notify_all()
            server.stop()
            self.assertIsNone(server._pacer)
            self.assertFalse(pacer.is_alive())
            self.assertEqual(server._pace_heap, [])
            server.start()
            new_pacer = server._pacer
            self.assertIsNotNone(new_pacer)
            self.assertIsNot(new_pacer, pacer)
            self.assertTrue(new_pacer.is_alive())
        finally:
            server.stop()


class ServerHostTests(unittest.TestCase):
    def test_non_loopback_hosts_are_rejected(self) -> None:
        for host in ("0.0.0.0", "::", "192.168.1.10", "10.0.0.1"):
            with self.subTest(host=host):
                with self.assertRaises(ValueError) as ctx:
                    UsbipServer(RecordingBackend(), host=host, port=0)
                self.assertIn("loopback", str(ctx.exception))

    def test_host_mutated_to_non_loopback_is_rejected_at_start(self) -> None:
        server = UsbipServer(RecordingBackend(), host="127.0.0.1", port=0)
        try:
            server.host = "0.0.0.0"
            with self.assertRaises(ValueError):
                server.start()
        finally:
            server.stop()

    def test_loopback_hosts_are_accepted_and_localhost_binds(self) -> None:
        for host in ("127.0.0.1", "127.0.0.2", "localhost", "::1", "[::1]"):
            with self.subTest(host=host):
                server = UsbipServer(RecordingBackend(), host=host, port=0)
                self.assertTrue(server._bind_host)
                server.stop()

        server = UsbipServer(RecordingBackend(), host="localhost", port=0)
        server.start()
        try:
            self.assertGreater(server.port, 0)
            sock = socket.create_connection(
                ("127.0.0.1", server.port), timeout=2
            )
            sock.close()
        finally:
            server.stop()

        if socket.has_ipv6:
            v6 = UsbipServer(RecordingBackend(), host="::1", port=0)
            try:
                v6.start()
            except OSError:
                pass
            else:
                try:
                    sock6 = socket.create_connection(
                        ("::1", v6.port), timeout=2
                    )
                    sock6.close()
                finally:
                    v6.stop()

    def test_cli_rejects_non_loopback_host(self) -> None:
        import contextlib
        import io

        stderr = io.StringIO()
        with self.assertRaises(SystemExit) as ctx:
            with contextlib.redirect_stderr(stderr):
                server_module.main(["--host", "0.0.0.0", "--port", "0"])
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertIn("loopback", stderr.getvalue())


class ServerRobustnessTests(UsbipTestBase):
    def _open_import_on(self, server: UsbipServer, busid: str = "1-1"):
        sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(proto.encode_op_req_import(busid))
        header = recv_exact(sock, 8)
        version, code, status = proto.decode_op_header(header)
        self.assertEqual((version, code, status),
                         (proto.USBIP_VERSION, proto.OP_REP_IMPORT, 0))
        body = recv_exact(sock, 312)
        status2, device = proto.decode_op_rep_import(header + body)
        self.assertEqual(status2, 0)
        self.assertIsNotNone(device)
        return sock

    def test_iso_in_lengths_clamped_to_transfer_buffer(self) -> None:
        backend = ChunkBackend(chunks=[b"A" * 100, b"B" * 100, b"C" * 100])
        self.server.backend = backend
        sock = self.open_import()
        iso = [proto.IsoPacket(i * 100, 100) for i in range(3)]
        ret = self.submit(
            sock, 1, proto.USBIP_DIR_IN, 0x02,
            transfer_length=150, iso_packets=iso,
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 150)
        self.assertEqual(ret.payload, b"A" * 100 + b"B" * 50)
        self.assertEqual(backend.chunk_calls[-1], [100, 50, 0])
        self.assertEqual(sum(p.length for p in ret.iso_packets), 150)
        self.assertEqual(
            [p.actual_length for p in ret.iso_packets], [100, 50, 0]
        )

        # The fill_iso_in fallback path follows the same transfer budget.
        fallback = RecordingBackend()
        fallback.iso_in_fill = bytes(range(256)) * 2
        self.server.backend = fallback
        ret = self.submit(
            sock, 2, proto.USBIP_DIR_IN, 0x02,
            transfer_length=150, iso_packets=iso,
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 150)
        self.assertEqual(len(ret.payload), 150)
        self.assertEqual(sum(p.length for p in ret.iso_packets), 150)
        self.assertEqual(
            sum(p.actual_length for p in ret.iso_packets), 150
        )

        # Zero transfer buffer yields no data even when packets request some.
        ret = self.submit(
            sock, 3, proto.USBIP_DIR_IN, 0x02,
            transfer_length=0, iso_packets=iso,
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 0)
        self.assertEqual(ret.payload, b"")
        self.assertEqual([p.length for p in ret.iso_packets], [0, 0, 0])
        self.assertEqual(
            [p.actual_length for p in ret.iso_packets], [0, 0, 0]
        )

    def test_iso_oversized_transfer_is_rejected_with_stall(self) -> None:
        sock = self.open_import()
        iso = [proto.IsoPacket(0, 24), proto.IsoPacket(24, 24)]
        ret = self.submit(
            sock, 1, proto.USBIP_DIR_IN, 0x02,
            transfer_length=server_module.ISO_MAX_TRANSFER + 1,
            iso_packets=iso,
        )
        self.assertEqual(ret.status, -32)
        self.assertEqual(ret.actual_length, 0)
        self.assertEqual(len(ret.iso_packets), 2)
        self.assertTrue(all(
            p.status == -32 and p.actual_length == 0
            for p in ret.iso_packets
        ))
        self.assertEqual(self.backend.iso_in_requests, [])
        # Rejection does not tear down the session.
        ret = self.control_in(sock, 2, 0x80, 0x06, 0x0100, 0, 18)
        self.assertEqual(ret.status, 0)

    def test_iso_in_chunks_are_normalized(self) -> None:
        backend = ChunkBackend(
            chunks=[b"abc", object(), None, "text", 123, bytearray(b"ok")]
        )
        self.server.backend = backend
        sock = self.open_import()
        iso = [proto.IsoPacket(i * 24, 24) for i in range(8)]
        ret = self.submit(
            sock, 1, proto.USBIP_DIR_IN, 0x02,
            transfer_length=192, iso_packets=iso,
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 5)
        self.assertEqual(len(ret.iso_packets), 8)
        self.assertEqual([p.actual_length for p in ret.iso_packets],
                         [3, 0, 0, 0, 0, 2, 0, 0])
        self.assertEqual(backend.chunk_calls, [[24] * 8])
        # A non-iterable chunks value must not tear down the connection.
        backend.chunks = 123
        ret = self.submit(
            sock, 2, proto.USBIP_DIR_IN, 0x02,
            transfer_length=192, iso_packets=iso,
        )
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.actual_length, 0)
        self.assertEqual(len(ret.iso_packets), 8)
        self.assertTrue(all(p.actual_length == 0 for p in ret.iso_packets))
        # The connection is still usable afterwards.
        ret = self.control_in(sock, 3, 0x80, 0x06, 0x0100, 0, 18)
        self.assertEqual(ret.status, 0)

    def test_stop_timeout_old_client_cannot_pollute_restart(self) -> None:
        backend = BlockingIsoOutBackend()
        server = UsbipServer(backend, host="127.0.0.1", port=0)
        server.start()
        self.addCleanup(server.stop)
        self.addCleanup(backend.iso_out_release.set)
        sock = self._open_import_on(server)
        iso = [proto.IsoPacket(i * 48, 48) for i in range(8)]
        packet = proto.encode_cmd_submit(
            1, proto.USBIP_DIR_OUT, 1, b"\x00" * 8, bytes(384), iso,
            transfer_buffer_length=384, start_frame=0,
            number_of_packets=8,
        )
        sock.sendall(packet)
        self.assertTrue(backend.iso_out_entered.wait(2.0))
        with server._clients_lock:
            old_threads = list(server._client_threads)
            old_clients = list(server._clients)
        server.stop()
        self.assertTrue(any(t.is_alive() for t in old_threads))
        try:
            server.start()
            self.assertFalse(server._enqueue_iso(
                old_clients[0], (1, 0), 8, 99, b"stale", 0))
            backend.iso_out_release.set()
            self.assertTrue(wait_until(
                lambda: not any(t.is_alive() for t in old_threads)
            ))
            self.assertEqual(server._pace_heap, [])
            self.assertEqual(server._pace_entries, {})
            self.assertEqual(server._pace_by_key, {})
            self.assertEqual(server._iso_clock, {})
            self.assertEqual(server._iso_frames, {})
            sock2 = self._open_import_on(server)
            ret = self.control_in(sock2, 1, 0x80, 0x06, 0x0100, 0, 18)
            self.assertEqual(ret.status, 0)
            self.assertEqual(len(ret.payload), 18)
        finally:
            backend.iso_out_release.set()
            server.stop()

    def test_backend_exception_logged_and_control_requests_stall(self) -> None:
        backend = FailingBackend({
            "on_alt_setting", "on_hid_out", "on_audio_control",
            "get_audio_control", "set_feature_report", "get_feature_report",
            "take_hid_in",
        })
        self.server.backend = backend
        sock = self.open_import()
        out_report = bytes([0x02]) + bytes(63)

        with self.assertLogs("ds5.usbip.server", level="WARNING") as logged:
            ret = self.control_out(sock, 1, 0x01, 0x0B, 1, 2)
            self.assertEqual(ret.status, -32)
            self.assertIn("on_alt_setting", self.server.last_error or "")
            self.assertFalse(backend.alt_calls)

            ret = self.submit(
                sock, 2, proto.USBIP_DIR_OUT, 0x03,
                out_data=out_report, transfer_length=64,
            )
            self.assertEqual(ret.status, -32)
            self.assertEqual(ret.actual_length, 0)
            self.assertIn("on_hid_out", self.server.last_error or "")

            ret = self.control_out(
                sock, 3, 0x21, 0x09, 0x0200, 3, out_report
            )
            self.assertEqual(ret.status, -32)
            self.assertIn("on_hid_out", self.server.last_error or "")

            ret = self.control_out(
                sock, 4, 0x21, 0x01, 0x0100, 0x0200, b"\x01"
            )
            self.assertEqual(ret.status, -32)
            self.assertIn("on_audio_control", self.server.last_error or "")

            ret = self.control_in(
                sock, 5, 0xA1, 0x81, 0x0100, 0x0200, 1
            )
            self.assertEqual(ret.status, -32)
            self.assertIn("get_audio_control", self.server.last_error or "")

            feature = bytes([0x05]) + bytes(63)
            ret = self.control_out(
                sock, 6, 0x21, 0x09, 0x0305, 3, feature
            )
            self.assertEqual(ret.status, -32)
            self.assertIn("set_feature_report", self.server.last_error or "")

            ret = self.control_in(
                sock, 7, 0xA1, 0x01, 0x0305, 3, 64
            )
            self.assertEqual(ret.status, -32)
            self.assertIn("get_feature_report", self.server.last_error or "")

            ret = self.submit(
                sock, 8, proto.USBIP_DIR_IN, 0x04, transfer_length=64
            )
            self.assertEqual(ret.status, -32)
            self.assertEqual(ret.actual_length, 0)
            self.assertIn("take_hid_in", self.server.last_error or "")

        self.assertTrue(any("backend.on_hid_out failed" in line
                            for line in logged.output))
        # Returning None is still a successful callback (not an exception).
        self.server.backend = RecordingBackend()
        ret = self.control_out(sock, 9, 0x01, 0x0B, 1, 2)
        self.assertEqual(ret.status, 0)

    def test_non_control_backend_errors_are_visible(self) -> None:
        backend = FailingBackend({"submit_iso_out"})
        self.server.backend = backend
        sock = self.open_import()
        with self.assertLogs("ds5.usbip.server", level="WARNING"):
            ret = self.submit(
                sock, 1, proto.USBIP_DIR_OUT, 0x01,
                out_data=bytes(384), transfer_length=384,
                iso_packets=[proto.IsoPacket(i * 48, 48) for i in range(8)],
            )
            self.assertEqual(ret.status, 0)
            self.assertIn("submit_iso_out", self.server.last_error or "")
        backend2 = ChunkBackend(error=RuntimeError("chunk boom"))
        self.server.backend = backend2
        with self.assertLogs("ds5.usbip.server", level="WARNING"):
            ret = self.submit(
                sock, 2, proto.USBIP_DIR_IN, 0x02,
                transfer_length=192,
                iso_packets=[proto.IsoPacket(i * 24, 24) for i in range(8)],
            )
            self.assertEqual(ret.status, 0)
            self.assertEqual(ret.actual_length, 192)
            self.assertIn("fill_iso_in_packets", self.server.last_error or "")

    def test_connection_limit_closes_extra_clients(self) -> None:
        server = UsbipServer(
            RecordingBackend(), host="127.0.0.1", port=0, max_clients=2
        )
        server.start()
        self.addCleanup(server.stop)
        socks = []
        try:
            for _ in range(2):
                sock = socket.create_connection(
                    ("127.0.0.1", server.port), timeout=5
                )
                socks.append(sock)
            self.assertTrue(wait_until(lambda: len(server._clients) == 2))
            extra = socket.create_connection(
                ("127.0.0.1", server.port), timeout=5
            )
            extra.settimeout(1.0)
            try:
                data = extra.recv(1)
            except (ConnectionResetError, OSError):
                data = b""
            finally:
                extra.close()
            self.assertEqual(data, b"")

            socks.pop().close()
            self.assertTrue(wait_until(lambda: len(server._clients) < 2))
            sock = socket.create_connection(
                ("127.0.0.1", server.port), timeout=5
            )
            socks.append(sock)
            sock.sendall(proto.encode_op_req_devlist())
            reply = recv_exact(sock, 12 + 312 + 16)
            status, devices = proto.decode_op_rep_devlist(reply)
            self.assertEqual(status, 0)
            self.assertEqual(len(devices), 1)
        finally:
            for sock in socks:
                try:
                    sock.close()
                except OSError:
                    pass

    def test_client_read_timeout_cleans_up_connection(self) -> None:
        server = UsbipServer(
            RecordingBackend(), host="127.0.0.1", port=0, client_timeout=0.1
        )
        server.start()
        self.addCleanup(server.stop)
        sock = self._open_import_on(server)
        # Idle imported session times out and is cleaned up.
        self.assertTrue(wait_until(lambda: not server._clients, timeout=2.0))
        self.assertTrue(wait_until(lambda: server._active_session is None))
        self.assertTrue(wait_until(lambda: not server._client_threads))
        self.assertEqual(server._send_locks, {})
        self.assertEqual(server._iso_clock, {})
        self.assertEqual(server._pace_heap, [])
        try:
            sock.recv(1)
        except OSError:
            pass

        # Connecting and sending nothing also times out cleanly.
        idle = socket.create_connection(("127.0.0.1", server.port), timeout=5)
        self.addCleanup(idle.close)
        idle.settimeout(2.0)
        try:
            self.assertEqual(idle.recv(1), b"")
        except ConnectionResetError:
            pass
        self.assertTrue(wait_until(lambda: not server._clients, timeout=2.0))
        self.assertTrue(wait_until(lambda: not server._client_threads))
        self.assertEqual(server.last_error, None)

    def test_disconnect_cleans_pacing_state_and_reconnect_works(self) -> None:
        sock = self.open_import()
        iso = [proto.IsoPacket(i * 24, 24) for i in range(8)]
        ret = self.submit(
            sock, 1, proto.USBIP_DIR_IN, 0x02,
            transfer_length=192, iso_packets=iso, start_frame=5,
        )
        self.assertEqual(ret.status, 0)
        with self.server._pace_cv:
            clock_keys = list(self.server._iso_clock)
        self.assertTrue(clock_keys)
        with self.server._clients_lock:
            server_clients = list(self.server._clients)
        self.assertTrue(
            all(any(key[0] is server_client
                    for server_client in server_clients)
                for key in clock_keys)
        )

        sock.close()
        self.assertTrue(wait_until(lambda: not self.server._clients))
        self.assertTrue(wait_until(lambda: not self.server._client_threads))
        self.assertEqual(self.server._send_locks, {})
        self.assertEqual(self.server._send_lock_users, {})
        self.assertEqual(self.server._iso_clock, {})
        self.assertEqual(self.server._iso_frames, {})
        self.assertEqual(self.server._pace_heap, [])
        self.assertEqual(self.server._pace_entries, {})
        self.assertEqual(self.server._pace_by_key, {})

        sock2 = self.open_import()
        ret = self.control_in(sock2, 2, 0x80, 0x06, 0x0100, 0, 18)
        self.assertEqual(ret.status, 0)


class IsoPacingTests(UsbipTestBase):
    @staticmethod
    def _iso_out(seq, n_packets, start_frame=0):
        payload = bytes(n_packets * 48)
        iso = [proto.IsoPacket(i * 48, 48) for i in range(n_packets)]
        return proto.encode_cmd_submit(
            seq, proto.USBIP_DIR_OUT, 1, b"\x00" * 8, payload, iso,
            transfer_buffer_length=len(payload), start_frame=start_frame,
            number_of_packets=n_packets)

    def test_iso_urb_is_not_delayed_by_full_packet_duration(self):
        sock = self.open_import()
        t0 = time.monotonic()
        ret = self.submit(
            sock, 1, proto.USBIP_DIR_OUT, 1, out_data=bytes(16 * 48),
            transfer_length=16 * 48,
            iso_packets=[proto.IsoPacket(i * 48, 48) for i in range(16)])
        elapsed = time.monotonic() - t0
        self.assertEqual(ret.status, 0)
        self.assertEqual(len(ret.iso_packets), 16)
        # A 16 ms batch must not hold the URB loop for a long delay.
        self.assertLess(elapsed, 0.2)

    def test_late_iso_urb_does_not_add_packet_duration_again(self):
        sock = self.open_import()
        ret = self.submit(
            sock, 1, proto.USBIP_DIR_OUT, 1, out_data=bytes(8 * 48),
            transfer_length=8 * 48,
            iso_packets=[proto.IsoPacket(i * 48, 48) for i in range(8)])
        self.assertEqual(ret.status, 0)
        time.sleep(0.015)
        t0 = time.monotonic()
        ret = self.submit(
            sock, 2, proto.USBIP_DIR_OUT, 1, out_data=bytes(8 * 48),
            transfer_length=8 * 48,
            iso_packets=[proto.IsoPacket(i * 48, 48) for i in range(8)])
        elapsed = time.monotonic() - t0
        self.assertEqual(ret.status, 0)
        self.assertLess(elapsed, 0.2)

    def test_pending_iso_cancel_returns_true_and_removes_entry(self):
        server = UsbipServer(RecordingBackend(), host="127.0.0.1", port=0)
        client = object()
        server._enqueue_iso(client, (1, 0), 8, 5, b"reply", 0)
        self.assertTrue(server._cancel_iso(client, 5))
        self.assertEqual(server._pace_heap, [])
        self.assertFalse(server._cancel_iso(client, 5))

    def test_unlink_while_pacer_sending_waits_for_ret_submit(self):
        sock = self.open_import()
        server = self.server
        orig_send = server._send
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        self.addCleanup(setattr, server, "_send", orig_send)

        def blocking_send(client, data):
            if threading.current_thread().name == "ds5-usbip-pacer" \
                    and not entered.is_set():
                entered.set()
                release.wait(2.0)
            return orig_send(client, data)

        server._send = blocking_send
        iso = [proto.IsoPacket(i * 48, 48) for i in range(8)]
        packet = proto.encode_cmd_submit(
            1, proto.USBIP_DIR_OUT, 1, b"\x00" * 8, bytes(384), iso,
            transfer_buffer_length=384, start_frame=0,
            number_of_packets=8,
        )
        sock.sendall(packet)
        self.assertTrue(entered.wait(1.0))
        sock.sendall(proto.encode_cmd_unlink(99, 1))
        # The pacer is inside send: RET_UNLINK must wait for RET_SUBMIT.
        sock.settimeout(0.1)
        with self.assertRaises(socket.timeout):
            sock.recv(1)
        sock.settimeout(5.0)
        release.set()
        ret = recv_ret_submit(sock, proto.USBIP_DIR_OUT)
        self.assertEqual(ret.seqnum, 1)
        self.assertEqual(ret.status, 0)
        self.assertEqual(len(ret.iso_packets), 8)
        unlink = recv_exact(sock, proto.HEADER_SIZE)
        self.assertEqual(
            proto.decode_ret_unlink(unlink), (99, proto.STATUS_OK)
        )

    def test_iso_replies_keep_rhythm_without_bursting(self):
        sock = self.open_import()
        for seq in (1, 2):
            sock.sendall(self._iso_out(seq, 8))
        for _ in range(2):
            ret = recv_ret_submit(sock, proto.USBIP_DIR_OUT)
            self.assertEqual(ret.status, 0)

        # Verify pacing offsets deterministically instead of comparing
        # client wall-clock receive times: when the pacer thread is delayed
        # on a busy CI runner, multiple due replies can be flushed in one
        # burst and make a real-time lower bound flaky.
        server = UsbipServer(RecordingBackend(), host="127.0.0.1", port=0)
        server._lifecycle_state = "running"
        server._run_token = object()
        client = object()
        ep_key = (0x01, proto.USBIP_DIR_OUT)
        with mock.patch.object(
                server_module, "time",
                mock.Mock(monotonic=mock.Mock(return_value=1000.0))):
            for seq in (1, 2):
                self.assertTrue(server._enqueue_iso(
                    client, ep_key, 8, seq, b"reply",
                    run_token=server._run_token))
        dues = sorted(float(item[0]) for item in server._pace_heap)
        self.assertAlmostEqual(
            dues[1] - dues[0], 8 * server.ISO_FRAME_SECONDS, places=6)

    def test_pacing_queue_bounds_reject_with_stall_and_cleanup(self):
        server = self.server
        server.iso_pace_max_per_endpoint = 2
        server.iso_pace_max_global = 4
        orig_send = server._send
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        self.addCleanup(setattr, server, "_send", orig_send)

        def blocking_send(client, data):
            if threading.current_thread().name == "ds5-usbip-pacer" \
                    and not entered.is_set():
                entered.set()
                release.wait(2.0)
            return orig_send(client, data)

        server._send = blocking_send
        sock = self.open_import()

        def active_entries():
            with server._pace_cv:
                return len(server._pace_entries)

        sock.sendall(self._iso_out(1, 8))
        self.assertTrue(entered.wait(1.0))
        sock.sendall(self._iso_out(2, 8))
        self.assertTrue(wait_until(lambda: active_entries() == 2))
        sock.sendall(self._iso_out(3, 8))
        stall = recv_ret_submit(sock, proto.USBIP_DIR_OUT)
        self.assertEqual(stall.seqnum, 3)
        self.assertEqual(stall.status, -32)
        self.assertEqual(stall.actual_length, 0)
        self.assertEqual(len(stall.iso_packets), 8)
        self.assertTrue(all(p.status == -32 for p in stall.iso_packets))
        self.assertGreaterEqual(server.iso_pace_rejected, 1)

        release.set()
        replies = [
            recv_ret_submit(sock, proto.USBIP_DIR_OUT) for _ in range(2)
        ]
        self.assertEqual([r.seqnum for r in replies], [1, 2])
        self.assertTrue(all(r.status == 0 for r in replies))

        sock.close()
        self.assertTrue(wait_until(lambda: not server._clients))
        self.assertTrue(wait_until(lambda: not server._client_threads))
        self.assertEqual(server._pace_heap, [])
        self.assertEqual(server._pace_entries, {})
        self.assertEqual(server._pace_by_key, {})

    def test_pacing_queue_limits_by_endpoint_global_and_bytes(self):
        server = UsbipServer(
            RecordingBackend(), host="127.0.0.1", port=0,
            iso_pace_max_per_endpoint=2, iso_pace_max_global=3,
        )
        client = object()
        self.assertTrue(server._enqueue_iso(
            client, (1, 0), 1, 1, b"x" * 200, 0))
        self.assertTrue(server._enqueue_iso(
            client, (1, 0), 1, 2, b"x" * 200, 0))
        self.assertFalse(server._enqueue_iso(
            client, (1, 0), 1, 3, b"x" * 200, 0))
        self.assertTrue(server._enqueue_iso(
            client, (2, 0), 1, 4, b"x" * 200, 0))
        self.assertFalse(server._enqueue_iso(
            client, (2, 0), 1, 5, b"x" * 200, 0))

        small = UsbipServer(
            RecordingBackend(), host="127.0.0.1", port=0,
            iso_pace_max_per_endpoint=10, iso_pace_max_global=10,
            iso_pace_max_bytes_per_endpoint=500,
        )
        self.assertTrue(small._enqueue_iso(
            client, (1, 0), 1, 6, b"x" * 300, 0))
        self.assertFalse(small._enqueue_iso(
            client, (1, 0), 1, 7, b"x" * 300, 0))
        self.assertTrue(small._enqueue_iso(
            client, (2, 0), 1, 8, b"x" * 300, 0))

    def test_slow_client_send_does_not_block_other_clients(self):
        server = self.server
        orig_send = server._send
        slow = object()
        fast = object()
        entered = threading.Event()
        release = threading.Event()
        fast_sent = threading.Event()
        self.addCleanup(setattr, server, "_send", orig_send)
        self.addCleanup(release.set)

        def hooked_send(client, data):
            if client is slow:
                entered.set()
                release.wait(5.0)
                return
            if client is fast:
                fast_sent.set()
                return
            return orig_send(client, data)

        server._send = hooked_send
        self.assertTrue(server._enqueue_iso(
            slow, (1, 0), 8, 1, b"s" * 64, 0))
        self.assertTrue(entered.wait(1.0))
        self.assertTrue(server._enqueue_iso(
            fast, (1, 0), 8, 2, b"f" * 64, 0))
        self.assertTrue(fast_sent.wait(1.0))
        release.set()
        self.assertTrue(wait_until(
            lambda: not server._pace_entries and not server._pace_heap))

    def test_cancel_sending_timeout_detaches_entry(self):
        server = UsbipServer(RecordingBackend(), host="127.0.0.1", port=0)
        client = object()
        self.assertTrue(server._enqueue_iso(
            client, (1, 0), 8, 5, b"reply", 0))
        with server._pace_cv:
            token = server._pace_by_key[(client, 5)]
            entry = server._pace_entries[token]
            entry.state = "sending"
        with mock.patch.object(
            server_module.time, "monotonic", side_effect=[0.0, 10.0]
        ):
            self.assertFalse(server._cancel_iso(client, 5))
        self.assertEqual(entry.state, "removed")
        self.assertEqual(server._pace_entries, {})
        self.assertEqual(server._pace_by_key, {})
        self.assertEqual(server._pace_heap, [])

    def test_stop_clears_bounded_pacing_state(self):
        server = UsbipServer(RecordingBackend(), host="127.0.0.1", port=0)
        client = object()
        for index in range(3):
            self.assertTrue(server._enqueue_iso(
                client, (1, 0), 1, index + 1, b"reply", 0))
        self.assertEqual(len(server._pace_entries), 3)
        server.stop()
        self.assertEqual(server._pace_entries, {})
        self.assertEqual(server._pace_heap, [])
        self.assertEqual(server._pace_by_key, {})


class VhciTests(unittest.TestCase):
    def test_status_and_detach_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_text = (
                "hub port sta spd dev      sockfd local_busid\n"
                "hs  0000 004 000 00000000  000000 0-0\n"
                "hs  0001 006 003 00010002  000005 1-1\n"
                "ss  0008 004 000 00000000  000000 0-0\n"
            )
            (root / "status").write_text(status_text)
            (root / "detach").write_text("")
            self.assertEqual(vhci.status(root), status_text)
            entries = vhci.parse_status(status_text)
            self.assertEqual(len(entries), 3)
            self.assertEqual(entries[1].port, 1)
            self.assertEqual(entries[1].status, 6)
            self.assertEqual(entries[1].devid, 0x00010002)
            vhci.detach(1, vhci_root=root)
            self.assertEqual((root / "detach").read_text(), "1")

    def test_detach_by_busid_resolves_status_port_or_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "detach").write_text("")
            (root / "status").write_text(
                "hub port sta spd dev      sockfd local_busid\n"
                "hs  0000 004 000 00000000  000000 0-0\n"
                "hs  0003 006 003 00010002  000005 8-1\n"
            )
            vhci.detach("8-1", vhci_root=root)
            self.assertEqual((root / "detach").read_text(), "3")
            # The remote USB/IP busid is not the kernel's local virtual busid.
            with self.assertRaises(vhci.DetachError):
                vhci.detach("1-1", vhci_root=root)
            self.assertEqual((root / "detach").read_text(), "3")
            vhci.detach("3", vhci_root=root)
            with self.assertRaises(vhci.DetachError):
                vhci.detach("-1", vhci_root=root)
            with self.assertRaises(vhci.DetachError):
                vhci.detach(-1, vhci_root=root)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "detach").write_text("")
            with self.assertRaises(vhci.DetachError):
                vhci.detach("1-1", vhci_root=root)
            self.assertEqual((root / "detach").read_text(), "")

    def test_missing_vhci_gives_modprobe_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "vhci_hcd.0"
            with self.assertRaises(RuntimeError) as ctx:
                vhci.attach("1-1", vhci_root=missing)
            self.assertIn("sudo modprobe vhci-hcd", str(ctx.exception))

    def test_three_field_attach_resolves_port_from_post_attach_status(self):
        server = UsbipServer(RecordingBackend(), host="127.0.0.1", port=0)
        server.start()
        self.addCleanup(server.stop)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "attach").write_text("")
            (root / "detach").write_text("")
            (root / "status").write_text(
                "hub port sta spd dev      sockfd local_busid\n"
                "hs  0003 006 003 00010002 000005 8-1\n"
            )
            with mock.patch("ds5.usbip.vhci._find_free_port",
                            return_value=None):
                port = vhci.attach(
                    "1-1", host="127.0.0.1", port=server.port,
                    vhci_root=root,
                )
            self.assertEqual(port, 3)
            fields = (root / "attach").read_text().split()
            self.assertEqual(len(fields), 3)
            vhci.detach(port, vhci_root=root)
            self.assertEqual((root / "detach").read_text().strip(), "3")

    def test_attach_three_field_fallback_and_four_field_kernel_format(self) -> None:
        server = UsbipServer(RecordingBackend(), host="127.0.0.1", port=0)
        server.start()
        self.addCleanup(server.stop)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attach_file = root / "attach"
            attach_file.write_text("")
            port = vhci.attach(
                "1-1",
                host="127.0.0.1",
                port=server.port,
                vhci_root=root,
            )
            self.assertIsNone(port)
            fields = attach_file.read_text().split()
            self.assertEqual(len(fields), 3)
            self.assertGreater(int(fields[0]), 0)
            self.assertEqual(int(fields[1], 0), 0x00010002)
            self.assertEqual(fields[2], "2")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attach_file = root / "attach"
            attach_file.write_text("")
            (root / "status").write_text(
                "hub port sta spd dev      sockfd local_busid\n"
                "hs  0000 004 000 00000000  000000 0-0\n"
                "ss  0008 004 000 00000000  000000 0-0\n"
            )
            port = vhci.attach(
                "1-1",
                host="127.0.0.1",
                port=server.port,
                vhci_root=root,
            )
            self.assertEqual(port, 0)
            fields = attach_file.read_text().split()
            self.assertEqual(len(fields), 4)
            self.assertEqual(fields[0], "0")
            self.assertEqual(int(fields[2]), 0x00010002)
            self.assertEqual(fields[3], "3")


if __name__ == "__main__":
    unittest.main(verbosity=2)
