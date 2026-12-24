"""Unit tests for the Bluetooth -> virtual USB bridge backend (no root, no hardware)."""
import socket
import struct
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import bridge as bridge_mod  # noqa: E402
from ds5 import hidproto  # noqa: E402
from ds5.bridge import Bridge, BridgeBackend, MIC_INPUT_GAIN  # noqa: E402
from ds5.btcodec import HapticDownsampler, SpeakerReservoir  # noqa: E402
from ds5.btstream import (  # noqa: E402
    STREAM_MODE_FULL,
    STREAM_MODE_HAPTICS,
    STREAM_MODE_IDLE,
    BtStreamPipeline,
)
from ds5.usbip import protocol as proto  # noqa: E402
from ds5.usbip.server import UsbipServer  # noqa: E402


def _metrics(backend):
    return backend.pipeline.metrics()


def _snapshot(backend):
    return backend.pipeline.snapshot()


def _restore(backend, **fields):
    backend.pipeline.restore(**fields)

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


class _SignalingResource:
    """Close spy used by deferred-cleanup lifecycle tests."""

    def __init__(self):
        self.closed = 0
        self.event = threading.Event()

    def close(self):
        self.closed += 1
        self.event.set()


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
        # Mic control (0x32) + unmute (0x31) are enough to enable capture;
        # an idle mic must not keep the 0x36 audio stream alive.
        time.sleep(0.08)
        with self.bt.lock:
            idle_streams = [w for w in self.bt.writes
                            if len(w) == 398 and w[0] == 0x36]
        self.assertEqual(idle_streams, [],
                         'mic-only idle emitted 0x36 keepalive packets')

        # Once real speaker/haptic data arrives, 0x36 carries the latest
        # common state and the mic flag.
        frames = np.zeros((480, 4), dtype=np.int16)
        frames[:, 0] = 1000
        frames[:, 1] = 1000
        for _ in range(4):
            self.backend.on_iso_out(frames.tobytes())
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with self.bt.lock:
                found = [w for w in self.bt.writes
                         if len(w) == 398 and w[0] == 0x36]
            if found and bytes(found[-1][13:60]) == bytes(common):
                break
            time.sleep(0.01)
        with self.bt.lock:
            streams = [w for w in self.bt.writes
                       if len(w) == 398 and w[0] == 0x36]
        self.assertTrue(streams, 'no active 0x36 stream packets')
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

        reservoir = CaptureReservoir()
        backend = BridgeBackend(self.bt, reservoir=reservoir)
        self.addCleanup(backend.close)
        backend._speaker_gain = varying_gain
        frames = np.zeros((8, 4), np.int16)
        frames[:, 0] = 10000
        frames[:, 1] = 10000
        backend.on_iso_out(frames.tobytes())
        self.assertEqual(len(calls), 1)
        left, right = reservoir.calls[-1]
        self.assertEqual(int(np.max(np.abs(left))), 10000)
        self.assertEqual(int(np.max(np.abs(right))), 10000)

    def test_uac_volume_and_mute_affect_speaker_stream(self):
        class CaptureReservoir:
            def __init__(self):
                self.calls = []

            def feed(self, left, right):
                self.calls.append((np.array(left, copy=True), np.array(right, copy=True)))
                return []

        reservoir = CaptureReservoir()
        backend = BridgeBackend(self.bt, reservoir=reservoir)
        self.addCleanup(backend.close)
        frames = np.zeros((480, 4), np.int16)
        frames[:, 0] = 10000
        frames[:, 1] = -10000
        frames[:, 2] = 500
        frames[:, 3] = -500

        backend.on_iso_out(frames.tobytes())
        left, right = reservoir.calls[-1]
        self.assertEqual(int(np.max(np.abs(left))), 10000)

        backend.on_audio_control(2, 1, 0, 1)  # mute
        self.assertEqual(backend.get_audio_control(2, 1, 0), 1)
        backend.on_iso_out(frames.tobytes())
        left, right = reservoir.calls[-1]
        self.assertEqual(int(np.max(np.abs(left))), 0)
        self.assertEqual(int(np.max(np.abs(right))), 0)

        backend.on_audio_control(2, 1, 0, 0)
        backend.on_audio_control(2, 2, 0, -2560)  # -10 dB Q8.8
        self.assertEqual(backend.get_audio_control(2, 2, 0), -2560)
        backend.on_iso_out(frames.tobytes())
        left, right = reservoir.calls[-1]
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
            metrics = _metrics(self.backend)
            if metrics['opus_count'] >= 5 and metrics['haptic_count'] >= 5:
                break
            time.sleep(0.02)
        metrics = _metrics(self.backend)
        self.assertGreaterEqual(metrics['opus_count'], 5)
        self.assertGreaterEqual(metrics['haptic_count'], 5)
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
            self.assertEqual(_metrics(backend)['iso_out_drops'], 2)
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
        class FakeReservoir:
            def feed(self, left, right):
                return [bytes([0x40, i]) + bytes(198) for i in range(10)]

        class FakeDownsampler:
            def feed(self, left, right):
                return [bytes([0x80, i]) + bytes(62) for i in range(10)]

        backend = BridgeBackend(
            FakeBt(), reservoir=FakeReservoir(),
            downsampler=FakeDownsampler())
        frames = np.full((48, 4), 1000, dtype=np.int16)
        backend.on_iso_out(frames.tobytes())
        limit = BtStreamPipeline.MAX_PENDING_PACKETS
        state = _snapshot(backend)
        self.assertLessEqual(limit, 3)
        self.assertEqual(len(state['opus_pending']), limit)
        self.assertEqual(len(state['haptic_pending']), limit)
        self.assertEqual(state['opus_drops'], 10 - limit)
        self.assertEqual(state['haptic_drops'], 10 - limit)
        self.assertEqual(
            state['opus_pending'],
            [bytes([0x40, i]) + bytes(198) for i in range(10 - limit, 10)])
        self.assertEqual(
            state['haptic_pending'],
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
        for i in range(3):
            backend.pipeline.enqueue_opus(bytes([i]) * 200)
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
        class BadReservoir:
            def feed(self, left, right):
                raise RuntimeError('reservoir boom')

        backend = BridgeBackend(FakeBt(), reservoir=BadReservoir())
        frames = np.zeros((4, 4), np.int16)
        backend.on_iso_out(frames.tobytes())
        self.assertEqual(_metrics(backend)['iso_out_errors'], 1)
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
            self.assertGreaterEqual(_metrics(backend)['iso_out_errors'], 1)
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
        class BadStream:
            def build(self, **kwargs):
                raise RuntimeError('stream boom')

        pipeline = BtStreamPipeline(stream_builder=BadStream().build)
        backend = BridgeBackend(FakeBt(), pipeline=pipeline)
        backend.pipeline.enqueue_opus(b'x' * 200)
        backend.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not backend.stop.is_set():
                time.sleep(0.005)
            self.assertTrue(backend.stop.is_set())
            self.assertGreaterEqual(_metrics(backend)['stream_errors'], 1)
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
        backend.pipeline.enqueue_opus(b'x' * 200)
        backend.pipeline.enqueue_haptic(b'y' * 64)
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
        state = _snapshot(backend)
        self.assertEqual(state['opus_pending'], [])
        self.assertEqual(state['haptic_pending'], [])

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
        rep = bytearray(hidproto.stream_report(common47=bytes(47), haptics64=bytes(64), opus200=bytes(200), mic=True))
        self.assertEqual(rep[2], 0x91)
        self.assertEqual(rep[4], 0xFF)
        rep_off = bytearray(hidproto.stream_report(common47=bytes(47), haptics64=bytes(64), opus200=bytes(200), mic=False))
        self.assertEqual(rep_off[4], 0xFE)


class BridgeBackendRegressionTests(unittest.TestCase):
    def test_concurrent_hid_out_seq_order_matches_wire_order(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        original_next_locked = backend._next_seq_locked
        original_next_seq = backend.next_seq
        original_write = backend._write_bt_locked
        lock = threading.Lock()
        first_allocated = threading.Event()
        release_first = threading.Event()
        alloc_order = []
        write_order = []
        legacy_calls = []
        calls = {'n': 0}
        legacy_flag = threading.local()
        legacy_first = {'done': False}

        def hooked_next_locked():
            seq = original_next_locked()
            with lock:
                alloc_order.append(seq)
                calls['n'] += 1
                first = calls['n'] == 1
            if first and not getattr(legacy_flag, 'active', False):
                # New path: allocation happens under ioctl_lock, so pausing
                # here must block the other writer completely.
                first_allocated.set()
                release_first.wait(2.0)
            return seq

        def hooked_next_seq():
            # Legacy path used by the old (buggy) implementation: it allocated
            # outside ioctl_lock and could pause after next_seq() returned.
            legacy_flag.active = True
            try:
                seq = original_next_seq()
            finally:
                legacy_flag.active = False
            with lock:
                legacy_calls.append(seq)
                first = not legacy_first['done']
                legacy_first['done'] = True
            if first:
                first_allocated.set()
                release_first.wait(2.0)
            return seq

        def hooked_write(data):
            ok = original_write(data)
            if ok and len(data) == 78 and data[0] == 0x31:
                with lock:
                    write_order.append(data[1] >> 4)
            return ok

        backend._next_seq_locked = hooked_next_locked
        backend.next_seq = hooked_next_seq
        backend._write_bt_locked = hooked_write
        common = bytearray(47)
        common[0] = 0x55
        usb_out = bytearray(63)
        usb_out[0] = 0x02
        usb_out[1:48] = common
        errors = []

        def send():
            try:
                backend.on_hid_out(bytes(usb_out))
            except Exception as exc:  # pragma: no cover - assertion aid
                errors.append(exc)

        t1 = threading.Thread(target=send)
        t1.start()
        self.assertTrue(first_allocated.wait(1.0))
        t2 = threading.Thread(target=send)
        t2.start()
        # Correct code holds ioctl_lock across allocation and write, so while
        # t1 is paused in _next_seq_locked t2 must neither allocate a sequence
        # number nor write a report. A buggy implementation that allocates
        # outside ioctl_lock lets t2 write seq 1 before t1 writes seq 0.
        time.sleep(0.05)
        with lock:
            self.assertEqual(list(alloc_order), [0])
            self.assertEqual(list(write_order), [])
            self.assertEqual(list(legacy_calls), [])
        with bt.lock:
            self.assertEqual(bt.writes, [])
        release_first.set()
        t1.join(2.0)
        t2.join(2.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertFalse(errors)
        self.assertEqual(calls['n'], 2)
        with lock:
            self.assertEqual(alloc_order, [0, 1])
            self.assertEqual(write_order, [0, 1])
            self.assertEqual(legacy_calls, [])
        with bt.lock:
            reps = [w for w in bt.writes
                    if len(w) == 78 and w[0] == 0x31]
        self.assertEqual(len(reps), 2)
        self.assertEqual([w[1] >> 4 for w in reps], [0, 1])
        self.assertEqual([w[1] >> 4 for w in reps], alloc_order)

    def test_mic_control_and_stream_mic_bit_order_with_concurrent_stream(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        backend.start()
        try:
            time.sleep(0.05)  # let start's unmute report settle and idle loop spin
            with bt.lock:
                bt.writes.clear()
            original_reset = backend.mic.reset
            entered = threading.Event()
            release = threading.Event()

            def slow_reset():
                entered.set()
                release.wait(2.0)
                return original_reset()

            backend.mic.reset = slow_reset
            enable_errors = []

            def enable():
                try:
                    backend.set_mic(True)
                except Exception as exc:  # pragma: no cover - assertion aid
                    enable_errors.append(exc)

            t = threading.Thread(target=enable)
            t.start()
            self.assertTrue(entered.wait(1.0))
            # Queue a stream packet while the mic control write is pending:
            # the stream loop must block on ioctl_lock until the control
            # report (and unmute) are written, then carry the new mic flag.
            backend.pipeline.enqueue_opus(b'x' * 200)
            # Old code wrote a stream packet carrying the new mic flag while
            # the control report was still pending; fixed code blocks the
            # stream loop on ioctl_lock until the control report is written.
            deadline = time.monotonic() + 0.15
            while time.monotonic() < deadline:
                with bt.lock:
                    has_stream = any(
                        len(w) == 398 and w[0] == 0x36 and (w[4] & 0x01)
                        for w in bt.writes)
                if has_stream:
                    break
                time.sleep(0.005)
            release.set()
            t.join(2.0)
            self.assertFalse(enable_errors)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                with bt.lock:
                    if any(len(w) == 398 and w[0] == 0x36 for w in bt.writes):
                        break
                time.sleep(0.005)
            with bt.lock:
                writes = list(bt.writes)
            events = []
            for index, w in enumerate(writes):
                if len(w) == 142 and w[0] == 0x32 and (w[4] & 0x01):
                    events.append((index, 'control', w[1] >> 4))
                elif len(w) == 398 and w[0] == 0x36 and (w[4] & 0x01):
                    events.append((index, 'stream', w[1] >> 4))
            self.assertTrue(events, 'no mic control/stream reports observed')
            self.assertEqual(events[0][1], 'control')
            self.assertTrue(any(kind == 'stream' for _, kind, _ in events))
            all_seqs = [w[1] >> 4 for w in writes
                        if len(w) in (78, 142, 398) and w[0] in (0x31, 0x32, 0x36)]
            self.assertGreaterEqual(len(all_seqs), 2)
            self.assertEqual(
                all_seqs[1:],
                [((all_seqs[0] + offset) & 0x0F)
                 for offset in range(1, len(all_seqs))])
        finally:
            release.set()
            backend.stop_all()

    def test_bt_write_catches_fd_race_and_type_value_errors(self):
        class RaisingBt(FakeBt):
            def __init__(self, exc):
                super().__init__()
                self.exc = exc

            def write_report(self, data):
                raise self.exc

        cases = (
            (TypeError("'NoneType' object cannot be interpreted as an integer"),
             'TypeError'),
            (ValueError('bad fd or buffer'), 'ValueError'),
            (OSError(9, 'bad file descriptor'), 'bad file descriptor'),
            (AttributeError("'HidDevice' object has no attribute 'fd'"),
             'AttributeError'),
        )
        for exc, label in cases:
            with self.subTest(exc=type(exc).__name__):
                bt = RaisingBt(exc)
                backend = BridgeBackend(bt)
                self.assertFalse(backend._bt_write(b'\x31' * 78))
                self.assertEqual(_metrics(backend)['bt_write_errors'], 1)
                self.assertIn(label, backend.bt_write_error or '')
                self.assertIn(label, backend.error or '')

        # Real HidDevice fd=None race raises TypeError inside os.write.
        from ds5.device import HidDevice
        dev = HidDevice('/dev/null', 0x054C, 0x0CE6, 'bt')
        dev.fd = None
        backend = BridgeBackend(dev)
        self.assertFalse(backend._bt_write(b'\x31' * 78))
        self.assertEqual(_metrics(backend)['bt_write_errors'], 1)
        self.assertIn('TypeError', backend.bt_write_error or '')
        self.assertIn('TypeError', backend.error or '')

    def test_bt_write_failure_stops_critical_paths(self):
        class FailStreamBt(FakeBt):
            def write_report(self, data):
                if len(data) == 398 and data[0] == 0x36:
                    raise OSError(5, 'BT write gone')
                return super().write_report(data)

        bt = FailStreamBt()
        backend = BridgeBackend(bt)
        backend.pipeline.enqueue_opus(b'x' * 200)
        backend.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not backend.stop.is_set():
                time.sleep(0.005)
            self.assertTrue(backend.stop.is_set())
            metrics = _metrics(backend)
            self.assertGreaterEqual(metrics['stream_errors'], 1)
            self.assertGreaterEqual(metrics['bt_write_errors'], 1)
            self.assertIn('BT write gone', backend.bt_write_error or '')
            self.assertIn('BT write gone', backend.error or '')
        finally:
            backend.stop_all()

        class FailAllBt(FakeBt):
            def write_report(self, data):
                raise OSError(5, 'link down')

        bad = BridgeBackend(FailAllBt())
        usb_out = bytes([hidproto.USB_OUTPUT_ID]) + bytes(62)
        bad.on_hid_out(usb_out)
        self.assertTrue(bad.stop.is_set())
        self.assertEqual(_metrics(bad)['bt_write_errors'], 1)
        self.assertIn('link down', bad.error or '')

    def test_mic_status_exposes_stream_state_without_changing_active(self):
        backend = BridgeBackend(FakeBt())
        st = backend.mic_status()
        self.assertTrue(st['active'])
        self.assertFalse(st['mic_enabled'])
        self.assertFalse(st['stream_active'])

        backend.set_mic_controls(False, 0.5, -80.0, False)
        st = backend.mic_status()
        self.assertTrue(st['active'])
        self.assertFalse(st['mic_enabled'])
        self.assertFalse(st['stream_active'])

        backend.start()
        try:
            backend.on_alt_setting(2, 1)
            st = backend.mic_status()
            self.assertTrue(st['active'])
            self.assertTrue(st['mic_enabled'])
            self.assertTrue(st['stream_active'])
        finally:
            backend.stop_all()
        st = backend.mic_status()
        self.assertFalse(st['active'])
        self.assertFalse(st['mic_enabled'])
        self.assertFalse(st['stream_active'])

    def test_stop_all_explicitly_closes_native_resources(self):
        class Resource:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        reservoir = Resource()
        denoise = Resource()
        downsampler = Resource()
        mic = Resource()
        mic.reset = lambda: None
        backend = BridgeBackend(
            FakeBt(), reservoir=reservoir, downsampler=downsampler)
        backend.mic_denoise = denoise
        backend.mic = mic
        backend.stop_all()
        backend.stop_all()
        backend.close()
        self.assertEqual(reservoir.closed, 1)
        self.assertEqual(denoise.closed, 1)
        self.assertEqual(downsampler.closed, 1)
        self.assertEqual(mic.closed, 1)

        from ds5.btcodec import SpeakerReservoir
        speaker = SpeakerReservoir()
        real = BridgeBackend(FakeBt(), reservoir=speaker)
        real.set_mic_controls(False, 0.5, -80.0, True)
        denoise_obj = real.mic_denoise
        rnnoise_obj = getattr(denoise_obj, '_rnnoise', None)
        self.assertIsNotNone(rnnoise_obj)
        real.stop_all()
        self.assertTrue(speaker._closed)
        self.assertIsNone(rnnoise_obj._state)
        self.assertFalse(rnnoise_obj.available)
        with self.assertRaises(RuntimeError):
            speaker.feed(np.zeros(4, dtype=np.float32),
                         np.zeros(4, dtype=np.float32))

    def test_stop_all_defers_native_close_while_thread_alive(self):
        class BlockingBt(FakeBt):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def read_report(self, size=78, timeout_ms=50):
                self.entered.set()
                self.release.wait(2.0)
                return None

        class FakeDecoder:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        from ds5.btcodec import SpeakerReservoir
        bt = BlockingBt()
        speaker = SpeakerReservoir()
        backend = BridgeBackend(bt, reservoir=speaker)
        backend.THREAD_JOIN_TIMEOUT = 0.05
        decoder = FakeDecoder()
        backend.mic._decoder = decoder
        backend.start()
        try:
            self.assertTrue(bt.entered.wait(1.0))
            backend.stop_all()
            self.assertTrue(backend.threads)
            self.assertEqual(decoder.closed, 0)
            self.assertIs(backend.mic._decoder, decoder)
            self.assertFalse(backend._resources_closed)
            self.assertFalse(speaker._closed)
            bt.release.set()
            deadline = time.monotonic() + 2.0
            while (time.monotonic() < deadline
                   and any(t.is_alive() for t in backend.threads)):
                time.sleep(0.005)
            backend.stop_all()
            self.assertEqual(backend.threads, [])
            self.assertEqual(decoder.closed, 1)
            self.assertTrue(backend._resources_closed)
            self.assertTrue(speaker._closed)
            backend.stop_all()
            backend.close()
            self.assertEqual(decoder.closed, 1)
        finally:
            bt.release.set()
            backend.stop_all()

    def test_stop_all_reaper_finishes_cleanup_after_threads_exit(self):
        class BlockingBt(FakeBt):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def read_report(self, size=78, timeout_ms=50):
                self.entered.set()
                self.release.wait(2.0)
                return None

        from ds5.btcodec import SpeakerReservoir
        bt = BlockingBt()
        speaker = SpeakerReservoir()
        backend = BridgeBackend(bt, reservoir=speaker)
        backend.THREAD_JOIN_TIMEOUT = 0.05
        denoise = _SignalingResource()
        decoder = _SignalingResource()
        backend.mic_denoise = denoise
        backend.mic._decoder = decoder
        backend.start()
        try:
            self.assertTrue(bt.entered.wait(1.0))
            backend.stop_all()
            # The stuck worker keeps native resources open, but cleanup is
            # handed to a lightweight daemon reaper instead of being lost.
            self.assertTrue(backend.threads)
            self.assertEqual(denoise.closed, 0)
            self.assertEqual(decoder.closed, 0)
            self.assertFalse(backend._resources_closed)
            self.assertFalse(speaker._closed)
            reaper = backend._reaper
            self.assertIsNotNone(reaper)
            self.assertTrue(reaper.daemon)
            self.assertTrue(reaper.is_alive())
            # Repeated stop_all while the worker is alive does not duplicate
            # the reaper or close resources early.
            backend.stop_all()
            self.assertEqual(denoise.closed, 0)
            self.assertEqual(decoder.closed, 0)
            self.assertIs(backend._reaper, reaper)
            bt.release.set()
            self.assertTrue(denoise.event.wait(2.0))
            self.assertEqual(denoise.closed, 1)
            self.assertEqual(decoder.closed, 1)
            self.assertTrue(backend._resources_closed)
            self.assertTrue(speaker._closed)
            self.assertEqual(backend.threads, [])
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and backend._reaper is not None:
                time.sleep(0.005)
            self.assertIsNone(backend._reaper)
            # Further explicit lifecycle calls remain idempotent.
            backend.stop_all()
            backend.close()
            self.assertEqual(denoise.closed, 1)
            self.assertEqual(decoder.closed, 1)
        finally:
            bt.release.set()
            backend.stop_all()

    def test_set_mic_controls_after_close_is_noop_and_never_rebuilds(self):
        fresh = BridgeBackend(FakeBt())
        fresh.close()
        with mock.patch('ds5.mic.RNNoiseDenoise',
                        side_effect=AssertionError('rebuilt rnnoise')) as ctor:
            self.assertIs(fresh.set_mic_controls(True, 0.8, -30.0, True),
                          fresh)
            ctor.assert_not_called()
        self.assertIsNone(fresh.mic_denoise)
        self.assertTrue(fresh._resources_closed)

        backend = BridgeBackend(FakeBt())
        backend.set_mic_controls(True, 0.5, -38.0, False)
        denoise = backend.mic_denoise
        self.assertIsNotNone(denoise)
        backend.close()
        self.assertIsNone(denoise._rnnoise)
        with mock.patch('ds5.mic.RNNoiseDenoise',
                        side_effect=AssertionError('rebuilt rnnoise')) as ctor:
            self.assertIs(backend.set_mic_controls(True, 0.9, -20.0, True),
                          backend)
            self.assertIs(denoise.set_rnnoise_enabled(True), denoise)
            ctor.assert_not_called()
        self.assertIs(backend.mic_denoise, denoise)
        self.assertIsNone(denoise._rnnoise)
        self.assertAlmostEqual(denoise.strength, 0.5)
        self.assertEqual(denoise.threshold_db, -38.0)

    def test_set_mic_controls_after_stop_without_close_is_noop(self):
        backend = BridgeBackend(FakeBt())
        backend.set_mic_controls(True, 0.5, -38.0, False)
        denoise = backend.mic_denoise
        backend.stop.set()
        with mock.patch('ds5.mic.RNNoiseDenoise',
                        side_effect=AssertionError('rebuilt rnnoise')) as ctor:
            self.assertIs(backend.set_mic_controls(True, 0.9, -20.0, True),
                          backend)
            self.assertIs(denoise.set_rnnoise_enabled(True), denoise)
            ctor.assert_not_called()
        self.assertIsNone(denoise._rnnoise)
        self.assertAlmostEqual(denoise.strength, 0.5)
        self.assertEqual(denoise.threshold_db, -38.0)
        self.assertFalse(backend._resources_closed)

    def test_direct_denoise_close_blocks_rnnoise_recreation(self):
        backend = BridgeBackend(FakeBt())
        backend.set_mic_controls(True, 0.5, -38.0, False)
        denoise = backend.mic_denoise
        denoise.close()
        with mock.patch('ds5.mic.RNNoiseDenoise',
                        side_effect=AssertionError('rebuilt rnnoise')) as ctor:
            denoise.set_rnnoise_enabled(True)
            ctor.assert_not_called()
        self.assertIsNone(denoise._rnnoise)

    def test_repeated_stop_all_and_close_are_idempotent_for_real_resources(self):
        from ds5.btcodec import SpeakerReservoir
        speaker = SpeakerReservoir()
        backend = BridgeBackend(FakeBt(), reservoir=speaker)
        backend.set_mic_controls(True, 0.6, -30.0, True)
        denoise = backend.mic_denoise
        rnnoise_obj = getattr(denoise, '_rnnoise', None)
        decoder = _SignalingResource()
        backend.mic._decoder = decoder
        backend.stop_all()
        backend.stop_all()
        backend.close()
        backend.close()
        self.assertTrue(backend._resources_closed)
        self.assertIsNone(backend.mic._decoder)
        self.assertEqual(decoder.closed, 1)
        self.assertTrue(speaker._closed)
        self.assertIsNone(denoise._rnnoise)
        if rnnoise_obj is not None:
            self.assertIsNone(getattr(rnnoise_obj, '_state', None))
        # Repeated reset/close calls stay idempotent and never reopen native
        # resources or recreate the decoder.
        backend.mic.reset()
        backend.mic.close()
        denoise.close()
        speaker.close()
        self.assertEqual(decoder.closed, 1)
        self.assertIsNone(backend.mic._decoder)
        with mock.patch('ds5.mic.RNNoiseDenoise',
                        side_effect=AssertionError('rebuilt rnnoise')) as ctor:
            backend.set_mic_controls(True, 0.9, -20.0, True)
            denoise.set_rnnoise_enabled(True)
            ctor.assert_not_called()
        self.assertIsNone(denoise._rnnoise)
        self.assertTrue(speaker._closed)
        with self.assertRaises(RuntimeError):
            speaker.feed(np.zeros(4, dtype=np.float32),
                         np.zeros(4, dtype=np.float32))

    def test_on_hid_out_short_wrong_id_and_invalid_types_are_safe(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        bad_reports = (
            b'',
            b'\x01' + bytes(62),
            b'\x02',
            b'\x02' + bytes(46),
            None,
            3,
            object(),
        )
        for bad in bad_reports:
            backend.on_hid_out(bad)
        with bt.lock:
            self.assertEqual(bt.writes, [])
        self.assertEqual(backend.rx_usb_out, 0)
        common = bytes(range(47))
        backend.on_hid_out(bytes([0x02]) + common + bytes(15))
        with bt.lock:
            reps = [w for w in bt.writes
                    if len(w) == 78 and w[0] == 0x31]
        self.assertEqual(len(reps), 1)
        self.assertEqual(bytes(reps[0][3:50]), common)
        self.assertEqual(backend.rx_usb_out, 1)


class BridgeStreamPowerSaveTests(unittest.TestCase):
    @staticmethod
    def _frames(speaker=0, haptic=0, frames=480):
        arr = np.zeros((frames, 4), dtype=np.int16)
        if speaker:
            t = np.arange(frames) / 48000.0
            tone = (np.sin(2 * np.pi * 440 * t) * speaker).astype(np.int16)
            arr[:, 0] = tone
            arr[:, 1] = tone
        if haptic:
            t = np.arange(frames) / 48000.0
            tone = (np.sin(2 * np.pi * 80 * t) * haptic).astype(np.int16)
            arr[:, 2] = tone
            arr[:, 3] = tone
        return arr

    class _Spy:
        def __init__(self, inner):
            self.inner = inner
            self.feeds = 0
            self.resets = 0
            self.closed = 0

        def feed(self, left, right):
            self.feeds += 1
            return self.inner.feed(left, right)

        def reset(self):
            self.resets += 1
            return self.inner.reset()

        def close(self):
            self.closed += 1
            return self.inner.close()

    def _new_spy_backend(self, bt=None):
        reservoir = self._Spy(SpeakerReservoir())
        downsampler = self._Spy(HapticDownsampler())
        pipeline = BtStreamPipeline(
            reservoir=reservoir, downsampler=downsampler)
        backend = BridgeBackend(
            bt if bt is not None else FakeBt(), pipeline=pipeline)
        self.addCleanup(backend.stop_all)
        return backend, reservoir, downsampler

    def test_silence_gate_idle_skips_codecs_and_resumes_on_signal(self):
        backend, reservoir, downsampler = self._new_spy_backend()
        backend.on_iso_out(self._frames(speaker=8000, haptic=4000).tobytes())
        self.assertEqual(_metrics(backend)['mode'],
                         STREAM_MODE_FULL)
        feeds_before = (reservoir.feeds, downsampler.feeds)
        self.assertGreaterEqual(feeds_before[0], 1)
        self.assertGreaterEqual(feeds_before[1], 1)

        # Simulate the 300 ms hangover expiring, then feed silence.
        _restore(backend, audio_active_until=time.monotonic() - 1.0,
                 speaker_active_until=time.monotonic() - 1.0)
        backend.on_iso_out(self._frames().tobytes())
        metrics = _metrics(backend)
        self.assertEqual(metrics['mode'], STREAM_MODE_IDLE)
        self.assertEqual(metrics['stream_idle_transitions'], 1)
        self.assertEqual(reservoir.resets, 1)
        self.assertEqual(downsampler.resets, 1)
        self.assertEqual(
            (reservoir.feeds, downsampler.feeds), feeds_before)
        self.assertEqual(_snapshot(backend)['opus_pending'], [])
        self.assertEqual(_snapshot(backend)['haptic_pending'], [])

        # Further silent blocks stay idle without resetting repeatedly.
        backend.on_iso_out(self._frames().tobytes())
        self.assertEqual(reservoir.resets, 1)
        self.assertEqual(downsampler.resets, 1)

        # The first non-silent block immediately wakes full streaming.
        backend.on_iso_out(self._frames(speaker=8000, haptic=4000).tobytes())
        self.assertEqual(_metrics(backend)['mode'],
                         STREAM_MODE_FULL)
        self.assertEqual(reservoir.feeds, feeds_before[0] + 1)
        self.assertEqual(downsampler.feeds, feeds_before[1] + 1)

    def test_haptics_only_threshold_and_resume_to_full(self):
        backend, reservoir, downsampler = self._new_spy_backend()
        # Low-level samples at or below SILENCE_LEVEL do not count as active.
        _restore(backend, activity_started=True,
                 audio_active_until=time.monotonic() - 1.0,
                 speaker_active_until=time.monotonic() - 1.0)
        quiet = self._frames(speaker=2, haptic=2)
        backend.on_iso_out(quiet.tobytes())
        self.assertEqual(_metrics(backend)['mode'],
                         STREAM_MODE_IDLE)

        # Raw haptic peaks <= 255 cannot produce a non-zero S8 payload and
        # must not keep the stream active.
        low = self._frames(haptic=100)
        backend.on_iso_out(low.tobytes())
        self.assertEqual(_metrics(backend)['mode'],
                         STREAM_MODE_IDLE)

        # Haptic-only signal enters haptics-only mode without speaker window
        # and skips the Opus reservoir entirely.
        backend.on_iso_out(self._frames(haptic=4000).tobytes())
        self.assertEqual(_metrics(backend)['mode'],
                         STREAM_MODE_HAPTICS)
        self.assertEqual(reservoir.feeds, 0)
        self.assertGreaterEqual(downsampler.feeds, 1)

        # Speaker signal immediately restores full mode and feeds both codecs.
        backend.on_iso_out(self._frames(speaker=8000, haptic=4000).tobytes())
        self.assertEqual(_metrics(backend)['mode'],
                         STREAM_MODE_FULL)
        self.assertEqual(reservoir.feeds, 1)
        self.assertGreater(_snapshot(backend)['speaker_active_until'],
                           time.monotonic())

    def test_haptics_only_sends_142_byte_0x32_without_0x36(self):
        bt = FakeBt()
        backend, reservoir, downsampler = self._new_spy_backend(bt)
        _restore(backend, activity_started=True,
                 speaker_active_until=time.monotonic() - 1.0,
                 audio_active_until=time.monotonic() + 1.0)
        backend.start()
        try:
            time.sleep(0.02)
            with bt.lock:
                bt.writes.clear()
            frames = self._frames(haptic=4000).tobytes()
            for _ in range(20):
                backend.on_iso_out(frames)
                time.sleep(0.006)
            deadline = time.monotonic() + 1.0
            while (time.monotonic() < deadline
                   and _metrics(backend)['stream_packets_haptics_only'] < 2):
                time.sleep(0.005)
            metrics = _metrics(backend)
            self.assertEqual(metrics['mode'],
                             STREAM_MODE_HAPTICS)
            self.assertGreaterEqual(
                metrics['stream_packets_haptics_only'], 2)
            self.assertEqual(metrics['opus_discarded'], 0)
            self.assertEqual(metrics['opus_count'], 0)
            self.assertEqual(reservoir.feeds, 0)
            self.assertGreaterEqual(downsampler.feeds, 10)
            with bt.lock:
                writes = list(bt.writes)
            haptics_only = [w for w in writes
                            if len(w) == 142 and w[0] == 0x32]
            full = [w for w in writes
                    if len(w) == 398 and w[0] == 0x36]
            self.assertGreaterEqual(len(haptics_only), 2)
            self.assertEqual(full, [])
            rep = haptics_only[-1]
            self.assertEqual(rep[2:4], b'\x91\x04')
            self.assertEqual(rep[4], 0x66)
            self.assertEqual(
                rep[5:7],
                bytes([hidproto.STREAM_DEFAULT_LATENCY]) * 2)
            self.assertEqual(rep[8:10], b'\x92\x40')
            self.assertTrue(any(rep[10:74]),
                            'haptics-only payload is all silence')
            self.assertEqual(
                bytes(rep[138:142]),
                hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, rep))
            seqs = [w[1] >> 4 for w in haptics_only]
            self.assertEqual(
                seqs[1:],
                [((seqs[0] + offset) & 0x0F)
                 for offset in range(1, len(seqs))])
        finally:
            backend.stop_all()

    def test_mic_enabled_idle_is_gated_and_haptics_only_uses_mic_bit(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        self.addCleanup(backend.stop_all)
        _restore(backend, activity_started=True,
                 audio_active_until=time.monotonic() - 1.0,
                 speaker_active_until=time.monotonic() - 1.0)
        backend.start()
        try:
            time.sleep(0.02)
            backend.on_alt_setting(2, 1)
            time.sleep(0.02)
            self.assertTrue(backend.mic_enabled)
            backend.on_iso_out(self._frames().tobytes())
            self.assertEqual(_metrics(backend)['mode'],
                             STREAM_MODE_IDLE)
            time.sleep(0.03)
            with bt.lock:
                bt.writes.clear()
            time.sleep(0.06)
            with bt.lock:
                quiet = list(bt.writes)
            self.assertFalse(
                [w for w in quiet if w and w[0] in (0x32, 0x36)],
                'mic idle must not emit 0x36/0x32 audio stream packets')

            _restore(backend, audio_active_until=time.monotonic() + 1.0,
                     speaker_active_until=time.monotonic() - 1.0)
            frames = self._frames(haptic=4000).tobytes()
            for _ in range(20):
                backend.on_iso_out(frames)
                time.sleep(0.006)
            deadline = time.monotonic() + 1.0
            while (time.monotonic() < deadline
                   and _metrics(backend)['stream_packets_haptics_only'] < 2):
                time.sleep(0.005)
            self.assertEqual(_metrics(backend)['mode'],
                             STREAM_MODE_HAPTICS)
            with bt.lock:
                writes = list(bt.writes)
            haptics_only = [w for w in writes
                            if len(w) == 142 and w[0] == 0x32
                            and w[3] == 0x04]
            self.assertGreaterEqual(len(haptics_only), 2)
            self.assertTrue(all(w[4] == 0x67 for w in haptics_only),
                            'haptics-only 0x32 must carry mic flag')
            self.assertFalse(
                [w for w in writes if len(w) == 398 and w[0] == 0x36])
        finally:
            backend.stop_all()

    def test_haptics_only_write_failure_falls_back_to_0x36(self):
        class RejectHapticsOnlyBt(FakeBt):
            def __init__(self):
                super().__init__()
                self.rejected = 0

            def write_report(self, data):
                if (len(data) == 142 and data[0] == 0x32
                        and data[3] == 0x04):
                    with self.lock:
                        self.rejected += 1
                    raise OSError('0x32 haptics-only rejected')
                return super().write_report(data)

        bt = RejectHapticsOnlyBt()
        backend = BridgeBackend(bt)
        self.addCleanup(backend.stop_all)
        _restore(backend, activity_started=True,
                 speaker_active_until=time.monotonic() - 1.0,
                 audio_active_until=time.monotonic() + 1.0)
        backend.start()
        try:
            frames = self._frames(haptic=4000).tobytes()
            for _ in range(12):
                backend.on_iso_out(frames)
                time.sleep(0.006)
            deadline = time.monotonic() + 1.0
            while (time.monotonic() < deadline
                   and _metrics(backend)['stream_packets_full'] < 1):
                time.sleep(0.005)
            self.assertGreaterEqual(bt.rejected, 1)
            metrics = _metrics(backend)
            self.assertEqual(metrics['haptics_only_write_errors'], 1)
            self.assertFalse(metrics['haptics_only_available'])
            self.assertEqual(metrics['mode'], STREAM_MODE_FULL)
            self.assertFalse(backend.stop.is_set(),
                             '0x32 fallback must not kill the bridge')
            self.assertGreaterEqual(metrics['stream_packets_full'], 1)
            with bt.lock:
                writes = list(bt.writes)
            self.assertTrue(
                any(len(w) == 398 and w[0] == 0x36 for w in writes))
            self.assertFalse(
                [w for w in writes
                 if len(w) == 142 and w[0] == 0x32 and w[3] == 0x04])
        finally:
            backend.stop_all()

    def test_stop_all_from_haptics_only_cleans_up(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        self.addCleanup(backend.stop_all)
        _restore(backend, activity_started=True,
                 speaker_active_until=time.monotonic() - 1.0,
                 audio_active_until=time.monotonic() + 1.0)
        backend.start()
        frames = self._frames(haptic=4000).tobytes()
        for _ in range(12):
            backend.on_iso_out(frames)
            time.sleep(0.006)
        deadline = time.monotonic() + 1.0
        while (time.monotonic() < deadline
               and _metrics(backend)['stream_packets_haptics_only'] < 1):
            time.sleep(0.005)
        self.assertEqual(_metrics(backend)['mode'],
                         STREAM_MODE_HAPTICS)
        backend.stop_all()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and backend.threads:
            time.sleep(0.005)
        self.assertTrue(backend.stop.is_set())
        self.assertEqual(backend.threads, [])
        with bt.lock:
            writes = list(bt.writes)
        self.assertTrue(any(
            len(w) == 142 and w[0] == 0x32 and w[3] == 0x01
            and not (w[4] & 0x01) for w in writes),
            'no mic-off control report on stop_all from haptics-only')
        self.assertTrue(any(
            len(w) == 78 and w[0] == 0x31
            and bytes(w[13:24]) == bytes([0x05] + [0] * 10)
            for w in writes), 'no trigger-off report on stop_all')

    def test_idle_stops_wire_and_resumes_first_signal(self):
        bt = FakeBt()
        backend = BridgeBackend(bt)
        self.addCleanup(backend.stop_all)
        backend.start()
        try:
            time.sleep(0.02)
            with bt.lock:
                bt.writes.clear()
            active = self._frames(speaker=8000, haptic=4000).tobytes()
            for _ in range(4):
                backend.on_iso_out(active)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                with bt.lock:
                    if any(len(w) == 398 and w[0] == 0x36
                           for w in bt.writes):
                        break
                time.sleep(0.005)
            self.assertEqual(_metrics(backend)['mode'],
                             STREAM_MODE_FULL)
            self.assertGreaterEqual(_metrics(backend)['stream_packets_full'], 1)

            # Expire both windows; a silent block transitions to idle and
            # clears queued packets, after which the stream goes quiet.
            _restore(backend, audio_active_until=time.monotonic() - 1.0,
                     speaker_active_until=time.monotonic() - 1.0)
            backend.on_iso_out(self._frames().tobytes())
            self.assertEqual(_metrics(backend)['mode'],
                             STREAM_MODE_IDLE)
            time.sleep(0.03)
            with bt.lock:
                bt.writes.clear()
            time.sleep(0.06)
            with bt.lock:
                quiet = list(bt.writes)
            self.assertFalse(
                [w for w in quiet if w and w[0] in (0x32, 0x36)],
                'audio stream kept transmitting while idle')

            # First non-silent blocks resume full streaming.
            for _ in range(4):
                backend.on_iso_out(active)
            self.assertEqual(_metrics(backend)['mode'],
                             STREAM_MODE_FULL)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                with bt.lock:
                    if any(len(w) == 398 and w[0] == 0x36
                           for w in bt.writes):
                        break
                time.sleep(0.005)
            with bt.lock:
                resumed = [w for w in bt.writes
                           if len(w) == 398 and w[0] == 0x36]
            self.assertTrue(resumed, 'stream did not resume after signal')
        finally:
            backend.stop_all()

    def test_codec_reset_discards_partial_history(self):
        from ds5.btcodec import HapticDownsampler, SpeakerReservoir
        speaker = SpeakerReservoir()
        haptic = HapticDownsampler()
        try:
            frame = self._frames(speaker=8000, haptic=4000, frames=480)
            speaker.feed(frame[:, 0], frame[:, 1])
            haptic.feed(frame[:, 2], frame[:, 3])
            speaker.reset()
            haptic.reset()
            self.assertEqual(speaker._ring.shape[0], 0)
            self.assertEqual(haptic._ring.shape[0], 0)
            # After reset, one 10 ms block cannot yet produce a full packet.
            self.assertEqual(
                speaker.feed(frame[:, 0], frame[:, 1]), [])
            self.assertEqual(
                haptic.feed(frame[:, 2], frame[:, 3]), [])
        finally:
            speaker.close()


class BridgeObservationTests(unittest.TestCase):
    def test_backend_mic_summary_is_scalar_lock_free_and_not_mic_status(self):
        backend = BridgeBackend(FakeBt())
        self.addCleanup(backend.close)
        backend.mic_packets = 7
        backend.mic_enabled = True
        backend.mic_status = mock.Mock(
            side_effect=AssertionError('mic_status must not be called'))
        with mock.patch.object(
                backend, 'mic_status',
                side_effect=AssertionError('mic_status called')):
            summary = backend.mic_summary()
        self.assertEqual(summary, {
            'packets': 7, 'enabled': True, 'stream_active': True})
        summary['packets'] = 99
        self.assertEqual(backend.mic_summary()['packets'], 7)

        # No backend lock is acquired: another thread holding backend.lock
        # cannot block the summary.
        acquired = threading.Event()
        release = threading.Event()

        def hold_lock():
            with backend.lock:
                acquired.set()
                release.wait(2.0)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(acquired.wait(1.0))
        try:
            result = {}
            worker = threading.Thread(
                target=lambda: result.setdefault(
                    'value', backend.mic_summary()),
                daemon=True)
            worker.start()
            worker.join(0.5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(result['value']['packets'], 7)
        finally:
            release.set()
            holder.join(2.0)

        backend.stop.set()
        self.assertEqual(backend.mic_summary(), {
            'packets': 7, 'enabled': True, 'stream_active': False})

    def test_bridge_mic_summary_and_status_pass_through(self):
        bridge = Bridge()
        self.assertIsNone(bridge.mic_summary())
        self.assertIsNone(bridge.mic_status())

        shared = {'packets': 3, 'enabled': False, 'stream_active': False}
        raw_status = {'active': True, 'level': 0.25}
        backend = types.SimpleNamespace(
            mic_summary=lambda: shared,
            mic_status=lambda: raw_status)
        bridge.backend = backend
        summary = bridge.mic_summary()
        self.assertEqual(summary, shared)
        self.assertIsNot(summary, shared)
        summary['packets'] = 100
        self.assertEqual(shared['packets'], 3)
        self.assertIs(bridge.mic_status(), raw_status)
        self.assertEqual(bridge.mic_status(), raw_status)
        observe = bridge.observe(include_metrics=False)
        self.assertTrue(observe['backend_present'])
        self.assertTrue(observe['mic_status_available'])

        # A backend returning None is distinguishable from missing backend
        # via observe's backend_present/mic_status_available fields.
        bridge.backend = types.SimpleNamespace(
            mic_summary=lambda: None, mic_status=lambda: None)
        self.assertIsNone(bridge.mic_summary())
        self.assertIsNone(bridge.mic_status())
        observe = bridge.observe(include_metrics=False)
        self.assertTrue(observe['backend_present'])
        self.assertTrue(observe['mic_status_available'])
        self.assertIsNone(observe['mic'])

        bridge.backend = types.SimpleNamespace()
        self.assertIsNone(bridge.mic_summary())
        self.assertIsNone(bridge.mic_status())
        observe = bridge.observe(include_metrics=False)
        self.assertTrue(observe['backend_present'])
        self.assertFalse(observe['mic_status_available'])

        def bad_summary():
            raise RuntimeError('summary failed')

        def bad_status():
            raise ValueError('status failed')

        bridge.backend = types.SimpleNamespace(
            mic_summary=bad_summary, mic_status=bad_status)
        self.assertIsNone(bridge.mic_summary())
        with self.assertRaises(ValueError):
            bridge.mic_status()

    def test_observe_fields_no_lock_no_side_effect_and_isolation(self):
        bridge = Bridge()
        backend = types.SimpleNamespace(
            stop=threading.Event(),
            error='backend boom',
            feature_error='feature boom',
            bt_write_error=None,
            mic_status=lambda: {'active': True, 'level': 0.5},
            mic_summary=lambda: {
                'packets': 6, 'enabled': True, 'stream_active': True},
        )
        metrics_calls = []

        def debug_metrics():
            metrics_calls.append(True)
            return {'stream_mode': 'full', 'packets_full': 2}

        backend.debug_metrics = debug_metrics
        bridge.backend = backend
        bridge._running = True
        bridge._error = 'stored boom'
        bridge.driver_state = 'detached'
        bridge.driver_error = 'driver boom'
        bridge.cleanup_errors = ['cleanup boom']
        bridge._backend_errors = ['history boom']

        # Hold Bridge.lock in another thread: observe must not block.
        acquired = threading.Event()
        release = threading.Event()

        def hold_lock():
            with bridge.lock:
                acquired.set()
                release.wait(2.0)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(acquired.wait(1.0))
        try:
            holder_result = {}
            worker = threading.Thread(
                target=lambda: holder_result.setdefault(
                    'obs', bridge.observe(include_metrics=True)),
                daemon=True)
            worker.start()
            worker.join(1.0)
            self.assertFalse(worker.is_alive(),
                             'Bridge.observe blocked on Bridge.lock')
            obs = holder_result['obs']
        finally:
            release.set()
            holder.join(2.0)

        self.assertTrue(obs['running'])
        self.assertTrue(obs['backend_present'])
        self.assertTrue(obs['mic_status_available'])
        self.assertEqual(obs['metrics'], {
            'stream_mode': 'full', 'packets_full': 2})
        self.assertEqual(obs['mic'], {
            'packets': 6, 'enabled': True, 'stream_active': True})
        self.assertEqual(obs['driver_state'], 'detached')
        self.assertEqual(obs['driver_error'], 'driver boom')
        self.assertEqual(obs['cleanup_errors'], ['cleanup boom'])
        obs['cleanup_errors'].append('mutated')
        self.assertEqual(bridge.cleanup_errors, ['cleanup boom'])
        for token in ('stored boom', 'backend boom', 'feature boom',
                      'driver boom', 'cleanup boom', 'history boom'):
            self.assertIn(token, obs['error'])
        self.assertEqual(len(metrics_calls), 1)

        # include_metrics=False never calls debug_metrics.
        obs = bridge.observe(include_metrics=False)
        self.assertEqual(obs['metrics'], {})
        self.assertEqual(len(metrics_calls), 1)
        self.assertEqual(obs['mic']['packets'], 6)

        # Metrics/error handling is isolated from mic summary.
        backend.debug_metrics = mock.Mock(side_effect=RuntimeError('metrics'))
        obs = bridge.observe(include_metrics=True)
        self.assertEqual(obs['metrics'], {})
        self.assertEqual(obs['mic']['packets'], 6)
        backend.mic_summary = mock.Mock(side_effect=RuntimeError('mic'))
        obs = bridge.observe(include_metrics=True)
        self.assertIsNone(obs['mic'])
        self.assertEqual(obs['metrics'], {})

        # Dead backend/stop intermediate state: running is false and
        # observe must not write the Bridge._error side-effect field.
        bridge2 = Bridge()
        stop = threading.Event()
        stop.set()
        backend2 = types.SimpleNamespace(
            stop=stop, error='bt link lost',
            mic_status=lambda: None,
            mic_summary=lambda: {
                'packets': 1, 'enabled': True, 'stream_active': False})
        bridge2.backend = backend2
        bridge2._running = True
        bridge2._error = None
        obs = bridge2.observe(include_metrics=False)
        self.assertFalse(obs['running'])
        self.assertTrue(obs['backend_present'])
        self.assertTrue(obs['mic_status_available'])
        self.assertIn('bt link lost', obs['error'])
        self.assertIsNone(bridge2._error)
        self.assertEqual(obs['mic']['stream_active'], False)

        # No backend: pure running requires backend presence.
        bridge3 = Bridge()
        bridge3._running = True
        bridge3._error = 'stored only'
        obs = bridge3.observe(include_metrics=True)
        self.assertFalse(obs['running'])
        self.assertFalse(obs['backend_present'])
        self.assertFalse(obs['mic_status_available'])
        self.assertEqual(obs['metrics'], {})
        self.assertIsNone(obs['mic'])
        self.assertEqual(obs['error'], 'stored only')

    def test_observe_isolates_hostile_backend_getters(self):
        class HostileBackend:
            @property
            def stop(self):
                raise RuntimeError('stop boom')

            @property
            def mic_status(self):
                raise RuntimeError('mic_status boom')

            @property
            def error(self):
                raise RuntimeError('error boom')

            @property
            def feature_error(self):
                raise RuntimeError('feature_error boom')

            @property
            def bt_write_error(self):
                raise RuntimeError('bt_write_error boom')

            def debug_metrics(self):
                raise RuntimeError('metrics boom')

            def mic_summary(self):
                raise RuntimeError('summary boom')

        bridge = Bridge()
        bridge.backend = HostileBackend()
        bridge._running = True
        bridge._error = 'stored bridge error'
        bridge.driver_error = 'driver error'
        bridge.cleanup_errors = ['cleanup error']
        obs = bridge.observe(include_metrics=True)
        self.assertEqual(set(obs), {
            'running', 'backend_present', 'mic_status_available', 'error',
            'driver_state', 'driver_error', 'cleanup_errors', 'metrics',
            'mic'})
        self.assertTrue(obs['running'])
        self.assertTrue(obs['backend_present'])
        self.assertFalse(obs['mic_status_available'])
        self.assertEqual(obs['metrics'], {})
        self.assertIsNone(obs['mic'])
        for token in ('stored bridge error', 'driver error',
                      'cleanup error'):
            self.assertIn(token, obs['error'])
        self.assertEqual(bridge._error, 'stored bridge error')

        # A single hostile backend field must not discard sibling fields.
        class PartialBackend:
            @property
            def stop(self):
                return threading.Event()

            @property
            def error(self):
                raise RuntimeError('error getter boom')

            feature_error = 'feature error survives'
            bt_write_error = None

            def debug_metrics(self):
                return {'stream_mode': 'full'}

            def mic_summary(self):
                return {
                    'packets': 4, 'enabled': True, 'stream_active': True}

            @property
            def mic_status(self):
                raise RuntimeError('mic status getter boom')

        bridge2 = Bridge()
        bridge2.backend = PartialBackend()
        bridge2._running = True
        obs = bridge2.observe(include_metrics=True)
        self.assertTrue(obs['running'])
        self.assertTrue(obs['backend_present'])
        self.assertFalse(obs['mic_status_available'])
        self.assertEqual(obs['metrics'], {'stream_mode': 'full'})
        self.assertEqual(obs['mic'], {
            'packets': 4, 'enabled': True, 'stream_active': True})
        self.assertIn('feature error survives', obs['error'])

        # A hostile backend property on Bridge itself degrades cleanly.
        class HostileBridge(Bridge):
            @property
            def backend(self):
                raise RuntimeError('backend property boom')

            @backend.setter
            def backend(self, value):
                pass

        hostile = HostileBridge()
        hostile._running = True
        obs = hostile.observe(include_metrics=True)
        self.assertEqual(set(obs), {
            'running', 'backend_present', 'mic_status_available', 'error',
            'driver_state', 'driver_error', 'cleanup_errors', 'metrics',
            'mic'})
        self.assertFalse(obs['backend_present'])
        self.assertFalse(obs['mic_status_available'])
        self.assertFalse(obs['running'])
        self.assertEqual(obs['metrics'], {})
        self.assertIsNone(obs['mic'])


if __name__ == '__main__':
    unittest.main()
