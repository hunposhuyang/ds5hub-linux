#!/usr/bin/env python3
"""Dump the DualSense descriptors captured from sysfs and save them as JSON.

Usage:
    .venv/bin/python tools/dump_descriptors.py [--output PATH] [--no-save]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5.usbip.descriptors import (  # noqa: E402
    DEFAULT_JSON_PATH,
    capture_real,
    parse_configuration,
    save_descriptors,
    string_descriptors,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_JSON_PATH,
        help=f"output JSON path (default: {DEFAULT_JSON_PATH})",
    )
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="dump only, do not write the JSON capture",
    )
    parser.add_argument(
        "--from-json",
        type=Path,
        default=None,
        help="load an existing capture instead of reading sysfs",
    )
    args = parser.parse_args(argv)

    if args.from_json is not None:
        from ds5.usbip.descriptors import load_descriptors

        data = load_descriptors(args.from_json)
        source = f"json {args.from_json}"
    else:
        try:
            data = capture_real()
            source = "sysfs"
        except Exception:
            data = capture_real(fallback=True)
            source = "fallback capture"

    device = data["device_descriptor"]
    config = data["configuration_descriptor"]
    hid = data["hid_report_descriptor"]
    strings_data = data["strings"]
    parsed = parse_configuration(config)
    str_descs = string_descriptors(data)

    print(f"source: {source}")
    print(f"device descriptor: {len(device)} bytes  {device.hex(' ')}")
    print(
        f"configuration descriptor set: {len(config)} bytes "
        f"(wTotalLength={parsed.total_length}, bNumInterfaces={parsed.num_interfaces}, "
        f"bConfigurationValue={parsed.configuration_value})"
    )
    for iface in parsed.interfaces:
        print(
            f"  interface {iface.number}: class={iface.interface_class} "
            f"subclass={iface.sub_class} protocol={iface.protocol}"
        )
        for alt in iface.alternates:
            eps = ", ".join(
                f"EP 0x{ep.address:02x} attr=0x{ep.attributes:02x} "
                f"maxpkt={ep.max_packet_size} interval={ep.interval}"
                for ep in alt.endpoints
            )
            print(f"    alt {alt.alternate}: {eps or '(no endpoints)'}")
    print(
        f"HID report descriptor: {len(hid)} bytes"
        + (f" (HID descriptor wDescriptorLength={parsed.hid_report_length})")
    )
    print(f"  {hid.hex(' ')}")
    print("strings:")
    for key in ("manufacturer", "product", "serial"):
        text = strings_data.get(key, "")
        encoded = str_descs[{"manufacturer": 1, "product": 2, "serial": 3}[key]]
        print(f"  {key}: {text!r} -> {len(encoded)} bytes {encoded.hex(' ')}")

    if not args.no_save:
        path = save_descriptors(data, args.output)
        print(f"saved: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
