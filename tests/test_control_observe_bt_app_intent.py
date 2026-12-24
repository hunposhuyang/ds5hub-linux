"""Observe/enforce BT app-intent and host-side differing write tests."""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import control_sink as cs  # noqa: E402
from ds5 import hidproto  # noqa: E402
from ds5.bridge import BridgeBackend  # noqa: E402


class FakeBt:
    def __init__(self):
        self.writes = []
        self.lock = threading.Lock()

    def write_report(self, data):
        raw = bytes(data)
        with self.lock:
            self.writes.append(raw)
        return len(raw)

    def read_report(self, size=78, timeout_ms=50):
        return None

    def copy_writes(self):
        with self.lock:
            return list(self.writes)


def _common(values=None):
    common = bytearray(47)
    if values:
        cs.apply_values_to_common(common, values)
    return bytes(common)


def _usb_out(common):
    return bytes([hidproto.USB_OUTPUT_ID]) + bytes(common) + bytes(15)


def _backend(mode):
    bt = FakeBt()
    return BridgeBackend(bt, control_arbiter_mode=mode), bt


class ObserveOutputIdentityTests(unittest.TestCase):
    def test_observe_output_is_byte_identical_to_off(self):
        reports = [
            _usb_out(_common()),
            _usb_out(_common({
                cs.SPEAKER_VOLUME: 10,
                cs.HEADPHONE_VOLUME: 11,
                cs.AUDIO_CONTROL: 0x30,
                cs.AUDIO_CONTROL2: 4,
            })),
            _usb_out(_common({
                cs.TRIGGER_LEFT: bytes(range(11)),
                cs.TRIGGER_RIGHT: bytes([5] + [0] * 10),
                cs.LIGHTBAR_RGB: (1, 2, 3),
                cs.PLAYER_LEDS: 7,
                cs.LIGHTBAR_SETUP: 9,
            })),
            _usb_out(_common({
                cs.MIC_VOLUME: 20,
                cs.LIGHTBAR_RGB: (255, 0, 128),
            })),
        ]
        off_backend, off_bt = _backend('off')
        obs_backend, obs_bt = _backend('observe')
        for report in reports:
            off_backend.on_hid_out(report)
            obs_backend.on_hid_out(report)
        self.assertEqual(off_bt.copy_writes(), obs_bt.copy_writes())
        self.assertEqual(off_backend.common47, obs_backend.common47)
        self.assertEqual(off_backend._effective_common47(),
                         obs_backend._effective_common47())
        self.assertEqual(obs_backend._control_overlay, {})
        self.assertIsNone(off_backend.control_coordinator)
        self.assertIsNotNone(obs_backend.control_coordinator)
        self.assertEqual(
            off_backend.control_snapshot()['mode'], 'off')
        self.assertEqual(
            obs_backend.control_snapshot()['mode'], 'observe')
        self.assertEqual(
            obs_backend.control_snapshot()['foreign_write_conflicts'], {})

    def test_observe_stop_keeps_legacy_trigger_off(self):
        backend, bt = _backend('observe')
        backend.on_hid_out(_usb_out(_common({cs.SPEAKER_VOLUME: 5})))
        backend.stop_all()
        self.assertTrue(any(
            len(w) == 78 and w[0] == hidproto.BT_OUTPUT_ID
            and w[3] == 0x0C for w in bt.copy_writes()))


