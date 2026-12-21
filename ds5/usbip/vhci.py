"""Attach/detach helpers for the Linux vhci-hcd driver.

vhci-hcd must already be loaded by the user (we never call sudo / modprobe):

    sudo modprobe vhci-hcd

The kernel interface lives at /sys/devices/platform/vhci_hcd.0/.  Modern
kernels expect ``attach`` to be written as ``<port> <sockfd> <devid> <speed>``
with the Linux usb_device_speed enum (3 = high).  For compatibility with
older/simplified 3-field fixtures this module falls back to the documented
``<sockfd> <devid> <speed>`` form when no status table is available.
"""

from __future__ import annotations

import argparse
import socket
import sys
from pathlib import Path
from typing import Any, NamedTuple

from .protocol import (
    DEFAULT_DEVID,
    OP_REP_IMPORT,
    STATUS_OK,
    USBIP_VERSION,
    decode_op_header,
    decode_op_rep_import,
    encode_op_req_import,
)

DEFAULT_VHCI_ROOT = Path("/sys/devices/platform/vhci_hcd.0")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 3240

# Values as described by the toolkit wire contract (busnum 1, devnum 2).
DEVID = DEFAULT_DEVID  # 0x00010002
VHCI_SPEED_HIGH = 2  # value used by the simplified 3-field attach form
LINUX_USB_SPEED_HIGH = 3  # enum usb_device_speed used by current kernels

USBIP_DEVICE_WIRE_SIZE = 256 + 32 + 24  # usbip_usb_device without interfaces
VDEV_ST_NULL = 4


class DetachError(RuntimeError, ValueError):
    """The detach target could not be resolved to a vhci port."""


class VhciStatus(NamedTuple):
    hub: str
    port: int
    status: int
    speed: int
    devid: int
    sockfd: int
    local_busid: str


def _require_vhci_dir(vhci_root: str | Path = DEFAULT_VHCI_ROOT) -> Path:
    root = Path(vhci_root)
    if not root.is_dir():
        raise RuntimeError(
            "vhci-hcd is not loaded: "
            f"{root} does not exist. Load it first with: sudo modprobe vhci-hcd"
        )
    return root


def _write_sysfs(root: Path, name: str, text: str) -> None:
    if name not in ("attach", "detach"):
        raise ValueError(f"unsupported vhci attribute: {name}")
    path = Path(root) / name
    try:
        with path.open("w", encoding="ascii") as handle:
            handle.write(text)
            handle.flush()
    except PermissionError as exc:
        raise RuntimeError(
            f"failed to write {path}: {exc}; "
            "请先运行 sudo tools/setup_root.sh（重启后需重新授权）"
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"failed to write {path}: {exc}") from exc


def parse_status(text: str) -> list[VhciStatus]:
    """Parse vhci-hcd's status table (one line per port)."""
    entries: list[VhciStatus] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 7 or parts[0] not in ("hs", "ss"):
            continue
        try:
            entries.append(
                VhciStatus(
                    hub=parts[0],
                    port=int(parts[1]),
                    status=int(parts[2]),
                    speed=int(parts[3]),
                    devid=int(parts[4], 16),
                    sockfd=int(parts[5]),
                    local_busid=parts[6],
                )
            )
        except ValueError:
            continue
    return entries


def status(vhci_root: str | Path = DEFAULT_VHCI_ROOT) -> str:
    """Read /sys/devices/platform/vhci_hcd.0/status."""
    root = _require_vhci_dir(vhci_root)
    path = root / "status"
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise RuntimeError(f"failed to read {path}: {exc}") from exc


def _find_free_port(vhci_root: Path) -> int | None:
    try:
        text = status(vhci_root)
    except RuntimeError:
        return None
    entries = parse_status(text)
    if not entries:
        # No kernel-style status table (simplified fixture): use 3-field form.
        return None
    # Prefer a completely free high-speed port (VDEV_ST_NULL).
    for entry in entries:
        if entry.hub == "hs" and entry.status == VDEV_ST_NULL:
            return entry.port
    raise RuntimeError("no free high-speed vhci port available")


def resolve_attached_port(
    busid: str | None = None,
    vhci_root: str | Path = DEFAULT_VHCI_ROOT,
    *,
    devid: int = DEVID,
) -> int | None:
    """Resolve the vhci port of an attached device from the status table.

    The remote USB/IP busid (for example ``1-1``) is not necessarily the
    kernel's ``local_busid`` (for example ``8-1``), so match an active entry
    by ``local_busid`` first and then by ``devid``.  Returns ``None`` when the
    status table cannot be read or has no matching active entry.
    """
    try:
        entries = parse_status(status(vhci_root))
    except Exception:
        return None
    active = [entry for entry in entries if entry.status != VDEV_ST_NULL]
    if busid:
        for entry in active:
            if entry.local_busid == busid:
                return entry.port
    try:
        wanted_devid = int(devid)
    except (TypeError, ValueError):
        return None
    for entry in active:
        if entry.devid == wanted_devid:
            return entry.port
    return None


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("USB/IP server closed the connection")
        data += chunk
    return bytes(data)


