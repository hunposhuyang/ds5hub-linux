"""Unit tests for the Bluetooth -> virtual USB bridge backend (no root, no hardware)."""
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import bridge as bridge_mod  # noqa: E402
from ds5 import hidproto  # noqa: E402
from ds5.bridge import BridgeBackend, MIC_INPUT_GAIN  # noqa: E402
from ds5.usbip import protocol as proto  # noqa: E402
from ds5.usbip.server import UsbipServer  # noqa: E402

FEATS = {
    0x05: bytes.fromhex('05feff0000f2ff91226bddaf2251dd85225fdd1c021c020f0000000000000000000000000000000000000000'),
    0x09: bytes.fromhex('093f485c4b2fd40825001bf48545fde400000000'),
    0x20: bytes.fromhex('204a756c202034203230323531303a33383a343003000b00') + bytes(40),
}


class FakeBt:
    def __init__(self):
        self.writes = []
        self.features = dict(FEATS)
        self.reads = []
        self.lock = threading.Lock()
        self.closed = False
        self.uniq = 'd4:2f:4b:5c:48:3f'

    def write_report(self, data):
        with self.lock:
            self.writes.append(bytes(data))
        return len(data)

    def read_report(self, size=78, timeout_ms=50):
        with self.lock:
            if self.reads:
                return self.reads.pop(0)
        time.sleep(0.001)
        return None

    def get_feature(self, report_id, size=64):
        raw = self.features.get(report_id)
        if raw is None:
            raise OSError('no such feature')
        return raw[:size]

    def close(self):
        self.closed = True


