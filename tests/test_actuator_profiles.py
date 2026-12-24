"""Tests for actuator profile schema, storage security and selection (ADR-0018)."""
from __future__ import annotations

import copy
import json
import math
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import actuator_profiles as ap  # noqa: E402
from ds5 import config as config_mod  # noqa: E402
from ds5.device_identity import (  # noqa: E402
    FIRMWARE_SOURCE_BRIDGE_LIVE,
    FIRMWARE_SOURCE_BRIDGE_LOCAL,
    FIRMWARE_SOURCE_STATIC_CACHE,
    FIRMWARE_SOURCE_SYNTHETIC,
    FIRMWARE_SOURCE_UNKNOWN,
    FIRMWARE_SOURCE_USB_LIVE,
    DeviceIdentity,
    FirmwareSnapshot,
)

KEY = 'a' * 32
KEY2 = 'b' * 32
FW_FP = 'c' * 64


def channel(**overrides):
    value = {
        'polarity': 1,
        'gain_db': 0.0,
        'delay_samples': 0,
        'biquads': [],
        'fir': [],
    }
    value.update(overrides)
    return value


def biquad(b0=1.0, b1=0.0, b2=0.0, a0=1.0, a1=0.0, a2=0.0, **extra):
    value = {'b0': b0, 'b1': b1, 'b2': b2, 'a0': a0, 'a1': a1, 'a2': a2}
    value.update(extra)
    return value


def peaking_biquad(f0, q, gain_db, fs=48000):
    omega = 2.0 * math.pi * f0 / fs
    alpha = math.sin(omega) / (2.0 * q)
    a_lin = 10.0 ** (gain_db / 40.0)
    b0 = 1.0 + alpha * a_lin
    b1 = -2.0 * math.cos(omega)
    b2 = 1.0 - alpha * a_lin
    a0 = 1.0 + alpha / a_lin
    a1 = -2.0 * math.cos(omega)
    a2 = 1.0 - alpha / a_lin
    return {
        'b0': b0 / a0, 'b1': b1 / a0, 'b2': b2 / a0,
        'a0': 1.0, 'a1': a1 / a0, 'a2': a2 / a0,
        'q': q,
    }


def peaking_biquad_for_poles(f0, pole_radius, gain_db, fs=48000):
    """Build a peaking biquad whose denominator poles have exact radius."""
    omega = 2.0 * math.pi * f0 / fs
    r2 = pole_radius * pole_radius
    a_lin = 10.0 ** (gain_db / 40.0)
    alpha = a_lin * (1.0 - r2) / (1.0 + r2)
    q = math.sin(omega) / (2.0 * alpha)
    return peaking_biquad(f0, q, gain_db, fs=fs)


def write_profile_file(path, data):
    path = Path(path)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding='utf-8')
    os.chmod(path, 0o600)
    return path


def profile(**overrides):
    value = {
        'profile_id': 'p1',
        'max_boost_db': 6.0,
        'max_cut_db': 24.0,
        'band_hz': [20.0, 1500.0],
        'left': channel(),
        'right': channel(),
        'crosstalk': {'lr_db': None, 'rl_db': None, 'compensated': False},
        'sensitivity': {'relative_lr_db': 0.0, 'absolute_calibrated': False},
    }
    value.update(overrides)
    return value


def document(profiles=None, *, transport='usb', key=KEY,
             firmware_fingerprint='', provenance=None, model='DualSense'):
    return {
        'schema': 1,
        'controller_key': key,
        'model': model,
        'transport': transport,
        'firmware_fingerprint': firmware_fingerprint,
        'provenance': provenance or {
            'kind': 'synthetic',
            'absolute_calibrated': False,
            'research_pending': False,
        },
        'profiles': profiles if profiles is not None else [profile()],
    }


def identity(transport='usb', *, model='DualSense', key=KEY):
    return DeviceIdentity(device_key=key, source='usb_serial', model=model,
                          transport=transport, link_kind='usb_wired')


def live_firmware(fingerprint=FW_FP, source=FIRMWARE_SOURCE_USB_LIVE,
                  usable=True):
    return FirmwareSnapshot(source=source, fingerprint=fingerprint,
                            usable_for_profile=usable)


