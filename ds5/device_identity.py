"""Device identity and firmware snapshot primitives (ADR-0012, stdlib only).

Privacy contract
----------------
Raw controller identifiers (USB serial, sysfs ``uniq``, Bluetooth MAC) never
leave this module in plaintext.  They are normalized, domain-separated,
HMAC-SHA256 hashed with a per-user random salt and truncated to a stable
32-character hexadecimal ``device_key``.  The raw value is never written to a
file name, JSON object, exception message or log record.

The module intentionally depends only on the Python standard library so it can
be imported by the read-only status projection and offline tools without
pulling in audio, HID or UI dependencies.
"""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
import re
import secrets
import threading

IDENTITY_SOURCE_USB_SERIAL = 'usb_serial'
IDENTITY_SOURCE_BT_MAC = 'bt_mac'
IDENTITY_SOURCE_BRIDGE = 'bt_bridge_virtual_usb'
IDENTITY_SOURCE_UNKNOWN = 'unknown'
IDENTITY_SOURCES = (
    IDENTITY_SOURCE_USB_SERIAL,
    IDENTITY_SOURCE_BT_MAC,
    IDENTITY_SOURCE_BRIDGE,
    IDENTITY_SOURCE_UNKNOWN,
)

FIRMWARE_SOURCE_USB_LIVE = 'usb_live_0x20'
FIRMWARE_SOURCE_BRIDGE_LIVE = 'bridge_live_0x20'
FIRMWARE_SOURCE_BRIDGE_LOCAL = 'bridge_local_0x20'
FIRMWARE_SOURCE_STATIC_CACHE = 'static_cache'
FIRMWARE_SOURCE_SYNTHETIC = 'synthetic'
FIRMWARE_SOURCE_UNKNOWN = 'unknown'
FIRMWARE_SOURCES = (
    FIRMWARE_SOURCE_USB_LIVE,
    FIRMWARE_SOURCE_BRIDGE_LIVE,
    FIRMWARE_SOURCE_BRIDGE_LOCAL,
    FIRMWARE_SOURCE_STATIC_CACHE,
    FIRMWARE_SOURCE_SYNTHETIC,
    FIRMWARE_SOURCE_UNKNOWN,
)
USABLE_FIRMWARE_SOURCES = (
    FIRMWARE_SOURCE_USB_LIVE,
    FIRMWARE_SOURCE_BRIDGE_LIVE,
    FIRMWARE_SOURCE_BRIDGE_LOCAL,
)

_DEVICE_KEY_DOMAIN = b'ds5hub-device-v1\x00'
_SALT_BYTES = 32
_SALT_FILENAME = 'salt'
_SALT_TMP_SUFFIX = '.tmp'
_SERIAL_RE = re.compile(r'^[\x20-\x7e]{4,40}$')
_ZERO_MAC_RE = re.compile(r'^00(:00){5}$')
_MAC_PAIRS_RE = re.compile(r'^[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}$')
_MAC_COMPACT_RE = re.compile(r'^[0-9A-Fa-f]{12}$')
_OLD_FW_RE = re.compile(r' 2020| 2021')
_BOARD_MODELS = {
    0x03: 'BDM-010', 0x04: 'BDM-020', 0x05: 'BDM-030',
    0x06: 'BDM-040', 0x07: 'BDM-050', 0x08: 'BDM-050',
    0x09: 'BDM-060R', 0x11: 'BDM-060M', 0x13: 'BDM-060X',
}

_SALT_LOCK = threading.RLock()


def _text_value(value):
    if value is None:
        return ''
    if isinstance(value, (bytes, bytearray)):
        try:
            value = bytes(value).decode('ascii', 'ignore')
        except Exception:
            return ''
    try:
        text = str(value)
    except Exception:
        return ''
    return text.replace('\x00', '').strip()


def normalize_serial(value):
    """Return a canonical printable USB serial, or ``''`` when invalid."""
    text = _text_value(value)
    if not text:
        return ''
    if not _SERIAL_RE.fullmatch(text):
        return ''
    if text == 'error' or _ZERO_MAC_RE.fullmatch(text):
        return ''
    return text


