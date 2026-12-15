"""USB descriptors for the emulated DualSense (054c:0ce6) composite device.

The descriptors are captured from the real controller through sysfs and stored
in ``ds5_descriptors.json`` next to this module.  At runtime the JSON file is
used, so neither sysfs nor a connected controller is needed.

The real device exposes four interfaces:

* IF0  UAC1 AudioControl (class 1, subclass 1)
* IF1  UAC1 AudioStreaming OUT, alt 0 / alt 1 with EP 0x01 (ISO OUT, 392 B)
* IF2  UAC1 AudioStreaming IN,  alt 0 / alt 1 with EP 0x82 (ISO IN,  196 B)
* IF3  HID (class 3), EP 0x84 IN / EP 0x03 OUT (interrupt, 64 B)
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

VID = 0x054C
PID = 0x0CE6
BCD_DEVICE = 0x0100

LANGID = 0x0409
FALLBACK_MANUFACTURER = "Sony Interactive Entertainment"
FALLBACK_PRODUCT = "DualSense Wireless Controller"
FALLBACK_SERIAL = ""

DEFAULT_JSON_PATH = Path(__file__).with_name("ds5_descriptors.json")
PROFILE_PATH = Path("/tmp/ds5usbip/profiles/descriptors/ds5_composite.profile")

# Descriptor types.
DT_DEVICE = 0x01
DT_CONFIGURATION = 0x02
DT_STRING = 0x03
DT_INTERFACE = 0x04
DT_ENDPOINT = 0x05
DT_HID = 0x21
DT_HID_REPORT = 0x22
DT_BOS = 0x0F

# Expected endpoint layout (address -> (type, max packet, interval)).
EXPECTED_ENDPOINTS = {
    0x01: (0x01, 392, 4),   # ISO OUT
    0x82: (0x01, 196, 4),   # ISO IN
    0x84: (0x03, 64, 6),    # HID interrupt IN
    0x03: (0x03, 64, 6),    # HID interrupt OUT
}


@dataclass
class Endpoint:
    """Parsed USB endpoint descriptor."""

    address: int
    attributes: int
    max_packet_size: int
    interval: int
    raw: bytes = b""

    @property
    def number(self) -> int:
        return self.address & 0x0F

    @property
    def is_in(self) -> bool:
        return bool(self.address & 0x80)

    @property
    def transfer_type(self) -> int:
        return self.attributes & 0x03

    @property
    def is_isochronous(self) -> bool:
        return self.transfer_type == 0x01

    @property
    def is_interrupt(self) -> bool:
        return self.transfer_type == 0x03


@dataclass
class InterfaceAlt:
    """One alternate setting of a USB interface."""

    number: int
    alternate: int
    interface_class: int
    sub_class: int
    protocol: int
    num_endpoints: int = 0
    endpoints: list[Endpoint] = field(default_factory=list)
    class_descriptors: list[bytes] = field(default_factory=list)
    hid_descriptor: bytes | None = None
    hid_report_length: int | None = None


@dataclass
class Interface:
    """A USB interface, grouping all of its alternate settings."""

    number: int
    interface_class: int
    sub_class: int
    protocol: int
    alternates: list[InterfaceAlt] = field(default_factory=list)

    def alt(self, alternate: int) -> InterfaceAlt | None:
        for entry in self.alternates:
            if entry.alternate == alternate:
                return entry
        return None

    @property
    def endpoints(self) -> list[Endpoint]:
        result: list[Endpoint] = []
        for entry in self.alternates:
            result.extend(entry.endpoints)
        return result


@dataclass
class ParsedConfiguration:
    """The parsed configuration descriptor set."""

    total_length: int
    num_interfaces: int
    configuration_value: int
    attributes: int
    max_power: int
    interfaces: list[Interface]
    hid_descriptor: bytes | None = None
    hid_report_length: int | None = None

    def interface(self, number: int) -> Interface | None:
        for item in self.interfaces:
            if item.number == number:
                return item
        return None

    def find_endpoint(self, address: int) -> Endpoint | None:
        for item in self.interfaces:
            for ep in item.endpoints:
                if ep.address == address:
                    return ep
        return None


def _u16(data: bytes, offset: int) -> int:
    return data[offset] | (data[offset + 1] << 8)


def parse_configuration(config_descriptor: bytes) -> ParsedConfiguration:
    """Parse a full configuration descriptor set (starting with type 0x02)."""
    if len(config_descriptor) < 9:
        raise ValueError("configuration descriptor is shorter than 9 bytes")
    header = config_descriptor[:9]
    if header[0] != 9 or header[1] != DT_CONFIGURATION:
        raise ValueError("descriptor set does not start with a configuration descriptor")
    total_length = _u16(header, 2)
    if total_length < 9:
        raise ValueError(f"invalid wTotalLength {total_length}")
    if total_length > len(config_descriptor):
        raise ValueError(
            f"wTotalLength {total_length} exceeds available {len(config_descriptor)} bytes"
        )
    blob = config_descriptor[:total_length]

    interfaces: list[Interface] = []
    by_number: dict[int, Interface] = {}
    current_alt: InterfaceAlt | None = None
    hid_descriptor: bytes | None = None
    hid_report_length: int | None = None

    offset = 9
    while offset + 2 <= total_length:
        length = blob[offset]
        desc_type = blob[offset + 1]
        if length < 2:
            raise ValueError(f"invalid descriptor length {length} at offset {offset}")
        if offset + length > total_length:
            raise ValueError(f"descriptor at offset {offset} overruns configuration")
        raw = blob[offset : offset + length]
        offset += length

        if desc_type == DT_INTERFACE:
            if length < 9:
                raise ValueError("interface descriptor shorter than 9 bytes")
            number = raw[2]
            alt_no = raw[3]
            iface = by_number.get(number)
            if iface is None:
                iface = Interface(number, raw[5], raw[6], raw[7])
                by_number[number] = iface
                interfaces.append(iface)
            current_alt = InterfaceAlt(
                number=number,
                alternate=alt_no,
                interface_class=raw[5],
                sub_class=raw[6],
                protocol=raw[7],
                num_endpoints=raw[4],
            )
            iface.alternates.append(current_alt)
        elif desc_type == DT_ENDPOINT:
            if length < 7:
                raise ValueError("endpoint descriptor shorter than 7 bytes")
            if current_alt is None:
                raise ValueError("endpoint descriptor before interface descriptor")
            ep = Endpoint(
                address=raw[2],
                attributes=raw[3],
                max_packet_size=_u16(raw, 4),
                interval=raw[6],
                raw=raw,
            )
            current_alt.endpoints.append(ep)
        elif desc_type == DT_HID:
            if length < 9:
                raise ValueError("HID descriptor shorter than 9 bytes")
            if current_alt is not None:
                current_alt.hid_descriptor = raw
                current_alt.hid_report_length = _u16(raw, 7)
            hid_descriptor = raw
            hid_report_length = _u16(raw, 7)
        elif desc_type == 0x24:  # CS_INTERFACE
            if current_alt is not None:
                current_alt.class_descriptors.append(raw)
        # CS_ENDPOINT (0x25) and anything else is kept only in the raw bytes.

    if offset != total_length:
        raise ValueError("configuration descriptor set has trailing partial descriptor")

    return ParsedConfiguration(
        total_length=total_length,
        num_interfaces=header[4],
        configuration_value=header[5],
        attributes=header[6],
        max_power=header[8],
        interfaces=interfaces,
        hid_descriptor=hid_descriptor,
        hid_report_length=hid_report_length,
    )


def validate_layout(
    device_descriptor: bytes,
    configuration_descriptor: bytes,
    hid_report_descriptor: bytes | None = None,
) -> ParsedConfiguration:
    """Check the captured descriptors against the known DualSense layout."""
    if len(device_descriptor) != 18:
        raise ValueError(f"device descriptor must be 18 bytes, got {len(device_descriptor)}")
    if device_descriptor[0] != 18 or device_descriptor[1] != DT_DEVICE:
        raise ValueError("invalid device descriptor header")
    vid = _u16(device_descriptor, 8)
    pid = _u16(device_descriptor, 10)
    if vid != VID or pid != PID:
        raise ValueError(f"unexpected USB id {vid:04x}:{pid:04x}, expected 054c:0ce6")

    config = parse_configuration(configuration_descriptor)
    if config.num_interfaces != 4 or len(config.interfaces) != 4:
        raise ValueError(
            f"expected 4 interfaces, got bNumInterfaces={config.num_interfaces}, "
            f"parsed={len(config.interfaces)}"
        )
    if config.configuration_value != 1:
        raise ValueError(f"expected bConfigurationValue 1, got {config.configuration_value}")
    if [i.number for i in config.interfaces] != [0, 1, 2, 3]:
        raise ValueError("interfaces are not numbered 0..3 in order")

    if0 = config.interface(0)
    assert if0 is not None
    if (if0.interface_class, if0.sub_class) != (0x01, 0x01):
        raise ValueError("interface 0 is not UAC1 AudioControl")
    if len(if0.alternates) != 1 or if0.alternates[0].alternate != 0:
        raise ValueError("interface 0 must have only alternate setting 0")
    if if0.alternates[0].endpoints:
        raise ValueError("interface 0 must not have endpoints")

    if1 = config.interface(1)
    assert if1 is not None
    _check_streaming_interface(if1, expected_ep=0x01, max_packet=392)

    if2 = config.interface(2)
    assert if2 is not None
    _check_streaming_interface(if2, expected_ep=0x82, max_packet=196)

    if3 = config.interface(3)
    assert if3 is not None
    if (if3.interface_class, if3.sub_class) != (0x03, 0x00):
        raise ValueError("interface 3 is not HID")
    if len(if3.alternates) != 1 or if3.alternates[0].alternate != 0:
        raise ValueError("interface 3 must have only alternate setting 0")
    alt3 = if3.alternates[0]
    if alt3.num_endpoints != 2:
        raise ValueError("interface 3 must have two endpoints")
    endpoints = {ep.address: ep for ep in alt3.endpoints}
    if set(endpoints) != {0x84, 0x03}:
        raise ValueError(f"interface 3 endpoints are {sorted(endpoints)}, expected 0x84/0x03")
    for address, expected_type, max_packet, interval in (
        (0x84, 0x03, 64, 6),
        (0x03, 0x03, 64, 6),
    ):
        ep = endpoints[address]
        if ep.transfer_type != expected_type:
            raise ValueError(f"endpoint 0x{address:02x} is not interrupt")
        if ep.max_packet_size != max_packet:
            raise ValueError(f"endpoint 0x{address:02x} max packet {ep.max_packet_size}")
        if ep.interval != interval:
            raise ValueError(f"endpoint 0x{address:02x} interval {ep.interval}")
    if hid_report_descriptor is not None:
        if not hid_report_descriptor:
            raise ValueError("empty HID report descriptor")
        if config.hid_report_length is not None and (
            config.hid_report_length != len(hid_report_descriptor)
        ):
            raise ValueError(
                f"HID descriptor wDescriptorLength {config.hid_report_length} != "
                f"report descriptor length {len(hid_report_descriptor)}"
            )
    return config


def _check_streaming_interface(
    iface: Interface, expected_ep: int, max_packet: int
) -> None:
    if (iface.interface_class, iface.sub_class) != (0x01, 0x02):
        raise ValueError(f"interface {iface.number} is not UAC1 AudioStreaming")
    alts = {alt.alternate: alt for alt in iface.alternates}
    if set(alts) != {0, 1}:
        raise ValueError(f"interface {iface.number} alternate settings are {sorted(alts)}")
    if alts[0].endpoints:
        raise ValueError(f"interface {iface.number} alt 0 must not have endpoints")
    if alts[1].num_endpoints != 1 or len(alts[1].endpoints) != 1:
        raise ValueError(f"interface {iface.number} alt 1 must have one endpoint")
    ep = alts[1].endpoints[0]
    if ep.address != expected_ep:
        raise ValueError(
            f"interface {iface.number} endpoint 0x{ep.address:02x}, expected 0x{expected_ep:02x}"
        )
    if not ep.is_isochronous:
        raise ValueError(f"endpoint 0x{expected_ep:02x} is not isochronous")
    if ep.max_packet_size != max_packet:
        raise ValueError(
            f"endpoint 0x{expected_ep:02x} max packet {ep.max_packet_size}, expected {max_packet}"
        )
    if ep.interval != 4:
        raise ValueError(f"endpoint 0x{expected_ep:02x} interval {ep.interval}, expected 4")


def find_real_device(root: str | Path = "/sys/bus/usb/devices") -> Path:
    """Find the connected DualSense USB device directory under sysfs."""
    root_path = Path(root)
    if not root_path.is_dir():
        raise FileNotFoundError(f"sysfs USB directory not found: {root_path}")
    for entry in sorted(root_path.iterdir()):
        try:
            vid = (entry / "idVendor").read_text().strip().lower()
            pid = (entry / "idProduct").read_text().strip().lower()
        except OSError:
            continue
        if vid == f"{VID:04x}" and pid == f"{PID:04x}":
            descriptors = entry / "descriptors"
            if descriptors.is_file():
                return entry
    raise FileNotFoundError("no 054c:0ce6 USB device with descriptors found in sysfs")


def find_hid_report_descriptor(
    usb_device: Path | None = None,
    hid_root: str | Path = "/sys/bus/hid/devices",
) -> Path:
    """Find the HID report descriptor sysfs file for the DualSense."""
    root = Path(hid_root)
    candidates: list[Path] = []
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if entry.name.lower().startswith("0003:054c:0ce6."):
                path = entry / "report_descriptor"
                if path.is_file():
                    candidates.append(path)
    if not candidates:
        raise FileNotFoundError("no 0003:054C:0CE6 HID report_descriptor found")

    if usb_device is not None:
        dev_name = usb_device.name
        for path in candidates:
            try:
                resolved = path.parent.resolve()
            except OSError:
                continue
            if f"/{dev_name}:" in str(resolved) or f"/{dev_name}/" in str(resolved):
                return path
    return candidates[0]


def _read_text_file(path: Path, default: str) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return default


def _extract_device_descriptor(data: bytes) -> bytes:
    if len(data) < 18:
        raise ValueError("USB descriptors file is shorter than 18 bytes")
    device = data[:18]
    if device[0] != 18 or device[1] != DT_DEVICE:
        raise ValueError("USB descriptors file does not start with a device descriptor")
    return device


def _extract_configuration_descriptor(data: bytes) -> bytes:
    offset = 18
    if offset + 2 > len(data):
        raise ValueError("USB descriptors file has no configuration descriptor")
    length = data[offset]
    desc_type = data[offset + 1]
    if desc_type != DT_CONFIGURATION or length < 9:
        raise ValueError("second descriptor is not a configuration descriptor")
    total_length = _u16(data, offset + 2)
    if offset + total_length > len(data):
        raise ValueError(
            f"configuration wTotalLength {total_length} exceeds descriptors file size"
        )
    return bytes(data[offset : offset + total_length])


def _parse_profile(path: Path) -> dict[str, Any]:
    """Parse the Windows reference project's descriptor profile (fallback)."""
    sections: dict[str, list[str]] = {}
    section = ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == "bytes":
            tokens = value.split()
            raw = bytes(
                int(token[2:] if token.lower().startswith("0x") else token, 16)
                for token in tokens
            )
            sections.setdefault(section, []).append(raw.hex())

    device = bytes.fromhex(sections["device_descriptor"][0])
    config = bytes.fromhex(sections["configuration_descriptor"][0])
    hid = bytes.fromhex(sections["hid_report_descriptor"][0]) if "hid_report_descriptor" in sections else b""
    return {
        "device_descriptor": device,
        "configuration_descriptor": config,
        "hid_report_descriptor": hid,
        "strings": {
            "manufacturer": FALLBACK_MANUFACTURER,
            "product": FALLBACK_PRODUCT,
            "serial": FALLBACK_SERIAL,
        },
    }


