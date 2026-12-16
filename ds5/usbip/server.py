"""Userspace USB/IP server emulating a USB DualSense composite device.

Runs a TCP server on 127.0.0.1:3240 (configurable) speaking USB/IP 0x0111
so the Linux vhci-hcd driver can attach it as a virtual USB device.

Wire format details follow Linux drivers/usb/usbip: all multi-byte header
fields are big-endian; the USB setup packet is the raw 8 little-endian USB
bytes from the URB.
"""

from __future__ import annotations

import argparse
import heapq
import logging
import socket
import time
import struct
import threading
from dataclasses import dataclass, field
from typing import Any

from . import descriptors as descriptor_mod
from .protocol import (
    CMD_SUBMIT,
    CMD_UNLINK,
    HEADER_SIZE,
    ISO_DESCRIPTOR_SIZE,
    NON_ISO_PACKETS,
    OP_REQ_DEVLIST,
    OP_REQ_IMPORT,
    STATUS_ECONNRESET,
    STATUS_OK,
    STATUS_STALL,
    USBIP_DIR_IN,
    USBIP_DIR_OUT,
    USBIP_MAX_ISO_PACKETS,
    USBIP_MAX_TRANSFER,
    USBIP_VERSION,
    IsoPacket,
    UsbipDevice,
    UsbipInterface,
    decode_cmd_unlink,
    decode_iso_packets,
    decode_op_header,
    decode_submit_header,
    encode_op_rep_devlist,
    encode_op_rep_import,
    encode_ret_submit,
    encode_ret_unlink,
    is_non_iso,
)

log = logging.getLogger(__name__)

UAC_MUTE = 0x01
UAC_VOLUME = 0x02
UAC_AUDIO_UNITS = (2, 5)
# (min, max, resolution) for volume controls in signed Q8.8 dB.
UAC_VOLUME_RANGES = {
    2: (-25600, 0, 256),
    5: (0, 12288, 122),
}
UAC_SAMPLING_FREQ = 48000


class DeviceBackend:
    """Callback interface for the emulated DualSense.

    Subclass and override the methods you need.  The default implementation
    is silent and returns no HID input reports, which lets the server run
    standalone.
    """

    def on_hid_out(self, report: bytes) -> None:
        """Host sent an output report (0x02) on interrupt EP 0x03."""

    def take_hid_in(self, maxlen: int) -> bytes | None:
        """Return the next input report (0x01) for interrupt EP 0x84.

        Returning None causes a zero-length successful completion.
        """
        return None

    def on_iso_out(self, frames: bytes) -> None:
        """Host sent 4ch S16LE 48 kHz audio on ISO OUT EP 0x01."""

    def submit_iso_out(self, frames: bytes) -> None:
        """Queue or run an ISO OUT frame for EP 0x01.

        The default runs on_iso_out inline. Backends with expensive ISO OUT
        processing override this method to decouple it from the URB loop.
        """
        self.on_iso_out(frames)

    def fill_iso_in(self, max_bytes: int) -> bytes:
        """Return 2ch S16LE 48 kHz microphone audio for ISO IN EP 0x82."""
        return bytes(max(0, max_bytes))

    def on_audio_control(
        self, unit: int, selector: int, channel: int, value: int
    ) -> Any:
        """UAC1 SET_CUR/GET_CUR on feature unit 2 or 5.

        selector 1 = mute (value 0/1), selector 2 = volume (signed Q8.8 dB).
        The return value is ignored for SET_CUR; for GET_CUR a non-None
        return value overrides the server's cached value.
        """
        return None

    def get_audio_control(self, unit: int, selector: int, channel: int) -> Any:
        """Optional GET_CUR override; return None to use the cached value."""
        return None

    def get_feature_report(self, report_id: int, length: int) -> bytes | None:
        """HID feature GET_REPORT (0x05 calibration, 0x09 pairing, 0x20 info).

        Return None to stall the control request.
        """
        return None

    def set_feature_report(self, report_id: int, data: bytes) -> bool:
        """HID feature SET_REPORT; return True to ACK, False to stall."""
        return False


