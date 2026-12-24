"""Bridge control overlay / control_write / stream path tests (ADR-0013)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import control_sink as cs  # noqa: E402
from ds5 import hidproto  # noqa: E402
from ds5.bridge import Bridge, BridgeBackend  # noqa: E402
from ds5.btstream import (  # noqa: E402
    STREAM_MODE_FULL,
    STREAM_MODE_HAPTICS,
    BtStreamPipeline,
)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = float(now)
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, delay):
        self.sleeps.append(float(delay))
        self.now += float(delay)


class FakeBt:
    def __init__(self):
        self.writes = []
        self.attempts = []
        self.fail_rule = None

    def write_report(self, data):
        raw = bytes(data)
        self.attempts.append(raw)
        if self.fail_rule is not None:
            message = self.fail_rule(raw)
            if message:
                raise OSError(message)
        self.writes.append(raw)
        return len(raw)

    def read_report(self, size=78, timeout_ms=50):
        return None


class FakeDebug:
    def __init__(self):
        self.records = []
        self.errors = 0

    def record_output(self, data, source=None):
        self.records.append((bytes(data), source))

    def record_output_error(self):
        self.errors += 1


def _usb_out(common):
    return bytes([hidproto.USB_OUTPUT_ID]) + bytes(common) + bytes(15)


def _common(values=None):
    common = bytearray(47)
    if values:
        cs.apply_values_to_common(common, values)
    return bytes(common)


def _backend(mode='enforce', bt=None, clock=None):
    bt = bt or FakeBt()
    kwargs = {'control_arbiter_mode': mode}
    if clock is not None:
        kwargs.update(clock=clock, sleep=clock.sleep)
    backend = BridgeBackend(bt, **kwargs)
    return backend, bt


class EffectiveCommonTests(unittest.TestCase):
    def test_no_overlay_returns_exact_base_copy(self):
        backend, _bt = _backend('off')
        base = bytes((i * 3 + 1) & 0xFF for i in range(47))
        backend.common47[:] = base
        self.assertEqual(backend._effective_common47(), base)
        self.assertEqual(bytes(backend.common47), base)
        self.assertEqual(backend._control_overlay, {})

    def test_overlay_applies_owned_fields_and_preserves_base_bytes(self):
        backend, _bt = _backend('enforce')
        base = bytearray(47)
        base[2] = 0x11  # motor_right
        base[7] = 0x30  # audio_control (not owned)
        base[0] = 0x80 | 0x01  # audio_control + compatible vibration
        base[10:21] = b'\xAA' * 11  # host right trigger bytes
        backend.common47[:] = base
        coord = backend.control_coordinator
        claim = coord.claim({
            'speaker_volume', 'audio_control2', 'trigger_left',
            'lightbar_rgb', 'lightbar_setup'})
        effect = bytes(range(11))
        self.assertTrue(coord.write(claim, {
            'speaker_volume': 42,
            'audio_control2': 7,
            'trigger_left': effect,
            'lightbar_rgb': (1, 2, 3),
            'lightbar_setup': 9,
        }))
        effective = backend._effective_common47()
        self.assertEqual(effective[2], 0x11)
        self.assertEqual(effective[7], 0x30)
        self.assertEqual(effective[5], 42)
        self.assertEqual(effective[37], 7)
        self.assertEqual(effective[21:32], effect)
        self.assertEqual(effective[10:21], b'\xAA' * 11)
        self.assertEqual(effective[44:47], bytes((1, 2, 3)))
        self.assertEqual(effective[41], 9)
        self.assertTrue(effective[0] & 0x80)  # base audio_control flag kept
        self.assertTrue(effective[0] & 0x01)
        self.assertTrue(effective[0] & hidproto.VALID_FLAG0_SPEAKER_VOLUME)
        self.assertTrue(effective[0] & hidproto.VALID_FLAG0_LEFT_TRIGGER)
        self.assertTrue(effective[1] & hidproto.VALID_FLAG1_AUDIO_CONTROL2)
        self.assertTrue(effective[1] & hidproto.VALID_FLAG1_LIGHTBAR_CONTROL)
        self.assertTrue(effective[38] & hidproto.VALID_FLAG2_LIGHTBAR_SETUP)
        # Base common47 is never mutated by control writes.
        self.assertEqual(bytes(backend.common47), bytes(base))


class ControlWritePathTests(unittest.TestCase):
    def test_control_write_report_only_owned_fields_flags_and_seq(self):
        debug = FakeDebug()
        bt = FakeBt()
        backend, _ = _backend('enforce', bt=bt)
        backend.debug = debug
        coord = backend.control_coordinator
        claim = coord.claim({'speaker_volume', 'audio_control2'})

        self.assertTrue(coord.write(claim, {'speaker_volume': 42}))
        self.assertEqual(len(bt.writes), 1)
        rep = bt.writes[0]
        self.assertEqual((len(rep), rep[0], rep[1] >> 4, rep[2]),
                         (78, 0x31, 0, 0x10))
        self.assertEqual(rep[3], hidproto.VALID_FLAG0_SPEAKER_VOLUME)
        self.assertEqual(rep[4], 0)
        self.assertEqual(rep[3 + 38], 0)
        self.assertEqual(rep[3 + 5], 42)
        self.assertEqual(rep[3 + 37], 0)
        # All other common bytes are zero: only owned fields/flags are sent.
        rest = bytearray(rep[3:50])
        rest[0] = 0
        rest[5] = 0
        self.assertEqual(bytes(rest), bytes(47))
        self.assertEqual(rep[74:78], hidproto.crc32_for(
            hidproto.CRC_SEED_OUTPUT, bytearray(rep)))
        self.assertEqual(debug.records, [(rep, 'bridge-bt')])
        self.assertEqual(bytes(backend.common47), bytes(47))
        self.assertEqual(backend._control_overlay, {'speaker_volume': 42})

        # Next write gets the next 4-bit sequence and updates overlay only
        # for the field actually written.
        self.assertTrue(coord.write(claim, {'audio_control2': 7}))
        rep2 = bt.writes[1]
        self.assertEqual(rep2[1] >> 4, 1)
        self.assertEqual(rep2[3], 0)
        self.assertEqual(rep2[4], hidproto.VALID_FLAG1_AUDIO_CONTROL2)
        self.assertEqual(rep2[3 + 37], 7)
        self.assertEqual(rep2[3 + 5], 0)
        self.assertEqual(backend._control_overlay, {
            'speaker_volume': 42, 'audio_control2': 7})
        self.assertEqual(bytes(backend.common47), bytes(47))

        # Matching caller flags are accepted; mismatches reject without write.
        before = len(bt.writes)
        self.assertTrue(coord.write(
            claim, {'speaker_volume': 43}, {'valid_flag0': 0x20}))
        with self.assertRaises(ValueError):
            coord.write(claim, {'speaker_volume': 44},
                        {'valid_flag0': 0x10})
        with self.assertRaises(ValueError):
            coord.write(claim, {'mic_volume': 1})
        self.assertEqual(len(bt.writes), before + 1)
        self.assertEqual(backend._control_overlay['speaker_volume'], 43)

    def test_control_write_failure_keeps_overlay_and_records_error(self):
        debug = FakeDebug()
        bt = FakeBt()
        backend, _ = _backend('enforce', bt=bt)
        backend.debug = debug
        coord = backend.control_coordinator
        claim = coord.claim({'trigger_left'})
        effect = cs.TriggerPayload.effect_off().payload
        self.assertTrue(coord.write(claim, {'trigger_left': effect}))
        self.assertEqual(backend._control_overlay['trigger_left'], effect)
        new_effect = bytes(range(11))

        bt.fail_rule = lambda raw: (
            'control write boom' if raw[0] == 0x31 else None)
        self.assertFalse(coord.write(claim, {'trigger_left': new_effect}))
        self.assertEqual(backend._control_overlay['trigger_left'], effect)
        self.assertEqual(debug.errors, 1)
        self.assertEqual(backend.pipeline.metrics()['bt_write_errors'], 1)
        self.assertIn('control write boom', backend.bt_write_error or '')
        self.assertFalse(backend.stop.is_set())

        bt.fail_rule = None
        self.assertTrue(coord.write(claim, {'trigger_left': new_effect}))
        self.assertEqual(backend._control_overlay['trigger_left'], new_effect)

    def test_control_write_allows_stop_until_closed_then_rejects(self):
        bt = FakeBt()
        backend, _ = _backend('enforce', bt=bt)
        coord = backend.control_coordinator
        claim = coord.claim({'speaker_volume'})
        backend.stop.set()
        # ControlSink.write rejects once stop is set...
        self.assertFalse(coord.write(claim, {'speaker_volume': 10}))
        self.assertEqual(bt.writes, [])
        # ...but the backend release/report path is allowed before close.
        self.assertTrue(backend.control_write(claim, {'speaker_volume': 10}))
        self.assertEqual(len(bt.writes), 1)
        backend.close()
        self.assertTrue(backend._resources_closed)
        self.assertFalse(backend.control_write(claim, {'speaker_volume': 11}))
        self.assertEqual(len(bt.writes), 1)
        self.assertFalse(coord.write(claim, {'speaker_volume': 12}))
        self.assertFalse(coord.release(claim))


class OnHidOutOverlayTests(unittest.TestCase):
    def test_on_hid_out_immediate_31_uses_effective_with_overlay(self):
        bt = FakeBt()
        backend, _ = _backend('enforce', bt=bt)
        coord = backend.control_coordinator
        claim = coord.claim({'speaker_volume'})
        coord.write(claim, {'speaker_volume': 42})
        base_common = _common({
            cs.SPEAKER_VOLUME: 99,
            cs.AUDIO_CONTROL: 0x30,
        })
        backend.on_hid_out(_usb_out(base_common))
        rep = bt.writes[-1]
        self.assertEqual(rep[0], 0x31)
        self.assertEqual(rep[3 + 5], 42)  # app overlay wins
        self.assertEqual(rep[3 + 7], 0x30)  # base non-owned byte preserved
        self.assertTrue(rep[3] & 0x20)
        self.assertTrue(rep[3] & 0x80)
        self.assertEqual(bytes(rep[3:50]), backend._effective_common47())
        self.assertEqual(bytes(backend.common47), base_common)
        self.assertEqual(
            backend.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 1})

    def test_on_hid_out_no_overlay_is_exact_old_byte_path(self):
        off_bt = FakeBt()
        off_backend, _ = _backend('off', bt=off_bt)
        enf_bt = FakeBt()
        enf_backend, _ = _backend('enforce', bt=enf_bt)
        common = _common({cs.TRIGGER_LEFT: bytes(range(11)),
                          cs.PLAYER_LEDS: 9})
        off_backend.on_hid_out(_usb_out(common))
        enf_backend.on_hid_out(_usb_out(common))
        self.assertEqual(off_bt.writes, enf_bt.writes)
        rep = enf_bt.writes[0]
        self.assertEqual(rep[3:50], common)
        self.assertEqual(rep[1] >> 4, 0)
        self.assertEqual(rep[74:78], hidproto.crc32_for(
            hidproto.CRC_SEED_OUTPUT, bytearray(rep)))


class StreamEffectiveCommonTests(unittest.TestCase):
    def test_stream_step_0x36_uses_effective_common(self):
        clock = FakeClock(1000.0)
        bt = FakeBt()
        backend, _ = _backend('enforce', bt=bt, clock=clock)
        base = bytearray(47)
        base[0] = 0x80
        base[7] = 0x30
        backend.common47[:] = base
        coord = backend.control_coordinator
        claim = coord.claim({'speaker_volume'})
        coord.write(claim, {'speaker_volume': 42})
        bt.writes.clear()
        opus = b'\x40' + bytes(199)
        haptic = b'\x80' + bytes(63)
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_FULL, generation=1,
            opus_pending=[opus], haptic_pending=[haptic])
        next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        self.assertAlmostEqual(next_at, 1000.0 + (480 / 45000.0))
        reps = [w for w in bt.writes if len(w) == 398 and w[0] == 0x36]
        self.assertEqual(len(reps), 1)
        stream = reps[0]
        effective = backend._effective_common47()
        self.assertEqual(stream[13:60], effective)
        self.assertEqual(stream[13 + 5], 42)
        self.assertEqual(stream[13 + 7], 0x30)
        self.assertTrue(stream[13] & 0x80)
        self.assertTrue(stream[13] & 0x20)
        self.assertEqual(bytes(backend.common47), bytes(base))

    def test_stream_step_fallback_0x36_uses_same_effective_common(self):
        clock = FakeClock(1000.0)
        bt = FakeBt()
        backend, _ = _backend('enforce', bt=bt, clock=clock)
        base = bytearray(47)
        base[0] = 0x80
        base[7] = 0x30
        backend.common47[:] = base
        coord = backend.control_coordinator
        claim = coord.claim({'player_leds'})
        coord.write(claim, {'player_leds': 5})
        bt.writes.clear()
        bt.attempts.clear()
        haptic = b'\x80' + bytes(63)
        backend.pipeline.restore(
            activity_started=True, mode=STREAM_MODE_HAPTICS, generation=1,
            haptic_pending=[haptic])
        bt.fail_rule = lambda raw: (
            'reject 0x32' if len(raw) == 142 and raw[0] == 0x32 else None)
        _next_at, keep = backend.stream_step(1000.0)
        self.assertTrue(keep)
        self.assertEqual(len(bt.attempts), 2)
        fallback = bt.writes[-1]
        self.assertEqual(fallback[0], 0x36)
        self.assertEqual(fallback[13:60], backend._effective_common47())
        self.assertEqual(fallback[13 + 43], 5)
        self.assertTrue(fallback[13 + 1] & 0x10)
        self.assertEqual(fallback[13 + 7], 0x30)
        self.assertEqual(bytes(backend.common47), bytes(base))

    def test_unmute_mic_report_interleaving_preserves_overlay(self):
        bt = FakeBt()
        backend, _ = _backend('enforce', bt=bt)
        coord = backend.control_coordinator
        claim = coord.claim({'speaker_volume'})
        coord.write(claim, {'speaker_volume': 42})
        bt.writes.clear()
        self.assertTrue(backend._send_unmute_mic_report())
        unmute = bt.writes[-1]
        self.assertEqual(unmute[0], 0x31)
        self.assertEqual(unmute[4] & 0x03, 0x03)
        self.assertEqual(unmute[3], 0)  # no overlay fields/flags leaked
        self.assertEqual(backend._control_overlay, {'speaker_volume': 42})
        effective = backend._effective_common47()
        self.assertEqual(effective[5], 42)
        self.assertTrue(effective[0] & 0x20)
        # A subsequent host report still uses the intact overlay.
        backend.on_hid_out(_usb_out(_common()))
        self.assertEqual(bt.writes[-1][3 + 5], 42)


class ReleaseAndResetBridgeTests(unittest.TestCase):
    def test_speaker_release_restores_base_only_when_base_seen(self):
        bt = FakeBt()
        backend, _ = _backend('enforce', bt=bt)
        coord = backend.control_coordinator
        claim = coord.claim({'speaker_volume'})
        coord.write(claim, {'speaker_volume': 5})
        # No host base seen yet: release removes overlay without any write.
        before = len(bt.writes)
        self.assertTrue(coord.release(claim))
        self.assertEqual(len(bt.writes), before)
        self.assertEqual(backend._control_overlay, {})

        # Host base with valid speaker flag is observed.
        host = _common({cs.SPEAKER_VOLUME: 77})
        backend.on_hid_out(_usb_out(host))
        seen, value = backend.control_base_value('speaker_volume')
        self.assertTrue(seen)
        self.assertEqual(value, 77)
        claim2 = coord.claim({'speaker_volume'})
        coord.write(claim2, {'speaker_volume': 6})
        self.assertTrue(coord.release(claim2))
        release = [w for w in bt.writes if w[0] == 0x31][-2]
        # Find the release report with base value 77.
        release = [w for w in bt.writes
                   if w[0] == 0x31 and w[3 + 5] == 77][-1]
        self.assertEqual(release[3], 0x20)
        self.assertEqual(backend._control_overlay, {})
        # Base common47 flags/bytes are not cleared by release.
        self.assertEqual(bytes(backend.common47), host)
        self.assertEqual(backend._effective_common47(), host)

    def test_trigger_and_led_release_reports_through_backend(self):
        bt = FakeBt()
        backend, _ = _backend('enforce', bt=bt)
        coord = backend.control_coordinator
        trig = coord.claim({'trigger_left'})
        effect = cs.TriggerPayload.effect_off()
        coord.write(trig, {'trigger_left': effect})
        self.assertTrue(coord.release(trig))
        rel = [w for w in bt.writes if w[0] == 0x31][-1]
        self.assertEqual(rel[3], hidproto.VALID_FLAG0_LEFT_TRIGGER)
        self.assertEqual(rel[3 + 10:3 + 21], bytes(11))
        self.assertEqual(rel[3 + 21:3 + 32], effect.payload)

        led = coord.claim({'lightbar_rgb', 'led_brightness'})
        coord.write(led, cs.LightState(
            lightbar_rgb=(1, 2, 3), led_brightness=9))
        self.assertTrue(coord.release(led))
        rel = [w for w in bt.writes if w[0] == 0x31][-1]
        self.assertEqual(rel[3], 0)
        self.assertEqual(rel[4], hidproto.VALID_FLAG1_RELEASE_LEDS)
        self.assertEqual(rel[3 + 38], 0)
        self.assertEqual(rel[3 + 44:3 + 47], bytes(3))
        self.assertEqual(rel[3 + 42], 0)
        self.assertEqual(backend._control_overlay, {})
        self.assertEqual(bytes(backend.common47), bytes(47))

    def test_clear_overlay_and_configure_mode_reset(self):
        bt = FakeBt()
        backend, _ = _backend('enforce', bt=bt)
        coord = backend.control_coordinator
        claim = coord.claim({'speaker_volume'})
        coord.write(claim, {'speaker_volume': 42})
        self.assertEqual(backend._effective_common47()[5], 42)
        backend.clear_control_overlay({'speaker_volume'})
        self.assertEqual(backend._control_overlay, {})
        self.assertEqual(backend._effective_common47(), bytes(47))

        coord.write(claim, {'speaker_volume': 43})
        self.assertEqual(backend._effective_common47()[5], 43)
        self.assertIs(backend.configure_control_arbiter('off'), backend)
        self.assertEqual(backend.control_arbiter_mode, 'off')
        self.assertEqual(backend.control_mode, 'off')
        self.assertIsNone(backend.control_coordinator)
        self.assertEqual(backend._control_overlay, {})
        self.assertEqual(backend._effective_common47(), bytes(47))
        self.assertEqual(backend.control_snapshot()['mode'], 'off')

        self.assertIs(backend.configure_control_arbiter('observe'), backend)
        self.assertEqual(backend.control_arbiter_mode, 'observe')
        self.assertEqual(backend.control_coordinator.mode, 'observe')
        self.assertEqual(backend._control_overlay, {})
        self.assertEqual(backend.control_snapshot()['mode'], 'observe')
        with self.assertRaises(ValueError):
            backend.configure_control_arbiter('bogus')

        self.assertIs(backend.configure_control_arbiter('enforce'), backend)
        self.assertEqual(backend.control_coordinator.mode, 'enforce')
        with self.assertRaises(ValueError):
            backend.configure_control_arbiter(None)


class BridgeDelegationTests(unittest.TestCase):
    def test_bridge_control_snapshot_status_and_note_delegate(self):
        bridge = Bridge(control_arbiter_mode='observe')
        self.assertEqual(bridge.control_snapshot()['mode'], 'observe')
        self.assertEqual(bridge.control_status(), bridge.control_snapshot())
        self.assertEqual(set(bridge.control_snapshot()), {
            'mode', 'claims', 'foreign_write_conflicts',
            'pending_unreleased', 'release_failures'})
        bt = FakeBt()
        backend, _ = _backend('observe', bt=bt)
        bridge.backend = backend
        bridge.control_arbiter_mode = 'observe'
        snap = bridge.control_snapshot()
        self.assertEqual(snap['mode'], 'observe')
        bridge.note_app_control_write(
            ['speaker_volume'], {'speaker_volume': 10})
        backend.on_hid_out(_usb_out(_common({cs.SPEAKER_VOLUME: 10})))
        self.assertEqual(
            bridge.control_snapshot()['foreign_write_conflicts'], {})
        backend.on_hid_out(_usb_out(_common({cs.SPEAKER_VOLUME: 20})))
        self.assertEqual(
            bridge.control_snapshot()['foreign_write_conflicts'],
            {'speaker_volume': 1})
        self.assertIs(bridge.control_coordinator,
                      backend.control_coordinator)

        # No backend / hostile backend degrades to the default schema.
        bridge2 = Bridge()
        self.assertEqual(bridge2.control_snapshot()['mode'], 'off')
        bridge2.backend = object()
        self.assertEqual(bridge2.control_snapshot()['claims'], [])
        self.assertIsNone(bridge2.note_app_control_write(
            ['speaker_volume'], {'speaker_volume': 1}))

    def test_bridge_constructor_validates_mode_and_options_merge(self):
        with self.assertRaises(ValueError):
            Bridge(control_arbiter_mode='invalid')
        options = {'max_pending_packets': 2,
                   'control_arbiter_mode': 'observe'}
        bridge = Bridge(control_arbiter_mode='enforce',
                        backend_options=options)
        self.assertEqual(bridge.control_arbiter_mode, 'enforce')
        self.assertEqual(bridge.backend_options, options)


if __name__ == '__main__':
    unittest.main()