def capture_real(
    sysfs_root: str | Path = "/sys/bus/usb/devices",
    hid_root: str | Path = "/sys/bus/hid/devices",
    fallback: bool = True,
    json_path: str | Path = DEFAULT_JSON_PATH,
) -> dict[str, Any]:
    """Capture the DualSense descriptors from the real device's sysfs entries.

    Returns a dict with ``device_descriptor`` (18 bytes),
    ``configuration_descriptor`` (wTotalLength bytes), ``hid_report_descriptor``
    and ``strings`` (manufacturer/product/serial text).  If sysfs is not
    available, the committed JSON capture (or the reference profile) is used
    when ``fallback`` is true.
    """
    try:
        device_dir = find_real_device(sysfs_root)
        raw = (device_dir / "descriptors").read_bytes()
        device_descriptor = _extract_device_descriptor(raw)
        configuration_descriptor = _extract_configuration_descriptor(raw)

        hid_path = find_hid_report_descriptor(device_dir, hid_root)
        hid_report_descriptor = hid_path.read_bytes()
        if not hid_report_descriptor:
            raise ValueError("HID report descriptor is empty")

        manufacturer = _read_text_file(device_dir / "manufacturer", FALLBACK_MANUFACTURER)
        product = _read_text_file(device_dir / "product", FALLBACK_PRODUCT)
        serial = _read_text_file(device_dir / "serial", FALLBACK_SERIAL)

        validate_layout(device_descriptor, configuration_descriptor, hid_report_descriptor)
        return {
            "device_descriptor": device_descriptor,
            "configuration_descriptor": configuration_descriptor,
            "hid_report_descriptor": hid_report_descriptor,
            "strings": {
                "manufacturer": manufacturer or FALLBACK_MANUFACTURER,
                "product": product or FALLBACK_PRODUCT,
                "serial": serial,
            },
        }
    except (FileNotFoundError, OSError) as exc:
        if not fallback:
            raise
        json_file = Path(json_path)
        if json_file.is_file():
            return load_descriptors(json_file)
        if PROFILE_PATH.is_file():
            data = _parse_profile(PROFILE_PATH)
            validate_layout(
                data["device_descriptor"],
                data["configuration_descriptor"],
                data["hid_report_descriptor"],
            )
            return data
        raise FileNotFoundError(
            f"sysfs descriptors unavailable ({exc}) and no fallback capture found"
        ) from exc