@dataclass
class _Session:
    configuration: int = 0
    alternate_settings: dict[int, int] = field(
        default_factory=lambda: {0: 0, 1: 0, 2: 0, 3: 0}
    )
    hid_idle: int = 0
    hid_protocol: int = 1


def _recv_exact(sock: socket.socket, size: int) -> bytes | None:
    if size == 0:
        return b""
    chunks = bytearray()
    while len(chunks) < size:
        try:
            chunk = sock.recv(size - len(chunks))
        except (ConnectionResetError, BrokenPipeError):
            return None
        if not chunk:
            return None
        chunks += chunk
    return bytes(chunks)


def _iso_response_packets(
    iso_packets: list[IsoPacket], actual_length: int, status: int
) -> list[IsoPacket]:
    result: list[IsoPacket] = []
    for packet in iso_packets:
        packet_actual = 0
        if status == STATUS_OK:
            if actual_length >= packet.offset + packet.length:
                packet_actual = packet.length
            elif actual_length > packet.offset:
                packet_actual = actual_length - packet.offset
        result.append(IsoPacket(packet.offset, packet.length, packet_actual, status))
    return result


_DBG_COUNT = {}


def _dbg(tag, msg):
    import os
    if not os.environ.get('DS5_BRIDGE_DEBUG'):
        return
    n = _DBG_COUNT.get(tag, 0)
    _DBG_COUNT[tag] = n + 1
    if n < 30:
        import sys, time
        print(f'[usbip {time.monotonic():.3f} {tag}] {msg}', file=sys.stderr, flush=True)


