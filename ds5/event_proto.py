"""Host event protocol: JSON line validation, wire messages, session data."""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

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

TRANSIENT_VARIANTS = {
    'weapon.fire': ('pistol', 'rifle', 'smg', 'shotgun', 'sniper', 'bow', 'default'),
    'combat.parry': ('perfect', 'normal', 'default'),
    'combat.block': ('default',),
    'combat.clash': ('steel', 'wood', 'stone', 'default'),
    'combat.hit': ('light', 'heavy', 'flesh', 'default'),
    'motion.footstep': ('grass', 'stone', 'wood', 'metal', 'gravel', 'sand', 'snow',
                        'water', 'mud', 'leaves', 'ice', 'default'),
    'motion.swing': ('blade', 'default'),
    'motion.land': ('light', 'heavy', 'default'),
    'motion.bow_release': ('arrow', 'default'),
    'ui.tick': ('move', 'confirm', 'cancel', 'error', 'default'),
    'impact': ('blunt', 'explosion', 'default'),
}

LAYER_VARIANTS = {
    'ambience.weather': ('wind', 'rain', 'default'),
    'motion.bow_draw': ('taut', 'default'),
}

_CLIENT_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,63}')
_LAYER_ID_RE = re.compile(r'[A-Za-z0-9._-]{1,32}')
_MAX_SEQ = (1 << 53) - 1


@dataclass(frozen=True)
class Hello:
    v: int
    client: str


@dataclass(frozen=True)
class Event:
    event: str
    variant: str
    intensity: float
    pan: float
    seq: int | None = None


@dataclass(frozen=True)
class Layer:
    id: str
    on: bool
    event: str | None
    variant: str
    intensity: float
    pan: float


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
    return Hello(v=v, client=client)


def _number(obj, key, default, lo, hi):
    if key not in obj:
        return float(default)
    value = obj[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProtocolError('bad_request', f'{key} must be a finite number')
    try:
        value = float(value)
    except (OverflowError, ValueError):
        raise ProtocolError('bad_request', f'{key} must be a finite number') from None
    if not math.isfinite(value):
        raise ProtocolError('bad_request', f'{key} must be a finite number')
    if value < lo:
        return float(lo)
    if value > hi:
        return float(hi)
    return value


def _parse_event(obj):
    event = obj.get('event')
    if not isinstance(event, str) or event not in TRANSIENT_VARIANTS:
        raise ProtocolError('unsupported_name', 'unknown event')
    variants = TRANSIENT_VARIANTS[event]
    variant = obj.get('variant', 'default')
    if not isinstance(variant, str) or variant not in variants:
        raise ProtocolError('unsupported_name', 'unknown event variant')
    intensity = _number(obj, 'intensity', 0.6, 0.0, 1.0)
    pan = _number(obj, 'pan', 0.0, -1.0, 1.0)
    seq = None
    if 'seq' in obj:
        seq = obj['seq']
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0 or seq > _MAX_SEQ:
            raise ProtocolError('bad_request', 'seq must be an integer in [0, 2**53-1]')
    return Event(event=event, variant=variant, intensity=intensity, pan=pan, seq=seq)


def _parse_layer(obj):
    ident = obj.get('id')
    if not isinstance(ident, str) or not _LAYER_ID_RE.fullmatch(ident):
        raise ProtocolError('bad_request', 'invalid layer id')
    on = obj.get('on', True)
    if not isinstance(on, bool):
        raise ProtocolError('bad_request', 'on must be a boolean')
    if on:
        event = obj.get('event')
        if not isinstance(event, str) or event not in LAYER_VARIANTS:
            raise ProtocolError('unsupported_name', 'unknown layer event')
        variant = obj.get('variant', 'default')
        if not isinstance(variant, str) or variant not in LAYER_VARIANTS[event]:
            raise ProtocolError('unsupported_name', 'unknown layer variant')
        intensity = _number(obj, 'intensity', 0.4, 0.0, 1.0)
        pan = _number(obj, 'pan', 0.0, -1.0, 1.0)
        return Layer(id=ident, on=True, event=event, variant=variant,
                     intensity=intensity, pan=pan)
    if 'event' in obj:
        event = obj['event']
        if not isinstance(event, str) or event not in LAYER_VARIANTS:
            raise ProtocolError('unsupported_name', 'unknown layer event')
        if 'variant' in obj:
            variant = obj['variant']
            if not isinstance(variant, str) or variant not in LAYER_VARIANTS[event]:
                raise ProtocolError('unsupported_name', 'unknown layer variant')
    elif 'variant' in obj:
        variant = obj['variant']
        if not isinstance(variant, str) or variant != 'default':
            raise ProtocolError('unsupported_name', 'unknown layer variant')
    _number(obj, 'intensity', 0.4, 0.0, 1.0)
    _number(obj, 'pan', 0.0, -1.0, 1.0)
    return Layer(id=ident, on=False, event=None, variant='default',
                 intensity=0.0, pan=0.0)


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
                 max_line: int = MAX_LINE_BYTES) -> dict:
    return {'type': 'welcome', 'v': PROTOCOL_VERSION, 'sid': sid, 'lease_ms': lease_ms,
            'limits': {'max_clients': max_clients, 'max_line': max_line}}


def make_pong() -> dict:
    return {'type': 'pong'}


def encode_json(obj) -> bytes:
    return json.dumps(obj, separators=(',', ':'), allow_nan=False,
                      ensure_ascii=False).encode('utf-8') + b'\n'