def save_descriptors(data: dict[str, Any], path: str | Path = DEFAULT_JSON_PATH) -> Path:
    """Save a captured descriptor dict to JSON."""
    path = Path(path)
    payload: dict[str, Any] = {
        "format": 1,
        "vid": f"{VID:04x}",
        "pid": f"{PID:04x}",
        "device_descriptor": bytes(data["device_descriptor"]).hex(),
        "configuration_descriptor": bytes(data["configuration_descriptor"]).hex(),
        "hid_report_descriptor": bytes(data["hid_report_descriptor"]).hex(),
        "strings": {
            "manufacturer": data.get("strings", {}).get("manufacturer", FALLBACK_MANUFACTURER),
            "product": data.get("strings", {}).get("product", FALLBACK_PRODUCT),
            "serial": data.get("strings", {}).get("serial", FALLBACK_SERIAL),
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def load_descriptors(path: str | Path = DEFAULT_JSON_PATH) -> dict[str, Any]:
    """Load descriptors from the committed JSON capture and validate them."""
    path = Path(path)
    obj = json.loads(path.read_text(encoding="utf-8"))
    device = bytes.fromhex(obj["device_descriptor"])
    config = bytes.fromhex(obj["configuration_descriptor"])
    hid = bytes.fromhex(obj["hid_report_descriptor"])
    strings = obj.get("strings") or {}
    data = {
        "device_descriptor": device,
        "configuration_descriptor": config,
        "hid_report_descriptor": hid,
        "strings": {
            "manufacturer": strings.get("manufacturer") or FALLBACK_MANUFACTURER,
            "product": strings.get("product") or FALLBACK_PRODUCT,
            "serial": strings.get("serial", FALLBACK_SERIAL),
        },
    }
    validate_layout(device, config, hid)
    return data


def usb_string_descriptor(text: str) -> bytes:
    """Build a UTF-16LE USB string descriptor."""
    encoded = text.encode("utf-16le")
    if len(encoded) > 254:
        raise ValueError("USB string descriptor is limited to 126 UTF-16 code units")
    return bytes((len(encoded) + 2, DT_STRING)) + encoded


def string_descriptors(data: dict[str, Any] | None = None) -> dict[int, bytes]:
    """Return USB string descriptors keyed by string index (0..3).

    Index 0 is the language ID list, 1 manufacturer, 2 product, 3 serial.
    """
    if data is None:
        data = load_descriptors()
    strings = data.get("strings", {})
    return {
        0: bytes((4, DT_STRING, LANGID & 0xFF, LANGID >> 8)),
        1: usb_string_descriptor(strings.get("manufacturer") or FALLBACK_MANUFACTURER),
        2: usb_string_descriptor(strings.get("product") or FALLBACK_PRODUCT),
        3: usb_string_descriptor(strings.get("serial", FALLBACK_SERIAL)),
    }


def strings(data: dict[str, Any] | None = None) -> dict[str, bytes]:
    """Return named UTF-16LE USB string descriptors."""
    if data is None:
        data = load_descriptors()
    s = data.get("strings", {})
    return {
        "manufacturer": usb_string_descriptor(
            s.get("manufacturer") or FALLBACK_MANUFACTURER
        ),
        "product": usb_string_descriptor(s.get("product") or FALLBACK_PRODUCT),
        "serial": usb_string_descriptor(s.get("serial", FALLBACK_SERIAL)),
    }


def hid_descriptor(data: dict[str, Any] | None = None) -> bytes | None:
    """Extract the 9-byte HID descriptor embedded in the configuration set."""
    if data is None:
        data = load_descriptors()
    config = parse_configuration(data["configuration_descriptor"])
    return config.hid_descriptor


def serve_get_descriptor(
    desc_type: int,
    desc_index: int = 0,
    interface: int = 3,
    data: dict[str, Any] | None = None,
) -> bytes | None:
    """Return descriptor bytes for GET_DESCRIPTOR, or None to stall.

    ``interface`` is the low byte of wIndex; it selects the HID report
    descriptor (interface 3).  BOS (0x0f) and unknown descriptors return None.
    """
    if data is None:
        data = load_descriptors()
    if desc_type == DT_DEVICE:
        return data["device_descriptor"] if desc_index == 0 else None
    if desc_type == DT_CONFIGURATION:
        return data["configuration_descriptor"] if desc_index == 0 else None
    if desc_type == DT_STRING:
        return string_descriptors(data).get(desc_index)
    if desc_type == DT_HID_REPORT:
        if interface == 3:
            return data["hid_report_descriptor"]
        return None
    if desc_type == DT_HID:
        if interface == 3:
            return hid_descriptor(data)
        return None
    if desc_type == DT_BOS:
        return None
    return None


def configuration_summary(data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Convenience parsed summary used by the dump tool and server device info."""
    if data is None:
        data = load_descriptors()
    parsed = parse_configuration(data["configuration_descriptor"])
    return {
        "total_length": parsed.total_length,
        "num_interfaces": parsed.num_interfaces,
        "configuration_value": parsed.configuration_value,
        "interfaces": [
            {
                "number": iface.number,
                "class": iface.interface_class,
                "subclass": iface.sub_class,
                "protocol": iface.protocol,
                "alternates": [
                    {
                        "alternate": alt.alternate,
                        "endpoints": [
                            {
                                "address": ep.address,
                                "attributes": ep.attributes,
                                "max_packet_size": ep.max_packet_size,
                                "interval": ep.interval,
                            }
                            for ep in alt.endpoints
                        ],
                    }
                    for alt in iface.alternates
                ],
            }
            for iface in parsed.interfaces
        ],
    }
