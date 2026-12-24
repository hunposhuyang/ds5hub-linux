"""Unit tests for the standard-library device capability model (ADR-0012)."""
from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.capabilities import (  # noqa: E402
    AUDIO_KEYS,
    CAPABILITY_KEYS,
    FEATURE_KEYS,
    HAPTIC_PATH_BT,
    HAPTIC_PATH_NONE,
    HAPTIC_PATH_USB,
    LINK_BT_BRIDGE_VIRTUAL_USB,
    LINK_BT_HID,
    LINK_KINDS,
    LINK_UNKNOWN,
    LINK_USB_WIRED,
    MODEL_DUALSENSE,
    MODEL_DUALSENSE_EDGE,
    MODEL_UNKNOWN,
    DeviceCapabilities,
    HapticCapability,
    build_capabilities,
    capability_table,
)
from ds5.device_identity import (  # noqa: E402
    BridgeIdentity,
    DeviceIdentity,
    FIRMWARE_SOURCE_BRIDGE_LIVE,
    FIRMWARE_SOURCE_USB_LIVE,
    FirmwareSnapshot,
)


def _raw_firmware():
    data = bytearray(64)
    data[0] = 0x20
    data[1:12] = b'Jul  4 2025'
    data[12:20] = b'10:38:40'
    data[20:22] = (3).to_bytes(2, 'little')
    data[22:24] = (0x0B).to_bytes(2, 'little')
    data[24:28] = (0x0B00).to_bytes(4, 'little')
    data[28:32] = (0x011007).to_bytes(4, 'little')
    data[44:46] = (0x48).to_bytes(2, 'little')
    data[46] = 1
    return bytes(data)


class CapabilityIsolationTests(unittest.TestCase):
    def test_imports_no_engine_bridge_audio_or_ui(self):
        code = (
            'import sys\n'
            'import ds5.device_identity\n'
            'import ds5.capabilities\n'
            'bad = [name for name in (\n'
            "    'ds5.engine', 'ds5.bridge', 'ds5.audio', 'ds5.audio_backend',\n"
            "    'ds5ui', 'ui', 'gi')\n"
            '    if name in sys.modules]\n'
            'print(",".join(bad))\n'
        )
        env = dict(os.environ)
        env['PYTHONPATH'] = str(_ROOT) + os.pathsep + env.get(
            'PYTHONPATH', '')
        out = subprocess.check_output(
            [sys.executable, '-c', code], env=env, text=True)
        self.assertEqual(out.strip(), '')


