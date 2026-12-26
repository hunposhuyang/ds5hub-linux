"""Tests for the deep CompensationController module and limits single source."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import actuator_compensation as ac  # noqa: E402
from ds5 import actuator_limits as limits  # noqa: E402
from ds5 import actuator_profiles as ap  # noqa: E402
from ds5.compensation_controller import (  # noqa: E402
    STATUS_FIELDS,
    CompensationController,
    StageMountPort,
    empty_status,
    meta_from_comp,
    snap_attr,
)
from ds5.device_identity import (  # noqa: E402
    FIRMWARE_SOURCE_USB_LIVE,
    DeviceIdentity,
    FirmwareSnapshot,
)
from ds5.haptic_output_stage import HapticOutputStage  # noqa: E402
from ds5.render_session import GenerationSnapshot, RenderSession  # noqa: E402

KEY = 'a' * 32
FW = 'c' * 64


def _channel(**overrides):
    value = {
        'polarity': 1,
        'gain_db': 0.0,
        'delay_samples': 0,
        'biquads': [],
        'fir': [],
    }
    value.update(overrides)
    return value


def _profile_doc(key=KEY, *, transport='usb', firmware=FW,
                 profile_id='p1', left=None, right=None,
                 provenance=None, absolute=False):
    return {
        'schema': 1,
        'controller_key': key,
        'model': 'DualSense',
        'transport': transport,
        'firmware_fingerprint': firmware,
        'provenance': provenance or {
            'kind': 'synthetic',
            'absolute_calibrated': False,
            'research_pending': False,
        },
        'profiles': [{
            'profile_id': profile_id,
            'max_boost_db': 6.0,
            'max_cut_db': 24.0,
            'band_hz': [20.0, 1500.0],
            'left': _channel(**(left or {})),
            'right': _channel(**(right or {})),
            'crosstalk': {'lr_db': None, 'rl_db': None,
                          'compensated': False},
            'sensitivity': {
                'relative_lr_db': 0.0,
                'absolute_calibrated': bool(absolute),
            },
        }],
    }


def _identity(key=KEY, *, model='DualSense', transport='usb',
              source='usb_serial'):
    return DeviceIdentity(
        device_key=key, source=source, model=model, transport=transport,
        link_kind='usb_wired')


def _firmware(fingerprint=FW, *, source=FIRMWARE_SOURCE_USB_LIVE,
              usable=True):
    return FirmwareSnapshot(
        source=source, fingerprint=fingerprint, usable_for_profile=usable)


class FakeConfigPort:
    def __init__(self, values=None, sanitizer=None):
        self.values = dict(values or {})
        self.sanitizer = sanitizer
        self.gets = []
        self.sanitizes = []

    def get(self, key, default=None):
        self.gets.append((key, default))
        return self.values.get(key, default)

    def sanitize(self, key, value):
        self.sanitizes.append((key, value))
        if self.sanitizer is not None:
            return self.sanitizer(key, value)
        return value


class FakeStore:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.loads = []

    def load(self, device_key):
        self.loads.append(device_key)
        if self.error is not None:
            raise self.error
        return self.result


class FakeCompensator:
    def __init__(self, profile_id='p1', *, active=True, delay_samples=0,
                 errors=0, status_error=False, reset_error=None):
        self.profile_id = profile_id
        self.active = active
        self.delay_samples = int(delay_samples)
        self.errors = int(errors)
        self.status_error = status_error
        self.reset_error = reset_error
        self.reset_calls = 0
        self.status_calls = 0

    def reset(self):
        self.reset_calls += 1
        if self.reset_error is not None:
            raise self.reset_error

    def status(self):
        self.status_calls += 1
        if self.status_error:
            raise RuntimeError('status failed')
        return {
            'active': bool(self.active),
            'profile_id': self.profile_id,
            'delay_samples': self.delay_samples,
            'errors': self.errors,
            'compensation_errors': self.errors,
        }


class FakeCompFactory:
    def __init__(self, comp=None, error=None):
        self.comp = comp
        self.error = error
        self.calls = []

    def __call__(self, profile):
        self.calls.append(profile)
        if self.error is not None:
            raise self.error
        if self.comp is not None:
            return self.comp
        return FakeCompensator(
            profile_id=str(profile.get('profile_id', 'p1')))


class FakeProfiles:
    def __init__(self, selection=None, *, error=None, directory='/tmp/p'):
        self.selection = selection
        self.error = error
        self.directory = directory
        self.select_calls = []
        self.default_dir_calls = 0
        self.ProfileStore = None

    def default_profiles_dir(self):
        self.default_dir_calls += 1
        return self.directory

    def select_profile(self, document, identity, firmware, **kwargs):
        self.select_calls.append((document, identity, firmware, kwargs))
        if self.error is not None:
            raise self.error
        if callable(self.selection):
            return self.selection(document, identity, firmware, **kwargs)
        return self.selection


class FakeStage:
    def __init__(self, compensator=None, delay_ring=None, *,
                 status_override=None, status_error=False,
                 compensator_error=False):
        self._compensator = compensator
        self.delay_ring = delay_ring
        self.replace_calls = []
        self.status_override = status_override
        self.status_error = status_error
        self.compensator_error = compensator_error
        self.status_calls = 0

    @property
    def compensator(self):
        if self.compensator_error:
            raise RuntimeError('compensator read failed')
        return self._compensator

    @compensator.setter
    def compensator(self, value):
        self._compensator = value

    def replace_compensator(self, comp):
        self.replace_calls.append(comp)
        self._compensator = comp

    def status(self):
        self.status_calls += 1
        if self.status_error:
            raise RuntimeError('stage status failed')
        if self.status_override is not None:
            return dict(self.status_override)
        comp = self._compensator
        if comp is None:
            return {
                'enabled': self.delay_ring is not None,
                'compensation_active': False,
                'profile_id': None,
                'compensation_errors': 0,
                'delay_ring': None,
            }
        try:
            comp_status = comp.status()
        except Exception:
            comp_status = {}
        return {
            'enabled': True,
            'compensation_active': bool(comp_status.get('active', True)),
            'profile_id': comp_status.get('profile_id'),
            'compensation_errors': int(
                comp_status.get('errors', 0) or 0),
            'delay_ring': None,
        }


class FakeMount:
    def __init__(self, stage=None, token=7):
        self.stage = stage
        self.token = token
        self.calls = []
        self.stage_error = None
        self.install_error = None
        self.replace_error = None
        self.uninstall_error = None

    def current_stage(self):
        self.calls.append(('current_stage',))
        if self.stage_error is not None:
            raise self.stage_error
        return self.stage

    def current_token(self):
        self.calls.append(('current_token',))
        return self.token

    def _install(self, comp):
        if self.stage is None:
            if comp is None:
                return None
            self.stage = FakeStage(comp)
            return None
        old = self.stage.compensator
        self.stage.replace_compensator(comp)
        return old

    def install(self, comp):
        self.calls.append(('install', comp))
        if self.install_error is not None:
            raise self.install_error
        return self._install(comp)

    def replace(self, comp):
        self.calls.append(('replace', comp))
        if self.replace_error is not None:
            raise self.replace_error
        return self._install(comp)

    def uninstall(self):
        self.calls.append(('uninstall',))
        if self.uninstall_error is not None:
            raise self.uninstall_error
        return self._install(None)


class _Exploding:
    def __init__(self, label):
        self.label = label

    def __getattr__(self, name):
        raise AssertionError(f'{self.label}.{name} must not be accessed')


def _selection(profile=None, reason='selected', profile_id='p1',
               research_pending=False):
    return ap.Selection(
        profile=profile, reason=reason, profile_id=profile_id,
        research_pending=research_pending)


class _ControllerTestCase(unittest.TestCase):
    def setUp(self):
        self.identity = _identity()
        self.firmware = _firmware()
        self.mount = FakeMount(FakeStage())

    def _controller(self, values=None, *, config_port=None, store=None,
                    mount=None, profiles=None, compensation=None,
                    **kwargs):
        return CompensationController(
            config_port=config_port or FakeConfigPort(values),
            identity_provider=lambda: self.identity,
            firmware_provider=lambda: self.firmware,
            mount_port=self.mount if mount is None else mount,
            store=store,
            profiles=profiles,
            compensation=compensation,
            **kwargs)


class ConfigAndKeyTests(_ControllerTestCase):
    def test_config_defaults_match_shared_limits(self):
        controller = self._controller({})
        cfg = controller.config()
        self.assertEqual(list(cfg.keys()), [
            'enabled', 'profile', 'allow_firmware_mismatch',
            'max_boost_db', 'headroom_db'])
        self.assertIs(cfg['enabled'], False)
        self.assertEqual(cfg['profile'], 'auto')
        self.assertIs(cfg['allow_firmware_mismatch'], False)
        self.assertEqual(
            cfg['max_boost_db'], limits.DEFAULT_CONFIG_MAX_BOOST_DB)
        self.assertEqual(cfg['headroom_db'], limits.DEFAULT_HEADROOM_DB)

    def test_config_sanitizes_types_and_clamps_bounds(self):
        controller = self._controller({
            'haptic_compensation_enabled': 'true',
            'haptic_compensation_profile': 'bogus',
            'haptic_compensation_allow_firmware_mismatch': 1,
            'haptic_compensation_max_boost_db': 99.0,
            'haptic_compensation_headroom_db': -5.0,
        })
        cfg = controller.config()
        self.assertIs(cfg['enabled'], False)
        self.assertEqual(cfg['profile'], 'auto')
        self.assertIs(cfg['allow_firmware_mismatch'], False)
        self.assertEqual(cfg['max_boost_db'], limits.MAX_CONFIG_BOOST_DB)
        self.assertEqual(cfg['headroom_db'], 0.0)

        controller = self._controller({
            'haptic_compensation_profile': 'none',
            'haptic_compensation_max_boost_db': float('nan'),
            'haptic_compensation_headroom_db': True,
        })
        cfg = controller.config()
        self.assertEqual(cfg['profile'], 'none')
        self.assertEqual(
            cfg['max_boost_db'], limits.DEFAULT_CONFIG_MAX_BOOST_DB)
        self.assertEqual(
            cfg['headroom_db'], limits.DEFAULT_HEADROOM_DB)

    def test_config_uses_sanitize_and_ignores_sanitize_errors(self):
        port = FakeConfigPort(
            {'haptic_compensation_max_boost_db': 100.0},
            sanitizer=lambda key, value: 4.5)
        controller = self._controller(config_port=port)
        self.assertEqual(controller.config()['max_boost_db'], 4.5)
        self.assertTrue(any(key == 'haptic_compensation_max_boost_db'
                            for key, _value in port.sanitizes))

        def boom(key, value):
            raise RuntimeError('sanitize failed')

        port = FakeConfigPort(
            {'haptic_compensation_headroom_db': 2.0}, sanitizer=boom)
        controller = self._controller(config_port=port)
        self.assertEqual(controller.config()['headroom_db'], 2.0)

    def test_snapshot_key_matches_legacy_shape_and_mapping_snapshots(self):
        controller = self._controller()
        cfg = {
            'enabled': True, 'profile': 'auto',
            'allow_firmware_mismatch': False,
            'max_boost_db': 6.0, 'headroom_db': 3.0,
        }
        expected = (
            True, 'auto', False, 6.0, 3.0,
            (KEY, 'DualSense', 'usb', 'usb_serial'),
            (FIRMWARE_SOURCE_USB_LIVE, FW, True),
        )
        self.assertEqual(controller.snapshot_key(cfg), expected)
        self.assertEqual(controller.compute_key(cfg), expected)

        self.identity = {
            'key': KEY, 'model': 'DualSense', 'transport': 'usb',
            'source': 'usb_serial',
        }
        self.firmware = {
            'source': FIRMWARE_SOURCE_USB_LIVE, 'fingerprint': FW,
            'usable_for_profile': True,
        }
        self.assertEqual(controller.snapshot_key(cfg), expected)

        self.identity = None
        self.firmware = None
        self.assertEqual(
            controller.snapshot_key(cfg)[5], ('', '', '', ''))
        self.assertEqual(
            controller.snapshot_key(cfg)[6], ('unknown', '', False))

    def test_snapshot_key_changes_with_config_identity_and_firmware(self):
        controller = self._controller()
        base_cfg = {
            'enabled': True, 'profile': 'auto',
            'allow_firmware_mismatch': False,
            'max_boost_db': 6.0, 'headroom_db': 3.0,
        }
        base = controller.snapshot_key(base_cfg)
        variants = [
            {**base_cfg, 'enabled': False},
            {**base_cfg, 'profile': 'none'},
            {**base_cfg, 'allow_firmware_mismatch': True},
            {**base_cfg, 'max_boost_db': 4.0},
            {**base_cfg, 'headroom_db': 1.0},
        ]
        for cfg in variants:
            self.assertNotEqual(controller.snapshot_key(cfg), base)
        self.identity = _identity(key='b' * 32)
        self.assertNotEqual(controller.snapshot_key(base_cfg), base)
        self.identity = _identity()
        self.identity = _identity(model='DualSense Edge')
        self.assertNotEqual(controller.snapshot_key(base_cfg), base)
        self.identity = _identity()
        self.firmware = _firmware(fingerprint='d' * 64)
        self.assertNotEqual(controller.snapshot_key(base_cfg), base)
        self.firmware = _firmware(usable=False)
        self.assertNotEqual(controller.snapshot_key(base_cfg), base)

    def test_snap_attr_handles_dict_attrs_and_get_objects(self):
        self.assertEqual(snap_attr({'key': 'x'}, ('device_key', 'key')), 'x')
        self.assertEqual(snap_attr(types.SimpleNamespace(a=2), ('a',)), 2)

        class GetOnly:
            def get(self, name, default=None):
                return 'g' if name == 'k' else default

        self.assertEqual(snap_attr(GetOnly(), ('k',)), 'g')
        self.assertEqual(snap_attr(None, ('k',), 'd'), 'd')


class EvaluationTests(_ControllerTestCase):
    def test_disabled_evaluate_and_reconcile_touch_no_profiles_or_comp(self):
        mount = FakeMount(FakeStage(FakeCompensator('old')))
        controller = CompensationController(
            config_port=FakeConfigPort({'haptic_compensation_enabled': False}),
            identity_provider=lambda: self.identity,
            firmware_provider=lambda: self.firmware,
            mount_port=mount,
            profiles=_Exploding('profiles'),
            compensation=_Exploding('compensation'),
        )
        comp, meta = controller.evaluate()
        self.assertIsNone(comp)
        self.assertEqual(meta, empty_status())
        self.assertTrue(controller.reconcile())
        self.assertEqual(controller.status()['reason'], 'disabled')
        self.assertIs(controller.status()['enabled'], False)
        self.assertIn(('uninstall',), mount.calls)
        self.assertEqual(controller.current_key, controller.snapshot_key())

    def test_profile_none_calls_select_without_store_io(self):
        factory_calls = []

        def store_factory(*args, **kwargs):
            factory_calls.append((args, kwargs))
            raise AssertionError('no ProfileStore I/O for profile=none')

        controller = self._controller(
            {
                'haptic_compensation_enabled': True,
                'haptic_compensation_profile': 'none',
                'haptic_compensation_max_boost_db': 4.0,
                'haptic_compensation_headroom_db': 1.0,
            },
            profile_store_factory=store_factory,
        )
        self.assertTrue(controller.reconcile())
        status = controller.status()
        self.assertIs(status['enabled'], True)
        self.assertIs(status['active'], False)
        self.assertEqual(status['reason'], 'profile_disabled')
        self.assertIsNone(status['profile_id'])
        self.assertEqual(factory_calls, [])

    def test_profile_none_uses_injected_fake_profiles_and_provenance(self):
        profiles = FakeProfiles(_selection(
            None, 'profile_disabled', None, research_pending=True))
        controller = self._controller(
            {
                'haptic_compensation_enabled': True,
                'haptic_compensation_profile': 'none',
                'haptic_compensation_allow_firmware_mismatch': True,
                'haptic_compensation_max_boost_db': 4.0,
                'haptic_compensation_headroom_db': 1.0,
            },
            profiles=profiles,
        )
        comp, meta = controller.evaluate()
        self.assertIsNone(comp)
        self.assertEqual(meta['reason'], 'profile_disabled')
        self.assertIs(meta['research_pending'], True)
        self.assertEqual(len(profiles.select_calls), 1)
        _doc, _identity, _firmware, kwargs = profiles.select_calls[0]
        self.assertEqual(kwargs, {
            'mode': 'none', 'allow_firmware_mismatch': True,
            'max_boost_db': 4.0, 'headroom_db': 1.0,
        })

    def test_identity_unavailable_and_errors_map_to_fixed_meta(self):
        profiles = FakeProfiles()
        store = FakeStore(ap.LoadResult(device_key=KEY))
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            profiles=profiles, store=store)
        self.identity = None
        comp, meta = controller.evaluate()
        self.assertIsNone(comp)
        self.assertEqual(meta['reason'], 'identity_unavailable')
        self.assertEqual(store.loads, [])
        self.assertEqual(profiles.select_calls, [])

        self.identity = {'device_key': ''}
        _comp, meta = controller.evaluate()
        self.assertEqual(meta['reason'], 'identity_unavailable')

        self.identity = _identity()
        profiles.selection = _selection(
            None, 'no_matching_profile', None, research_pending=True)
        store.result = ap.LoadResult(
            device_key=KEY, reason='corrupt_profile',
            error='corrupt_profile: hidden because no match')
        comp, meta = controller.evaluate()
        self.assertIsNone(comp)
        self.assertEqual(meta['reason'], 'no_matching_profile')
        self.assertIsNone(meta['error'])
        self.assertIs(meta['research_pending'], True)

        profiles.selection = _selection(
            None, 'corrupt_profile', None, research_pending=True)
        comp, meta = controller.evaluate()
        self.assertEqual(meta['reason'], 'corrupt_profile')
        self.assertEqual(meta['error'],
                         'corrupt_profile: hidden because no match')
        self.assertIs(meta['research_pending'], True)

        store.error = ValueError('boom')
        _comp, meta = controller.evaluate()
        self.assertEqual(meta['reason'], 'error')
        self.assertEqual(meta['error'], 'ValueError')

        store.error = None
        profiles.error = RuntimeError('select failed')
        _comp, meta = controller.evaluate()
        self.assertEqual(meta['reason'], 'error')
        self.assertEqual(meta['error'], 'RuntimeError')

        profiles.error = None
        profiles.selection = _selection(
            {'profile_id': 'p1'}, 'selected', 'p1', research_pending=True)
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            profiles=profiles, store=store,
            compensator_factory=FakeCompFactory(error=ValueError('bad')))
        _comp, meta = controller.evaluate()
        self.assertEqual(meta['reason'], 'compensator_error')
        self.assertEqual(meta['error'], 'ValueError')
        self.assertIs(meta['research_pending'], True)
        self.assertIsNone(meta['profile_id'])

    def test_successful_evaluation_builds_comp_and_merges_status(self):
        profile = {'profile_id': 'p1', 'max_boost_db': 6.0}
        profiles = FakeProfiles(_selection(
            profile, 'selected', 'p1', research_pending=True))
        store = FakeStore(ap.LoadResult(
            device_key=KEY, document=_profile_doc(),
            profiles=[profile], reason='ok'))
        comp = FakeCompensator('p1', active=True, delay_samples=5, errors=2)
        factory = FakeCompFactory(comp)
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            profiles=profiles, store=store, compensator_factory=factory)
        got_comp, meta = controller.evaluate()
        self.assertIs(got_comp, comp)
        self.assertEqual(factory.calls, [profile])
        self.assertEqual(meta, {
            'enabled': True,
            'active': True,
            'profile_id': 'p1',
            'reason': 'selected',
            'research_pending': True,
            'delay_samples': 5,
            'errors': 2,
            'error': None,
        })
        self.assertEqual(store.loads, [KEY])
        self.assertEqual(profiles.select_calls[0][3]['mode'], 'auto')

        inactive = FakeCompensator('p2', active=False)
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            profiles=FakeProfiles(_selection(
                profile, 'selected', 'p2', research_pending=False)),
            store=store, compensator_factory=FakeCompFactory(inactive))
        _comp, meta = controller.evaluate()
        self.assertIs(meta['active'], False)
        self.assertEqual(meta['profile_id'], 'p2')

        broken = FakeCompensator('p3', status_error=True)
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            profiles=FakeProfiles(_selection(
                profile, 'selected', 'p3', research_pending=False)),
            store=store, compensator_factory=FakeCompFactory(broken))
        _comp, meta = controller.evaluate()
        self.assertIs(meta['active'], True)
        self.assertEqual(meta['delay_samples'], 0)
        self.assertEqual(meta['errors'], 0)

    def test_meta_from_comp_defaults_and_empty_status_order(self):
        self.assertEqual(tuple(empty_status().keys()), STATUS_FIELDS)
        self.assertEqual(meta_from_comp(
            None, 'identity_unavailable', 'ignored',
            research_pending=True), {
            'enabled': True,
            'active': False,
            'profile_id': None,
            'reason': 'identity_unavailable',
            'research_pending': True,
            'delay_samples': 0,
            'errors': 0,
            'error': None,
        })


class StoreAndLimitsTests(_ControllerTestCase):
    def test_auto_store_gets_explicit_limits_and_fallback(self):
        created = []

        class RecordingStore:
            def __init__(self, directory, **kwargs):
                created.append((directory, kwargs))
                self.loads = []

            def load(self, key):
                self.loads.append(key)
                return ap.LoadResult(device_key=key)

        profiles = FakeProfiles(
            _selection(None, 'no_matching_profile', None))
        profiles.ProfileStore = RecordingStore
        profiles.directory = '/tmp/profiles-test'
        controller = self._controller(
            {
                'haptic_compensation_enabled': True,
                'haptic_compensation_max_boost_db': 4.0,
                'haptic_compensation_headroom_db': 1.0,
            },
            profiles=profiles)
        self.assertTrue(controller.reconcile())
        self.assertEqual(created, [(
            '/tmp/profiles-test',
            {'max_boost_db': 4.0, 'headroom_db': 1.0})])
        kwargs = profiles.select_calls[0][3]
        self.assertEqual(kwargs['max_boost_db'], 4.0)
        self.assertEqual(kwargs['headroom_db'], 1.0)

        # Defaults also flow explicitly into the store and selector.
        created.clear()
        profiles.select_calls.clear()
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            profiles=profiles)
        controller.reconcile()
        self.assertEqual(created, [(
            '/tmp/profiles-test',
            {'max_boost_db': limits.DEFAULT_CONFIG_MAX_BOOST_DB,
             'headroom_db': limits.DEFAULT_HEADROOM_DB})])
        kwargs = profiles.select_calls[0][3]
        self.assertEqual(
            kwargs['max_boost_db'], limits.DEFAULT_CONFIG_MAX_BOOST_DB)
        self.assertEqual(
            kwargs['headroom_db'], limits.DEFAULT_HEADROOM_DB)

    def test_auto_store_typeerror_fallback_without_limit_kwargs(self):
        calls = []

        class LegacyStore:
            def __init__(self, directory):
                calls.append(directory)

            def load(self, key):
                return ap.LoadResult(device_key=key)

        profiles = FakeProfiles(
            _selection(None, 'no_matching_profile', None))
        profiles.ProfileStore = LegacyStore
        profiles.directory = '/tmp/legacy'
        controller = self._controller(
            {'haptic_compensation_enabled': True}, profiles=profiles)
        self.assertTrue(controller.reconcile())
        self.assertEqual(calls, ['/tmp/legacy'])

    def test_store_replacement_uses_new_store_and_invalidates_key(self):
        profiles = FakeProfiles(
            _selection(None, 'no_matching_profile', None))
        store_a = FakeStore(ap.LoadResult(
            device_key=KEY, reason='not_found'))
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            profiles=profiles, store=store_a)
        self.assertTrue(controller.reconcile())
        self.assertEqual(store_a.loads, [KEY])
        self.assertEqual(controller.status()['reason'],
                         'no_matching_profile')
        self.assertFalse(controller.reconcile())

        store_b = FakeStore(ap.LoadResult(
            device_key=KEY, document=_profile_doc(),
            profiles=[{'profile_id': 'p1'}], reason='ok'))
        profiles.selection = _selection(
            {'profile_id': 'p1'}, 'selected', 'p1')
        self.assertIs(controller.set_store(store_b), store_a)
        self.assertIs(controller.store, store_b)
        self.assertTrue(controller.reconcile())
        self.assertEqual(store_a.loads, [KEY])
        self.assertEqual(store_b.loads, [KEY])
        self.assertEqual(controller.status()['reason'], 'selected')

    def test_profiles_limit_resolution_defaults_overrides_and_rejection(self):
        self.assertEqual(ap._resolve_limits(), ap._configured_limits())
        self.assertEqual(
            ap._resolve_limits(),
            (limits.DEFAULT_CONFIG_MAX_BOOST_DB,
             limits.DEFAULT_HEADROOM_DB))
        self.assertEqual(ap._resolve_limits(4.0, 1.0), (4.0, 1.0))
        self.assertEqual(ap._resolve_limits(None, 1.0), (
            limits.DEFAULT_CONFIG_MAX_BOOST_DB, 1.0))
        self.assertEqual(
            ap.effective_max_boost_db(6.0, 4.0, 1.0), 3.0)
        self.assertEqual(
            ap.effective_max_boost_db(
                6.0, limits.DEFAULT_CONFIG_MAX_BOOST_DB,
                limits.DEFAULT_HEADROOM_DB),
            min(limits.DEFAULT_CONFIG_MAX_BOOST_DB,
                limits.HARD_MAX_BOOST_DB)
            - limits.DEFAULT_HEADROOM_DB)

        for kwargs, code in (
            ({'max_boost_db': -0.1}, 'max_boost_out_of_range'),
            ({'max_boost_db': 12.01}, 'max_boost_out_of_range'),
            ({'headroom_db': -0.01}, 'headroom_out_of_range'),
            ({'headroom_db': 12.01}, 'headroom_out_of_range'),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ap.ProfileValidationError) as caught:
                    ap._resolve_limits(**kwargs)
                self.assertEqual(caught.exception.code, code)
                with self.assertRaises(ap.ProfileValidationError) as caught:
                    ap.ProfileStore('/tmp/unused', **kwargs)
                self.assertEqual(caught.exception.code, code)
        with self.assertRaises(ap.ProfileValidationError) as caught:
            ap.effective_max_boost_db(6.0, headroom_db=-1.0)
        self.assertEqual(caught.exception.code, 'headroom_out_of_range')

    def test_controller_config_clamps_but_profiles_rejects_raw_limits(self):
        controller = self._controller({
            'haptic_compensation_max_boost_db': 99.0,
            'haptic_compensation_headroom_db': -1.0,
        })
        cfg = controller.config()
        self.assertEqual(cfg['max_boost_db'], limits.MAX_CONFIG_BOOST_DB)
        self.assertEqual(cfg['headroom_db'], 0.0)
        with self.assertRaises(ap.ProfileValidationError):
            ap.effective_max_boost_db(
                6.0, config_max_boost_db=cfg['max_boost_db'] + 1.0,
                headroom_db=0.0)


class BuildAndReconcileTests(_ControllerTestCase):
    def test_build_generation_disabled_ring_only_and_enabled(self):
        stage_calls = []

        class StageFactory:
            def __call__(self, compensator=None, delay_ring=None):
                stage_calls.append((compensator, delay_ring))
                return FakeStage(compensator, delay_ring)

        controller = CompensationController(
            config_port=FakeConfigPort({}),
            identity_provider=lambda: self.identity,
            firmware_provider=lambda: self.firmware,
            mount_port=self.mount,
            profiles=_Exploding('profiles'),
            compensation=_Exploding('compensation'),
            stage_factory=StageFactory(),
        )
        stage, meta = controller.build_generation()
        self.assertIsNone(stage)
        self.assertEqual(meta['reason'], 'disabled')
        self.assertEqual(stage_calls, [])
        self.assertEqual(controller.status(), empty_status())

        ring = object()
        stage, meta = controller.build_generation(delay_ring=ring)
        self.assertIsNotNone(stage)
        self.assertIs(stage.delay_ring, ring)
        self.assertIsNone(stage.compensator)
        self.assertEqual(stage_calls, [(None, ring)])
        self.assertEqual(meta['reason'], 'disabled')
        self.assertIs(controller.reconcile(), False)

        profile = {'profile_id': 'p1'}
        profiles = FakeProfiles(_selection(profile, 'selected', 'p1'))
        store = FakeStore(ap.LoadResult(
            device_key=KEY, document=_profile_doc(),
            profiles=[profile], reason='ok'))
        comp = FakeCompensator('p1')
        controller = CompensationController(
            config_port=FakeConfigPort(
                {'haptic_compensation_enabled': True}),
            identity_provider=lambda: self.identity,
            firmware_provider=lambda: self.firmware,
            mount_port=self.mount,
            store=store,
            profiles=profiles,
            compensator_factory=FakeCompFactory(comp),
            stage_factory=StageFactory(),
        )
        stage, meta = controller.build_generation(delay_ring=ring)
        self.assertEqual(meta['reason'], 'selected')
        self.assertIs(stage.compensator, comp)
        self.assertIs(stage.delay_ring, ring)
        self.assertIs(controller.reconcile(), False)
        status = controller.status()
        self.assertIs(status['active'], False)  # mount stage has no comp yet
        self.assertEqual(status['reason'], 'selected')
        self.assertEqual(stage_calls[-1], (comp, ring))

        no_match_profiles = FakeProfiles(
            _selection(None, 'no_matching_profile', None))
        controller = CompensationController(
            config_port=FakeConfigPort(
                {'haptic_compensation_enabled': True}),
            identity_provider=lambda: self.identity,
            firmware_provider=lambda: self.firmware,
            mount_port=self.mount,
            store=store,
            profiles=no_match_profiles,
            stage_factory=StageFactory(),
        )
        stage, meta = controller.build_generation(delay_ring=ring)
        self.assertIsNotNone(stage)
        self.assertIsNone(stage.compensator)
        self.assertIs(stage.delay_ring, ring)
        self.assertEqual(meta['reason'], 'no_matching_profile')

    def test_reconcile_key_changes_install_uninstall_and_status(self):
        profile = {'profile_id': 'p1'}
        profiles = FakeProfiles(_selection(profile, 'selected', 'p1'))
        store = FakeStore(ap.LoadResult(
            device_key=KEY, document=_profile_doc(),
            profiles=[profile], reason='ok'))
        comp_calls = []

        def factory(profile_arg):
            comp_calls.append(profile_arg)
            return FakeCompensator(profile_arg.get('profile_id', 'p1'))

        config_port = FakeConfigPort(
            {'haptic_compensation_enabled': True})
        mount = FakeMount(FakeStage())
        controller = CompensationController(
            config_port=config_port,
            identity_provider=lambda: self.identity,
            firmware_provider=lambda: self.firmware,
            mount_port=mount,
            store=store,
            profiles=profiles,
            compensator_factory=factory,
        )
        self.assertTrue(controller.reconcile())
        self.assertEqual(len(comp_calls), 1)
        self.assertEqual(len(profiles.select_calls), 1)
        self.assertEqual(controller.status()['reason'], 'selected')
        self.assertEqual(controller.status()['profile_id'], 'p1')
        self.assertFalse(controller.reconcile())
        self.assertEqual(len(profiles.select_calls), 1)

        config_port.values['haptic_compensation_allow_firmware_mismatch'] = True
        self.assertTrue(controller.reconcile())
        self.assertEqual(len(profiles.select_calls), 2)
        self.assertIs(
            profiles.select_calls[-1][3]['allow_firmware_mismatch'], True)
        self.assertFalse(controller.reconcile())

        self.identity = _identity(key='b' * 32)
        self.assertTrue(controller.reconcile())
        self.assertEqual(len(profiles.select_calls), 3)
        self.assertEqual(store.loads[-1], 'b' * 32)
        self.firmware = _firmware(fingerprint='d' * 64)
        self.assertTrue(controller.reconcile())
        self.assertEqual(len(profiles.select_calls), 4)

        config_port.values['haptic_compensation_max_boost_db'] = 4.0
        self.assertTrue(controller.reconcile())
        self.assertEqual(profiles.select_calls[-1][3]['max_boost_db'], 4.0)

        old_comp = mount.stage.compensator
        config_port.values['haptic_compensation_enabled'] = False
        self.assertTrue(controller.reconcile())
        self.assertIsNone(mount.stage.compensator)
        self.assertEqual(old_comp.reset_calls, 1)
        status = controller.status()
        self.assertIs(status['enabled'], False)
        self.assertIs(status['active'], False)
        self.assertEqual(status['reason'], 'disabled')
        self.assertFalse(controller.reconcile())

    def test_reconcile_mount_no_stage_attaches_and_uninstall_resets(self):
        profiles = FakeProfiles(_selection(
            {'profile_id': 'p1'}, 'selected', 'p1'))
        store = FakeStore(ap.LoadResult(
            device_key=KEY, document=_profile_doc(),
            profiles=[{'profile_id': 'p1'}], reason='ok'))
        mount = FakeMount()
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            profiles=profiles, store=store, mount=mount,
            compensator_factory=FakeCompFactory())
        self.assertTrue(controller.reconcile())
        self.assertIsNotNone(mount.stage)
        first = mount.stage.compensator
        self.assertIsNotNone(first)
        self.assertEqual(len(profiles.select_calls), 1)
        self.assertEqual(controller.status()['profile_id'], 'p1')

        # A new config key replaces the comp and resets the old one.
        controller._config_port.values[
            'haptic_compensation_allow_firmware_mismatch'] = True
        self.assertTrue(controller.reconcile())
        second = mount.stage.compensator
        self.assertIsNot(second, first)
        self.assertEqual(first.reset_calls, 1)
        self.assertEqual(second.reset_calls, 0)
        self.assertFalse(controller.reconcile())


class MountResetTests(_ControllerTestCase):
    def test_install_replace_uninstall_return_old_and_reset(self):
        old = FakeCompensator('old')
        new = FakeCompensator('new')
        new2 = FakeCompensator('new2')
        mount = FakeMount(FakeStage(old))
        controller = self._controller(mount=mount)

        self.assertIs(controller.install(new), old)
        self.assertEqual(old.reset_calls, 1)
        self.assertEqual(new.reset_calls, 0)
        self.assertIs(mount.stage.compensator, new)
        self.assertIn(('install', new), mount.calls)

        self.assertIs(controller.replace(new2), new)
        self.assertEqual(new.reset_calls, 1)
        self.assertEqual(new2.reset_calls, 0)
        self.assertIs(mount.stage.compensator, new2)
        self.assertIn(('replace', new2), mount.calls)

        self.assertIs(controller.uninstall(), new2)
        self.assertEqual(new2.reset_calls, 1)
        self.assertIsNone(mount.stage.compensator)
        self.assertIn(('uninstall',), mount.calls)

        # Installing None routes through uninstall; same comp is not reset.
        same = FakeCompensator('same')
        mount.stage.replace_compensator(same)
        controller.install(same)
        self.assertEqual(same.reset_calls, 0)
        controller.install(None)
        self.assertEqual(same.reset_calls, 1)

    def test_reset_failure_is_swallowed(self):
        old = FakeCompensator('old', reset_error=RuntimeError('reset failed'))
        new = FakeCompensator('new')
        mount = FakeMount(FakeStage(old))
        controller = self._controller(mount=mount)
        self.assertIs(controller.install(new), old)
        self.assertEqual(old.reset_calls, 1)
        self.assertIs(mount.stage.compensator, new)

    def test_install_attaches_stage_when_generation_has_none(self):
        mount = FakeMount()
        controller = self._controller(mount=mount)
        new = FakeCompensator('new')
        self.assertIsNone(controller.install(new))
        self.assertIsNotNone(mount.stage)
        self.assertIs(mount.stage.compensator, new)
        self.assertEqual(new.reset_calls, 0)
        self.assertIs(controller.uninstall(), new)
        self.assertEqual(new.reset_calls, 1)
        self.assertIsNotNone(mount.stage)
        self.assertIsNone(mount.stage.compensator)


class StatusTests(_ControllerTestCase):
    def test_status_fixed_schema_order_and_independent_copy(self):
        controller = self._controller(mount=FakeMount())
        controller.store_status({
            'enabled': True,
            'active': True,
            'profile_id': 'p2',
            'reason': 'selected',
            'research_pending': True,
            'delay_samples': 4,
            'errors': 1,
            'error': 'oops',
            'extra': 'ignored',
        })
        status = controller.status()
        self.assertEqual(tuple(status.keys()), STATUS_FIELDS)
        self.assertEqual(status, {
            'enabled': True,
            'active': True,
            'profile_id': 'p2',
            'reason': 'selected',
            'research_pending': True,
            'delay_samples': 4,
            'errors': 1,
            'error': 'oops',
        })
        status['enabled'] = False
        status['profile_id'] = None
        again = controller.status()
        self.assertIs(again['enabled'], True)
        self.assertEqual(again['profile_id'], 'p2')

        controller.store_status('not-a-dict')
        self.assertEqual(controller.status(), empty_status())

    def test_status_merges_stage_and_comp_with_fallbacks(self):
        comp = FakeCompensator(
            'comp-profile', active=True, delay_samples=9, errors=3)
        stage = FakeStage(comp, status_override={
            'compensation_active': False,
            'profile_id': 'stage-profile',
            'compensation_errors': 5,
            'errors': 99,
        })
        controller = self._controller(mount=FakeMount(stage))
        controller.store_status({
            'enabled': True, 'active': True, 'profile_id': None,
            'reason': 'selected', 'research_pending': False,
            'delay_samples': 0, 'errors': 0, 'error': None,
        })
        status = controller.status()
        self.assertEqual(tuple(status.keys()), STATUS_FIELDS)
        self.assertIs(status['active'], False)
        self.assertEqual(status['profile_id'], 'stage-profile')
        self.assertEqual(status['delay_samples'], 9)
        self.assertEqual(status['errors'], 3)

        comp_pid = FakeCompensator('from-comp', delay_samples=2, errors=1)
        stage = FakeStage(comp_pid, status_override={
            'compensation_active': True,
            'profile_id': None,
            'compensation_errors': 7,
        })
        controller = self._controller(mount=FakeMount(stage))
        controller.store_status({'enabled': True, 'active': False,
                                 'profile_id': None, 'reason': 'selected'})
        status = controller.status()
        self.assertIs(status['active'], True)
        self.assertEqual(status['profile_id'], 'from-comp')
        self.assertEqual(status['delay_samples'], 2)
        self.assertEqual(status['errors'], 1)

        # Stage present without a compensator clears active/profile/delay/errors.
        stage = FakeStage(None)
        controller = self._controller(mount=FakeMount(stage))
        controller.store_status({
            'enabled': True, 'active': True, 'profile_id': 'p1',
            'reason': 'selected', 'research_pending': True,
            'delay_samples': 5, 'errors': 4, 'error': None,
        })
        status = controller.status()
        self.assertIs(status['active'], False)
        self.assertIsNone(status['profile_id'])
        self.assertEqual(status['delay_samples'], 0)
        self.assertEqual(status['errors'], 0)
        self.assertIs(status['enabled'], True)
        self.assertEqual(status['reason'], 'selected')
        self.assertIs(status['research_pending'], True)

        # Stage read failures degrade like the legacy implementation.
        bad_stage = FakeStage(
            FakeCompensator('bad', status_error=True), status_error=True)
        controller = self._controller(mount=FakeMount(bad_stage))
        controller.store_status({
            'enabled': True, 'active': True, 'profile_id': 'p1',
            'reason': 'selected', 'research_pending': False,
            'delay_samples': 5, 'errors': 4, 'error': None,
        })
        status = controller.status()
        self.assertIs(status['active'], True)
        self.assertEqual(status['profile_id'], 'p1')
        self.assertEqual(status['delay_samples'], 5)
        self.assertEqual(status['errors'], 4)

        noisy_mount = FakeMount(FakeStage(FakeCompensator('p')))
        noisy_mount.stage_error = RuntimeError('mount failed')
        controller = self._controller(mount=noisy_mount)
        controller.store_status({
            'enabled': True, 'active': True, 'profile_id': 'base',
            'reason': 'selected',
        })
        self.assertEqual(controller.status()['profile_id'], 'base')
        self.assertIsNone(controller.current_stage())

    def test_mark_inactive_preserves_other_fields_and_order(self):
        controller = self._controller(mount=FakeMount())
        controller.store_status({
            'enabled': True,
            'active': True,
            'profile_id': 'p1',
            'reason': 'selected',
            'research_pending': True,
            'delay_samples': 5,
            'errors': 2,
            'error': 'note',
        })
        key_before = controller.current_key
        controller.mark_inactive()
        status = controller.status()
        self.assertEqual(tuple(status.keys()), STATUS_FIELDS)
        self.assertIs(status['active'], False)
        self.assertIsNone(status['profile_id'])
        self.assertEqual(status['delay_samples'], 0)
        self.assertEqual(status['errors'], 0)
        self.assertIs(status['enabled'], True)
        self.assertEqual(status['reason'], 'selected')
        self.assertIs(status['research_pending'], True)
        self.assertEqual(status['error'], 'note')
        self.assertEqual(controller.current_key, key_before)


class ProvenanceAndFailClosedTests(_ControllerTestCase):
    def test_research_pending_provenance_is_merged(self):
        doc = _profile_doc(provenance={
            'kind': 'synthetic',
            'absolute_calibrated': False,
            'research_pending': True,
        })
        comp = FakeCompensator('p1')
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            store=FakeStore(ap.LoadResult(
                device_key=KEY, document=doc,
                profiles=doc['profiles'], reason='ok')),
            profiles=ap,
            compensator_factory=FakeCompFactory(comp),
        )
        self.assertTrue(controller.reconcile())
        status = controller.status()
        self.assertEqual(status['reason'], 'selected')
        self.assertIs(status['research_pending'], True)
        self.assertIs(status['active'], True)
        self.assertEqual(status['profile_id'], 'p1')

    def test_absolute_calibration_without_external_evidence_fails_closed(self):
        doc = _profile_doc(
            provenance={
                'kind': 'external_wav',
                'absolute_calibrated': True,
                'research_pending': False,
            },
            absolute=True,
        )
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            store=FakeStore(ap.LoadResult(
                device_key=KEY, document=doc,
                profiles=doc['profiles'], reason='ok')),
            profiles=ap,
            compensator_factory=FakeCompFactory(
                error=AssertionError('must not build compensator')),
        )
        self.assertTrue(controller.reconcile())
        status = controller.status()
        self.assertIs(status['enabled'], True)
        self.assertIs(status['active'], False)
        self.assertIsNone(status['profile_id'])
        self.assertEqual(
            status['reason'],
            'absolute_calibration_requires_external_evidence')
        self.assertIsNone(status['error'])
        self.assertIsNotNone(self.mount)
        self.assertIsNone(self.mount.stage.compensator)

    def test_allow_firmware_mismatch_controls_firmware_gate(self):
        doc = _profile_doc()
        result = ap.LoadResult(
            device_key=KEY, document=doc,
            profiles=doc['profiles'], reason='ok')
        self.firmware = _firmware(usable=False)
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            store=FakeStore(result), profiles=ap)
        _comp, meta = controller.evaluate()
        self.assertEqual(meta['reason'], 'firmware_unusable')
        self.assertIsNone(meta['profile_id'])

        comp = FakeCompensator('p1')
        controller = self._controller(
            {
                'haptic_compensation_enabled': True,
                'haptic_compensation_allow_firmware_mismatch': True,
            },
            store=FakeStore(result), profiles=ap,
            compensator_factory=FakeCompFactory(comp))
        got, meta = controller.evaluate()
        self.assertIs(got, comp)
        self.assertEqual(meta['reason'], 'selected')
        self.assertEqual(meta['profile_id'], 'p1')

    def test_nonfinite_block_bypasses_and_status_reports_errors(self):
        doc = _profile_doc(left={'delay_samples': 4})
        comp = None
        mount = FakeMount(FakeStage())
        store = FakeStore(ap.LoadResult(
            device_key=KEY, document=doc,
            profiles=doc['profiles'], reason='ok'))
        controller = self._controller(
            {'haptic_compensation_enabled': True},
            store=store, profiles=ap, mount=mount)
        self.assertTrue(controller.reconcile())
        comp = mount.stage.compensator
        self.assertIsNotNone(comp)
        status = controller.status()
        self.assertIs(status['active'], True)
        self.assertEqual(status['delay_samples'], 4)
        self.assertEqual(status['errors'], 0)

        left = np.array([float('nan'), 1.0, -2.0], dtype=np.float64)
        right = np.array([float('inf'), 0.5, 0.25], dtype=np.float64)
        out_l, out_r, applied = comp.process(left, right)
        self.assertIs(applied, False)
        self.assertTrue(np.all(np.isfinite(out_l)))
        self.assertTrue(np.all(np.isfinite(out_r)))
        status = controller.status()
        self.assertIs(status['active'], True)
        self.assertEqual(status['errors'], 1)
        self.assertEqual(status['delay_samples'], 4)


class StageMountPortTests(unittest.TestCase):
    def test_adapter_uses_render_session_stage_preserves_ring_and_resets(self):
        lock = threading.RLock()
        session = RenderSession(
            audio_io_lock=lock, audio_process_lock=threading.RLock())
        old = FakeCompensator('old')
        ring = object()
        stage = HapticOutputStage(compensator=old, delay_ring=ring)
        session.initialize(GenerationSnapshot(4, output_stage=stage))
        port = StageMountPort(session=session, audio_io_lock=lock)
        controller = CompensationController(
            config_port=FakeConfigPort({}), mount_port=port)

        self.assertIs(port.current_stage(), stage)
        self.assertEqual(port.current_token(), 4)
        self.assertEqual(controller.current_token(), 4)
        self.assertIs(controller.current_stage(), stage)

        new = FakeCompensator('new')
        self.assertIs(controller.install(new), old)
        self.assertEqual(old.reset_calls, 1)
        self.assertIs(stage.compensator, new)
        self.assertIs(stage.delay_ring, ring)

        new2 = FakeCompensator('new2')
        self.assertIs(controller.replace(new2), new)
        self.assertEqual(new.reset_calls, 1)
        self.assertIs(stage.compensator, new2)
        self.assertIs(stage.delay_ring, ring)

        self.assertIs(controller.uninstall(), new2)
        self.assertEqual(new2.reset_calls, 1)
        self.assertIsNone(stage.compensator)
        self.assertIs(stage.delay_ring, ring)

        # A generation without an output stage gets a fresh HapticOutputStage.
        session2 = RenderSession(
            audio_io_lock=lock, audio_process_lock=threading.RLock())
        session2.initialize(GenerationSnapshot(9))
        port2 = StageMountPort(session=session2, audio_io_lock=lock)
        controller2 = CompensationController(
            config_port=FakeConfigPort({}), mount_port=port2)
        self.assertIsNone(port2.current_stage())
        new3 = FakeCompensator('new3')
        self.assertIsNone(controller2.install(new3))
        stage2 = session2.current().output_stage
        self.assertIsInstance(stage2, HapticOutputStage)
        self.assertIs(stage2.compensator, new3)
        self.assertEqual(controller2.current_token(), 9)
        self.assertIs(controller2.uninstall(), new3)
        self.assertEqual(new3.reset_calls, 1)
        self.assertIs(session2.current().output_stage, stage2)
        self.assertIsNone(stage2.compensator)


class LimitsSingleSourceTests(unittest.TestCase):
    def test_shared_limits_are_single_source_objects(self):
        self.assertIs(ac.SAMPLE_RATE, limits.SAMPLE_RATE)
        self.assertIs(ap.SAMPLE_RATE, limits.SAMPLE_RATE)
        self.assertIs(ac.MAX_BIQUADS, limits.MAX_BIQUADS)
        self.assertIs(ap.MAX_BIQUADS_USB, limits.MAX_BIQUADS)
        self.assertEqual(ac.MAX_BIQUADS, 4)
        self.assertEqual(ap.MAX_BIQUADS_BT, 2)
        self.assertIs(ac.MAX_FIR_TAPS, limits.MAX_FIR_TAPS)
        self.assertIs(ap.MAX_FIR_TAPS, limits.MAX_FIR_TAPS)
        self.assertIs(ac.MAX_DELAY_SAMPLES, limits.MAX_DELAY_SAMPLES)
        self.assertIs(ap.MAX_DELAY_SAMPLES, limits.MAX_DELAY_SAMPLES)
        self.assertIs(ac.MIN_GAIN_DB, limits.MIN_GAIN_DB)
        self.assertIs(ap.MIN_GAIN_DB, limits.MIN_GAIN_DB)
        self.assertIs(ac.MAX_GAIN_DB, limits.MAX_GAIN_DB)
        self.assertIs(ap.MAX_GAIN_DB, limits.MAX_GAIN_DB)
        self.assertIs(ac.POLE_LIMIT, limits.POLE_LIMIT)
        self.assertIs(ap.POLE_LIMIT, limits.POLE_LIMIT)
        self.assertIs(ap.HARD_MAX_BOOST_DB, limits.HARD_MAX_BOOST_DB)
        self.assertIs(ap.DEFAULT_CONFIG_MAX_BOOST_DB,
                      limits.DEFAULT_CONFIG_MAX_BOOST_DB)
        self.assertIs(ap.DEFAULT_HEADROOM_DB,
                      limits.DEFAULT_HEADROOM_DB)
        self.assertIs(ap.MAX_CONFIG_BOOST_DB,
                      limits.MAX_CONFIG_BOOST_DB)
        self.assertIs(ap.MAX_CONFIG_HEADROOM_DB,
                      limits.MAX_CONFIG_HEADROOM_DB)
        self.assertEqual(limits.MAX_FIR_TAPS, 128)
        self.assertEqual(limits.MAX_DELAY_SAMPLES, 1024)
        self.assertEqual(limits.MIN_GAIN_DB, -24.0)
        self.assertEqual(limits.MAX_GAIN_DB, 12.0)


class StdlibOnlyImportTests(unittest.TestCase):
    def test_controller_limits_and_audit_modules_import_without_numpy(self):
        script = (
            'import sys; import ds5.compensation_controller; '
            'assert "numpy" not in sys.modules; '
            'import ds5.actuator_limits as l; '
            'assert "numpy" not in sys.modules; '
            'import ds5.actuator_profiles as a; '
            'assert "numpy" not in sys.modules; '
            'import ds5.actuator_compensation as c; '
            'assert "numpy" not in sys.modules; '
            'import ds5.haptic_output_stage as s; '
            'assert "numpy" not in sys.modules; '
            'assert a.MAX_FIR_TAPS is c.MAX_FIR_TAPS is l.MAX_FIR_TAPS; '
            'print("ok")')
        result = subprocess.run(
            [sys.executable, '-c', script], cwd=str(_ROOT),
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(result.stdout.strip(), 'ok')


if __name__ == '__main__':
    unittest.main()
