"""Tests for the deterministic DualSense grip event/layer synthesizer."""
import math
import os
import sys
import time
import unittest

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import event_synth as event_synth_mod  # noqa: E402
from ds5.haptic_catalog import (  # noqa: E402
    DEFAULT_CATALOG,
    EventSpec,
    HapticCatalog,
)
from ds5.event_proto import (  # noqa: E402
    Event,
    Layer,
    LAYER_VARIANTS,
    TRANSIENT_VARIANTS,
)
from ds5.event_synth import (  # noqa: E402
    HOP,
    RATE,
    HapticSynth,
    MAX_LAYERS,
    MAX_LAYERS_PER_SESSION,
    MAX_VOICES,
    RecipeCoverageError,
    build_recipe_tables,
    resolve_layer_recipe,
    resolve_transient_recipe,
)


def event_cmd(event='weapon.fire', variant='pistol', intensity=1.0, pan=0.0, seq=1):
    return Event(event=event, variant=variant, intensity=intensity, pan=pan, seq=seq)


def layer_on(ident='rain', event='ambience.weather', variant='rain',
             intensity=1.0, pan=0.0):
    return Layer(id=ident, on=True, event=event, variant=variant,
                 intensity=intensity, pan=pan)


def layer_off(ident='rain'):
    return Layer(id=ident, on=False, event=None, variant='default',
                 intensity=0.0, pan=0.0)


def render_event(event, variant, intensity=1.0, pan=0.0, max_blocks=90):
    synth = HapticSynth()
    synth.handle_event(1, event_cmd(event, variant, intensity, pan))
    lefts, rights = [], []
    blocks = 0
    while blocks < max_blocks:
        wl, wr = synth.process(HOP)
        lefts.append(wl)
        rights.append(wr)
        blocks += 1
        if not synth.active():
            break
    left = np.concatenate(lefts) if lefts else np.zeros(0, np.float32)
    right = np.concatenate(rights) if rights else np.zeros(0, np.float32)
    return left, right, blocks, synth


def render_layer(event, variant, intensity=1.0, pan=0.0, blocks=60,
                 lease_ms=5000):
    synth = HapticSynth()
    synth.handle_layer(1, layer_on('l', event, variant, intensity, pan),
                       lease_ms=lease_ms)
    lefts, rights = [], []
    for _ in range(blocks):
        wl, wr = synth.process(HOP)
        lefts.append(wl)
        rights.append(wr)
    return (np.concatenate(lefts), np.concatenate(rights), synth)


def peak(x):
    return float(np.max(np.abs(x))) if np.size(x) else 0.0


def rms(x):
    x = np.asarray(x, dtype=np.float64)
    return float(math.sqrt(float(np.mean(x * x)))) if x.size else 0.0


def spectral_high_ratio(x, cutoff=500.0):
    x = np.asarray(x, dtype=np.float64).ravel()
    if x.size == 0:
        return 0.0
    power = np.abs(np.fft.rfft(x)) ** 2
    freqs = np.fft.rfftfreq(x.size, d=1.0 / RATE)
    total = float(np.sum(power))
    if total <= 0.0:
        return 0.0
    return float(np.sum(power[freqs > cutoff]) / total)


