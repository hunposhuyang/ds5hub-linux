"""Lifecycle tests for enforce-mode control release on stop_all (ADR-0013)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5 import control_sink as cs  # noqa: E402
from ds5 import hidproto, triggers  # noqa: E402
from ds5.bridge import BridgeBackend  # noqa: E402
from ds5.btmic import mic_control_report  # noqa: E402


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


class FakeMic:
    def __init__(self):
        self.reset_calls = 0
        self.close_calls = 0

    def reset(self):
        self.reset_calls += 1

    def close(self):
        self.close_calls += 1


def _backend(mode='enforce', bt=None):
    bt = bt or FakeBt()
    backend = BridgeBackend(bt, control_arbiter_mode=mode)
    backend.mic = FakeMic()
    return backend, bt


def _trigger_off_report(raw):
    return (len(raw) == 78 and raw[0] == hidproto.BT_OUTPUT_ID
            and (raw[3] & 0x0C) == 0x0C
            and bytes(raw[3 + 10:3 + 21]) == triggers.effect_off()
            and bytes(raw[3 + 21:3 + 32]) == triggers.effect_off())


def _mic_off_reports(writes):
    return [w for w in writes
            if len(w) == 142 and w[0] == 0x32 and not (w[4] & 0x01)]


class EnforceReleaseLifecycleTests(unittest.TestCase):
    def test_stop_release_first_fails_second_succeeds(self):
        backend, bt = _backend('enforce')
        coord = backend.control_coordinator
        claim = coord.claim({'trigger_left'})
        effect = cs.TriggerPayload.effect_off()
        self.assertTrue(coord.write(claim, {'trigger_left': effect}))
        before_release = len(bt.writes)
        calls = {'n': 0}

        def fail_first_release(raw):
            if (len(raw) == 78 and raw[0] == hidproto.BT_OUTPUT_ID
                    and (raw[3] & 0x08) and calls['n'] == 0):
                calls['n'] += 1
                return 'first release write failed'
            return None

        bt.fail_rule = fail_first_release
        backend.stop_all()

        self.assertTrue(backend.stop.is_set())
        self.assertTrue(backend._cleanup_done)
        self.assertTrue(backend._resources_closed)
        self.assertEqual(calls['n'], 1)
        self.assertGreaterEqual(len(bt.writes), before_release + 2)
        release_writes = [
            w for w in bt.writes[before_release:]
            if len(w) == 78 and w[0] == 0x31]
        self.assertEqual(len(release_writes), 1)
        release = release_writes[0]
        self.assertEqual(release[3], 0x08)  # left trigger only
        self.assertEqual(release[3 + 21:3 + 32], effect.payload)
        self.assertEqual(release[3 + 10:3 + 21], bytes(11))
        # Old unconditional two-sided trigger off is skipped in enforce.
        self.assertFalse(any(_trigger_off_report(w) for w in bt.writes))
        self.assertTrue(_mic_off_reports(bt.writes))
        snap = backend.control_snapshot()
        self.assertEqual(snap['claims'], [])
        self.assertEqual(snap['pending_unreleased'], [])
        self.assertEqual(snap['release_failures'], [])

    def test_two_release_failures_still_cleanup_and_report_pending(self):
        backend, bt = _backend('enforce')
        coord = backend.control_coordinator
        claim = coord.claim({'trigger_left'})
        effect = cs.TriggerPayload.effect_off()
        app_payload = bytes(range(11))
        coord.write(claim, {'trigger_left': app_payload})
        bt.fail_rule = lambda raw: (
            'always fail release'
            if (len(raw) == 78 and raw[0] == hidproto.BT_OUTPUT_ID
                and (raw[3] & 0x08)) else None)
        backend.stop_all()

        self.assertTrue(backend._cleanup_done)
        self.assertTrue(backend._resources_closed)
        self.assertTrue(_mic_off_reports(bt.writes))
        self.assertFalse(any(_trigger_off_report(w) for w in bt.writes))
        release_attempts = [
            w for w in bt.attempts
            if len(w) == 78 and w[0] == 0x31 and (w[3] & 0x08)
            and bytes(w[3 + 21:3 + 32]) == triggers.effect_off()]
        self.assertEqual(len(release_attempts), 2)
        snap = backend.control_snapshot()
        self.assertEqual(snap['mode'], 'enforce')
        self.assertEqual(snap['claims'], [{
            'fields': ['trigger_left'], 'owner': 'app'}])
        self.assertEqual(snap['pending_unreleased'], [{
            'fields': ['trigger_left'], 'owner': 'app'}])
        self.assertEqual(len(snap['release_failures']), 1)
        failure = snap['release_failures'][0]
        self.assertEqual(failure['fields'], ['trigger_left'])
        self.assertEqual(failure['attempts'], 2)
        self.assertTrue(failure['error_code'])
        self.assertIn('BT write failed', failure['error_message'])
        self.assertIsInstance(failure['last_attempt_monotonic'], float)

        # _finish_close happened: control_write and release_pending reject.
        self.assertFalse(backend.control_write(claim, {
            'trigger_left': effect}))
        attempts_before = len(bt.attempts)
        report = coord.release_pending(max_attempts=1, retry_delay_ms=0)
        self.assertEqual(report.succeeded, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(len(bt.attempts), attempts_before)
        snap2 = backend.control_snapshot()
        self.assertEqual(len(snap2['pending_unreleased']), 1)
        self.assertTrue(snap2['release_failures'])

        # Repeated stop_all does not retry release or write again.
        writes_before = len(bt.writes)
        attempts_before = len(bt.attempts)
        backend.stop_all()
        backend.stop_all()
        self.assertEqual(len(bt.writes), writes_before)
        self.assertEqual(len(bt.attempts), attempts_before)
        self.assertEqual(backend.control_snapshot()['claims'], snap2['claims'])

    def test_no_claims_release_is_zero_write_and_skips_old_trigger_off(self):
        backend, bt = _backend('enforce')
        report = backend.control_coordinator.release_all(
            max_attempts=2, retry_delay_ms=0)
        self.assertEqual(report.succeeded, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.attempts, 0)
        self.assertEqual(bt.attempts, [])

        backend.stop_all()
        # Only legacy mic cleanup remains; no 0x31 trigger-off report.
        self.assertTrue(_mic_off_reports(bt.writes))
        self.assertFalse([w for w in bt.writes if w[0] == 0x31])
        self.assertFalse(backend.control_snapshot()['pending_unreleased'])

    def test_off_and_observe_stop_keep_legacy_mic_and_both_triggers_off(self):
        results = {}
        for mode in ('off', 'observe'):
            with self.subTest(mode=mode):
                backend, bt = _backend(mode)
                if mode == 'observe':
                    self.assertIsNotNone(backend.control_coordinator)
                    # Claiming without writing does not change observe output.
                    backend.control_coordinator.claim({'trigger_left'})
                else:
                    self.assertIsNone(backend.control_coordinator)
                    self.assertEqual(backend._control_overlay, {})
                backend.stop_all()
                backend.stop_all()
                self.assertEqual(len(bt.attempts), 2)
                mic_off, trigger_off = bt.writes
                self.assertEqual(
                    mic_off, bytes(mic_control_report(0, False)))
                off = triggers.effect_off()
                self.assertEqual(
                    trigger_off,
                    bytes(hidproto.bt_output(
                        1, right_effect=off, left_effect=off)))
                self.assertTrue(_mic_off_reports(bt.writes))
                self.assertTrue(_trigger_off_report(trigger_off))
                results[mode] = bt.writes
        self.assertEqual(results['off'], results['observe'])

    def test_bridge_first_then_engine_release_is_zero_write(self):
        backend, bt = _backend('enforce')
        coord = backend.control_coordinator
        claim = coord.claim({'player_leds'})
        coord.write(claim, {'player_leds': 3})
        backend.stop_all()  # Bridge stops first and releases all claims.
        after_stop = len(bt.writes)
        self.assertFalse(any(w[0] == 0x31 and w[3] == 0x0C
                             for w in bt.writes))
        rel = [w for w in bt.writes if len(w) == 78 and w[0] == 0x31]
        self.assertEqual(len(rel), 2)  # app write + LED release
        self.assertEqual(rel[-1][4], hidproto.VALID_FLAG1_RELEASE_LEDS)
        # Engine later calls _close_link -> coordinator.release_all(): no claims.
        report = coord.release_all(max_attempts=2, retry_delay_ms=0)
        self.assertEqual(report.attempts, 0)
        self.assertEqual(report.succeeded, 0)
        self.assertEqual(len(bt.writes), after_stop)

    def test_engine_first_release_then_bridge_stop_does_not_repeat(self):
        backend, bt = _backend('enforce')
        coord = backend.control_coordinator
        claim = coord.claim({'trigger_right'})
        effect = cs.TriggerPayload.effect_off()
        coord.write(claim, {'trigger_right': effect})
        report = coord.release_all(max_attempts=2, retry_delay_ms=0)
        self.assertEqual(report.succeeded, 1)
        self.assertEqual(report.failed, 0)
        writes_after_engine = len(bt.writes)
        self.assertEqual(bt.writes[-1][0], 0x31)
        self.assertEqual(bt.writes[-1][3], 0x04)
        backend.stop_all()
        new_writes = bt.writes[writes_after_engine:]
        self.assertTrue(new_writes)
        self.assertTrue(all(w[0] == 0x32 for w in new_writes))
        self.assertFalse(any(_trigger_off_report(w) for w in bt.writes))
        self.assertEqual(backend.control_snapshot()['claims'], [])

    def test_default_off_stop_golden_sequence_and_snapshot(self):
        backend, bt = _backend('off')
        self.assertEqual(backend.control_arbiter_mode, 'off')
        self.assertIsNone(backend.control_coordinator)
        self.assertEqual(set(backend.control_snapshot()), {
            'mode', 'claims', 'foreign_write_conflicts',
            'pending_unreleased', 'release_failures'})
        snap = backend.control_snapshot()
        self.assertEqual(snap, {
            'mode': 'off',
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        })
        backend.stop_all()
        self.assertEqual(len(bt.attempts), 2)
        off = triggers.effect_off()
        self.assertEqual(bt.attempts[0], bytes(mic_control_report(0, False)))
        self.assertEqual(
            bt.attempts[1],
            bytes(hidproto.bt_output(
                1, right_effect=off, left_effect=off)))


if __name__ == '__main__':
    unittest.main()