def normalize_mac(value):
    """Return a canonical lower-case ``aa:bb:cc:dd:ee:ff`` MAC or ``''``.

    Accepts colon-separated, hyphen-separated and bare 12-hex forms as well as
    6 raw bytes.  All-zero and malformed values are rejected.
    """
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) != 6:
            return ''
        text = ':'.join(f'{byte:02x}' for byte in raw)
    else:
        text = _text_value(value)
        if not text:
            return ''
    if not (_MAC_PAIRS_RE.fullmatch(text) or _MAC_COMPACT_RE.fullmatch(text)):
        return ''
    compact = text.replace(':', '').replace('-', '').lower()
    if len(compact) != 12:
        return ''
    if compact == '0' * 12:
        return ''
    return ':'.join(compact[index:index + 2]
                    for index in range(0, 12, 2))


def normalize_uniq(value):
    """Normalize a sysfs HID_UNIQ value (MAC or serial registry format).

    Bluetooth ``uniq`` values are MAC addresses; USB ``uniq`` values are
    serial strings (or MAC-like strings on some kernels).  This reuses the
    same validation as the bridge's uniq parser and calibration serial cleaner.
    """
    mac = normalize_mac(value)
    if mac:
        return mac
    return normalize_serial(value)


def default_identity_dir():
    """Default identity storage directory under the user's config dir."""
    try:
        from .config import CONFIG_DIR
        return os.path.join(CONFIG_DIR, 'identity')
    except Exception:
        base = os.environ.get('XDG_CONFIG_HOME')
        if not base or not os.path.isabs(base):
            base = os.path.join(os.path.expanduser('~'), '.config')
        return os.path.join(base, 'ds5hub-linux', 'identity')


class IdentityStore:
    """Salt-backed HMAC-SHA256 identity-key store.

    The salt lives in ``<directory>/salt`` with directory mode ``0700`` and
    file mode ``0600``.  A missing, short, unreadable or otherwise invalid salt
    is renamed to ``salt.corrupt[.N]`` (never overwriting an earlier quarantine
    file) and replaced with a fresh 32-byte secret; a bad salt is never reused.
    """

    def __init__(self, directory=None):
        self.directory = (os.fspath(directory) if directory is not None
                          else default_identity_dir())
        self.salt_path = os.path.join(self.directory, _SALT_FILENAME)
        self._salt = None
        self._lock = threading.RLock()
        # Best-effort eager initialization so directory/salt permissions are
        # correct immediately after construction.  Failures degrade to an
        # empty key later instead of raising from the constructor.
        try:
            self._salt_bytes()
        except Exception:
            pass

    def __repr__(self):
        return f'<IdentityStore directory={self.directory!r}>'

    # ---------- salt lifecycle -------------------------------------------
    @staticmethod
    def _valid_salt(data):
        return (isinstance(data, (bytes, bytearray))
                and len(data) == _SALT_BYTES
                and any(bytes(data)))

    def _ensure_directory(self):
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass

    def _quarantine_salt(self):
        """Move a corrupt salt aside without overwriting existing backups."""
        candidates = [f'{self.salt_path}.corrupt']
        for index in range(1, 1024):
            candidates.append(f'{self.salt_path}.corrupt.{index}')
        for target in candidates:
            if os.path.lexists(target):
                continue
            try:
                os.rename(self.salt_path, target)
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass
                return target
            except FileNotFoundError:
                return None
            except OSError:
                continue
        return None

    def _repair_permissions(self):
        try:
            mode = os.stat(self.salt_path).st_mode & 0o777
            if mode != 0o600:
                os.chmod(self.salt_path, 0o600)
        except OSError:
            pass

    def _create_salt(self):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, 'O_NOFOLLOW', 0)
        flags |= getattr(os, 'O_CLOEXEC', 0)
        salt = secrets.token_bytes(_SALT_BYTES)
        fd = os.open(self.salt_path, flags, 0o600)
        try:
            view = memoryview(salt)
            written = 0
            while written < len(salt):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError('short salt write')
                written += n
            try:
                os.fsync(fd)
            except OSError:
                pass
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            fd = None
            try:
                os.unlink(self.salt_path)
            except OSError:
                pass
            raise
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        try:
            os.chmod(self.salt_path, 0o600)
        except OSError:
            pass
        return salt

    def _load_or_create_salt(self):
        with _SALT_LOCK:
            try:
                self._ensure_directory()
            except Exception:
                return None
            for _attempt in range(3):
                try:
                    with open(self.salt_path, 'rb') as handle:
                        data = handle.read(_SALT_BYTES + 1)
                except FileNotFoundError:
                    data = None
                except OSError:
                    # Unreadable salt is corrupt: quarantine and create fresh.
                    try:
                        self._quarantine_salt()
                    except Exception:
                        pass
                    data = None
                if data is not None:
                    if self._valid_salt(data):
                        self._repair_permissions()
                        return bytes(data)
                    try:
                        self._quarantine_salt()
                    except Exception:
                        pass
                try:
                    salt = self._create_salt()
                except FileExistsError:
                    # Another process created a salt concurrently; re-read it.
                    continue
                except Exception:
                    return None
                if self._valid_salt(salt):
                    return bytes(salt)
            return None

    def _salt_bytes(self):
        # Re-validate the on-disk salt on each key derivation so a salt that is
        # corrupted/removed/replaced while this store is alive is quarantined
        # and regenerated instead of being silently reused from memory.
        with self._lock:
            salt = self._load_or_create_salt()
            if salt is None:
                return None
            self._salt = salt
            return salt

    # ---------- identity keys --------------------------------------------
    @staticmethod
    def _normalize_for_source(source, raw_value):
        if source == IDENTITY_SOURCE_USB_SERIAL:
            return normalize_serial(raw_value)
        if source == IDENTITY_SOURCE_BT_MAC:
            return normalize_mac(raw_value)
        if source == IDENTITY_SOURCE_BRIDGE:
            return normalize_mac(raw_value)
        return ''

    def device_key(self, source, raw_value):
        """Return a stable 32-hex salted HMAC key, or ``''`` when unknown."""
        source = str(source or '')
        if source not in IDENTITY_SOURCES:
            return ''
        normalized = self._normalize_for_source(source, raw_value)
        if not normalized:
            return ''
        salt = self._salt_bytes()
        if not salt:
            return ''
        message = (_DEVICE_KEY_DOMAIN + source.encode('ascii') + b'\x00'
                   + normalized.encode('ascii'))
        digest = hmac.new(salt, message, hashlib.sha256).hexdigest()
        return digest[:32]


