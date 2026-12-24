"""Host event protocol: JSON line validation, wire messages, session data."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .haptic_catalog import (
    DEFAULT_CATALOG,
    DEFAULT_INTENSITY,
    DEFAULT_PAN,
    EVENT_INTENSITY_DEFAULT,
    EVENT_INTENSITY_RANGE,
    EVENT_PAN_DEFAULT,
    EVENT_PAN_RANGE,
    INTENSITY_RANGE,
    LAYER_ID_MAX_LEN,
    LAYER_ID_PATTERN,
    LAYER_ID_RE,
    LAYER_INTENSITY_DEFAULT,
    LAYER_INTENSITY_RANGE,
    LAYER_KIND,
    LAYER_PAN_DEFAULT,
    LAYER_PAN_RANGE,
    LAYER_VARIANTS,
    MAX_LAYER_ID_LEN,
    MAX_SEQ,
    MISSING,
    PAN_RANGE,
    TRANSIENT_KIND,
    TRANSIENT_VARIANTS,
    CatalogError,
    Event,
    InvalidArgument,
    Layer,
    UnknownEvent,
    UnknownVariant,
    build_wire_event,
    build_wire_layer,
    sanitize_layer_id,
    validate_layer_id,
)

PROTOCOL_VERSION = 1
DEFAULT_PORT = 27832
MAX_LINE_BYTES = 4096
LEASE_MS = 1000
HELLO_TIMEOUT = 2.0
HEARTBEAT_TIMEOUT = 3.0
MAX_CLIENTS = 8
MAX_LAYERS_PER_SESSION = 4
MAX_LAYERS_TOTAL = 8
EVENT_RATE_HZ = 100
EVENT_BURST = 32
GLOBAL_EVENT_RATE_HZ = 300
GLOBAL_EVENT_BURST = 24
EVENT_MAX_LINE = MAX_LINE_BYTES

# TRANSIENT_VARIANTS / LAYER_VARIANTS are generated from the single catalog
# source of truth as ordinary mutable dicts (preserves the historical public
# mapping API and exact key/variant order).
_CLIENT_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,63}')
# Compatibility aliases for the previously private constants.
_LAYER_ID_RE = LAYER_ID_RE
_MAX_SEQ = MAX_SEQ


@dataclass(frozen=True)
class Hello:
    v: int
    client: str
    capabilities: tuple = ()


@dataclass(frozen=True)
class Control:
    op: str


@dataclass(frozen=True)
class Ping:
    pass


@dataclass(frozen=True)
class SessionClosed:
    pass


class ProtocolError(Exception):
    def __init__(self, code, msg='', fatal=False):
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.fatal = fatal


def _reject_constant(token):
    raise ValueError(f'non-finite JSON constant: {token}')


def decode_json_line(raw: bytes) -> dict:
    if not isinstance(raw, (bytes, bytearray)):
        raise ProtocolError('bad_json', 'line must be bytes', fatal=True)
    if len(raw) > MAX_LINE_BYTES:
        raise ProtocolError('too_large', f'line exceeds {MAX_LINE_BYTES} bytes', fatal=True)
    try:
        text = bytes(raw).decode('utf-8')
        obj = json.loads(text, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ProtocolError('bad_json', str(exc) or 'invalid json', fatal=True) from None
    if not isinstance(obj, dict):
        raise ProtocolError('bad_json', 'top-level value must be an object', fatal=True)
    return obj


def parse_hello(obj: dict) -> Hello:
    if not isinstance(obj, dict) or obj.get('type') != 'hello':
        raise ProtocolError('bad_request', 'expected hello')
    v = obj.get('v')
    if isinstance(v, bool) or not isinstance(v, int) or v != PROTOCOL_VERSION:
        raise ProtocolError('bad_version', 'unsupported protocol version', fatal=True)
    client = obj.get('client')
    if not isinstance(client, str) or not _CLIENT_RE.fullmatch(client):
        raise ProtocolError('bad_request', 'invalid client name')
    raw_capabilities = obj.get('capabilities')
    if isinstance(raw_capabilities, list):
        capabilities = tuple(
            cap for cap in raw_capabilities if isinstance(cap, str))
    else:
        capabilities = ()
    return Hello(v=v, client=client, capabilities=capabilities)


def _parse_event(obj):
    try:
        return build_wire_event(
            event=obj.get('event'),
            variant=obj['variant'] if 'variant' in obj else MISSING,
            intensity=obj['intensity'] if 'intensity' in obj else MISSING,
            pan=obj['pan'] if 'pan' in obj else MISSING,
            seq=obj['seq'] if 'seq' in obj else MISSING,
            due_sample=(obj['due_sample']
                        if 'due_sample' in obj else MISSING),
        )
    except CatalogError as exc:
        raise ProtocolError(exc.code, exc.message, fatal=False) from None


def _parse_layer(obj):
    try:
        return build_wire_layer(
            obj.get('id'),
            on=obj['on'] if 'on' in obj else MISSING,
            event=obj['event'] if 'event' in obj else MISSING,
            variant=obj['variant'] if 'variant' in obj else MISSING,
            intensity=obj['intensity'] if 'intensity' in obj else MISSING,
            pan=obj['pan'] if 'pan' in obj else MISSING,
        )
    except CatalogError as exc:
        raise ProtocolError(exc.code, exc.message, fatal=False) from None


def parse_command(obj: dict) -> Event | Layer | Control | Ping:
    if not isinstance(obj, dict):
        raise ProtocolError('bad_request', 'command must be an object')
    kind = obj.get('type')
    if not isinstance(kind, str):
        raise ProtocolError('bad_request', 'missing command type')
    if kind == 'event':
        return _parse_event(obj)
    if kind == 'layer':
        return _parse_layer(obj)
    if kind == 'control':
        if obj.get('op') != 'clear':
            raise ProtocolError('bad_request', 'unsupported control op')
        return Control('clear')
    if kind == 'ping':
        return Ping()
    raise ProtocolError('bad_request', f'unknown command type: {kind}')


def make_error(code: str, msg: str = '') -> dict:
    return {'type': 'error', 'code': code, 'msg': msg}


def make_welcome(sid: int, lease_ms: int = LEASE_MS,
                 max_clients: int = MAX_CLIENTS,
                 max_line: int = MAX_LINE_BYTES,
                 capabilities=None) -> dict:
    welcome = {'type': 'welcome', 'v': PROTOCOL_VERSION, 'sid': sid,
               'lease_ms': lease_ms,
               'limits': {'max_clients': max_clients, 'max_line': max_line}}
    if capabilities:
        if isinstance(capabilities, str):
            caps = [capabilities]
        else:
            try:
                caps = [cap for cap in capabilities
                        if isinstance(cap, str)]
            except TypeError:
                caps = []
        if caps:
            welcome['capabilities'] = caps
    return welcome


def make_pong() -> dict:
    return {'type': 'pong'}


def encode_json(obj) -> bytes:
    return json.dumps(obj, separators=(',', ':'), allow_nan=False,
                      ensure_ascii=False).encode('utf-8') + b'\n'