class SchemaValidationTests(unittest.TestCase):
    def test_valid_documents_and_normalization(self):
        usb = ap.validate_document(document())
        self.assertEqual(usb['schema'], 1)
        self.assertEqual(usb['profiles'][0]['band_hz'], [20.0, 1500.0])
        self.assertEqual(usb['profiles'][0]['crosstalk']['compensated'], False)
        bt_doc = document(
            [profile(band_hz=[20.0, 1000.0])], transport='bt')
        bt = ap.validate_document(bt_doc)
        self.assertEqual(bt['transport'], 'bt')
        virtual = ap.validate_document(document(
            [profile(band_hz=[20.0, 1000.0])],
            transport='bt_bridge_virtual_usb'))
        self.assertEqual(virtual['transport'], 'bt_bridge_virtual_usb')
        # Nested channels layout and omitted optional declarations normalize
        # to the canonical flat schema.
        nested = profile()
        nested['channels'] = {'left': nested.pop('left'),
                              'right': nested.pop('right')}
        nested.pop('max_cut_db')
        nested.pop('band_hz')
        normalized = ap.validate_profile(nested, transport='usb',
                                         provenance=document()['provenance'])
        self.assertNotIn('channels', normalized)
        self.assertIn('left', normalized)
        self.assertEqual(normalized['max_cut_db'], 24.0)
        self.assertEqual(normalized['band_hz'], [20.0, 1500.0])

    def _assert_reject(self, doc, code=None):
        with self.assertRaises(ap.ProfileValidationError) as caught:
            ap.validate_document(doc)
        if code is not None:
            self.assertEqual(caught.exception.code, code,
                             msg=str(caught.exception))
            self.assertIn(code, str(caught.exception))
        return caught.exception

    def test_top_level_unknown_missing_and_field_values(self):
        doc = document()
        doc['extra'] = 1
        self._assert_reject(doc, 'unknown_field')
        doc = document()
        del doc['provenance']
        self._assert_reject(doc, 'missing_field')
        for schema in (2, 0, '1', True, 1.0, None):
            doc = document()
            doc['schema'] = schema
            self._assert_reject(doc)
        for bad_key in ('A' * 32, 'a' * 31, 'a' * 33, 'g' * 32, '', None):
            doc = document(key=bad_key)
            self._assert_reject(doc, 'invalid_controller_key')
        self._assert_reject(document(model='Unknown'), 'invalid_model')
        self._assert_reject(document(transport='wifi'), 'invalid_transport')
        for bad_fp in ('a' * 63, 'A' * 64, 'z' * 64, 123, None):
            self._assert_reject(document(firmware_fingerprint=bad_fp),
                                'invalid_firmware_fingerprint')

    def test_provenance_strictness(self):
        bad_kinds = ('hardware', '', None, 1)
        for kind in bad_kinds:
            prov = {'kind': kind, 'absolute_calibrated': False,
                    'research_pending': False}
            self._assert_reject(document(provenance=prov),
                                'invalid_provenance_kind')
        for field, value in (('absolute_calibrated', 1),
                             ('research_pending', 0),
                             ('absolute_calibrated', 'false')):
            prov = {'kind': 'synthetic', 'absolute_calibrated': False,
                    'research_pending': False}
            prov[field] = value
            self._assert_reject(document(provenance=prov),
                                'invalid_boolean')
        prov = {'kind': 'synthetic', 'absolute_calibrated': False,
                'research_pending': False, 'serial': 'SECRET1234'}
        self._assert_reject(document(provenance=prov), 'unknown_field')
        prov = {'kind': 'synthetic', 'absolute_calibrated': False}
        self._assert_reject(document(provenance=prov), 'missing_field')

    def test_profiles_count_unique_ids_and_unknown_profile_keys(self):
        many = [profile(profile_id=f'p{i}') for i in range(9)]
        self._assert_reject(document(many), 'too_many_profiles')
        eight = [profile(profile_id=f'p{i}') for i in range(8)]
        self.assertEqual(len(ap.validate_document(document(eight))['profiles']), 8)
        self._assert_reject(
            document([profile(profile_id='p1'), profile(profile_id='p1')]),
            'duplicate_profile_id')
        for bad_id in ('', 'has space', '-leading', 'a/b', 'a' * 65, 1, None):
            self._assert_reject(document([profile(profile_id=bad_id)]),
                                'invalid_profile_id')
        bad = profile(profile_id='p1', serial='RAW-SERIAL')
        self._assert_reject(document([bad]), 'unknown_field')
        bad_channel = profile(left=channel(extra=1))
        self._assert_reject(document([bad_channel]), 'unknown_field')
        bad_bq = profile(left=channel(biquads=[biquad(extra=1)]))
        self._assert_reject(document([bad_bq]), 'unknown_field')

    def test_nonfinite_numbers_are_rejected(self):
        for value in (float('nan'), float('inf'), float('-inf')):
            self._assert_reject(
                document([profile(left=channel(gain_db=value))]),
                'invalid_number')
            self._assert_reject(
                document([profile(left=channel(
                    biquads=[biquad(b0=value)]))]),
                'invalid_number')
            self._assert_reject(
                document([profile(max_boost_db=value)]),
                'invalid_number')
            self._assert_reject(
                document([profile(left=channel(fir=[value]))]),
                'invalid_number')