def _recv_exact(sock, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise AssertionError('socket closed')
        buf += chunk
    return bytes(buf)


def _recv_ret_submit(sock, direction):
    header = _recv_exact(sock, proto.HEADER_SIZE)
    fields = struct.unpack('>IIIIIiiiiiII', header)
    assert fields[0] == proto.RET_SUBMIT, fields
    status, actual = fields[5], fields[6]
    payload = _recv_exact(sock, actual) if (direction == proto.USBIP_DIR_IN and status == 0 and actual > 0) else b''
    packets = fields[8]
    iso_count = 0 if proto.is_non_iso(packets) else packets
    iso = _recv_exact(sock, iso_count * proto.ISO_DESCRIPTOR_SIZE) if iso_count else b''
    return proto.decode_ret_submit(header + payload + iso, payload_length=len(payload))


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.bt = FakeBt()
        self.backend = BridgeBackend(self.bt)
        self.backend.start()
        self.server = UsbipServer(self.backend, host='127.0.0.1', port=0)
        self.server.start()
        self.addCleanup(self.server.stop)
        self.addCleanup(self.backend.stop_all)

    def open_import(self):
        sock = socket.create_connection(('127.0.0.1', self.server.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(proto.encode_op_req_import('1-1'))
        header = _recv_exact(sock, 8)
        version, code, status = proto.decode_op_header(header)
        self.assertEqual((version, code, status), (proto.USBIP_VERSION, proto.OP_REP_IMPORT, 0))
        body = _recv_exact(sock, 312)
        st, dev = proto.decode_op_rep_import(header + body)
        self.assertEqual(st, 0)
        self.assertEqual((dev.idVendor, dev.idProduct), (0x054c, 0x0ce6))
        self.assertEqual(dev.bNumInterfaces, 4)
        return sock

    def submit(self, sock, seq, direction, ep, setup=b'\x00' * 8, out_data=b'', length=None,
               iso_packets=None, start_frame=0):
        if length is None:
            length = len(out_data) if direction == proto.USBIP_DIR_OUT else 0
        n_pk = len(iso_packets) if iso_packets is not None else proto.NON_ISO_PACKETS
        pkt = proto.encode_cmd_submit(seq, direction, ep, setup, out_data, iso_packets,
                                      transfer_buffer_length=length, start_frame=start_frame,
                                      number_of_packets=n_pk)
        sock.sendall(pkt)
        return _recv_ret_submit(sock, direction)

    def test_hid_out_becomes_bt_31_with_crc(self):
        sock = self.open_import()
        common = bytearray(47)
        common[0] = 0x0C  # both triggers valid
        common[10:21] = bytes.fromhex('2505000000000000000000')
        common[21:32] = bytes.fromhex('2101000000000000000000')
        usb_out = bytearray(63)
        usb_out[0] = 0x02
        usb_out[1:48] = common
        self.submit(sock, 1, proto.USBIP_DIR_OUT, 3, out_data=bytes(usb_out))
        deadline = time.time() + 2
        while time.time() < deadline:
            with self.bt.lock:
                if any(len(w) == 78 and w[0] == 0x31 for w in self.bt.writes):
                    break
            time.sleep(0.01)
        with self.bt.lock:
            bt31 = [w for w in self.bt.writes if len(w) == 78 and w[0] == 0x31]
        self.assertTrue(bt31, 'no BT 0x31 report emitted')
        rep = bt31[-1]
        self.assertEqual(rep[2], 0x10)
        self.assertEqual(rep[3:50], bytes(common))
        self.assertEqual(rep[74:78], hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, bytearray(rep[:74]) + b'\x00' * 4))
        with self.backend.lock:
            self.assertGreaterEqual(self.backend.rx_usb_out, 1)

    def test_bt_input_translates_to_usb_01(self):
        # BT 0x31 input: [2..64] is the USB 0x01 body
        bt_in = bytearray(78)
        bt_in[0] = 0x31
        bt_in[1] = 0x01
        bt_in[2:65] = bytes(range(63))
        with self.bt.lock:
            self.bt.reads.append(bytes(bt_in))
        sock = self.open_import()
        deadline = time.time() + 2
        got = None
        while time.time() < deadline and got is None:
            ret = self.submit(sock, 1, proto.USBIP_DIR_IN, 0x84, length=64)
            if ret.actual_length:
                got = ret.payload if hasattr(ret, 'payload') else None
                if got is None:
                    got = self.backend.take_hid_in(64)
            time.sleep(0.01)
        self.assertIsNotNone(got, 'no HID input report')
        self.assertEqual(got[0], 0x01)
        self.assertEqual(got[1:64], bytes(range(63)))

    def test_feature_report_proxy_and_cache(self):
        self.assertEqual(self.backend.get_feature_report(0x05, 41)[0], 0x05)
        self.assertEqual(self.backend.get_feature_report(0x09, 20)[0], 0x09)
        self.assertEqual(self.backend.get_feature_report(0x20, 64)[0], 0x20)
        self.bt.features = {}
        self.assertEqual(self.backend.get_feature_report(0x05, 41)[0], 0x05)  # cached fallback

    def test_mic_only_streams_0x36_with_latest_common(self):
        common = bytearray(47)
        common[0] = 0x55
        common[5] = 0xAA
        usb_out = bytearray(63)
        usb_out[0] = 0x02
        usb_out[1:48] = common
        self.backend.on_hid_out(bytes(usb_out))
        self.backend.on_alt_setting(2, 1)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with self.bt.lock:
                found = [w for w in self.bt.writes
                         if len(w) == 398 and w[0] == 0x36]
            if len(found) >= 2 and bytes(found[-1][13:60]) == bytes(common):
                break
            time.sleep(0.01)
        with self.bt.lock:
            streams = [w for w in self.bt.writes if len(w) == 398 and w[0] == 0x36]
        self.assertGreaterEqual(len(streams), 2, 'no mic-only 0x36 stream packets')
        rep = streams[-1]
        self.assertEqual(rep[2:4], b'\x91\x07')
        self.assertTrue(rep[4] & 0x01, 'mic bit not set in 0x36 config block')
        self.assertEqual(rep[11:13], b'\x90\x3f')
        self.assertEqual(bytes(rep[13:60]), bytes(common))

    def test_feature_09_live_gets_mac_xor_and_local_fallback(self):
        live = self.backend.get_feature_report(0x09, 20)
        self.assertEqual(live[0], 0x09)
        self.assertEqual(live[6], FEATS[0x09][6] ^ 0x02)
        # Fresh backend (no live cache) with a different local BT MAC: live fails,
        # fallback must use the local MAC, not feature_cache.json's other machine.
        bt = FakeBt()
        bt.uniq = '11:22:33:44:55:66'
        bt.features = {}
        backend = BridgeBackend(bt)
        rep = backend.get_feature_report(0x09, 20)
        self.assertEqual(len(rep), 20)
        self.assertEqual(rep[0], 0x09)
        expected = bytes.fromhex('665544332211')
        expected = expected[:5] + bytes((expected[5] ^ 0x02,))
        self.assertEqual(rep[1:7], expected)
        self.assertEqual(backend.get_feature_report(0x09, 20), rep)

    def test_feature_05_fallback_is_local_neutral_not_cached_other_machine(self):
        bt = FakeBt()
        bt.features = {}
        backend = BridgeBackend(bt)
        rep = backend.get_feature_report(0x05, 41)
        self.assertEqual(len(rep), 41)
        self.assertEqual(rep[0], 0x05)
        self.assertNotEqual(rep, bytes.fromhex(
            '05feff0000f2ff91226bddaf2251dd85225fdd1c021c020f2005e0631f4cdfe91fe6df080000000000'))
        self.assertEqual(rep[1:], bytes(40))

    def test_set_feature_report_forwards_and_records_unsupported(self):
        class FakeBtSet(FakeBt):
            def __init__(self):
                super().__init__()
                self.set_calls = []

            def set_feature(self, report_id, data):
                self.set_calls.append((report_id, bytes(data)))
                return True

        bt = FakeBtSet()
        backend = BridgeBackend(bt)
        data = bytes([0x05]) + bytes(40)
        self.assertTrue(backend.set_feature_report(0x05, data))
        self.assertEqual(bt.set_calls, [(0x05, data)])

        bt2 = FakeBt()
        backend2 = BridgeBackend(bt2)
        self.assertFalse(backend2.set_feature_report(0x05, data))
        self.assertTrue(backend2.feature_error)

    def test_on_iso_out_uses_one_speaker_gain_snapshot(self):
        calls = []

        def varying_gain():
            calls.append(1)
            return 1.0 if len(calls) == 1 else 0.0

        class CaptureReservoir:
            def __init__(self):
                self.calls = []

            def feed(self, left, right):
                self.calls.append((np.array(left, copy=True),
                                   np.array(right, copy=True)))
                return []

        backend = BridgeBackend(self.bt)
        backend._speaker_gain = varying_gain
        backend.reservoir = CaptureReservoir()
        frames = np.zeros((8, 4), np.int16)
        frames[:, 0] = 10000
        frames[:, 1] = 10000
        backend.on_iso_out(frames.tobytes())
        self.assertEqual(len(calls), 1)
        left, right = backend.reservoir.calls[-1]
        self.assertEqual(int(np.max(np.abs(left))), 10000)
        self.assertEqual(int(np.max(np.abs(right))), 10000)

    def test_uac_volume_and_mute_affect_speaker_stream(self):
        class CaptureReservoir:
            def __init__(self):
                self.calls = []

            def feed(self, left, right):
                self.calls.append((np.array(left, copy=True), np.array(right, copy=True)))
                return []

        self.backend.reservoir = CaptureReservoir()
        frames = np.zeros((480, 4), np.int16)
        frames[:, 0] = 10000
        frames[:, 1] = -10000
        frames[:, 2] = 500
        frames[:, 3] = -500

        self.backend.on_iso_out(frames.tobytes())
        left, right = self.backend.reservoir.calls[-1]
        self.assertEqual(int(np.max(np.abs(left))), 10000)

        self.backend.on_audio_control(2, 1, 0, 1)  # mute
        self.assertEqual(self.backend.get_audio_control(2, 1, 0), 1)
        self.backend.on_iso_out(frames.tobytes())
        left, right = self.backend.reservoir.calls[-1]
        self.assertEqual(int(np.max(np.abs(left))), 0)
        self.assertEqual(int(np.max(np.abs(right))), 0)

        self.backend.on_audio_control(2, 1, 0, 0)
        self.backend.on_audio_control(2, 2, 0, -2560)  # -10 dB Q8.8
        self.assertEqual(self.backend.get_audio_control(2, 2, 0), -2560)
        self.backend.on_iso_out(frames.tobytes())
        left, right = self.backend.reservoir.calls[-1]
        peak = int(np.max(np.abs(left)))
        self.assertGreater(peak, 2500)
        self.assertLess(peak, 4000)

    def test_iso_out_produces_opus_and_haptics_stream(self):
        sock = self.open_import()
        t = np.arange(480) / 48000.0
        tone = (np.sin(2 * np.pi * 440 * t) * 12000).astype(np.int16)
        hap = (np.sin(2 * np.pi * 80 * t) * 4000).astype(np.int16)
        frames = np.zeros((480, 4), np.int16)
        frames[:, 0] = tone
        frames[:, 1] = tone
        frames[:, 2] = hap
        frames[:, 3] = hap
        processed = threading.Semaphore(0)
        original_on_iso_out = self.backend.on_iso_out

        def on_iso_out(data):
            original_on_iso_out(data)
            processed.release()

        self.backend.on_iso_out = on_iso_out
        for i in range(10):
            self.submit(sock, i + 1, proto.USBIP_DIR_OUT, 1, out_data=frames.tobytes())
            self.assertTrue(processed.acquire(timeout=2.0),
                            f'ISO OUT frame {i} was not processed')
        deadline = time.time() + 3
        while time.time() < deadline:
            if self.backend.opus_count >= 5 and self.backend.haptic_count >= 5:
                break
            time.sleep(0.02)
        self.assertGreaterEqual(self.backend.opus_count, 5)
        self.assertGreaterEqual(self.backend.haptic_count, 5)
        with self.bt.lock:
            streams = [w for w in self.bt.writes if len(w) == 398 and w[0] == 0x36]
        self.assertTrue(streams)
        rep = streams[-1]
        self.assertEqual(rep[394:398], hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, bytearray(rep[:394]) + b'\x00' * 4))

    def test_audio_control_request_does_not_crash(self):
        sock = self.open_import()
        # UAC1 SET_CUR on feature unit 2 (volume) via IF0
        setup = struct.pack('<BBHHH', 0x21, 0x01, 0x0200, 0x0200, 2)
        data = struct.pack('<h', -2000)
        ret = self.submit(sock, 1, proto.USBIP_DIR_OUT, 0, setup=setup, out_data=data)
        self.assertEqual(ret.status, 0)


    def test_audio_control_get_cur_reflects_set_cur(self):
        sock = self.open_import()
        setup = struct.pack('<BBHHH', 0x21, 0x01, 0x0100, 0x0200, 1)
        ret = self.submit(sock, 1, proto.USBIP_DIR_OUT, 0, setup=setup, out_data=b'\x01')
        self.assertEqual(ret.status, 0)
        self.assertEqual(self.backend.get_audio_control(2, 1, 0), 1)
        setup_get = struct.pack('<BBHHH', 0xA1, 0x81, 0x0100, 0x0200, 1)
        ret = self.submit(sock, 2, proto.USBIP_DIR_IN, 0, setup=setup_get, length=1)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, b'\x01')
        vol = -2560
        raw = vol.to_bytes(2, 'little', signed=True)
        setup_set = struct.pack('<BBHHH', 0x21, 0x01, 0x0200, 0x0200, 2)
        ret = self.submit(sock, 3, proto.USBIP_DIR_OUT, 0, setup=setup_set, out_data=raw)
        self.assertEqual(ret.status, 0)
        setup_get = struct.pack('<BBHHH', 0xA1, 0x81, 0x0200, 0x0200, 2)
        ret = self.submit(sock, 4, proto.USBIP_DIR_IN, 0, setup=setup_get, length=2)
        self.assertEqual(ret.status, 0)
        self.assertEqual(ret.payload, raw)
        self.assertEqual(self.backend.get_audio_control(2, 2, 0), vol)


