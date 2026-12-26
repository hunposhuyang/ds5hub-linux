"""Device capability model for DualSense / DualSense Edge (ADR-0012).

Pure standard-library data model: no HID I/O, no bridge/audio imports and no
device discovery.  Callers collect metadata (``HidDevice`` or a plain dict)
and pass it to :func:`build_capabilities`; unknown models/links always degrade
explicitly instead of guessing capabilities.
"""
from __future__ import annotations

import dataclasses
from collections.abc import Mapping

from .device_identity import (
    FIRMWARE_SOURCE_UNKNOWN,
    FIRMWARE_SOURCES,
    USABLE_FIRMWARE_SOURCES,
    BridgeIdentity,
    DeviceIdentity,
    FirmwareSnapshot,
)
from .timebase import BT_PACKET_PERIOD_MS, HOST_RATE

SCHEMA_VERSION = 1

VID_SONY = 0x054C
PID_DUALSENSE = 0x0CE6
PID_EDGE = 0x0DF2

MODEL_DUALSENSE = 'DualSense'
MODEL_DUALSENSE_EDGE = 'DualSense Edge'
MODEL_UNKNOWN = 'unknown'

LINK_USB_WIRED = 'usb_wired'
LINK_BT_HID = 'bt_hid'
LINK_BT_BRIDGE_VIRTUAL_USB = 'bt_bridge_virtual_usb'
LINK_UNKNOWN = 'unknown'
LINK_KINDS = (
    LINK_USB_WIRED,
    LINK_BT_HID,
    LINK_BT_BRIDGE_VIRTUAL_USB,
    LINK_UNKNOWN,
)

HAPTIC_PATH_USB = 'usb_4ch_48k_s16'
HAPTIC_PATH_BT = 'bt_3k_s8'
HAPTIC_PATH_NONE = 'none'

FEATURE_KEYS = (
    'speaker',
    'microphone',
    'usb_audio',
    'monitor',
    'bt_stream',
    'requires_bridge',
    'requires_pending',
    'adaptive_trigger_source',
    'lightbar_source',
    'edge_buttons',
    'haptics_only_0x32',
    'calibration_supported',
    'virtual_usb',
    'host_actuator_channels',
)
AUDIO_KEYS = (
    'speaker',
    'microphone',
    'usb_audio',
    'monitor',
    'bt_stream',
    'host_sample_rate',
    'channels',
)
CAPABILITY_KEYS = (
    'schema',
    'model',
    'product_id',
    'vendor_id',
    'is_edge',
    'link_kind',
    'identity',
    'firmware',
    'haptic',
    'audio',
    'features',
    'degraded',
)


def _empty_features(is_edge=False):
    return {
        'speaker': False,
        'microphone': False,
        'usb_audio': False,
        'monitor': False,
        'bt_stream': False,
        'requires_bridge': False,
        'requires_pending': False,
        'adaptive_trigger_source': 'none',
        'lightbar_source': 'none',
        'edge_buttons': bool(is_edge),
        'haptics_only_0x32': False,
        'calibration_supported': False,
        'virtual_usb': False,
        'host_actuator_channels': (),
    }


def _empty_audio():
    return {
        'speaker': False,
        'microphone': False,
        'usb_audio': False,
        'monitor': False,
        'bt_stream': False,
        'host_sample_rate': None,
        'channels': None,
    }