class CapabilityTableTests(unittest.TestCase):
    def test_covers_two_models_and_four_links(self):
        models = (
            (MODEL_DUALSENSE, 0x0CE6, False),
            (MODEL_DUALSENSE_EDGE, 0x0DF2, True),
        )
        for model, product, is_edge in models:
            for link_kind in LINK_KINDS:
                with self.subTest(model=model, link=link_kind):
                    caps = capability_table(model, link_kind)
                    self.assertIsInstance(caps, DeviceCapabilities)
                    self.assertEqual(caps.schema, 1)
                    self.assertEqual(caps.model, model)
                    self.assertEqual(caps.product_id, product)
                    self.assertEqual(caps.vendor_id, 0x054C)
                    self.assertEqual(caps.is_edge, is_edge)
                    self.assertEqual(caps.link_kind, link_kind)
                    self.assertEqual(set(caps.as_dict()), set(CAPABILITY_KEYS))
                    self.assertEqual(set(caps.features), set(FEATURE_KEYS))
                    self.assertEqual(set(caps.audio), set(AUDIO_KEYS))
                    self.assertEqual(caps.features['edge_buttons'], is_edge)
                    if link_kind == LINK_USB_WIRED:
                        self.assertEqual(caps.haptic.path, HAPTIC_PATH_USB)
                        self.assertEqual(caps.haptic.host_sample_rate, 48000)
                        self.assertEqual(caps.haptic.actuator_sample_rate, 48000)
                        self.assertEqual(caps.haptic.bit_depth, 16)
                        self.assertEqual(caps.haptic.channels, 4)
                        self.assertEqual(
                            caps.features['host_actuator_channels'], (2, 3))
                        self.assertTrue(caps.features['calibration_supported'])
                        self.assertFalse(caps.features['virtual_usb'])
                        self.assertFalse(caps.degraded)
                    elif link_kind == LINK_BT_HID:
                        self.assertEqual(caps.haptic.path, HAPTIC_PATH_BT)
                        self.assertEqual(caps.haptic.host_sample_rate, 48000)
                        self.assertEqual(caps.haptic.actuator_sample_rate, 3000)
                        self.assertEqual(caps.haptic.bit_depth, 8)
                        self.assertEqual(caps.haptic.channels, 2)
                        self.assertEqual(caps.haptic.payload_bytes, 64)
                        self.assertAlmostEqual(caps.haptic.period_ms, 10.667)
                        self.assertTrue(caps.features['bt_stream'])
                        self.assertTrue(caps.features['requires_pending'])
                        self.assertFalse(caps.features['requires_bridge'])
                        self.assertFalse(caps.features['virtual_usb'])
                        self.assertFalse(caps.features['calibration_supported'])
                        self.assertFalse(caps.degraded)
                    elif link_kind == LINK_BT_BRIDGE_VIRTUAL_USB:
                        self.assertEqual(caps.haptic.path, HAPTIC_PATH_BT)
                        self.assertEqual(caps.haptic.actuator_sample_rate, 3000)
                        self.assertEqual(caps.haptic.bit_depth, 8)
                        self.assertEqual(caps.haptic.payload_bytes, 64)
                        self.assertAlmostEqual(caps.haptic.period_ms, 10.667)
                        self.assertTrue(caps.features['bt_stream'])
                        self.assertTrue(caps.features['requires_pending'])
                        self.assertTrue(caps.features['requires_bridge'])
                        self.assertTrue(caps.features['virtual_usb'])
                        self.assertTrue(caps.features['usb_audio'])
                        self.assertFalse(caps.degraded)
                    else:
                        self.assertEqual(caps.haptic.path, HAPTIC_PATH_NONE)
                        self.assertIsNone(caps.haptic.host_sample_rate)
                        self.assertIsNone(caps.haptic.actuator_sample_rate)
                        self.assertIsNone(caps.haptic.bit_depth)
                        self.assertIsNone(caps.haptic.channels)
                        self.assertIsNone(caps.haptic.payload_bytes)
                        self.assertIsNone(caps.haptic.period_ms)
                        self.assertTrue(caps.degraded)
                        for key, value in caps.audio.items():
                            if isinstance(value, bool):
                                self.assertFalse(value)
                        for key in ('speaker', 'microphone', 'usb_audio',
                                    'monitor', 'bt_stream',
                                    'requires_bridge', 'requires_pending',
                                    'haptics_only_0x32',
                                    'calibration_supported', 'virtual_usb'):
                            self.assertFalse(caps.features[key])

    def test_unknown_model_and_link_degrade_explicitly(self):
        caps = capability_table('Unknown', LINK_USB_WIRED)
        self.assertEqual(caps.model, MODEL_UNKNOWN)
        self.assertIsNone(caps.product_id)
        self.assertIsNone(caps.vendor_id)
        self.assertFalse(caps.is_edge)
        self.assertEqual(caps.haptic.path, HAPTIC_PATH_NONE)
        self.assertIn('unknown_model', caps.degraded)
        self.assertTrue(caps.degraded)
        caps2 = capability_table(MODEL_DUALSENSE, 'weird-link')
        self.assertEqual(caps2.link_kind, LINK_UNKNOWN)
        self.assertEqual(caps2.haptic.path, HAPTIC_PATH_NONE)
        self.assertIn('unknown_link_kind', caps2.degraded)
        self.assertTrue(caps2.degraded)
        caps3 = capability_table('DualSense Edge', LINK_BT_HID)
        self.assertTrue(caps3.is_edge)

    def test_unknown_has_stable_empty_dicts(self):
        caps = capability_table(MODEL_UNKNOWN, LINK_UNKNOWN)
        data = caps.as_dict()
        self.assertEqual(set(data), set(CAPABILITY_KEYS))
        self.assertEqual(data['schema'], 1)
        self.assertEqual(data['identity']['device_key'], '')
        self.assertEqual(data['firmware']['source'], 'unknown')
        self.assertFalse(data['firmware']['usable_for_profile'])
        self.assertTrue(data['degraded'])

    def test_as_dict_stable_frozen_and_copies_mutable_sections(self):
        caps = capability_table(MODEL_DUALSENSE, LINK_USB_WIRED)
        first = caps.as_dict()
        second = caps.as_dict()
        self.assertEqual(first, second)
        self.assertEqual(list(first.keys()), list(second.keys()))
        self.assertEqual(list(first.keys()), list(CAPABILITY_KEYS))
        first['features']['speaker'] = False
        first['audio']['channels'] = 999
        first['degraded'].append('mutated')
        first['identity']['device_key'] = 'tampered'
        fresh = caps.as_dict()
        self.assertTrue(fresh['features']['speaker'])
        self.assertEqual(fresh['audio']['channels'], 4)
        self.assertEqual(fresh['degraded'], [])
        self.assertEqual(fresh['identity']['device_key'], '')
        with self.assertRaises(dataclasses.FrozenInstanceError):
            caps.model = 'DualSense Edge'
        with self.assertRaises(dataclasses.FrozenInstanceError):
            caps.haptic.path = HAPTIC_PATH_BT
        self.assertTrue(json.dumps(fresh))


