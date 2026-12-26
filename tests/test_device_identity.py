"""Unit tests for salted device identity and firmware snapshots (ADR-0012)."""
from __future__ import annotations

import dataclasses
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.device_identity import (  # noqa: E402
    BridgeIdentity,
    DeviceIdentity,
    FIRMWARE_SOURCE_BRIDGE_LIVE,
    FIRMWARE_SOURCE_BRIDGE_LOCAL,
    FIRMWARE_SOURCE_STATIC_CACHE,
    FIRMWARE_SOURCE_SYNTHETIC,
    FIRMWARE_SOURCE_UNKNOWN,
    FIRMWARE_SOURCE_USB_LIVE,
    FirmwareSnapshot,
    IdentityStore,
    normalize_mac,
    normalize_serial,
    normalize_uniq,
)


def _firmware_info():
    return {
        'build_date': 'Jul  4 2025',
        'build_time': '10:38:40',
        'fw_type': 3,
        'fw_series': 0x0B,
        'hw_version_raw': 0x0B00,
        'sw_version_raw': 0x011007,
        'update_version': 0x0048,
        'update_info': 0x01,
        'sbl_version': 0x100,
        'venom_version': 0x200,
        'spider_version': 0x300,
    }


def _firmware_raw(*, build_date=b'Jul  4 2025', q_type=3, hw=0x0B00):
    data = bytearray(64)
    data[0] = 0x20
    data[1:1 + len(build_date)] = build_date
    data[12:20] = b'10:38:40'
    data[20:22] = q_type.to_bytes(2, 'little')
    data[22:24] = (0x0B).to_bytes(2, 'little')
    data[24:28] = int(hw).to_bytes(4, 'little')
    data[28:32] = (0x011007).to_bytes(4, 'little')
    data[44:46] = (0x0048).to_bytes(2, 'little')
    data[46] = 0x01
    data[48:52] = (0x100).to_bytes(4, 'little')
    data[52:56] = (0x200).to_bytes(4, 'little')
    data[56:60] = (0x300).to_bytes(4, 'little')
    return bytes(data)