def import_and_connect(
    busid: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = 5.0,
) -> tuple[socket.socket, dict[str, Any]]:
    """Open a TCP connection, send OP_REQ_IMPORT and consume OP_REP_IMPORT.

    The returned socket is still open and ready to be handed to vhci-hcd.
    """
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        sock.sendall(encode_op_req_import(busid))
        header = _recv_exact(sock, 8)
        version, code, reply_status = decode_op_header(header)
        if version != USBIP_VERSION:
            raise RuntimeError(
                f"USB/IP version mismatch: server sent 0x{version:04x}"
            )
        if code != OP_REP_IMPORT:
            raise RuntimeError(f"unexpected USB/IP reply code 0x{code:04x}")
        if reply_status != STATUS_OK:
            raise RuntimeError(
                f"USB/IP import failed for busid {busid!r} (status {reply_status})"
            )
        body = _recv_exact(sock, USBIP_DEVICE_WIRE_SIZE)
        status_value, device = decode_op_rep_import(header + body)
        if status_value != STATUS_OK or device is None:
            raise RuntimeError(
                f"USB/IP import failed for busid {busid!r} (status {status_value})"
            )
        sock.settimeout(None)
        return sock, {
            "path": device.path,
            "busid": device.busid,
            "busnum": device.busnum,
            "devnum": device.devnum,
            "speed": device.speed,
            "vid": device.idVendor,
            "pid": device.idProduct,
        }
    except BaseException:
        sock.close()
        raise


def attach(
    busid: str = "1-1",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    vhci_root: str | Path = DEFAULT_VHCI_ROOT,
    devid: int = DEVID,
    speed: int = VHCI_SPEED_HIGH,
    timeout: float = 5.0,
) -> int | None:
    """Open a USB/IP import connection and attach it to vhci-hcd.

    Returns the vhci port number when the real 4-field kernel interface was
    used, or None for the simplified 3-field fallback.
    """
    root = _require_vhci_dir(vhci_root)
    sock, _device = import_and_connect(busid, host, port, timeout)
    try:
        sockfd = sock.fileno()
        attach_path = root / "attach"
        if not attach_path.exists():
            raise RuntimeError(f"missing vhci attach attribute: {attach_path}")

        free_port = _find_free_port(root)
        if free_port is not None:
            # Current Linux vhci-hcd: <port> <sockfd> <devid> <speed> decimal,
            # speed is enum usb_device_speed (3 = high speed).
            _write_sysfs(
                root,
                "attach",
                f"{free_port} {sockfd} {devid} {LINUX_USB_SPEED_HIGH}",
            )
            return free_port

        # Simplified 3-field form from the toolkit contract: sockfd devid speed
        # (devid in hex, speed 2 = high).  The kernel chooses a port itself;
        # when it exposes the status table we can still resolve the port that
        # was just assigned so callers can detach it later.
        _write_sysfs(root, "attach", f"{sockfd} 0x{devid:08x} {speed}")
        return resolve_attached_port(busid, root, devid=devid)
    finally:
        # vhci-hcd takes its own reference to the socket during attach.
        sock.close()


def detach(port: int | str, vhci_root: str | Path = DEFAULT_VHCI_ROOT) -> None:
    """Detach the virtual device on the given vhci port or local busid.

    The kernel ``detach`` attribute only accepts a port number.  A string
    target is accepted when it is a decimal port number or occurs in the
    ``local_busid`` column of the status table (which is the virtual busid
    such as ``8-1``, not the remote USB/IP busid).
    """
    root = _require_vhci_dir(vhci_root)
    detach_path = root / "detach"
    if not detach_path.exists():
        raise RuntimeError(f"missing vhci detach attribute: {detach_path}")
    if isinstance(port, int) and not isinstance(port, bool):
        if port < 0:
            raise DetachError(f"invalid vhci port: {port}")
        target = str(port)
    else:
        value = str(port).strip()
        try:
            numeric = int(value, 10)
        except ValueError:
            numeric = None
        if numeric is not None:
            if numeric < 0:
                raise DetachError(f"invalid vhci port: {value!r}")
            target = str(numeric)
        else:
            resolved = None
            try:
                entries = parse_status(status(vhci_root))
            except RuntimeError as exc:
                raise DetachError(
                    f"cannot resolve vhci detach target {value!r}: {exc}"
                ) from exc
            for entry in entries:
                if entry.local_busid == value:
                    resolved = entry.port
                    break
            if resolved is None:
                raise DetachError(
                    f"cannot resolve vhci detach target {value!r}: "
                    "no matching local_busid in vhci status"
                )
            target = str(resolved)
    _write_sysfs(root, "detach", target)


def run_attach(
    busid: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    vhci_root: str | Path = DEFAULT_VHCI_ROOT,
) -> int:
    """CLI entry: attach ``busid`` to vhci-hcd, returning an exit status."""
    try:
        attached_port = attach(busid, host, port, vhci_root=vhci_root)
    except Exception as exc:
        print(f"attach failed: {exc}", file=sys.stderr)
        return 1
    if attached_port is None:
        print(f"attached {busid}")
    else:
        print(f"attached {busid} on vhci port {attached_port}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Attach a USB/IP device to vhci-hcd")
    parser.add_argument("busid", help="USB/IP busid, e.g. 1-1")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)
    return run_attach(args.busid, args.host, args.port)


if __name__ == "__main__":
    raise SystemExit(main())
