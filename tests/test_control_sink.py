"""Unit tests for ds5.control_sink field ownership primitives (ADR-0013)."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import control_sink as cs  # noqa: E402
from ds5 import hidproto, triggers  # noqa: E402


class ValueObjectTests(unittest.TestCase):
    def test_trigger_payload_validation_and_effect_off(self):
        off = triggers.effect_off()
        self.assertEqual(off, bytes([0x05] + [0] * 10))
        self.assertEqual(cs.effect_off_payload(), off)
        self.assertEqual(cs.TriggerPayload.effect_off_payload(), off)
        payload = cs.TriggerPayload.effect_off()
        self.assertIsInstance(payload, cs.TriggerPayload)
        self.assertEqual(payload.payload, off)
        self.assertEqual(payload.raw, off)
        self.assertEqual(payload.data, off)
        self.assertEqual(bytes(payload), off)
        self.assertEqual(payload.as_bytes(), off)
        self.assertEqual(len(payload), 11)
        self.assertEqual(payload.hex(), off.hex())

        raw = bytes(range(11))
        a = cs.TriggerPayload(raw)
        b = cs.TriggerPayload(bytearray(raw))
        self.assertEqual(a, b)
        self.assertEqual(hash(a), hash(b))
        self.assertEqual(a.payload, raw)

        bad_values = (
            b'', b'\x05' * 10, b'\x05' * 12, 'not-bytes', [0] * 11, None,
            123, memoryview(raw),
        )
        for bad in bad_values:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    cs.TriggerPayload(bad)

    def test_light_state_fields_validation_equality_hash_and_json(self):
        state = cs.LightState(
            lightbar_rgb=(1, 2, 3), led_brightness=128, player_leds=31,
            lightbar_setup=0)
        self.assertEqual(state.as_dict(), {
            'lightbar_rgb': (1, 2, 3),
            'led_brightness': 128,
            'player_leds': 31,
            'lightbar_setup': 0,
        })
        self.assertEqual(state.fields(), frozenset({
            'lightbar_rgb', 'led_brightness', 'player_leds',
            'lightbar_setup'}))
        self.assertEqual(json.loads(json.dumps(state.as_dict())), {
            'lightbar_rgb': [1, 2, 3],
            'led_brightness': 128,
            'player_leds': 31,
            'lightbar_setup': 0,
        })
        normalized = cs.LightState(lightbar_rgb=[1, 2, 3])
        self.assertEqual(normalized.lightbar_rgb, (1, 2, 3))
        self.assertEqual(normalized, cs.LightState(lightbar_rgb=(1, 2, 3)))
        self.assertEqual(hash(normalized),
                         hash(cs.LightState(lightbar_rgb=(1, 2, 3))))

        empty = cs.LightState()
        self.assertEqual(empty.as_dict(), {})
        self.assertEqual(empty.fields(), frozenset())
        self.assertIs(empty.lightbar_rgb, cs.MISSING)
        self.assertIs(empty.led_brightness, cs.MISSING)
        self.assertIs(empty.player_leds, cs.MISSING)
        self.assertIs(empty.lightbar_setup, cs.MISSING)
        self.assertEqual(empty, cs.LightState())
        self.assertEqual(repr(cs.MISSING), 'MISSING')

        bad_fields = (
            {'lightbar_rgb': (1, 2)},
            {'lightbar_rgb': (1, 2, 256)},
            {'lightbar_rgb': (-1, 0, 0)},
            {'lightbar_rgb': (True, 0, 0)},
            {'lightbar_rgb': 'abc'},
            {'led_brightness': 256},
            {'led_brightness': -1},
            {'led_brightness': True},
            {'player_leds': 32},
            {'player_leds': -1},
            {'lightbar_setup': 256},
            {'lightbar_setup': None},
        )
        for kwargs in bad_fields:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    cs.LightState(**kwargs)
        with self.assertRaises(TypeError):
            cs.LightState(unknown_field=1)

    def test_control_claim_is_frozen_and_validated(self):
        claim = cs.ControlClaim(
            token=7, fields={'speaker_volume'}, owner='app')
        self.assertEqual(claim.fields, frozenset({'speaker_volume'}))
        self.assertEqual(claim.owner, 'app')
        with self.assertRaises(Exception):
            claim.owner = 'other'
        with self.assertRaises(ValueError):
            cs.ControlClaim(token=1, fields=set())
        with self.assertRaises(ValueError):
            cs.ControlClaim(token=1, fields={'no_such_field'})
        with self.assertRaises(ValueError):
            cs.ControlClaim(token=1, fields={'speaker_volume'}, owner='')

    def test_field_to_valid_flag_matrix(self):
        expected = {
            cs.HEADPHONE_VOLUME: {'valid_flag0': 0x10},
            cs.SPEAKER_VOLUME: {'valid_flag0': 0x20},
            cs.MIC_VOLUME: {'valid_flag0': 0x40},
            cs.AUDIO_CONTROL: {'valid_flag0': 0x80},
            cs.AUDIO_CONTROL2: {'valid_flag1': 0x80},
            cs.TRIGGER_LEFT: {'valid_flag0': hidproto.VALID_FLAG0_LEFT_TRIGGER},
            cs.TRIGGER_RIGHT: {'valid_flag0': hidproto.VALID_FLAG0_RIGHT_TRIGGER},
            cs.LIGHTBAR_RGB: {'valid_flag1': hidproto.VALID_FLAG1_LIGHTBAR_CONTROL},
            cs.LED_BRIGHTNESS: {'valid_flag1': hidproto.VALID_FLAG1_LIGHTBAR_CONTROL},
            cs.PLAYER_LEDS: {'valid_flag1': hidproto.VALID_FLAG1_PLAYER_LEDS},
            cs.LIGHTBAR_SETUP: {'valid_flag2': hidproto.VALID_FLAG2_LIGHTBAR_SETUP},
        }
        for field, partial in expected.items():
            with self.subTest(field=field):
                flags = cs.derive_valid_flags([field])
                for key in cs.VALID_FLAG_KEYS:
                    self.assertEqual(flags[key], partial.get(key, 0))
        self.assertEqual(cs.RELEASE_LEDS_FLAGS, {
            'valid_flag0': 0,
            'valid_flag1': hidproto.VALID_FLAG1_RELEASE_LEDS,
            'valid_flag2': 0,
        })
        self.assertEqual(
            cs.derive_valid_flags(['lightbar_rgb', 'player_leds']),
            {'valid_flag0': 0,
             'valid_flag1': (hidproto.VALID_FLAG1_LIGHTBAR_CONTROL
                             | hidproto.VALID_FLAG1_PLAYER_LEDS),
             'valid_flag2': 0})

    def test_common_helpers_round_trip_and_preserve_other_bytes(self):
        common = bytearray(47)
        common[2] = 0x11  # motor_right (not a control field)
        common[0] = hidproto.VALID_FLAG0_COMPATIBLE_VIBRATION
        values = {
            cs.SPEAKER_VOLUME: 55,
            cs.AUDIO_CONTROL2: 7,
            cs.TRIGGER_LEFT: bytes(range(11)),
            cs.LIGHTBAR_RGB: (4, 5, 6),
            cs.LIGHTBAR_SETUP: 9,
        }
        cs.apply_values_to_common(common, values)
        self.assertEqual(common[2], 0x11)
        self.assertTrue(common[0] & hidproto.VALID_FLAG0_COMPATIBLE_VIBRATION)
        self.assertTrue(common[0] & hidproto.VALID_FLAG0_SPEAKER_VOLUME)
        self.assertTrue(common[1] & hidproto.VALID_FLAG1_AUDIO_CONTROL2)
        self.assertTrue(common[1] & hidproto.VALID_FLAG1_LIGHTBAR_CONTROL)
        self.assertTrue(common[38] & hidproto.VALID_FLAG2_LIGHTBAR_SETUP)
        valid = cs.valid_fields_in_common(common)
        self.assertTrue({cs.SPEAKER_VOLUME, cs.AUDIO_CONTROL2,
                         cs.TRIGGER_LEFT, cs.LIGHTBAR_RGB,
                         cs.LIGHTBAR_SETUP}.issubset(valid))
        for field, expected in values.items():
            self.assertEqual(cs.read_field_from_common(common, field),
                             expected)
        kwargs = cs.fields_to_hid_kwargs(values)
        self.assertEqual(
            kwargs['valid_flag0'],
            hidproto.VALID_FLAG0_SPEAKER_VOLUME
            | hidproto.VALID_FLAG0_LEFT_TRIGGER)
        self.assertEqual(kwargs['valid_flag1'],
                         hidproto.VALID_FLAG1_AUDIO_CONTROL2
                         | hidproto.VALID_FLAG1_LIGHTBAR_CONTROL)
        self.assertEqual(kwargs['valid_flag2'],
                         hidproto.VALID_FLAG2_LIGHTBAR_SETUP)
        self.assertEqual(kwargs['speaker_volume'], 55)
        self.assertEqual(kwargs['audio_control2'], 7)
        self.assertEqual(kwargs['left_effect'], bytes(range(11)))
        self.assertEqual(
            (kwargs['lightbar_red'], kwargs['lightbar_green'],
             kwargs['lightbar_blue']), (4, 5, 6))
        self.assertEqual(kwargs['lightbar_setup'], 9)


class MemorySinkTests(unittest.TestCase):
    def test_claim_write_subset_rejects_unclaimed_unknown_and_range(self):
        sink = cs.MemoryControlSink()
        self.assertEqual(sink.observability, 'memory')
        claim = sink.claim({'speaker_volume', 'player_leds'}, owner='app')
        self.assertIsInstance(claim, cs.ControlClaim)
        self.assertTrue(sink.write(claim, {'speaker_volume': 10}))
        self.assertEqual(len(sink.writes), 1)
        record = sink.writes[0]
        self.assertEqual(record['fields'], ['speaker_volume'])
        self.assertEqual(record['values'], {'speaker_volume': 10})
        self.assertEqual(record['valid_flags'], {
            'valid_flag0': 0x20, 'valid_flag1': 0, 'valid_flag2': 0})
        self.assertEqual(record['report'][0], 0x31)
        self.assertEqual(record['report'][3], 0x20)
        self.assertEqual(record['report'][3 + 5], 10)
        self.assertEqual(sink.snapshot()['claims'], [{
            'fields': ['player_leds', 'speaker_volume'], 'owner': 'app'}])

        with self.assertRaises(ValueError):
            sink.write(claim, {'mic_volume': 1})  # unclaimed
        with self.assertRaises(ValueError):
            sink.write(claim, {'no_such_field': 1})
        with self.assertRaises(ValueError):
            sink.write(claim, {'speaker_volume': 256})
        with self.assertRaises(ValueError):
            sink.write(claim, {'speaker_volume': -1})
        with self.assertRaises(ValueError):
            sink.write(claim, {'speaker_volume': True})
        with self.assertRaises(ValueError):
            sink.write(claim, {'speaker_volume': '5'})
        with self.assertRaises(ValueError):
            sink.write(claim, {})
        with self.assertRaises(ValueError):
            sink.write(claim, cs.LightState(lightbar_rgb=(1, 2, 3)))

        # A claim from another sink/token is not active here.
        other = cs.MemoryControlSink().claim({'speaker_volume'})
        with self.assertRaises(ValueError):
            sink.write(other, {'speaker_volume': 1})

    def test_valid_flags_derived_and_caller_mismatch_rejected(self):
        sink = cs.MemoryControlSink()
        claim = sink.claim({'speaker_volume'})
        self.assertTrue(sink.write(
            claim, {'speaker_volume': 1}, {'valid_flag0': 0x20}))
        self.assertTrue(sink.write(
            claim, {'speaker_volume': 2}, (0x20, 0, 0)))
        with self.assertRaises(ValueError):
            sink.write(claim, {'speaker_volume': 3},
                       {'valid_flag0': 0x10})
        with self.assertRaises(ValueError):
            sink.write(claim, {'speaker_volume': 3},
                       {'valid_flag0': 0x30})
        with self.assertRaises(ValueError):
            sink.write(claim, {'speaker_volume': 3}, {'bogus': 1})
        self.assertEqual(len(sink.writes), 2)

    def test_failed_write_does_not_mutate_overlay_or_records(self):
        sink = cs.MemoryControlSink()
        claim = sink.claim({'speaker_volume'})
        sink.fail_next_write(error_code='io_fail', message='boom')
        self.assertFalse(sink.write(claim, {'speaker_volume': 9}))
        self.assertEqual(sink.writes, [])
        self.assertEqual(sink.flags, [])
        self.assertEqual(sink.snapshot()['overlay'], {})
        self.assertEqual(sink.failed_writes, 1)
        self.assertEqual(sink.last_error_code, 'io_fail')
        self.assertEqual(sink.last_error_message, 'boom')
        self.assertTrue(sink.write(claim, {'speaker_volume': 9}))
        self.assertEqual(sink.snapshot()['overlay'], {'speaker_volume': 9})
        self.assertEqual(sink.last_error_code, '')

    def test_trigger_payload_write_and_release_only_owned_side(self):
        sink = cs.MemoryControlSink()
        claim = sink.claim({'trigger_left'})
        effect = cs.TriggerPayload.effect_off()
        self.assertTrue(sink.write(claim, {'trigger_left': effect}))
        write = sink.writes[0]
        self.assertEqual(write['valid_flags']['valid_flag0'], 0x08)
        self.assertEqual(write['values']['trigger_left'], effect.payload)
        self.assertTrue(sink.release(claim))
        self.assertEqual(len(sink.writes), 2)
        release = sink.writes[-1]
        self.assertTrue(release['release'])
        self.assertEqual(release['fields'], ['trigger_left'])
        self.assertEqual(release['values'], {
            'trigger_left': effect.payload})
        self.assertEqual(release['valid_flags'], {
            'valid_flag0': 0x08, 'valid_flag1': 0, 'valid_flag2': 0})
        report = release['report']
        self.assertEqual(report[3 + 21:3 + 32], effect.payload)
        self.assertEqual(report[3 + 10:3 + 21], bytes(11))

        # Writing a bare TriggerPayload instance to a single-trigger claim is
        # supported; ambiguous multi-trigger claims reject it.
        claim_r = sink.claim({'trigger_right'})
        self.assertTrue(sink.write(claim_r, effect))
        self.assertEqual(sink.writes[-1]['valid_flags']['valid_flag0'], 0x04)
        both = sink.claim({'trigger_left', 'trigger_right'})
        with self.assertRaises(ValueError):
            sink.write(both, effect)

    def test_led_group_release_and_light_state(self):
        sink = cs.MemoryControlSink()
        state = cs.LightState(
            lightbar_rgb=(1, 2, 3), led_brightness=9, player_leds=7)
        claim = sink.claim({
            'lightbar_rgb', 'led_brightness', 'player_leds'})
        self.assertTrue(sink.write(claim, state))
        write = sink.writes[0]
        self.assertEqual(write['fields'], ['led_brightness', 'lightbar_rgb',
                                           'player_leds'])
        self.assertEqual(write['valid_flags'], {
            'valid_flag0': 0,
            'valid_flag1': (hidproto.VALID_FLAG1_LIGHTBAR_CONTROL
                            | hidproto.VALID_FLAG1_PLAYER_LEDS),
            'valid_flag2': 0,
        })
        self.assertTrue(sink.release(claim))
        self.assertEqual(len(sink.writes), 2)
        release = sink.writes[-1]
        self.assertTrue(release['release'])
        self.assertEqual(release['values'], {})
        self.assertEqual(release['valid_flags'], {
            'valid_flag0': 0,
            'valid_flag1': hidproto.VALID_FLAG1_RELEASE_LEDS,
            'valid_flag2': 0,
        })
        report = release['report']
        self.assertEqual(report[3], 0)
        self.assertEqual(report[4], hidproto.VALID_FLAG1_RELEASE_LEDS)
        self.assertEqual(report[3 + 38], 0)
        # No RGB / brightness values are written (and none are zeroed).
        self.assertEqual(report[3 + 44:3 + 47], bytes(3))
        self.assertEqual(report[3 + 42], 0)
        self.assertEqual(report[3 + 43], 0)

    def test_led_subfield_release_waits_for_last_led_owner(self):
        sink = cs.MemoryControlSink()
        a = sink.claim({'player_leds'})
        b = sink.claim({'lightbar_rgb', 'led_brightness'})
        self.assertTrue(sink.write(a, {'player_leds': 1}))
        self.assertTrue(sink.write(b, cs.LightState(
            lightbar_rgb=(4, 5, 6), led_brightness=7)))
        before = len(sink.writes)
        self.assertTrue(sink.release(a))
        self.assertEqual(len(sink.writes), before)
        self.assertEqual(sink.snapshot()['overlay'].keys(),
                         {'lightbar_rgb', 'led_brightness'})
        self.assertTrue(sink.release(b))
        self.assertEqual(len(sink.writes), before + 1)
        release = sink.writes[-1]
        self.assertEqual(release['valid_flags']['valid_flag1'],
                         hidproto.VALID_FLAG1_RELEASE_LEDS)
        self.assertNotIn('lightbar_rgb', release['values'])
        self.assertNotIn('led_brightness', release['values'])

    def test_speaker_base_seen_restore_and_no_zeroing(self):
        sink = cs.MemoryControlSink()
        sink.observe_base({
            'speaker_volume': 77,
            'headphone_volume': 66,
            'audio_control2': 9,
        })
        claim = sink.claim({
            'speaker_volume', 'headphone_volume', 'audio_control2'})
        self.assertTrue(sink.write(claim, {
            'speaker_volume': 1, 'headphone_volume': 2, 'audio_control2': 3}))
        self.assertTrue(sink.release(claim))
        release = sink.writes[-1]
        self.assertTrue(release['release'])
        self.assertEqual(release['values'], {
            'speaker_volume': 77,
            'headphone_volume': 66,
            'audio_control2': 9,
        })
        self.assertEqual(release['valid_flags'], {
            'valid_flag0': 0x20 | 0x10,
            'valid_flag1': 0x80,
            'valid_flag2': 0,
        })
        self.assertNotIn(0, release['values'].values())
        self.assertEqual(sink.snapshot()['overlay'], {})

        # base_seen=False: release only removes owned overlay, no write.
        sink2 = cs.MemoryControlSink()
        claim2 = sink2.claim({'mic_volume'})
        self.assertTrue(sink2.write(claim2, {'mic_volume': 5}))
        before = len(sink2.writes)
        self.assertTrue(sink2.release(claim2))
        self.assertEqual(len(sink2.writes), before)
        self.assertEqual(sink2.snapshot()['overlay'], {})

        # observe_base honors valid_flags: fields without their flag bit stay
        # unseen and therefore are not restored.
        sink3 = cs.MemoryControlSink()
        sink3.observe_base({'speaker_volume': 33, 'mic_volume': 44},
                           {'valid_flag0': 0x20})
        self.assertTrue(sink3.base_seen['speaker_volume'])
        self.assertFalse(sink3.base_seen['mic_volume'])
        claim3 = sink3.claim({'speaker_volume', 'mic_volume'})
        sink3.write(claim3, {'speaker_volume': 1, 'mic_volume': 2})
        sink3.release(claim3)
        self.assertEqual(sink3.writes[-1]['values'], {
            'speaker_volume': 33})

    def test_release_idempotent_and_release_without_write(self):
        sink = cs.MemoryControlSink()
        claim = sink.claim({'speaker_volume'})
        self.assertTrue(sink.release(claim))
        self.assertEqual(sink.writes, [])
        self.assertTrue(sink.release(claim))
        with self.assertRaises(ValueError):
            sink.write(claim, {'speaker_volume': 1})

        c1 = sink.claim({'trigger_left'})
        c2 = sink.claim({'player_leds'})
        self.assertEqual(sink.release_all(), True)
        self.assertEqual(sink.snapshot()['claims'], [])
        self.assertEqual(sink.release_all(), True)

    def test_memory_sink_failure_injection_and_records(self):
        sink = cs.MemoryControlSink(
            fail_writes=1, fail_releases=1, observability='memory')
        claim = sink.claim({'trigger_left'})
        self.assertFalse(sink.write(claim, {
            'trigger_left': cs.TriggerPayload.effect_off()}))
        self.assertTrue(sink.write(claim, {
            'trigger_left': cs.TriggerPayload.effect_off()}))
        self.assertEqual(len(sink.writes), 1)
        self.assertFalse(sink.release(claim))
        self.assertEqual(len(sink.release_calls), 1)
        self.assertFalse(sink.release_calls[0]['ok'])
        self.assertTrue(sink.release(claim))
        self.assertEqual(len(sink.release_calls), 2)
        self.assertTrue(sink.release_calls[1]['ok'])
        self.assertEqual(len(sink.releases), 1)
        self.assertEqual(len(sink.flags), 2)

    def test_hidraw_sink_is_advisory_and_uses_usb_output_fields(self):
        class FakeLink:
            def __init__(self):
                self.calls = []
                self._closed = False
                self.stop = type('Ev', (), {'is_set': lambda self: False})()

            def send_output(self, **fields):
                self.calls.append(dict(fields))
                return True

        link = FakeLink()
        sink = cs.HidrawControlSink(link)
        self.assertEqual(sink.observability, 'hidraw_advisory')
        self.assertFalse(sink.kernel_observable)
        self.assertFalse(sink.snapshot()['kernel_observable'])
        sink.observe_base({'speaker_volume': 12})
        claim = sink.claim({'speaker_volume'})
        self.assertTrue(sink.write(claim, {'speaker_volume': 12}))
        self.assertEqual(link.calls[0]['valid_flag0'], 0x20)
        self.assertEqual(link.calls[0]['speaker_volume'], 12)
        self.assertTrue(sink.release(claim))
        self.assertEqual(link.calls[1]['valid_flag0'], 0x20)
        self.assertEqual(link.calls[1]['speaker_volume'], 12)
        self.assertEqual(sink.snapshot()['claims'], [])


class CoordinatorTests(unittest.TestCase):
    def test_claim_overlap_rejected_and_tokens_not_reused(self):
        sink = cs.MemoryControlSink()
        coord = cs.ControlCoordinator(sink, mode='enforce')
        claim = coord.claim({'speaker_volume'}, owner='app')
        with self.assertRaises(ValueError):
            coord.claim({'speaker_volume'}, owner='other')
        with self.assertRaises(ValueError):
            coord.claim({'speaker_volume', 'mic_volume'}, owner='app')
        self.assertTrue(coord.release(claim))
        new_claim = coord.claim({'speaker_volume'}, owner='app')
        self.assertNotEqual(new_claim.token, claim.token)
        self.assertNotIn(claim.token, {c.token for c in []})

        other_sink = cs.MemoryControlSink()
        other = cs.ControlCoordinator(other_sink, mode='enforce')
        other_claim = other.claim({'speaker_volume'})
        self.assertNotEqual(other_claim.token, new_claim.token)
        with self.assertRaises(ValueError):
            other.write(new_claim, {'speaker_volume': 1})

    def test_write_validation_and_modes(self):
        sink = cs.MemoryControlSink()
        coord = cs.ControlCoordinator(sink, mode='enforce')
        claim = coord.claim({'speaker_volume', 'player_leds'})
        with self.assertRaises(ValueError):
            coord.write(claim, {'mic_volume': 1})
        with self.assertRaises(ValueError):
            coord.write(claim, {'speaker_volume': 256})
        with self.assertRaises(ValueError):
            coord.write(claim, {'speaker_volume': 1},
                        {'valid_flag0': 0x10})
        with self.assertRaises(ValueError):
            coord.write(claim, {})

        observe = cs.ControlCoordinator(
            cs.MemoryControlSink(), mode='observe')
        c = observe.claim({'speaker_volume'})
        self.assertFalse(observe.write(c, {'speaker_volume': 5}))
        self.assertEqual(observe.sink.writes, [])

        off = cs.ControlCoordinator(cs.MemoryControlSink(), mode='off')
        c = off.claim({'speaker_volume'})
        self.assertFalse(off.write(c, {'speaker_volume': 5}))
        self.assertTrue(off.release(c))
        self.assertEqual(off.sink.writes, [])
        with self.assertRaises(ValueError):
            cs.ControlCoordinator(cs.MemoryControlSink(), mode='bad')

    def test_snapshot_fixed_schema_and_conflicts(self):
        sink = cs.MemoryControlSink()
        coord = cs.ControlCoordinator(sink, mode='observe')
        claim = coord.claim({'speaker_volume', 'player_leds'},
                            owner='engine')
        coord.record_foreign_write_conflicts(['speaker_volume', 'mic_volume'])
        coord.record_foreign_write_conflict('speaker_volume')
        snap = coord.snapshot()
        self.assertEqual(set(snap), {
            'mode', 'claims', 'foreign_write_conflicts',
            'pending_unreleased', 'release_failures'})
        self.assertEqual(snap['mode'], 'observe')
        self.assertEqual(snap['claims'], [{
            'fields': ['player_leds', 'speaker_volume'], 'owner': 'engine'}])
        self.assertEqual(snap['foreign_write_conflicts'], {
            'mic_volume': 1, 'speaker_volume': 2})
        self.assertEqual(snap['pending_unreleased'], [])
        self.assertEqual(snap['release_failures'], [])
        snap['claims'][0]['fields'].append('mutated')
        snap['foreign_write_conflicts']['speaker_volume'] = 99
        self.assertEqual(coord.snapshot()['claims'][0]['fields'],
                         ['player_leds', 'speaker_volume'])
        self.assertEqual(coord.snapshot()['foreign_write_conflicts']
                         ['speaker_volume'], 2)
        with self.assertRaises(ValueError):
            coord.record_foreign_write_conflict('unknown')
        self.assertEqual(claim.owner, 'engine')

    def test_release_all_retries_first_failure_then_succeeds(self):
        sink = cs.MemoryControlSink(fail_releases=1)
        coord = cs.ControlCoordinator(
            sink, mode='enforce', sleep=lambda delay: None)
        claim = coord.claim({'trigger_left'})
        coord.write(claim, {'trigger_left': cs.TriggerPayload.effect_off()})
        report = coord.release_all(max_attempts=2, retry_delay_ms=0)
        self.assertEqual(report.succeeded, 1)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.attempts, 2)
        self.assertTrue(report.ok)
        self.assertTrue(report)
        snap = coord.snapshot()
        self.assertEqual(snap['claims'], [])
        self.assertEqual(snap['pending_unreleased'], [])
        self.assertEqual(snap['release_failures'], [])
        self.assertEqual(len(sink.releases), 1)
        self.assertEqual(len(sink.release_calls), 2)

    def test_release_all_both_failures_keeps_pending_and_report(self):
        sink = cs.MemoryControlSink(fail_releases=2)
        coord = cs.ControlCoordinator(
            sink, mode='enforce', sleep=lambda delay: None)
        claim = coord.claim({'trigger_left'}, owner='app')
        coord.write(claim, {'trigger_left': cs.TriggerPayload.effect_off()})
        report = coord.release_all(max_attempts=2, retry_delay_ms=0)
        self.assertEqual(report.succeeded, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.attempts, 2)
        self.assertFalse(report.ok)
        self.assertFalse(report)
        snap = coord.snapshot()
        self.assertEqual(snap['claims'], [{
            'fields': ['trigger_left'], 'owner': 'app'}])
        self.assertEqual(snap['pending_unreleased'], [{
            'fields': ['trigger_left'], 'owner': 'app'}])
        self.assertEqual(len(snap['release_failures']), 1)
        failure = snap['release_failures'][0]
        self.assertEqual(set(failure), {
            'fields', 'attempts', 'error_code', 'error_message',
            'last_attempt_monotonic'})
        self.assertEqual(failure['fields'], ['trigger_left'])
        self.assertEqual(failure['attempts'], 2)
        self.assertEqual(failure['error_code'], 'injected_release_failure')
        self.assertEqual(failure['error_message'],
                         'injected control release failure')
        self.assertIsInstance(failure['last_attempt_monotonic'], float)

        # Manual retry succeeds once the injected failures are exhausted.
        report2 = coord.release_pending(max_attempts=2, retry_delay_ms=0)
        self.assertEqual(report2.succeeded, 1)
        self.assertEqual(report2.failed, 0)
        snap2 = coord.snapshot()
        self.assertEqual(snap2['claims'], [])
        self.assertEqual(snap2['pending_unreleased'], [])
        self.assertEqual(snap2['release_failures'], [])

    def test_release_pending_closed_sink_rejects(self):
        sink = cs.MemoryControlSink()
        coord = cs.ControlCoordinator(
            sink, mode='enforce', sleep=lambda delay: None)
        claim = coord.claim({'speaker_volume'})
        coord.write(claim, {'speaker_volume': 5})
        sink.close()
        report = coord.release_pending(max_attempts=1, retry_delay_ms=0)
        self.assertEqual(report.succeeded, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.attempts, 1)
        snap = coord.snapshot()
        self.assertEqual(len(snap['pending_unreleased']), 1)
        self.assertEqual(snap['release_failures'][0]['error_code'], 'closed')
        self.assertFalse(coord.write(claim, {'speaker_volume': 6}))

    def test_release_failure_message_sanitized_and_truncated(self):
        sink = cs.MemoryControlSink()
        coord = cs.ControlCoordinator(
            sink, mode='enforce', sleep=lambda delay: None)
        claim = coord.claim({'trigger_left'})
        long_msg = ('failed on d4:2f:4b:5c:48:3f /dev/hidraw0 '
                    + 'x' * 400)
        sink.fail_next_release(
            error_code='io error; raw', message=long_msg)
        self.assertFalse(coord.release(claim))
        failure = coord.snapshot()['release_failures'][0]
        self.assertLessEqual(len(failure['error_message']),
                             cs.MAX_ERROR_MESSAGE_LEN)
        self.assertNotIn('d4:2f:4b:5c:48:3f', failure['error_message'])
        self.assertNotIn('/dev/hidraw0', failure['error_message'])
        self.assertIn('<redacted>', failure['error_message'])
        self.assertIn('<device>', failure['error_message'])
        self.assertNotIn(';', failure['error_code'])
        self.assertNotIn(' ', failure['error_code'])

    def test_multiple_claims_release_continues_after_failure(self):
        sink = cs.MemoryControlSink()
        coord = cs.ControlCoordinator(
            sink, mode='enforce', sleep=lambda delay: None)
        c1 = coord.claim({'trigger_left'})
        c2 = coord.claim({'trigger_right'})
        c3 = coord.claim({'speaker_volume'})
        coord.write(c1, {'trigger_left': cs.TriggerPayload.effect_off()})
        coord.write(c2, {'trigger_right': cs.TriggerPayload.effect_off()})
        coord.write(c3, {'speaker_volume': 1})
        sink.fail_next_release(2)  # c1 fails both attempts; c2/c3 then ok
        report = coord.release_all(max_attempts=2, retry_delay_ms=0)
        self.assertEqual(report.succeeded, 2)
        self.assertEqual(report.failed, 1)
        snap = coord.snapshot()
        self.assertEqual(len(snap['claims']), 1)
        self.assertEqual(snap['claims'][0]['fields'], ['trigger_left'])
        self.assertEqual(len(snap['pending_unreleased']), 1)
        # c2 and c3 were still released despite c1's failure.
        self.assertTrue(sink.release_calls[-1]['ok'])


if __name__ == '__main__':
    unittest.main()
