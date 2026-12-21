"""Linux USB/IP wire protocol (version 0x0111), big-endian on the wire.

Implements the OPs used between vhci-hcd and a USB/IP server:
DEVLIST / IMPORT, and the 48-byte URB headers CMD_SUBMIT, CMD_UNLINK,
RET_SUBMIT (including ISO packet descriptors) and RET_UNLINK.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Iterable, NamedTuple, Sequence

USBIP_VERSION = 0x0111

OP_REQ_DEVLIST = 0x8005
OP_REP_DEVLIST = 0x0005
OP_REQ_IMPORT = 0x8003
OP_REP_IMPORT = 0x0003

CMD_SUBMIT = 0x00000001
CMD_UNLINK = 0x00000002
RET_SUBMIT = 0x00000003
RET_UNLINK = 0x00000004

USBIP_DIR_OUT = 0
USBIP_DIR_IN = 1

USB_SPEED_HIGH = 3  # USB/IP wire value for USB_SPEED_HIGH

DEFAULT_DEVID = 0x00010002

# Linux represents "not isochronous" as -1 (0xffffffff on the wire).
NON_ISO_PACKETS = 0xFFFFFFFF
NON_ISO_SIGNED = -1

STATUS_OK = 0
STATUS_STALL = -32       # -EPIPE
STATUS_SHUTDOWN = -108   # -ESHUTDOWN
STATUS_ECONNRESET = -104  # -ECONNRESET (unlink cancelled)

HEADER_SIZE = 48
ISO_DESCRIPTOR_SIZE = 16
USBIP_MAX_TRANSFER = 8 * 1024 * 1024
USBIP_MAX_ISO_PACKETS = 1024


class OpHeader(NamedTuple):
    version: int
    code: int
    status: int


class UsbipInterface(NamedTuple):
    """USB interface triple as sent in OP_REP_DEVLIST."""

    interface_class: int
    sub_class: int
    protocol: int


DEFAULT_INTERFACES: tuple[UsbipInterface, ...] = (
    UsbipInterface(0x01, 0x01, 0x00),  # IF0 UAC1 AudioControl
    UsbipInterface(0x01, 0x02, 0x00),  # IF1 UAC1 AudioStreaming OUT
    UsbipInterface(0x01, 0x02, 0x00),  # IF2 UAC1 AudioStreaming IN
    UsbipInterface(0x03, 0x00, 0x00),  # IF3 HID
)


@dataclass
class UsbipDevice:
    """One exported device entry (usbip_usb_device)."""

    path: str = "/sys/devices/platform/dualsense-linux/usb1/1-1"
    busid: str = "1-1"
    busnum: int = 1
    devnum: int = 2
    speed: int = USB_SPEED_HIGH
    idVendor: int = 0x054C
    idProduct: int = 0x0CE6
    bcdDevice: int = 0x0100
    bDeviceClass: int = 0x00
    bDeviceSubClass: int = 0x00
    bDeviceProtocol: int = 0x00
    bConfigurationValue: int = 1
    bNumConfigurations: int = 1
    bNumInterfaces: int = 4
    interfaces: tuple[UsbipInterface, ...] = field(default_factory=lambda: DEFAULT_INTERFACES)

    @property
    def vid(self) -> int:
        return self.idVendor

    @property
    def pid(self) -> int:
        return self.idProduct

    @property
    def devid(self) -> int:
        return ((self.busnum & 0xFFFF) << 16) | (self.devnum & 0xFFFF)

    def __post_init__(self) -> None:
        self.interfaces = tuple(
            i if isinstance(i, UsbipInterface) else UsbipInterface(*i)
            for i in self.interfaces
        )
        if not self.bNumInterfaces:
            self.bNumInterfaces = len(self.interfaces)


@dataclass
class IsoPacket:
    """One USB/IP iso packet descriptor (16 bytes on the wire)."""

    offset: int = 0
    length: int = 0
    actual_length: int = 0
    status: int = 0


@dataclass
class SubmitHeader:
    seqnum: int
    devid: int
    direction: int
    ep: int
    transfer_flags: int
    transfer_buffer_length: int
    start_frame: int
    number_of_packets: int
    interval: int
    setup: bytes = b"\x00" * 8

    @property
    def is_iso(self) -> bool:
        return not is_non_iso(self.number_of_packets)


@dataclass
class DecodedSubmit:
    header: SubmitHeader
    data: bytes = b""
    iso_packets: list[IsoPacket] = field(default_factory=list)


@dataclass
class RetSubmit:
    seqnum: int
    status: int
    actual_length: int
    start_frame: int = 0
    number_of_packets: int = NON_ISO_SIGNED
    error_count: int = 0
    payload: bytes = b""
    iso_packets: list[IsoPacket] = field(default_factory=list)
    command: int = RET_SUBMIT
    devid: int = 0
    direction: int = 0
    ep: int = 0

    @property
    def is_iso(self) -> bool:
        return not is_non_iso(self.number_of_packets)


# ---------------------------------------------------------------------------
# Small helpers


def is_non_iso(number_of_packets: int) -> bool:
    # Linux urbs for non-isochronous endpoints commonly report 0 packets;
    # older callers/tests use -1 / 0xffffffff as a sentinel.
    return number_of_packets in (NON_ISO_SIGNED, NON_ISO_PACKETS, 0)


def _signed32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - 0x100000000 if value >= 0x80000000 else value


def _fixed_string(text: str, size: int) -> bytes:
    encoded = text.encode("utf-8")[: size - 1]
    return encoded + b"\x00" * (size - len(encoded))


def _read_fixed_string(data: bytes, offset: int, size: int) -> tuple[str, int]:
    raw = data[offset : offset + size]
    if len(raw) != size:
        raise ValueError("truncated fixed string in USB/IP PDU")
    text = raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    return text, offset + size


def _require(data: bytes, size: int, what: str = "PDU") -> None:
    if len(data) < size:
        raise ValueError(f"truncated {what}: need {size} bytes, got {len(data)}")


# ---------------------------------------------------------------------------
# Operation headers and device info


def encode_op_header(code: int, status: int = 0, version: int = USBIP_VERSION) -> bytes:
    return struct.pack(">HHI", version, code, status)


def decode_op_header(data: bytes) -> OpHeader:
    _require(data, 8, "USB/IP op header")
    version, code, status = struct.unpack_from(">HHI", data, 0)
    return OpHeader(version, code, status)


def encode_op_req_devlist() -> bytes:
    return encode_op_header(OP_REQ_DEVLIST)


def decode_op_req_devlist(data: bytes) -> OpHeader:
    header = decode_op_header(data)
    if header.code != OP_REQ_DEVLIST:
        raise ValueError(f"not OP_REQ_DEVLIST: 0x{header.code:04x}")
    return header


def encode_usbip_device(device: UsbipDevice, include_interfaces: bool = True) -> bytes:
    out = bytearray()
    out += _fixed_string(device.path, 256)
    out += _fixed_string(device.busid, 32)
    out += struct.pack(
        ">IIIHHHBBBBBB",
        device.busnum & 0xFFFFFFFF,
        device.devnum & 0xFFFFFFFF,
        device.speed & 0xFFFFFFFF,
        device.idVendor & 0xFFFF,
        device.idProduct & 0xFFFF,
        device.bcdDevice & 0xFFFF,
        device.bDeviceClass & 0xFF,
        device.bDeviceSubClass & 0xFF,
        device.bDeviceProtocol & 0xFF,
        device.bConfigurationValue & 0xFF,
        device.bNumConfigurations & 0xFF,
        device.bNumInterfaces & 0xFF,
    )
    if include_interfaces:
        for intf in device.interfaces:
            out += struct.pack(
                ">BBBB",
                intf.interface_class & 0xFF,
                intf.sub_class & 0xFF,
                intf.protocol & 0xFF,
                0,  # padding
            )
    return bytes(out)


def decode_usbip_device(
    data: bytes, offset: int = 0, include_interfaces: bool = True
) -> tuple[UsbipDevice, int]:
    _require(data[offset:], 312, "usbip_usb_device")
    path, offset = _read_fixed_string(data, offset, 256)
    busid, offset = _read_fixed_string(data, offset, 32)
    (
        busnum,
        devnum,
        speed,
        vid,
        pid,
        bcd_device,
        b_class,
        b_subclass,
        b_protocol,
        config_value,
        num_configs,
        num_interfaces,
    ) = struct.unpack_from(">IIIHHHBBBBBB", data, offset)
    offset += struct.calcsize(">IIIHHHBBBBBB")
    interfaces: list[UsbipInterface] = []
    if include_interfaces:
        for _ in range(num_interfaces):
            _require(data[offset:], 4, "usbip_usb_interface")
            cls, sub, proto, _padding = struct.unpack_from(">BBBB", data, offset)
            offset += 4
            interfaces.append(UsbipInterface(cls, sub, proto))
    return (
        UsbipDevice(
            path=path,
            busid=busid,
            busnum=busnum,
            devnum=devnum,
            speed=speed,
            idVendor=vid,
            idProduct=pid,
            bcdDevice=bcd_device,
            bDeviceClass=b_class,
            bDeviceSubClass=b_subclass,
            bDeviceProtocol=b_protocol,
            bConfigurationValue=config_value,
            bNumConfigurations=num_configs,
            bNumInterfaces=num_interfaces,
            interfaces=tuple(interfaces),
        ),
        offset,
    )


def encode_op_rep_devlist(
    devices: Sequence[UsbipDevice], status: int = 0
) -> bytes:
    out = bytearray(encode_op_header(OP_REP_DEVLIST, status))
    out += struct.pack(">I", len(devices))
    for device in devices:
        out += encode_usbip_device(device, include_interfaces=True)
    return bytes(out)


def decode_op_rep_devlist(data: bytes) -> tuple[int, list[UsbipDevice]]:
    header = decode_op_header(data)
    if header.code != OP_REP_DEVLIST:
        raise ValueError(f"not OP_REP_DEVLIST: 0x{header.code:04x}")
    _require(data, 12, "OP_REP_DEVLIST")
    (count,) = struct.unpack_from(">I", data, 8)
    offset = 12
    devices: list[UsbipDevice] = []
    for _ in range(count):
        device, offset = decode_usbip_device(data, offset, include_interfaces=True)
        devices.append(device)
    return header.status, devices


def encode_op_req_import(busid: str) -> bytes:
    return encode_op_header(OP_REQ_IMPORT) + _fixed_string(busid, 32)


def decode_op_req_import(data: bytes) -> tuple[OpHeader, str]:
    header = decode_op_header(data)
    if header.code != OP_REQ_IMPORT:
        raise ValueError(f"not OP_REQ_IMPORT: 0x{header.code:04x}")
    if len(data) >= 40:
        busid, _ = _read_fixed_string(data, 8, 32)
    else:
        # Tolerate a caller passing only the 8-byte header plus a string.
        busid = data[8:].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    return header, busid


def encode_op_rep_import(device: UsbipDevice | None, status: int | None = None) -> bytes:
    if status is None:
        status = 0 if device is not None else 1
    out = bytearray(encode_op_header(OP_REP_IMPORT, status))
    if device is not None and status == 0:
        out += encode_usbip_device(device, include_interfaces=False)
    return bytes(out)


def decode_op_rep_import(data: bytes) -> tuple[int, UsbipDevice | None]:
    header = decode_op_header(data)
    if header.code != OP_REP_IMPORT:
        raise ValueError(f"not OP_REP_IMPORT: 0x{header.code:04x}")
    if header.status != 0 or len(data) <= 8:
        return header.status, None
    device, _ = decode_usbip_device(data, 8, include_interfaces=False)
    return header.status, device


# ---------------------------------------------------------------------------
# Isochronous packet descriptors


def encode_iso_packet(packet: IsoPacket) -> bytes:
    return struct.pack(
        ">IIII",
        packet.offset & 0xFFFFFFFF,
        packet.length & 0xFFFFFFFF,
        packet.actual_length & 0xFFFFFFFF,
        packet.status & 0xFFFFFFFF,
    )


def decode_iso_packet(data: bytes, offset: int = 0) -> tuple[IsoPacket, int]:
    _require(data[offset:], ISO_DESCRIPTOR_SIZE, "iso packet descriptor")
    off, length, actual, status = struct.unpack_from(">IIII", data, offset)
    status_signed = status - 0x100000000 if status >= 0x80000000 else status
    return IsoPacket(off, length, actual, status_signed), offset + ISO_DESCRIPTOR_SIZE


def encode_iso_packets(packets: Iterable[IsoPacket]) -> bytes:
    return b"".join(encode_iso_packet(packet) for packet in packets)


def decode_iso_packets(data: bytes, count: int, offset: int = 0) -> list[IsoPacket]:
    if count < 0:
        raise ValueError(f"negative iso packet count: {count}")
    packets: list[IsoPacket] = []
    for _ in range(count):
        packet, offset = decode_iso_packet(data, offset)
        packets.append(packet)
    return packets


# ---------------------------------------------------------------------------
# CMD_SUBMIT


def encode_submit_header(
    seqnum: int,
    direction: int,
    ep: int,
    setup: bytes = b"\x00" * 8,
    *,
    transfer_flags: int = 0,
    transfer_buffer_length: int = 0,
    start_frame: int = 0,
    number_of_packets: int = NON_ISO_PACKETS,
    interval: int = 0,
    devid: int = DEFAULT_DEVID,
) -> bytes:
    setup = bytes(setup)
    if len(setup) != 8:
        raise ValueError("setup packet must be 8 bytes")
    if number_of_packets == 0:
        packets = 0
    elif is_non_iso(number_of_packets):
        packets = NON_ISO_SIGNED
    else:
        packets = _signed32(number_of_packets)
    return struct.pack(
        ">IIIIIIiiii8s",
        CMD_SUBMIT,
        seqnum & 0xFFFFFFFF,
        devid & 0xFFFFFFFF,
        direction & 0xFFFFFFFF,
        ep & 0xFFFFFFFF,
        transfer_flags & 0xFFFFFFFF,
        _signed32(transfer_buffer_length),
        _signed32(start_frame),
        packets,
        _signed32(interval),
        setup,
    )


def decode_submit_header(data: bytes) -> SubmitHeader:
    _require(data, HEADER_SIZE, "CMD_SUBMIT header")
    (
        command,
        seqnum,
        devid,
        direction,
        ep,
        flags,
        length,
        start_frame,
        packets,
        interval,
        setup,
    ) = struct.unpack_from(">IIIIIIiiii8s", data, 0)
    if command != CMD_SUBMIT:
        raise ValueError(f"not CMD_SUBMIT: {command}")
    if direction not in (USBIP_DIR_OUT, USBIP_DIR_IN):
        raise ValueError(f"invalid CMD_SUBMIT direction: {direction}")
    if length < 0:
        raise ValueError(f"negative transfer_buffer_length: {length}")
    if packets < 0 and packets != NON_ISO_SIGNED:
        raise ValueError(f"invalid number_of_packets: {packets}")
    return SubmitHeader(
        seqnum=seqnum,
        devid=devid,
        direction=direction,
        ep=ep,
        transfer_flags=flags,
        transfer_buffer_length=length,
        start_frame=start_frame,
        number_of_packets=packets,
        interval=interval,
        setup=setup,
    )


def encode_cmd_submit(
    seqnum: int,
    direction: int,
    ep: int,
    setup: bytes = b"\x00" * 8,
    out_data: bytes = b"",
    iso_packets: Sequence[IsoPacket] | None = None,
    *,
    transfer_flags: int = 0,
    transfer_buffer_length: int | None = None,
    start_frame: int = 0,
    number_of_packets: int = NON_ISO_PACKETS,
    interval: int = 0,
    devid: int = DEFAULT_DEVID,
) -> bytes:
    """Encode a complete CMD_SUBMIT PDU: header, OUT data, iso descriptors."""
    if direction not in (USBIP_DIR_OUT, USBIP_DIR_IN):
        raise ValueError(f"invalid CMD_SUBMIT direction: {direction}")
    out_data = b"" if out_data is None else bytes(out_data)
    if transfer_buffer_length is None:
        transfer_buffer_length = (
            len(out_data) if direction == USBIP_DIR_OUT else 0
        )
    if transfer_buffer_length < 0:
        raise ValueError("transfer_buffer_length must be non-negative")
    if direction == USBIP_DIR_OUT:
        if len(out_data) != transfer_buffer_length:
            raise ValueError("OUT data length does not match transfer_buffer_length")
    elif out_data:
        raise ValueError("IN transfer must not include out_data")

    if number_of_packets < 0 and number_of_packets != NON_ISO_SIGNED:
        raise ValueError(f"invalid number_of_packets: {number_of_packets}")
    if (
        number_of_packets not in (NON_ISO_SIGNED, NON_ISO_PACKETS)
        and number_of_packets > USBIP_MAX_ISO_PACKETS
    ):
        raise ValueError(
            f"number_of_packets {number_of_packets} exceeds {USBIP_MAX_ISO_PACKETS}"
        )

    if iso_packets is not None:
        iso_packets = list(iso_packets)
    if number_of_packets in (NON_ISO_SIGNED, NON_ISO_PACKETS):
        if iso_packets is not None:
            number_of_packets = len(iso_packets)
    elif is_non_iso(number_of_packets):
        # Explicit 0 packets is non-ISO; an ISO descriptor list is inconsistent.
        if iso_packets:
            raise ValueError("iso_packets provided for a non-ISO transfer")
    elif iso_packets is not None and len(iso_packets) != number_of_packets:
        raise ValueError("iso_packets length does not match number_of_packets")

    header = encode_submit_header(
        seqnum,
        direction,
        ep,
        setup,
        transfer_flags=transfer_flags,
        transfer_buffer_length=transfer_buffer_length,
        start_frame=start_frame,
        number_of_packets=number_of_packets,
        interval=interval,
        devid=devid,
    )
    out = bytearray(header)
    if direction == USBIP_DIR_OUT and out_data:
        out += out_data
    if not is_non_iso(number_of_packets):
        if iso_packets is None:
            iso_packets = [IsoPacket() for _ in range(number_of_packets)]
        if len(iso_packets) != number_of_packets:
            raise ValueError("iso_packets length does not match number_of_packets")
        out += encode_iso_packets(iso_packets)
    return bytes(out)


def decode_cmd_submit(data: bytes) -> DecodedSubmit:
    """Decode a complete CMD_SUBMIT PDU."""
    header = decode_submit_header(data)
    offset = HEADER_SIZE
    body = b""
    if header.direction == USBIP_DIR_OUT and header.transfer_buffer_length > 0:
        length = header.transfer_buffer_length
        _require(data[offset:], length, "CMD_SUBMIT OUT data")
        body = bytes(data[offset : offset + length])
        offset += length
    packets: list[IsoPacket] = []
    if header.is_iso:
        count = header.number_of_packets
        need = count * ISO_DESCRIPTOR_SIZE
        _require(data[offset:], need, "CMD_SUBMIT iso descriptors")
        packets = decode_iso_packets(data, count, offset)
    return DecodedSubmit(header, body, packets)


# ---------------------------------------------------------------------------
# CMD_UNLINK / RET_UNLINK


def encode_cmd_unlink(seqnum: int, victim_seqnum: int) -> bytes:
    return struct.pack(
        ">IIIIII", CMD_UNLINK, seqnum & 0xFFFFFFFF, 0, 0, 0, victim_seqnum & 0xFFFFFFFF
    ) + b"\x00" * 24


def decode_cmd_unlink(data: bytes) -> tuple[int, int]:
    """Return (outer seqnum, victim seqnum)."""
    _require(data, HEADER_SIZE, "CMD_UNLINK header")
    command, seqnum, _devid, _direction, _ep, victim = struct.unpack_from(
        ">IIIIII", data, 0
    )
    if command != CMD_UNLINK:
        raise ValueError(f"not CMD_UNLINK: {command}")
    return seqnum, victim


def encode_ret_unlink(seqnum: int, status: int = STATUS_OK) -> bytes:
    return struct.pack(
        ">IIIIIiIIIIII",
        RET_UNLINK,
        seqnum & 0xFFFFFFFF,
        0,
        0,
        0,
        _signed32(status),
        0,
        0,
        0,
        0,
        0,
        0,
    )


def decode_ret_unlink(data: bytes) -> tuple[int, int]:
    """Return (seqnum, status)."""
    _require(data, HEADER_SIZE, "RET_UNLINK header")
    vals = struct.unpack_from(">IIIIIiIIIIII", data, 0)
    if vals[0] != RET_UNLINK:
        raise ValueError(f"not RET_UNLINK: {vals[0]}")
    return vals[1], vals[5]


# ---------------------------------------------------------------------------
# RET_SUBMIT


def encode_ret_submit(
    seqnum: int,
    status: int,
    actual_length: int,
    *,
    start_frame: int = 0,
    number_of_packets: int = NON_ISO_PACKETS,
    error_count: int = 0,
    payload: bytes = b"",
    iso_packets: Sequence[IsoPacket] | None = None,
    devid: int = 0,
    direction: int = 0,
    ep: int = 0,
) -> bytes:
    """Encode a complete RET_SUBMIT PDU: header, IN payload, iso descriptors."""
    if number_of_packets < 0 and number_of_packets != NON_ISO_SIGNED:
        raise ValueError(f"invalid number_of_packets: {number_of_packets}")
    if is_non_iso(number_of_packets):
        packets_wire = 0 if number_of_packets == 0 else NON_ISO_SIGNED
    else:
        packets_wire = _signed32(number_of_packets)
    header = struct.pack(
        ">IIIIIiiiiiII",
        RET_SUBMIT,
        seqnum & 0xFFFFFFFF,
        devid & 0xFFFFFFFF,
        direction & 0xFFFFFFFF,
        ep & 0xFFFFFFFF,
        _signed32(status),
        _signed32(actual_length),
        _signed32(start_frame),
        packets_wire,
        _signed32(error_count),
        0,
        0,
    )
    out = bytearray(header)
    if payload:
        out += payload
    if not is_non_iso(number_of_packets):
        count = number_of_packets
        if iso_packets is None:
            iso_packets = [IsoPacket(0, 0, 0, status) for _ in range(count)]
        if len(iso_packets) != count:
            raise ValueError("iso_packets length does not match number_of_packets")
        out += encode_iso_packets(iso_packets)
    return bytes(out)


def decode_ret_submit(data: bytes, payload_length: int | None = None) -> RetSubmit:
    """Decode a RET_SUBMIT PDU.

    For non-ISO OUT completions the server sends no payload even though
    actual_length is non-zero, so pass ``payload_length=0`` in that case.
    """
    _require(data, HEADER_SIZE, "RET_SUBMIT header")
    (
        command,
        seqnum,
        devid,
        direction,
        ep,
        status,
        actual_length,
        start_frame,
        packets,
        error_count,
        _pad0,
        _pad1,
    ) = struct.unpack_from(">IIIIIiiiiiII", data, 0)
    if command != RET_SUBMIT:
        raise ValueError(f"not RET_SUBMIT: {command}")
    if packets < 0 and packets != NON_ISO_SIGNED:
        raise ValueError(f"invalid number_of_packets: {packets}")
    if payload_length is not None and payload_length < 0:
        raise ValueError(f"negative payload_length: {payload_length}")
    offset = HEADER_SIZE
    iso_bytes = 0 if is_non_iso(packets) else packets * ISO_DESCRIPTOR_SIZE
    if payload_length is None:
        # The ret_submit header has no direction/payload-length field of its
        # own (OUT completions carry no payload despite actual_length).  When
        # given the complete PDU, recover the payload length from its size.
        available = len(data) - HEADER_SIZE - iso_bytes
        if available >= 0:
            payload_length = available
        elif status == 0 and actual_length > 0:
            payload_length = actual_length
        else:
            payload_length = 0
    _require(data[offset:], payload_length, "RET_SUBMIT payload")
    payload = bytes(data[offset : offset + payload_length])
    offset += payload_length
    iso_packets: list[IsoPacket] = []
    if not is_non_iso(packets):
        count = packets
        need = count * ISO_DESCRIPTOR_SIZE
        _require(data[offset:], need, "RET_SUBMIT iso descriptors")
        iso_packets = decode_iso_packets(data, count, offset)
    return RetSubmit(
        seqnum=seqnum,
        status=status,
        actual_length=actual_length,
        start_frame=start_frame,
        number_of_packets=packets,
        error_count=error_count,
        payload=payload,
        iso_packets=iso_packets,
        command=command,
        devid=devid,
        direction=direction,
        ep=ep,
    )