class _BlockingIsoOutBackend(BridgeBackend):
    def __init__(self, bt):
        super().__init__(bt)
        self.entered = threading.Event()
        self.release = threading.Event()
        self.processed = []

    def on_iso_out(self, frames):
        self.entered.set()
        self.release.wait(2.0)
        self.processed.append(bytes(frames))


def _recv_reply(sock, info):
    header = _recv_exact(sock, proto.HEADER_SIZE)
    fields = struct.unpack('>IIIIIiiiiiII', header)
    seq, status, actual, packets = fields[1], fields[5], fields[6], fields[8]
    direction = info[seq][0]
    payload = _recv_exact(sock, actual) if (
        direction == proto.USBIP_DIR_IN and status == 0 and actual > 0) else b''
    iso_count = 0 if proto.is_non_iso(packets) else packets
    iso = _recv_exact(sock, iso_count * proto.ISO_DESCRIPTOR_SIZE) if iso_count else b''
    return proto.decode_ret_submit(header + payload + iso,
                                   payload_length=len(payload))


class BridgeLatencyTests(unittest.TestCase):
    def _open_import(self, server):
        sock = socket.create_connection(('127.0.0.1', server.port), timeout=5)
        sock.sendall(proto.encode_op_req_import('1-1'))
        header = _recv_exact(sock, 8)
        self.assertEqual(proto.decode_op_header(header)[1], proto.OP_REP_IMPORT)
        _recv_exact(sock, 312)
        return sock

    def test_slow_iso_out_does_not_block_hid_in(self):
        bt = FakeBt()
        backend = _BlockingIsoOutBackend(bt)
        report = bytearray(78)
        report[0] = 0x31
        report[1] = 0x01
        report[2:65] = bytes(range(63))
        with bt.lock:
            bt.reads.append(bytes(report))
        backend.start()
        server = UsbipServer(backend, host='127.0.0.1', port=0)
        server.start()
        sock = None
        try:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                with backend.lock:
                    if backend.rx_bt >= 1:
                        break
                time.sleep(0.005)
            sock = self._open_import(server)
            sock.settimeout(1.0)
            info = {1: (proto.USBIP_DIR_OUT, True),
                    2: (proto.USBIP_DIR_IN, False)}
            iso = [proto.IsoPacket(i * 48, 48) for i in range(8)]
            sock.sendall(proto.encode_cmd_submit(
                1, proto.USBIP_DIR_OUT, 1, b'\x00' * 8, bytes(384), iso,
                transfer_buffer_length=384, start_frame=0,
                number_of_packets=8))
            self.assertTrue(backend.entered.wait(1.0))
            t0 = time.monotonic()
            sock.sendall(proto.encode_cmd_submit(
                2, proto.USBIP_DIR_IN, 0x04, b'\x00' * 8, b'', None,
                transfer_buffer_length=64, start_frame=0,
                number_of_packets=proto.NON_ISO_PACKETS))
            got = None
            while time.monotonic() - t0 < 0.5:
                ret = _recv_reply(sock, info)
                if ret.seqnum == 2:
                    got = ret
                    break
            elapsed = time.monotonic() - t0
            self.assertIsNotNone(got, 'HID IN reply blocked behind ISO OUT')
            self.assertTrue(got.payload)
            self.assertEqual(got.payload[1:64], bytes(range(63)))
            self.assertLess(elapsed, 0.3)
            self.assertFalse(backend.release.is_set())
        finally:
            backend.release.set()
            if sock is not None:
                sock.close()
            server.stop()
            backend.stop_all()

    def test_iso_out_queue_is_bounded_ordered_and_counts_drops(self):
        backend = _BlockingIsoOutBackend(FakeBt())
        backend.start()
        try:
            limit = backend.ISO_OUT_QUEUE_MAX
            frames = [bytes([i]) * 16 for i in range(limit + 3)]
            backend.submit_iso_out(frames[0])
            self.assertTrue(backend.entered.wait(1.0))
            for frame in frames[1:]:
                backend.submit_iso_out(frame)
            self.assertEqual(backend.iso_out_drops, 2)
            self.assertEqual(len(backend.iso_out_queue), limit)
            backend.release.set()
            deadline = time.monotonic() + 1.0
            while (len(backend.processed) < 1 + limit
                   and time.monotonic() < deadline):
                time.sleep(0.005)
            self.assertEqual(backend.processed[0], frames[0])
            self.assertEqual(backend.processed[1:], frames[-(limit):])
        finally:
            backend.release.set()
            backend.stop_all()

    def test_hid_in_consumes_queue_and_does_not_repeat(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        with bt.lock:
            for i in range(3):
                rep = bytearray(78)
                rep[0] = 0x31
                rep[1] = 0x01
                rep[2] = i
                rep[3:65] = bytes(range(62))
                bt.reads.append(bytes(rep))
        backend.start()
        try:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                with backend.lock:
                    if backend.rx_bt >= 3:
                        break
                time.sleep(0.005)
            got = [backend.take_hid_in(64) for _ in range(3)]
            self.assertTrue(all(r is not None for r in got))
            self.assertEqual([r[1] for r in got], [0, 1, 2])
            self.assertEqual([r[0] for r in got], [1, 1, 1])
            self.assertIsNone(backend.take_hid_in(64))
            self.assertIsNone(backend.take_hid_in(64))
        finally:
            backend.stop_all()

    def test_hid_in_burst_keeps_latest_and_counts_drops(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        total = backend.HID_IN_QUEUE_MAX + 2
        with bt.lock:
            for i in range(total):
                rep = bytearray(78)
                rep[0] = 0x31
                rep[1] = 0x01
                rep[2] = i
                bt.reads.append(bytes(rep))
        backend.start()
        try:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                with backend.lock:
                    if backend.rx_bt >= total:
                        break
                time.sleep(0.005)
            self.assertEqual(backend.hid_in_drops, 2)
            got = []
            while True:
                report = backend.take_hid_in(64)
                if report is None:
                    break
                got.append(report[1])
            self.assertEqual(got, list(range(2, total)))
            with backend.lock:
                self.assertEqual(backend.hid_in[1], total - 1)
        finally:
            backend.stop_all()

    def test_downstream_queues_are_bounded_and_count_drops(self):
        backend = BridgeBackend(FakeBt())

        class FakeReservoir:
            def feed(self, left, right):
                return [bytes([0x40, i]) + bytes(198) for i in range(10)]

        class FakeDownsampler:
            def feed(self, left, right):
                return [bytes([0x80, i]) + bytes(62) for i in range(10)]

        backend.reservoir = FakeReservoir()
        backend.downsampler = FakeDownsampler()
        frames = np.full((48, 4), 1000, dtype=np.int16)
        backend.on_iso_out(frames.tobytes())
        limit = backend.MAX_PENDING_PACKETS
        self.assertLessEqual(limit, 3)
        self.assertEqual(len(backend.opus_pending), limit)
        self.assertEqual(len(backend.haptic_pending), limit)
        self.assertEqual(backend.opus_drops, 10 - limit)
        self.assertEqual(backend.haptic_drops, 10 - limit)
        self.assertEqual(
            list(backend.opus_pending),
            [bytes([0x40, i]) + bytes(198) for i in range(10 - limit, 10)])
        self.assertEqual(
            list(backend.haptic_pending),
            [bytes([0x80, i]) + bytes(62) for i in range(10 - limit, 10)])

    def test_stream_loop_realigns_after_blocking_write(self):
        class TimedBt(FakeBt):
            def __init__(self):
                super().__init__()
                self.stream_starts = []
                self.first_end = None
                self.three_writes = threading.Event()
                self._block_once = True

            def write_report(self, data):
                is_stream = len(data) == 398 and data[0] == 0x36
                if is_stream:
                    self.stream_starts.append(time.monotonic())
                    if self._block_once:
                        self._block_once = False
                        time.sleep(0.04)
                        self.first_end = time.monotonic()
                result = super().write_report(data)
                if is_stream and len(self.stream_starts) >= 3:
                    self.three_writes.set()
                return result

        sleep_calls = []
        real_time = time

        class TimeProxy:
            def __getattr__(self, name):
                return getattr(real_time, name)

            def sleep(self, delay):
                sleep_calls.append(delay)
                return real_time.sleep(delay)

        bt = TimedBt()
        backend = BridgeBackend(bt)
        with backend.lock:
            for i in range(3):
                backend.opus_pending.append(bytes([i]) * 200)
        with mock.patch.object(bridge_mod, 'time', TimeProxy()):
            backend.start()
            try:
                self.assertTrue(bt.three_writes.wait(1.0))
                self.assertIsNotNone(bt.first_end)
                self.assertGreaterEqual(bt.stream_starts[1], bt.first_end)
                self.assertTrue(
                    any(delay >= 0.005 for delay in sleep_calls),
                    f'stream loop did not wait after blocking write: {sleep_calls}')
            finally:
                backend.stop_all()

    def test_on_iso_out_feed_error_marks_unhealthy_and_counts(self):
        backend = BridgeBackend(FakeBt())

        class BadReservoir:
            def feed(self, left, right):
                raise RuntimeError('reservoir boom')

        backend.reservoir = BadReservoir()
        frames = np.zeros((4, 4), np.int16)
        backend.on_iso_out(frames.tobytes())
        self.assertEqual(backend.iso_out_errors, 1)
        self.assertTrue(backend.stop.is_set())
        self.assertIn('reservoir boom', backend.error or '')
        backend.stop_all()

    def test_iso_out_loop_unexpected_error_marks_unhealthy(self):
        backend = BridgeBackend(FakeBt())
        backend.submit_iso_out(b'\x00')  # odd byte length -> decode error
        backend.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not backend.stop.is_set():
                time.sleep(0.005)
            self.assertTrue(backend.stop.is_set())
            self.assertGreaterEqual(backend.iso_out_errors, 1)
            self.assertTrue(backend.error)
        finally:
            backend.stop_all()

    def test_rx_loop_unexpected_exception_marks_unhealthy(self):
        bt = FakeBt()
        report = bytearray(78)
        report[0] = 0x31
        report[1] = 0x02
        report[3:74] = bytes(71)
        with bt.lock:
            bt.reads.append(bytes(report))
        backend = BridgeBackend(bt)

        def fail_packet(counter, data):
            raise RuntimeError('mic decode boom')

        backend.mic.packet = fail_packet
        backend.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not backend.stop.is_set():
                time.sleep(0.005)
            self.assertTrue(backend.stop.is_set())
            self.assertGreaterEqual(backend.rx_errors, 1)
            self.assertIn('mic decode boom', backend.error or '')
        finally:
            backend.stop_all()

    def test_stream_loop_unexpected_exception_marks_unhealthy(self):
        backend = BridgeBackend(FakeBt())
        backend.mic_enabled = True

        class BadStream:
            def build(self, **kwargs):
                raise RuntimeError('stream boom')

        backend.stream = BadStream()
        backend.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not backend.stop.is_set():
                time.sleep(0.005)
            self.assertTrue(backend.stop.is_set())
            self.assertGreaterEqual(backend.stream_errors, 1)
            self.assertIn('stream boom', backend.error or '')
        finally:
            backend.stop_all()


class BridgeMicTest(unittest.TestCase):
    def setUp(self):
        self.bt = FakeBt()
        self.backend = BridgeBackend(self.bt)
        self.backend.start()
        self.addCleanup(self.backend.stop_all)

    def test_start_unmutes_hardware_microphone(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        backend.start()
        try:
            with bt.lock:
                writes = [bytes(w) for w in bt.writes]
            unmute = [w for w in writes
                      if len(w) == 78 and w[0] == 0x31
                      and (w[3 + 1] & 0x03) == 0x03
                      and w[3 + 8] == 0
                      and (w[3 + 9] & 0x10) == 0]
            self.assertTrue(unmute, 'BridgeBackend.start did not send mic unmute report')
        finally:
            backend.stop_all()

    def test_enabling_mic_resends_hardware_unmute_report(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        backend.on_alt_setting(2, 1)
        with bt.lock:
            writes = [bytes(w) for w in bt.writes]
        controls = [w for w in writes if len(w) == 142 and w[0] == 0x32]
        unmute = [w for w in writes
                  if len(w) == 78 and w[0] == 0x31
                  and (w[4] & 0x03) == 0x03
                  and w[11] == 0
                  and (w[12] & 0x10) == 0]
        self.assertEqual(len(controls), 1)
        self.assertEqual(controls[0][4] & 0x01, 0x01)
        self.assertEqual(len(unmute), 1, 'mic enable did not resend unmute report')
        self.assertEqual(controls[0][1] >> 4, 0)
        self.assertEqual(unmute[0][1] >> 4, 1)
        # Disabling the mic must not send an extra unmute report.
        with bt.lock:
            bt.writes.clear()
        backend.on_alt_setting(2, 0)
        with bt.lock:
            off_writes = [bytes(w) for w in bt.writes]
        self.assertEqual(len(off_writes), 1)
        self.assertEqual(off_writes[0][0], 0x32)
        self.assertEqual(off_writes[0][4] & 0x01, 0)

    def test_mic_control_report(self):
        from ds5 import btmic, hidproto
        rep = btmic.mic_control_report(3, True)
        self.assertEqual(len(rep), 142)
        self.assertEqual(rep[0], 0x32)
        self.assertEqual(rep[1], 0x30)
        self.assertEqual(rep[2], 0x91)
        self.assertEqual(rep[3], 0x01)
        self.assertEqual(rep[4], 0x03)
        self.assertEqual(rep[138:142], hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, rep))
        off = btmic.mic_control_report(4, False)
        self.assertEqual(off[4], 0x02)

    def test_alt_setting_enables_mic_and_decodes(self):
        from ds5.btcodec import OpusEncoder
        import numpy as np
        enc = OpusEncoder()
        t = np.arange(480) / 48000.0
        tone = (np.sin(2 * np.pi * 440 * t) * 0.4).astype(np.float32)
        cap = []

        def stop_after(report):
            raise OSError('stop')

        # collect writes by polling instead of relying on exceptions
        self.backend.on_alt_setting(2, 1)
        self.assertTrue(self.backend.mic_enabled)
        with self.bt.lock:
            self.assertTrue(any(len(w) == 142 and w[0] == 0x32 for w in self.bt.writes))
        # feed mic packets (type 2 in byte1 low nibble)
        for i in range(12):
            pkt = enc.encode(np.stack([tone, tone], 0))
            bt_in = bytearray(78)
            bt_in[0] = 0x31
            bt_in[1] = 0x02
            bt_in[2] = i & 0xFF
            bt_in[3:74] = pkt[:71].ljust(71, b'\x00')
            self.backend.mic.packet(bt_in[2], bytes(bt_in[3:74]))
        enc.close()
        out = self.backend.fill_iso_in_packets([196, 196])
        self.assertEqual(len(out), 2)
        self.assertEqual(len(out[0]), 192)
        import numpy as np
        mono = np.frombuffer(out[0][:192], dtype='<i2')[0::2]
        self.assertGreater(abs(mono.astype(int)).max(), 100, 'mic audio is silence')
        self.backend.on_alt_setting(2, 0)
        self.assertFalse(self.backend.mic_enabled)

    def test_mic_packets_do_not_corrupt_hid_input(self):
        with self.bt.lock:
            self.bt.reads.append(bytes([0x31, 0x02, 0x00]) + bytes(71) + bytes(4))
            state = bytearray(78)
            state[0] = 0x31
            state[1] = 0x01
            state[2:65] = bytes(range(63))
            self.bt.reads.append(bytes(state))
        deadline = time.time() + 2
        while time.time() < deadline:
            with self.backend.lock:
                if self.backend.hid_in is not None:
                    break
            time.sleep(0.01)
        with self.backend.lock:
            self.assertEqual(bytes(self.backend.hid_in[1:64]), bytes(range(63)))
            self.assertEqual(self.backend.rx_bt, 1)
        self.assertGreaterEqual(self.backend.mic_packets, 1)


    def test_iso_in_packets_and_mic_fill_share_scaling_without_changing_shapes(self):
        backend = BridgeBackend(FakeBt())

        class RampMic:
            def __init__(self):
                self.sizes = []

            def read(self, n):
                self.sizes.append(n)
                return np.arange(1, n + 1, dtype=np.int16)

            def reset(self):
                pass

        mic = RampMic()
        backend.mic = mic
        chunks = backend.fill_iso_in_packets([196, 3])
        self.assertEqual(mic.sizes, [48, 1])
        self.assertEqual(len(chunks[0]), 192)
        self.assertEqual(len(chunks[1]), 4)
        mono = np.frombuffer(chunks[0], dtype='<i2')[0::2]
        np.testing.assert_array_equal(
            mono, np.arange(1, 49, dtype=np.int16))

        raw = backend.fill_iso_in(196)
        self.assertEqual(mic.sizes[-1], 49)
        self.assertEqual(len(raw), 196)
        pore = np.frombuffer(raw, dtype='<i2')
        self.assertEqual(int(pore[0]), 1)
        self.assertEqual(int(pore[-1]), 49)
        self.assertEqual(len(backend.fill_iso_in(3)), 3)
        self.assertEqual(backend.fill_iso_in(3), bytes(3))

    def test_uac_mic_gain_and_mute_affect_iso_in_audio(self):
        backend = BridgeBackend(FakeBt())

        class ConstantMic:
            def read(self, n):
                return np.full(n, 10000, dtype=np.int16)

            def reset(self):
                pass

        backend.mic = ConstantMic()
        out = backend.fill_iso_in_packets([192])[0]
        mono = np.frombuffer(out, dtype='<i2')[0::2]
        self.assertEqual(int(np.max(np.abs(mono.astype(np.int32)))), 10000)

        backend.on_audio_control(5, 1, 0, 1)  # mic mute
        muted = backend.fill_iso_in_packets([192])[0]
        self.assertEqual(muted, bytes(192))
        self.assertEqual(backend.fill_iso_in(192), bytes(192))

        backend.on_audio_control(5, 1, 0, 0)
        backend.on_audio_control(5, 2, 0, 6 * 256)  # +6 dB Q8.8
        boosted = backend.fill_iso_in_packets([192])[0]
        peak = int(np.max(np.abs(
            np.frombuffer(boosted, dtype='<i2')[0::2].astype(np.int32))))
        self.assertGreater(peak, 15000)
        self.assertLess(peak, 25000)

    def test_virtual_mic_denoise_path_applies_input_gain(self):
        class ConstantMic:
            def read(self, n):
                return np.full(n, 1000, dtype=np.int16)

            def reset(self):
                pass

        class PassProc:
            enabled = True

            def __init__(self):
                self.inputs = []

            def process(self, x):
                self.inputs.append(x.copy())
                return x

        backend = BridgeBackend(FakeBt())
        backend.mic = ConstantMic()
        proc = PassProc()
        backend.mic_denoise = proc
        out = backend.fill_iso_in_packets([192])[0]
        mono = np.frombuffer(out, dtype='<i2')[0::2]
        self.assertEqual(int(np.max(np.abs(mono.astype(np.int32)))), 4000)
        self.assertAlmostEqual(float(proc.inputs[0][0]), 4000.0 / 32768.0,
                               places=5)

    def test_virtual_mic_denoise_and_gate_process_iso_in_audio(self):
        from ds5 import rnnoise as rnnoise_mod

        class NoiseMic:
            def __init__(self, seed):
                self.rng = np.random.default_rng(seed)

            def read(self, n):
                return np.clip(
                    self.rng.normal(0, 2000, n), -32768, 32767
                ).astype(np.int16)

            def reset(self):
                pass

        def collect(backend, packets):
            samples = []
            for _ in range(packets):
                out = backend.fill_iso_in_packets([192])[0]
                mono = np.frombuffer(out, dtype='<i2')[0::2]
                samples.append(mono.astype(np.float64) / 32768.0)
            return np.concatenate(samples)

        raw_backend = BridgeBackend(FakeBt())
        raw_backend.mic = NoiseMic(7)
        raw = collect(raw_backend, 200)

        backend = BridgeBackend(FakeBt())
        backend.mic = NoiseMic(7)
        rn = rnnoise_mod.is_available()
        backend.set_mic_controls(True, 1.0, -80.0, rn)
        processed = collect(backend, 200)

        def rms(arr):
            return float(np.sqrt(np.mean(arr * arr)))

        self.assertEqual(processed.shape, raw.shape)
        self.assertTrue(np.all(np.isfinite(processed)))
        # Spectral denoise alone reaches roughly -9 dB on this noise; the
        # optional RNNoise stage reduces it further when available.  Keep a
        # version-independent threshold for both configurations.  The denoise
        # path applies MIC_INPUT_GAIN before the processor, so compare against
        # the boosted input to measure attenuation independently of the gain.
        limit = 0.3 if rn else 0.5
        boosted_raw = raw[4800:] * MIC_INPUT_GAIN
        self.assertLess(rms(processed[4800:]), rms(boosted_raw) * limit)
        status = backend.mic_status()
        self.assertTrue(status['active'])
        self.assertTrue(status['denoise_enabled'])
        self.assertFalse(status['gate_enabled'])
        self.assertEqual(status['rnnoise_enabled'], rn)
        self.assertGreater(status['output_rms'], 0.0)

    def test_virtual_mic_gate_mutes_low_level_signal(self):
        class LowMic:
            def read(self, n):
                return np.full(n, 300, dtype=np.int16)

            def reset(self):
                pass

        backend = BridgeBackend(FakeBt())
        backend.mic = LowMic()
        backend.set_mic_controls(False, 0.5, -30.0, False)
        out = []
        for _ in range(100):
            chunk = backend.fill_iso_in_packets([192])[0]
            mono = np.frombuffer(chunk, dtype='<i2')[0::2]
            out.append(mono.astype(np.float64) / 32768.0)
        y = np.concatenate(out)
        self.assertTrue(backend.mic_status()['gate_enabled'])
        self.assertLess(float(np.sqrt(np.mean(y[480:] ** 2))), 1e-3)

    def test_virtual_mic_bypass_controls_preserve_samples(self):
        class RampMic:
            def read(self, n):
                return np.arange(1, n + 1, dtype=np.int16)

            def reset(self):
                pass

        backend = BridgeBackend(FakeBt())
        backend.mic = RampMic()
        backend.set_mic_controls(False, 0.5, -80.0, False)
        chunk = backend.fill_iso_in_packets([196])[0]
        mono = np.frombuffer(chunk, dtype='<i2')[0::2]
        np.testing.assert_array_equal(mono, np.arange(1, 49, dtype=np.int16))

    def test_rx_loop_decodes_mic_reports_into_iso_in_audio(self):
        from ds5.btcodec import OpusEncoder

        bt = FakeBt()
        enc = OpusEncoder()
        t = np.arange(480) / 48000.0
        tone = (np.sin(2 * np.pi * 440 * t) * 0.4).astype(np.float32)
        frame = np.stack([tone, tone], 0)
        packets = [enc.encode(frame)[:71].ljust(71, b'\x00')
                   for _ in range(20)]
        enc.close()
        with bt.lock:
            for i, pkt in enumerate(packets):
                report = bytearray(78)
                report[0] = 0x31
                report[1] = 0x02
                report[2] = i & 0xFF
                report[3:74] = pkt
                bt.reads.append(bytes(report))
        backend = BridgeBackend(bt)
        backend.on_alt_setting(2, 1)
        backend.start()
        try:
            deadline = time.monotonic() + 3.0
            while (time.monotonic() < deadline
                   and backend.mic_packets < len(packets)):
                time.sleep(0.01)
            self.assertGreaterEqual(backend.mic_packets, len(packets))
            self.assertGreater(backend.mic.pcm_peak, 100)
            peak = 0
            for _ in range(3):
                chunks = backend.fill_iso_in_packets([192] * 4)
                for chunk in chunks:
                    mono = np.frombuffer(chunk, dtype='<i2')[0::2]
                    peak = max(peak, int(np.max(
                        np.abs(mono.astype(np.int32)))))
            self.assertGreater(peak, 100, 'decoded mic audio is silence')
        finally:
            backend.stop_all()

    def test_stop_all_turns_mic_off_triggers_off_and_clears_queues(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        backend.start()
        backend.on_alt_setting(2, 1)
        usb_out = bytearray(63)
        usb_out[0] = 0x02
        backend.on_hid_out(bytes(usb_out))
        with backend.lock:
            backend.opus_pending.append(b'x' * 200)
            backend.haptic_pending.append(b'y' * 64)
        backend.stop_all()
        backend.stop_all()  # idempotent / safe
        with bt.lock:
            writes = list(bt.writes)
        mic_off = [w for w in writes if len(w) == 142 and w[0] == 0x32 and not (w[4] & 0x01)]
        self.assertTrue(mic_off, 'no 0x32 mic-off report on stop_all')
        self.assertEqual(mic_off[-1][4], 0x02)
        trigger_off = [w for w in writes if len(w) == 78 and w[0] == 0x31 and (w[3] & 0x0C) == 0x0C]
        self.assertTrue(trigger_off, 'no trigger effect_off 0x31 report on stop_all')
        self.assertEqual(bytes(trigger_off[-1][13:24]), bytes([0x05] + [0] * 10))
        self.assertEqual(bytes(trigger_off[-1][24:35]), bytes([0x05] + [0] * 10))
        self.assertFalse(backend.mic_enabled)
        with backend.lock:
            self.assertEqual(list(backend.opus_pending), [])
            self.assertEqual(list(backend.haptic_pending), [])

    def test_rx_error_sets_error_and_stop(self):
        bt = FakeBt()

        def fail_read(size=78, timeout_ms=50):
            raise OSError('bt link lost')

        bt.read_report = fail_read
        backend = BridgeBackend(bt)
        backend.start()
        deadline = time.time() + 2
        while time.time() < deadline and not backend.stop.is_set():
            time.sleep(0.01)
        self.assertTrue(backend.stop.is_set())
        self.assertIn('bt link lost', backend.error or '')
        backend.stop_all()

    def test_stream_report_mic_flag(self):
        rep = bytearray(self.backend.stream.build(common47=bytes(47), haptics64=bytes(64), opus200=bytes(200), mic=True))
        self.assertEqual(rep[2], 0x91)
        self.assertEqual(rep[4], 0xFF)
        rep_off = bytearray(self.backend.stream.build(common47=bytes(47), haptics64=bytes(64), opus200=bytes(200), mic=False))
        self.assertEqual(rep_off[4], 0xFE)


if __name__ == '__main__':
    unittest.main()
