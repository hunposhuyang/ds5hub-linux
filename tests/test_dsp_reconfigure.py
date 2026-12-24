"""In-place HapticEngine profile reconfigure, state preservation and golden tests.

Golden values in ``_GOLDEN`` were generated from the unmodified HEAD tree
(v0.3.7, b736642) with numpy 2.5.5.  Comparisons use tight
``assert_allclose`` tolerances instead of fragile float hashes.
"""
from __future__ import annotations

import copy
import math
import os
import subprocess
import sys
import time
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import haptic_profiles as hp  # noqa: E402
from ds5.dsp import (  # noqa: E402
    GRIP_PROFILE,
    HOP,
    NFFT,
    RATE,
    HapticEngine,
)
from ds5.haptic_profiles import (  # noqa: E402
    BASE_GRIP_PROFILE,
    resolve_profile,
    validate_profile,
)

_GOLDEN = {'active': {'0': {'l': [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                  'r': [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
            '1': {'l': [0.0,
                        -0.010924960486590862,
                        0.020976601168513298,
                        0.0538327619433403,
                        0.027450202092541832,
                        6.226473304744218,
                        0.055766187608242035],
                  'r': [0.0,
                        0.01152033917605877,
                        -0.021981772035360336,
                        -0.05666439235210419,
                        0.028519685899070665,
                        -6.484607556236995,
                        0.05821485072374344]},
            '10': {'l': [1.3994270719929684e-15,
                         -0.14342531561851501,
                         -0.03669155016541481,
                         0.09676850587129593,
                         0.1262999557972989,
                         -35.36189822567394,
                         0.2670682668685913],
                   'r': [-0.13516773283481598,
                         0.2364741414785385,
                         -0.03375104442238808,
                         -0.05252370610833168,
                         0.11865405485740717,
                         22.846331438817288,
                         0.23971617221832275]},
            '25': {'l': [0.05990685150027275,
                         0.011214816942811012,
                         -0.0523950457572937,
                         -0.03557227924466133,
                         0.043881099444182656,
                         -5.511442356539192,
                         0.05990685150027275],
                   'r': [-0.06098015233874321,
                         -0.012396294623613358,
                         0.05543530359864235,
                         0.036796845495700836,
                         0.04583522677065889,
                         5.70992111544183,
                         0.06105269491672516]},
            '5': {'l': [0.05920213833451271,
                        0.01052351389080286,
                        -0.05151106044650078,
                        -0.03559393808245659,
                        0.043361615574995585,
                        -5.552937168075005,
                        0.05920213833451271],
                  'r': [-0.059465933591127396,
                        -0.011901328340172768,
                        0.054178860038518906,
                        0.03763790801167488,
                        0.04513388269411561,
                        5.693783606409852,
                        0.059631604701280594]},
            '50': {'l': [5.195463524802688e-18,
                         -0.059769608080387115,
                         -0.024799834936857224,
                         0.04898269847035408,
                         0.040560987440058226,
                         -11.430748259052052,
                         0.061074670404195786],
                   'r': [-1.843745121732354e-05,
                         0.06015349179506302,
                         0.02506224624812603,
                         -0.04958631843328476,
                         0.04087590727513479,
                         11.496620874037035,
                         0.06150797754526138]},
            '99': {'l': [0.05479343980550766,
                         -0.027651524171233177,
                         -0.06725548207759857,
                         -0.0005891136243008077,
                         0.045584465240995145,
                         -12.815419417762314,
                         0.06864599883556366],
                   'r': [-0.055325038731098175,
                         0.027932031080126762,
                         0.06764011830091476,
                         0.0006253235042095184,
                         0.045891617660286856,
                         12.897389468111214,
                         0.06906004250049591]}},
 'idle_after_active_hop': 81,
 'non_one_gain': {'0': {'l': [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                        'r': [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
                  '1': {'l': [0.0,
                              -0.007647472433745861,
                              0.014683621004223824,
                              0.03768293187022209,
                              0.019215141150378114,
                              4.358531239941954,
                              0.039036329835653305],
                        'r': [0.0,
                              0.00806344859302044,
                              -0.01548213604837656,
                              -0.03972854092717171,
                              0.020258628660383374,
                              -4.595166588849509,
                              0.04115508124232292]},
                  '10': {'l': [7.224725171958192e-16,
                               -0.1324925422668457,
                               -0.028603961691260338,
                               0.08088746666908264,
                               0.10074300660282208,
                               -29.382782481209688,
                               0.20070424675941467],
                         'r': [-0.09312552213668823,
                               0.19171452522277832,
                               -0.012027805671095848,
                               -0.05809580907225609,
                               0.09841149643396338,
                               21.380138270178577,
                               0.19336345791816711]},
                  '25': {'l': [0.0419432707130909,
                               0.00784332025796175,
                               -0.036671798676252365,
                               -0.024896390736103058,
                               0.030714477998551083,
                               -3.8571982847643085,
                               0.0419432707130909],
                         'r': [-0.04351181536912918,
                               -0.008746176958084106,
                               0.03853669390082359,
                               0.02583816833794117,
                               0.0321443405233774,
                               3.8623003516258905,
                               0.043563079088926315]},
                  '49': {'l': [-0.034394923597574234,
                               0.01730240322649479,
                               0.041856806725263596,
                               0.0003654338652268052,
                               0.02842253308357142,
                               7.968430773551518,
                               0.042756929993629456],
                         'r': [0.03452681005001068,
                               -0.017390139400959015,
                               -0.04194880276918411,
                               -0.00038624927401542664,
                               0.028499169371960013,
                               -7.993000280934211,
                               0.04285534471273422]},
                  '5': {'l': [0.04144149646162987,
                              0.00736645981669426,
                              -0.036057740449905396,
                              -0.024915756657719612,
                              0.030353130414270683,
                              -3.887055921659339,
                              0.04144149646162987],
                        'r': [-0.041458018124103546,
                              -0.008225477300584316,
                              0.03714841231703758,
                              0.025281544774770737,
                              0.031082497626616242,
                              3.789610637933947,
                              0.041607730090618134]}},
 'recovery_after_active': {'0': {'l': [0.0,
                                       -0.04105709493160248,
                                       0.07739713042974472,
                                       0.2057688683271408,
                                       0.10405363279376617,
                                       23.471128312717383,
                                       0.2128625363111496],
                                 'r': [7.322340422888374e-08,
                                       0.04184941574931145,
                                       -0.07816824316978455,
                                       -0.20973122119903564,
                                       0.1048106173212473,
                                       -23.589424542711427,
                                       0.21518096327781677]},
                           '1': {'l': [0.20521344244480133,
                                       -0.026166623458266258,
                                       -0.2230745106935501,
                                       -0.07497137784957886,
                                       0.15859813518032218,
                                       -34.68764860605006,
                                       0.22554481029510498],
                                 'r': [-0.2092464566230774,
                                       0.024613020941615105,
                                       0.18884339928627014,
                                       0.06036398559808731,
                                       0.14122779067405597,
                                       26.19880246379762,
                                       0.2092464566230774]},
                           '10': {'l': [0.1836068481206894,
                                        0.09599880129098892,
                                        -0.0040753548964858055,
                                        -0.278813898563385,
                                        0.167848704037553,
                                        8.896751106134616,
                                        0.2902209460735321],
                                  'r': [-0.08719424158334732,
                                        -0.10679683834314346,
                                        0.019437845796346664,
                                        0.20250780880451202,
                                        0.10997577753861197,
                                        -8.968759867675544,
                                        0.20250780880451202]},
                           '19': {'l': [-5.000635822243501e-16,
                                        0.08289679884910583,
                                        0.03349876031279564,
                                        -0.06390741467475891,
                                        0.05543379029034115,
                                        16.32441546051996,
                                        0.08308010548353195],
                                  'r': [0.004276291932910681,
                                        -0.08735118061304092,
                                        -0.029485180974006653,
                                        0.06077916547656059,
                                        0.05580372084246007,
                                        -16.112682646446046,
                                        0.0879700779914856]},
                           '5': {'l': [-0.10327757149934769,
                                       0.11143745481967926,
                                       0.12564723193645477,
                                       -0.04350633546710014,
                                       0.09711854431119457,
                                       31.711412991193356,
                                       0.14633946120738983],
                                 'r': [0.0964164286851883,
                                       -0.10462214052677155,
                                       -0.10917460918426514,
                                       0.03500669077038765,
                                       0.08931302108937768,
                                       -27.865524514083518,
                                       0.1391901671886444]}},
 'recovery_from_idle': {'0': {'l': [0.0,
                                    0.0340108722448349,
                                    0.040811337530612946,
                                    -0.1079590767621994,
                                    0.045078866706723196,
                                    4.786290848788795,
                                    0.1079590767621994],
                              'r': [0.0,
                                    -0.035513706505298615,
                                    -0.04012889415025711,
                                    0.10925883799791336,
                                    0.04606576658824373,
                                    -4.808303627957702,
                                    0.10925883799791336]},
                        '1': {'l': [-0.10863591730594635,
                                    -0.10686327517032623,
                                    0.08210490643978119,
                                    0.17079953849315643,
                                    0.12000651138807279,
                                    0.4001409249322023,
                                    0.17812541127204895],
                              'r': [0.10993494838476181,
                                    0.09857712686061859,
                                    -0.06223268061876297,
                                    -0.1178826093673706,
                                    0.09948269877866847,
                                    6.2130791095332825,
                                    0.13501009345054626]},
                        '10': {'l': [1.3250701788391312e-15,
                                     -0.15689636766910553,
                                     -0.031360480934381485,
                                     0.09659302234649658,
                                     0.13501877411082172,
                                     -37.36391696106875,
                                     0.285712331533432],
                               'r': [-0.1408844292163849,
                                     0.25689584016799927,
                                     -0.031540147960186005,
                                     -0.06271132081747055,
                                     0.12971383836001504,
                                     25.79785693915619,
                                     0.25998249650001526]},
                        '19': {'l': [0.053101710975170135,
                                     -0.02647736854851246,
                                     -0.0611787810921669,
                                     -0.0005785234388895333,
                                     0.04172793626888264,
                                     -11.827822302700952,
                                     0.061632394790649414],
                               'r': [-0.052399080246686935,
                                     0.027118302881717682,
                                     0.06015164777636528,
                                     0.0027786288410425186,
                                     0.042239799215420745,
                                     11.740909192027175,
                                     0.06205670163035393]},
                        '5': {'l': [0.11033876985311508,
                                    0.019549671560525894,
                                    -0.08572791516780853,
                                    -0.05623549222946167,
                                    0.07437195865764393,
                                    -7.630430986828287,
                                    0.11033876985311508],
                              'r': [-0.07880660891532898,
                                    -0.015193693339824677,
                                    0.062329694628715515,
                                    0.043023668229579926,
                                    0.05431071912754184,
                                    5.394875201105606,
                                    0.07892803102731705]}},
 'silence': [{'idle': True, 'max': 0.0, 'shared': True},
             {'idle': True, 'max': 0.0, 'shared': True},
             {'idle': True, 'max': 0.0, 'shared': True},
             {'idle': True, 'max': 0.0, 'shared': True},
             {'idle': True, 'max': 0.0, 'shared': True}]}


def valid_profile(**overrides):
    profile = validate_profile(resolve_profile())
    profile.update(overrides)
    return validate_profile(profile)


def make_audio(blocks, seed=20261224):
    """Deterministic stereo mix used by the golden scenarios."""
    rng = np.random.default_rng(seed)
    n = int(blocks) * HOP
    t = np.arange(n, dtype=np.float64) / RATE
    env = 0.65 + 0.35 * np.sin(2 * np.pi * 1.7 * t)
    left = (0.16 * np.sin(2 * np.pi * 440 * t)
            + 0.09 * np.sin(2 * np.pi * 1320 * t)
            + 0.05 * np.sin(2 * np.pi * 90 * t)
            + 0.03 * rng.standard_normal(n) * env).astype(np.float32)
    right = (0.16 * np.sin(2 * np.pi * 660 * t + 0.2)
             + 0.09 * np.sin(2 * np.pi * 1760 * t)
             + 0.05 * np.sin(2 * np.pi * 110 * t)
             + 0.03 * rng.standard_normal(n) * env).astype(np.float32)
    burst_n = int(0.03 * RATE)
    decay = np.exp(-np.arange(burst_n) / (0.006 * RATE)).astype(np.float32)
    step = int(0.25 * RATE)
    for start in range(int(0.08 * RATE), n - burst_n + 1, step):
        hit = 0.5 * rng.standard_normal(burst_n).astype(np.float32) * decay
        left[start:start + burst_n] += hit
        right[start:start + burst_n] += 0.8 * hit
    return (np.clip(left, -1.0, 1.0), np.clip(right, -1.0, 1.0))


def compact(x):
    x = np.asarray(x, dtype=np.float64)
    return [float(x[0]), float(x[HOP // 3]), float(x[2 * HOP // 3]),
            float(x[-1]), float(np.sqrt(np.mean(x * x))), float(np.sum(x)),
            float(np.max(np.abs(x)))]


def process_blocks(engine, left, right, count, start=0):
    for index in range(start, start + count):
        engine.process(left[index * HOP:(index + 1) * HOP],
                       right[index * HOP:(index + 1) * HOP])


def _arr_fp(value):
    if isinstance(value, np.ndarray):
        return (id(value), value.shape, str(value.dtype), value.tobytes())
    return value


def _engine_fingerprint(engine):
    def side(side_analyzer):
        return (
            id(side_analyzer), id(side_analyzer.p),
            repr(side_analyzer.p), side_analyzer.rise, side_analyzer.fall,
            side_analyzer.span, id(side_analyzer.H),
            None if side_analyzer.H is None else side_analyzer.H.tobytes(),
            id(side_analyzer.prev_log),
            None if side_analyzer.prev_log is None
            else side_analyzer.prev_log.tobytes(),
            id(side_analyzer.flux_hist), tuple(side_analyzer.flux_hist),
            side_analyzer.enhance, side_analyzer.lock,
            id(side_analyzer._zero_spec),
            side_analyzer._zero_spec.tobytes(),
            side_analyzer.flux_lo, side_analyzer.flux_hi,
            side_analyzer._enhance_decay,
        )

    def mapper(band_mapper):
        return (
            id(band_mapper), id(band_mapper.bands),
            repr(band_mapper.bands), id(band_mapper.idx),
            repr(band_mapper.idx), _arr_fp(band_mapper.rel),
            id(band_mapper.env), band_mapper.env.tobytes(),
            id(band_mapper._zeros), band_mapper._zeros.tobytes(),
        )

    def stft(stft_obj):
        return (
            id(stft_obj), id(stft_obj.win), stft_obj.win.tobytes(),
            id(stft_obj.buf), stft_obj.buf.tobytes(),
            id(stft_obj._wbuf), stft_obj._wbuf.tobytes(),
            float(stft_obj._scale), id(stft_obj._zero_mag),
            stft_obj._zero_mag.tobytes(), stft_obj._tail_hops,
        )

    agc = engine.agc
    return (
        id(engine), id(engine.profile), repr(engine.profile),
        engine.output_gain, engine._output_gain_target,
        engine._output_gain_current,
        _arr_fp(engine.carriers), _arr_fp(engine._phases_base),
        _arr_fp(engine._dphase), _arr_fp(engine.phase),
        _arr_fp(engine.prev_amp_l), _arr_fp(engine.prev_amp_r),
        _arr_fp(engine.right_phase), _arr_fp(engine._frac),
        _arr_fp(engine._z_hop), _arr_fp(engine._zero_zeros),
        engine._idle,
        stft(engine.sl_fft), stft(engine.sr_fft),
        side(engine.gl), side(engine.gr),
        mapper(engine.ml), mapper(engine.mr),
        id(agc), id(agc.hist), tuple(agc.hist), float(agc.gain_db),
        agc.target, agc.max_boost, agc.max_cut, agc.rise,
        id(agc._buf), agc._buf.tobytes(), agc._maxlen, agc._idx,
        agc._count, agc._dirty, agc._peak, agc._gain,
    )


class DspReconfigureTests(unittest.TestCase):
    def test_reconfigure_updates_all_fields_and_independent_copies(self):
        engine = HapticEngine()
        new = valid_profile(
            floor_pct=45.0,
            floor_ms=120.0,
            span_hz=500.0,
            mask_floor=0.2,
            onset=3.5,
            accent_db=-2.0,
            output_gain=1.4,
            bands=[
                (100.0, 1800.0, -40.0, 4.0, 50.0, 50.0),
                (1800.0, 4000.0, -30.0, 5.0, 30.0, 120.0),
                (4000.0, 9000.0, -45.0, 10.0, 15.0, 180.0),
            ],
        )
        self.assertTrue(engine.reconfigure(new))
        self.assertEqual(engine.profile, new)
        self.assertIsNot(engine.profile, new)
        self.assertIsNot(engine.profile['bands'], new['bands'])
        self.assertEqual(engine.output_gain, 1.4)
        self.assertEqual(engine._output_gain_target, 1.4)
        self.assertEqual(engine._output_gain_current, 1.0)

        bin_hz = RATE / NFFT
        expected_idx = [
            (int(lo / bin_hz),
             max(int(lo / bin_hz) + 1, int(hi / bin_hz)))
            for lo, hi, *_ in new['bands']
        ]
        expected_rel = np.array([
            math.exp(-HOP / RATE / (band[4] / 1000))
            for band in new['bands']
        ])
        expected_rise = 1 - math.exp(-HOP / RATE / (new['floor_ms'] / 1000))
        expected_fall = 1 - math.exp(
            -HOP / RATE / (new['floor_ms'] / 1000
                           * new['floor_pct'] / 100 / 4))
        expected_span = max(
            1, int(round(new['span_hz'] / bin_hz))) | 1
        for side in (engine.gl, engine.gr):
            self.assertEqual(side.p, new)
            self.assertIsNot(side.p, engine.profile)
            self.assertIsNot(side.p, new)
            self.assertIsNot(side.p['bands'], engine.profile['bands'])
            self.assertIsNot(side.p['bands'], new['bands'])
            self.assertAlmostEqual(side.rise, expected_rise, places=12)
            self.assertAlmostEqual(side.fall, expected_fall, places=12)
            self.assertEqual(side.span, expected_span)
            self.assertEqual(side.flux_lo, int(100 / bin_hz))
            self.assertEqual(side.flux_hi, int(11000 / bin_hz))
        self.assertIsNot(engine.gl.p, engine.gr.p)
        self.assertIsNot(engine.gl.p['bands'], engine.gr.p['bands'])

        for mapper in (engine.ml, engine.mr):
            self.assertEqual(mapper.bands, new['bands'])
            self.assertIsNot(mapper.bands, engine.profile['bands'])
            self.assertIsNot(mapper.bands, new['bands'])
            self.assertEqual(mapper.idx, expected_idx)
            np.testing.assert_allclose(mapper.rel, expected_rel,
                                       rtol=0, atol=0)
        self.assertIsNot(engine.ml.bands, engine.mr.bands)
        self.assertIsNot(engine.ml.idx, engine.mr.idx)
        self.assertIsNot(engine.ml.rel, engine.mr.rel)

        np.testing.assert_array_equal(
            engine.carriers, np.array([50.0, 120.0, 180.0]))
        n = np.arange(HOP, dtype=np.float64)
        np.testing.assert_allclose(
            engine._phases_base,
            (2 * np.pi / RATE) * engine.carriers[:, None] * n[None, :],
            rtol=0, atol=0)
        np.testing.assert_allclose(
            engine._dphase,
            2 * np.pi * engine.carriers * HOP / RATE,
            rtol=0, atol=0)

    def test_reconfigure_macro_profile_band_gains_and_output(self):
        engine = HapticEngine()
        target = resolve_profile(intensity=1.2, low_boost=2.0,
                                 detail_boost=0.5)
        expected = validate_profile(target)
        self.assertTrue(engine.reconfigure(target))
        self.assertEqual(engine.profile, expected)
        self.assertAlmostEqual(engine.output_gain, 1.2)
        self.assertAlmostEqual(engine._output_gain_target, 1.2)
        self.assertAlmostEqual(
            engine.profile['bands'][0][3],
            9.0 + 20.0 * math.log10(2.0), places=9)
        self.assertAlmostEqual(
            engine.profile['bands'][1][3],
            7.0 + 20.0 * math.log10(0.5), places=9)
        self.assertAlmostEqual(
            engine.profile['bands'][2][3],
            8.0 + 20.0 * math.log10(0.5), places=9)
        for side in (engine.gl, engine.gr):
            self.assertEqual(side.p, expected)
        for mapper in (engine.ml, engine.mr):
            self.assertEqual(mapper.bands, expected['bands'])
            np.testing.assert_allclose(
                mapper.rel,
                np.array([math.exp(-HOP / RATE / (band[4] / 1000))
                          for band in expected['bands']]),
                rtol=0, atol=0)

    def test_reconfigure_preserves_state_matrix_identities_and_values(self):
        left, right = make_audio(20, seed=20261224)
        engine = HapticEngine()
        process_blocks(engine, left, right, 12)

        sl_fft, sr_fft = engine.sl_fft, engine.sr_fft
        gl, gr, ml, mr, agc = engine.gl, engine.gr, engine.ml, engine.mr, engine.agc
        self.assertIsNotNone(gl.H)
        self.assertIsNotNone(gl.prev_log)
        self.assertIsNotNone(ml.env)
        self.assertIsNotNone(agc.hist)
        old = {
            'sl_buf': sl_fft.buf, 'sl_buf_val': sl_fft.buf.copy(),
            'sl_wbuf': sl_fft._wbuf, 'sl_wbuf_val': sl_fft._wbuf.copy(),
            'sl_win': sl_fft.win, 'sl_win_val': sl_fft.win.copy(),
            'sl_zero': sl_fft._zero_mag,
            'sl_zero_val': sl_fft._zero_mag.copy(),
            'sl_tail': sl_fft._tail_hops,
            'sr_buf': sr_fft.buf, 'sr_buf_val': sr_fft.buf.copy(),
            'sr_wbuf': sr_fft._wbuf, 'sr_wbuf_val': sr_fft._wbuf.copy(),
            'sr_win': sr_fft.win, 'sr_win_val': sr_fft.win.copy(),
            'sr_zero': sr_fft._zero_mag,
            'sr_zero_val': sr_fft._zero_mag.copy(),
            'sr_tail': sr_fft._tail_hops,
            'gl_H': gl.H, 'gl_H_val': gl.H.copy(),
            'gl_prev': gl.prev_log, 'gl_prev_val': gl.prev_log.copy(),
            'gl_hist': gl.flux_hist, 'gl_hist_val': list(gl.flux_hist),
            'gl_enhance': gl.enhance, 'gl_lock': gl.lock,
            'gl_zero': gl._zero_spec, 'gl_zero_val': gl._zero_spec.copy(),
            'gr_H': gr.H, 'gr_H_val': gr.H.copy(),
            'gr_prev': gr.prev_log, 'gr_prev_val': gr.prev_log.copy(),
            'gr_hist': gr.flux_hist, 'gr_hist_val': list(gr.flux_hist),
            'gr_enhance': gr.enhance, 'gr_lock': gr.lock,
            'gr_zero': gr._zero_spec, 'gr_zero_val': gr._zero_spec.copy(),
            'ml_env': ml.env, 'ml_env_val': ml.env.copy(),
            'mr_env': mr.env, 'mr_env_val': mr.env.copy(),
            'agc_hist': agc.hist, 'agc_hist_val': list(agc.hist),
            'agc_gain_db': agc.gain_db, 'agc_target': agc.target,
            'agc_max_boost': agc.max_boost, 'agc_max_cut': agc.max_cut,
            'agc_rise': agc.rise, 'agc_buf': agc._buf,
            'agc_buf_val': agc._buf.copy(), 'agc_maxlen': agc._maxlen,
            'agc_idx': agc._idx, 'agc_count': agc._count,
            'agc_dirty': agc._dirty, 'agc_peak': agc._peak,
            'agc_gain': agc._gain,
            'phase': engine.phase, 'phase_val': engine.phase.copy(),
            'prev_l': engine.prev_amp_l,
            'prev_l_val': engine.prev_amp_l.copy(),
            'prev_r': engine.prev_amp_r,
            'prev_r_val': engine.prev_amp_r.copy(),
            'right_phase': engine.right_phase,
            'right_phase_val': engine.right_phase.copy(),
            'frac': engine._frac, 'frac_val': engine._frac.copy(),
            'z_hop': engine._z_hop, 'z_hop_val': engine._z_hop.copy(),
            'zero_zeros': engine._zero_zeros,
            'zero_zeros_val': engine._zero_zeros.copy(),
            'idle': engine._idle,
            'old_ml_bands': ml.bands, 'old_ml_idx': ml.idx,
            'old_ml_rel': ml.rel, 'old_mr_bands': mr.bands,
            'old_mr_idx': mr.idx, 'old_mr_rel': mr.rel,
        }
        old_profile = engine.profile
        old_profile_copy = copy.deepcopy(old_profile)
        new = valid_profile(
            floor_pct=40.0,
            floor_ms=150.0,
            span_hz=400.0,
            mask_floor=0.25,
            onset=2.5,
            accent_db=6.0,
            output_gain=1.35,
            bands=[
                (130.0, 2100.0, -33.0, 10.0, 70.0, 75.0),
                (2100.0, 4300.0, -35.0, 8.0, 25.0, 125.0),
                (4300.0, 12000.0, -38.0, 9.0, 13.0, 175.0),
            ],
        )
        self.assertTrue(engine.reconfigure(new))
        self.assertEqual(old_profile, old_profile_copy)
        self.assertIsNot(engine.profile, old_profile)

        self.assertIs(engine.sl_fft, sl_fft)
        self.assertIs(engine.sr_fft, sr_fft)
        self.assertIs(engine.gl, gl)
        self.assertIs(engine.gr, gr)
        self.assertIs(engine.ml, ml)
        self.assertIs(engine.mr, mr)
        self.assertIs(engine.agc, agc)
        for prefix, stft_obj, buf_key, wbuf_key, win_key, zero_key, tail_key in (
                ('sl', sl_fft, 'sl_buf', 'sl_wbuf', 'sl_win', 'sl_zero',
                 'sl_tail'),
                ('sr', sr_fft, 'sr_buf', 'sr_wbuf', 'sr_win', 'sr_zero',
                 'sr_tail')):
            self.assertIs(stft_obj.buf, old[buf_key])
            np.testing.assert_array_equal(stft_obj.buf, old[buf_key + '_val'])
            self.assertIs(stft_obj._wbuf, old[wbuf_key])
            np.testing.assert_array_equal(
                stft_obj._wbuf, old[wbuf_key + '_val'])
            self.assertIs(stft_obj.win, old[win_key])
            np.testing.assert_array_equal(stft_obj.win, old[win_key + '_val'])
            self.assertIs(stft_obj._zero_mag, old[zero_key])
            np.testing.assert_array_equal(
                stft_obj._zero_mag, old[zero_key + '_val'])
            self.assertEqual(stft_obj._tail_hops, old[tail_key])

        for side, pfx in ((gl, 'gl'), (gr, 'gr')):
            self.assertIs(side.H, old[pfx + '_H'])
            np.testing.assert_array_equal(side.H, old[pfx + '_H_val'])
            self.assertIs(side.prev_log, old[pfx + '_prev'])
            np.testing.assert_array_equal(
                side.prev_log, old[pfx + '_prev_val'])
            self.assertIs(side.flux_hist, old[pfx + '_hist'])
            self.assertEqual(list(side.flux_hist), old[pfx + '_hist_val'])
            self.assertEqual(side.enhance, old[pfx + '_enhance'])
            self.assertEqual(side.lock, old[pfx + '_lock'])
            self.assertIs(side._zero_spec, old[pfx + '_zero'])
            np.testing.assert_array_equal(
                side._zero_spec, old[pfx + '_zero_val'])
            self.assertEqual(side.p, new)

        for mapper, pfx in ((ml, 'ml'), (mr, 'mr')):
            self.assertIs(mapper.env, old[pfx + '_env'])
            np.testing.assert_array_equal(mapper.env, old[pfx + '_env_val'])
            self.assertEqual(mapper.bands, new['bands'])
            self.assertIsNot(mapper.bands, old['old_' + pfx + '_bands'])
            self.assertIsNot(mapper.idx, old['old_' + pfx + '_idx'])
            self.assertIsNot(mapper.rel, old['old_' + pfx + '_rel'])

        self.assertIs(agc.hist, old['agc_hist'])
        self.assertEqual(list(agc.hist), old['agc_hist_val'])
        self.assertEqual(agc.gain_db, old['agc_gain_db'])
        self.assertEqual(agc.target, old['agc_target'])
        self.assertEqual(agc.max_boost, old['agc_max_boost'])
        self.assertEqual(agc.max_cut, old['agc_max_cut'])
        self.assertEqual(agc.rise, old['agc_rise'])
        self.assertIs(agc._buf, old['agc_buf'])
        np.testing.assert_array_equal(agc._buf, old['agc_buf_val'])
        self.assertEqual(agc._maxlen, old['agc_maxlen'])
        self.assertEqual(agc._idx, old['agc_idx'])
        self.assertEqual(agc._count, old['agc_count'])
        self.assertEqual(agc._dirty, old['agc_dirty'])
        self.assertEqual(agc._peak, old['agc_peak'])
        self.assertEqual(agc._gain, old['agc_gain'])

        self.assertIs(engine.phase, old['phase'])
        np.testing.assert_array_equal(engine.phase, old['phase_val'])
        self.assertIs(engine.prev_amp_l, old['prev_l'])
        np.testing.assert_array_equal(engine.prev_amp_l, old['prev_l_val'])
        self.assertIs(engine.prev_amp_r, old['prev_r'])
        np.testing.assert_array_equal(engine.prev_amp_r, old['prev_r_val'])
        self.assertIs(engine.right_phase, old['right_phase'])
        np.testing.assert_array_equal(
            engine.right_phase, old['right_phase_val'])
        self.assertIs(engine._frac, old['frac'])
        np.testing.assert_array_equal(engine._frac, old['frac_val'])
        self.assertIs(engine._z_hop, old['z_hop'])
        np.testing.assert_array_equal(engine._z_hop, old['z_hop_val'])
        self.assertIs(engine._zero_zeros, old['zero_zeros'])
        np.testing.assert_array_equal(
            engine._zero_zeros, old['zero_zeros_val'])
        self.assertIs(engine._idle, old['idle'])

    def test_reconfigure_noop_is_idempotent_and_sample_exact(self):
        left, right = make_audio(20, seed=99)
        profile = valid_profile(
            output_gain=1.2,
            bands=[
                (120.0, 2000.0, -35.0, 10.0, 60.0, 70.0),
                (2000.0, 4200.0, -36.0, 8.0, 20.0, 120.0),
                (4200.0, 11000.0, -39.0, 9.0, 11.0, 170.0),
            ],
        )
        first = HapticEngine()
        second = HapticEngine()
        self.assertTrue(first.reconfigure(profile))
        self.assertTrue(second.reconfigure(profile))
        self.assertTrue(second.reconfigure(profile))
        before = _engine_fingerprint(second)
        self.assertTrue(second.reconfigure(profile))
        self.assertEqual(_engine_fingerprint(second), before)
        # Equivalent int/float dict with default output_gain is a no-op too.
        default_engine = HapticEngine()
        default_fp = _engine_fingerprint(default_engine)
        self.assertTrue(default_engine.reconfigure(resolve_profile()))
        self.assertEqual(_engine_fingerprint(default_engine), default_fp)
        for index in range(20):
            l_block = left[index * HOP:(index + 1) * HOP]
            r_block = right[index * HOP:(index + 1) * HOP]
            a_l, a_r = first.process(l_block, r_block)
            b_l, b_r = second.process(l_block, r_block)
            np.testing.assert_array_equal(a_l, b_l)
            np.testing.assert_array_equal(a_r, b_r)

    def test_output_gain_ramp_pairs_shape_dtype_and_endpoints(self):
        left, right = make_audio(25, seed=314159)
        for start, end in ((0.0, 1.0), (1.0, 0.0),
                           (1.0, 1.5), (0.5, 1.0)):
            with self.subTest(start=start, end=end):
                engine = HapticEngine(
                    valid_profile(output_gain=start))
                ref = HapticEngine(valid_profile(output_gain=1.0))
                process_blocks(engine, left, right, 10)
                process_blocks(ref, left, right, 10)
                self.assertEqual(engine._output_gain_current, start)
                self.assertTrue(engine.reconfigure(
                    valid_profile(output_gain=end)))
                self.assertEqual(engine.output_gain, end)
                self.assertEqual(engine._output_gain_current, start)
                index = 10
                l_block = left[index * HOP:(index + 1) * HOP]
                r_block = right[index * HOP:(index + 1) * HOP]
                wl, wr = engine.process(l_block, r_block)
                ref_l, ref_r = ref.process(l_block, r_block)
                for out in (wl, wr):
                    self.assertEqual(out.shape, (HOP,))
                    self.assertEqual(out.dtype, np.float32)
                    self.assertTrue(np.isfinite(out).all())
                    self.assertLessEqual(float(np.max(np.abs(out))), 1.0)
                ramp = start + (end - start) * engine._frac[0]
                np.testing.assert_allclose(
                    wl,
                    np.clip(ref_l.astype(np.float64) * ramp, -1.0, 1.0)
                    .astype(np.float32),
                    rtol=1e-5, atol=1e-6)
                np.testing.assert_allclose(
                    wr,
                    np.clip(ref_r.astype(np.float64) * ramp, -1.0, 1.0)
                    .astype(np.float32),
                    rtol=1e-5, atol=1e-6)
                self.assertAlmostEqual(
                    float(wl[0]),
                    float(np.clip(float(ref_l[0]) * start, -1.0, 1.0)),
                    places=6)
                self.assertAlmostEqual(
                    float(wl[-1]),
                    float(np.clip(float(ref_l[-1]) * end, -1.0, 1.0)),
                    places=6)
                self.assertEqual(engine._output_gain_current, end)
                # Next block uses the steady scalar branch directly.
                index = 11
                l_block = left[index * HOP:(index + 1) * HOP]
                r_block = right[index * HOP:(index + 1) * HOP]
                wl2, wr2 = engine.process(l_block, r_block)
                ref_l2, ref_r2 = ref.process(l_block, r_block)
                np.testing.assert_allclose(
                    wl2,
                    np.clip(ref_l2.astype(np.float64) * end, -1.0, 1.0)
                    .astype(np.float32),
                    rtol=1e-5, atol=1e-6)
                np.testing.assert_allclose(
                    wr2,
                    np.clip(ref_r2.astype(np.float64) * end, -1.0, 1.0)
                    .astype(np.float32),
                    rtol=1e-5, atol=1e-6)

    def test_idle_fast_path_syncs_gain_and_recovery_uses_new_gain(self):
        zero = np.zeros(HOP, dtype=np.float32)
        engine = HapticEngine(valid_profile(output_gain=1.0))
        wl, wr = engine.process(zero, zero)
        self.assertTrue(engine._idle)
        self.assertIs(wl, engine._z_hop)
        self.assertIs(wr, engine._z_hop)
        self.assertTrue(engine.reconfigure(valid_profile(output_gain=1.5)))
        self.assertEqual(engine.output_gain, 1.5)
        self.assertEqual(engine._output_gain_current, 1.0)
        wl, wr = engine.process(zero, zero)
        self.assertIs(wl, engine._z_hop)
        self.assertIs(wr, engine._z_hop)
        self.assertEqual(engine._output_gain_current, 1.5)

        ref = HapticEngine(valid_profile(output_gain=1.0))
        ref.process(zero, zero)
        left, right = make_audio(1, seed=777)
        l_block = left[:HOP]
        r_block = right[:HOP]
        wl, wr = engine.process(l_block, r_block)
        ref_l, ref_r = ref.process(l_block, r_block)
        np.testing.assert_allclose(
            wl, np.clip(ref_l.astype(np.float64) * 1.5, -1.0, 1.0)
            .astype(np.float32), rtol=1e-5, atol=1e-6)
        np.testing.assert_allclose(
            wr, np.clip(ref_r.astype(np.float64) * 1.5, -1.0, 1.0)
            .astype(np.float32), rtol=1e-5, atol=1e-6)

    def test_carrier_phase_continuity_after_frequency_change(self):
        left, right = make_audio(20, seed=99)
        engine = HapticEngine()
        process_blocks(engine, left, right, 8)
        phase_obj = engine.phase
        phase_val = engine.phase.copy()
        prev_l_obj = engine.prev_amp_l
        prev_l_val = engine.prev_amp_l.copy()
        prev_r_obj = engine.prev_amp_r
        prev_r_val = engine.prev_amp_r.copy()
        right_obj = engine.right_phase
        right_val = engine.right_phase.copy()
        new = valid_profile(
            bands=[
                (120.0, 2000.0, -35.0, 9.0, 60.0, 80.0),
                (2000.0, 4200.0, -36.0, 7.0, 20.0, 130.0),
                (4200.0, 11000.0, -39.0, 8.0, 11.0, 190.0),
            ],
        )
        self.assertTrue(engine.reconfigure(new))
        self.assertIs(engine.phase, phase_obj)
        np.testing.assert_array_equal(engine.phase, phase_val)
        self.assertIs(engine.prev_amp_l, prev_l_obj)
        np.testing.assert_array_equal(engine.prev_amp_l, prev_l_val)
        self.assertIs(engine.prev_amp_r, prev_r_obj)
        np.testing.assert_array_equal(engine.prev_amp_r, prev_r_val)
        self.assertIs(engine.right_phase, right_obj)
        np.testing.assert_array_equal(engine.right_phase, right_val)
        self.assertEqual(list(engine.carriers), [80.0, 130.0, 190.0])
        np.testing.assert_array_equal(engine._phases_base[:, 0], 0.0)
        np.testing.assert_allclose(
            engine._phases_base[:, 1],
            2 * np.pi * engine.carriers / RATE, rtol=1e-12, atol=0)

        expected_l0 = math.tanh(float(np.sum(prev_l_val * np.sin(phase_val))))
        expected_r0 = math.tanh(float(np.sum(
            prev_r_val * np.sin(phase_val + right_val))))
        index = 8
        wl, wr = engine.process(left[index * HOP:(index + 1) * HOP],
                                right[index * HOP:(index + 1) * HOP])
        self.assertAlmostEqual(float(wl[0]), expected_l0, places=6)
        self.assertAlmostEqual(float(wr[0]), expected_r0, places=6)
        np.testing.assert_allclose(
            engine.phase,
            (phase_val + engine._dphase) % (2 * np.pi),
            rtol=1e-6, atol=1e-7)

    def test_structural_band_count_mismatch_returns_false_without_side_effects(self):
        left, right = make_audio(15, seed=42)
        engine = HapticEngine()
        process_blocks(engine, left, right, 6)
        before = _engine_fingerprint(engine)
        two_band = valid_profile(bands=[
            (120.0, 2000.0, -35.0, 9.0, 60.0, 65.0),
            (2000.0, 11000.0, -36.0, 7.0, 20.0, 115.0),
        ])
        four_band = valid_profile(bands=[
            (120.0, 2000.0, -35.0, 9.0, 60.0, 65.0),
            (2000.0, 4200.0, -36.0, 7.0, 20.0, 115.0),
            (4200.0, 8000.0, -39.0, 8.0, 11.0, 140.0),
            (8000.0, 11000.0, -39.0, 8.0, 11.0, 165.0),
        ])
        for profile in (two_band, four_band):
            self.assertFalse(engine.reconfigure(profile))
            self.assertEqual(_engine_fingerprint(engine), before)

    def test_invalid_profiles_are_rejected_without_side_effects(self):
        left, right = make_audio(10, seed=5)
        engine = HapticEngine()
        process_blocks(engine, left, right, 4)
        before = _engine_fingerprint(engine)
        base = valid_profile()
        bad_profiles = [None, [], 'bad', 7, object()]
        for key in ('floor_pct', 'floor_ms', 'span_hz', 'mask_floor',
                    'onset', 'accent_db', 'bands'):
            profile = copy.deepcopy(base)
            profile.pop(key)
            bad_profiles.append(profile)
        profile = copy.deepcopy(base)
        profile['unknown'] = 1
        bad_profiles.append(profile)
        for key in ('floor_pct', 'floor_ms', 'span_hz', 'mask_floor',
                    'onset', 'accent_db', 'output_gain'):
            for value in (True, False, '1', None, float('nan'),
                          float('inf'), float('-inf'), 1e9):
                profile = copy.deepcopy(base)
                profile[key] = value
                bad_profiles.append(profile)
        for key, value in (
                ('floor_pct', 0.099), ('floor_pct', 1e-9),
                ('floor_ms', 0.999), ('span_hz', 2000.001),
                ('mask_floor', 1.001), ('onset', 0.0009),
                ('accent_db', 120.001), ('output_gain', -0.001),
                ('output_gain', 4.001)):
            profile = copy.deepcopy(base)
            profile[key] = value
            bad_profiles.append(profile)
        for bands in ([], [base['bands'][0]] * 9,
                      {'0': [0, 100, -30, 0, 10, 10]},
                      '123456', (0, 100, -30, 0, 10, 10),
                      [[0, 100, -30, 0, 10, 10, 1]],
                      [[0, 100, -30, 0, 10, 10], 5]):
            profile = copy.deepcopy(base)
            profile['bands'] = bands
            bad_profiles.append(profile)
        for invalid in bad_profiles:
            with self.subTest(invalid=repr(invalid)[:100]):
                with self.assertRaises(ValueError):
                    engine.reconfigure(invalid)
                self.assertEqual(_engine_fingerprint(engine), before)
                if invalid is not None:
                    with self.assertRaises(ValueError):
                        HapticEngine(invalid)

    def test_boundary_profiles_and_missing_output_gain_accepted(self):
        minimum = {
            'floor_pct': 0.1,
            'floor_ms': 1.0,
            'span_hz': 1.0,
            'mask_floor': 0.0,
            'onset': 1e-3,
            'accent_db': -120.0,
            'bands': [(0.0, RATE / 2.0, -200.0, -240.0, 1.0, 1.0)],
        }
        maximum = {
            'floor_pct': 100.0,
            'floor_ms': 60000.0,
            'span_hz': 2000.0,
            'mask_floor': 1.0,
            'onset': 1000.0,
            'accent_db': 120.0,
            'bands': [(RATE / 2.0 - 1.0, RATE / 2.0, 0.0, 120.0,
                       60000.0, RATE / 2.0 - 1.0)],
            'output_gain': 4.0,
        }
        engine = HapticEngine(minimum)
        self.assertEqual(engine.output_gain, 1.0)
        self.assertEqual(engine.profile['output_gain'], 1.0)
        self.assertEqual(len(engine.carriers), 1)
        self.assertTrue(engine.reconfigure(maximum))
        self.assertEqual(engine.output_gain, 4.0)
        self.assertEqual(engine.profile['output_gain'], 4.0)
        self.assertEqual(engine.profile['bands'][0][0], RATE / 2.0 - 1.0)

    def test_no_pollution_of_inputs_defaults_and_engine_profile(self):
        grip_before = copy.deepcopy(GRIP_PROFILE)
        base_before = copy.deepcopy(BASE_GRIP_PROFILE)
        raw = resolve_profile(intensity=1.3, low_boost=1.7,
                              detail_boost=0.6)
        raw_before = copy.deepcopy(raw)
        engine = HapticEngine(raw)
        expected = validate_profile(raw_before)
        self.assertEqual(raw, raw_before)
        self.assertEqual(engine.profile, expected)
        self.assertIsNot(engine.profile, raw)
        self.assertIsNot(engine.profile['bands'], raw['bands'])
        self.assertIsNot(engine.gl.p, engine.profile)
        self.assertIsNot(engine.gr.p, engine.profile)
        self.assertIsNot(engine.gl.p, engine.gr.p)
        self.assertIsNot(engine.gl.p['bands'], engine.profile['bands'])
        self.assertIsNot(engine.ml.bands, engine.profile['bands'])
        self.assertIsNot(engine.ml.bands, engine.mr.bands)
        self.assertIsNot(engine.ml.idx, engine.mr.idx)
        self.assertIsNot(engine.ml.rel, engine.mr.rel)
        self.assertIsNot(engine.ml.env, engine.mr.env)
        # External mutation of the input does not reach the engine.
        raw['floor_pct'] = 99.0
        raw['output_gain'] = 0.0
        raw['bands'][0] = (0.0, 1.0, 0.0, 0.0, 1.0, 1.0)
        self.assertEqual(engine.profile, expected)
        self.assertEqual(engine.gl.p['floor_pct'], expected['floor_pct'])
        self.assertEqual(engine.gl.p['bands'], expected['bands'])
        self.assertEqual(engine.output_gain, 1.3)

        new = resolve_profile(intensity=1.4, low_boost=1.5,
                              detail_boost=1.2)
        new_before = copy.deepcopy(new)
        engine2 = HapticEngine()
        self.assertTrue(engine2.reconfigure(new))
        self.assertEqual(new, new_before)
        self.assertIsNot(engine2.profile, new)
        self.assertIsNot(engine2.gl.p, engine2.profile)
        self.assertIsNot(engine2.gl.p, new)
        self.assertIsNot(engine2.ml.bands, new['bands'])
        # Mutating engine.profile containers must not touch analyzer copies.
        engine2.profile['floor_pct'] = 5.0
        engine2.profile['bands'][0] = (0.0, 1.0, 0.0, 0.0, 1.0, 1.0)
        self.assertNotEqual(engine2.gl.p['floor_pct'], 5.0)
        self.assertNotEqual(engine2.ml.bands[0], (0.0, 1.0, 0.0, 0.0, 1.0, 1.0))
        # Mutating a reconfigure input afterwards does not reach the engine.
        new['bands'][0] = (0.0, 1.0, 0.0, 0.0, 1.0, 1.0)
        self.assertNotEqual(engine2.ml.bands[0], (0.0, 1.0, 0.0, 0.0, 1.0, 1.0))
        self.assertEqual(GRIP_PROFILE, grip_before)
        self.assertEqual(BASE_GRIP_PROFILE, base_before)

    def test_direct_output_gain_assignment_is_not_applied(self):
        zero = np.zeros(HOP, dtype=np.float32)
        engine = HapticEngine(valid_profile(output_gain=1.0))
        engine.output_gain = 0.25
        left, right = make_audio(2, seed=123)
        wl, wr = engine.process(left[:HOP], right[:HOP])
        ref = HapticEngine(valid_profile(output_gain=1.0))
        ref_l, ref_r = ref.process(left[:HOP], right[:HOP])
        np.testing.assert_array_equal(wl, ref_l)
        np.testing.assert_array_equal(wr, ref_r)
        self.assertEqual(engine._output_gain_current, 1.0)
        self.assertEqual(engine._output_gain_target, 1.0)

    def test_repeated_reconfigure_keeps_history_bounded_and_state_objects(self):
        left, right = make_audio(15, seed=22)
        engine = HapticEngine()
        process_blocks(engine, left, right, 10)
        refs = {
            'sl_buf': engine.sl_fft.buf,
            'sr_buf': engine.sr_fft.buf,
            'gl_H': engine.gl.H,
            'gl_hist': engine.gl.flux_hist,
            'gr_hist': engine.gr.flux_hist,
            'ml_env': engine.ml.env,
            'mr_env': engine.mr.env,
            'agc_hist': engine.agc.hist,
            'agc_buf': engine.agc._buf,
            'phase': engine.phase,
            'prev_l': engine.prev_amp_l,
            'frac': engine._frac,
            'z_hop': engine._z_hop,
        }
        hist_len = len(engine.gl.flux_hist)
        profiles = [
            valid_profile(output_gain=0.8, floor_pct=25.0,
                          floor_ms=200.0, span_hz=180.0,
                          mask_floor=0.3, onset=1.8, accent_db=3.0),
            valid_profile(output_gain=1.4, floor_pct=45.0,
                          floor_ms=420.0, span_hz=600.0,
                          mask_floor=0.5, onset=2.8, accent_db=-3.0),
        ]
        started = time.perf_counter()
        for index in range(240):
            self.assertTrue(engine.reconfigure(profiles[index % 2]))
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 5.0)
        self.assertIs(engine.sl_fft.buf, refs['sl_buf'])
        self.assertIs(engine.sr_fft.buf, refs['sr_buf'])
        self.assertIs(engine.gl.H, refs['gl_H'])
        self.assertIs(engine.gl.flux_hist, refs['gl_hist'])
        self.assertIs(engine.gr.flux_hist, refs['gr_hist'])
        self.assertIs(engine.ml.env, refs['ml_env'])
        self.assertIs(engine.mr.env, refs['mr_env'])
        self.assertIs(engine.agc.hist, refs['agc_hist'])
        self.assertIs(engine.agc._buf, refs['agc_buf'])
        self.assertIs(engine.phase, refs['phase'])
        self.assertIs(engine.prev_amp_l, refs['prev_l'])
        self.assertIs(engine._frac, refs['frac'])
        self.assertIs(engine._z_hop, refs['z_hop'])
        self.assertEqual(len(engine.gl.flux_hist), hist_len)
        self.assertLessEqual(len(engine.gl.flux_hist), 200)
        self.assertLessEqual(len(engine.agc.hist), engine.agc._maxlen)
        for index in range(10, 30):
            wl, wr = engine.process(left[index * HOP:(index + 1) * HOP],
                                    right[index * HOP:(index + 1) * HOP])
            self.assertEqual(wl.shape, (HOP,))
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
            self.assertLessEqual(float(np.max(np.abs(wl))), 1.0)
            self.assertLessEqual(float(np.max(np.abs(wr))), 1.0)

    def test_max_legal_span_hz_performance(self):
        profile = valid_profile(span_hz=2000.0)
        engine = HapticEngine()
        self.assertTrue(engine.reconfigure(profile))
        self.assertEqual(engine.gl.span, (
            max(1, int(round(2000.0 / (RATE / NFFT)))) | 1))
        left, right = make_audio(100, seed=20261224)
        times_ms = []
        started = time.perf_counter()
        for index in range(100):
            t0 = time.perf_counter_ns()
            wl, wr = engine.process(
                left[index * HOP:(index + 1) * HOP],
                right[index * HOP:(index + 1) * HOP])
            times_ms.append((time.perf_counter_ns() - t0) / 1e6)
            self.assertEqual(wl.shape, (HOP,))
            self.assertEqual(wr.shape, (HOP,))
            self.assertEqual(wl.dtype, np.float32)
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
            self.assertLessEqual(float(np.max(np.abs(wl))), 1.0)
            self.assertLessEqual(float(np.max(np.abs(wr))), 1.0)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 2.0)
        self.assertLess(float(np.percentile(times_ms, 95.0)), 9.5)

    def test_dsp_reconfigure_does_not_import_scipy(self):
        script = '\n'.join((
            "import sys",
            "sys.path.insert(0, sys.argv[1])",
            "from ds5.dsp import HapticEngine",
            "from ds5.haptic_profiles import resolve_profile",
            "engine = HapticEngine()",
            "assert engine.reconfigure(resolve_profile(intensity=1.2))",
            "engine.process([0.0] * 480, [0.0] * 480)",
            "scipy_loaded = any(name == 'scipy' or name.startswith('scipy.') "
            "for name in sys.modules)",
            "print('SCIPY=' + str(scipy_loaded))",
        ))
        proc = subprocess.run(
            [sys.executable, '-c', script, _ROOT],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('SCIPY=False', proc.stdout)


class DefaultDspGoldenTests(unittest.TestCase):
    def _assert_blocks(self, engine, left, right, expected, blocks):
        for index in range(blocks):
            wl, wr = engine.process(left[index * HOP:(index + 1) * HOP],
                                    right[index * HOP:(index + 1) * HOP])
            key = str(index)
            if key in expected:
                np.testing.assert_allclose(
                    compact(wl), expected[key]['l'],
                    rtol=1e-5, atol=1e-6, err_msg=f'block {key} left')
                np.testing.assert_allclose(
                    compact(wr), expected[key]['r'],
                    rtol=1e-5, atol=1e-6, err_msg=f'block {key} right')

    def test_active_default_golden(self):
        left, right = make_audio(100)
        self._assert_blocks(
            HapticEngine(), left, right, _GOLDEN['active'], 100)

    def test_non_one_initial_gain_golden(self):
        left, right = make_audio(60)
        engine = HapticEngine(resolve_profile(intensity=0.7))
        self.assertEqual(engine.output_gain, 0.7)
        self.assertEqual(engine._output_gain_current, 0.7)
        self._assert_blocks(
            engine, left, right, _GOLDEN['non_one_gain'], 60)

    def test_silence_idle_and_recovery_golden(self):
        zero = np.zeros(HOP, dtype=np.float32)
        engine = HapticEngine()
        for index, expected in enumerate(_GOLDEN['silence']):
            wl, wr = engine.process(zero, zero)
            self.assertEqual(bool(engine._idle), expected['idle'],
                             f'silence block {index}')
            self.assertEqual(
                wl is engine._z_hop and wr is engine._z_hop,
                expected['shared'])
            self.assertEqual(
                float(max(np.max(np.abs(wl)), np.max(np.abs(wr)))),
                expected['max'])
        left, right = make_audio(30, seed=777)
        self._assert_blocks(
            engine, left, right, _GOLDEN['recovery_from_idle'], 20)

    def test_active_to_idle_then_recovery_golden(self):
        left, right = make_audio(60, seed=4242)
        engine = HapticEngine()
        process_blocks(engine, left, right, 20)
        zero = np.zeros(HOP, dtype=np.float32)
        idle_at = None
        for index in range(400):
            engine.process(zero, zero)
            if engine._idle:
                idle_at = index
                break
        self.assertEqual(idle_at, _GOLDEN['idle_after_active_hop'])
        self._assert_blocks(
            engine, left, right, _GOLDEN['recovery_after_active'], 20)


if __name__ == '__main__':
    unittest.main(verbosity=2)