class ProfileConstraintTests(unittest.TestCase):
    def _assert_reject(self, prof, code=None, transport='usb',
                       provenance=None, external_evidence=False,
                       max_boost_db=None, headroom_db=None):
        with self.assertRaises(ap.ProfileValidationError) as caught:
            ap.validate_profile(
                prof, transport=transport,
                provenance=provenance or document()['provenance'],
                external_evidence=external_evidence,
                max_boost_db=max_boost_db, headroom_db=headroom_db)
        if code is not None:
            self.assertEqual(caught.exception.code, code,
                             msg=str(caught.exception))
        return caught.exception

    def test_polarity_gain_and_delay_bounds(self):
        for bad in (0, 2, -2, 0.5):
            self._assert_reject(profile(left=channel(polarity=bad)),
                                'invalid_polarity')
        for bad in (True, '1'):
            self._assert_reject(profile(left=channel(polarity=bad)),
                                'invalid_number')
        for good in (-24.0, 12.0, -24, 12):
            # -24 dB is the maximum attenuation; +12 dB exceeds the effective
            # default boost cap only when declared max_boost allows it.
            prof = profile(left=channel(gain_db=good),
                           max_boost_db=12.0)
            if good > 0:
                self._assert_reject(prof, 'boost_exceeds_limit',
                                    max_boost_db=12.0, headroom_db=0.0)
            else:
                ap.validate_profile(prof, transport='usb',
                                    provenance=document()['provenance'])
        for bad in (-24.01, 12.01, float('nan')):
            self._assert_reject(profile(left=channel(gain_db=bad)))
        for good in (0, 1024):
            ap.validate_profile(profile(left=channel(delay_samples=good)),
                                transport='usb',
                                provenance=document()['provenance'])
        for bad in (-1, 1025, 1.5, True, '2'):
            self._assert_reject(profile(left=channel(delay_samples=bad)),
                                'delay_out_of_range' if bad in (-1, 1025)
                                else 'invalid_integer')

    def test_biquad_constraints_and_poles(self):
        usb_max = profile(left=channel(biquads=[biquad() for _ in range(4)]))
        ap.validate_profile(usb_max, transport='usb',
                            provenance=document()['provenance'])
        self._assert_reject(
            profile(left=channel(biquads=[biquad() for _ in range(5)])),
            'too_many_biquads')
        bt_two = profile(
            left=channel(biquads=[peaking_biquad(50, 1.0, 0.5)] * 2),
            band_hz=[20.0, 1000.0])
        ap.validate_profile(bt_two, transport='bt',
                            provenance=document()['provenance'])
        self._assert_reject(
            profile(left=channel(biquads=[peaking_biquad(50, 1.0, 0.5)] * 3),
                    band_hz=[20.0, 1000.0]),
            'too_many_biquads', transport='bt')
        self._assert_reject(
            profile(left=channel(biquads=[biquad(a0=2.0)])),
            'invalid_biquad_a0')
        self._assert_reject(
            profile(left=channel(biquads=[biquad(a0=1.000001)])),
            'invalid_biquad_a0')
        self._assert_reject(
            profile(left=channel(biquads=[biquad(b0=float('inf'))])),
            'invalid_number')
        # Unstable pole (|p| > 1).
        self._assert_reject(
            profile(left=channel(biquads=[biquad(a1=0.0, a2=1.01)])),
            'unstable_biquad')
        # Pole strictly must be < 1 - 1e-6; 1 - 0.5e-6 is rejected.
        pole = (1.0 - 0.5e-6) ** 2
        self._assert_reject(
            profile(left=channel(biquads=[biquad(a1=0.0, a2=pole)])),
            'unstable_biquad')
        # Just inside the limit is accepted (a real pole at 0.9); the
        # numerator is scaled so the full-band 20 Hz..Nyquist response stays
        # within the default +3 dB boost / -24 dB cut limits.
        ap.validate_profile(
            profile(left=channel(biquads=[biquad(b0=0.19, a1=0.0, a2=0.81)])),
            transport='usb', provenance=document()['provenance'])
        # Coefficient list form is accepted too.
        ap.validate_profile(
            profile(left=channel(biquads=[[1.0, 0.0, 0.0, 1.0, 0.0, 0.0]])),
            transport='usb', provenance=document()['provenance'])

    def test_fir_constraints(self):
        taps = [0.0] * 128
        taps[0] = 1.0
        ap.validate_profile(profile(left=channel(fir=taps)),
                            transport='usb',
                            provenance=document()['provenance'])
        self._assert_reject(
            profile(left=channel(fir=taps + [0.0])), 'too_many_fir_taps')
        self._assert_reject(
            profile(left=channel(fir=[0.5, 0.5]),
                    band_hz=[20.0, 1000.0]), 'fir_not_allowed_for_bt',
            transport='bt')
        self._assert_reject(
            profile(left=channel(fir=[0.5]), band_hz=[20.0, 1000.0]),
            'fir_not_allowed_for_bt', transport='bt_bridge_virtual_usb')
        # Empty FIR list is fine for BT.
        ap.validate_profile(
            profile(left=channel(fir=[]), band_hz=[20.0, 1000.0]),
            transport='bt', provenance=document()['provenance'])

    def test_band_constraints(self):
        for transport, max_hz in (('usb', 1500.0), ('bt', 1000.0),
                                  ('bt_bridge_virtual_usb', 1000.0)):
            ok = profile(band_hz=[20.0, max_hz])
            ap.validate_profile(ok, transport=transport,
                                provenance=document()['provenance'])
            self._assert_reject(
                profile(band_hz=[20.0, max_hz + 1.0]),
                'band_out_of_range', transport=transport)
            self._assert_reject(
                profile(band_hz=[19.0, max_hz]),
                'band_out_of_range', transport=transport)
            self._assert_reject(
                profile(band_hz=[max_hz, 20.0]),
                'invalid_band', transport=transport)
        self._assert_reject(profile(band_hz=[20.0]),
                            'invalid_band')

    def test_boost_limit_headroom_and_cut_limit(self):
        # Default configured cap = min(6, 6, 6) - 3 = 3 dB.
        ap.validate_profile(profile(left=channel(gain_db=2.9)),
                            transport='usb',
                            provenance=document()['provenance'])
        self._assert_reject(profile(left=channel(gain_db=3.1)),
                            'boost_exceeds_limit')
        # Headroom override: 6 - 1 = 5 dB.
        ap.validate_profile(
            profile(left=channel(gain_db=4.9)), transport='usb',
            provenance=document()['provenance'], headroom_db=1.0)
        self._assert_reject(
            profile(left=channel(gain_db=5.1)), 'boost_exceeds_limit',
            headroom_db=1.0)
        # Config max boost override: min(4, 6, 6) - 3 = 1 dB.
        ap.validate_profile(
            profile(left=channel(gain_db=0.9)), transport='usb',
            provenance=document()['provenance'], max_boost_db=4.0)
        self._assert_reject(
            profile(left=channel(gain_db=1.1)), 'boost_exceeds_limit',
            max_boost_db=4.0)
        # Profile declaration is part of the min.
        ap.validate_profile(
            profile(left=channel(gain_db=2.9), max_boost_db=6.0),
            transport='usb', provenance=document()['provenance'])
        ap.validate_profile(
            profile(left=channel(gain_db=2.9), max_boost_db=3.0),
            transport='usb', provenance=document()['provenance'],
            headroom_db=0.0)
        self._assert_reject(
            profile(left=channel(gain_db=3.1), max_boost_db=3.0),
            'boost_exceeds_limit', headroom_db=0.0)
        # Maximum cut / attenuation.
        ap.validate_profile(
            profile(left=channel(gain_db=-24.0)), transport='usb',
            provenance=document()['provenance'])
        self._assert_reject(profile(left=channel(gain_db=-24.01)),
                            'gain_out_of_range')
        self._assert_reject(
            profile(left=channel(gain_db=-12.0), max_cut_db=10.0),
            'cut_exceeds_limit')
        ap.validate_profile(
            profile(left=channel(gain_db=-10.0), max_cut_db=10.0),
            transport='usb', provenance=document()['provenance'])

    def test_crosstalk_rules(self):
        for good in (None, -60.0, -12.5, 0.0):
            prof = profile(crosstalk={'lr_db': good, 'rl_db': good,
                                      'compensated': False})
            ap.validate_profile(prof, transport='usb',
                                provenance=document()['provenance'])
        for bad in (-60.1, 0.1, 1):
            self._assert_reject(
                profile(crosstalk={'lr_db': bad, 'rl_db': None,
                                   'compensated': False}),
                'invalid_crosstalk')
        for bad in (float('nan'), 'x'):
            self._assert_reject(
                profile(crosstalk={'lr_db': bad, 'rl_db': None,
                                   'compensated': False}),
                'invalid_number')
        exc = self._assert_reject(
            profile(crosstalk={'lr_db': -20.0, 'rl_db': -20.0,
                               'compensated': True}))
        self.assertEqual(exc.code, 'unsupported_crosstalk_compensation')
        self.assertIn('unsupported_crosstalk_compensation', str(exc))
        self._assert_reject(
            profile(crosstalk={'lr_db': None, 'rl_db': None,
                               'compensated': 1}),
            'invalid_boolean')

    def test_absolute_calibration_and_external_evidence(self):
        prov_false = document()['provenance']
        prov_true = {'kind': 'external_wav', 'absolute_calibrated': True,
                     'research_pending': False}
        prof = profile(sensitivity={'relative_lr_db': 0.0,
                                    'absolute_calibrated': True})
        self._assert_reject(prof, 'absolute_calibration_unsupported',
                            provenance=prov_false)
        self._assert_reject(
            prof, 'absolute_calibration_requires_external_evidence',
            provenance=prov_true, external_evidence=False)
        ap.validate_profile(prof, transport='usb', provenance=prov_true,
                            external_evidence=True)
        # Document default external_evidence is False.
        doc = document([prof], provenance=prov_true)
        with self.assertRaises(ap.ProfileValidationError):
            ap.validate_document(doc)
        ap.validate_document(doc, external_evidence=True)
        self._assert_reject(
            profile(sensitivity={'relative_lr_db': 61.0}),
            'invalid_sensitivity')
        self._assert_reject(
            profile(sensitivity={'relative_lr_db': 0.0,
                                 'absolute_calibrated': 1}),
            'invalid_boolean')

    def test_bt_q_and_high_frequency_constraints(self):
        # Effective derived Q <= 2 allowed, > 2 rejected.
        ap.validate_profile(
            profile(left=channel(biquads=[peaking_biquad(50, 1.8, 1.0)]),
                    band_hz=[20.0, 1000.0]),
            transport='bt', provenance=document()['provenance'])
        self._assert_reject(
            profile(left=channel(biquads=[peaking_biquad(50, 2.5, 1.0)]),
                    band_hz=[20.0, 1000.0]),
            'bt_q_exceeds_limit', transport='bt')
        self._assert_reject(
            profile(left=channel(biquads=[peaking_biquad(50, 2.5, 1.0)]),
                    band_hz=[20.0, 1000.0]),
            'bt_q_exceeds_limit', transport='bt_bridge_virtual_usb')
        # A valid low-frequency boost that returns to 0 dB above 1 kHz.
        ap.validate_profile(
            profile(left=channel(biquads=[peaking_biquad(50, 1.0, 2.0)]),
                    right=channel(biquads=[peaking_biquad(50, 1.0, 2.0)]),
                    band_hz=[20.0, 1000.0]),
            transport='bt', provenance=document()['provenance'])
        # Flat positive gain boosts > 1 kHz and is rejected for BT.
        exc = self._assert_reject(
            profile(left=channel(gain_db=1.0), band_hz=[20.0, 1000.0]),
            transport='bt')
        self.assertIn(exc.code, ('bt_high_frequency_boost',
                                 'bt_high_frequency_relative_boost'))
        # Peaking boost at 2 kHz: rejected for BT even though >1 kHz is
        # outside the nominal band.
        self._assert_reject(
            profile(left=channel(biquads=[peaking_biquad(2000, 1.0, 2.0)]),
                    band_hz=[20.0, 1000.0]),
            transport='bt')
        # Absolute response stays <= 0 dB but relative to 1 kHz rises > 0 dB:
        # overall -6 dB plus +5 dB peaking at 2 kHz.
        relative_bq = peaking_biquad(2000, 1.0, 5.0)
        relative_bq.pop('q')
        prof = profile(
            left=channel(gain_db=-6.0, biquads=[relative_bq]),
            band_hz=[20.0, 1000.0])
        exc = self._assert_reject(prof, transport='bt')
        self.assertIn(exc.code, ('bt_high_frequency_boost',
                                 'bt_high_frequency_relative_boost'))

    def test_bt_derived_q_cannot_be_bypassed_by_self_report(self):
        malicious = peaking_biquad(23852.0, 2373.0, 14.0)
        malicious['q'] = 1.5
        for transport in ('bt', 'bt_bridge_virtual_usb'):
            with self.subTest(transport=transport):
                exc = self._assert_reject(
                    profile(left=channel(biquads=[malicious]),
                            band_hz=[20.0, 1000.0]),
                    'bt_q_exceeds_limit', transport=transport)
                self.assertIn('derived Q', str(exc))
        # Derived Q is within the limit but the self-reported q disagrees.
        inconsistent = peaking_biquad(50.0, 1.0, 0.5)
        inconsistent['q'] = 0.5
        self._assert_reject(
            profile(left=channel(biquads=[inconsistent]),
                    band_hz=[20.0, 1000.0]),
            'bt_q_mismatch', transport='bt')
        # Matching q (within approximation tolerance) and omitted q pass.
        consistent = peaking_biquad(50.0, 1.8, 1.0)
        ap.validate_profile(
            profile(left=channel(biquads=[consistent]),
                    band_hz=[20.0, 1000.0]),
            transport='bt', provenance=document()['provenance'])
        no_q = peaking_biquad(50.0, 1.8, 1.0)
        no_q.pop('q')
        ap.validate_profile(
            profile(left=channel(biquads=[no_q]), band_hz=[20.0, 1000.0]),
            transport='bt', provenance=document()['provenance'])

    def test_narrow_peaks_and_full_band_usb_boost_rejected(self):
        # Pole radius 0.999987818 at 1493.86 Hz (between the old sparse grid
        # points) produces a ~30 dB narrow peak.
        narrow = peaking_biquad_for_poles(1493.86, 0.999987818, 30.0)
        peak = ap.profile_response_db(
            profile(left=channel(biquads=[narrow])), 'left',
            [1493.86])[0]
        self.assertGreater(peak, 20.0)
        exc = self._assert_reject(
            profile(left=channel(biquads=[narrow]), max_boost_db=6.0),
            'boost_exceeds_limit', transport='usb')
        self.assertIn('boost', str(exc))
        # A 10 kHz narrow peak is well outside the old 20-1500 Hz grid but
        # must still obey the full-band effective boost ceiling.
        usb_high = profile(left=channel(
            biquads=[peaking_biquad(10000.0, 5.0, 80.0)]))
        self.assertGreater(
            ap.profile_response_db(usb_high, 'left', [10000.0])[0], 60.0)
        self._assert_reject(usb_high, 'boost_exceeds_limit',
                            transport='usb')
        # BT full-band check catches a >1 kHz narrow peak even when the
        # in-band response is flat.
        bt_high_bq = peaking_biquad(12000.0, 0.5, 1.0)
        bt_high_bq.pop('q')
        bt_high = profile(left=channel(biquads=[bt_high_bq]),
                          band_hz=[20.0, 1000.0])
        exc = self._assert_reject(bt_high, transport='bt')
        self.assertIn(exc.code, ('bt_high_frequency_boost',
                                 'bt_high_frequency_relative_boost'))

    def test_regular_usb_and_bt_profiles_pass_full_band_checks(self):
        usb_prof = profile(
            left=channel(biquads=[peaking_biquad(50.0, 1.5, 1.0)]),
            right=channel(biquads=[peaking_biquad(50.0, 1.5, 1.0)]))
        ap.validate_profile(usb_prof, transport='usb',
                            provenance=document()['provenance'])
        usb_mid = profile(
            left=channel(biquads=[peaking_biquad(5000.0, 1.0, 2.0)]),
            right=channel())
        ap.validate_profile(usb_mid, transport='usb',
                            provenance=document()['provenance'])
        for transport in ('bt', 'bt_bridge_virtual_usb'):
            with self.subTest(transport=transport):
                bt_prof = profile(
                    left=channel(biquads=[peaking_biquad(50.0, 1.5, 1.0)]),
                    right=channel(biquads=[peaking_biquad(50.0, 1.5, 1.0)]),
                    band_hz=[20.0, 1000.0])
                ap.validate_profile(bt_prof, transport=transport,
                                    provenance=document()['provenance'])

    def test_absolute_calibration_fails_closed_without_evidence(self):
        prov_true = {'kind': 'external_wav', 'absolute_calibrated': True,
                     'research_pending': False}
        prof_abs = profile(sensitivity={'relative_lr_db': 0.0,
                                        'absolute_calibrated': True})
        for doc in (document([profile()], provenance=prov_true),
                    document([prof_abs], provenance=prov_true)):
            for evidence in (False, None):
                with self.subTest(evidence=evidence):
                    with self.assertRaises(ap.ProfileValidationError) as caught:
                        ap.validate_document(doc, external_evidence=evidence)
                    self.assertEqual(
                        caught.exception.code,
                        'absolute_calibration_requires_external_evidence')
        for evidence in (False, None):
            with self.assertRaises(ap.ProfileValidationError) as caught:
                ap.validate_profile(
                    profile(), transport='usb', provenance=prov_true,
                    external_evidence=evidence)
            self.assertEqual(
                caught.exception.code,
                'absolute_calibration_requires_external_evidence')
        # Internal test-only parameter can still allow absolute documents.
        ap.validate_document(document([prof_abs], provenance=prov_true),
                             external_evidence=True)
        ap.validate_profile(prof_abs, transport='usb',
                            provenance=prov_true, external_evidence=True)

    def test_limit_overrides_validated_and_negative_headroom_rejected(self):
        with self.assertRaises(ap.ProfileValidationError) as caught:
            ap.effective_max_boost_db(6.0, headroom_db=-5.0)
        self.assertEqual(caught.exception.code, 'headroom_out_of_range')
        prov = document()['provenance']
        doc = document()
        for headroom in (-0.01, -10.0, 12.01):
            with self.subTest(headroom=headroom):
                for call in (
                    lambda: ap.effective_max_boost_db(6.0,
                                                      headroom_db=headroom),
                    lambda: ap.validate_profile(
                        profile(left=channel(gain_db=10.0)),
                        transport='usb', provenance=prov,
                        headroom_db=headroom),
                    lambda: ap.validate_document(doc, headroom_db=headroom),
                    lambda: ap.select_profile(
                        doc, identity(), live_firmware(),
                        headroom_db=headroom),
                ):
                    with self.assertRaises(ap.ProfileValidationError):
                        call()
        for max_boost in (-0.01, 12.01, 13.0):
            with self.subTest(max_boost=max_boost):
                for call in (
                    lambda: ap.effective_max_boost_db(
                        6.0, config_max_boost_db=max_boost, headroom_db=0.0),
                    lambda: ap.validate_profile(
                        profile(), transport='usb', provenance=prov,
                        max_boost_db=max_boost),
                    lambda: ap.validate_document(
                        doc, max_boost_db=max_boost),
                    lambda: ap.select_profile(
                        doc, identity(), live_firmware(),
                        max_boost_db=max_boost),
                ):
                    with self.assertRaises(ap.ProfileValidationError):
                        call()
        for kwargs in ({'headroom_db': -1.0}, {'max_boost_db': -0.1},
                       {'max_boost_db': 13.0}, {'headroom_db': 13.0}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ap.ProfileValidationError):
                    ap.ProfileStore(Path(self._testMethodName), **kwargs)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / 'actuator_profiles'
        self.store = ap.ProfileStore(self.dir)

    def test_directory_file_permissions_roundtrip_and_default_dir(self):
        self.assertTrue(self.dir.is_dir())
        self.assertEqual(stat.S_IMODE(self.dir.stat().st_mode), 0o700)
        doc = document()
        path = self.store.save(KEY, doc)
        self.assertEqual(Path(path).name, f'{KEY}.json')
        self.assertEqual(stat.S_IMODE(Path(path).stat().st_mode), 0o600)
        result = self.store.load(KEY)
        self.assertTrue(result.ok)
        self.assertEqual(result.document, ap.validate_document(doc))
        self.assertEqual(result.profiles, result.document['profiles'])
        self.assertEqual(result.status, 'ok')
        status = self.store.status()
        self.assertEqual(status['saves'], 1)
        self.assertEqual(status['loads'], 1)
        self.assertEqual(status['errors'], 0)
        # Existing permissive directory mode is repaired to 0700.
        os.chmod(self.dir, 0o755)
        self.store.load(KEY)
        self.assertEqual(stat.S_IMODE(self.dir.stat().st_mode), 0o700)
        # Default directory is CONFIG_DIR/actuator_profiles.
        with mock.patch.object(config_mod, 'CONFIG_DIR',
                               str(Path(self._tmp.name) / 'xdg')):
            default_store = ap.ProfileStore()
            self.assertEqual(
                default_store.directory,
                str(Path(self._tmp.name) / 'xdg' / 'actuator_profiles'))
            self.assertTrue(Path(default_store.directory).is_dir())
        # Missing device key does not quarantine or error.
        missing = self.store.load(KEY2)
        self.assertEqual(missing.reason, 'not_found')
        self.assertFalse(missing.ok)
        self.assertEqual(missing.profiles, [])
        self.assertEqual(self.store.status()['errors'], 0)

    def test_invalid_save_does_not_overwrite_old_and_cleans_temp(self):
        old_doc = document()
        self.store.save(KEY, old_doc)
        old_bytes = (self.dir / f'{KEY}.json').read_bytes()
        bad = document([profile(left=channel(gain_db=99.0))])
        with self.assertRaises(ap.ProfileValidationError):
            self.store.save(KEY, bad)
        self.assertEqual((self.dir / f'{KEY}.json').read_bytes(), old_bytes)
        self.assertEqual(list(self.dir.glob('*.tmp')), [])
        self.assertEqual(self.store.status()['errors'], 1)
        # Mismatched controller_key is rejected before touching the file.
        other = document(key=KEY2)
        with self.assertRaises(ap.ProfileValidationError):
            self.store.save(KEY, other)
        self.assertEqual((self.dir / f'{KEY}.json').read_bytes(), old_bytes)
        # Simulated replace failure leaves the old file intact and no temp.
        with mock.patch.object(ap.os, 'replace', side_effect=OSError('boom')):
            with self.assertRaises(OSError):
                self.store.save(KEY, document())
        self.assertEqual((self.dir / f'{KEY}.json').read_bytes(), old_bytes)
        self.assertEqual(list(self.dir.glob('*.tmp')), [])
        self.assertTrue(self.store.load(KEY).ok)

    def test_invalid_device_keys_and_traversal(self):
        for bad in ('../escape', 'a' * 31, 'A' * 32, '', None,
                    'a' * 32 + '/x'):
            with self.assertRaises(ap.ProfileValidationError):
                self.store.save(bad, document())
            result = self.store.load(bad)
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, 'invalid_device_key')
            self.assertEqual(result.profiles, [])
        self.assertEqual(list(Path(self._tmp.name).rglob('*.json')), [])
        # Raw identifiers never appear in names or JSON.
        raw_serial = 'SECRET-SERIAL-987654'
        doc = document()
        doc['profiles'][0]['serial'] = raw_serial
        with self.assertRaises(ap.ProfileValidationError):
            self.store.save(KEY, doc)
        self.store.save(KEY, document())
        payload = (self.dir / f'{KEY}.json').read_text(encoding='utf-8')
        self.assertNotIn(raw_serial, payload)
        self.assertNotIn('serial', payload)

    def test_corrupt_parse_quarantine_and_other_keys_unaffected(self):
        self.store.save(KEY2, document(key=KEY2))
        key2_bytes = (self.dir / f'{KEY2}.json').read_bytes()
        path = self.dir / f'{KEY}.json'
        write_profile_file(path, b'{not valid json')
        result = self.store.load(KEY)
        self.assertFalse(result.ok)
        self.assertEqual(result.profiles, [])
        self.assertEqual(result.reason, 'corrupt_profile')
        self.assertTrue(result.error)
        self.assertFalse(path.exists())
        corrupt = self.dir / f'{KEY}.json.corrupt'
        self.assertTrue(corrupt.exists())
        self.assertEqual(corrupt.read_bytes(), b'{not valid json')
        self.assertEqual(self.store.status()['last_status'], 'error')
        self.assertEqual(self.store.status()['errors'], 1)
        self.assertEqual(self.store.status()['quarantined'], 1)
        self.assertEqual(result.quarantined, str(corrupt))
        # A second corruption never overwrites the first quarantine.
        write_profile_file(path, b'{}')
        result2 = self.store.load(KEY)
        self.assertFalse(result2.ok)
        self.assertTrue((self.dir / f'{KEY}.json.corrupt.1').exists())
        self.assertEqual(corrupt.read_bytes(), b'{not valid json')
        # Other device key remains loadable.
        other = self.store.load(KEY2)
        self.assertTrue(other.ok)
        self.assertEqual((self.dir / f'{KEY2}.json').read_bytes(), key2_bytes)

    def test_json_nan_inf_unknown_keys_and_whole_file_quarantine(self):
        path = self.dir / f'{KEY}.json'
        base = self.store.save(KEY, document())
        # NaN/Infinity JSON constants are rejected.
        raw = path.read_text(encoding='utf-8').replace(
            '"gain_db":0.0', '"gain_db":NaN', 1)
        write_profile_file(path, raw)
        result = self.store.load(KEY)
        self.assertFalse(result.ok)
        self.assertEqual(result.profiles, [])
        self.assertEqual(result.reason, 'corrupt_profile')
        self.assertTrue((self.dir / f'{KEY}.json.corrupt').exists())
        # Unknown key quarantines the entire file.
        doc = document()
        doc['unknown'] = True
        raw_bad = json.dumps(doc)
        write_profile_file(path, raw_bad)
        result = self.store.load(KEY)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'unknown_field')
        self.assertEqual(result.profiles, [])
        # One invalid profile among two quarantines the whole file.
        good = profile(profile_id='good')
        bad = profile(profile_id='bad', left=channel(gain_db=99.0))
        doc = document([good, bad])
        write_profile_file(path, json.dumps(doc))
        result = self.store.load(KEY)
        self.assertFalse(result.ok)
        self.assertEqual(result.profiles, [])
        self.assertEqual(result.reason, 'gain_out_of_range')
        self.assertTrue((self.dir / f'{KEY}.json.corrupt.1').exists())
        # Crosstalk compensation unsupported code surfaces.
        doc = document([profile(crosstalk={
            'lr_db': -20.0, 'rl_db': -20.0, 'compensated': True})])
        write_profile_file(path, json.dumps(doc))
        result = self.store.load(KEY)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'unsupported_crosstalk_compensation')
        self.assertIn('unsupported_crosstalk_compensation', result.error)
        # Oversized files are quarantined without loading.
        write_profile_file(path, 'x' * (ap.MAX_FILE_BYTES + 1))
        result = self.store.load(KEY)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'file_too_large')
        self.assertEqual(result.profiles, [])

    def test_symlink_path_is_quarantined_not_followed(self):
        self.store.save(KEY, document())
        target = self.dir / 'target.json'
        target.write_text('{}', encoding='utf-8')
        path = self.dir / f'{KEY}.json'
        path.unlink()
        path.symlink_to(target)
        result = self.store.load(KEY)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'corrupt_profile')
        self.assertTrue((self.dir / f'{KEY}.json.corrupt').is_symlink())
        self.assertEqual(target.read_text(encoding='utf-8'), '{}')

    def test_store_absolute_calibration_fails_closed(self):
        prov = {'kind': 'external_wav', 'absolute_calibrated': True,
                'research_pending': False}
        prof_abs = profile(sensitivity={'relative_lr_db': 0.0,
                                        'absolute_calibrated': True})
        for doc in (document([prof_abs], provenance=prov),
                    document(provenance=prov)):
            with self.assertRaises(ap.ProfileValidationError) as caught:
                self.store.save(KEY, doc)
            self.assertEqual(
                caught.exception.code,
                'absolute_calibration_requires_external_evidence')
            self.assertFalse((self.dir / f'{KEY}.json').exists())
        direct = self.dir / f'{KEY}.json'
        write_profile_file(direct, json.dumps(document(
            [prof_abs], provenance=prov)))
        result = self.store.load(KEY)
        self.assertFalse(result.ok)
        self.assertEqual(result.profiles, [])
        self.assertEqual(
            result.reason, 'absolute_calibration_requires_external_evidence')
        self.assertTrue(result.quarantined)
        self.assertFalse(direct.exists())

    def test_secure_save_rejects_symlink_and_cleans_failed_temp(self):
        outside = Path(self._tmp.name) / 'outside.json'
        outside.write_bytes(b'{"old":"outside"}')
        os.chmod(outside, 0o600)
        path = self.dir / f'{KEY}.json'
        path.symlink_to(outside)
        with self.assertRaises(OSError):
            self.store.save(KEY, document())
        self.assertEqual(outside.read_bytes(), b'{"old":"outside"}')
        self.assertEqual(list(self.dir.glob('*.tmp')), [])
        path.unlink()
        # Symlink directory is rejected for load/save.
        realdir = Path(self._tmp.name) / 'real-profiles'
        realdir.mkdir(mode=0o700)
        linked = Path(self._tmp.name) / 'linked-profiles'
        linked.symlink_to(realdir, target_is_directory=True)
        bad_store = ap.ProfileStore(linked)
        with self.assertRaises(OSError):
            bad_store.save(KEY, document())
        result = bad_store.load(KEY)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'io_error')
        self.assertEqual(list(realdir.iterdir()), [])
        # Simulated write failure keeps the old profile and removes temp.
        self.store.save(KEY, document())
        old_bytes = path.read_bytes()
        with mock.patch.object(ap.os, 'write',
                               side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.store.save(KEY, document())
        self.assertEqual(path.read_bytes(), old_bytes)
        self.assertEqual(list(self.dir.glob('*.tmp')), [])
        # A directory at the target path is rejected without touching it.
        path.unlink()
        path.mkdir()
        with self.assertRaises(OSError):
            self.store.save(KEY, document())
        self.assertTrue(path.is_dir())

    def test_load_rejects_unsafe_permissions(self):
        payload = json.dumps(document())
        path = self.dir / f'{KEY}.json'
        write_profile_file(path, payload)
        os.chmod(path, 0o644)
        result = self.store.load(KEY)
        self.assertFalse(result.ok)
        self.assertEqual(result.profiles, [])
        self.assertEqual(result.reason, 'unsafe_permissions')
        self.assertTrue(result.quarantined)
        self.assertFalse(path.exists())
        self.assertTrue((self.dir / f'{KEY}.json.corrupt').exists())


class SelectionTests(unittest.TestCase):
    def _doc(self, profiles=None, **kwargs):
        kwargs.setdefault('firmware_fingerprint', FW_FP)
        return ap.validate_document(document(profiles, **kwargs))

    def test_mode_none_and_invalid_mode(self):
        doc = self._doc()
        sel = ap.select_profile(doc, identity(), live_firmware(),
                                mode='none')
        self.assertIsNone(sel.profile)
        self.assertEqual(sel.reason, 'profile_disabled')
        self.assertIsNone(sel.profile_id)
        with self.assertRaises(ValueError):
            ap.select_profile(doc, identity(), live_firmware(), mode='bogus')

    def test_transport_matching_paths(self):
        usb_doc = self._doc()
        bt_doc = self._doc(profiles=[profile(band_hz=[20.0, 1000.0])],
                           transport='bt')
        virt_doc = self._doc(
            profiles=[profile(band_hz=[20.0, 1000.0])],
            transport='bt_bridge_virtual_usb')
        for transport, ok_doc, bad_doc in (
            ('usb', usb_doc, bt_doc),
            ('bt', bt_doc, usb_doc),
            ('bt_bridge_virtual_usb', bt_doc, usb_doc),
            ('bt_bridge_virtual_usb', virt_doc, usb_doc),
        ):
            with self.subTest(transport=transport, doc=ok_doc['transport']):
                sel = ap.select_profile(
                    ok_doc, identity(transport), live_firmware())
                self.assertIsNotNone(sel.profile)
                self.assertEqual(sel.reason, 'selected')
                sel_bad = ap.select_profile(
                    bad_doc, identity(transport), live_firmware())
                self.assertIsNone(sel_bad.profile)
                self.assertEqual(sel_bad.reason, 'no_matching_profile')
        # A 'bt' identity does not accept a virtual-USB profile.
        sel = ap.select_profile(virt_doc, identity('bt'), live_firmware())
        self.assertEqual(sel.reason, 'no_matching_profile')
        # Mismatched controller key/model.
        sel = ap.select_profile(usb_doc, identity(key=KEY2),
                                live_firmware())
        self.assertEqual(sel.reason, 'no_matching_profile')
        sel = ap.select_profile(usb_doc, identity(model='DualSense Edge'),
                                live_firmware())
        self.assertEqual(sel.reason, 'no_matching_profile')

    def test_firmware_exact_matching_and_reason_codes(self):
        doc = self._doc(firmware_fingerprint=FW_FP)
        for source in (FIRMWARE_SOURCE_USB_LIVE,
                       FIRMWARE_SOURCE_BRIDGE_LIVE,
                       FIRMWARE_SOURCE_BRIDGE_LOCAL):
            sel = ap.select_profile(doc, identity(), live_firmware(
                fingerprint=FW_FP, source=source))
            self.assertEqual(sel.reason, 'selected')
        # Unusable firmware or non-live sources -> firmware_unusable.
        for snapshot in (
            live_firmware(usable=False),
            FirmwareSnapshot(source=FIRMWARE_SOURCE_STATIC_CACHE),
            FirmwareSnapshot(source=FIRMWARE_SOURCE_SYNTHETIC),
            FirmwareSnapshot(source=FIRMWARE_SOURCE_UNKNOWN),
            FirmwareSnapshot(source='bogus'),
            None,
        ):
            sel = ap.select_profile(doc, identity(), snapshot)
            self.assertIsNone(sel.profile)
            self.assertEqual(sel.reason, 'firmware_unusable')
        # Live source but missing device fingerprint.
        sel = ap.select_profile(doc, identity(),
                                live_firmware(fingerprint=''))
        self.assertEqual(sel.reason, 'firmware_fingerprint_missing')
        # Live source with non-SHA fingerprint string.
        sel = ap.select_profile(doc, identity(),
                                live_firmware(fingerprint='deadbeef'))
        self.assertEqual(sel.reason, 'firmware_fingerprint_missing')
        # Profile has empty fingerprint.
        empty_doc = self._doc(firmware_fingerprint='')
        sel = ap.select_profile(empty_doc, identity(), live_firmware())
        self.assertEqual(sel.reason, 'firmware_fingerprint_missing')
        # Profile fingerprint mismatch.
        wrong_doc = self._doc(firmware_fingerprint='d' * 64)
        sel = ap.select_profile(wrong_doc, identity(), live_firmware())
        self.assertEqual(sel.reason, 'no_matching_profile')

    def test_allow_firmware_mismatch_semantics(self):
        for doc_fp in ('', FW_FP):
            for snapshot in (
                FirmwareSnapshot(source=FIRMWARE_SOURCE_SYNTHETIC),
                FirmwareSnapshot(source=FIRMWARE_SOURCE_STATIC_CACHE),
                FirmwareSnapshot(source=FIRMWARE_SOURCE_UNKNOWN),
                live_firmware(usable=False),
                None,
            ):
                doc = self._doc(firmware_fingerprint=doc_fp)
                sel = ap.select_profile(
                    doc, identity(), snapshot,
                    allow_firmware_mismatch=True)
                self.assertIsNotNone(sel.profile)
                self.assertEqual(sel.reason, 'selected')
                self.assertEqual(sel.profile_id, 'p1')
        # More than one matching profile -> ambiguous even with mismatch.
        two = self._doc([
            profile(profile_id='p1'),
            profile(profile_id='p2'),
        ])
        sel = ap.select_profile(
            two, identity(), FirmwareSnapshot(source=FIRMWARE_SOURCE_UNKNOWN),
            allow_firmware_mismatch=True)
        self.assertIsNone(sel.profile)
        self.assertEqual(sel.reason, 'ambiguous_profile')
        # Zero profiles -> no match.
        empty = self._doc([])
        sel = ap.select_profile(
            empty, identity(), None, allow_firmware_mismatch=True)
        self.assertEqual(sel.reason, 'no_matching_profile')
        # Identity/model/transport still required with mismatch allowed.
        sel = ap.select_profile(
            two, identity('bt'), None, allow_firmware_mismatch=True)
        self.assertEqual(sel.reason, 'no_matching_profile')

    def test_ambiguity_and_explicit_profile_id(self):
        two = self._doc([
            profile(profile_id='p1'),
            profile(profile_id='p2', left=channel(gain_db=-1.0)),
        ], firmware_fingerprint=FW_FP)
        sel = ap.select_profile(two, identity(), live_firmware())
        self.assertIsNone(sel.profile)
        self.assertEqual(sel.reason, 'ambiguous_profile')
        self.assertIsNone(sel.profile_id)
        # Explicit profile_id is the internal diagnostic filter.
        sel = ap.select_profile(two, identity(), live_firmware(),
                                profile_id='p2')
        self.assertIsNotNone(sel.profile)
        self.assertEqual(sel.reason, 'selected')
        self.assertEqual(sel.profile_id, 'p2')
        self.assertEqual(sel.profile['profile_id'], 'p2')
        for missing in ('missing', '', None):
            if missing is None:
                continue
            sel = ap.select_profile(two, identity(), live_firmware(),
                                    profile_id=missing)
            self.assertIsNone(sel.profile)
            self.assertEqual(sel.reason, 'no_matching_profile')
        # Explicit id still enforces identity and firmware rules.
        sel = ap.select_profile(two, identity(key=KEY2), live_firmware(),
                                profile_id='p1')
        self.assertEqual(sel.reason, 'no_matching_profile')
        sel = ap.select_profile(two, identity(), None, profile_id='p1')
        self.assertEqual(sel.reason, 'firmware_unusable')

    def test_research_pending_and_load_result_input(self):
        prov = {'kind': 'external_wav', 'absolute_calibrated': False,
                'research_pending': True}
        doc = self._doc(firmware_fingerprint=FW_FP, provenance=prov)
        sel = ap.select_profile(doc, identity(), live_firmware())
        self.assertTrue(sel.research_pending)
        self.assertTrue(sel.profile is not None)
        # LoadResult failure surfaces as bypass.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = ap.ProfileStore(Path(tmp.name) / 'profiles')
        missing = store.load(KEY)
        sel = ap.select_profile(missing, identity(), live_firmware())
        self.assertIsNone(sel.profile)
        self.assertEqual(sel.reason, 'no_matching_profile')
        store.save(KEY, document(firmware_fingerprint=FW_FP))
        loaded = store.load(KEY)
        sel = ap.select_profile(loaded, identity(), live_firmware())
        self.assertEqual(sel.reason, 'selected')
        # Corrupt result reason propagates.
        path = Path(tmp.name) / 'profiles' / f'{KEY}.json'
        path.write_bytes(b'nope')
        corrupt = store.load(KEY)
        sel = ap.select_profile(corrupt, identity(), live_firmware())
        self.assertIsNone(sel.profile)
        self.assertEqual(sel.reason, 'corrupt_profile')

    def test_external_evidence_absolute_selection_and_invalid_doc(self):
        prov = {'kind': 'external_wav', 'absolute_calibrated': True,
                'research_pending': False}
        prof = profile(sensitivity={'relative_lr_db': 0.0,
                                    'absolute_calibrated': True})
        doc = document([prof], firmware_fingerprint=FW_FP, provenance=prov)
        sel = ap.select_profile(doc, identity(), live_firmware(),
                                external_evidence=False)
        self.assertIsNone(sel.profile)
        self.assertEqual(sel.reason,
                         'absolute_calibration_requires_external_evidence')
        sel = ap.select_profile(doc, identity(), live_firmware(),
                                external_evidence=True)
        self.assertIsNotNone(sel.profile)
        self.assertEqual(sel.reason, 'selected')
        # Invalid raw document returns the validation code.
        bad = document([profile(left=channel(gain_db=10.0))])
        sel = ap.select_profile(bad, identity(), live_firmware())
        self.assertIsNone(sel.profile)
        self.assertEqual(sel.reason, 'boost_exceeds_limit')

    def test_profile_id_selection_requires_identity_match_with_virtual_usb(self):
        doc = self._doc(profiles=[profile(band_hz=[20.0, 1000.0])],
                        transport='bt', firmware_fingerprint=FW_FP)
        sel = ap.select_profile(doc, identity('bt_bridge_virtual_usb'),
                                live_firmware(), profile_id='p1')
        self.assertEqual(sel.reason, 'selected')
        sel = ap.select_profile(doc, identity('usb'), live_firmware(),
                                profile_id='p1')
        self.assertEqual(sel.reason, 'no_matching_profile')


class StdlibOnlyImportTests(unittest.TestCase):
    def test_profile_and_compensation_modules_do_not_import_numpy_at_top(self):
        script = (
            'import sys; import ds5.actuator_profiles as a; '
            'assert "numpy" not in sys.modules; '
            'import ds5.actuator_compensation as c; '
            'assert "numpy" not in sys.modules; '
            'import ds5.haptic_output_stage as s; '
            'assert "numpy" not in sys.modules; print("ok")')
        import subprocess
        result = subprocess.run(
            [sys.executable, '-c', script], cwd=str(_ROOT),
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(result.stdout.strip(), 'ok')


if __name__ == '__main__':
    unittest.main()
