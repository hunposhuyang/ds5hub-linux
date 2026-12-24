"""Unit tests for bridge firmware source tracking and bridge identity."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.bridge import Bridge, BridgeBackend  # noqa: E402
from ds5.device_identity import (  # noqa: E402
    BridgeIdentity,
    FIRMWARE_SOURCE_BRIDGE_LIVE,
    FIRMWARE_SOURCE_BRIDGE_LOCAL,
    FIRMWARE_SOURCE_STATIC_CACHE,
    FIRMWARE_SOURCE_SYNTHETIC,
    FIRMWARE_SOURCE_UNKNOWN,
    FirmwareSnapshot,
    IdentityStore,
)


def _firmware_raw(seed=0):
    data = bytearray(64)
    data[0] = 0x20
    data[1:12] = b'Jul  4 2025'
    data[12:20] = b'10:38:40'
    data[20:22] = (3 + seed).to_bytes(2, 'little')
    data[22:24] = (0x0B).to_bytes(2, 'little')
    data[24:28] = (0x0B00).to_bytes(4, 'little')
    data[28:32] = (0x011007 + seed).to_bytes(4, 'little')
    data[44:46] = (0x48).to_bytes(2, 'little')
    data[46] = 1 + seed
    return bytes(data)


class FakeBt:
    def __init__(self, features=None, uniq='d4:2f:4b:5c:48:3f',
                 product=0x0CE6, name='DualSense Wireless Controller'):
        self.features = {} if features is None else dict(features)
        self.uniq = uniq
        self.product = product
        self.vendor = 0x054C
        self.bus = 'bt'
        self.name = name
        self.feature_calls = []

    def get_feature(self, report_id, size=64):
        self.feature_calls.append((report_id, size))
        raw = self.features.get(report_id)
        if raw is None:
            raise OSError('no such feature')
        return raw[:size]


class BridgeFirmwareSnapshotTests(unittest.TestCase):
    def test_live_0x20_creates_usable_snapshot_once(self):
        raw = _firmware_raw()
        bt = FakeBt(features={0x20: raw})
        backend = BridgeBackend(bt)
        self.addCleanup(backend.close)
        before = backend.firmware_snapshot()
        self.assertEqual(before.source, FIRMWARE_SOURCE_UNKNOWN)
        self.assertFalse(before.usable_for_profile)
        rep = backend.get_feature_report(0x20, 64)
        self.assertEqual(rep, raw)
        snap = backend.firmware_snapshot()
        self.assertEqual(snap.source, FIRMWARE_SOURCE_BRIDGE_LIVE)
        self.assertTrue(snap.usable_for_profile)
        self.assertRegex(snap.fingerprint, r'^[0-9a-f]{64}$')
        self.assertEqual(snap.firmware_date, 'Jul  4 2025 10:38:40')
        self.assertEqual(snap.as_dict()['fingerprint'], snap.fingerprint)
        self.assertIn(0x20, backend._local_features)
        self.assertEqual(bt.feature_calls, [(0x20, 64)])
        # Read-only accessor performs no additional HID I/O.
        backend.firmware_snapshot()
        self.assertEqual(bt.feature_calls, [(0x20, 64)])
        self.assertIs(backend.firmware_snapshot(), snap)

    def test_local_cache_hit_becomes_bridge_local_with_same_fingerprint(self):
        raw = _firmware_raw()
        bt = FakeBt(features={0x20: raw})
        backend = BridgeBackend(bt)
        self.addCleanup(backend.close)
        backend.get_feature_report(0x20, 64)
        live = backend.firmware_snapshot()
        bt.features = {}
        rep = backend.get_feature_report(0x20, 64)
        self.assertEqual(rep, raw)
        local = backend.firmware_snapshot()
        self.assertEqual(local.source, FIRMWARE_SOURCE_BRIDGE_LOCAL)
        self.assertTrue(local.usable_for_profile)
        self.assertEqual(local.fingerprint, live.fingerprint)
        self.assertEqual(local.build_date, live.build_date)
        # Repeated local hits keep bridge_local.
        backend.get_feature_report(0x20, 64)
        self.assertEqual(backend.firmware_snapshot().source,
                         FIRMWARE_SOURCE_BRIDGE_LOCAL)
        self.assertEqual(backend.firmware_snapshot().fingerprint,
                         live.fingerprint)

    def test_static_feature_cache_hit_is_unusable_and_unparsed(self):
        raw = _firmware_raw()
        bt = FakeBt(features={})
        backend = BridgeBackend(bt)
        self.addCleanup(backend.close)
        backend.feature_cache = {'20': raw.hex()}
        rep = backend.get_feature_report(0x20, 64)
        self.assertEqual(rep, raw)
        snap = backend.firmware_snapshot()
        self.assertEqual(snap.source, FIRMWARE_SOURCE_STATIC_CACHE)
        self.assertFalse(snap.usable_for_profile)
        self.assertEqual(snap.fingerprint, '')
        self.assertEqual(snap.build_date, '')
        self.assertIsNone(snap.fw_type)
        # Static fallback bytes remain usable for feature proxying.
        self.assertEqual(backend.get_feature_report(0x20, 10), raw[:10])
        self.assertEqual(backend.firmware_snapshot().source,
                         FIRMWARE_SOURCE_STATIC_CACHE)

    def test_synthetic_zero_feature_is_unusable(self):
        bt = FakeBt(features={})
        backend = BridgeBackend(bt)
        self.addCleanup(backend.close)
        backend.feature_cache = {}
        rep = backend.get_feature_report(0x20, 64)
        self.assertEqual(len(rep), 64)
        self.assertEqual(rep[0], 0x20)
        self.assertEqual(rep[1:], bytes(63))
        snap = backend.firmware_snapshot()
        self.assertEqual(snap.source, FIRMWARE_SOURCE_SYNTHETIC)
        self.assertFalse(snap.usable_for_profile)
        self.assertEqual(snap.fingerprint, '')
        # Direct helper also records synthetic when invoked standalone.
        backend2 = BridgeBackend(FakeBt(features={}))
        self.addCleanup(backend2.close)
        backend2.feature_cache = {}
        direct = backend2._synthetic_feature(0x20, 64)
        self.assertEqual(direct[0], 0x20)
        self.assertEqual(backend2.firmware_snapshot().source,
                         FIRMWARE_SOURCE_SYNTHETIC)

    def test_live_short_and_bad_leading_bytes_degrade_to_unknown(self):
        cases = (
            _firmware_raw()[:40],
            b'\x21' + bytes(63),
            b'\x20' + bytes(10),
        )
        for raw in cases:
            with self.subTest(length=len(raw), lead=raw[:1]):
                bt = FakeBt(features={0x20: raw})
                backend = BridgeBackend(bt)
                self.addCleanup(backend.close)
                backend.feature_cache = {}
                try:
                    backend.get_feature_report(0x20, 64)
                except Exception as exc:  # pragma: no cover - failure aid
                    self.fail(f'get_feature_report raised {exc!r}')
                snap = backend.firmware_snapshot()
                self.assertEqual(snap.source, FIRMWARE_SOURCE_UNKNOWN)
                self.assertFalse(snap.usable_for_profile)
                self.assertEqual(snap.fingerprint, '')

    def test_usable_live_snapshot_is_not_overwritten_by_static_cache(self):
        live_raw = _firmware_raw(seed=0)
        static_raw = _firmware_raw(seed=1)
        bt = FakeBt(features={0x20: live_raw})
        backend = BridgeBackend(bt)
        self.addCleanup(backend.close)
        backend.get_feature_report(0x20, 64)
        live = backend.firmware_snapshot()
        self.assertTrue(live.usable_for_profile)
        bt.features = {}
        backend.feature_cache = {'20': static_raw.hex()}
        # Drop local cache so the static feature_cache path is reached.
        with backend._feature_lock:
            backend._local_features.clear()
        rep = backend.get_feature_report(0x20, 64)
        self.assertEqual(rep, static_raw)
        snap = backend.firmware_snapshot()
        self.assertEqual(snap.source, FIRMWARE_SOURCE_BRIDGE_LIVE)
        self.assertEqual(snap.fingerprint, live.fingerprint)
        self.assertTrue(snap.usable_for_profile)

    def test_close_and_finish_close_clear_snapshot_and_local_cache(self):
        raw = _firmware_raw()
        bt = FakeBt(features={0x20: raw})
        backend = BridgeBackend(bt)
        backend.get_feature_report(0x20, 64)
        self.assertTrue(backend.firmware_snapshot().usable_for_profile)
        self.assertIn(0x20, backend._local_features)
        backend.close()
        self.assertEqual(backend.firmware_snapshot().source,
                         FIRMWARE_SOURCE_UNKNOWN)
        self.assertEqual(backend._local_features, {})

        bt2 = FakeBt(features={0x20: raw})
        backend2 = BridgeBackend(bt2)
        backend2.get_feature_report(0x20, 64)
        self.assertIn(0x20, backend2._local_features)
        backend2._finish_close()
        self.assertEqual(backend2.firmware_snapshot().source,
                         FIRMWARE_SOURCE_UNKNOWN)
        self.assertEqual(backend2._local_features, {})

        # A rebuilt backend starts from an unknown snapshot.
        bt3 = FakeBt(features={})
        backend3 = BridgeBackend(bt3)
        self.addCleanup(backend3.close)
        self.assertEqual(backend3.firmware_snapshot().source,
                         FIRMWARE_SOURCE_UNKNOWN)


class BridgeIdentityTests(unittest.TestCase):
    def test_identity_snapshot_is_hashed_and_fingerprint_tracks_firmware(self):
        raw_mac = 'd4:2f:4b:5c:48:3f'
        with tempfile.TemporaryDirectory() as tmp:
            store = IdentityStore(os.path.join(tmp, 'identity'))
            bt = FakeBt(features={0x20: _firmware_raw()}, uniq=raw_mac)
            backend = BridgeBackend(
                bt, identity_store=store, busid='1-2')
            self.addCleanup(backend.close)
            identity = backend.identity_snapshot()
            self.assertIsInstance(identity, BridgeIdentity)
            self.assertEqual(identity.source, 'bt_bridge_virtual_usb')
            self.assertRegex(identity.device_key, r'^[0-9a-f]{32}$')
            self.assertEqual(identity.model, 'DualSense')
            self.assertEqual(identity.transport, 'bt_bridge_virtual_usb')
            self.assertEqual(identity.link_kind, 'bt_bridge_virtual_usb')
            self.assertEqual(identity.virtual_busid, '1-2')
            self.assertFalse(identity.virtual_serial_present)
            self.assertEqual(identity.firmware_fingerprint, '')
            text = repr(identity) + json.dumps(identity.as_dict())
            self.assertNotIn(raw_mac, text)
            self.assertNotIn('d4:2f', text.lower())
            self.assertNotIn('d4-2f', text.lower())
            for root, _dirs, files in os.walk(os.path.join(tmp, 'identity')):
                for name in files:
                    self.assertNotIn(raw_mac, name)
                    self.assertNotIn('d4', name.lower())
            # After a live 0x20 read the identity fingerprint follows it.
            backend.get_feature_report(0x20, 64)
            live = backend.firmware_snapshot()
            identity2 = backend.identity_snapshot()
            self.assertEqual(identity2.firmware_fingerprint, live.fingerprint)
            self.assertEqual(identity2.device_key, identity.device_key)
            # BT MAC variants normalize to the same hashed key.
            bt.uniq = 'D4-2F-4B-5C-48-3F'
            backend2 = BridgeBackend(
                bt, identity_store=store, busid='1-2')
            self.addCleanup(backend2.close)
            self.assertEqual(
                backend2.identity_snapshot().device_key,
                identity.device_key)

    def test_edge_model_and_invalid_uniq_degrade(self):
        raw = _firmware_raw()
        with tempfile.TemporaryDirectory() as tmp:
            store = IdentityStore(os.path.join(tmp, 'identity'))
            edge = FakeBt(features={0x20: raw}, product=0x0DF2,
                          name='DualSense Edge Wireless Controller')
            backend = BridgeBackend(edge, identity_store=store)
            self.addCleanup(backend.close)
            self.assertEqual(backend.identity_snapshot().model,
                             'DualSense Edge')
            bad = FakeBt(features={}, uniq='not-a-mac-or-serial')
            backend_bad = BridgeBackend(bad, identity_store=store)
            self.addCleanup(backend_bad.close)
            identity = backend_bad.identity_snapshot()
            self.assertEqual(identity.device_key, '')
            self.assertEqual(identity.source, 'unknown')
            self.assertIsInstance(backend_bad.firmware_snapshot(),
                                  FirmwareSnapshot)

    def test_bridge_delegates_and_preserves_observe_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = IdentityStore(os.path.join(tmp, 'identity'))
            bt = FakeBt(features={0x20: _firmware_raw()})
            backend = BridgeBackend(
                bt, identity_store=store, busid='1-1')
            self.addCleanup(backend.close)
            backend.get_feature_report(0x20, 64)

            bridge = Bridge(busid='1-1')
            self.assertEqual(bridge.firmware_snapshot().source,
                             FIRMWARE_SOURCE_UNKNOWN)
            self.assertEqual(bridge.identity_snapshot().device_key, '')
            self.assertEqual(bridge.identity_snapshot().source, 'unknown')

            bridge.backend = backend
            self.assertEqual(
                bridge.firmware_snapshot().fingerprint,
                backend.firmware_snapshot().fingerprint)
            delegated = bridge.identity_snapshot()
            self.assertEqual(delegated.device_key,
                             backend.identity_snapshot().device_key)
            self.assertEqual(delegated.source, 'bt_bridge_virtual_usb')
            observe = bridge.observe(include_metrics=False)
            self.assertEqual(set(observe), {
                'running', 'backend_present', 'mic_status_available',
                'error', 'driver_state', 'driver_error', 'cleanup_errors',
                'metrics', 'mic',
            })
            self.assertTrue(observe['backend_present'])
            self.assertTrue(observe['mic_status_available'])
            self.assertEqual(set(bridge.observe(include_metrics=True)), {
                'running', 'backend_present', 'mic_status_available',
                'error', 'driver_state', 'driver_error', 'cleanup_errors',
                'metrics', 'mic',
            })
            bridge.backend = None
            self.assertEqual(bridge.firmware_snapshot().source,
                             FIRMWARE_SOURCE_UNKNOWN)
            self.assertEqual(bridge.identity_snapshot().source, 'unknown')

    def test_bridge_identity_delegation_tolerates_hostile_backend(self):
        class HostileBackend:
            def firmware_snapshot(self):
                raise RuntimeError('boom')

            def identity_snapshot(self):
                raise RuntimeError('boom')

        bridge = Bridge()
        bridge.backend = HostileBackend()
        self.assertEqual(bridge.firmware_snapshot().source,
                         FIRMWARE_SOURCE_UNKNOWN)
        self.assertEqual(bridge.identity_snapshot().source, 'unknown')


if __name__ == '__main__':
    unittest.main()