class ObserveAppIntentTests(unittest.TestCase):
    def test_matching_app_intent_does_not_count_conflict(self):
        backend, _bt = _backend('observe')
        effect = cs.TriggerPayload.effect_off().payload
        backend.note_app_control_write(
            ['speaker_volume', 'trigger_left', 'player_leds'],
            {'speaker_volume': 10, 'trigger_left': effect,
             'player_leds': 5},
            {'valid_flag0': 0x20 | 0x08, 'valid_flag1': 0x10})
        backend.on_hid_out(_usb_out(_common({
            cs.SPEAKER_VOLUME: 10,
            cs.TRIGGER_LEFT: effect,
            cs.PLAYER_LEDS: 5,
        })))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'], {})
        # Legacy transport fields outside the claim set are ignored.
        backend.note_app_control_write(
            ['mute_button_led', 'power_save_control'],
            {'mute_button_led': 0, 'power_save_control': 0})
        backend.on_hid_out(_usb_out(_common()))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'], {})

    def test_differing_host_write_counts_conflict_per_field(self):
        backend, _bt = _backend('observe')
        effect = cs.TriggerPayload.effect_off().payload
        backend.note_app_control_write(
            ['speaker_volume', 'trigger_left'],
            {'speaker_volume': 10, 'trigger_left': effect},
            {'valid_flag0': 0x20 | 0x08})

        # Same values/flags match the app intent: no conflict.
        backend.on_hid_out(_usb_out(_common({
            cs.SPEAKER_VOLUME: 10, cs.TRIGGER_LEFT: effect})))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'], {})

        # Same field, different value with valid flag: conflict.
        backend.on_hid_out(_usb_out(_common({
            cs.SPEAKER_VOLUME: 20, cs.TRIGGER_LEFT: effect})))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 1})

        # Different trigger bytes with its valid flag: separate conflict.
        other = bytes(range(11))
        backend.on_hid_out(_usb_out(_common({
            cs.SPEAKER_VOLUME: 20, cs.TRIGGER_LEFT: other})))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 2, 'trigger_left': 1})

        # Changing bytes without the field valid flag is not a write.
        no_flag = bytearray(47)
        no_flag[21:32] = other
        backend.on_hid_out(_usb_out(no_flag))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 2, 'trigger_left': 1})

        # Matching value again does not add conflicts.
        backend.on_hid_out(_usb_out(_common({
            cs.SPEAKER_VOLUME: 10, cs.TRIGGER_LEFT: effect})))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 2, 'trigger_left': 1})

    def test_observe_intent_flag_presence_and_updates(self):
        backend, _bt = _backend('observe')
        # Explicit valid flags lacking the field bit record flag mismatch.
        backend.note_app_control_write(
            {'speaker_volume': 10}, {'speaker_volume': 10},
            {'valid_flag0': 0})
        backend.on_hid_out(_usb_out(_common({cs.SPEAKER_VOLUME: 10})))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 1})

        # Updating the app intent replaces that field's latest value.
        backend.note_app_control_write(
            {'speaker_volume': 30}, {'speaker_volume': 30})
        backend.on_hid_out(_usb_out(_common({cs.SPEAKER_VOLUME: 30})))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 1})
        backend.on_hid_out(_usb_out(_common({cs.SPEAKER_VOLUME: 31})))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 2})

    def test_observe_note_does_not_write_or_touch_coordinator_claims(self):
        backend, bt = _backend('observe')
        coord = backend.control_coordinator
        claim = coord.claim({'speaker_volume'})
        self.assertFalse(coord.write(claim, {'speaker_volume': 12}))
        backend.note_app_control_write(
            ['speaker_volume'], {'speaker_volume': 12})
        self.assertEqual(bt.copy_writes(), [])
        self.assertEqual(backend._control_overlay, {})
        self.assertEqual(backend._effective_common47(), bytes(backend.common47))
        snap = backend.control_snapshot()
        self.assertEqual(snap['claims'], [{
            'fields': ['speaker_volume'], 'owner': 'app'}])
        self.assertEqual(snap['foreign_write_conflicts'], {})


class EnforceConflictTests(unittest.TestCase):
    def test_enforce_conflict_exact_and_app_overlay_wins(self):
        backend, bt = _backend('enforce')
        coord = backend.control_coordinator
        claim = coord.claim({'speaker_volume', 'trigger_left'})
        effect = cs.TriggerPayload.effect_off().payload
        self.assertTrue(coord.write(claim, {
            'speaker_volume': 10, 'trigger_left': effect}))
        first = bt.copy_writes()[-1]
        self.assertEqual(first[0], hidproto.BT_OUTPUT_ID)
        self.assertEqual(first[3], 0x20 | 0x08)
        self.assertEqual(first[3 + 5], 10)
        self.assertEqual(first[3 + 21:3 + 32], effect)
        self.assertEqual(bytes(backend.common47), bytes(47))

        # Host writes same values/flags: no conflict.
        backend.on_hid_out(_usb_out(_common({
            cs.SPEAKER_VOLUME: 10, cs.TRIGGER_LEFT: effect})))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'], {})

        # Host writes different values with valid flags: exact conflicts.
        other = bytes(range(11))
        host_common = _common({
            cs.SPEAKER_VOLUME: 99,
            cs.TRIGGER_LEFT: other,
            cs.AUDIO_CONTROL: 0x30,
        })
        backend.on_hid_out(_usb_out(host_common))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 1, 'trigger_left': 1})
        # base common47 stores host/pass-through data; effective keeps app
        # owned values and the remaining base bytes (audio_control).
        self.assertEqual(bytes(backend.common47), host_common)
        effective = backend._effective_common47()
        self.assertEqual(effective[5], 10)
        self.assertEqual(effective[21:32], effect)
        self.assertEqual(effective[7], 0x30)
        self.assertTrue(effective[0] & 0x80)  # base audio_control flag kept
        # Immediate 0x31 carries effective common, not base conflict values.
        rep = bt.copy_writes()[-1]
        self.assertEqual(bytes(rep[3:50]), effective)
        self.assertEqual(rep[74:78], hidproto.crc32_for(
            hidproto.CRC_SEED_OUTPUT, bytearray(rep)))

        # Missing valid flag on host side is not a conflicting write.
        no_flag = bytearray(47)
        no_flag[5] = 1
        backend.on_hid_out(_usb_out(no_flag))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 1, 'trigger_left': 1})

    def test_enforce_conflict_only_for_owned_overlay_fields(self):
        backend, _bt = _backend('enforce')
        # Host-only field never conflicts because there is no app intent.
        backend.on_hid_out(_usb_out(_common({cs.SPEAKER_VOLUME: 20})))
        backend.on_hid_out(_usb_out(_common({cs.SPEAKER_VOLUME: 30})))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'], {})
        # Claim without writing also has no app value to conflict with.
        backend.control_coordinator.claim({'mic_volume'})
        backend.on_hid_out(_usb_out(_common({cs.MIC_VOLUME: 5})))
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'], {})


