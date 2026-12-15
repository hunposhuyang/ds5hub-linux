"""Unit tests for the Bluetooth -> virtual USB bridge backend (no root, no hardware)."""
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import hidproto  # noqa: E402
from ds5.bridge import BridgeBackend  # noqa: E402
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
        for i in range(10):
            self.submit(sock, i + 1, proto.USBIP_DIR_OUT, 1, out_data=frames.tobytes())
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


class BridgeMicTest(unittest.TestCase):
    def setUp(self):
        self.bt = FakeBt()
        self.backend = BridgeBackend(self.bt)
        self.backend.start()
        self.addCleanup(self.backend.stop_all)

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


    def test_stream_report_mic_flag(self):
        rep = bytearray(self.backend.stream.build(common47=bytes(47), haptics64=bytes(64), opus200=bytes(200), mic=True))
        self.assertEqual(rep[2], 0x90)
        # 0x91 block starts at byte 67; its payload byte 2 carries the mic bit.
        self.assertEqual(rep[67], 0x91)
        self.assertEqual(rep[67 + 2], 0xFF)
        rep_off = bytearray(self.backend.stream.build(common47=bytes(47), haptics64=bytes(64), opus200=bytes(200), mic=False))
        self.assertEqual(rep_off[67 + 2], 0xFE)


if __name__ == '__main__':
    unittest.main()