class IdentityStoreTests(unittest.TestCase):
    def test_salt_created_with_private_permissions_and_key_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = os.path.join(tmp, 'identity')
            store = IdentityStore(directory)
            key = store.device_key('usb_serial', 'ABC12345')
            self.assertEqual(len(key), 32)
            self.assertRegex(key, r'^[0-9a-f]{32}$')
            self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700)
            salt_path = os.path.join(directory, 'salt')
            self.assertEqual(os.path.getsize(salt_path), 32)
            self.assertEqual(stat.S_IMODE(os.stat(salt_path).st_mode), 0o600)

    def test_existing_permissions_are_repaired(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = os.path.join(tmp, 'identity')
            store = IdentityStore(directory)
            store.device_key('usb_serial', 'ABC12345')
            salt_path = os.path.join(directory, 'salt')
            os.chmod(directory, 0o755)
            os.chmod(salt_path, 0o644)
            store2 = IdentityStore(directory)
            store2.device_key('usb_serial', 'ABC12345')
            self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(salt_path).st_mode), 0o600)

    def test_key_stable_across_instances_and_source_domain_separated(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = os.path.join(tmp, 'identity')
            store = IdentityStore(directory)
            key_usb = store.device_key('usb_serial', 'ABC12345')
            key_bt = store.device_key('bt_mac', 'd4:2f:4b:5c:48:3f')
            key_bridge = store.device_key(
                'bt_bridge_virtual_usb', 'd4:2f:4b:5c:48:3f')
            self.assertEqual(len(key_usb), 32)
            self.assertEqual(len(key_bt), 32)
            self.assertEqual(len(key_bridge), 32)
            self.assertNotEqual(key_usb, key_bt)
            self.assertNotEqual(key_bt, key_bridge)
            # Same source, non-normalized representation -> same key.
            self.assertEqual(
                store.device_key('bt_mac', 'D4-2F-4B-5C-48-3F'), key_bt)
            self.assertEqual(
                IdentityStore(directory).device_key('usb_serial', 'ABC12345'),
                key_usb)

    def test_corrupt_salt_is_quarantined_not_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = os.path.join(tmp, 'identity')
            store = IdentityStore(directory)
            first = store.device_key('usb_serial', 'ABC12345')
            salt_path = os.path.join(directory, 'salt')
            os.chmod(salt_path, 0o600)
            Path(salt_path).write_bytes(b'short')
            store2 = IdentityStore(directory)
            second = store2.device_key('usb_serial', 'ABC12345')
            self.assertTrue(second)
            self.assertNotEqual(first, second)
            with open(salt_path, 'rb') as handle:
                self.assertEqual(len(handle.read()), 32)
            corrupt = salt_path + '.corrupt'
            self.assertTrue(os.path.exists(corrupt))
            with open(corrupt, 'rb') as handle:
                self.assertEqual(handle.read(), b'short')
            # A second corruption must not overwrite the existing quarantine.
            Path(salt_path).write_bytes(b'x' * 10)
            store3 = IdentityStore(directory)
            third = store3.device_key('usb_serial', 'ABC12345')
            self.assertTrue(third)
            with open(corrupt, 'rb') as handle:
                self.assertEqual(handle.read(), b'short')
            self.assertTrue(os.path.exists(corrupt + '.1'))

    def test_invalid_sources_and_values_yield_empty_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = IdentityStore(os.path.join(tmp, 'identity'))
            self.assertEqual(store.device_key('unknown', 'ABC12345'), '')
            self.assertEqual(store.device_key('bogus', 'ABC12345'), '')
            self.assertEqual(store.device_key('usb_serial', ''), '')
            self.assertEqual(store.device_key('usb_serial', 'abc'), '')
            self.assertEqual(store.device_key('bt_mac', 'not-a-mac'), '')
            self.assertEqual(
                store.device_key('bt_mac', '00:00:00:00:00:00'), '')
            self.assertEqual(
                store.device_key('usb_serial', '00:00:00:00:00:00'), '')
            self.assertEqual(
                store.device_key('usb_serial', 'bad\x01value'), '')
            self.assertEqual(
                store.device_key('bt_mac', '00:00:00:00:00:00'), '')

    def test_identity_hashes_and_values_do_not_leak_raw_identifiers(self):
        raw_serial = 'SECRET-SERIAL-987654'
        raw_mac = 'd4:2f:4b:5c:48:3f'
        with tempfile.TemporaryDirectory() as tmp:
            directory = os.path.join(tmp, 'identity')
            store = IdentityStore(directory)
            serial_key = store.device_key('usb_serial', raw_serial)
            mac_key = store.device_key('bt_mac', raw_mac)
            device = DeviceIdentity(
                device_key=serial_key, source='usb_serial',
                model='DualSense', transport='usb', link_kind='usb_wired')
            bridge = BridgeIdentity(
                device_key=mac_key, source='bt_bridge_virtual_usb',
                model='DualSense', transport='bt_bridge_virtual_usb',
                link_kind='bt_bridge_virtual_usb', virtual_busid='1-1',
                virtual_serial_present=False,
                firmware_fingerprint='ab' * 32)
            self.assertEqual(device.key, serial_key)
            self.assertEqual(bridge.key, mac_key)
            payload = json.dumps({
                'store': repr(store),
                'device': device.as_dict(),
                'bridge': bridge.as_dict(),
                'device_repr': repr(device),
                'bridge_repr': repr(bridge),
            })
            self.assertNotIn(raw_serial, payload)
            self.assertNotIn(raw_mac, payload)
            self.assertNotIn('d4:2f', payload.lower())
            for root, _dirs, files in os.walk(directory):
                for name in files:
                    self.assertNotIn(raw_serial, name)
                    self.assertNotIn(raw_mac, name)
            # Broken directory path must not raise or echo the raw value.
            blocked = os.path.join(tmp, 'not-a-dir')
            Path(blocked).write_text('x', encoding='ascii')
            broken = IdentityStore(blocked)
            error = None
            try:
                result = broken.device_key('usb_serial', raw_serial)
            except Exception as exc:  # pragma: no cover - failure aid
                error = exc
                result = None
            self.assertIsNone(error)
            self.assertEqual(result, '')


class NormalizationTests(unittest.TestCase):
    def test_serial_normalization(self):
        self.assertEqual(normalize_serial('  ABC12345\x00 '), 'ABC12345')
        self.assertEqual(normalize_serial(b'ABC12345'), 'ABC12345')
        self.assertEqual(normalize_serial('error'), '')
        self.assertEqual(normalize_serial('00:00:00:00:00:00'), '')
        self.assertEqual(normalize_serial('abc'), '')
        self.assertEqual(normalize_serial('\x01badvalue'), '')
        self.assertEqual(normalize_serial(None), '')

    def test_mac_normalization(self):
        expected = 'd4:2f:4b:5c:48:3f'
        self.assertEqual(normalize_mac('D4:2F:4B:5C:48:3F'), expected)
        self.assertEqual(normalize_mac('D4-2F-4B-5C-48-3F'), expected)
        self.assertEqual(normalize_mac('D42F4B5C483F'), expected)
        self.assertEqual(
            normalize_mac(bytes((0xd4, 0x2f, 0x4b, 0x5c, 0x48, 0x3f))),
            expected)
        self.assertEqual(normalize_mac('00:00:00:00:00:00'), '')
        self.assertEqual(normalize_mac('d4:2f:4b:5c:48'), '')
        self.assertEqual(normalize_mac('d4:2f:4b:5c:48:3g'), '')
        self.assertEqual(normalize_mac(None), '')

    def test_uniq_normalization_reuses_mac_and_serial_rules(self):
        self.assertEqual(normalize_uniq('d4:2f:4b:5c:48:3f'),
                         'd4:2f:4b:5c:48:3f')
        self.assertEqual(normalize_uniq('d4-2f-4b-5c-48-3f'),
                         'd4:2f:4b:5c:48:3f')
        self.assertEqual(normalize_uniq('D42F4B5C483F'),
                         'd4:2f:4b:5c:48:3f')
        self.assertEqual(normalize_uniq('SERIAL1234'), 'SERIAL1234')
        self.assertEqual(normalize_uniq(''), '')
        self.assertEqual(normalize_uniq('00:00:00:00:00:00'), '')


class FirmwareSnapshotTests(unittest.TestCase):
    def test_live_raw_parse_matches_explicit_info_and_fingerprint_stable(self):
        raw = _firmware_raw()
        info = _firmware_info()
        snap = FirmwareSnapshot.from_raw(raw, FIRMWARE_SOURCE_USB_LIVE)
        self.assertTrue(snap.usable_for_profile)
        self.assertEqual(snap.source, FIRMWARE_SOURCE_USB_LIVE)
        self.assertEqual(snap.build_date, 'Jul  4 2025')
        self.assertEqual(snap.build_time, '10:38:40')
        self.assertEqual(snap.fw_type, info['fw_type'])
        self.assertEqual(snap.fw_series, info['fw_series'])
        self.assertEqual(snap.hw_version_raw, info['hw_version_raw'])
        self.assertEqual(snap.sw_version_raw, info['sw_version_raw'])
        self.assertEqual(snap.update_version, info['update_version'])
        self.assertRegex(snap.fingerprint, r'^[0-9a-f]{64}$')
        parsed = FirmwareSnapshot.from_parse_info(info, FIRMWARE_SOURCE_USB_LIVE)
        self.assertEqual(parsed.fingerprint, snap.fingerprint)
        self.assertEqual(parsed.as_dict(), snap.as_dict())
        # Same raw -> same fingerprint; a changed field changes it.
        self.assertEqual(
            FirmwareSnapshot.from_raw(raw, FIRMWARE_SOURCE_BRIDGE_LIVE).fingerprint,
            snap.fingerprint)
        changed = bytearray(raw)
        changed[46] ^= 0xFF
        self.assertNotEqual(
            FirmwareSnapshot.from_raw(bytes(changed),
                                      FIRMWARE_SOURCE_USB_LIVE).fingerprint,
            snap.fingerprint)

    def test_static_synthetic_and_unknown_sources_are_not_usable(self):
        raw = _firmware_raw()
        static = FirmwareSnapshot.from_raw(raw, FIRMWARE_SOURCE_STATIC_CACHE)
        self.assertEqual(static.source, FIRMWARE_SOURCE_STATIC_CACHE)
        self.assertFalse(static.usable_for_profile)
        self.assertEqual(static.fingerprint, '')
        self.assertEqual(static.build_date, '')
        synthetic = FirmwareSnapshot.from_raw(raw, FIRMWARE_SOURCE_SYNTHETIC)
        self.assertEqual(synthetic.source, FIRMWARE_SOURCE_SYNTHETIC)
        self.assertFalse(synthetic.usable_for_profile)
        self.assertEqual(synthetic.fingerprint, '')
        info = _firmware_info()
        static_info = FirmwareSnapshot.from_parse_info(
            info, FIRMWARE_SOURCE_STATIC_CACHE)
        self.assertFalse(static_info.usable_for_profile)
        self.assertEqual(static_info.fingerprint, '')
        unknown = FirmwareSnapshot.unknown_snapshot()
        self.assertEqual(unknown.source, FIRMWARE_SOURCE_UNKNOWN)
        self.assertFalse(unknown.usable_for_profile)
        self.assertEqual(unknown.fingerprint, '')
        # Bridge local cache of a live read remains usable with same hash.
        local = FirmwareSnapshot.from_raw(
            raw, FIRMWARE_SOURCE_BRIDGE_LOCAL)
        self.assertTrue(local.usable_for_profile)
        self.assertEqual(local.fingerprint, FirmwareSnapshot.from_raw(
            raw, FIRMWARE_SOURCE_BRIDGE_LIVE).fingerprint)
        # Explicit usable=False is respected for live sources.
        not_usable = FirmwareSnapshot.from_parse_info(
            info, FIRMWARE_SOURCE_USB_LIVE, usable=False)
        self.assertFalse(not_usable.usable_for_profile)

    def test_invalid_raw_and_bad_inputs_degrade_without_raising(self):
        for raw in (b'', b'\x20' * 63, b'\x21' + bytes(63),
                    b'\x20' + bytes(10), None, 12345):
            with self.subTest(raw_type=type(raw).__name__):
                snap = FirmwareSnapshot.from_raw(raw, FIRMWARE_SOURCE_USB_LIVE)
                self.assertEqual(snap.source, FIRMWARE_SOURCE_UNKNOWN)
                self.assertFalse(snap.usable_for_profile)
                self.assertEqual(snap.fingerprint, '')
        info = _firmware_info()
        self.assertFalse(FirmwareSnapshot.from_parse_info(
            None, FIRMWARE_SOURCE_USB_LIVE).usable_for_profile)
        unknown_source = FirmwareSnapshot.from_parse_info(
            info, 'bogus')
        self.assertEqual(unknown_source.source, FIRMWARE_SOURCE_UNKNOWN)
        # Edge board is CFI-ZCP1 when is_edge is supplied.
        edge = FirmwareSnapshot.from_raw(
            _firmware_raw(), FIRMWARE_SOURCE_USB_LIVE, is_edge=True)
        self.assertEqual(edge.board, 'CFI-ZCP1')
        self.assertEqual(edge.as_dict()['board'], 'CFI-ZCP1')

    def test_as_dict_is_stable_and_immutable(self):
        snap = FirmwareSnapshot.from_raw(
            _firmware_raw(), FIRMWARE_SOURCE_USB_LIVE)
        first = snap.as_dict()
        second = snap.as_dict()
        self.assertEqual(first, second)
        self.assertEqual(list(first.keys()), list(second.keys()))
        first['fingerprint'] = 'tampered'
        self.assertNotEqual(snap.as_dict()['fingerprint'], 'tampered')
        with self.assertRaises(dataclasses.FrozenInstanceError):
            snap.source = 'bridge_live_0x20'
        self.assertTrue(json.dumps(second))


class IdentityDataclassTests(unittest.TestCase):
    def test_bridge_identity_fields_repr_and_dict_no_raw(self):
        raw_mac = 'd4:2f:4b:5c:48:3f'
        identity = BridgeIdentity(
            device_key='a' * 32,
            source='bt_bridge_virtual_usb',
            model='DualSense Edge',
            transport='bt_bridge_virtual_usb',
            link_kind='bt_bridge_virtual_usb',
            virtual_busid='1-2',
            virtual_serial_present=False,
            firmware_fingerprint='b' * 64,
        )
        expected_keys = {
            'device_key', 'source', 'model', 'transport', 'link_kind',
            'virtual_busid', 'virtual_serial_present',
            'firmware_fingerprint',
        }
        self.assertEqual(set(identity.as_dict()), expected_keys)
        self.assertEqual(identity.as_dict()['device_key'], 'a' * 32)
        self.assertTrue(identity.virtual_serial_present is False)
        text = repr(identity) + json.dumps(identity.as_dict())
        self.assertNotIn(raw_mac, text)
        self.assertNotIn('d4:2f', text.lower())
        self.assertNotIn('serial', repr(identity).lower().replace(
            'virtual_serial_present', ''))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            identity.device_key = 'c' * 32
        unknown = BridgeIdentity.unknown()
        self.assertEqual(unknown.device_key, '')
        self.assertEqual(unknown.source, 'unknown')

    def test_device_identity_fields_and_unknown(self):
        identity = DeviceIdentity(
            device_key='1' * 32, source='usb_serial', model='DualSense',
            transport='usb', link_kind='usb_wired')
        self.assertEqual(identity.as_dict(), {
            'device_key': '1' * 32,
            'source': 'usb_serial',
            'model': 'DualSense',
            'transport': 'usb',
            'link_kind': 'usb_wired',
        })
        self.assertEqual(identity.key, identity.device_key)
        unknown = DeviceIdentity.unknown(model='DualSense')
        self.assertEqual(unknown.device_key, '')
        self.assertEqual(unknown.source, 'unknown')
        self.assertEqual(unknown.model, 'DualSense')


if __name__ == '__main__':
    unittest.main()