class ObserveConcurrencyTests(unittest.TestCase):
    def test_concurrent_note_on_hid_out_and_snapshot_are_safe(self):
        backend, _bt = _backend('observe')
        effect = bytes([0x05] + [0] * 10)
        backend.note_app_control_write(
            ['speaker_volume', 'trigger_left'],
            {'speaker_volume': 10, 'trigger_left': effect})
        errors = []
        stop = threading.Event()
        host_rounds = 60

        def note_worker():
            try:
                for _ in range(200):
                    while not stop.is_set():
                        backend.note_app_control_write(
                            ['speaker_volume', 'trigger_left'],
                            {'speaker_volume': 10, 'trigger_left': effect})
            except Exception as exc:  # pragma: no cover - assertion aid
                errors.append(exc)

        def snapshot_worker():
            try:
                while not stop.is_set():
                    snap = backend.control_snapshot()
                    if set(snap) != {
                            'mode', 'claims', 'foreign_write_conflicts',
                            'pending_unreleased', 'release_failures'}:
                        raise AssertionError(f'bad snapshot keys: {snap}')
                    backend.control_snapshot()
            except Exception as exc:  # pragma: no cover - assertion aid
                errors.append(exc)

        def host_worker():
            try:
                differing = _usb_out(_common({
                    cs.SPEAKER_VOLUME: 99,
                    cs.TRIGGER_LEFT: bytes(range(11)),
                }))
                for _ in range(host_rounds):
                    backend.on_hid_out(differing)
            except Exception as exc:  # pragma: no cover - assertion aid
                errors.append(exc)

        workers = [
            threading.Thread(target=note_worker, daemon=True),
            threading.Thread(target=host_worker, daemon=True),
            threading.Thread(target=snapshot_worker, daemon=True),
        ]
        for worker in workers:
            worker.start()
        workers[1].join(3.0)
        stop.set()
        for worker in workers:
            worker.join(3.0)
        self.assertFalse(any(w.is_alive() for w in workers),
                         'observe concurrency worker deadlocked')
        self.assertFalse(errors)
        conflicts = backend.control_snapshot()['foreign_write_conflicts']
        self.assertEqual(conflicts.get('speaker_volume'), host_rounds)
        self.assertEqual(conflicts.get('trigger_left'), host_rounds)

    def test_snapshot_does_not_take_backend_ioctl_lock(self):
        backend, _bt = _backend('observe')
        acquired = threading.Event()
        release = threading.Event()
        result = {}

        def hold_ioctl():
            with backend.ioctl_lock:
                acquired.set()
                release.wait(2.0)

        holder = threading.Thread(target=hold_ioctl, daemon=True)
        holder.start()
        self.assertTrue(acquired.wait(1.0))
        try:
            worker = threading.Thread(
                target=lambda: result.setdefault(
                    'snap', backend.control_snapshot()),
                daemon=True)
            worker.start()
            worker.join(0.5)
            self.assertFalse(worker.is_alive(),
                             'control_snapshot blocked on ioctl_lock')
            self.assertEqual(result['snap']['mode'], 'observe')
        finally:
            release.set()
            holder.join(2.0)


if __name__ == '__main__':
    unittest.main()
