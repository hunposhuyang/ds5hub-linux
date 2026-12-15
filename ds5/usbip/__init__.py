"""Userspace USB/IP server and vhci-hcd helpers for a virtual DualSense."""

from .descriptors import (
    DEFAULT_JSON_PATH,
    capture_real,
    load_descriptors,
    save_descriptors,
)
from .protocol import (
    DEFAULT_DEVID,
    OP_REP_DEVLIST,
    OP_REP_IMPORT,
    OP_REQ_DEVLIST,
    OP_REQ_IMPORT,
    USBIP_VERSION,
    UsbipDevice,
    UsbipInterface,
)
from .server import DeviceBackend, UsbipServer

__all__ = [
    "DEFAULT_DEVID",
    "DEFAULT_JSON_PATH",
    "DeviceBackend",
    "OP_REP_DEVLIST",
    "OP_REP_IMPORT",
    "OP_REQ_DEVLIST",
    "OP_REQ_IMPORT",
    "USBIP_VERSION",
    "UsbipDevice",
    "UsbipInterface",
    "UsbipServer",
    "capture_real",
    "load_descriptors",
    "save_descriptors",
]