class BuildCapabilitiesTests(unittest.TestCase):
    def test_builds_from_hid_like_metadata_and_propagates_identity_firmware(self):
        raw = _raw_firmware()
        firmware = FirmwareSnapshot.from_raw(raw, FIRMWARE_SOURCE_USB_LIVE)
        identity = DeviceIdentity(
            device_key='a' * 32, source='usb_serial', model=MODEL_DUALSENSE,
            transport='usb', link_kind=LINK_USB_WIRED)
        device = {
            'product': 0x0CE6,
            'vendor': 0x054C,
            'bus': 'usb',
            'virtual': False,
        }
        caps = build_capabilities(
            device, identity=identity, firmware=firmware)
        self.assertEqual(caps.model, MODEL_DUALSENSE)
        self.assertEqual(caps.product_id, 0x0CE6)
        self.assertEqual(caps.vendor_id, 0x054C)
        self.assertEqual(caps.link_kind, LINK_USB_WIRED)
        self.assertIs(caps.identity, identity)
        self.assertIs(caps.firmware, firmware)
        data = caps.as_dict()
        self.assertEqual(data['identity']['device_key'], 'a' * 32)
        self.assertTrue(data['firmware']['usable_for_profile'])
        self.assertEqual(data['firmware']['fingerprint'], firmware.fingerprint)
        self.assertTrue(data['features']['calibration_supported'])
        self.assertFalse(caps.degraded)
        # Raw identifiers never enter the projection.
        text = json.dumps(data)
        self.assertNotIn('SECRET', text)
        self.assertNotIn('uniq', text.lower())

    def test_builds_from_object_metadata_and_bridge_snapshot(self):
        class FakeDev:
            product = 0x0DF2
            vendor = 0x054C
            bus = 'usb'
            virtual = True
            uniq = 'RAW-MAC-SHOULD-NOT-LEAK'
            serial = 'RAW-SERIAL-SHOULD-NOT-LEAK'

        fw = FirmwareSnapshot(
            source=FIRMWARE_SOURCE_BRIDGE_LIVE,
            fingerprint='f' * 64,
            usable_for_profile=True,
            build_date='Jul  4 2025',
        )
        bridge_identity = BridgeIdentity(
            device_key='b' * 32,
            source='bt_bridge_virtual_usb',
            model=MODEL_DUALSENSE_EDGE,
            transport='bt_bridge_virtual_usb',
            link_kind=LINK_BT_BRIDGE_VIRTUAL_USB,
            virtual_busid='1-1',
            virtual_serial_present=False,
            firmware_fingerprint='f' * 64,
        )
        caps = build_capabilities(
            FakeDev(), bridge_snapshot={
                'identity': bridge_identity,
                'firmware': fw,
            })
        self.assertEqual(caps.model, MODEL_DUALSENSE_EDGE)
        self.assertTrue(caps.is_edge)
        self.assertEqual(caps.link_kind, LINK_BT_BRIDGE_VIRTUAL_USB)
        self.assertEqual(caps.identity.device_key, 'b' * 32)
        self.assertEqual(caps.identity.source, 'bt_bridge_virtual_usb')
        self.assertEqual(caps.firmware.source, FIRMWARE_SOURCE_BRIDGE_LIVE)
        self.assertTrue(caps.firmware.usable_for_profile)
        self.assertEqual(caps.as_dict()['firmware']['fingerprint'], 'f' * 64)
        text = json.dumps(caps.as_dict()) + repr(caps)
        self.assertNotIn('RAW-MAC-SHOULD-NOT-LEAK', text)
        self.assertNotIn('RAW-SERIAL-SHOULD-NOT-LEAK', text)

    def test_builds_from_bridge_snapshot_object_methods(self):
        class FakeBridgeSnapshot:
            def identity_snapshot(self):
                return BridgeIdentity(
                    device_key='c' * 32, source='bt_bridge_virtual_usb',
                    model=MODEL_DUALSENSE, transport='bt_bridge_virtual_usb',
                    link_kind=LINK_BT_BRIDGE_VIRTUAL_USB, virtual_busid='1-1',
                    firmware_fingerprint='d' * 64)

            def firmware_snapshot(self):
                return FirmwareSnapshot(
                    source=FIRMWARE_SOURCE_BRIDGE_LIVE,
                    fingerprint='d' * 64, usable_for_profile=True)

        caps = build_capabilities(
            {'model': MODEL_DUALSENSE,
             'link_kind': LINK_BT_BRIDGE_VIRTUAL_USB},
            bridge_snapshot=FakeBridgeSnapshot())
        self.assertEqual(caps.identity.device_key, 'c' * 32)
        self.assertTrue(caps.firmware.usable_for_profile)
        self.assertEqual(caps.firmware.fingerprint, 'd' * 64)

    def test_unknown_metadata_and_mapping_identity_degrade(self):
        caps = build_capabilities({
            'product': 0x1234, 'vendor': 0x054C,
            'bus': 'usb', 'virtual': False,
        }, identity={'device_key': 'e' * 32, 'source': 'usb_serial'})
        self.assertEqual(caps.model, MODEL_UNKNOWN)
        self.assertEqual(caps.product_id, 0x1234)
        self.assertFalse(caps.is_edge)
        self.assertEqual(caps.haptic.path, HAPTIC_PATH_NONE)
        self.assertIn('unknown_model', caps.degraded)
        self.assertEqual(caps.identity.device_key, 'e' * 32)
        self.assertFalse(caps.firmware.usable_for_profile)

        empty = build_capabilities()
        self.assertEqual(empty.model, MODEL_UNKNOWN)
        self.assertEqual(empty.link_kind, LINK_UNKNOWN)
        self.assertEqual(empty.haptic.path, HAPTIC_PATH_NONE)
        self.assertTrue(empty.degraded)
        self.assertEqual(set(empty.as_dict()), set(CAPABILITY_KEYS))
        self.assertFalse(empty.features['edge_buttons'])

        # Mapping firmware passes usable_for_profile through unchanged.
        mapping_fw = {'source': FIRMWARE_SOURCE_BRIDGE_LIVE,
                      'fingerprint': '9' * 64,
                      'usable_for_profile': False}
        caps2 = build_capabilities(
            {'model': MODEL_DUALSENSE, 'link_kind': LINK_BT_HID},
            firmware=mapping_fw)
        self.assertFalse(caps2.firmware.usable_for_profile)
        self.assertEqual(caps2.firmware.fingerprint, '9' * 64)

    def test_haptic_capability_roundtrip(self):
        haptic = HapticCapability(
            path=HAPTIC_PATH_BT, host_sample_rate=48000,
            actuator_sample_rate=3000, bit_depth=8, channels=2,
            payload_bytes=64, period_ms=10.667)
        data = haptic.as_dict()
        self.assertEqual(data, {
            'path': HAPTIC_PATH_BT,
            'host_sample_rate': 48000,
            'actuator_sample_rate': 3000,
            'bit_depth': 8,
            'channels': 2,
            'payload_bytes': 64,
            'period_ms': 10.667,
        })
        with self.assertRaises(dataclasses.FrozenInstanceError):
            haptic.channels = 4


if __name__ == '__main__':
    unittest.main()