@dataclasses.dataclass(frozen=True)
class DeviceIdentity:
    """Read-only device identity used by the capability model.

    Contains only the salted hashed key and public metadata; raw serial/MAC
    values are never stored here.
    """

    device_key: str = ''
    source: str = IDENTITY_SOURCE_UNKNOWN
    model: str = 'unknown'
    transport: str = ''
    link_kind: str = 'unknown'

    @property
    def key(self):
        return self.device_key

    def as_dict(self):
        return {
            'device_key': self.device_key,
            'source': self.source,
            'model': self.model,
            'transport': self.transport,
            'link_kind': self.link_kind,
        }

    def __getitem__(self, key):
        return self.as_dict()[key]

    def get(self, key, default=None):
        return self.as_dict().get(key, default)

    @classmethod
    def unknown(cls, *, model='unknown', transport='', link_kind='unknown'):
        return cls(device_key='', source=IDENTITY_SOURCE_UNKNOWN,
                   model=model, transport=transport, link_kind=link_kind)


@dataclasses.dataclass(frozen=True)
class BridgeIdentity:
    """Immutable virtual-USB bridge identity (never contains raw MAC/serial)."""

    device_key: str = ''
    source: str = IDENTITY_SOURCE_UNKNOWN
    model: str = 'unknown'
    transport: str = ''
    link_kind: str = 'unknown'
    virtual_busid: str = ''
    virtual_serial_present: bool = False
    firmware_fingerprint: str = ''

    @property
    def key(self):
        return self.device_key

    def as_dict(self):
        return {
            'device_key': self.device_key,
            'source': self.source,
            'model': self.model,
            'transport': self.transport,
            'link_kind': self.link_kind,
            'virtual_busid': self.virtual_busid,
            'virtual_serial_present': bool(self.virtual_serial_present),
            'firmware_fingerprint': self.firmware_fingerprint,
        }

    def __getitem__(self, key):
        return self.as_dict()[key]

    def get(self, key, default=None):
        return self.as_dict().get(key, default)

    @classmethod
    def unknown(cls, *, model='unknown', transport='',
                link_kind='unknown', virtual_busid=''):
        return cls(device_key='', source=IDENTITY_SOURCE_UNKNOWN,
                   model=model, transport=transport, link_kind=link_kind,
                   virtual_busid=virtual_busid,
                   virtual_serial_present=False,
                   firmware_fingerprint='')


def _board_from_hw(hw_version_raw, is_edge):
    if is_edge:
        return 'CFI-ZCP1'
    if isinstance(hw_version_raw, bool) or hw_version_raw is None:
        return ''
    try:
        value = int(hw_version_raw)
    except (TypeError, ValueError, OverflowError):
        return ''
    board = (value >> 8) & 0xFF
    return _BOARD_MODELS.get(board, f'Unknown (0x{board:02x})')