class EventSynthTests(unittest.TestCase):
    def test_constants_and_silence(self):
        self.assertEqual(RATE, 48000)
        self.assertEqual(HOP, 480)
        self.assertGreaterEqual(MAX_VOICES, 16)
        self.assertLessEqual(MAX_VOICES, 24)
        self.assertEqual(MAX_LAYERS, 8)
        self.assertEqual(MAX_LAYERS_PER_SESSION, 4)

        synth = HapticSynth()
        self.assertEqual(synth.sample_pos, 0)
        self.assertFalse(synth.active())
        self.assertFalse(synth.has_active_voices())
        self.assertFalse(synth.has_active_layers())
        self.assertEqual(synth.layer_count, 0)
        st = synth.status()
        self.assertEqual(st['voices'], 0)
        self.assertEqual(st['layers'], 0)
        self.assertEqual(st['dropped'], 0)

        wl, wr = synth.process()
        self.assertEqual(wl.shape, (HOP,))
        self.assertEqual(wr.shape, (HOP,))
        self.assertEqual(wl.dtype, np.float32)
        self.assertEqual(wr.dtype, np.float32)
        np.testing.assert_array_equal(wl, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(wr, np.zeros(HOP, dtype=np.float32))
        self.assertEqual(synth.sample_pos, HOP)

        wl2, wr2 = synth.process(123)
        self.assertEqual(wl2.shape, (123,))
        np.testing.assert_array_equal(wl2, np.zeros(123, dtype=np.float32))
        np.testing.assert_array_equal(wr2, np.zeros(123, dtype=np.float32))
        self.assertEqual(synth.sample_pos, HOP + 123)
        self.assertFalse(synth.active())

        wl0, wr0 = synth.process(0)
        self.assertEqual(wl0.shape, (0,))
        self.assertEqual(synth.sample_pos, HOP + 123)

        with self.assertRaises(ValueError):
            HapticSynth(rate=0)

    def test_all_transient_variants_and_fallback(self):
        self.assertIn('weapon.fire', TRANSIENT_VARIANTS)
        tested = 0
        for event, variants in TRANSIENT_VARIANTS.items():
            for variant in variants:
                with self.subTest(event=event, variant=variant):
                    left, right, blocks, synth = render_event(event, variant)
                    self.assertGreater(left.size, 0)
                    self.assertTrue(np.isfinite(left).all())
                    self.assertTrue(np.isfinite(right).all())
                    p = max(peak(left), peak(right))
                    self.assertGreater(p, 0.01, f'{event}/{variant} too quiet')
                    self.assertLessEqual(p, 1.1, f'{event}/{variant} too loud')
                    self.assertFalse(synth.active(),
                                     f'{event}/{variant} did not finish')
                    self.assertFalse(synth.has_active_voices())
                    self.assertEqual(synth.status()['voices'], 0)
                    tested += 1
        self.assertGreaterEqual(tested, 30)

        # Unknown variant safely falls back to the event's default recipe and
        # produces the same waveform as requesting 'default' explicitly.
        l_def, r_def, _, _ = render_event('weapon.fire', 'default')
        l_bad, r_bad, _, s_bad = render_event('weapon.fire', 'no-such-variant')
        self.assertEqual(l_bad.size, l_def.size)
        np.testing.assert_array_equal(l_bad, l_def)
        np.testing.assert_array_equal(r_bad, r_def)
        self.assertFalse(s_bad.active())

        # Unknown events / zero intensity never crash or leave active state.
        s = HapticSynth()
        s.handle_event(1, event_cmd('no.such.event', 'default', 1.0, 0.0))
        s.handle_event(1, event_cmd('weapon.fire', 'pistol', 0.0, 0.0))
        self.assertFalse(s.active())
        wl, wr = s.process(HOP)
        np.testing.assert_array_equal(wl, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(wr, np.zeros(HOP, dtype=np.float32))

    def test_material_distinction(self):
        grass_l, grass_r, _, _ = render_event('motion.footstep', 'grass')
        metal_l, metal_r, _, _ = render_event('motion.footstep', 'metal')
        self.assertGreater(max(peak(grass_l), peak(grass_r)),
                           max(peak(metal_l), peak(metal_r)) * 0.2)
        n = min(grass_l.size, metal_l.size)
        self.assertGreater(float(np.max(np.abs(grass_l[:n] - metal_l[:n]))), 0.05)
        self.assertGreater(float(np.sqrt(np.mean((grass_l[:n] - metal_l[:n]) ** 2))), 0.01)

        steel_l, steel_r, _, _ = render_event('combat.clash', 'steel')
        wood_l, wood_r, _, _ = render_event('combat.clash', 'wood')
        n = min(steel_l.size, wood_l.size)
        self.assertGreater(float(np.max(np.abs(steel_l[:n] - wood_l[:n]))), 0.05)
        # Steel rings longer and carries more high texture than wood.
        self.assertGreater(steel_l.size, wood_l.size)
        self.assertGreater(spectral_high_ratio(steel_l[:16000]),
                           spectral_high_ratio(wood_l[:16000]) * 2.0)

        wind_l, wind_r, _ = render_layer('ambience.weather', 'wind', blocks=50)
        rain_l, rain_r, _ = render_layer('ambience.weather', 'rain', blocks=50)
        self.assertGreater(rms(wind_l), 0.005)
        self.assertGreater(rms(rain_l), 0.005)
        diff_rms = math.sqrt((float(np.mean((wind_l - rain_l) ** 2)) +
                              float(np.mean((wind_r - rain_r) ** 2))) / 2.0)
        self.assertGreater(diff_rms, 0.005)
        self.assertNotAlmostEqual(spectral_high_ratio(wind_l), spectral_high_ratio(rain_l),
                                  places=4)

    def test_determinism_sample_exact(self):
        def run_sequence():
            synth = HapticSynth()
            out_l, out_r = [], []
            synth.handle_layer(11, layer_on('wind', 'ambience.weather', 'wind', 0.7, -0.3),
                               lease_ms=400)
            synth.handle_event(22, event_cmd('weapon.fire', 'shotgun', 0.8, 0.4, 1))
            synth.handle_event(11, event_cmd('motion.footstep', 'gravel', 0.6, -0.7, 2))
            for i in range(90):
                if i == 15:
                    synth.handle_layer(11, layer_on('wind', 'ambience.weather', 'wind',
                                                    0.95, -0.3), lease_ms=600)
                if i == 25:
                    synth.handle_event(22, event_cmd('impact', 'explosion', 1.0, 0.0, 3))
                if i == 45:
                    synth.handle_layer(22, layer_on('bow', 'motion.bow_draw', 'taut',
                                                    0.5, 0.2), lease_ms=400)
                if i == 65:
                    synth.handle_layer(22, layer_off('bow'))
                if i == 70:
                    synth.handle_event(11, event_cmd('ui.tick', 'confirm', 0.7, 0.5, 4))
                wl, wr = synth.process(HOP)
                out_l.append(wl)
                out_r.append(wr)
            return np.concatenate(out_l), np.concatenate(out_r), synth.status()

        a_l, a_r, a_st = run_sequence()
        b_l, b_r, b_st = run_sequence()
        np.testing.assert_array_equal(a_l, b_l)
        np.testing.assert_array_equal(a_r, b_r)
        self.assertEqual(a_st['dropped'], b_st['dropped'])
        self.assertEqual(a_st['voices'], b_st['voices'])
        self.assertEqual(a_st['layers'], b_st['layers'])

    def test_pan_independent_channels(self):
        for event, variant in (('weapon.fire', 'pistol'), ('impact', 'blunt')):
            left, right, _, _ = render_event(event, variant, pan=-1.0)
            self.assertGreater(peak(left), 0.1)
            self.assertEqual(peak(right), 0.0)
            self.assertTrue(np.all(right == 0))

            left, right, _, _ = render_event(event, variant, pan=1.0)
            self.assertEqual(peak(left), 0.0)
            self.assertTrue(np.all(left == 0))
            self.assertGreater(peak(right), 0.1)

            left, right, _, _ = render_event(event, variant, pan=0.0)
            self.assertGreater(peak(left), 0.1)
            self.assertGreater(peak(right), 0.1)
            self.assertTrue(np.any(left != 0))
            self.assertTrue(np.any(right != 0))

        # Half pan keeps both sides alive but favours the left one.
        left, right, _, _ = render_event('weapon.fire', 'rifle', pan=-0.5)
        self.assertGreater(rms(left), rms(right) * 1.2)
        self.assertGreater(rms(right), 0.001)

        for variant in ('wind', 'rain'):
            left, right, _ = render_layer('ambience.weather', variant, pan=-1.0, blocks=40)
            self.assertGreater(peak(left), 0.001)
            self.assertEqual(peak(right), 0.0)
            left, right, _ = render_layer('ambience.weather', variant, pan=1.0, blocks=40)
            self.assertEqual(peak(left), 0.0)
            self.assertGreater(peak(right), 0.001)
            left, right, _ = render_layer('ambience.weather', variant, pan=0.0, blocks=40)
            self.assertGreater(rms(left), 0.001)
            self.assertGreater(rms(right), 0.001)

    def test_intensity_zero_and_monotonic(self):
        for event, variant in (('weapon.fire', 'pistol'), ('impact', 'explosion')):
            left, right, _, synth = render_event(event, variant, intensity=0.0)
            self.assertEqual(peak(left), 0.0)
            self.assertEqual(peak(right), 0.0)
            self.assertFalse(synth.active())

            peaks = []
            rms_values = []
            for inten in (0.2, 0.5, 1.0):
                l, r, _, _ = render_event(event, variant, intensity=inten)
                peaks.append(max(peak(l), peak(r)))
                rms_values.append(rms(l))
            self.assertLess(peaks[0], peaks[1])
            self.assertLess(peaks[1], peaks[2])
            self.assertLess(rms_values[0], rms_values[1])
            self.assertLess(rms_values[1], rms_values[2])

        # Layer intensity 0 -> silent; increasing intensity is monotonic.
        zl, zr, zs = render_layer('ambience.weather', 'rain', intensity=0.0, blocks=40)
        self.assertLessEqual(max(peak(zl), peak(zr)), 1e-9)
        self.assertTrue(zs.has_active_layers())

        steady = []
        for inten in (0.2, 0.5, 1.0):
            l, r, _ = render_layer('ambience.weather', 'rain', intensity=inten,
                                   blocks=60)
            steady.append(rms(l[24000:]))
        self.assertLess(steady[0], steady[1])
        self.assertLess(steady[1], steady[2])
        self.assertLess(steady[2], 0.12)  # sustained layer stays low-energy

    def test_dc_free_and_band_limited(self):
        representatives = [
            ('weapon.fire', 'rifle'),
            ('motion.footstep', 'metal'),
            ('ui.tick', 'error'),
            ('impact', 'explosion'),
        ]
        for event, variant in representatives:
            with self.subTest(event=event, variant=variant):
                left, right, _, _ = render_event(event, variant, intensity=1.0)
                self.assertLess(abs(float(np.mean(left))), 1e-4)
                self.assertLess(abs(float(np.mean(right))), 1e-4)
                self.assertLess(abs(float(np.mean(np.concatenate([left, right])))), 1e-4)
                joined = np.concatenate([left, right])
                self.assertLess(spectral_high_ratio(joined, 500.0), 5e-3)
                self.assertLess(spectral_high_ratio(joined, 400.0), 5e-3)

        for event, variant in (('ambience.weather', 'wind'),
                               ('ambience.weather', 'rain'),
                               ('motion.bow_draw', 'taut')):
            with self.subTest(layer=f'{event}/{variant}'):
                left, right, _ = render_layer(event, variant, blocks=100)
                steady_l, steady_r = left[24000:], right[24000:]
                self.assertLess(abs(float(np.mean(steady_l))), 5e-3)
                self.assertLess(abs(float(np.mean(steady_r))), 5e-3)
                joined = np.concatenate([steady_l, steady_r])
                self.assertLess(spectral_high_ratio(joined, 500.0), 2e-2)
                self.assertLess(max(peak(steady_l), peak(steady_r)), 0.5)

    def test_voice_natural_end_and_large_process(self):
        synth = HapticSynth()
        synth.handle_event(1, event_cmd('impact', 'explosion', 1.0, 0.0))
        self.assertTrue(synth.has_active_voices())
        self.assertTrue(synth.active())
        blocks = 0
        while synth.active() and blocks < 90:
            wl, wr = synth.process(HOP)
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
            blocks += 1
        self.assertFalse(synth.active())
        self.assertLessEqual(blocks, 70)  # duration <= 600 ms plus one block
        self.assertGreater(blocks, 0)
        wl, wr = synth.process(HOP)
        np.testing.assert_array_equal(wl, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(wr, np.zeros(HOP, dtype=np.float32))
        self.assertEqual(synth.sample_pos, blocks * HOP + HOP)
        self.assertEqual(synth.status()['voices'], 0)

        # One large process() call also completes the voice and ends in zero.
        big = HapticSynth()
        big.handle_event(1, event_cmd('ui.tick', 'move', 1.0, 0.0))
        wl, wr = big.process(RATE)
        self.assertEqual(wl.shape, (RATE,))
        self.assertEqual(big.sample_pos, RATE)
        self.assertFalse(big.active())
        np.testing.assert_array_equal(wl[-1000:], np.zeros(1000, dtype=np.float32))
        np.testing.assert_array_equal(wr[-1000:], np.zeros(1000, dtype=np.float32))

    def test_layer_ttl_refresh_and_expiry(self):
        synth = HapticSynth()
        synth.handle_layer(1, layer_on('rain'), lease_ms=100)
        self.assertTrue(synth.has_active_layers())
        # Process 80 ms, then refresh the lease before the first expiry.
        for _ in range(8):
            synth.process(HOP)
        self.assertEqual(synth.sample_pos, 8 * HOP)
        synth.handle_layer(1, layer_on('rain', intensity=0.9), lease_ms=100)
        self.assertEqual(synth.layer_count, 1)
        self.assertEqual(synth.status()['dropped'], 0)
        # New expiry is at 180 ms; still active at 160 ms.
        for _ in range(8):
            synth.process(HOP)
        self.assertTrue(synth.has_active_layers())
        wl, wr = synth.process(HOP)  # 160..170 ms
        self.assertGreater(peak(wl) + peak(wr), 0.0001)

        # After expiry the layer fades out within ~150 ms and disappears,
        # leaving strict silence and inactive state well inside one second.
        expired_at = 18 * HOP
        inactive_at = None
        for i in range(100):
            wl, wr = synth.process(HOP)
            if not synth.active():
                inactive_at = synth.sample_pos
                break
        self.assertIsNotNone(inactive_at, 'expired layer never became inactive')
        self.assertGreaterEqual(inactive_at, expired_at)
        self.assertLessEqual(inactive_at - expired_at, RATE)  # <= 1 s after expiry
        self.assertFalse(synth.has_active_layers())
        self.assertEqual(synth.layer_count, 0)
        wl, wr = synth.process(HOP)
        np.testing.assert_array_equal(wl, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(wr, np.zeros(HOP, dtype=np.float32))

        # A single large process call also expires and clears the layer.
        big = HapticSynth()
        big.handle_layer(1, layer_on('wind'), lease_ms=100)
        wl, wr = big.process(RATE)
        self.assertFalse(big.active())
        self.assertEqual(big.status()['layers'], 0)
        np.testing.assert_array_equal(wl[-HOP:], np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(wr[-HOP:], np.zeros(HOP, dtype=np.float32))

    def test_layer_off_smooth_fade_and_retrigger(self):
        synth = HapticSynth()
        synth.handle_layer(1, layer_on('rain', intensity=1.0), lease_ms=5000)
        for _ in range(30):
            wl, wr = synth.process(HOP)
        self.assertTrue(synth.active())
        before = wl.copy()
        self.assertGreater(peak(before), 0.001)

        synth.handle_layer(1, layer_off('rain'))
        self.assertTrue(synth.has_active_layers(), 'fading layer must stay active')
        blocks_after = 0
        first_block = None
        fade_rms = []
        while synth.has_active_layers() and blocks_after < 60:
            wl, wr = synth.process(HOP)
            if first_block is None:
                first_block = wl.copy()
            fade_rms.append(rms(wl))
            blocks_after += 1
        self.assertIsNotNone(first_block)
        # Not an instant hard mute: audio remains on the first released block.
        self.assertGreater(peak(first_block), 0.001)
        self.assertGreater(fade_rms[0], 0.001)
        self.assertLess(blocks_after, 35)  # ~150 ms fade + 10 ms block granularity
        self.assertGreaterEqual(blocks_after, 5)  # not instantaneous
        self.assertFalse(synth.has_active_layers())
        self.assertFalse(synth.active())
        wl, wr = synth.process(HOP)
        np.testing.assert_array_equal(wl, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(wr, np.zeros(HOP, dtype=np.float32))

        # Re-triggering while fading revives the same layer smoothly.
        synth2 = HapticSynth()
        synth2.handle_layer(1, layer_on('rain'), lease_ms=5000)
        for _ in range(30):
            synth2.process(HOP)
        synth2.handle_layer(1, layer_off('rain'))
        for _ in range(3):
            synth2.process(HOP)
        synth2.handle_layer(1, layer_on('rain', intensity=0.8), lease_ms=5000)
        self.assertEqual(synth2.layer_count, 1)
        for _ in range(40):
            wl, wr = synth2.process(HOP)
        self.assertTrue(synth2.has_active_layers())
        self.assertGreater(peak(wl), 0.001)

        # Invalid layer commands are ignored without raising.
        synth3 = HapticSynth()
        synth3.handle_layer(1, Layer('x', True, None, 'default', 1.0, 0.0))
        synth3.handle_layer(1, layer_on('x', 'unknown.event', 'default'))
        synth3.handle_layer(1, layer_on('x', 'ambience.weather', 'unknown-variant'))
        self.assertEqual(synth3.layer_count, 1)  # variant fell back to default
        self.assertTrue(synth3.has_active_layers())

    def test_clear_session_isolation_and_clear_all(self):
        # Layers: session 1 hard-left, session 2 hard-right.
        synth = HapticSynth()
        synth.handle_layer(1, layer_on('a', 'ambience.weather', 'rain', 1.0, -1.0),
                           lease_ms=5000)
        synth.handle_layer(2, layer_on('b', 'ambience.weather', 'wind', 1.0, 1.0),
                           lease_ms=5000)
        for _ in range(20):
            wl, wr = synth.process(HOP)
        self.assertEqual(synth.layer_count, 2)
        self.assertGreater(peak(wl), 0.001)
        self.assertGreater(peak(wr), 0.001)

        synth.clear_session(1)
        self.assertEqual(synth.layer_count, 1)
        self.assertEqual(synth.status()['layers'], 1)
        self.assertTrue(synth.has_active_layers())
        for _ in range(10):
            wl, wr = synth.process(HOP)
            self.assertEqual(peak(wl), 0.0)
            self.assertGreater(peak(wr), 0.001)
        self.assertTrue(synth.active())

        # Clearing an unrelated session changes nothing.
        synth.clear_session(999)
        self.assertEqual(synth.layer_count, 1)
        self.assertTrue(synth.active())

        synth.clear_session(2)
        self.assertEqual(synth.layer_count, 0)
        self.assertFalse(synth.active())
        wl, wr = synth.process(HOP)
        np.testing.assert_array_equal(wl, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(wr, np.zeros(HOP, dtype=np.float32))

        # Voices are also session-scoped and removed immediately.
        v = HapticSynth()
        v.handle_event(101, event_cmd('weapon.fire', 'rifle', 1.0, -1.0, 1))
        v.handle_event(202, event_cmd('combat.hit', 'heavy', 1.0, 1.0, 2))
        for _ in range(2):
            v.process(HOP)
        self.assertTrue(v.has_active_voices())
        v.clear_session(101)
        wl, wr = v.process(HOP)
        self.assertEqual(peak(wl), 0.0)
        self.assertGreater(peak(wr), 0.001)
        self.assertTrue(v.has_active_voices())
        v.clear_session(202)
        self.assertFalse(v.has_active_voices())
        self.assertFalse(v.active())
        wl, wr = v.process(HOP)
        np.testing.assert_array_equal(wl, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(wr, np.zeros(HOP, dtype=np.float32))

        # clear_all drops voices and layers immediately.
        c = HapticSynth()
        c.handle_layer(1, layer_on('r', 'ambience.weather', 'rain'), lease_ms=5000)
        c.handle_event(2, event_cmd('weapon.fire', 'pistol'))
        c.process(HOP)
        self.assertTrue(c.active())
        c.clear_all()
        self.assertFalse(c.active())
        self.assertEqual(c.layer_count, 0)
        self.assertEqual(c.status()['voices'], 0)
        wl, wr = c.process(HOP)
        np.testing.assert_array_equal(wl, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(wr, np.zeros(HOP, dtype=np.float32))

    def test_expired_layer_can_be_replaced_at_lease_boundary(self):
        synth = HapticSynth()
        for i in range(MAX_LAYERS_PER_SESSION):
            synth.handle_layer(1, layer_on(f's{i}'), lease_ms=10)
        self.assertEqual(synth.status()['dropped'], 0)
        synth.process(HOP)  # advance past the 10 ms lease
        synth.handle_layer(1, layer_on('replacement'), lease_ms=5000)
        st = synth.status()
        self.assertEqual(st['dropped'], 0)
        self.assertTrue(synth.has_active_layers())
        self.assertGreaterEqual(st['layers'], 1)

    def test_voice_and_layer_limits_no_crash(self):
        # Voice cap: extras are dropped without pre-rendering; count is capped.
        synth = HapticSynth()
        for i in range(MAX_VOICES + 12):
            synth.handle_event(1, event_cmd('weapon.fire', 'pistol', 1.0, 0.0, i))
        st = synth.status()
        self.assertEqual(st['voices'], MAX_VOICES)
        self.assertEqual(st['dropped'], 12)
        wl, wr = synth.process(HOP)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        # Individual voices are peak-bounded <= ~0.95; simultaneous voices
        # sum linearly here (the downstream mixer/limiter handles the bus).
        self.assertLessEqual(peak(wl), MAX_VOICES * 1.0)
        self.assertLessEqual(peak(wr), MAX_VOICES * 1.0)
        synth.clear_all()

        # Per-session layer limit (4), global limit (8): excess rejected.
        ls = HapticSynth()
        for i in range(MAX_LAYERS_PER_SESSION + 3):
            ls.handle_layer(1, layer_on(f'a{i}', 'ambience.weather', 'rain', 0.5, 0.0),
                            lease_ms=5000)
        self.assertEqual(ls.layer_count, MAX_LAYERS_PER_SESSION)
        self.assertEqual(ls.status()['layers'], MAX_LAYERS_PER_SESSION)
        self.assertGreaterEqual(ls.status()['dropped'], 3)

        for sid in (2, 3):
            for i in range(MAX_LAYERS_PER_SESSION + 2):
                ls.handle_layer(sid, layer_on(f'b{sid}_{i}', 'ambience.weather',
                                              'wind', 0.5, 0.0), lease_ms=5000)
        self.assertEqual(ls.layer_count, MAX_LAYERS)
        self.assertEqual(ls.status()['layers'], MAX_LAYERS)

        wl, wr = ls.process(HOP)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        # Each sustained layer is low-energy; a handful may sum linearly.
        self.assertLessEqual(peak(wl), 2.0)
        self.assertLessEqual(peak(wr), 2.0)

        # Updating an existing layer key does not consume extra capacity.
        before = ls.status()['layers']
        ls.handle_layer(1, layer_on('a0', 'ambience.weather', 'default', 0.9, 0.2),
                        lease_ms=5000)
        self.assertEqual(ls.status()['layers'], before)

        ls.clear_all()
        self.assertFalse(ls.active())

    def test_two_second_stress_scenario_timing(self):
        synth = HapticSynth()
        synth.handle_layer(1, layer_on('rain', 'ambience.weather', 'rain', 0.8, -0.2),
                           lease_ms=10000)
        synth.handle_layer(2, layer_on('draw', 'motion.bow_draw', 'taut', 0.5, 0.4),
                           lease_ms=10000)
        sequence = [
            ('weapon.fire', 'pistol'), ('motion.footstep', 'gravel'),
            ('combat.clash', 'steel'), ('ui.tick', 'confirm'),
            ('impact', 'blunt'), ('combat.hit', 'flesh'),
            ('motion.swing', 'blade'), ('weapon.fire', 'smg'),
        ]
        start = time.perf_counter()
        blocks = 0
        for i in range(200):  # 200 * 10 ms = 2 s
            if i % 3 == 0:
                event, variant = sequence[(i // 3) % len(sequence)]
                synth.handle_event(1 + (i % 3), event_cmd(event, variant,
                                                          0.6 + 0.1 * (i % 4),
                                                          ((i % 5) - 2) / 2.0, i))
            if i == 50:
                synth.handle_event(2, event_cmd('weapon.fire', 'shotgun', 1.0, 0.0, 999))
            if i == 80:
                synth.handle_layer(2, layer_off('draw'))
            if i == 120:
                synth.handle_layer(1, layer_on('rain', 'ambience.weather', 'rain',
                                               0.9, -0.2), lease_ms=10000)
            if i == 160:
                synth.clear_session(3)
            wl, wr = synth.process(HOP)
            self.assertTrue(np.isfinite(wl).all())
            self.assertTrue(np.isfinite(wr).all())
            self.assertEqual(wl.shape, (HOP,))
            self.assertEqual(wr.shape, (HOP,))
            blocks += 1
        elapsed = time.perf_counter() - start
        print(f'\n2 s multi-event/multi-layer synth scenario: {elapsed * 1000:.1f} ms '
              f'for {blocks} blocks')
        self.assertEqual(blocks, 200)
        self.assertEqual(synth.sample_pos, 200 * HOP)
        self.assertLess(elapsed, 1.0)
        synth.clear_all()
        self.assertFalse(synth.active())


    def test_fading_layers_share_capacity_with_active_layers(self):
        # Burst-on/off layers without rendering must stay bounded; previously
        # fading layers were uncounted and could accumulate without limit.
        synth = HapticSynth()
        for i in range(200):
            synth.handle_layer(1, layer_on(f'burst{i}', 'ambience.weather',
                                           'rain'), lease_ms=5000)
            synth.handle_layer(1, layer_off(f'burst{i}'))
            self.assertLessEqual(len(synth._layers), MAX_LAYERS)
        self.assertLessEqual(len(synth._layers), MAX_LAYERS_PER_SESSION)
        self.assertEqual(synth.status()['layers'], len(synth._layers))

        # Across many sessions the total cap also includes fading layers.
        multi = HapticSynth()
        for i in range(120):
            sid = (i % 7) + 1
            ident = f's{i}'
            multi.handle_layer(sid, layer_on(ident, 'ambience.weather', 'rain'),
                               lease_ms=5000)
            multi.handle_layer(sid, layer_off(ident))
            self.assertLessEqual(len(multi._layers), MAX_LAYERS)
        self.assertLessEqual(multi.layer_count, MAX_LAYERS)

    def test_new_layer_evicts_oldest_fading_and_keeps_active(self):
        synth = HapticSynth()
        for i in range(MAX_LAYERS_PER_SESSION):
            synth.handle_layer(1, layer_on(f'old{i}', 'ambience.weather',
                                           'rain', 0.3), lease_ms=5000)
        active_before = sum(1 for layer in synth._layers.values() if layer.on)
        self.assertEqual(active_before, MAX_LAYERS_PER_SESSION)
        for i in range(MAX_LAYERS_PER_SESSION):
            synth.handle_layer(1, layer_off(f'old{i}'))
        self.assertEqual(synth.layer_count, MAX_LAYERS_PER_SESSION)

        synth.handle_layer(1, layer_on('brandnew', 'ambience.weather',
                                       'rain', 0.4), lease_ms=5000)
        self.assertEqual(synth.layer_count, MAX_LAYERS_PER_SESSION)
        keys = set(synth._layers)
        self.assertIn((1, 'brandnew'), keys)
        self.assertNotIn((1, 'old0'), keys)  # oldest fading layer evicted
        self.assertEqual(
            sum(1 for _, ident in keys if ident.startswith('old')),
            MAX_LAYERS_PER_SESSION - 1)
        self.assertTrue(synth.has_active_layers())

    def test_layer_churn_with_processing_bounded_and_fast(self):
        synth = HapticSynth()
        started = time.perf_counter()
        for i in range(120):
            synth.handle_layer(1, layer_on(f'c{i}', 'ambience.weather',
                                           'rain', 0.3), lease_ms=5000)
            synth.process(HOP)
            synth.handle_layer(1, layer_off(f'c{i}'))
            if i % 2 == 0:
                wl, wr = synth.process(HOP)
                self.assertTrue(np.isfinite(wl).all())
                self.assertTrue(np.isfinite(wr).all())
            self.assertLessEqual(len(synth._layers), MAX_LAYERS_PER_SESSION)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 2.0,
                        f'layer churn render took {elapsed:.3f}s')
        self.assertLessEqual(synth.layer_count, MAX_LAYERS)
        wl, wr = synth.process(HOP)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())


    # -- explicit sample cursor (seek / render_at / at_sample) -----------
    def test_process_input_normalization_preserves_legacy_contract(self):
        synth = HapticSynth()
        for bad in (None, 'bad', -1, -480):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    synth.process(bad)
        self.assertEqual(synth.sample_pos, 0)

        # Zero-length (including False -> 0) must not purge or expire state.
        synth.handle_layer(1, layer_on('lease0'), lease_ms=0)
        layer = synth._layers[(1, 'lease0')]
        self.assertTrue(layer.on)
        wl, wr = synth.process(0)
        self.assertEqual(wl.shape, (0,))
        self.assertEqual(wr.shape, (0,))
        self.assertEqual(wl.dtype, np.float32)
        self.assertTrue(layer.on)
        self.assertIs(synth._layers[(1, 'lease0')], layer)
        self.assertEqual(synth.sample_pos, 0)
        wl, wr = synth.process(False)
        self.assertEqual(wl.shape, (0,))
        self.assertTrue(layer.on)
        self.assertEqual(synth.sample_pos, 0)

        # Legacy int() coercion accepts floats, numeric strings and bools.
        cases = ((3.9, 3), ('240', 240), (True, 1), (480.0, 480))
        for raw, expected in cases:
            s2 = HapticSynth()
            wl, wr = s2.process(raw)
            self.assertEqual(wl.shape, (expected,))
            self.assertEqual(wr.shape, (expected,))
            self.assertEqual(s2.sample_pos, expected)

        # With active state process(n) still routes through render_at.
        s3 = HapticSynth()
        s3.handle_event(1, event_cmd())
        wl, wr = s3.process(480)
        s4 = HapticSynth()
        s4.handle_event(1, event_cmd())
        wl2, wr2 = s4.render_at(0, 480)
        np.testing.assert_array_equal(wl, wl2)
        np.testing.assert_array_equal(wr, wr2)
        self.assertEqual(s3.sample_pos, 480)

    def test_seek_gap_without_active_and_validation(self):
        synth = HapticSynth()
        for bad in (-1, -480, True, False, 1.0, 480.0, '480', None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    synth.seek(bad)
        self.assertEqual(synth.seek(0), 0)
        self.assertEqual(synth.sample_pos, 0)
        self.assertEqual(synth.seek(960), 960)
        self.assertEqual(synth.sample_pos, 960)
        with self.assertRaises(ValueError):
            synth.seek(959)
        with self.assertRaises(ValueError):
            synth.seek(0)
        self.assertEqual(synth.sample_pos, 960)
        # Rendering continues from the seek target.
        wl, wr = synth.process(HOP)
        np.testing.assert_array_equal(wl, np.zeros(HOP, dtype=np.float32))
        np.testing.assert_array_equal(wr, np.zeros(HOP, dtype=np.float32))
        self.assertEqual(synth.sample_pos, 960 + HOP)
        self.assertEqual(synth.seek(960 + HOP), 960 + HOP)

    def test_seek_rejected_with_active_states(self):
        # Active voice.
        s_voice = HapticSynth()
        s_voice.handle_event(1, event_cmd())
        with self.assertRaises(ValueError):
            s_voice.seek(100)
        self.assertEqual(s_voice.seek(0), 0)  # equal cursor remains a no-op
        self.assertEqual(s_voice.sample_pos, 0)

        # Future-scheduled voice state counts as active.
        s_future = HapticSynth()
        s_future.handle_event(1, event_cmd(), at_sample=1000)
        self.assertEqual(s_future.sample_pos, 0)
        self.assertTrue(s_future.active())
        with self.assertRaises(ValueError):
            s_future.seek(100)
        with self.assertRaises(ValueError):
            s_future.seek(2000)

        # Active layer.
        s_layer = HapticSynth()
        s_layer.handle_layer(1, layer_on('l'), lease_ms=1000)
        with self.assertRaises(ValueError):
            s_layer.seek(100)
        self.assertEqual(s_layer.sample_pos, 0)

    def test_seek_allowed_after_voice_finished(self):
        synth = HapticSynth()
        synth.handle_event(1, event_cmd('ui.tick', 'move', 1.0, 0.0))
        synth.process(6000)  # ui.tick/move is 0.10 s = 4800 samples
        self.assertEqual(synth.sample_pos, 6000)
        self.assertFalse(synth.has_active_voices())
        self.assertEqual(synth.seek(20000), 20000)
        self.assertEqual(synth.sample_pos, 20000)

    def test_render_at_contract_and_zero_length(self):
        synth = HapticSynth()
        for bad in (-1, True, False, 1.0, '0', None):
            with self.subTest(start=bad):
                with self.assertRaises(ValueError):
                    synth.render_at(bad, 0)
            with self.subTest(n=bad):
                with self.assertRaises(ValueError):
                    synth.render_at(0, bad)
        wl, wr = synth.render_at(0, 0)
        self.assertEqual(wl.shape, (0,))
        self.assertEqual(wr.shape, (0,))
        self.assertEqual(wl.dtype, np.float32)
        self.assertEqual(synth.sample_pos, 0)

        # n == 0 must not purge finished voices or expire layers.
        synth.handle_event(1, event_cmd())
        synth.handle_layer(2, layer_on('lease0'), lease_ms=0)
        layer = synth._layers[(2, 'lease0')]
        self.assertTrue(layer.on)
        voices_before = list(synth._voices)
        wl, wr = synth.render_at(0, 0)
        self.assertEqual(wl.shape, (0,))
        self.assertTrue(layer.on)
        self.assertIs(synth._layers[(2, 'lease0')], layer)
        self.assertEqual(len(synth._voices), len(voices_before))
        self.assertEqual(synth.sample_pos, 0)

        # start must equal the current cursor exactly.
        with self.assertRaises(ValueError):
            synth.render_at(1, HOP)
        synth.render_at(0, HOP)
        self.assertEqual(synth.sample_pos, HOP)
        with self.assertRaises(ValueError):
            synth.render_at(0, HOP)
        with self.assertRaises(ValueError):
            synth.render_at(HOP + 480, HOP)
        # render_at strictly requires start == cursor; use seek for gaps.
        s2 = HapticSynth()
        with self.assertRaises(ValueError):
            s2.render_at(480, HOP)
        self.assertEqual(s2.sample_pos, 0)

    def test_render_at_long_block_matches_hop_chunks_and_layer_expiry(self):
        def setup():
            s = HapticSynth()
            s.handle_event(1, event_cmd('weapon.fire', 'pistol', 0.9, 0.2))
            s.handle_event(2, event_cmd('impact', 'blunt', 0.7, -0.4),
                           at_sample=600)
            # Lease of 10 ms expires exactly on a HOP chunk boundary (480).
            s.handle_layer(3, layer_on('rain', intensity=0.8), lease_ms=10)
            return s

        a = setup()
        b = setup()
        c = setup()
        al, ar = a.render_at(0, 3 * HOP)
        bl_parts, br_parts = [], []
        for _ in range(3):
            pos = b.sample_pos
            wl, wr = b.render_at(pos, HOP)
            bl_parts.append(wl)
            br_parts.append(wr)
        bl = np.concatenate(bl_parts)
        br = np.concatenate(br_parts)
        np.testing.assert_array_equal(al, bl)
        np.testing.assert_array_equal(ar, br)
        # process(1440) uses the same HOP chunking path as render_at.
        cl, cr = c.process(3 * HOP)
        np.testing.assert_array_equal(al, cl)
        np.testing.assert_array_equal(ar, cr)
        self.assertEqual(a.sample_pos, 3 * HOP)
        self.assertEqual(b.sample_pos, 3 * HOP)
        self.assertEqual(c.sample_pos, 3 * HOP)
        # Layer expired on the second chunk boundary (pos 480) and began its
        # fade; the future voice at 600 still rendered.
        self.assertIn((3, 'rain'), a._layers)
        self.assertFalse(a._layers[(3, 'rain')].on)
        self.assertGreater(peak(al[600:]), 0.0)
        self.assertGreater(peak(al[480:600]), 0.0)

    def test_handle_event_at_sample_shift_equivalence(self):
        for k in (0, 123, 600):
            with self.subTest(k=k):
                cmd = event_cmd('weapon.fire', 'pistol', 0.9, 0.3)
                total = 1800
                shifted = HapticSynth()
                shifted.handle_event(1, cmd, at_sample=k)
                al, ar = shifted.render_at(0, total)
                self.assertEqual(shifted.sample_pos, total)
                if k:
                    np.testing.assert_array_equal(
                        al[:k], np.zeros(k, dtype=np.float32))
                    np.testing.assert_array_equal(
                        ar[:k], np.zeros(k, dtype=np.float32))
                # Reference: advance an idle synth across the gap, then
                # schedule at the current cursor and render the remainder.
                ref = HapticSynth()
                if k:
                    zl, zr = ref.process(k)
                    np.testing.assert_array_equal(
                        zl, np.zeros(k, dtype=np.float32))
                    np.testing.assert_array_equal(
                        zr, np.zeros(k, dtype=np.float32))
                ref.handle_event(1, cmd)
                bl, br = ref.render_at(ref.sample_pos, total - k)
                np.testing.assert_allclose(
                    al[k:], bl, rtol=0, atol=0)
                np.testing.assert_allclose(
                    ar[k:], br, rtol=0, atol=0)
                self.assertGreater(peak(al), 0.0)

    def test_handle_event_at_sample_validation_future_and_full_pool(self):
        synth = HapticSynth()
        for bad in (-1, -10, True, False, 1.0, 10.0, '10'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    synth.handle_event(1, event_cmd(), at_sample=bad)
        # Past positions are rejected; cursor positions are accepted.
        synth.process(100)
        with self.assertRaises(ValueError):
            synth.handle_event(1, event_cmd(), at_sample=99)
        synth.handle_event(1, event_cmd('ui.tick', 'move', 1.0, 0.0),
                           at_sample=100)
        self.assertEqual(synth.sample_pos, 100)

        # Future voice does not render before its due sample.
        future = HapticSynth()
        future.handle_event(1, event_cmd('ui.tick', 'move', 1.0, 0.0),
                            at_sample=960)
        self.assertEqual(future.sample_pos, 0)
        zl, zr = future.render_at(0, 480)
        np.testing.assert_array_equal(zl, np.zeros(480, dtype=np.float32))
        np.testing.assert_array_equal(zr, np.zeros(480, dtype=np.float32))
        self.assertEqual(future.sample_pos, 480)
        zl, zr = future.render_at(480, 480)
        np.testing.assert_array_equal(zl, np.zeros(480, dtype=np.float32))
        np.testing.assert_array_equal(zr, np.zeros(480, dtype=np.float32))
        self.assertEqual(future.sample_pos, 960)
        wl, wr = future.render_at(960, HOP)
        self.assertGreater(peak(wl), 0.0)
        self.assertEqual(future.sample_pos, 960 + HOP)

        # Future-scheduled voices occupy the bounded voice pool.
        full = HapticSynth()
        for i in range(MAX_VOICES):
            full.handle_event(1 + (i % 3), event_cmd('ui.tick', 'move'),
                              at_sample=10000 + i)
        self.assertEqual(len(full._voices), MAX_VOICES)
        self.assertEqual(full.status()['dropped'], 0)
        full.handle_event(2, event_cmd('ui.tick', 'move'), at_sample=20000)
        self.assertEqual(len(full._voices), MAX_VOICES)
        self.assertEqual(full.status()['dropped'], 1)
        self.assertEqual(full.sample_pos, 0)
        # Rendering a gap before the future voices keeps them reserved.
        zl, zr = full.process(HOP)
        np.testing.assert_array_equal(zl, np.zeros(HOP, dtype=np.float32))
        self.assertEqual(len(full._voices), MAX_VOICES)
        self.assertEqual(full.sample_pos, HOP)


class RecipeCoverageAndResolverTests(unittest.TestCase):
    @staticmethod
    def _catalog():
        return HapticCatalog((
            EventSpec('transient', 't.one', ('a', 'default')),
            EventSpec('layer', 'l.one', ('x', 'default'),
                      intensity_default=0.4),
        ))

    @staticmethod
    def _bases():
        return ({
            't.one': event_synth_mod._TRANSIENT_BASE['impact'],
        }, {
            'l.one': event_synth_mod._LAYER_BASE['ambience.weather'],
        })

    def test_identity_exports_and_default_tables(self):
        import ds5.haptic_catalog as catalog
        import ds5.event_proto as proto
        self.assertIs(Event, catalog.Event)
        self.assertIs(Event, proto.Event)
        self.assertIs(Layer, catalog.Layer)
        self.assertIs(Layer, proto.Layer)
        self.assertFalse(hasattr(event_synth_mod, '_GENERIC_RECIPE'))
        self.assertTrue(issubclass(RecipeCoverageError, ValueError))
        for name in ('HapticSynth', 'RATE', 'HOP', 'MAX_VOICES', 'MAX_LAYERS',
                     'MAX_LAYERS_PER_SESSION', 'Event', 'Layer',
                     'TRANSIENT_VARIANTS', 'LAYER_VARIANTS',
                     'RecipeCoverageError', 'build_recipe_tables',
                     'resolve_transient_recipe', 'resolve_layer_recipe'):
            self.assertIn(name, event_synth_mod.__all__)
        transient, layer = build_recipe_tables(
            DEFAULT_CATALOG,
            event_synth_mod._TRANSIENT_BASE,
            event_synth_mod._LAYER_BASE,
            event_synth_mod._TRANSIENT_OVERRIDES,
            event_synth_mod._LAYER_OVERRIDES)
        self.assertEqual(transient, event_synth_mod._TRANSIENT_RECIPES)
        self.assertEqual(layer, event_synth_mod._LAYER_RECIPES)
        self.assertEqual(len(transient), 46)
        self.assertEqual(len(layer), 5)

    def test_build_recipe_tables_valid_custom_and_empty_override(self):
        catalog = self._catalog()
        tbase, lbase = self._bases()
        t_recipe, l_recipe = build_recipe_tables(
            catalog, tbase, lbase,
            {('t.one', 'a'): {}}, {('l.one', 'x'): {}})
        self.assertEqual(t_recipe[('t.one', 'a')], tbase['t.one'])
        self.assertEqual(t_recipe[('t.one', 'default')], tbase['t.one'])
        self.assertEqual(l_recipe[('l.one', 'x')], lbase['l.one'])
        self.assertEqual(l_recipe[('l.one', 'default')], lbase['l.one'])

        t_recipe, l_recipe = build_recipe_tables(
            catalog, tbase, lbase,
            {('t.one', 'a'): {'peak': 0.25}},
            {('l.one', 'x'): {'corr': 0.5, 'mods': ()}})
        self.assertEqual(t_recipe[('t.one', 'a')].peak, 0.25)
        self.assertEqual(t_recipe[('t.one', 'default')].peak,
                         tbase['t.one'].peak)
        self.assertEqual(l_recipe[('l.one', 'x')].corr, 0.5)
        self.assertEqual(l_recipe[('l.one', 'x')].mods, ())

    def test_build_recipe_tables_aggregates_all_errors(self):
        catalog = self._catalog()
        tbase, lbase = self._bases()
        with self.assertRaises(RecipeCoverageError) as ctx:
            build_recipe_tables(
                catalog,
                {'ghost': tbase['t.one']},  # missing t.one + extra ghost
                {},  # missing l.one
                {
                    ('t.one', 'default'): {'peak': 0.1},
                    ('t.one', 'b'): {'peak': 0.2},
                    ('ghost', 'a'): {'peak': 0.3},
                },
                {
                    ('l.one', 'x'): {'bogus': 1},
                    ('l.one', 'default'): {'corr': 0.2},
                })  # missing t.one/a and l.one/x
        msg = str(ctx.exception)
        for needle in (
            'transient t.one/default: missing base recipe',
            'transient ghost/default: unexpected base recipe',
            'layer l.one/default: missing base recipe',
            'transient t.one/a: missing explicit recipe override',
            'transient t.one/default: default variant must use base recipe',
            'transient t.one/b: override for unknown variant',
            'transient ghost/a: override for unknown event',
            'layer l.one/x: unknown recipe field',
            'layer l.one/default: default variant must use base recipe',
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, msg)
        with self.assertRaises(RecipeCoverageError) as ctx:
            build_recipe_tables(
                catalog, tbase, lbase, {('t.one', 'a'): {}}, {})
        self.assertIn(
            'layer l.one/x: missing explicit recipe override',
            str(ctx.exception))

    def test_build_recipe_tables_field_validation_matrix(self):
        catalog = self._catalog()
        tbase, lbase = self._bases()
        bad_transient = (
            ({'bogus': 1}, 'bogus'),
            ({'dur': 'x'}, 'dur'),
            ({'dur': 0}, 'dur'),
            ({'dur': float('nan')}, 'dur'),
            ({'modes': ((1, 2),)}, 'modes'),
            ({'modes': ((1, 2, 0),)}, 'modes'),
            ({'grain': 2}, 'grain'),
            ({'width': 1}, 'width'),
            ({'noise_lo': -1}, 'noise_lo'),
        )
        for over, field in bad_transient:
            with self.subTest(field=field, over=over):
                with self.assertRaises(RecipeCoverageError) as ctx:
                    build_recipe_tables(
                        catalog, tbase, lbase,
                        {('t.one', 'a'): over}, {('l.one', 'x'): {}})
                msg = str(ctx.exception)
                self.assertIn('t.one/a', msg)
                self.assertIn(field, msg)
        for over in (['not', 'a', 'mapping'], {'modes': 'bad'},
                     {'modes': [('x', 1, 2)]}):
            with self.subTest(over=over):
                with self.assertRaises(RecipeCoverageError) as ctx:
                    build_recipe_tables(
                        catalog, tbase, lbase,
                        {('t.one', 'a'): over}, {('l.one', 'x'): {}})
                self.assertIn('t.one/a', str(ctx.exception))
        bad_layer = (
            ({'bogus': 1}, 'bogus'),
            ({'lo': 'x'}, 'lo'),
            ({'amp': -1}, 'amp'),
            ({'corr': 2}, 'corr'),
            ({'mods': ((1, 2, 3),)}, 'mods'),
            ({'mods': ((1, 2),)}, 'mods'),
            (['bad'], 'l.one/x'),
        )
        for over, field in bad_layer:
            with self.subTest(field=field, over=over):
                with self.assertRaises(RecipeCoverageError) as ctx:
                    build_recipe_tables(
                        catalog, tbase, lbase,
                        {('t.one', 'a'): {}}, {('l.one', 'x'): over})
                msg = str(ctx.exception)
                self.assertIn('l.one/x', msg)
                self.assertIn(field, msg)
        # Malformed override key shape is reported too.
        with self.assertRaises(RecipeCoverageError) as ctx:
            build_recipe_tables(
                catalog, tbase, lbase,
                {('t.one', 'a'): {}, 'bad-key': {}},
                {('l.one', 'x'): {}})
        self.assertIn('bad-key', str(ctx.exception))

    def test_resolver_injection_rules_and_missing_errors(self):
        catalog = self._catalog()
        default_recipe = event_synth_mod._TRANSIENT_BASE['impact']
        a_recipe = event_synth_mod._TRANSIENT_BASE['weapon.fire']
        recipes = {('t.one', 'default'): default_recipe}
        self.assertIs(resolve_transient_recipe(
            't.one', 'unknown', catalog, recipes), default_recipe)
        self.assertIs(resolve_transient_recipe(
            't.one', None, catalog, recipes), default_recipe)
        self.assertIs(resolve_transient_recipe(
            't.one', 'default', catalog, recipes), default_recipe)
        self.assertIsNone(resolve_transient_recipe(
            'missing', 'default', catalog, recipes))
        self.assertIsNone(resolve_transient_recipe(
            'l.one', 'x', catalog, recipes))
        self.assertIsNone(resolve_transient_recipe(
            123, 'default', catalog, recipes))
        # Declared variant missing raises; never falls back to default/first.
        with self.assertRaises(RecipeCoverageError) as ctx:
            resolve_transient_recipe('t.one', 'a', catalog, recipes)
        self.assertIn('t.one/a', str(ctx.exception))
        # Only first variant present is not a fallback for missing default.
        with self.assertRaises(RecipeCoverageError) as ctx:
            resolve_transient_recipe(
                't.one', 'unknown', catalog, {('t.one', 'a'): a_recipe})
        self.assertIn('t.one/default', str(ctx.exception))
        with self.assertRaises(RecipeCoverageError) as ctx:
            resolve_transient_recipe(
                't.one', 'default', catalog, {('t.one', 'a'): a_recipe})
        self.assertIn('t.one/default', str(ctx.exception))

        layer_default = event_synth_mod._LAYER_BASE['ambience.weather']
        lrecipes = {('l.one', 'default'): layer_default}
        self.assertIs(resolve_layer_recipe(
            'l.one', 'unknown', catalog, lrecipes), layer_default)
        self.assertIsNone(resolve_layer_recipe(
            'missing', 'default', catalog, lrecipes))
        self.assertIsNone(resolve_layer_recipe(
            't.one', 'a', catalog, lrecipes))
        with self.assertRaises(RecipeCoverageError) as ctx:
            resolve_layer_recipe('l.one', 'x', catalog, lrecipes)
        self.assertIn('l.one/x', str(ctx.exception))
        with self.assertRaises(RecipeCoverageError) as ctx:
            resolve_layer_recipe(
                'l.one', 'unknown', catalog,
                {('l.one', 'x'): layer_default})
        self.assertIn('l.one/default', str(ctx.exception))

    def test_resolver_none_uses_current_module_tables(self):
        original_t = event_synth_mod._TRANSIENT_RECIPES
        original_l = event_synth_mod._LAYER_RECIPES
        try:
            event_synth_mod._TRANSIENT_RECIPES = {}
            event_synth_mod._LAYER_RECIPES = {}
            with self.assertRaises(RecipeCoverageError) as ctx:
                resolve_transient_recipe('impact', 'default')
            self.assertIn('impact/default', str(ctx.exception))
            with self.assertRaises(RecipeCoverageError) as ctx:
                event_synth_mod._resolve_transient_recipe('impact', 'default')
            self.assertIn('impact/default', str(ctx.exception))
            with self.assertRaises(RecipeCoverageError) as ctx:
                resolve_layer_recipe('ambience.weather', 'default')
            self.assertIn('ambience.weather/default', str(ctx.exception))
            with self.assertRaises(RecipeCoverageError) as ctx:
                event_synth_mod._resolve_layer_recipe(
                    'ambience.weather', 'default')
            self.assertIn('ambience.weather/default', str(ctx.exception))
        finally:
            event_synth_mod._TRANSIENT_RECIPES = original_t
            event_synth_mod._LAYER_RECIPES = original_l
        self.assertIs(resolve_transient_recipe('impact', 'default'),
                      original_t[('impact', 'default')])
        self.assertIs(resolve_layer_recipe('ambience.weather', 'default'),
                      original_l[('ambience.weather', 'default')])


if __name__ == '__main__':
    unittest.main(verbosity=2)