class UsbipServer:
    """Threaded USB/IP server for one emulated DualSense."""

    def __init__(
        self,
        backend: DeviceBackend | None = None,
        host: str = "127.0.0.1",
        port: int = 3240,
        *,
        descriptors: dict[str, Any] | None = None,
        busid: str = "1-1",
        device: UsbipDevice | None = None,
        trace: bool = False,
    ) -> None:
        self.backend = backend if backend is not None else DeviceBackend()
        self.host = host
        self.port = port
        self.busid = busid
        self._trace = trace
        self.descriptors = (
            descriptors if descriptors is not None else descriptor_mod.load_descriptors()
        )
        self.device = device if device is not None else self._make_device(busid)
        if device is None:
            self.device.busid = busid
            self.device.path = f"/sys/devices/platform/dualsense-linux/usb1/{busid}"

        self._listen_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._clients: set[socket.socket] = set()
        self._clients_lock = threading.Lock()
        self._client_threads: list[threading.Thread] = []
        self._audio_state: dict[tuple[int, int, int], int] = {}
        self._audio_lock = threading.Lock()
        self._pace_cv = threading.Condition()
        self._pace_heap: list = []
        self._pace_seq = 0
        self._iso_clock: dict[tuple[int, int], float] = {}
        self._iso_frames: dict[tuple[int, int], tuple[int, int]] = {}
        self._send_locks: dict[int, threading.Lock] = {}
        self._pacer: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------

    def _make_device(self, busid: str) -> UsbipDevice:
        dd = self.descriptors["device_descriptor"]
        cd = self.descriptors["configuration_descriptor"]
        parsed = descriptor_mod.parse_configuration(cd)
        interfaces = tuple(
            UsbipInterface(iface.interface_class, iface.sub_class, iface.protocol)
            for iface in parsed.interfaces
        )
        return UsbipDevice(
            path=f"/sys/devices/platform/dualsense-linux/usb1/{busid}",
            busid=busid,
            busnum=1,
            devnum=1,
            speed=3,  # USB_SPEED_HIGH
            idVendor=dd[8] | (dd[9] << 8),
            idProduct=dd[10] | (dd[11] << 8),
            bcdDevice=dd[12] | (dd[13] << 8),
            bDeviceClass=dd[4],
            bDeviceSubClass=dd[5],
            bDeviceProtocol=dd[6],
            bConfigurationValue=parsed.configuration_value,
            bNumConfigurations=dd[17],
            bNumInterfaces=parsed.num_interfaces,
            interfaces=interfaces,
        )

    def start(self) -> "UsbipServer":
        if self._accept_thread is not None and self._accept_thread.is_alive():
            return self
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.host, self.port))
            sock.listen(8)
            sock.settimeout(0.2)
        except Exception:
            sock.close()
            raise
        self._listen_sock = sock
        self.port = sock.getsockname()[1]
        self._stop_event.clear()
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="ds5-usbip-accept", daemon=True
        )
        self._accept_thread.start()
        if self._pacer is None or not self._pacer.is_alive():
            self._pacer = threading.Thread(
                target=self._pacer_loop, name="ds5-usbip-pacer", daemon=True
            )
            self._pacer.start()
        return self

    def stop(self) -> None:
        self._stop_event.set()
        with self._pace_cv:
            self._pace_cv.notify_all()
        listen = self._listen_sock
        self._listen_sock = None
        if listen is not None:
            try:
                listen.close()
            except OSError:
                pass
        with self._clients_lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client.close()
            except OSError:
                pass
        if self._accept_thread is not None and self._accept_thread.is_alive():
            self._accept_thread.join(timeout=2.0)
        with self._clients_lock:
            threads = list(self._client_threads)
        current = threading.current_thread()
        for thread in threads:
            if thread is not current and thread.is_alive():
                thread.join(timeout=1.0)
        pacer = self._pacer
        if pacer is not None and pacer is not current and pacer.is_alive():
            pacer.join(timeout=2.0)
        if pacer is None or not pacer.is_alive():
            self._pacer = None
        with self._pace_cv:
            self._pace_heap.clear()
            self._iso_clock.clear()
            self._iso_frames.clear()

    def serve_forever(self) -> None:
        self.start()
        try:
            while not self._stop_event.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def __enter__(self) -> "UsbipServer":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    # -- networking --------------------------------------------------------

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            listen = self._listen_sock
            if listen is None:
                break
            try:
                client, _addr = listen.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            with self._clients_lock:
                self._clients.add(client)
            thread = threading.Thread(
                target=self._client_entry,
                args=(client,),
                name="ds5-usbip-client",
                daemon=True,
            )
            self._client_threads.append(thread)
            thread.start()

    def _client_entry(self, client: socket.socket) -> None:
        try:
            self._handle_client(client)
        except (OSError, ValueError) as exc:
            if self._trace:
                log.debug("usbip client error: %s", exc)
        finally:
            with self._clients_lock:
                self._clients.discard(client)
            try:
                client.close()
            except OSError:
                pass

    def _handle_client(self, client: socket.socket) -> None:
        raw = _recv_exact(client, 8)
        if raw is None:
            return
        try:
            version, code, _status = decode_op_header(raw)
        except ValueError:
            return
        if version != USBIP_VERSION:
            return

        if code == OP_REQ_DEVLIST:
            client.sendall(encode_op_rep_devlist([self.device]))
            return

        if code == OP_REQ_IMPORT:
            busid_raw = _recv_exact(client, 32)
            if busid_raw is None:
                return
            wanted = busid_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            if wanted != self.device.busid:
                client.sendall(encode_op_rep_import(None, status=1))
                return
            client.sendall(encode_op_rep_import(self.device, status=0))
            self._urb_loop(client)
            return

    # -- URB loop ----------------------------------------------------------

    def _reset_alternates(self, session: _Session) -> None:
        session.alternate_settings = {0: 0, 1: 0, 2: 0, 3: 0}
        self._backend_call("on_alt_setting", 2, 0)

    def _urb_loop(self, client: socket.socket) -> None:
        session = _Session()
        try:
            self._urb_loop_body(client, session)
        finally:
            self._reset_alternates(session)

    def _urb_loop_body(self, client: socket.socket, session: _Session) -> None:
        while not self._stop_event.is_set():
            header = _recv_exact(client, HEADER_SIZE)
            if header is None:
                return
            command = struct.unpack_from(">I", header, 0)[0]

            if command == CMD_UNLINK:
                outer_seq, victim = decode_cmd_unlink(header)
                self._cancel_iso(client, victim)
                self._send(client, encode_ret_unlink(outer_seq, STATUS_ECONNRESET))
                continue

            if command != CMD_SUBMIT:
                return

            try:
                submit = decode_submit_header(header)
            except ValueError:
                return

            length = submit.transfer_buffer_length
            if length < 0 or length > USBIP_MAX_TRANSFER:
                return
            if not is_non_iso(submit.number_of_packets):
                if (
                    submit.number_of_packets < 0
                    or submit.number_of_packets > USBIP_MAX_ISO_PACKETS
                ):
                    return

            if (submit.ep & 0x0F) not in (0, 4):
                _dbg('urb', f'ep=0x{submit.ep:02x} dir={submit.direction} len={length} np={submit.number_of_packets} iso={submit.is_iso}')
            out_data = b""
            if submit.direction == USBIP_DIR_OUT and length > 0:
                received = _recv_exact(client, length)
                if received is None:
                    return
                out_data = received

            iso_packets: list[IsoPacket] = []
            if submit.is_iso:
                count = submit.number_of_packets
                iso_raw = _recv_exact(client, count * ISO_DESCRIPTOR_SIZE)
                if iso_raw is None:
                    return
                iso_packets = decode_iso_packets(iso_raw, count)

            reply = self._dispatch_urb(session, submit, out_data, iso_packets)
            ep_no = submit.ep & 0x0F
            if submit.is_iso and ep_no in (1, 2) and submit.number_of_packets > 0:
                self._enqueue_iso(client, (ep_no, submit.direction),
                                  submit.number_of_packets, submit.seqnum, reply,
                                  submit.start_frame)
            else:
                self._send(client, reply)

    def _send(self, client: socket.socket, data: bytes) -> None:
        lock = self._send_locks.setdefault(id(client), threading.Lock())
        with lock:
            client.sendall(data)

    # USB SOF frame numbers are 1 ms units and wrap at 11 bits.
    ISO_FRAME_SECONDS = 0.001
    ISO_FRAME_MASK = 0x7FF
    ISO_MAX_FRAME_GAP = 200

    def _enqueue_iso(self, client, ep_key, n_packets, seqnum, reply,
                     start_frame=0) -> None:
        now = time.monotonic()
        packets = max(1, int(n_packets))
        duration = packets * self.ISO_FRAME_SECONDS
        frame = int(start_frame) & self.ISO_FRAME_MASK
        with self._pace_cv:
            next_due = self._iso_clock.get(ep_key)
            if next_due is None:
                due = now
            else:
                due = max(now, next_due)
                prev = self._iso_frames.get(ep_key)
                if prev is not None:
                    prev_frame, prev_packets = prev
                    delta = (frame - prev_frame) & self.ISO_FRAME_MASK
                    if 0 < delta <= self.ISO_MAX_FRAME_GAP:
                        gap = delta - prev_packets
                        if gap > 0:
                            due = max(now, next_due
                                      + gap * self.ISO_FRAME_SECONDS)
            self._iso_clock[ep_key] = due + duration
            self._iso_frames[ep_key] = (frame, packets)
            self._pace_seq += 1
            heapq.heappush(self._pace_heap, [due, self._pace_seq, client, seqnum, reply])
            self._pace_cv.notify()

    def _cancel_iso(self, client, victim_seqnum) -> bool:
        with self._pace_cv:
            for i, item in enumerate(self._pace_heap):
                if item[2] is client and item[3] == victim_seqnum:
                    del self._pace_heap[i]
                    heapq.heapify(self._pace_heap)
                    return True
        return False

    def _pacer_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._pace_cv:
                if not self._pace_heap:
                    self._pace_cv.wait(0.05)
                    continue
                due = self._pace_heap[0][0]
                wait = due - time.monotonic()
                if wait > 0:
                    self._pace_cv.wait(min(wait, 0.005))
                    continue
                _due, _seq, client, _seqnum, reply = heapq.heappop(self._pace_heap)
            try:
                self._send(client, reply)
            except OSError:
                pass

    def _backend_call(self, name: str, *args: Any) -> Any:
        fn = getattr(self.backend, name, None)
        if fn is None:
            return None
        try:
            return fn(*args)
        except Exception:
            if self._trace:
                log.exception("backend.%s failed", name)
            return None

    def _dispatch_urb(
        self,
        session: _Session,
        submit: Any,
        out_data: bytes,
        iso_packets: list[IsoPacket],
    ) -> bytes:
        ep_number = submit.ep & 0x0F
        direction = submit.direction
        packets = submit.number_of_packets

        # Control endpoint 0.
        if ep_number == 0:
            status, in_data = self._handle_control(
                session, submit.setup, out_data, submit.transfer_buffer_length
            )
            if status != STATUS_OK:
                return encode_ret_submit(
                    submit.seqnum,
                    status,
                    0,
                    number_of_packets=NON_ISO_PACKETS,
                )
            if submit.setup and (submit.setup[0] & 0x80):
                payload = bytes(in_data)
                actual = len(payload)
            else:
                payload = b""
                actual = submit.transfer_buffer_length
            return encode_ret_submit(
                submit.seqnum,
                STATUS_OK,
                actual,
                number_of_packets=NON_ISO_PACKETS,
                payload=payload,
            )

        endpoint_address = ep_number | (0x80 if direction == USBIP_DIR_IN else 0)

        # ISO OUT: EP 0x01, 4ch S16LE 48 kHz.
        if endpoint_address == 0x01 and direction == USBIP_DIR_OUT:
            self._backend_call("submit_iso_out", bytes(out_data))
            status = STATUS_OK
            actual = len(out_data)
            iso_reply = (
                _iso_response_packets(iso_packets, actual, status)
                if submit.is_iso
                else None
            )
            return encode_ret_submit(
                submit.seqnum,
                status,
                actual,
                start_frame=submit.start_frame,
                number_of_packets=packets,
                payload=b"",
                iso_packets=iso_reply,
            )

        # ISO IN: EP 0x82, 2ch S16LE 48 kHz microphone.
        if endpoint_address == 0x82 and direction == USBIP_DIR_IN:
            if submit.is_iso and iso_packets:
                chunks = self._backend_call(
                    "fill_iso_in_packets", [p.length for p in iso_packets]
                )
                if chunks is not None:
                    _dbg('iso_in', f'n={len(iso_packets)} sizes={[p.length for p in iso_packets][:4]} chunks={[len(c) for c in chunks][:4]}')
                    payload = bytearray()
                    iso_reply = []
                    for packet, chunk in zip(iso_packets, chunks):
                        data = bytes(chunk)[:packet.length]
                        iso_reply.append(
                            IsoPacket(len(payload), packet.length, len(data), STATUS_OK)
                        )
                        payload.extend(data)
                    payload = bytes(payload)
                    return encode_ret_submit(
                        submit.seqnum,
                        STATUS_OK,
                        len(payload),
                        start_frame=submit.start_frame,
                        number_of_packets=packets,
                        payload=payload,
                        iso_packets=iso_reply,
                    )
            _dbg('iso_in_fallback', f'is_iso={submit.is_iso} n={len(iso_packets)} len={submit.transfer_buffer_length}')
            requested = max(0, submit.transfer_buffer_length)
            filled = self._backend_call("fill_iso_in", requested)
            if filled is None:
                filled = bytes(requested)
            try:
                filled = bytes(filled)
            except TypeError:
                filled = bytes(requested)
            if len(filled) >= requested:
                payload = filled[:requested]
            else:
                # Keep the ISO IN completion at the host-requested length;
                # missing audio is silence.
                payload = filled + bytes(requested - len(filled))
            actual = len(payload)
            iso_reply = (
                _iso_response_packets(iso_packets, actual, STATUS_OK)
                if submit.is_iso
                else None
            )
            return encode_ret_submit(
                submit.seqnum,
                STATUS_OK,
                actual,
                start_frame=submit.start_frame,
                number_of_packets=packets,
                payload=payload,
                iso_packets=iso_reply,
            )

        # HID interrupt OUT: EP 0x03, report 0x02.
        if endpoint_address == 0x03 and direction == USBIP_DIR_OUT:
            self._backend_call("on_hid_out", bytes(out_data))
            return encode_ret_submit(
                submit.seqnum,
                STATUS_OK,
                len(out_data),
                number_of_packets=NON_ISO_PACKETS,
            )

        # HID interrupt IN: EP 0x84, report 0x01.
        if endpoint_address == 0x84 and direction == USBIP_DIR_IN:
            requested = max(0, submit.transfer_buffer_length)
            report = self._backend_call("take_hid_in", requested)
            if report is None:
                payload = b""
            else:
                try:
                    payload = bytes(report)[:requested]
                except TypeError:
                    payload = b""
            return encode_ret_submit(
                submit.seqnum,
                STATUS_OK,
                len(payload),
                number_of_packets=NON_ISO_PACKETS,
                payload=payload,
            )

        # Unknown endpoint: stall.
        _dbg('unknown', f'ep=0x{endpoint_address:02x} dir={direction} len={submit.transfer_buffer_length} iso={submit.is_iso} np={packets}')
        iso_reply = None
        if submit.is_iso:
            iso_reply = [
                IsoPacket(p.offset, p.length, 0, STATUS_STALL) for p in iso_packets
            ]
        return encode_ret_submit(
            submit.seqnum,
            STATUS_STALL,
            0,
            start_frame=submit.start_frame if submit.is_iso else 0,
            number_of_packets=packets,
            iso_packets=iso_reply,
        )

    # -- control transfers -------------------------------------------------

    def _handle_control(
        self,
        session: _Session,
        setup: bytes,
        out_data: bytes,
        transfer_length: int,
    ) -> tuple[int, bytes]:
        if len(setup) != 8:
            return STATUS_STALL, b""
        bm_request_type, request, w_value, w_index, w_length = struct.unpack(
            "<BBHHH", setup
        )
        dir_in = bool(bm_request_type & 0x80)
        req_type = (bm_request_type >> 5) & 0x03
        recipient = bm_request_type & 0x1F

        if dir_in:
            if transfer_length > 0:
                limit = min(w_length, transfer_length) if w_length else transfer_length
            else:
                limit = w_length
        else:
            limit = w_length

        # ---- Standard requests ------------------------------------------
        if req_type == 0x00:
            if request == 0x06 and dir_in and recipient in (0, 1):
                # GET_DESCRIPTOR
                desc_type = (w_value >> 8) & 0xFF
                desc_index = w_value & 0xFF
                interface = w_index & 0xFF
                data = descriptor_mod.serve_get_descriptor(
                    desc_type,
                    desc_index,
                    interface=interface,
                    data=self.descriptors,
                )
                if data is None:
                    return STATUS_STALL, b""
                return STATUS_OK, bytes(data[:limit])

            if request == 0x09 and not dir_in:
                # SET_CONFIGURATION
                value = w_value & 0xFF
                if value not in (0, 1):
                    return STATUS_STALL, b""
                session.configuration = value
                self._reset_alternates(session)
                return STATUS_OK, b""

            if request == 0x08 and dir_in:
                # GET_CONFIGURATION
                return STATUS_OK, bytes((session.configuration,))[:limit]

            if request == 0x0B and not dir_in:
                # SET_INTERFACE
                interface = w_index & 0xFF
                alternate = w_value & 0xFF
                allowed = {0: (0,), 1: (0, 1), 2: (0, 1), 3: (0,)}.get(interface)
                if allowed is None or alternate not in allowed:
                    return STATUS_STALL, b""
                session.alternate_settings[interface] = alternate
                self._backend_call("on_alt_setting", interface, alternate)
                return STATUS_OK, b""

            if request == 0x0A and dir_in:
                # GET_INTERFACE
                interface = w_index & 0xFF
                if interface not in session.alternate_settings:
                    return STATUS_STALL, b""
                return (
                    STATUS_OK,
                    bytes((session.alternate_settings[interface],))[:limit],
                )

            if request == 0x00 and dir_in:
                # GET_STATUS
                data = b"\x01\x00" if recipient == 0 else b"\x00\x00"
                return STATUS_OK, data[:limit]

            if request in (0x01, 0x03) and not dir_in:
                # CLEAR_FEATURE / SET_FEATURE
                return STATUS_OK, b""

            if request == 0x05 and not dir_in:
                # SET_ADDRESS (vhci handles the actual address assignment)
                return STATUS_OK, b""

            return STATUS_STALL, b""

        # ---- Class requests ---------------------------------------------
        if req_type == 0x01:
            interface = w_index & 0xFF
            if interface != 3:
                _dbg('uac', f'rt={bm_request_type:02x} req={request:02x} val={w_value:04x} idx={w_index:04x} len={w_length} in={dir_in}')

            if recipient == 0x01 and interface == 0x03:
                return self._handle_hid_control(
                    session,
                    request,
                    w_value,
                    w_index,
                    w_length,
                    dir_in,
                    out_data,
                    limit,
                )

            if recipient in (0x01, 0x02) and interface == 0x00:
                return self._handle_uac_ac(
                    request,
                    w_value,
                    w_index,
                    w_length,
                    dir_in,
                    out_data,
                    limit,
                )

            if recipient in (0x01, 0x02) and interface in (0x01, 0x02):
                return self._handle_uac_as(
                    request,
                    w_value,
                    w_index,
                    w_length,
                    dir_in,
                    out_data,
                    limit,
                )

            return STATUS_STALL, b""

        # Vendor or reserved requests are not implemented.
        return STATUS_STALL, b""

    def _handle_hid_control(
        self,
        session: _Session,
        request: int,
        w_value: int,
        w_index: int,
        w_length: int,
        dir_in: bool,
        out_data: bytes,
        limit: int,
    ) -> tuple[int, bytes]:
        if request == 0x06 and dir_in:
            # HID class GET_DESCRIPTOR
            desc_type = (w_value >> 8) & 0xFF
            if desc_type == 0x22:
                return STATUS_OK, bytes(self.descriptors["hid_report_descriptor"][:limit])
            if desc_type == 0x21:
                hid_desc = descriptor_mod.hid_descriptor(self.descriptors)
                if hid_desc is None:
                    return STATUS_STALL, b""
                return STATUS_OK, bytes(hid_desc[:limit])
            return STATUS_STALL, b""

        if request == 0x09 and not dir_in:
            # HID SET_REPORT
            report_type = (w_value >> 8) & 0xFF
            report_id = w_value & 0xFF
            if report_type == 0x03:
                ok = self._backend_call(
                    "set_feature_report", report_id, bytes(out_data)
                )
                if not ok:
                    return STATUS_STALL, b""
                return STATUS_OK, b""
            if report_type == 0x02:
                self._backend_call("on_hid_out", bytes(out_data))
                return STATUS_OK, b""
            return STATUS_STALL, b""

        if request == 0x01 and dir_in:
            # HID GET_REPORT
            report_type = (w_value >> 8) & 0xFF
            report_id = w_value & 0xFF
            if report_type != 0x03:
                return STATUS_STALL, b""
            length = limit if limit > 0 else w_length
            report = self._backend_call("get_feature_report", report_id, length)
            if report is None:
                return STATUS_STALL, b""
            try:
                data = bytes(report)
            except TypeError:
                return STATUS_STALL, b""
            return STATUS_OK, data[:limit] if limit >= 0 else data

        if request == 0x0A and not dir_in:
            # SET_IDLE
            session.hid_idle = (w_value >> 8) & 0xFF
            return STATUS_OK, b""

        if request == 0x02 and dir_in:
            # GET_IDLE
            return STATUS_OK, bytes((session.hid_idle,))[:limit]

        if request == 0x0B and not dir_in:
            # SET_PROTOCOL
            session.hid_protocol = w_value & 0xFF
            return STATUS_OK, b""

        if request == 0x03 and dir_in:
            # GET_PROTOCOL
            return STATUS_OK, bytes((session.hid_protocol,))[:limit]

        return STATUS_STALL, b""

    @staticmethod
    def _decode_audio_value(selector: int, raw: bytes) -> int:
        if selector == UAC_MUTE:
            if len(raw) < 1:
                raise ValueError("mute value is 1 byte")
            return 1 if raw[0] else 0
        if selector == UAC_VOLUME:
            if len(raw) < 2:
                raise ValueError("volume value is 2 bytes")
            return int.from_bytes(raw[:2], "little", signed=True)
        raise ValueError("unsupported UAC selector")

    @staticmethod
    def _encode_audio_value(selector: int, value: Any) -> bytes:
        if selector == UAC_MUTE:
            return bytes((1 if int(value) else 0,))
        if selector == UAC_VOLUME:
            return int(value).to_bytes(2, "little", signed=True)
        raise ValueError("unsupported UAC selector")

    def _coerce_audio_value(self, selector: int, value: Any) -> int:
        if isinstance(value, (bytes, bytearray)):
            return self._decode_audio_value(selector, bytes(value))
        if isinstance(value, bool):
            return int(value)
        return int(value)

    def _get_cached_audio(self, unit: int, selector: int, channel: int) -> int:
        with self._audio_lock:
            return self._audio_state.get((unit, selector, channel), 0)

    def _set_cached_audio(
        self, unit: int, selector: int, channel: int, value: int
    ) -> None:
        with self._audio_lock:
            self._audio_state[(unit, selector, channel)] = value

    def _handle_uac_ac(
        self,
        request: int,
        w_value: int,
        w_index: int,
        w_length: int,
        dir_in: bool,
        out_data: bytes,
        limit: int,
    ) -> tuple[int, bytes]:
        # AudioControl interface (IF0): wIndex = entity ID << 8 | interface.
        unit = (w_index >> 8) & 0xFF
        selector = (w_value >> 8) & 0xFF
        channel = w_value & 0xFF
        if unit not in UAC_AUDIO_UNITS or selector not in (UAC_MUTE, UAC_VOLUME):
            return STATUS_STALL, b""

        if request == 0x01 and not dir_in:
            # SET_CUR
            raw = bytes(out_data)
            if w_length:
                raw = raw[:w_length]
            try:
                value = self._decode_audio_value(selector, raw)
            except ValueError:
                return STATUS_STALL, b""
            self._set_cached_audio(unit, selector, channel, value)
            self._backend_call(
                "on_audio_control", unit, selector, channel, value
            )
            return STATUS_OK, b""

        if request == 0x81 and dir_in:
            # GET_CUR
            value = self._get_cached_audio(unit, selector, channel)
            override = self._backend_call("get_audio_control", unit, selector, channel)
            if override is not None:
                try:
                    value = self._coerce_audio_value(selector, override)
                except (TypeError, ValueError):
                    pass
            # Let the callback observe/override GET as well.
            result = self._backend_call(
                "on_audio_control", unit, selector, channel, value
            )
            if result is not None:
                try:
                    value = self._coerce_audio_value(selector, result)
                    self._set_cached_audio(unit, selector, channel, value)
                except (TypeError, ValueError):
                    pass
            try:
                raw = self._encode_audio_value(selector, value)
            except (OverflowError, ValueError):
                return STATUS_STALL, b""
            return STATUS_OK, raw[:limit]

        if request in (0x82, 0x83, 0x84) and dir_in and selector == UAC_VOLUME:
            # GET_MIN / GET_MAX / GET_RES
            minimum, maximum, resolution = UAC_VOLUME_RANGES[unit]
            value = {0x82: minimum, 0x83: maximum, 0x84: resolution}[request]
            return STATUS_OK, self._encode_audio_value(UAC_VOLUME, value)[:limit]

        return STATUS_STALL, b""

    def _handle_uac_as(
        self,
        request: int,
        w_value: int,
        w_index: int,
        w_length: int,
        dir_in: bool,
        out_data: bytes,
        limit: int,
    ) -> tuple[int, bytes]:
        # AudioStreaming interfaces: support UAC1 sampling-frequency control
        # (selector 1) on the ISO endpoints, fixed at 48 kHz.
        selector = (w_value >> 8) & 0xFF
        if selector != 0x01:
            return STATUS_STALL, b""
        if request == 0x01 and not dir_in:
            return STATUS_OK, b""
        if request in (0x81, 0x82, 0x83, 0x84) and dir_in:
            value = int(UAC_SAMPLING_FREQ).to_bytes(3, "little")
            return STATUS_OK, value[:limit]
        return STATUS_STALL, b""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the DualSense USB/IP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3240)
    parser.add_argument("--busid", default="1-1")
    parser.add_argument("--trace", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.trace else logging.INFO)
    server = UsbipServer(
        host=args.host, port=args.port, busid=args.busid, trace=args.trace
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