def _canonical_payload(fields):
    canonical = {
        'build_date': fields.get('build_date', ''),
        'build_time': fields.get('build_time', ''),
        'fw_type': fields.get('fw_type'),
        'fw_series': fields.get('fw_series'),
        'hw_version_raw': fields.get('hw_version_raw'),
        'sw_version_raw': fields.get('sw_version_raw'),
        'update_version': fields.get('update_version'),
        'update_info': fields.get('update_info'),
        'sbl_version': fields.get('sbl_version'),
        'venom_version': fields.get('venom_version'),
        'spider_version': fields.get('spider_version'),
    }
    text = json.dumps(canonical, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=True)
    return hashlib.sha256(text.encode('ascii')).hexdigest()


def _as_int_or_none(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


@dataclasses.dataclass(frozen=True)
class FirmwareSnapshot:
    """Immutable 0x20 firmware information snapshot.

    ``source`` distinguishes live reads from static/synthetic fallbacks.
    Only live sources (USB live, bridge live, bridge local cache of a live
    read) can be ``usable_for_profile`` and carry a firmware fingerprint.
    """

    source: str = FIRMWARE_SOURCE_UNKNOWN
    build_date: str = ''
    build_time: str = ''
    firmware_date: str = ''
    fw_type: int | None = None
    fw_series: int | None = None
    hw_version_raw: int | None = None
    sw_version_raw: int | None = None
    update_version: int | None = None
    update_info: int | None = None
    sbl_version: int | None = None
    venom_version: int | None = None
    spider_version: int | None = None
    board: str = ''
    old_firmware: bool = False
    fingerprint: str = ''
    usable_for_profile: bool = False

    def as_dict(self):
        return {
            'source': self.source,
            'build_date': self.build_date,
            'build_time': self.build_time,
            'firmware_date': self.firmware_date,
            'fw_type': self.fw_type,
            'fw_series': self.fw_series,
            'hw_version_raw': self.hw_version_raw,
            'sw_version_raw': self.sw_version_raw,
            'update_version': self.update_version,
            'update_info': self.update_info,
            'sbl_version': self.sbl_version,
            'venom_version': self.venom_version,
            'spider_version': self.spider_version,
            'board': self.board,
            'old_firmware': bool(self.old_firmware),
            'fingerprint': self.fingerprint,
            'usable_for_profile': bool(self.usable_for_profile),
        }

    def to_dict(self):
        return self.as_dict()

    def __getitem__(self, key):
        return self.as_dict()[key]

    def get(self, key, default=None):
        return self.as_dict().get(key, default)

    def with_source(self, source):
        if source == self.source:
            return self
        return dataclasses.replace(self, source=source)

    @classmethod
    def unknown_snapshot(cls):
        return cls(source=FIRMWARE_SOURCE_UNKNOWN)

    @classmethod
    def from_parse_info(cls, info, source=FIRMWARE_SOURCE_UNKNOWN,
                        usable=True, *, is_edge=False):
        """Build a snapshot from a parsed 0x20 dict (``calibrate.parse_info``).

        Non-live sources are never marked usable and never receive a firmware
        fingerprint, even when parsed data is supplied.
        """
        if not isinstance(info, dict):
            try:
                info = dict(info)
            except Exception:
                return cls.unknown_snapshot()
        source = str(source or FIRMWARE_SOURCE_UNKNOWN)
        if source not in FIRMWARE_SOURCES:
            return cls.unknown_snapshot()
        if source not in USABLE_FIRMWARE_SOURCES:
            # Static/synthetic/unknown data must not be parsed into a real
            # firmware fingerprint or usable profile identity.
            return cls(source=source)
        build_date = _text_value(info.get('build_date', ''))
        build_time = _text_value(info.get('build_time', ''))
        firmware_date = _text_value(
            info.get('firmware_date') or f'{build_date} {build_time}'.strip())
        fw_type = _as_int_or_none(info.get('fw_type'))
        fw_series = _as_int_or_none(info.get('fw_series'))
        hw_version_raw = _as_int_or_none(info.get('hw_version_raw'))
        sw_version_raw = _as_int_or_none(info.get('sw_version_raw'))
        update_version = _as_int_or_none(info.get('update_version'))
        update_info = _as_int_or_none(info.get('update_info'))
        sbl_version = _as_int_or_none(info.get('sbl_version'))
        venom_version = _as_int_or_none(info.get('venom_version'))
        spider_version = _as_int_or_none(info.get('spider_version'))
        board = _text_value(info.get('board', '')) or _board_from_hw(
            hw_version_raw, is_edge or bool(info.get('is_edge', False)))
        old_raw = info.get('old_firmware')
        if old_raw is None:
            old_firmware = bool(_OLD_FW_RE.search(firmware_date))
        else:
            old_firmware = bool(old_raw)
        fields = {
            'build_date': build_date,
            'build_time': build_time,
            'firmware_date': firmware_date,
            'fw_type': fw_type,
            'fw_series': fw_series,
            'hw_version_raw': hw_version_raw,
            'sw_version_raw': sw_version_raw,
            'update_version': update_version,
            'update_info': update_info,
            'sbl_version': sbl_version,
            'venom_version': venom_version,
            'spider_version': spider_version,
            'board': board,
            'old_firmware': old_firmware,
        }
        fingerprint = _canonical_payload(fields)
        return cls(source=source, fingerprint=fingerprint,
                   usable_for_profile=bool(usable), **fields)

    @classmethod
    def from_raw(cls, raw, source=FIRMWARE_SOURCE_UNKNOWN, *, is_edge=False):
        """Parse raw 64-byte 0x20 report; invalid input degrades to unknown."""
        source = str(source or FIRMWARE_SOURCE_UNKNOWN)
        if source not in FIRMWARE_SOURCES:
            return cls.unknown_snapshot()
        if source not in USABLE_FIRMWARE_SOURCES:
            # Static cache/synthetic reports are never treated as real firmware.
            if source == FIRMWARE_SOURCE_UNKNOWN:
                return cls.unknown_snapshot()
            return cls(source=source)
        try:
            data = bytes(raw)
        except Exception:
            return cls.unknown_snapshot()
        if len(data) < 64 or data[0] != 0x20:
            return cls.unknown_snapshot()
        try:
            build_date = data[1:12].split(b'\x00', 1)[0].decode(
                'ascii', 'ignore')
            build_time = data[12:20].split(b'\x00', 1)[0].decode(
                'ascii', 'ignore')
            info = {
                'build_date': build_date,
                'build_time': build_time,
                'firmware_date': f'{build_date} {build_time}',
                'fw_type': int.from_bytes(data[20:22], 'little'),
                'fw_series': int.from_bytes(data[22:24], 'little'),
                'hw_version_raw': int.from_bytes(data[24:28], 'little'),
                'sw_version_raw': int.from_bytes(data[28:32], 'little'),
                'update_version': int.from_bytes(data[44:46], 'little'),
                'update_info': data[46],
                'sbl_version': int.from_bytes(data[48:52], 'little'),
                'venom_version': int.from_bytes(data[52:56], 'little'),
                'spider_version': int.from_bytes(data[56:60], 'little'),
            }
            snapshot = cls.from_parse_info(info, source, usable=True,
                                           is_edge=is_edge)
            if snapshot.source != source or not snapshot.fingerprint:
                return cls.unknown_snapshot()
            return snapshot
        except Exception:
            return cls.unknown_snapshot()


def unknown_snapshot():
    """Module-level alias for :meth:`FirmwareSnapshot.unknown_snapshot`."""
    return FirmwareSnapshot.unknown_snapshot()


__all__ = [
    'IdentityStore',
    'DeviceIdentity',
    'BridgeIdentity',
    'FirmwareSnapshot',
    'unknown_snapshot',
    'default_identity_dir',
    'normalize_serial',
    'normalize_mac',
    'normalize_uniq',
    'IDENTITY_SOURCE_USB_SERIAL',
    'IDENTITY_SOURCE_BT_MAC',
    'IDENTITY_SOURCE_BRIDGE',
    'IDENTITY_SOURCE_UNKNOWN',
    'IDENTITY_SOURCES',
    'FIRMWARE_SOURCE_USB_LIVE',
    'FIRMWARE_SOURCE_BRIDGE_LIVE',
    'FIRMWARE_SOURCE_BRIDGE_LOCAL',
    'FIRMWARE_SOURCE_STATIC_CACHE',
    'FIRMWARE_SOURCE_SYNTHETIC',
    'FIRMWARE_SOURCE_UNKNOWN',
    'FIRMWARE_SOURCES',
    'USABLE_FIRMWARE_SOURCES',
]
