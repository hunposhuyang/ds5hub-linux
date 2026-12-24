"""Frozen golden for default (untimestamped) synth/mixer behavior.

The expected values below were generated with the pre-change implementation
(0.3.1, HEAD f724951) using numpy 2.5.5 / scipy 1.18.1.  They capture the
legacy sample-by-sample behavior so the sample-clock / Timeline work can prove
the default no-timestamp path is unchanged.

Only deterministic, thread-free scenarios are used: fixed per-voice/layer
seeds, fixed input RNG seed, zero wall-clock dependence.  Comparisons use tight
``assert_allclose`` tolerances instead of fragile float hashes.
"""
import os
import sys
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.event_proto import Event, Layer  # noqa: E402
from ds5.event_synth import HOP, RATE, HapticSynth  # noqa: E402
from ds5.haptic_mixer import HapticMixer  # noqa: E402

# Generated with numpy 2.5.5 / scipy 1.18.1 on the unmodified 0.3.1 tree.
_GOLDEN_SYNTH = {
    'event_480': [
        [0.0, 0.80813557, 0.30250031, -0.06364117, 0.33785984,
         102.271225, 0.80915505],
        [0.0, 0.80860823, 0.30650163, -0.07641964, 0.33922263,
         101.705861, 0.80964315],
    ],
    'event_layer_960': [
        [-0.06563558, 0.25096798, -0.73274338, 0.38963595, 0.49023469,
         -41.391389, 1.01542032],
        [-0.07792711, 0.14545494, -0.66796201, 0.35445657, 0.40638036,
         -48.183396, 0.77633417],
    ],
    'release_480': [
        [0.39882329, 0.56925768, -0.14726658, -0.53303248, 0.47678078,
         54.854226, 0.75178236],
        [0.36071908, 0.36903942, -0.19029695, -0.38068825, 0.36315919,
         21.479266, 0.55792731],
    ],
    'tail_1200': [
        [-0.52917975, 0.03954597, -0.12213084, 0.04505625, 0.22359384,
         -44.872152, 0.52917975],
        [-0.37735981, -0.00400348, 0.02167717, 0.00162653, 0.19680762,
         -22.851155, 0.37735981],
    ],
    'cleared_480': [
        [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    ],
}

_GOLDEN_MIXER = {
    'event_block0': [
        [0.34499177, 0.75365412, 0.50116467, -0.32622612, 0.33898575,
         88.061618, 0.83970195],
        [0.05663653, 0.75162923, 0.20882247, -0.06288429, 0.33887727,
         93.118434, 0.81381053],
    ],
    'event_block1': [
        [-0.11277872, -0.39062619, 0.04313818, 0.11291596, 0.38879904,
         1.253474, 0.82553834],
        [-0.26469576, -0.08575671, -0.00929763, 0.34094143, 0.38346123,
         -1.704569, 0.77776253],
    ],
    'event_block5': [
        [-0.09881309, 0.16532318, 0.30947179, -0.13388225, 0.21307853,
         13.091376, 0.46482417],
        [-0.24501066, 0.06000257, 0.08845659, 0.03435467, 0.21737875,
         10.470396, 0.49579388],
    ],
    'layer_block6': [
        [0.00284079, -0.43814045, 0.12995553, 0.07495339, 0.19966678,
         -13.766533, 0.44346988],
        [0.18660696, -0.36315864, 0.16004674, 0.26508367, 0.19493004,
         -18.194874, 0.57031661],
    ],
    'layer_block10': [
        [-0.08776182, -0.08662126, 0.04459853, 0.07612281, 0.12572112,
         1.361974, 0.30149406],
        [-0.14929217, -0.13346601, 0.02722666, -0.04846204, 0.12759438,
         4.104723, 0.30196717],
    ],
    'layer_block15': [
        [-0.17055067, 0.04515486, 0.05210003, 0.01981105, 0.08682178,
         -0.519938, 0.23627235],
        [-0.10668959, -0.02997553, 0.00235088, -0.00275755, 0.08362687,
         -1.337381, 0.23956327],
    ],
    'release_block16': [
        [0.05944311, 0.03779584, -0.06448331, 0.15769331, 0.0679195,
         -12.015888, 0.16633563],
        [-0.00101626, -0.04038676, -0.07397197, 0.06833581, 0.06861403,
         -10.493243, 0.20206159],
    ],
    'release_block23': [
        [-0.05063633, 0.03605796, -0.02598238, -0.01344, 0.05387366,
         -0.063586, 0.17362054],
        [0.02088945, -0.02091117, 0.01700237, -0.05906792, 0.04863496,
         -1.265434, 0.19063869],
    ],
}

_GOLDEN_MIXER_STATUS = {
    'events': 1,
    'layers': 2,
    'dropped_events': 0,
    'inbox_dropped': 0,
    'sessions_cleared': 0,
    'synth': {'voices': 0, 'layers': 0, 'dropped': 0},
    'duck': 1.0,
}


class FakeInbox:
    def __init__(self):
        self._items = []
        self.drain_calls = []

    def push(self, session_id, cmd):
        self._items.append((session_id, cmd))

    def drain(self, max_items=64):
        self.drain_calls.append(max_items)
        batch = self._items[:max_items]
        del self._items[:max_items]
        return batch

    def __len__(self):
        return len(self._items)


def compact(x):
    x = np.asarray(x, dtype=np.float64)
    n = len(x)
    pts = [0, n // 3, (2 * n) // 3, n - 1] if n else []
    return [float(x[i]) for i in pts] + [
        float(np.sqrt(np.mean(x * x))),
        float(np.sum(x)),
        float(np.max(np.abs(x))),
    ]


def pair(l, r):
    return [compact(l), compact(r)]


class TimelineGoldenTests(unittest.TestCase):
    def test_default_synth_scenario_golden(self):
        synth = HapticSynth(RATE)
        synth.handle_event(7, Event('weapon.fire', 'pistol', 1.0, 0.0, seq=1))
        l, r = synth.process(480)
        np.testing.assert_allclose(pair(l, r), _GOLDEN_SYNTH['event_480'],
                                   rtol=1e-5, atol=1e-6)
        synth.handle_event(7, Event('impact', 'blunt', 0.8, -0.5))
        synth.handle_layer(
            7, Layer(id='rain', on=True, event='ambience.weather',
                     variant='rain', intensity=0.7, pan=0.2))
        l, r = synth.process(960)
        np.testing.assert_allclose(
            pair(l, r), _GOLDEN_SYNTH['event_layer_960'],
            rtol=1e-5, atol=1e-6)
        synth.handle_layer(
            7, Layer(id='rain', on=False, event=None, variant='default',
                     intensity=0.0, pan=0.0))
        l, r = synth.process(480)
        np.testing.assert_allclose(pair(l, r), _GOLDEN_SYNTH['release_480'],
                                   rtol=1e-5, atol=1e-6)
        l, r = synth.process(1200)
        np.testing.assert_allclose(pair(l, r), _GOLDEN_SYNTH['tail_1200'],
                                   rtol=1e-5, atol=1e-6)
        synth.clear_session(7)
        l, r = synth.process(480)
        np.testing.assert_array_equal(l, np.zeros(480, dtype=np.float32))
        np.testing.assert_array_equal(r, np.zeros(480, dtype=np.float32))
        np.testing.assert_allclose(pair(l, r), _GOLDEN_SYNTH['cleared_480'],
                                   rtol=0, atol=0)
        self.assertEqual(synth.sample_pos, 3600)

    def test_default_mixer_scenario_golden(self):
        inbox = FakeInbox()
        mixer = HapticMixer(inbox=inbox)
        rng = np.random.default_rng(20261224)
        inputs = [
            ((0.25 * rng.standard_normal(HOP)).astype(np.float32),
             (0.25 * rng.standard_normal(HOP)).astype(np.float32))
            for _ in range(24)
        ]
        inbox.push(3, Event('weapon.fire', 'pistol', 1.0, 0.0, seq=1))
        for i in range(6):
            l, r = mixer.process(*inputs[i], enabled=True)
            if i in (0, 1, 5):
                np.testing.assert_allclose(
                    pair(l, r), _GOLDEN_MIXER[f'event_block{i}'],
                    rtol=1e-5, atol=1e-6, err_msg=f'event_block{i}')
        inbox.push(
            3, Layer(id='rain', on=True, event='ambience.weather',
                     variant='rain', intensity=0.8, pan=0.0))
        for i in range(6, 16):
            l, r = mixer.process(*inputs[i], enabled=True)
            if i in (6, 10, 15):
                np.testing.assert_allclose(
                    pair(l, r), _GOLDEN_MIXER[f'layer_block{i}'],
                    rtol=1e-5, atol=1e-6, err_msg=f'layer_block{i}')
        inbox.push(
            3, Layer(id='rain', on=False, event=None, variant='default',
                     intensity=0.0, pan=0.0))
        for i in range(16, 24):
            l, r = mixer.process(*inputs[i], enabled=True)
            if i in (16, 23):
                np.testing.assert_allclose(
                    pair(l, r), _GOLDEN_MIXER[f'release_block{i}'],
                    rtol=1e-5, atol=1e-6, err_msg=f'release_block{i}')
        zeros = np.zeros(HOP, dtype=np.float32)
        for _ in range(400):
            mixer.process(zeros, zeros, enabled=True)
        idle_l, idle_r = mixer.process(*inputs[23], enabled=True)
        np.testing.assert_array_equal(idle_l, inputs[23][0])
        np.testing.assert_array_equal(idle_r, inputs[23][1])
        st = mixer.status()
        for key in ('events', 'layers', 'dropped_events', 'inbox_dropped',
                    'sessions_cleared'):
            self.assertEqual(st[key], _GOLDEN_MIXER_STATUS[key], key)
        self.assertEqual(st['synth'], _GOLDEN_MIXER_STATUS['synth'])
        self.assertAlmostEqual(st['duck'], _GOLDEN_MIXER_STATUS['duck'],
                               places=7)

    def test_idle_passthrough_is_bit_exact(self):
        mixer = HapticMixer(inbox=FakeInbox())
        rng = np.random.default_rng(7)
        for _ in range(8):
            l = (0.45 * rng.standard_normal(HOP)).astype(np.float32)
            r = (0.45 * rng.standard_normal(HOP)).astype(np.float32)
            ol, or_ = mixer.process(l, r, enabled=True)
            np.testing.assert_array_equal(ol, l)
            np.testing.assert_array_equal(or_, r)


if __name__ == '__main__':
    unittest.main(verbosity=2)
