"""ControlSession deep-module tests (ADR-0013 ownership contract)."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import control_sink as cs  # noqa: E402
from ds5 import control_tasks  # noqa: E402
from ds5 import hidproto, triggers  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.control_session import (  # noqa: E402
    BridgeControlAdapter,
    CONTROL_SNAPSHOT_KEYS,
    CONTROL_TASK_COUNTER_KEYS,
    CONTROL_TASK_STATUS_KEYS,
    ControlSession,
    ObservedLink,
    SPEAKER_CLAIM_FIELDS,
    UsbHidrawControlAdapter,
    default_control_snapshot,
    default_control_task_status,
)
from ds5.engine import Engine, ObservedLink as EngineObservedLink  # noqa: E402

TASK_RESULT_KEYS = ('ok', 'task_id', 'error', 'message')


class FakeConfigPort:
    def __init__(self, values=None, *, sanitize_error=False):
        self.values = dict(values or {})
        self.sanitize_error = bool(sanitize_error)
        self.get_calls = 0

    def get(self, key, default=None):
        self.get_calls += 1
        return self.values.get(key, default)

    def sanitize(self, key, value):
        if self.sanitize_error:
            raise RuntimeError('sanitize boom')
        if key == 'control_arbiter_mode' and value not in (
                'off', 'observe', 'enforce'):
            return 'off'
        return value


def _speaker_config(mode='off', **overrides):
    values = {
        'speaker_enabled': True,
        'speaker_volume': 70,
        'speaker_preamp': 6,
        'speaker_output': '扬声器',
        'control_arbiter_mode': mode,
    }
    values.update(overrides)
    return FakeConfigPort(values)


class FakeLink:
    def __init__(self, *, virtual=False, result=True, log=None):
        self.dev = types.SimpleNamespace(
            path='/dev/hidraw0', bus='usb', virtual=bool(virtual))
        self.stop = threading.Event()
        self.error = None
        self.battery = None
        self.result = result
        self.sent = []
        self.writes = []
        self.log = log if log is not None else []
        self.closed = 0

    def send_output(self, **fields):
        self.log.append(('send', dict(fields)))
        self.sent.append(dict(fields))
        return self.result

    def write(self, data):
        self.writes.append(bytes(data))
        return True

    def close(self):
        self.closed += 1
        self.stop.set()


class FakeCoordinator:
    mode = 'enforce'

    def __init__(self, *, mode='enforce', label='coord', log=None):
        self.mode = mode
        self.label = label
        self.log = log if log is not None else []
        self.claims = []
        self.writes = []
        self.releases = []
        self.release_all_calls = []
        self.fail_claim = False
        self.fail_writes = 0
        self.release_all_result = cs.ReleaseReport(
            succeeded=0, failed=0, attempts=0)
        self.release_all_error = None
        self.snapshot_result = None
        self.snapshot_error = None
        self._next_token = 0

    def claim(self, fields, owner='app'):
        self.log.append((f'{self.label}:claim', tuple(fields)))
        if self.fail_claim:
            raise RuntimeError('claim failed')
        self._next_token += 1
        claim = cs.ControlClaim(
            token=self._next_token, fields=fields, owner=owner)
        self.claims.append(claim)
        return claim

    def write(self, claim, values, valid_flags=None):
        self.log.append((f'{self.label}:write', sorted(values)))
        if self.fail_writes > 0:
            self.fail_writes -= 1
            return False
        self.writes.append((claim, dict(values)))
        return True

    def release(self, claim):
        fields = sorted(getattr(claim, 'fields', ()))
        self.log.append((f'{self.label}:release', fields))
        self.releases.append(claim)
        if claim in self.claims:
            self.claims.remove(claim)
        return True

    def release_all(self, max_attempts=2, retry_delay_ms=5):
        self.log.append(
            (f'{self.label}:release_all', max_attempts, retry_delay_ms))
        self.release_all_calls.append((max_attempts, retry_delay_ms))
        if self.release_all_error is not None:
            raise self.release_all_error
        return self.release_all_result

    def snapshot(self):
        if self.snapshot_error is not None:
            raise self.snapshot_error
        if self.snapshot_result is not None:
            return dict(self.snapshot_result)
        return {
            'mode': self.mode,
            'claims': [
                {'fields': sorted(c.fields), 'owner': c.owner}
                for c in self.claims
            ],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        }

    def claim_active(self, claim):
        return claim in self.claims


class FakeBridgePort:
    def __init__(self, *, coordinator=None, snapshot=None, log=None):
        self._coordinator = coordinator
        self._snapshot = snapshot
        self.log = log if log is not None else []
        self.notes = []
        self.note_error = None

    def coordinator(self):
        return self._coordinator

    def snapshot(self):
        return self._snapshot

    def note_app_control_write(self, fields, values, valid_flags):
        self.log.append(('bridge_note', list(fields)))
        if self.note_error is not None:
            raise self.note_error
        self.notes.append((list(fields), dict(values), dict(valid_flags)))
        return None


class FakeScheduler:
    def __init__(self, coordinator, clock, log, *,
                 fail_shutdown=False):
        self.coordinator = coordinator
        self.clock = clock
        self.log = log
        self.fail_shutdown = fail_shutdown
        self.shutdown_calls = 0
        self.cancel_all_calls = 0
        self.tick_calls = 0
        self.snapshot_payload = {
            'enabled': True,
            'mode': 'enforce',
            'active_tasks': [],
            'pending_release': [],
            'errors': 0,
            'last_error_code': '',
            'counters': {key: 0 for key in CONTROL_TASK_COUNTER_KEYS},
        }
        self.snapshot_error = None
        self.tick_error = None

    def start(self, spec):
        return control_tasks.TaskStartResult(ok=True, task_id=spec.task_id)

    def cancel(self, task_id):
        return False

    def cancel_all(self):
        self.cancel_all_calls += 1
        self.log.append(('scheduler_cancel_all',))

    def shutdown(self):
        self.shutdown_calls += 1
        self.log.append(('scheduler_shutdown',))
        if self.fail_shutdown:
            raise RuntimeError('shutdown boom')

    def tick(self):
        self.tick_calls += 1
        self.log.append(('scheduler_tick',))
        if self.tick_error is not None:
            raise self.tick_error

    def snapshot(self):
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return dict(self.snapshot_payload)


def _session(mode='off', *, bridge_port=None, log=None, scheduler_factory=None,
             usb_factory=None, link=None, error_sink=None, **overrides):
    config = _speaker_config(mode, **overrides)
    status = {}
    if usb_factory is None:
        usb_factory = lambda link_obj: FakeCoordinator(  # noqa: E731
            label='usb', log=log)
    session = ControlSession(
        config_port=config,
        status_sink=status,
        error_sink=error_sink,
        clock=lambda: 100.0,
        link_provider=lambda: link,
        bridge_port_provider=lambda: bridge_port,
        usb_coordinator_factory=usb_factory,
        scheduler_factory=scheduler_factory,
    )
    return session, config, status


def _spec(task_id, fields, steps, duration_ms=100):
    return control_tasks.ControlTaskSpec(
        task_id=task_id,
        fields=tuple(fields),
        steps=tuple(
            control_tasks.TaskStep(at, values) for at, values in steps),
        duration_ms=duration_ms,
    )


class SnapshotDefaultsTests(unittest.TestCase):
    def test_control_snapshot_default_schema_order_and_independent_copies(self):
        snap = default_control_snapshot()
        self.assertEqual(tuple(snap.keys()), CONTROL_SNAPSHOT_KEYS)
        self.assertEqual(snap, {
            'mode': 'off',
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        })
        self.assertEqual(default_control_snapshot('observe')['mode'], 'observe')
        self.assertEqual(default_control_snapshot('invalid')['mode'], 'off')
        snap['claims'].append({'fields': ['speaker_volume']})
        snap['foreign_write_conflicts']['speaker_volume'] = 1
        fresh = default_control_snapshot()
        self.assertEqual(fresh['claims'], [])
        self.assertEqual(fresh['foreign_write_conflicts'], {})
        self.assertIsNot(fresh, snap)

    def test_task_status_default_schema_order_and_independent_copies(self):
        status = default_control_task_status()
        self.assertEqual(tuple(status.keys()), CONTROL_TASK_STATUS_KEYS)
        self.assertEqual(tuple(status['counters'].keys()),
                         CONTROL_TASK_COUNTER_KEYS)
        self.assertIs(status['available'], False)
        self.assertIs(status['enabled'], False)
        self.assertEqual(status['mode'], 'off')
        self.assertEqual(status['active_tasks'], [])
        self.assertEqual(status['pending_release'], [])
        self.assertEqual(status['errors'], 0)
        self.assertEqual(status['last_error_code'], '')
        self.assertEqual(status['counters'], {
            key: 0 for key in CONTROL_TASK_COUNTER_KEYS})
        self.assertEqual(
            default_control_task_status('observe')['mode'], 'observe')
        self.assertEqual(
            default_control_task_status('bad')['mode'], 'off')
        status['counters']['started'] = 9
        status['active_tasks'].append({'task_id': 'leak'})
        fresh = default_control_task_status()
        self.assertEqual(fresh['counters']['started'], 0)
        self.assertEqual(fresh['active_tasks'], [])


class ObserveModeVisibilityTests(unittest.TestCase):
    def test_default_off_and_session_mode_snapshot_without_coordinator(self):
        session, _cfg, _status = _session('off')
        self.assertEqual(session.mode(), 'off')
        self.assertEqual(session.control_status(), {
            'mode': 'off',
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        })
        for mode in ('observe', 'enforce'):
            with self.subTest(mode=mode):
                session, _cfg, _status = _session(mode)
                snap = session.control_status()
                self.assertEqual(tuple(snap.keys()), CONTROL_SNAPSHOT_KEYS)
                self.assertEqual(snap['mode'], mode)
                self.assertEqual(snap['claims'], [])
                self.assertEqual(snap['pending_unreleased'], [])
                self.assertEqual(session.control_snapshot(), snap)
                status = session.control_task_status()
                self.assertEqual(tuple(status.keys()), CONTROL_TASK_STATUS_KEYS)
                self.assertEqual(status['mode'], mode)
                self.assertIs(status['available'], False)
                self.assertEqual(status['counters'], {
                    key: 0 for key in CONTROL_TASK_COUNTER_KEYS})

    def test_invalid_or_raising_config_defaults_to_off(self):
        session, _cfg, _status = _session('bogus')
        self.assertEqual(session.mode(), 'off')
        self.assertEqual(session.control_status()['mode'], 'off')
        config = FakeConfigPort(
            {'control_arbiter_mode': 'observe'}, sanitize_error=True)
        session = ControlSession(config_port=config)
        self.assertEqual(session.mode(), 'off')
        self.assertEqual(session.control_status()['mode'], 'off')

    def test_coordinator_and_bridge_snapshot_precedence_and_failures(self):
        log = []
        usb = FakeCoordinator(mode='enforce', label='usb', log=log)
        usb.snapshot_result = {
            'mode': 'enforce',
            'claims': [{'fields': ['speaker_volume'], 'owner': 'app'}],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        }
        bridge_port = FakeBridgePort(snapshot={
            'mode': 'observe',
            'claims': [],
            'foreign_write_conflicts': {'mic_volume': 2},
            'pending_unreleased': [],
            'release_failures': [],
        })
        session, _cfg, _status = _session(
            'enforce', bridge_port=bridge_port)
        session.install_usb_coordinator(usb)
        self.assertIs(session.current_coordinator(), usb)
        self.assertEqual(session.control_status()['claims'], [{
            'fields': ['speaker_volume'], 'owner': 'app'}])
        bridge_port._coordinator = FakeCoordinator(
            mode='enforce', label='bridge', log=log)
        session.install_usb_coordinator(None)
        self.assertIs(session.current_coordinator(), bridge_port._coordinator)
        self.assertEqual(session.control_status()['mode'], 'enforce')
        bridge_port._coordinator = None
        self.assertEqual(session.control_status()['mode'], 'observe')
        self.assertEqual(
            session.control_status()['foreign_write_conflicts'],
            {'mic_volume': 2})

        # Coordinator snapshot failures degrade to fixed defaults with the
        # current session mode instead of hard-coding off.
        bad = FakeCoordinator(label='bad', log=log)
        bad.snapshot_error = RuntimeError('snapshot boom')
        session, _cfg, _status = _session('observe')
        session.install_usb_coordinator(bad)
        snap = session.control_status()
        self.assertEqual(snap, default_control_snapshot('observe'))
        bad.snapshot_result = ['not', 'a', 'mapping']
        self.assertEqual(session.control_status(),
                         default_control_snapshot('observe'))

        class RaisingBridge:
            def control_snapshot(self):
                raise RuntimeError('bridge boom')

        session, _cfg, _status = _session('observe')
        session._bound_bridge_port = RaisingBridge()
        self.assertEqual(session.control_status(),
                         default_control_snapshot('observe'))


class AdapterPortTests(unittest.TestCase):
    def test_usb_hidraw_adapter_builds_enforce_coordinator(self):
        link = FakeLink()
        coordinator = UsbHidrawControlAdapter().create(link)
        self.assertIsInstance(coordinator, cs.ControlCoordinator)
        self.assertEqual(coordinator.mode, 'enforce')
        self.assertIsInstance(coordinator.sink, cs.HidrawControlSink)
        self.assertIs(coordinator.sink.link, link)
        self.assertIs(UsbHidrawControlAdapter()(link).__class__,
                      cs.ControlCoordinator)

    def test_begin_session_usb_adapter_only_enforce_and_nonvirtual(self):
        created = []

        def factory(link):
            created.append(link)
            return cs.ControlCoordinator(
                cs.HidrawControlSink(link), mode='enforce')

        for mode, virtual, expect in (
                ('enforce', False, True),
                ('enforce', True, False),
                ('observe', False, False),
                ('off', False, False)):
            with self.subTest(mode=mode, virtual=virtual):
                created.clear()
                session, _cfg, status = _session(
                    mode, usb_factory=factory)
                link = FakeLink(virtual=virtual)
                dev = link.dev
                session.begin_device_session(link, dev)
                if expect:
                    self.assertEqual(created, [link])
                    self.assertIsInstance(
                        session.usb_coordinator, cs.ControlCoordinator)
                    self.assertEqual(session.usb_coordinator.mode, 'enforce')
                else:
                    self.assertEqual(created, [])
                    self.assertIsNone(session.usb_coordinator)
                self.assertIsNone(status['control_error'])

        session, _cfg, _status = _session(
            'enforce',
            usb_factory=lambda link: (_ for _ in ()).throw(
                RuntimeError('factory boom')))
        session.begin_device_session(FakeLink(), FakeLink().dev)
        self.assertIsNone(session.usb_coordinator)

    def test_bridge_adapter_wraps_bridge_surface(self):
        coordinator = FakeCoordinator(label='bt')
        notes = []

        class Bridge:
            control_coordinator = coordinator

            def control_snapshot(self):
                return {
                    'mode': 'observe',
                    'claims': [],
                    'foreign_write_conflicts': {},
                    'pending_unreleased': [],
                    'release_failures': [],
                }

            def note_app_control_write(self, fields, values, valid_flags):
                notes.append((list(fields), dict(values), dict(valid_flags)))
                return 'noted'

        adapter = BridgeControlAdapter(Bridge())
        self.assertIs(adapter.coordinator(), coordinator)
        self.assertEqual(adapter.snapshot()['mode'], 'observe')
        self.assertEqual(adapter.note_app_control_write(
            ['speaker_volume'], {'speaker_volume': 7},
            {'valid_flag0': 0x20}), 'noted')
        self.assertEqual(notes, [(
            ['speaker_volume'], {'speaker_volume': 7},
            {'valid_flag0': 0x20})])

        class FallbackBridge:
            def control_snapshot(self):
                raise RuntimeError('snapshot boom')

            def control_status(self):
                return {
                    'mode': 'enforce',
                    'claims': [],
                    'foreign_write_conflicts': {},
                    'pending_unreleased': [],
                    'release_failures': [],
                }

        self.assertEqual(
            BridgeControlAdapter(FallbackBridge()).snapshot()['mode'],
            'enforce')

        class BadBridge:
            @property
            def control_coordinator(self):
                raise RuntimeError('coordinator boom')

            control_snapshot = None

            def note_app_control_write(self, *args):
                raise RuntimeError('note boom')

        bad = BridgeControlAdapter(BadBridge())
        self.assertIsNone(bad.coordinator())
        self.assertIsNone(bad.snapshot())
        self.assertIsNone(bad.note_app_control_write([], {}, {}))

        current = {'bridge': Bridge()}
        dynamic = BridgeControlAdapter(
            bridge_provider=lambda: current['bridge'])
        self.assertIs(dynamic.coordinator(), coordinator)
        replacement = types.SimpleNamespace(
            control_coordinator=None,
            control_status=lambda: {
                'mode': 'off',
                'claims': [],
                'foreign_write_conflicts': {},
                'pending_unreleased': [],
                'release_failures': [],
            })
        current['bridge'] = replacement
        self.assertIsNone(dynamic.coordinator())
        self.assertEqual(dynamic.snapshot()['mode'], 'off')

    def test_begin_session_bound_and_provider_bridge_ports(self):
        log = []
        provider_coord = FakeCoordinator(label='provider', log=log)
        provider_port = FakeBridgePort(coordinator=provider_coord)
        session, _cfg, _status = _session(
            'enforce', bridge_port=provider_port)
        link = FakeLink(virtual=True)
        session.begin_device_session(link, link.dev)
        self.assertIs(session.current_coordinator(), provider_coord)
        bound_coord = FakeCoordinator(label='bound', log=log)
        bound_port = FakeBridgePort(coordinator=bound_coord)
        link2 = FakeLink(virtual=True)
        session.begin_device_session(link2, link2.dev, bound_port)
        self.assertIs(session.current_coordinator(), bound_coord)
        self.assertIsNone(session.usb_coordinator)
        session.on_app_intent(
            {'speaker_volume'}, {'speaker_volume': 9},
            {'valid_flag0': 0x20}, virtual=True)
        self.assertEqual(bound_port.notes, [(
            ['speaker_volume'], {'speaker_volume': 9},
            {'valid_flag0': 0x20})])
        self.assertEqual(provider_port.notes, [])
        session.reset()
        self.assertIs(session.current_coordinator(), provider_coord)
        self.assertEqual(session.observed_intent_snapshot(), {})


class SpeakerClaimTests(unittest.TestCase):
    def test_default_and_observe_paths_use_legacy_send_with_signature_cache(self):
        for mode in ('off', 'observe'):
            with self.subTest(mode=mode):
                link = FakeLink()
                session, _cfg, _status = _session(mode, link=link)
                session.apply_speaker()
                self.assertEqual(len(link.sent), 1)
                fields = link.sent[0]
                self.assertEqual(fields['headphone_volume'], 89)
                self.assertEqual(fields['speaker_volume'], 70)
                self.assertEqual(fields['audio_control'], 3 << 4)
                self.assertEqual(fields['audio_control2'], 6)
                self.assertEqual(
                    session.speaker_sig, tuple(sorted(fields.items())))
                session.apply_speaker()
                self.assertEqual(len(link.sent), 1)
                self.assertIsNone(session.current_coordinator())

    def test_speaker_fields_bounds_and_corrupted_values(self):
        session, _cfg, _status = _session(
            'off', speaker_enabled=False, speaker_volume=100,
            speaker_preamp=7)
        fields = session.speaker_fields()
        self.assertEqual(fields['speaker_volume'], 0)
        self.assertEqual(fields['headphone_volume'], 0)
        self.assertEqual(fields['audio_control'], 3 << 4)
        self.assertEqual(fields['audio_control2'], 7)
        session, _cfg, _status = _session(
            'off', speaker_output='耳机', speaker_volume=100,
            speaker_preamp=7)
        fields = session.speaker_fields()
        self.assertEqual(fields['speaker_volume'], 100)
        self.assertEqual(fields['headphone_volume'], 0x7F)
        self.assertEqual(fields['audio_control'], 0)
        self.assertEqual(fields['audio_control2'], 7)
        for bad in (None, 'loud', float('nan'), float('inf'), [], True,
                    10 ** 400):
            with self.subTest(bad=bad):
                session, _cfg, _status = _session(
                    'off', speaker_volume=bad, speaker_preamp=bad)
                fields = session.speaker_fields()
                self.assertEqual(fields['speaker_volume'], 70)
                self.assertEqual(fields['headphone_volume'], 89)
                self.assertEqual(fields['audio_control2'], 6)

    def test_enforce_claim_write_cache_and_coordinator_migration(self):
        log = []
        coord_a = FakeCoordinator(label='a', log=log)
        coord_b = FakeCoordinator(label='b', log=log)
        session, _cfg, _status = _session(
            'enforce', log=log)
        session.install_usb_coordinator(coord_a)
        session.apply_speaker()
        self.assertEqual(len(coord_a.claims), 1)
        self.assertEqual(coord_a.claims[0].fields,
                         frozenset(SPEAKER_CLAIM_FIELDS))
        self.assertEqual(sorted(coord_a.claims[0].fields),
                         sorted(SPEAKER_CLAIM_FIELDS))
        self.assertEqual(len(coord_a.writes), 1)
        self.assertEqual(coord_a.writes[0][1], {
            'headphone_volume': 89,
            'speaker_volume': 70,
            'audio_control': 3 << 4,
            'audio_control2': 6,
        })
        self.assertIs(session.speaker_claim, coord_a.claims[0])
        self.assertIs(session.speaker_claim_coordinator, coord_a)
        session.apply_speaker()
        self.assertEqual(len(coord_a.writes), 1)

        # Switching coordinator releases the old claim on the old owner and
        # claims/writes on the new coordinator (single claim slot).
        session.install_usb_coordinator(coord_b)
        old_claim = coord_a.claims[0]
        session.apply_speaker()
        self.assertEqual(coord_a.claims, [])
        self.assertEqual(coord_a.releases, [old_claim])
        self.assertEqual(len(coord_b.claims), 1)
        self.assertEqual(len(coord_b.writes), 1)
        self.assertIs(session.speaker_claim, coord_b.claims[0])
        self.assertIs(session.speaker_claim_coordinator, coord_b)
        self.assertIn(('a:release',
                       sorted(SPEAKER_CLAIM_FIELDS)), log)
        self.assertIn(('b:claim', tuple(SPEAKER_CLAIM_FIELDS)), log)

        # A failed write clears the slot and releases the claim; the next
        # apply retries cleanly without changing the legacy path.
        coord_b.fail_writes = 1
        _session_config = session._config_port
        _session_config.values['speaker_volume'] = 40
        session.apply_speaker()
        self.assertIsNone(session.speaker_claim)
        self.assertEqual(coord_b.claims, [])
        self.assertEqual(coord_b.releases[-1].fields,
                         frozenset(SPEAKER_CLAIM_FIELDS))
        session.apply_speaker()
        self.assertEqual(len(coord_b.claims), 1)
        self.assertEqual(len(coord_b.writes), 2)
        self.assertEqual(coord_b.writes[-1][1]['speaker_volume'], 40)

    def test_enforce_no_coordinator_does_not_fallback_to_link_send(self):
        link = FakeLink()
        session, _cfg, _status = _session('enforce', link=link)
        session.apply_speaker()
        self.assertEqual(link.sent, [])
        self.assertIsNone(session.speaker_sig)

    def test_clear_speaker_claim_releases_only_matching_slot(self):
        log = []
        coord = FakeCoordinator(label='c', log=log)
        session, _cfg, _status = _session('enforce', log=log)
        session.install_usb_coordinator(coord)
        session.apply_speaker()
        claim = session.speaker_claim
        session.clear_speaker_claim(None, claim)
        self.assertIsNone(session.speaker_claim)
        self.assertEqual(coord.releases, [])
        session._config_port.values['speaker_volume'] = 40
        session.apply_speaker()
        new_claim = session.speaker_claim
        self.assertIsNotNone(new_claim)
        session.clear_speaker_claim(coord, new_claim)
        self.assertIsNone(session.speaker_claim)
        self.assertEqual(coord.releases, [new_claim])


class ObserveIntentTests(unittest.TestCase):
    def test_usb_intent_snapshot_is_independent_and_cleared(self):
        session, _cfg, status = _session('observe')
        session.on_app_intent(
            {'speaker_volume', 'headphone_volume'},
            {'speaker_volume': 70, 'headphone_volume': 89},
            {'valid_flag0': 0xB0, 'valid_flag1': 0, 'valid_flag2': 0},
            virtual=False)
        snap = session.observed_intent_snapshot()
        self.assertEqual(snap, {
            'fields': ['headphone_volume', 'speaker_volume'],
            'values': {'speaker_volume': 70, 'headphone_volume': 89},
            'valid_flags': {
                'valid_flag0': 0xB0, 'valid_flag1': 0, 'valid_flag2': 0},
        })
        snap['fields'].append('mic_volume')
        snap['values']['speaker_volume'] = 1
        snap['valid_flags']['valid_flag0'] = 0
        self.assertEqual(session.observed_intent_snapshot(), {
            'fields': ['headphone_volume', 'speaker_volume'],
            'values': {'speaker_volume': 70, 'headphone_volume': 89},
            'valid_flags': {
                'valid_flag0': 0xB0, 'valid_flag1': 0, 'valid_flag2': 0},
        })
        self.assertNotIn('kernel_observable', snap)
        session.reset()
        self.assertEqual(session.observed_intent_snapshot(), {})
        session.record_usb_observed_intent(['mic_volume'], {'mic_volume': 3},
                                           {'valid_flag0': 0x08})
        self.assertEqual(session.observed_intent_snapshot()['fields'],
                         ['mic_volume'])
        session.begin_device_session(FakeLink(), FakeLink().dev)
        self.assertEqual(session.observed_intent_snapshot(), {})
        self.assertIsNone(status.get('control_error'))

    def test_virtual_intent_notes_bridge_only_and_isolates_errors(self):
        log = []
        bridge_port = FakeBridgePort(log=log)
        session, _cfg, _status = _session(
            'observe', bridge_port=bridge_port)
        session.on_app_intent(
            {'speaker_volume'}, {'speaker_volume': 70},
            {'valid_flag0': 0x20}, virtual=True)
        self.assertEqual(bridge_port.notes, [(
            ['speaker_volume'], {'speaker_volume': 70},
            {'valid_flag0': 0x20})])
        self.assertEqual(session.observed_intent_snapshot(), {})
        bridge_port.note_error = RuntimeError('note boom')
        self.assertIsNone(session.on_app_intent(
            {'speaker_volume'}, {'speaker_volume': 70},
            {'valid_flag0': 0x20}, virtual=True))
        self.assertEqual(session.observed_intent_snapshot(), {})

    def test_observed_link_forwards_exact_fields_and_records_intent(self):
        link = FakeLink(result=b'RAW-BYTES')
        session, _cfg, _status = _session('observe', link=link)
        wrapper = session.wrap_observed_link(link)
        self.assertIsInstance(wrapper, ObservedLink)
        fields = session.speaker_fields()
        result = wrapper.send_output(**fields)
        self.assertEqual(result, b'RAW-BYTES')
        self.assertEqual(link.sent, [fields])
        self.assertIs(wrapper.dev, link.dev)
        observed = session.observed_intent_snapshot()
        self.assertEqual(observed['fields'], sorted([
            'headphone_volume', 'speaker_volume',
            'audio_control', 'audio_control2']))
        self.assertEqual(observed['values'], {
            'headphone_volume': 89,
            'speaker_volume': 70,
            'audio_control': 3 << 4,
            'audio_control2': 6,
        })
        self.assertEqual(observed['valid_flags'], {
            'valid_flag0': 0xB0, 'valid_flag1': 0x80, 'valid_flag2': 0})
        before = session.observed_intent_snapshot()
        self.assertTrue(wrapper.write(b'\x02\x01\x02'))
        self.assertEqual(link.writes, [b'\x02\x01\x02'])
        self.assertEqual(session.observed_intent_snapshot(), before)
        # Non-observe modes return the raw link.
        for mode in ('off', 'enforce'):
            with self.subTest(mode=mode):
                raw = FakeLink()
                other, _cfg, _st = _session(mode)
                self.assertIs(other.wrap_observed_link(raw), raw)

    def test_observed_link_virtual_notes_bridge_and_error_isolation(self):
        log = []
        link = FakeLink(virtual=True, log=log)
        bridge_port = FakeBridgePort(log=log)
        session, _cfg, _status = _session(
            'observe', bridge_port=bridge_port)
        wrapper = session.wrap_observed_link(link)
        fields = session.speaker_fields()
        self.assertTrue(wrapper.send_output(**fields))
        self.assertEqual(link.sent, [fields])
        self.assertEqual(session.observed_intent_snapshot(), {})
        self.assertEqual(len(bridge_port.notes), 1)
        note_fields, note_values, note_flags = bridge_port.notes[0]
        self.assertEqual(note_fields, sorted([
            'headphone_volume', 'speaker_volume',
            'audio_control', 'audio_control2']))
        self.assertEqual(note_values, {
            'headphone_volume': 89,
            'speaker_volume': 70,
            'audio_control': 3 << 4,
            'audio_control2': 6,
        })
        self.assertEqual(note_flags, {
            'valid_flag0': 0xB0, 'valid_flag1': 0x80, 'valid_flag2': 0})
        self.assertEqual(link.writes, [])
        # Exact output bytes relative to raw link and write() forwarding.
        expected = bytes(hidproto.usb_output(**fields))
        raw = FakeLink(virtual=True, result=expected)
        wrapper2 = session.wrap_observed_link(raw)
        self.assertEqual(wrapper2.send_output(**fields), expected)
        self.assertEqual(raw.sent, [fields])
        data = b'\x02\x00\x01\x02\x03'
        self.assertTrue(wrapper2.write(data))
        self.assertEqual(raw.writes, [data])

        # Recording failures never affect output bytes/timing/return value.
        order = []

        class RaisingSink:
            def on_app_intent(self, fields, values, valid_flags,
                              *, virtual=False):
                order.append(('intent', virtual))
                raise RuntimeError('intent boom')

        fail_link = FakeLink(result=b'EXACT', log=order)
        failing = ObservedLink(fail_link, RaisingSink())
        self.assertEqual(failing.send_output(**fields), b'EXACT')
        self.assertEqual(order, [('intent', False), ('send', fields)])
        self.assertEqual(fail_link.sent, [fields])

    def test_engine_reexports_observed_link_and_delegates(self):
        self.assertIs(EngineObservedLink, ObservedLink)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({
                'control_arbiter_mode': 'observe',
                'speaker_enabled': True,
            }), encoding='utf-8')
            eng = Engine(Config(str(path)), manage_bridge=False)
        raw = FakeLink()
        wrapper = ObservedLink(raw, eng)
        wrapper.send_output(**eng._speaker_fields())
        self.assertEqual(
            eng._usb_observed_app,
            eng._control_session.observed_intent_snapshot())
        self.assertEqual(
            eng.control_status()['mode'], 'observe')
        eng._control_session.reset()
        self.assertEqual(eng._usb_observed_app, {})
        for name in ('_usb_control_coordinator', '_speaker_claim',
                     '_speaker_sig', '_usb_observed_app',
                     '_control_task_scheduler', '_control_task_lock'):
            self.assertNotIn(name, eng.__dict__)


class SchedulerBindingTests(unittest.TestCase):
    def test_non_enforce_start_and_status_fixed_schema(self):
        for mode in ('off', 'observe'):
            with self.subTest(mode=mode):
                session, _cfg, _status = _session(mode)
                spec = _spec('blocked', ('player_leds',),
                             [(0, {'player_leds': 1})])
                result = session.task_start(spec)
                self.assertEqual(tuple(result.keys()), TASK_RESULT_KEYS)
                self.assertIs(result['ok'], False)
                self.assertEqual(result['task_id'], 'blocked')
                self.assertEqual(result['error'], 'control_mode_not_enforce')
                self.assertIsInstance(result['message'], str)
                self.assertIsNone(session.scheduler)
                status = session.control_task_status()
                self.assertEqual(tuple(status.keys()), CONTROL_TASK_STATUS_KEYS)
                self.assertEqual(status['mode'], mode)
                self.assertIs(status['available'], False)
                self.assertIs(status['enabled'], False)
                self.assertEqual(status['counters'], {
                    key: 0 for key in CONTROL_TASK_COUNTER_KEYS})
                status['counters']['started'] = 7
                status['active_tasks'].append({'task_id': 'leak'})
                fresh = session.control_task_status()
                self.assertEqual(fresh['counters']['started'], 0)
                self.assertEqual(fresh['active_tasks'], [])

    def test_enforce_without_coordinator_is_unavailable(self):
        session, _cfg, _status = _session('enforce')
        spec = _spec('unavailable', ('player_leds',),
                     [(0, {'player_leds': 1})])
        result = session.task_start(spec)
        self.assertEqual(tuple(result.keys()), TASK_RESULT_KEYS)
        self.assertIs(result['ok'], False)
        self.assertEqual(result['error'], 'control_task_unavailable')
        self.assertIsNone(session.scheduler)
        self.assertIs(session.task_cancel('x'), False)
        self.assertIsNone(session.task_cancel_all())

    def test_bind_start_tick_cancel_and_switch_discards_old_tasks(self):
        sink_a = cs.MemoryControlSink()
        coord_a = cs.ControlCoordinator(sink_a, mode='enforce')
        session, _cfg, _status = _session(
            'enforce', usb_factory=lambda link: coord_a)
        link = FakeLink()
        session.begin_device_session(link, link.dev)
        self.assertIs(session.current_coordinator(), coord_a)
        scheduler = session.reconcile_scheduler(create=True)
        self.assertIsInstance(scheduler, control_tasks.ControlTaskScheduler)
        self.assertIs(scheduler.coordinator, coord_a)
        self.assertIs(session.scheduler, scheduler)

        effect_off = bytes(triggers.effect_off())
        result = session.task_start(_spec(
            'leds', ('player_leds',), [(0, {'player_leds': 4})],
            duration_ms=40))
        self.assertEqual(result, {
            'ok': True, 'task_id': 'leds', 'error': None, 'message': ''})
        self.assertEqual(sink_a.writes, [])
        status = session.control_task_status()
        self.assertEqual(tuple(status.keys()), CONTROL_TASK_STATUS_KEYS)
        self.assertIs(status['available'], True)
        self.assertIs(status['enabled'], True)
        self.assertEqual(status['mode'], 'enforce')
        self.assertEqual(status['active_tasks'], [{
            'task_id': 'leds', 'fields': ['player_leds'],
            'owner': 'tasks'}])
        self.assertEqual(status['counters'], {
            **{key: 0 for key in CONTROL_TASK_COUNTER_KEYS}, 'started': 1})
        self.assertEqual(coord_a.snapshot()['claims'], [{
            'fields': ['player_leds'], 'owner': 'tasks'}])

        session.tick()
        self.assertEqual(len(sink_a.writes), 1)
        self.assertEqual(sink_a.writes[0]['values'], {'player_leds': 4})
        self.assertTrue(session.task_cancel('leds'))
        self.assertFalse(session.task_cancel('leds'))
        session.tick()
        self.assertEqual(coord_a.snapshot()['claims'], [])
        self.assertEqual(session.control_task_status()['counters'], {
            **{key: 0 for key in CONTROL_TASK_COUNTER_KEYS},
            'started': 1, 'cancelled': 1, 'writes': 1, 'releases': 1})

        # Coordinator switch drops the old scheduler/claims without migration.
        session.task_start(_spec(
            'old-task', ('trigger_left',),
            [(0, {'trigger_left': effect_off})], duration_ms=100))
        old_scheduler = session.scheduler
        self.assertIs(old_scheduler, scheduler)
        session.tick()
        writes_before = len(sink_a.writes)
        sink_b = cs.MemoryControlSink()
        coord_b = cs.ControlCoordinator(sink_b, mode='enforce')
        session.install_usb_coordinator(coord_b)
        session.tick()
        self.assertEqual(len(sink_a.writes), writes_before + 1)
        self.assertEqual(coord_a.snapshot()['claims'], [])
        self.assertEqual(sink_b.writes, [])
        self.assertEqual(coord_b.snapshot()['claims'], [])
        self.assertIsNone(session.scheduler)
        self.assertIsNone(session.scheduler_coordinator)
        zero = session.control_task_status()
        self.assertIs(zero['available'], False)
        self.assertEqual(zero['mode'], 'enforce')
        self.assertEqual(zero['active_tasks'], [])
        self.assertEqual(zero['pending_release'], [])
        self.assertEqual(zero['counters'], {
            key: 0 for key in CONTROL_TASK_COUNTER_KEYS})

        # New tasks bind to the new coordinator only.
        self.assertTrue(session.task_start(_spec(
            'new-task', ('trigger_right',),
            [(0, {'trigger_right': effect_off})], duration_ms=100))['ok'])
        new_scheduler = session.scheduler
        self.assertIsNot(new_scheduler, old_scheduler)
        self.assertIs(new_scheduler.coordinator, coord_b)
        session.tick()
        self.assertEqual(len(sink_b.writes), 1)
        self.assertEqual(len(sink_a.writes), writes_before + 1)
        session.task_cancel_all()
        self.assertEqual(coord_b.snapshot()['claims'], [])

    def test_scheduler_snapshot_and_tick_errors_are_isolated(self):
        log = []
        usb = FakeCoordinator(label='usb', log=log)
        session, _cfg, _status = _session(
            'enforce',
            scheduler_factory=lambda coord, clock: FakeScheduler(
                coord, clock, log))
        session.install_usb_coordinator(usb)
        session.reconcile_scheduler(create=True)
        scheduler = session.scheduler
        self.assertIsInstance(scheduler, FakeScheduler)
        self.assertIs(scheduler.coordinator, usb)
        scheduler.snapshot_error = RuntimeError('snapshot boom')
        self.assertEqual(session.control_task_status(),
                         default_control_task_status('enforce'))
        scheduler.snapshot_error = None
        scheduler.tick_error = RuntimeError('tick boom')
        session.tick()
        session.tick()
        self.assertEqual(scheduler.tick_calls, 2)
        self.assertTrue(session.control_task_status()['available'])
        scheduler.tick_error = None
        session.tick()
        self.assertEqual(scheduler.tick_calls, 3)
        self.assertEqual(session.shutdown_scheduler(), scheduler)
        self.assertEqual(scheduler.shutdown_calls, 1)
        self.assertIsNone(session.scheduler)
        self.assertIsNone(session.shutdown_scheduler())
        self.assertEqual(scheduler.shutdown_calls, 1)

    def test_begin_device_session_resets_scheduler_claims_and_state(self):
        log = []
        old = FakeCoordinator(label='old', log=log)
        new = FakeCoordinator(label='new', log=log)
        created_schedulers = []

        def scheduler_factory(coord, clock):
            scheduler = FakeScheduler(coord, clock, log)
            created_schedulers.append(scheduler)
            return scheduler

        session, _cfg, status = _session(
            'enforce',
            log=log,
            usb_factory=lambda link: new,
            scheduler_factory=scheduler_factory)
        session.install_usb_coordinator(old)
        session.reconcile_scheduler(create=True)
        scheduler = session.scheduler
        session.apply_speaker()
        session.on_app_intent(
            {'speaker_volume'}, {'speaker_volume': 70},
            {'valid_flag0': 0x20})
        status['control_error'] = 'previous release failed'
        link = FakeLink()
        session.begin_device_session(link, link.dev)
        self.assertEqual(len(created_schedulers), 1)
        self.assertEqual(created_schedulers[0].shutdown_calls, 1)
        self.assertIsNone(session.scheduler)
        self.assertIs(session.usb_coordinator, new)
        self.assertIsNone(session.speaker_claim)
        self.assertIsNone(session.speaker_claim_coordinator)
        self.assertIsNone(session.speaker_sig)
        self.assertEqual(session.observed_intent_snapshot(), {})
        self.assertIsNone(status['control_error'])
        self.assertIs(session.session_link, link)
        self.assertIs(session.session_dev, link.dev)


class CloseReleaseTests(unittest.TestCase):
    def test_release_order_usb_then_distinct_bridge_and_idempotence(self):
        log = []
        usb = FakeCoordinator(label='usb', log=log)
        bridge = FakeCoordinator(label='bridge', log=log)
        port = FakeBridgePort(coordinator=bridge, log=log)
        session, _cfg, status = _session(
            'enforce', bridge_port=port, log=log,
            usb_factory=lambda link_obj: usb,
            scheduler_factory=lambda coord, clk: FakeScheduler(
                coord, clk, log))
        link = FakeLink()
        session.begin_device_session(link, link.dev, port)
        session.reconcile_scheduler(create=True)
        self.assertEqual(session.scheduler.coordinator, usb)
        session.close_link_release(link)
        self.assertEqual(log, [
            ('scheduler_shutdown',),
            ('usb:release_all', 2, 5),
            ('bridge:release_all', 2, 5),
        ])
        self.assertEqual(usb.release_all_calls, [(2, 5)])
        self.assertEqual(bridge.release_all_calls, [(2, 5)])
        self.assertIsNone(session.usb_coordinator)
        self.assertIsNone(session.speaker_claim)
        self.assertIsNone(status.get('control_error'))

        # Repeated close is idempotent: scheduler and USB coordinator are gone;
        # the remaining bridge coordinator release_all is claim-idempotent.
        session.close_link_release(link)
        self.assertEqual(usb.release_all_calls, [(2, 5)])
        self.assertEqual(bridge.release_all_calls, [(2, 5), (2, 5)])

    def test_same_usb_and_bridge_coordinator_released_once(self):
        log = []
        shared = FakeCoordinator(label='shared', log=log)
        port = FakeBridgePort(coordinator=shared, log=log)
        session, _cfg, _status = _session(
            'enforce', bridge_port=port, log=log,
            usb_factory=lambda link: shared)
        link = FakeLink()
        session.begin_device_session(link, link.dev, port)
        session.close_link_release(link)
        self.assertEqual(shared.release_all_calls, [(2, 5)])
        self.assertEqual(
            [entry for entry in log if entry[0].endswith(':release_all')],
            [('shared:release_all', 2, 5)])

    def test_release_failures_and_shutdown_errors_recorded_continue(self):
        log = []
        errors = []
        bridge = FakeCoordinator(label='bridge', log=log)
        bridge.release_all_result = cs.ReleaseReport(
            succeeded=0, failed=1, attempts=2)
        usb = FakeCoordinator(label='usb', log=log)
        usb.release_all_error = RuntimeError('release boom')
        port = FakeBridgePort(coordinator=bridge, log=log)
        session, _cfg, status = _session(
            'enforce', bridge_port=port, log=log,
            usb_factory=lambda link_obj: usb,
            error_sink=errors.append,
            scheduler_factory=lambda coord, clk: FakeScheduler(
                coord, clk, log, fail_shutdown=True))
        link = FakeLink()
        session.begin_device_session(link, link.dev, port)
        session.reconcile_scheduler(create=True)
        session.close_link_release(link)
        self.assertEqual(
            [entry[0] for entry in log if entry[0] != 'bridge_note'][:3],
            ['scheduler_shutdown', 'usb:release_all',
             'bridge:release_all'])
        self.assertEqual(usb.release_all_calls, [(2, 5)])
        self.assertEqual(bridge.release_all_calls, [(2, 5)])
        self.assertIn('control tasks: RuntimeError: shutdown boom',
                      status['control_error'])
        self.assertIn('usb control: RuntimeError: release boom',
                      status['control_error'])
        self.assertIn(
            'bridge control: release failed (failed=1, attempts=2)',
            status['control_error'])
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith('control: '))
        self.assertIn('release failed', errors[0])

    def test_real_coordinator_failure_retention_and_retry(self):
        session, _cfg, status = _session('enforce')
        sink = cs.MemoryControlSink(fail_releases=2)
        coord = cs.ControlCoordinator(sink, mode='enforce')
        claim = coord.claim(['speaker_volume'])
        session.install_usb_coordinator(coord)
        session.close_link_release(FakeLink())
        snap = coord.snapshot()
        self.assertEqual(snap['mode'], 'enforce')
        self.assertEqual(len(snap['pending_unreleased']), 1)
        self.assertEqual(snap['pending_unreleased'][0]['fields'],
                         ['speaker_volume'])
        self.assertEqual(snap['release_failures'][0]['attempts'], 2)
        self.assertEqual(snap['release_failures'][0]['fields'],
                         ['speaker_volume'])
        self.assertTrue(coord.claim_active(claim))
        self.assertIsNone(session.usb_coordinator)
        self.assertIn('usb control: release failed (failed=1, attempts=2)',
                      status['control_error'])

        session2, _cfg2, status2 = _session('enforce')
        sink2 = cs.MemoryControlSink(fail_releases=1)
        coord2 = cs.ControlCoordinator(sink2, mode='enforce')
        coord2.claim(['speaker_volume'])
        session2.install_usb_coordinator(coord2)
        session2.close_link_release(FakeLink())
        self.assertEqual(coord2.snapshot()['claims'], [])
        self.assertEqual(coord2.snapshot()['pending_unreleased'], [])
        self.assertEqual(coord2.snapshot()['release_failures'], [])
        self.assertIsNone(status2.get('control_error'))

    def test_non_enforce_close_shuts_scheduler_and_sends_legacy_trigger_off(self):
        log = []
        link = FakeLink(log=log)
        session, _cfg, _status = _session(
            'observe', link=link,
            scheduler_factory=lambda coord, clk: FakeScheduler(
                coord, clk, log))
        # A stray scheduler in non-enforce is shut down and trigger off is sent.
        session.install_usb_coordinator(FakeCoordinator(label='stray', log=log))
        session.reconcile_scheduler(create=True)
        self.assertIsNone(session.scheduler)
        session.close_link_release(link)
        off = bytes(triggers.effect_off())
        self.assertEqual(link.sent, [{
            'right_effect': off, 'left_effect': off}])
        # link=None only shuts enforce schedulers (legacy close branch).
        session2, _cfg2, _status2 = _session('off')
        session2.close_link_release(None)
        self.assertEqual(link.sent, [{
            'right_effect': off, 'left_effect': off}])

        # Close with link=None in enforce shuts the scheduler without release.
        log3 = []
        usb = FakeCoordinator(label='usb', log=log3)
        session3, _cfg3, _status3 = _session(
            'enforce', log=log3,
            scheduler_factory=lambda coord, clk: FakeScheduler(
                coord, clk, log3))
        session3.install_usb_coordinator(usb)
        session3.reconcile_scheduler(create=True)
        scheduler3 = session3.scheduler
        session3.close_link_release(None)
        self.assertEqual(scheduler3.shutdown_calls, 1)
        self.assertEqual(usb.release_all_calls, [])


if __name__ == '__main__':
    unittest.main()