def _copy_value(value):
    if isinstance(value, dict):
        return {key: _copy_value(item) for key, item in value.items()}
    if isinstance(value, Mapping):
        return {key: _copy_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_value(item) for item in value]
    if isinstance(value, tuple):
        return [_copy_value(item) for item in value]
    if isinstance(value, set):
        return sorted(_copy_value(item) for item in value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return value


@dataclasses.dataclass(frozen=True)
class HapticCapability:
    """Haptic output path description."""

    path: str = HAPTIC_PATH_NONE
    host_sample_rate: int | None = None
    actuator_sample_rate: int | None = None
    bit_depth: int | None = None
    channels: int | None = None
    payload_bytes: int | None = None
    period_ms: float | None = None

    def as_dict(self):
        return {
            'path': self.path,
            'host_sample_rate': self.host_sample_rate,
            'actuator_sample_rate': self.actuator_sample_rate,
            'bit_depth': self.bit_depth,
            'channels': self.channels,
            'payload_bytes': self.payload_bytes,
            'period_ms': self.period_ms,
        }

    def to_dict(self):
        return self.as_dict()

    def __getitem__(self, key):
        return self.as_dict()[key]

    def get(self, key, default=None):
        return self.as_dict().get(key, default)


_DEFAULT_HAPTIC = HapticCapability()


@dataclasses.dataclass(frozen=True)
class DeviceCapabilities:
    """Frozen capability snapshot with a stable schema-1 key set."""

    schema: int = SCHEMA_VERSION
    model: str = MODEL_UNKNOWN
    product_id: int | None = None
    vendor_id: int | None = None
    is_edge: bool = False
    link_kind: str = LINK_UNKNOWN
    identity: DeviceIdentity = dataclasses.field(
        default_factory=DeviceIdentity)
    firmware: FirmwareSnapshot = dataclasses.field(
        default_factory=FirmwareSnapshot.unknown_snapshot)
    haptic: HapticCapability = dataclasses.field(
        default_factory=HapticCapability)
    audio: dict = dataclasses.field(default_factory=_empty_audio)
    features: dict = dataclasses.field(default_factory=_empty_features)
    degraded: tuple = ()

    def as_dict(self):
        identity = self.identity
        if hasattr(identity, 'as_dict') and callable(identity.as_dict):
            identity = identity.as_dict()
        elif isinstance(identity, Mapping):
            identity = _copy_value(dict(identity))
        else:
            identity = DeviceIdentity.unknown().as_dict()
        firmware = self.firmware
        if hasattr(firmware, 'as_dict') and callable(firmware.as_dict):
            firmware = firmware.as_dict()
        elif isinstance(firmware, Mapping):
            firmware = _copy_value(dict(firmware))
        else:
            firmware = FirmwareSnapshot.unknown_snapshot().as_dict()
        haptic = self.haptic
        if hasattr(haptic, 'as_dict') and callable(haptic.as_dict):
            haptic = haptic.as_dict()
        elif isinstance(haptic, Mapping):
            haptic = _copy_value(dict(haptic))
        else:
            haptic = _DEFAULT_HAPTIC.as_dict()
        degraded = list(self.degraded or ())
        return {
            'schema': int(self.schema),
            'model': str(self.model),
            'product_id': self.product_id,
            'vendor_id': self.vendor_id,
            'is_edge': bool(self.is_edge),
            'link_kind': str(self.link_kind),
            'identity': _copy_value(identity),
            'firmware': _copy_value(firmware),
            'haptic': _copy_value(haptic),
            'audio': _copy_value(self.audio),
            'features': _copy_value(self.features),
            'degraded': degraded,
        }

    def to_dict(self):
        return self.as_dict()

    def __getitem__(self, key):
        return self.as_dict()[key]

    def get(self, key, default=None):
        return self.as_dict().get(key, default)


def _resolve_model(model):
    if model is None:
        return MODEL_UNKNOWN, None, False
    if isinstance(model, bool):
        return MODEL_UNKNOWN, None, False
    if isinstance(model, int):
        product = model
    else:
        text = ' '.join(str(model).strip().split())
        low = text.lower()
        compact = low.replace('_', '').replace('-', '').replace(' ', '')
        if low in ('dualsense', 'ps5 dualsense',
                   'dualsense wireless controller') or compact in (
                       'dualsense', 'dualsensewirelesscontroller'):
            return MODEL_DUALSENSE, PID_DUALSENSE, False
        if low in ('dualsense edge', 'dualsenseedge', 'edge',
                   'dualsense edge wireless controller') or compact in (
                       'dualsenseedge', 'edge',
                       'dualsenseedgewirelesscontroller'):
            return MODEL_DUALSENSE_EDGE, PID_EDGE, True
        try:
            product = int(text, 0)
        except ValueError:
            try:
                product = int(text, 16)
            except ValueError:
                return MODEL_UNKNOWN, None, False
    if product == PID_DUALSENSE:
        return MODEL_DUALSENSE, PID_DUALSENSE, False
    if product == PID_EDGE:
        return MODEL_DUALSENSE_EDGE, PID_EDGE, True
    return MODEL_UNKNOWN, None, False


def _normalize_link_kind(link_kind):
    text = str(link_kind or '').strip().lower().replace('-', '_')
    if text in (LINK_USB_WIRED, 'usb', 'wired_usb', 'wired'):
        return LINK_USB_WIRED
    if text in (LINK_BT_HID, 'bt', 'bluetooth'):
        return LINK_BT_HID
    if text in (LINK_BT_BRIDGE_VIRTUAL_USB, 'bt_bridge', 'bridge',
                'virtual_usb', 'bt_bridge_usb'):
        return LINK_BT_BRIDGE_VIRTUAL_USB
    return LINK_UNKNOWN


def _transport_for_link(link_kind):
    if link_kind == LINK_USB_WIRED:
        return 'usb'
    if link_kind == LINK_BT_HID:
        return 'bt'
    if link_kind == LINK_BT_BRIDGE_VIRTUAL_USB:
        return 'bt_bridge_virtual_usb'
    return ''


def _table_entry(model, link_kind):
    """Return (haptic, audio, features, degraded) for a resolved tuple."""
    degraded = []
    resolved_model, _product, is_edge = _resolve_model(model)
    resolved_link = _normalize_link_kind(link_kind)
    if resolved_model == MODEL_UNKNOWN:
        degraded.append('unknown_model')
    if resolved_link == LINK_UNKNOWN:
        degraded.append('unknown_link_kind')

    features = _empty_features(is_edge)
    audio = _empty_audio()
    haptic = HapticCapability()

    if resolved_model == MODEL_UNKNOWN or resolved_link == LINK_UNKNOWN:
        return haptic, audio, features, tuple(degraded)

    if resolved_link == LINK_USB_WIRED:
        haptic = HapticCapability(
            path=HAPTIC_PATH_USB,
            host_sample_rate=HOST_RATE,
            actuator_sample_rate=HOST_RATE,
            bit_depth=16,
            channels=4,
            payload_bytes=None,
            period_ms=None,
        )
        features.update({
            'speaker': True,
            'microphone': True,
            'usb_audio': True,
            'monitor': True,
            'bt_stream': False,
            'requires_bridge': False,
            'requires_pending': False,
            'adaptive_trigger_source': 'usb',
            'lightbar_source': 'usb',
            'edge_buttons': is_edge,
            'haptics_only_0x32': False,
            'calibration_supported': True,
            'virtual_usb': False,
            'host_actuator_channels': (2, 3),
        })
        audio.update({
            'speaker': True,
            'microphone': True,
            'usb_audio': True,
            'monitor': True,
            'bt_stream': False,
            'host_sample_rate': HOST_RATE,
            'channels': 4,
        })
    elif resolved_link == LINK_BT_HID:
        haptic = HapticCapability(
            path=HAPTIC_PATH_BT,
            host_sample_rate=HOST_RATE,
            actuator_sample_rate=3000,
            bit_depth=8,
            channels=2,
            payload_bytes=64,
            period_ms=round(BT_PACKET_PERIOD_MS, 3),
        )
        features.update({
            'speaker': False,
            'microphone': False,
            'usb_audio': False,
            'monitor': False,
            'bt_stream': True,
            'requires_bridge': False,
            'requires_pending': True,
            'adaptive_trigger_source': 'bt',
            'lightbar_source': 'bt',
            'edge_buttons': is_edge,
            'haptics_only_0x32': True,
            'calibration_supported': False,
            'virtual_usb': False,
            'host_actuator_channels': (),
        })
        audio.update({
            'speaker': False,
            'microphone': False,
            'usb_audio': False,
            'monitor': False,
            'bt_stream': True,
            'host_sample_rate': HOST_RATE,
            'channels': 2,
        })
    elif resolved_link == LINK_BT_BRIDGE_VIRTUAL_USB:
        haptic = HapticCapability(
            path=HAPTIC_PATH_BT,
            host_sample_rate=HOST_RATE,
            actuator_sample_rate=3000,
            bit_depth=8,
            channels=2,
            payload_bytes=64,
            period_ms=round(BT_PACKET_PERIOD_MS, 3),
        )
        features.update({
            'speaker': True,
            'microphone': True,
            'usb_audio': True,
            'monitor': True,
            'bt_stream': True,
            'requires_bridge': True,
            'requires_pending': True,
            'adaptive_trigger_source': 'bridge',
            'lightbar_source': 'bridge',
            'edge_buttons': is_edge,
            'haptics_only_0x32': True,
            'calibration_supported': False,
            'virtual_usb': True,
            'host_actuator_channels': (),
        })
        audio.update({
            'speaker': True,
            'microphone': True,
            'usb_audio': True,
            'monitor': True,
            'bt_stream': True,
            'host_sample_rate': HOST_RATE,
            'channels': 4,
        })
    return haptic, audio, features, tuple(degraded)


def capability_table(model, link_kind):
    """Return a frozen :class:`DeviceCapabilities` entry for a model/link pair.

    Covers DualSense 0x0CE6 and DualSense Edge 0x0DF2 across ``usb_wired``,
    ``bt_hid``, ``bt_bridge_virtual_usb`` and ``unknown``.  Identity and
    firmware default to conservative unknown placeholders.
    """
    resolved_model, product_id, is_edge = _resolve_model(model)
    resolved_link = _normalize_link_kind(link_kind)
    haptic, audio, features, degraded = _table_entry(
        resolved_model, resolved_link)
    vendor_id = VID_SONY if resolved_model != MODEL_UNKNOWN else None
    identity = DeviceIdentity(
        device_key='',
        source='unknown',
        model=resolved_model,
        transport=_transport_for_link(resolved_link),
        link_kind=resolved_link,
    )
    return DeviceCapabilities(
        schema=SCHEMA_VERSION,
        model=resolved_model,
        product_id=product_id,
        vendor_id=vendor_id,
        is_edge=bool(is_edge),
        link_kind=resolved_link,
        identity=identity,
        firmware=FirmwareSnapshot.unknown_snapshot(),
        haptic=haptic,
        audio=dict(audio),
        features=dict(features),
        degraded=degraded,
    )


def _safe_attr(obj, name, default=None):
    if obj is None:
        return default
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _metadata_from(device, metadata):
    meta = {}
    if isinstance(device, Mapping):
        meta.update(device)
    elif device is not None:
        for key in ('model', 'link_kind', 'product', 'product_id',
                    'vendor', 'vendor_id', 'bus', 'virtual'):
            value = _safe_attr(device, key, None)
            if value is not None:
                meta[key] = value
        # HidDevice exposes is_edge as a property; keep product as the source
        # of truth so an inconsistent fake cannot mark a DualSense as Edge.
        if 'product' not in meta and 'product_id' not in meta:
            product = _safe_attr(device, 'product_id', None)
            if product is not None:
                meta['product'] = product
    if isinstance(metadata, Mapping):
        meta.update(metadata)
    return meta


def _coerce_identity(identity, *, model, link_kind, transport):
    if isinstance(identity, DeviceIdentity):
        return identity
    if isinstance(identity, BridgeIdentity):
        return DeviceIdentity(
            device_key=identity.device_key,
            source=identity.source,
            model=identity.model or model,
            transport=identity.transport or transport,
            link_kind=identity.link_kind or link_kind,
        )
    if isinstance(identity, Mapping):
        key = identity.get('device_key', identity.get('key', '')) or ''
        source = identity.get('source', 'unknown') or 'unknown'
        return DeviceIdentity(
            device_key=str(key),
            source=str(source),
            model=str(identity.get('model') or model),
            transport=str(identity.get('transport') or transport),
            link_kind=str(identity.get('link_kind') or link_kind),
        )
    return DeviceIdentity(
        device_key='',
        source='unknown',
        model=model,
        transport=transport,
        link_kind=link_kind,
    )


def _coerce_firmware(value):
    if value is None:
        return FirmwareSnapshot.unknown_snapshot()
    if isinstance(value, FirmwareSnapshot):
        return value
    if isinstance(value, Mapping):
        source = str(value.get('source') or FIRMWARE_SOURCE_UNKNOWN)
        if source not in FIRMWARE_SOURCES:
            source = FIRMWARE_SOURCE_UNKNOWN
        usable = value.get('usable_for_profile')
        if usable is None:
            usable = source in USABLE_FIRMWARE_SOURCES
        fields = {}
        for item in dataclasses.fields(FirmwareSnapshot):
            name = item.name
            if name in ('source', 'usable_for_profile'):
                continue
            if name in value:
                fields[name] = value[name]
        try:
            return FirmwareSnapshot(
                source=source,
                usable_for_profile=bool(usable),
                **fields,
            )
        except Exception:
            return FirmwareSnapshot(source=source)
    if hasattr(value, 'as_dict') and callable(value.as_dict):
        try:
            return _coerce_firmware(value.as_dict())
        except Exception:
            return FirmwareSnapshot.unknown_snapshot()
    return FirmwareSnapshot.unknown_snapshot()


def _extract_bridge_parts(bridge_snapshot):
    identity = None
    firmware = None
    if bridge_snapshot is None:
        return identity, firmware
    if isinstance(bridge_snapshot, BridgeIdentity):
        identity = bridge_snapshot
    elif isinstance(bridge_snapshot, FirmwareSnapshot):
        firmware = bridge_snapshot
    elif isinstance(bridge_snapshot, Mapping):
        identity = bridge_snapshot.get('identity')
        firmware = bridge_snapshot.get(
            'firmware', bridge_snapshot.get('firmware_snapshot'))
        if identity is None:
            if 'device_key' in bridge_snapshot:
                identity = bridge_snapshot
            elif 'firmware_fingerprint' in bridge_snapshot:
                identity = bridge_snapshot
        if firmware is not None and hasattr(firmware, 'as_dict'):
            firmware = _coerce_firmware(firmware)
    else:
        getter = _safe_attr(bridge_snapshot, 'identity', None)
        if getter is not None:
            identity = getter
        else:
            getter = _safe_attr(bridge_snapshot, 'identity_snapshot', None)
            if callable(getter):
                try:
                    identity = getter()
                except Exception:
                    identity = None
        fw = _safe_attr(bridge_snapshot, 'firmware', None)
        if fw is None:
            getter = _safe_attr(bridge_snapshot, 'firmware_snapshot', None)
            if callable(getter):
                try:
                    fw = getter()
                except Exception:
                    fw = None
        firmware = fw
    if identity is not None and not isinstance(
            identity, (DeviceIdentity, BridgeIdentity, Mapping)):
        snapshot = _safe_attr(identity, 'as_dict', None)
        if callable(snapshot):
            try:
                identity = snapshot()
            except Exception:
                identity = None
    return identity, firmware


def build_capabilities(device=None, *, model=None, link_kind=None,
                       product_id=None, vendor_id=None, bus=None,
                       virtual=None, identity=None, firmware=None,
                       bridge_snapshot=None, transport=None,
                       metadata=None, product=None, vendor=None,
                       is_edge=None):
    """Build an immutable capability snapshot from already-collected metadata.

    No device I/O is performed.  ``device`` may be a ``HidDevice``-like object
    or a mapping with ``product``/``vendor``/``bus``/``virtual``/``model``/
    ``link_kind``.  Unknown models/links produce the ``unknown`` capability
    with a non-empty ``degraded`` reason list.
    """
    meta = _metadata_from(device, metadata)
    if product_id is None:
        product_id = meta.get('product_id', meta.get('product'))
    if product_id is None:
        product_id = product
    if vendor_id is None:
        vendor_id = meta.get('vendor_id', meta.get('vendor'))
    if vendor_id is None:
        vendor_id = vendor
    if bus is None:
        bus = meta.get('bus')
    if virtual is None:
        virtual = meta.get('virtual')
    if model is None:
        model = meta.get('model')
    if link_kind is None:
        link_kind = meta.get('link_kind')

    # Resolve explicit/derived model first; product id wins when model absent.
    resolved_model, table_product, table_edge = _resolve_model(model)
    if resolved_model == MODEL_UNKNOWN and product_id is not None:
        resolved_model, table_product, table_edge = _resolve_model(product_id)
    if model is None and product_id is None:
        resolved_model = MODEL_UNKNOWN
    if product_id is None and table_product is not None:
        product_id = table_product
    if vendor_id is None and resolved_model != MODEL_UNKNOWN:
        vendor_id = VID_SONY
    if isinstance(product_id, str):
        try:
            product_id = int(product_id, 0)
        except ValueError:
            try:
                product_id = int(product_id, 16)
            except ValueError:
                product_id = None
    if isinstance(vendor_id, str):
        try:
            vendor_id = int(vendor_id, 0)
        except ValueError:
            try:
                vendor_id = int(vendor_id, 16)
            except ValueError:
                vendor_id = None
    if is_edge is None:
        is_edge = table_edge if resolved_model != MODEL_UNKNOWN else False

    if link_kind is None:
        if bool(virtual):
            link_kind = LINK_BT_BRIDGE_VIRTUAL_USB
        elif bus is not None:
            bus_text = str(bus).strip().lower()
            if bus_text == 'usb':
                link_kind = LINK_USB_WIRED
            elif bus_text in ('bt', 'bluetooth'):
                link_kind = LINK_BT_HID
            else:
                link_kind = LINK_UNKNOWN
        else:
            link_kind = LINK_UNKNOWN
    resolved_link = _normalize_link_kind(link_kind)

    base = capability_table(resolved_model, resolved_link)
    resolved_transport = transport or _transport_for_link(resolved_link)
    bridge_identity, bridge_firmware = _extract_bridge_parts(bridge_snapshot)
    if identity is None and bridge_identity is not None:
        identity = bridge_identity
    if firmware is None and bridge_firmware is not None:
        firmware = bridge_firmware
    final_identity = _coerce_identity(
        identity, model=resolved_model, link_kind=resolved_link,
        transport=resolved_transport)
    final_firmware = _coerce_firmware(firmware)

    degraded = list(base.degraded)
    # Preserve explicitly supplied metadata while keeping table product IDs for
    # recognized models without caller-provided IDs.
    final_model = resolved_model
    final_product = product_id if product_id is not None else base.product_id
    final_vendor = vendor_id if vendor_id is not None else base.vendor_id
    final_edge = bool(is_edge) if resolved_model != MODEL_UNKNOWN \
        else bool(is_edge)
    return DeviceCapabilities(
        schema=SCHEMA_VERSION,
        model=final_model,
        product_id=final_product,
        vendor_id=final_vendor,
        is_edge=final_edge,
        link_kind=resolved_link,
        identity=final_identity,
        firmware=final_firmware,
        haptic=base.haptic,
        audio=dict(base.audio),
        features=dict(base.features),
        degraded=tuple(degraded),
    )


__all__ = [
    'SCHEMA_VERSION',
    'VID_SONY',
    'PID_DUALSENSE',
    'PID_EDGE',
    'MODEL_DUALSENSE',
    'MODEL_DUALSENSE_EDGE',
    'MODEL_UNKNOWN',
    'LINK_USB_WIRED',
    'LINK_BT_HID',
    'LINK_BT_BRIDGE_VIRTUAL_USB',
    'LINK_UNKNOWN',
    'LINK_KINDS',
    'HAPTIC_PATH_USB',
    'HAPTIC_PATH_BT',
    'HAPTIC_PATH_NONE',
    'FEATURE_KEYS',
    'AUDIO_KEYS',
    'CAPABILITY_KEYS',
    'HapticCapability',
    'DeviceCapabilities',
    'capability_table',
    'build_capabilities',
]
