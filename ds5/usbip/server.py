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
import ipaddress
from collections import deque
import logging
import socket
import time
import struct
import threading
import weakref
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

# Pacing queue bounds: a single connection must not be able to make the
# server accumulate an unbounded number of full ISO replies (each reply may
# carry megabytes of payload plus up to USBIP_MAX_ISO_PACKETS descriptors).
ISO_PACE_MAX_PER_ENDPOINT = 16
ISO_PACE_MAX_GLOBAL = 64
ISO_PACE_MAX_BYTES_PER_ENDPOINT = 512 * 1024
ISO_PACE_MAX_BYTES_GLOBAL = 2 * 1024 * 1024
ISO_MAX_TRANSFER = 1024 * 1024


def _normalize_loopback_host(host: Any) -> tuple[str, int]:
    """Validate that *host* is loopback-only and return (address, family).

    The USB/IP server exposes an unauthenticated virtual USB device.  It must
    therefore never bind to a non-loopback interface.  Numeric loopback
    addresses (127.0.0.0/8 and ::1) are accepted directly; hostnames such as
    ``localhost`` are resolved and accepted only when every resolved address
    is loopback.
    """
    if not isinstance(host, str):
        raise ValueError(
            f"USB/IP server host must be a loopback address, got {host!r}"
        )
    text = host.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if not text:
        raise ValueError("USB/IP server host must not be empty")
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        address = None
    if address is not None:
        if not address.is_loopback:
            raise ValueError(
                "USB/IP server host must be a loopback address "
                f"(127.0.0.0/8 or ::1), got {host!r}"
            )
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        return str(address), family

    try:
        infos = socket.getaddrinfo(text, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(
            f"USB/IP server host {host!r} cannot be resolved: {exc}"
        ) from exc
    resolved: list[tuple[int, str]] = []
    for info in infos:
        family, sockaddr = info[0], info[4]
        raw = str(sockaddr[0]).split("%", 1)[0]
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if not address.is_loopback:
            raise ValueError(
                "USB/IP server host must resolve only to loopback addresses, "
                f"got {host!r} -> {sockaddr[0]}"
            )
        resolved.append((family, str(address)))
    if not resolved:
        raise ValueError(
            f"USB/IP server host {host!r} does not resolve to a loopback address"
        )
    # Prefer IPv4 for hostnames like localhost so the dual-stack socket does
    # not silently bind a different address family than the caller expects.
    for family, address in resolved:
        if family == socket.AF_INET:
            return address, socket.AF_INET
    family, address = resolved[0]
    return address, socket.AF_INET6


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


@dataclass
class _PaceEntry:
    token: int
    client: socket.socket
    seqnum: int
    reply: bytes
    state: str = "pending"  # pending | queued | sending | sent | removed
    pace_key: tuple[Any, int, int] | None = None


class _PaceSender:
    """Per-client outbound worker used by the global pacer.

    The pacer thread only schedules entries into these queues.  A client that
    stops reading can therefore block only its own sendall() call without
    stalling ISO pacing for every other client or endpoint.
    """

    __slots__ = (
        "client",
        "run_token",
        "stop_event",
        "queue",
        "thread",
        "stop",
        "busy",
    )

    def __init__(
        self,
        client: socket.socket,
        run_token: Any,
        stop_event: threading.Event,
    ) -> None:
        self.client = client
        self.run_token = run_token
        self.stop_event = stop_event
        self.queue: deque[int] = deque()
        self.thread: threading.Thread | None = None
        self.stop = False
        self.busy = False


def _recv_exact(sock: socket.socket, size: int) -> bytes | None:
    if size == 0:
        return b""
    chunks = bytearray()
    while len(chunks) < size:
        try:
            chunk = sock.recv(size - len(chunks))
        except socket.timeout:
            return None
        except OSError:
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


def _iso_in_response_packets(
    iso_packets: list[IsoPacket], payload_length: int, transfer_length: int
) -> list[IsoPacket]:
    """Build ISO IN packet replies capped by the URB transfer buffer.

    The sum of the reported packet lengths never exceeds
    ``transfer_length``, and the sum of ``actual_length`` values never
    exceeds ``payload_length``.
    """
    remaining_budget = max(0, int(transfer_length))
    remaining_payload = max(0, int(payload_length))
    result: list[IsoPacket] = []
    offset = 0
    for packet in iso_packets:
        requested = max(0, int(packet.length))
        length = min(requested, remaining_budget)
        remaining_budget -= length
        actual = min(length, remaining_payload)
        remaining_payload -= actual
        result.append(IsoPacket(offset, length, actual, STATUS_OK))
        offset += actual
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
        max_clients: int = 8,
        client_timeout: float | None = 30.0,
        read_timeout: float | None = None,
        timeout: float | None = None,
        iso_pace_max_per_endpoint: int | None = None,
        iso_pace_max_global: int | None = None,
        iso_pace_max_bytes_per_endpoint: int | None = None,
        iso_pace_max_bytes_global: int | None = None,
    ) -> None:
        if int(max_clients) < 1:
            raise ValueError("max_clients must be at least 1")
        if read_timeout is not None:
            client_timeout = read_timeout
        if timeout is not None:
            client_timeout = timeout
        # Reject non-loopback binds up front: this server has no
        # authentication and exposes a virtual USB device to whoever can
        # reach the port.
        self._bind_host, self._bind_family = _normalize_loopback_host(host)
        self.backend = backend if backend is not None else DeviceBackend()
        self.host = host
        self.port = port
        self.iso_pace_max_per_endpoint = iso_pace_max_per_endpoint
        self.iso_pace_max_global = iso_pace_max_global
        self.iso_pace_max_bytes_per_endpoint = iso_pace_max_bytes_per_endpoint
        self.iso_pace_max_bytes_global = iso_pace_max_bytes_global
        self.iso_pace_rejected = 0
        self.busid = busid
        self._trace = trace
        self.max_clients = int(max_clients)
        self.client_timeout = client_timeout
        self.descriptors = (
            descriptors if descriptors is not None else descriptor_mod.load_descriptors()
        )
        self.device = device if device is not None else self._make_device(busid)
        if device is None:
            self.device.busid = busid
            self.device.path = f"/sys/devices/platform/dualsense-linux/usb1/{busid}"

        self._lifecycle_lock = threading.RLock()
        self._lifecycle_state = "init"  # init | running | stopped
        self._run_token: object | None = None
        self._listen_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._clients: set[socket.socket] = set()
        self._clients_lock = threading.Lock()
        self._client_run_tokens: weakref.WeakKeyDictionary = (
            weakref.WeakKeyDictionary()
        )
        self._client_threads: list[threading.Thread] = []
        self._session_lock = threading.Lock()
        self._active_session: socket.socket | None = None
        self._audio_state: dict[tuple[int, int, int], int] = {}
        self._audio_lock = threading.Lock()
        self._pace_cv = threading.Condition()
        self._pace_heap: list = []
        self._pace_seq = 0
        self._pace_entries: dict[int, _PaceEntry] = {}
        self._pace_by_key: dict[tuple[socket.socket, int], int] = {}
        self._iso_clock: dict[tuple[socket.socket, int, int], float] = {}
        self._iso_frames: dict[tuple[socket.socket, int, int], tuple[int, int]] = {}
        self._pace_senders: dict[socket.socket, _PaceSender] = {}
        self._sender_threads: set[threading.Thread] = set()
        self._send_locks: dict[int, threading.Lock] = {}
        self._send_lock_users: dict[int, int] = {}
        self._send_locks_guard = threading.Lock()
        self._pacer: threading.Thread | None = None
        self._error_lock = threading.Lock()
        self._last_error: str | None = None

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
            devnum=2,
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
        with self._lifecycle_lock:
            if self._lifecycle_state == "running":
                return self
            bind_host, family = _normalize_loopback_host(self.host)
            self._bind_host, self._bind_family = bind_host, family
            requested_port = self.port
            sock = socket.socket(family, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    try:
                        sock.setsockopt(
                            socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1
                        )
                    except OSError:
                        pass
                sock.bind((bind_host, self.port))
                sock.listen(8)
                sock.settimeout(0.2)
            except Exception:
                sock.close()
                raise
            stop_event = threading.Event()
            run_token = object()
            accept_thread = threading.Thread(
                target=self._accept_loop,
                args=(sock, stop_event, run_token),
                name="ds5-usbip-accept",
                daemon=True,
            )
            pacer_thread = threading.Thread(
                target=self._pacer_loop,
                args=(stop_event, run_token),
                name="ds5-usbip-pacer",
                daemon=True,
            )
            with self._pace_cv:
                self._pace_heap.clear()
                self._pace_entries.clear()
                self._pace_by_key.clear()
                self._iso_clock.clear()
                self._iso_frames.clear()
                self._pace_senders.clear()
                self._sender_threads.clear()
                self._stop_event = stop_event
                self._run_token = run_token
                self._lifecycle_state = "running"
                self._listen_sock = sock
                self.port = sock.getsockname()[1]
                self._accept_thread = accept_thread
                self._pacer = pacer_thread
            try:
                accept_thread.start()
                pacer_thread.start()
            except BaseException:
                try:
                    self._stop_locked()
                except Exception:
                    log.exception("usbip server start rollback failed")
                self.port = requested_port
                raise
            return self

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        self._stop_event.set()
        current = threading.current_thread()
        with self._pace_cv:
            self._lifecycle_state = "stopped"
            self._run_token = None
            senders = list(self._pace_senders.values())
            self._pace_senders.clear()
            for sender in senders:
                sender.stop = True
                sender.queue.clear()
            sender_threads = set(self._sender_threads)
            sender_threads.update(
                sender.thread
                for sender in senders
                if sender.thread is not None
            )
            self._sender_threads.clear()
            pacer = self._pacer
            self._pace_cv.notify_all()
            self._pace_heap.clear()
            self._pace_entries.clear()
            self._pace_by_key.clear()
            self._iso_clock.clear()
            self._iso_frames.clear()
        listen = self._listen_sock
        self._listen_sock = None
        if listen is not None:
            try:
                listen.close()
            except OSError:
                pass
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
            threads = list(self._client_threads)
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client.close()
            except OSError:
                pass
        accept = self._accept_thread
        if accept is not None and accept is not current and accept.is_alive():
            try:
                accept.join(timeout=2.0)
            except RuntimeError:
                pass
        if accept is None or not accept.is_alive():
            self._accept_thread = None
        for thread in threads:
            if thread is not current and thread.is_alive():
                try:
                    thread.join(timeout=1.0)
                except RuntimeError:
                    pass
        if pacer is not None and pacer is not current and pacer.is_alive():
            try:
                pacer.join(timeout=2.0)
            except RuntimeError:
                pass
        if pacer is None or not pacer.is_alive():
            self._pacer = None
        sender_deadline = time.monotonic() + 1.0
        for thread in sender_threads:
            if thread is current or not thread.is_alive():
                continue
            remaining = sender_deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                thread.join(timeout=remaining)
            except RuntimeError:
                pass
        with self._session_lock:
            self._active_session = None
        with self._send_locks_guard:
            for key in list(self._send_locks):
                if self._send_lock_users.get(key, 0) == 0:
                    self._send_locks.pop(key, None)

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

    def _run_active(
        self,
        run_token: object | None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        if stop_event is None:
            stop_event = self._stop_event
        if stop_event.is_set():
            return False
        if run_token is None:
            return self._lifecycle_state != "stopped"
        return (
            self._lifecycle_state == "running"
            and self._run_token is run_token
        )

    def _accept_loop(
        self,
        listen: socket.socket | None = None,
        stop_event: threading.Event | None = None,
        run_token: object | None = None,
    ) -> None:
        if listen is None:
            listen = self._listen_sock
        if stop_event is None:
            stop_event = self._stop_event
        if run_token is None:
            run_token = self._run_token
        while not stop_event.is_set():
            if run_token is not None and self._run_token is not run_token:
                break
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
            if self.client_timeout is not None:
                try:
                    client.settimeout(self.client_timeout)
                except OSError:
                    pass
            thread_started = False
            with self._clients_lock:
                stale = stop_event.is_set() or (
                    run_token is not None
                    and self._run_token is not run_token
                )
                if not stale and len(self._clients) < self.max_clients:
                    thread = threading.Thread(
                        target=self._client_entry,
                        args=(client, stop_event, run_token),
                        name="ds5-usbip-client",
                        daemon=True,
                    )
                    self._clients.add(client)
                    self._client_run_tokens[client] = run_token
                    self._client_threads.append(thread)
                    try:
                        thread.start()
                        thread_started = True
                    except Exception:
                        self._client_threads.remove(thread)
                        self._clients.discard(client)
            if not thread_started:
                try:
                    client.close()
                except OSError:
                    pass

    def _cleanup_client_state(self, client: socket.socket) -> None:
        sender: _PaceSender | None = None
        sender_thread: threading.Thread | None = None
        with self._pace_cv:
            removed_tokens: set[int] = set()
            for token, entry in list(self._pace_entries.items()):
                if entry.client is not client:
                    continue
                if entry.state in ("pending", "queued", "sending"):
                    entry.state = "removed"
                self._pace_entries.pop(token, None)
                key = (entry.client, entry.seqnum)
                if self._pace_by_key.get(key) == token:
                    self._pace_by_key.pop(key, None)
                removed_tokens.add(token)
            changed = False
            kept_heap = []
            for item in self._pace_heap:
                if len(item) >= 5 and item[2] is client:
                    changed = True
                    continue
                if len(item) >= 2 and item[1] in removed_tokens:
                    changed = True
                    continue
                kept_heap.append(item)
            if changed:
                self._pace_heap[:] = kept_heap
                heapq.heapify(self._pace_heap)
            for table in (self._iso_clock, self._iso_frames):
                for key in list(table):
                    if isinstance(key, tuple) and key and key[0] is client:
                        del table[key]
            sender = self._pace_senders.pop(client, None)
            if sender is not None:
                sender.stop = True
                sender.queue.clear()
                sender_thread = sender.thread
            self._pace_cv.notify_all()
        if (
            sender_thread is not None
            and sender_thread is not threading.current_thread()
            and sender_thread.is_alive()
            and sender is not None
            and not sender.busy
        ):
            try:
                sender_thread.join(timeout=0.2)
            except RuntimeError:
                pass
        key = id(client)
        with self._send_locks_guard:
            if self._send_lock_users.get(key, 0) == 0:
                self._send_locks.pop(key, None)

    def _client_entry(
        self,
        client: socket.socket,
        stop_event: threading.Event | None = None,
        run_token: object | None = None,
    ) -> None:
        try:
            self._handle_client(client, stop_event, run_token)
        except (OSError, ValueError) as exc:
            if self._trace:
                log.debug("usbip client error: %s", exc)
        finally:
            self._cleanup_client_state(client)
            with self._clients_lock:
                self._clients.discard(client)
                current = threading.current_thread()
                try:
                    self._client_threads.remove(current)
                except ValueError:
                    pass
            try:
                client.close()
            except OSError:
                pass

    def _handle_client(
        self,
        client: socket.socket,
        stop_event: threading.Event | None = None,
        run_token: object | None = None,
    ) -> None:
        if stop_event is None:
            stop_event = self._stop_event
        if run_token is None:
            run_token = self._run_token
        raw = _recv_exact(client, 8)
        if raw is None:
            return
        try:
            version, code, _status = decode_op_header(raw)
        except ValueError:
            return
        if version != USBIP_VERSION:
            return
        if not self._run_active(run_token, stop_event):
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
            if not self._run_active(run_token, stop_event):
                return
            with self._session_lock:
                if not self._run_active(run_token, stop_event):
                    return
                if self._active_session is not None:
                    busy = True
                else:
                    self._active_session = client
                    busy = False
            if busy:
                client.sendall(encode_op_rep_import(None, status=1))
                return
            try:
                if not self._run_active(run_token, stop_event):
                    return
                client.sendall(encode_op_rep_import(self.device, status=0))
                self._urb_loop(client, stop_event, run_token)
            finally:
                with self._session_lock:
                    if self._active_session is client:
                        self._active_session = None
            return

    # -- URB loop ----------------------------------------------------------

    def _reset_alternates(self, session: _Session) -> bool:
        session.alternate_settings = {0: 0, 1: 0, 2: 0, 3: 0}
        ok, _ = self._backend_call_result("on_alt_setting", 2, 0)
        return ok

    def _urb_loop(
        self,
        client: socket.socket,
        stop_event: threading.Event | None = None,
        run_token: object | None = None,
    ) -> None:
        if stop_event is None:
            stop_event = self._stop_event
        if run_token is None:
            run_token = self._run_token
        session = _Session()
        try:
            self._urb_loop_body(client, session, stop_event, run_token)
        finally:
            # A zombie handler from an earlier generation must not reset the
            # alternate setting of a newer session after a restart.
            if self._run_token is run_token or self._run_token is None:
                self._reset_alternates(session)

    def _urb_loop_body(
        self,
        client: socket.socket,
        session: _Session,
        stop_event: threading.Event | None = None,
        run_token: object | None = None,
    ) -> None:
        if stop_event is None:
            stop_event = self._stop_event
        if run_token is None:
            run_token = self._run_token
        while self._run_active(run_token, stop_event):
            header = _recv_exact(client, HEADER_SIZE)
            if header is None:
                return
            if not self._run_active(run_token, stop_event):
                return
            command = struct.unpack_from(">I", header, 0)[0]

            if command == CMD_UNLINK:
                outer_seq, victim = decode_cmd_unlink(header)
                cancelled = self._cancel_iso(
                    client, victim, run_token=run_token, stop_event=stop_event
                )
                if not self._run_active(run_token, stop_event):
                    return
                status = STATUS_ECONNRESET if cancelled else STATUS_OK
                self._send(client, encode_ret_unlink(outer_seq, status))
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
            if not self._run_active(run_token, stop_event):
                return

            ep_no = submit.ep & 0x0F
            paced_iso = (
                submit.is_iso
                and ep_no in (1, 2)
                and submit.number_of_packets > 0
            )
            if paced_iso and not self._iso_urb_allowed(
                client, (ep_no, submit.direction), length,
                submit.number_of_packets,
            ):
                if not self._run_active(run_token, stop_event):
                    return
                self.iso_pace_rejected += 1
                self._send(client, self._iso_stall_reply(submit, iso_packets))
                continue

            if not self._run_active(run_token, stop_event):
                return
            reply = self._dispatch_urb(session, submit, out_data, iso_packets)
            if not self._run_active(run_token, stop_event):
                return
            if paced_iso:
                accepted = self._enqueue_iso(
                    client, (ep_no, submit.direction),
                    submit.number_of_packets, submit.seqnum, reply,
                    submit.start_frame,
                    run_token=run_token,
                )
                if not accepted:
                    if not self._run_active(run_token, stop_event):
                        return
                    self.iso_pace_rejected += 1
                    self._send(client, self._iso_stall_reply(submit, iso_packets))
            else:
                self._send(client, reply)

    def _send(self, client: socket.socket, data: bytes) -> None:
        key = id(client)
        with self._send_locks_guard:
            lock = self._send_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._send_locks[key] = lock
            self._send_lock_users[key] = self._send_lock_users.get(key, 0) + 1
        try:
            with lock:
                client.sendall(data)
        finally:
            with self._send_locks_guard:
                remaining = self._send_lock_users.get(key, 1) - 1
                if remaining <= 0:
                    self._send_lock_users.pop(key, None)
                    if self._send_locks.get(key) is lock:
                        self._send_locks.pop(key, None)
                else:
                    self._send_lock_users[key] = remaining

    # USB SOF frame numbers are 1 ms units and wrap at 11 bits.
    ISO_FRAME_SECONDS = 0.001
    ISO_FRAME_MASK = 0x7FF
    ISO_MAX_FRAME_GAP = 200

    def _iso_pace_limits(self) -> tuple[int, int, int, int]:
        def pick(instance_name, legacy_name, default):
            value = getattr(self, instance_name, None)
            if value is None:
                value = getattr(self, legacy_name, None)
            if value is None:
                value = default
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                return default

        return (
            pick("iso_pace_max_per_endpoint", "ISO_PACE_MAX_PER_ENDPOINT",
                 ISO_PACE_MAX_PER_ENDPOINT),
            pick("iso_pace_max_global", "ISO_PACE_MAX_GLOBAL",
                 ISO_PACE_MAX_GLOBAL),
            pick("iso_pace_max_bytes_per_endpoint",
                 "ISO_PACE_MAX_BYTES_PER_ENDPOINT",
                 ISO_PACE_MAX_BYTES_PER_ENDPOINT),
            pick("iso_pace_max_bytes_global", "ISO_PACE_MAX_BYTES_GLOBAL",
                 ISO_PACE_MAX_BYTES_GLOBAL),
        )

    def _iso_pace_available_locked(self, pace_key, reply_size: int) -> bool:
        max_ep, max_global, max_ep_bytes, max_global_bytes = (
            self._iso_pace_limits()
        )
        active = [
            entry for entry in self._pace_entries.values()
            if entry.state in ("pending", "queued", "sending")
        ]
        if max_ep <= 0 or max_global <= 0:
            return False
        if len(active) >= max_global:
            return False
        if sum(1 for entry in active if entry.pace_key == pace_key) >= max_ep:
            return False
        size = max(0, int(reply_size))
        if max_ep_bytes <= 0 or max_global_bytes <= 0:
            return size == 0
        ep_bytes = sum(
            len(entry.reply) for entry in active
            if entry.pace_key == pace_key
        )
        global_bytes = sum(len(entry.reply) for entry in active)
        if ep_bytes + size > max_ep_bytes:
            return False
        if global_bytes + size > max_global_bytes:
            return False
        return True

    def _iso_urb_allowed(self, client, ep_key, transfer_length,
                         n_packets) -> bool:
        max_transfer = getattr(self, "ISO_MAX_TRANSFER", None)
        if max_transfer is None:
            max_transfer = ISO_MAX_TRANSFER
        try:
            max_transfer = int(max_transfer)
        except (TypeError, ValueError):
            max_transfer = ISO_MAX_TRANSFER
        if max_transfer > 0 and int(transfer_length) > max_transfer:
            return False
        estimate = (
            HEADER_SIZE
            + max(0, int(transfer_length))
            + max(0, int(n_packets)) * ISO_DESCRIPTOR_SIZE
        )
        pace_key = (client, ep_key[0], ep_key[1])
        with self._pace_cv:
            return self._iso_pace_available_locked(pace_key, estimate)

    def _iso_stall_reply(self, submit, iso_packets) -> bytes:
        iso_reply = None
        if submit.is_iso:
            iso_reply = [
                IsoPacket(packet.offset, packet.length, 0, STATUS_STALL)
                for packet in iso_packets
            ]
        return encode_ret_submit(
            submit.seqnum,
            STATUS_STALL,
            0,
            start_frame=submit.start_frame if submit.is_iso else 0,
            number_of_packets=submit.number_of_packets,
            iso_packets=iso_reply,
        )

    def _pace_ops_allowed_locked(self, client, run_token) -> bool:
        if run_token is not None:
            return (
                self._lifecycle_state == "running"
                and self._run_token is run_token
                and not self._stop_event.is_set()
            )
        if self._lifecycle_state == "stopped":
            return False
        if self._lifecycle_state == "running":
            if self._stop_event.is_set():
                return False
            with self._clients_lock:
                try:
                    recorded = self._client_run_tokens.get(client)
                except TypeError:
                    recorded = None
            if recorded is not None and recorded is not self._run_token:
                return False
        return True

    def _discard_heap_token_locked(self, token: int) -> None:
        kept = [
            item for item in self._pace_heap
            if not (len(item) >= 2 and item[1] == token)
        ]
        if len(kept) != len(self._pace_heap):
            self._pace_heap[:] = kept
            heapq.heapify(self._pace_heap)

    def _enqueue_iso(self, client, ep_key, n_packets, seqnum, reply,
                     start_frame=0, run_token=None) -> bool:
        now = time.monotonic()
        packets = max(1, int(n_packets))
        duration = packets * self.ISO_FRAME_SECONDS
        frame = int(start_frame) & self.ISO_FRAME_MASK
        ep_no, direction = ep_key
        pace_key = (client, ep_no, direction)
        with self._pace_cv:
            if not self._pace_ops_allowed_locked(client, run_token):
                return False
            if not self._iso_pace_available_locked(pace_key, len(reply)):
                return False
            next_due = self._iso_clock.get(pace_key)
            if next_due is None:
                due = now
            else:
                due = max(now, next_due)
                prev = self._iso_frames.get(pace_key)
                if prev is not None:
                    prev_frame, prev_packets = prev
                    delta = (frame - prev_frame) & self.ISO_FRAME_MASK
                    if 0 < delta <= self.ISO_MAX_FRAME_GAP:
                        gap = delta - prev_packets
                        if gap > 0:
                            due = max(now, next_due
                                      + gap * self.ISO_FRAME_SECONDS)
            self._iso_clock[pace_key] = due + duration
            self._iso_frames[pace_key] = (frame, packets)
            self._pace_seq += 1
            token = self._pace_seq
            entry = _PaceEntry(
                token, client, int(seqnum), bytes(reply), "pending",
                pace_key=pace_key,
            )
            self._pace_entries[token] = entry
            self._pace_by_key[(client, int(seqnum))] = token
            heapq.heappush(
                self._pace_heap,
                [due, token, client, int(seqnum), bytes(reply)],
            )
            self._pace_cv.notify_all()
            return True

    def _cancel_iso(
        self,
        client,
        victim_seqnum,
        *,
        run_token=None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        if stop_event is None:
            stop_event = self._stop_event
        key = (client, int(victim_seqnum))
        with self._pace_cv:
            if not self._pace_ops_allowed_locked(client, run_token):
                return False
            token = self._pace_by_key.get(key)
            entry = self._pace_entries.get(token) if token is not None else None
            if entry is None:
                # Compatibility for callers/tests that inject the legacy
                # 5-element heap entry directly.
                for index, item in enumerate(self._pace_heap):
                    if (
                        len(item) >= 5
                        and item[2] is client
                        and item[3] == int(victim_seqnum)
                    ):
                        del self._pace_heap[index]
                        heapq.heapify(self._pace_heap)
                        return True
                return False
            if entry.state == "pending":
                entry.state = "removed"
                self._pace_by_key.pop(key, None)
                self._pace_entries.pop(entry.token, None)
                self._pace_heap[:] = [
                    item for item in self._pace_heap
                    if not (len(item) >= 2 and item[1] == entry.token)
                ]
                heapq.heapify(self._pace_heap)
                self._pace_cv.notify_all()
                return True
            if entry.state == "queued":
                # Due, but the per-client sender has not started the write
                # yet.  It can be cancelled safely without waiting.
                entry.state = "removed"
                if self._pace_entries.get(entry.token) is entry:
                    self._pace_entries.pop(entry.token, None)
                if self._pace_by_key.get(key) == entry.token:
                    self._pace_by_key.pop(key, None)
                self._discard_heap_token_locked(entry.token)
                sender = self._pace_senders.get(entry.client)
                if sender is not None:
                    try:
                        sender.queue.remove(entry.token)
                    except ValueError:
                        pass
                self._pace_cv.notify_all()
                return True
            if entry.state == "sending":
                # A RET_SUBMIT is already being handed to the socket.  Wait
                # until it has been sent so the caller can safely send
                # RET_UNLINK(status=0) afterwards, preserving the ordering
                # RET_SUBMIT -> RET_UNLINK.  Bound the wait so a stuck send
                # can never hang the UNLINK path forever.
                deadline = time.monotonic() + 5.0
                while entry.state == "sending":
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or stop_event.is_set():
                        # Timed out or stopping: detach the entry so a stuck
                        # sender cannot leak pacing quota or lookup state.
                        entry.state = "removed"
                        if self._pace_entries.get(entry.token) is entry:
                            self._pace_entries.pop(entry.token, None)
                        if self._pace_by_key.get(key) == entry.token:
                            self._pace_by_key.pop(key, None)
                        self._discard_heap_token_locked(entry.token)
                        self._pace_cv.notify_all()
                        return False
                    self._pace_cv.wait(remaining)
                if self._pace_entries.get(entry.token) is entry:
                    self._pace_entries.pop(entry.token, None)
                if self._pace_by_key.get(key) == entry.token:
                    self._pace_by_key.pop(key, None)
                return False
            if self._pace_entries.get(entry.token) is entry:
                self._pace_entries.pop(entry.token, None)
            if self._pace_by_key.get(key) == entry.token:
                self._pace_by_key.pop(key, None)
            return False

    def _pacer_loop(
        self,
        stop_event: threading.Event | None = None,
        run_token: object | None = None,
    ) -> None:
        if stop_event is None:
            stop_event = self._stop_event
        if run_token is None:
            run_token = self._run_token
        while not stop_event.is_set():
            with self._pace_cv:
                if stop_event.is_set():
                    break
                if (
                    run_token is not None
                    and self._run_token is not run_token
                ):
                    break
                if not self._pace_heap:
                    self._pace_cv.wait(0.05)
                    continue
                due = self._pace_heap[0][0]
                wait = due - time.monotonic()
                if wait > 0:
                    self._pace_cv.wait(wait)
                    continue
                item = heapq.heappop(self._pace_heap)
                if len(item) < 5:
                    continue
                _due, token, client, _seqnum, reply = item[:5]
                entry = self._pace_entries.get(token)
                if entry is None or entry.state != "pending":
                    continue
                if run_token is not None and (
                    self._run_token is not run_token
                    or self._lifecycle_state != "running"
                ):
                    continue
                entry.state = "queued"
                sender = self._pace_senders.get(client)
                if (
                    sender is None
                    or sender.run_token is not run_token
                    or sender.stop
                    or (
                        sender.thread is not None
                        and not sender.thread.is_alive()
                    )
                ):
                    sender = _PaceSender(client, run_token, stop_event)
                    # Paced RET_SUBMIT sends keep the historical
                    # "ds5-usbip-pacer" thread name (existing send hooks and
                    # tests identify paced sends by this name), but each
                    # client gets an independent worker so one blocked
                    # sendall() cannot stall the scheduler or other clients.
                    thread = threading.Thread(
                        target=self._sender_loop,
                        args=(sender,),
                        name="ds5-usbip-pacer",
                        daemon=True,
                    )
                    sender.thread = thread
                    self._pace_senders[client] = sender
                    try:
                        thread.start()
                        self._sender_threads.add(thread)
                    except Exception as exc:
                        log.warning(
                            "usbip pacer sender start failed: %s", exc
                        )
                        if self._pace_senders.get(client) is sender:
                            self._pace_senders.pop(client, None)
                        entry.state = "removed"
                        if self._pace_entries.get(token) is entry:
                            self._pace_entries.pop(token, None)
                        key = (entry.client, entry.seqnum)
                        if self._pace_by_key.get(key) == token:
                            self._pace_by_key.pop(key, None)
                        self._pace_cv.notify_all()
                        continue
                sender.queue.append(token)
                self._pace_cv.notify_all()

    def _sender_loop(self, sender: _PaceSender) -> None:
        stop_event = sender.stop_event
        client = sender.client
        try:
            while True:
                entry = None
                token = None
                with self._pace_cv:
                    while (
                        not sender.queue
                        and not sender.stop
                        and not stop_event.is_set()
                    ):
                        self._pace_cv.wait(0.05)
                    if sender.stop or stop_event.is_set():
                        break
                    token = sender.queue.popleft()
                    entry = self._pace_entries.get(token)
                    if entry is None or entry.state != "queued":
                        continue
                    if sender.run_token is not None and (
                        self._run_token is not sender.run_token
                        or self._lifecycle_state != "running"
                    ):
                        entry.state = "removed"
                        if self._pace_entries.get(token) is entry:
                            self._pace_entries.pop(token, None)
                        key = (entry.client, entry.seqnum)
                        if self._pace_by_key.get(key) == token:
                            self._pace_by_key.pop(key, None)
                        self._pace_cv.notify_all()
                        continue
                    entry.state = "sending"
                    sender.busy = True
                try:
                    self._send(client, entry.reply)
                except OSError:
                    pass
                except Exception:
                    log.exception("usbip pacer send failed")
                finally:
                    with self._pace_cv:
                        sender.busy = False
                        if entry is not None:
                            if entry.state == "sending":
                                entry.state = "sent"
                            if self._pace_entries.get(token) is entry:
                                self._pace_entries.pop(token, None)
                            key = (entry.client, entry.seqnum)
                            if self._pace_by_key.get(key) == token:
                                self._pace_by_key.pop(key, None)
                        self._pace_cv.notify_all()
        finally:
            with self._pace_cv:
                self._sender_threads.discard(threading.current_thread())
                if self._pace_senders.get(client) is sender:
                    self._pace_senders.pop(client, None)
                while sender.queue:
                    token = sender.queue.popleft()
                    entry = self._pace_entries.get(token)
                    if entry is None:
                        continue
                    if entry.state in ("pending", "queued"):
                        entry.state = "removed"
                    if self._pace_entries.get(token) is entry:
                        self._pace_entries.pop(token, None)
                    key = (entry.client, entry.seqnum)
                    if self._pace_by_key.get(key) == token:
                        self._pace_by_key.pop(key, None)
                self._pace_cv.notify_all()

    def _record_error(self, message: str) -> None:
        with self._error_lock:
            self._last_error = message

    @property
    def last_error(self) -> str | None:
        with self._error_lock:
            return self._last_error

    def _backend_call_result(self, name: str, *args: Any) -> tuple[bool, Any]:
        fn = getattr(self.backend, name, None)
        if fn is None:
            return True, None
        try:
            return True, fn(*args)
        except Exception as exc:
            message = f"backend.{name} failed: {exc}"
            with self._error_lock:
                self._last_error = message
            if self._trace:
                log.exception("backend.%s failed", name)
            else:
                log.warning("backend.%s failed: %s", name, exc)
            return False, None

    def _backend_call(self, name: str, *args: Any) -> Any:
        _ok, value = self._backend_call_result(name, *args)
        return value

    @staticmethod
    def _normalize_iso_chunks(chunks: Any, count: int) -> list[bytes]:
        try:
            raw_chunks = list(chunks)
        except Exception:
            raw_chunks = []
        result: list[bytes] = []
        for index in range(count):
            raw = raw_chunks[index] if index < len(raw_chunks) else b""
            if raw is None or isinstance(raw, int):
                data = b""
            else:
                try:
                    data = bytes(raw)
                except (TypeError, ValueError, OverflowError):
                    data = b""
            result.append(data)
        return result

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
                session, submit.setup, out_data, submit.transfer_buffer_length,
                direction=direction,
            )
            if status != STATUS_OK:
                return encode_ret_submit(
                    submit.seqnum,
                    status,
                    0,
                    number_of_packets=NON_ISO_PACKETS,
                )
            if len(submit.setup) == 8 and (submit.setup[0] & 0x80):
                max_payload = max(0, int(submit.transfer_buffer_length))
                payload = bytes(in_data)[:max_payload]
                actual = len(payload)
            else:
                payload = b""
                actual = max(0, int(submit.transfer_buffer_length))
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
                # Never let the per-packet lengths request more total audio
                # than the URB transfer buffer can hold.
                budget = max(0, int(submit.transfer_buffer_length))
                sizes: list[int] = []
                remaining = budget
                for packet in iso_packets:
                    size = min(max(0, int(packet.length)), remaining)
                    sizes.append(size)
                    remaining -= size
                chunks = self._backend_call("fill_iso_in_packets", sizes)
                if chunks is not None:
                    normalized = self._normalize_iso_chunks(
                        chunks, len(iso_packets)
                    )
                    _dbg('iso_in', f'n={len(iso_packets)} sizes={sizes[:4]} chunks={[len(c) for c in normalized][:4]}')
                    payload = bytearray()
                    iso_reply = []
                    offset = 0
                    for size, chunk in zip(sizes, normalized):
                        data = chunk[:size] if size > 0 else b""
                        iso_reply.append(
                            IsoPacket(offset, size, len(data), STATUS_OK)
                        )
                        payload.extend(data)
                        offset += len(data)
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
            ok, filled = self._backend_call_result("fill_iso_in", requested)
            if not ok or filled is None:
                filled = bytes(requested)
            try:
                filled = bytes(filled)
            except (TypeError, ValueError):
                filled = bytes(requested)
            if len(filled) >= requested:
                payload = filled[:requested]
            else:
                # Keep the ISO IN completion at the host-requested length;
                # missing audio is silence.
                payload = filled + bytes(requested - len(filled))
            actual = len(payload)
            iso_reply = (
                _iso_in_response_packets(
                    iso_packets, actual, submit.transfer_buffer_length
                )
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
            ok, _ = self._backend_call_result("on_hid_out", bytes(out_data))
            if not ok:
                return encode_ret_submit(
                    submit.seqnum,
                    STATUS_STALL,
                    0,
                    number_of_packets=NON_ISO_PACKETS,
                )
            return encode_ret_submit(
                submit.seqnum,
                STATUS_OK,
                len(out_data),
                number_of_packets=NON_ISO_PACKETS,
            )

        # HID interrupt IN: EP 0x84, report 0x01.
        if endpoint_address == 0x84 and direction == USBIP_DIR_IN:
            requested = max(0, submit.transfer_buffer_length)
            ok, report = self._backend_call_result("take_hid_in", requested)
            if not ok:
                return encode_ret_submit(
                    submit.seqnum,
                    STATUS_STALL,
                    0,
                    number_of_packets=NON_ISO_PACKETS,
                )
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
        direction: int | None = None,
    ) -> tuple[int, bytes]:
        if len(setup) != 8:
            return STATUS_STALL, b""
        bm_request_type, request, w_value, w_index, w_length = struct.unpack(
            "<BBHHH", setup
        )
        dir_in = bool(bm_request_type & 0x80)
        req_type = (bm_request_type >> 5) & 0x03
        recipient = bm_request_type & 0x1F
        if direction is not None:
            expected_dir = USBIP_DIR_IN if dir_in else USBIP_DIR_OUT
            if int(direction) != expected_dir:
                return STATUS_STALL, b""

        # Either zero requests zero bytes: a malformed setup wLength or
        # transfer_buffer_length must never cause extra data to be returned.
        limit = min(int(w_length), max(0, int(transfer_length)))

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
                if not self._reset_alternates(session):
                    return STATUS_STALL, b""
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
                ok, _ = self._backend_call_result(
                    "on_alt_setting", interface, alternate
                )
                if not ok:
                    return STATUS_STALL, b""
                session.alternate_settings[interface] = alternate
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
            if recipient == 0x01:
                interface = w_index & 0xFF
                if interface != 3:
                    _dbg('uac', f'rt={bm_request_type:02x} req={request:02x} val={w_value:04x} idx={w_index:04x} len={w_length} in={dir_in}')

                if interface == 0x03:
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

                if interface == 0x00:
                    return self._handle_uac_ac(
                        request,
                        w_value,
                        w_index,
                        w_length,
                        dir_in,
                        out_data,
                        limit,
                    )

                if interface in (0x01, 0x02):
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

            if recipient == 0x02:
                # Endpoint recipient class requests carry the endpoint address
                # in wIndex (0x01 OUT / 0x82 IN for UAC1 sampling frequency).
                endpoint = w_index & 0xFF
                if endpoint in (0x01, 0x82):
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
                call_ok, ok = self._backend_call_result(
                    "set_feature_report", report_id, bytes(out_data)
                )
                if not call_ok or not ok:
                    return STATUS_STALL, b""
                return STATUS_OK, b""
            if report_type == 0x02:
                call_ok, _ = self._backend_call_result(
                    "on_hid_out", bytes(out_data)
                )
                if not call_ok:
                    return STATUS_STALL, b""
                return STATUS_OK, b""
            return STATUS_STALL, b""

        if request == 0x01 and dir_in:
            # HID GET_REPORT
            report_type = (w_value >> 8) & 0xFF
            report_id = w_value & 0xFF
            if report_type != 0x03:
                return STATUS_STALL, b""
            length = max(0, int(limit))
            if length == 0:
                return STATUS_OK, b""
            call_ok, report = self._backend_call_result(
                "get_feature_report", report_id, length
            )
            if not call_ok or report is None:
                return STATUS_STALL, b""
            try:
                data = bytes(report)
            except TypeError:
                return STATUS_STALL, b""
            return STATUS_OK, data[:length]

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
            call_ok, _ = self._backend_call_result(
                "on_audio_control", unit, selector, channel, value
            )
            if not call_ok:
                return STATUS_STALL, b""
            self._set_cached_audio(unit, selector, channel, value)
            return STATUS_OK, b""

        if request == 0x81 and dir_in:
            # GET_CUR
            value = self._get_cached_audio(unit, selector, channel)
            call_ok, override = self._backend_call_result(
                "get_audio_control", unit, selector, channel
            )
            if not call_ok:
                return STATUS_STALL, b""
            if override is not None:
                try:
                    value = self._coerce_audio_value(selector, override)
                except (TypeError, ValueError):
                    pass
            # Let the callback observe/override GET as well.
            call_ok, result = self._backend_call_result(
                "on_audio_control", unit, selector, channel, value
            )
            if not call_ok:
                return STATUS_STALL, b""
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
        # AudioStreaming interfaces/endpoints: support UAC1 sampling-frequency
        # control (selector 1), fixed at 48 kHz.
        selector = (w_value >> 8) & 0xFF
        if selector != 0x01:
            return STATUS_STALL, b""
        if request == 0x01 and not dir_in:
            # SET_CUR carries a 3-byte little-endian sample frequency.
            if w_length != 3 or len(out_data) != 3:
                return STATUS_STALL, b""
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
    try:
        server = UsbipServer(
            host=args.host, port=args.port, busid=args.busid, trace=args.trace
        )
    except ValueError as exc:
        parser.error(str(exc))
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
