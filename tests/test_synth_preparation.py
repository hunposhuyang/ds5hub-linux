"""Tests for explicit event-synth preparation and prepared-product consumption."""
from __future__ import annotations

import builtins
import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import event_synth as event_synth_mod  # noqa: E402
from ds5 import synth_preparation  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine  # noqa: E402
from ds5.event_proto import Event, Layer  # noqa: E402
from ds5.event_synth import (  # noqa: E402
    HOP,
    RATE,
    HapticSynth,
    prepare,
)
from ds5.haptic_mixer import HapticMixer  # noqa: E402
from ds5.synth_preparation import PreparedSynth  # noqa: E402


def _child_env():
    env = os.environ.copy()
    old_pythonpath = env.get('PYTHONPATH', '')
    env['PYTHONPATH'] = (
        str(_ROOT) + (os.pathsep + old_pythonpath if old_pythonpath else '')
    )
    return env


def _run_child(script):
    return subprocess.run(
        [sys.executable, '-c', script, str(_ROOT)],
        cwd=str(_ROOT),
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=90,
    )


def _result_json(proc, marker):
    lines = [
        line for line in proc.stdout.splitlines()
        if line.startswith(marker)
    ]
    if not lines:
        return None
    return json.loads(lines[-1].split('=', 1)[1])


def _real_signal():
    from scipy import signal
    return signal


class ImportBoundaryTests(unittest.TestCase):
    def test_preparation_module_import_is_stdlib_only(self):
        script = r"""
import json
import sys
root = sys.argv[1]
sys.path.insert(0, root)
import ds5.synth_preparation as synth_preparation

prep_loaded = sorted(
    name for name in sys.modules
    if name == 'scipy' or name.startswith('scipy.')
    or name == 'numpy' or name.startswith('numpy.')
)

import ds5.event_synth as event_synth

event_synth_scipy = sorted(
    name for name in sys.modules
    if name == 'scipy.signal' or name.startswith('scipy.signal.')
)
print('DS5_PREP_IMPORT_RESULT=' + json.dumps({
    'prep_loaded': prep_loaded,
    'event_synth_scipy': event_synth_scipy,
}))
"""
        proc = _run_child(script)
        self.assertEqual(
            proc.returncode, 0,
            f'child failed:\nstdout={proc.stdout}\nstderr={proc.stderr}')
        result = _result_json(proc, 'DS5_PREP_IMPORT_RESULT=')
        self.assertIsNotNone(result, proc.stdout)
        self.assertEqual(result['prep_loaded'], [])
        self.assertEqual(result['event_synth_scipy'], [])

    def test_no_scipy_eventless_path_and_failed_prepare_are_safe(self):
        script = r"""
import builtins
import json
import sys
root = sys.argv[1]
sys.path.insert(0, root)

real_import = builtins.__import__


def blocked_import(name, *args, **kwargs):
    if name == 'scipy' or name.startswith('scipy.'):
        raise ImportError('scipy blocked for test: ' + name)
    return real_import(name, *args, **kwargs)


builtins.__import__ = blocked_import

import ds5.event_synth as event_synth
import ds5.synth_preparation as synth_preparation
from ds5.event_proto import Event

prepared = synth_preparation.prepare()
prewarm_ok = bool(event_synth.prewarm())
synth = event_synth.HapticSynth()
# Unknown events are ignored before any preparation is attempted.
synth.handle_event(1, Event('no.such.event', 'default', 1.0, 0.0))
wl, wr = synth.process(event_synth.HOP)
loaded = sorted(
    name for name in sys.modules
    if name == 'scipy' or name.startswith('scipy.')
)
print('DS5_PREP_NO_SCIPY_RESULT=' + json.dumps({
    'prepared_none': prepared is None,
    'prewarm_ok': prewarm_ok,
    'loaded': loaded,
    'active': bool(synth.active()),
    'silent': bool((wl == 0).all() and (wr == 0).all()),
    'shape_l': list(wl.shape),
    'shape_r': list(wr.shape),
}))
"""
        proc = _run_child(script)
        self.assertEqual(
            proc.returncode, 0,
            f'child failed:\nstdout={proc.stdout}\nstderr={proc.stderr}')
        result = _result_json(proc, 'DS5_PREP_NO_SCIPY_RESULT=')
        self.assertIsNotNone(result, proc.stdout)
        self.assertTrue(result['prepared_none'])
        self.assertFalse(result['prewarm_ok'])
        self.assertEqual(result['loaded'], [])
        self.assertFalse(result['active'])
        self.assertTrue(result['silent'])
        self.assertEqual(result['shape_l'], [HOP])
        self.assertEqual(result['shape_r'], [HOP])


class PreparedProductTests(unittest.TestCase):
    def test_prepared_product_is_read_only_and_covers_recipe_tables(self):
        prepared = prepare(RATE)
        self.assertIsInstance(prepared, PreparedSynth)
        self.assertEqual(prepared.rate, RATE)
        self.assertIsNot(prepared.transient_recipes,
                         event_synth_mod._TRANSIENT_RECIPES)
        self.assertIsNot(prepared.layer_recipes,
                         event_synth_mod._LAYER_RECIPES)
        self.assertEqual(
            dict(prepared.transient_recipes),
            event_synth_mod._TRANSIENT_RECIPES)
        self.assertEqual(
            dict(prepared.layer_recipes),
            event_synth_mod._LAYER_RECIPES)
        self.assertEqual(len(prepared.transient_recipes), 46)
        self.assertEqual(len(prepared.layer_recipes), 5)
        self.assertEqual(prepared.recipes('transient'),
                         prepared.transient_recipes)
        self.assertEqual(prepared.recipes('layer'),
                         prepared.layer_recipes)
        with self.assertRaises(ValueError):
            prepared.recipes('bogus')

        expected_bp = {
            (float(r.noise_lo), float(r.noise_hi), 4)
            for r in event_synth_mod._TRANSIENT_RECIPES.values()
        } | {
            (float(r.lo), float(r.hi), 4)
            for r in event_synth_mod._LAYER_RECIPES.values()
        }
        self.assertEqual(set(prepared.bandpass_filters), expected_bp)
        self.assertIn((340.0, 6), prepared.lowpass_filters)
        self.assertIn((340.0, 4), prepared.lowpass_filters)

        # Mapping/attribute/array immutability.
        key = next(iter(prepared.transient_recipes))
        with self.assertRaises(TypeError):
            prepared.transient_recipes[key] = None
        with self.assertRaises(TypeError):
            prepared.bandpass_filters[None] = None
        with self.assertRaises(AttributeError):
            prepared.rate = 44100

        sig = _real_signal()
        checked_bp = set()
        for recipe in event_synth_mod._TRANSIENT_RECIPES.values():
            base = prepared.transient_base(recipe)
            self.assertEqual(len(base), 4)
            for arr in base[:3]:
                self.assertFalse(arr.flags.writeable)
            with self.assertRaises(ValueError):
                base[0][0] = 0.0
            bp_key = (float(recipe.noise_lo), float(recipe.noise_hi), 4)
            if bp_key not in checked_bp:
                checked_bp.add(bp_key)
                sos = prepared.bandpass_sos(*bp_key)
                self.assertFalse(sos.flags.writeable)
                expected = sig.butter(
                    4, [float(recipe.noise_lo), float(recipe.noise_hi)],
                    btype='bandpass', fs=float(RATE), output='sos')
                np.testing.assert_array_equal(sos, expected)
        for recipe in event_synth_mod._LAYER_RECIPES.values():
            key = (float(recipe.lo), float(recipe.hi), 4)
            sos = prepared.bandpass_sos(*key)
            self.assertFalse(sos.flags.writeable)
            expected = sig.butter(
                4, [float(recipe.lo), float(recipe.hi)],
                btype='bandpass', fs=float(RATE), output='sos')
            np.testing.assert_array_equal(sos, expected)

        lp6 = prepared.lowpass_sos(340.0, 6)
        lp4 = prepared.lowpass_sos(340.0, 4)
        self.assertFalse(lp6.flags.writeable)
        self.assertFalse(lp4.flags.writeable)
        np.testing.assert_array_equal(
            lp6,
            sig.butter(6, 340.0, btype='low', fs=float(RATE), output='sos'))
        np.testing.assert_array_equal(
            lp4,
            sig.butter(4, 340.0, btype='low', fs=float(RATE), output='sos'))

        # The prepared base is the legacy modal/window formula, independent
        # of the render path.
        recipe = event_synth_mod._TRANSIENT_BASE['impact']
        t, modal, win, wsum = prepared.transient_base(recipe)
        n = max(1, int(round(float(recipe.dur) * RATE)))
        expected_t = np.arange(n, dtype=np.float64) / float(RATE)
        expected_modal = np.zeros(n, dtype=np.float64)
        for freq, amp, tau in recipe.modes:
            f = min(max(float(freq), 20.0), RATE * 0.45)
            tau = max(float(tau), 1e-4)
            expected_modal += (float(amp) * np.exp(-expected_t / tau)
                               * np.sin(2.0 * np.pi * f * expected_t))
        attack = event_synth_mod._smooth_attack(
            expected_t, float(recipe.attack))
        dur = max(float(recipe.dur), 1.0 / RATE)
        tail = min(event_synth_mod._TAIL_S, dur * 0.25)
        tail_env = event_synth_mod._smooth_attack(
            np.maximum(0.0, dur - expected_t), tail)
        expected_win = attack * tail_env
        expected_wsum = float(np.sum(expected_win))
        np.testing.assert_array_equal(t, expected_t)
        np.testing.assert_array_equal(modal, expected_modal)
        np.testing.assert_array_equal(win, expected_win)
        self.assertEqual(wsum, expected_wsum)

        # Prepared sosfilt uses the same values as a direct SciPy call.
        x = np.linspace(-0.5, 0.5, 2 * 32, dtype=np.float64).reshape(2, 32)
        sos = prepared.bandpass_sos(
            recipe.noise_lo, recipe.noise_hi, 4)
        expected_y = sig.sosfilt(
            sig.butter(4, [float(recipe.noise_lo), float(recipe.noise_hi)],
                       btype='bandpass', fs=float(RATE), output='sos'),
            x, axis=1)
        np.testing.assert_array_equal(
            prepared.sosfilt(sos, x, axis=1), expected_y)

    def test_prepare_is_idempotent_and_hot_path_has_no_lazy_import_or_build(self):
        real_signal = _real_signal()

        class CountingSignal:
            def __init__(self, inner):
                self._inner = inner
                self.butter_calls = 0
                self.sosfilt_calls = 0

            def butter(self, *args, **kwargs):
                self.butter_calls += 1
                return self._inner.butter(*args, **kwargs)

            def sosfilt(self, *args, **kwargs):
                self.sosfilt_calls += 1
                return self._inner.sosfilt(*args, **kwargs)

        counting = CountingSignal(real_signal)
        loader_calls = []

        def loader():
            loader_calls.append(1)
            return counting

        first = prepare(RATE, signal_loader=loader)
        self.assertIsNotNone(first)
        self.assertEqual(len(loader_calls), 1)
        self.assertGreater(counting.butter_calls, 0)
        butter_after_prepare = counting.butter_calls
        sosfilt_after_prepare = counting.sosfilt_calls

        second = prepare(RATE, signal_loader=loader)
        self.assertIs(second, first)
        self.assertEqual(len(loader_calls), 1)
        self.assertEqual(counting.butter_calls, butter_after_prepare)
        self.assertEqual(counting.sosfilt_calls, sosfilt_after_prepare)

        synth = HapticSynth(RATE, prepared=first)
        real_import = builtins.__import__
        import_attempts = []

        def guarded_import(name, *args, **kwargs):
            if name == 'scipy' or name.startswith('scipy.'):
                import_attempts.append(name)
                raise AssertionError(f'unexpected lazy import: {name}')
            return real_import(name, *args, **kwargs)

        event = Event('weapon.fire', 'pistol', 1.0, 0.0, seq=1)
        layer = Layer(id='bed', on=True, event='ambience.weather',
                      variant='rain', intensity=0.6, pan=0.1)
        with mock.patch('builtins.__import__', guarded_import), \
                mock.patch.object(
                    synth_preparation, 'build_transient_base',
                    side_effect=AssertionError('transient base built')), \
                mock.patch.object(
                    synth_preparation, 'build_bandpass_sos',
                    side_effect=AssertionError('bandpass built')), \
                mock.patch.object(
                    synth_preparation, 'build_lowpass_sos',
                    side_effect=AssertionError('lowpass built')), \
                mock.patch.object(
                    event_synth_mod, '_resolve_transient_recipe',
                    side_effect=AssertionError('live transient resolve')), \
                mock.patch.object(
                    event_synth_mod, '_resolve_layer_recipe',
                    side_effect=AssertionError('live layer resolve')):
            synth.handle_event(1, event)
            synth.handle_layer(1, layer, lease_ms=100)
            for _ in range(4):
                wl, wr = synth.process(HOP)
                self.assertTrue(np.isfinite(wl).all())
                self.assertTrue(np.isfinite(wr).all())
        self.assertEqual(import_attempts, [])
        self.assertEqual(counting.butter_calls, butter_after_prepare)
        self.assertGreater(counting.sosfilt_calls, sosfilt_after_prepare)
        self.assertTrue(synth.active())

    def test_prepare_reads_injected_and_current_recipe_tables(self):
        default_prepared = prepare(RATE)
        original_transient = event_synth_mod._TRANSIENT_RECIPES
        impact = original_transient[('impact', 'default')]
        custom_recipe = dataclasses.replace(impact, peak=0.11)
        custom_transient = {('impact', 'default'): custom_recipe}
        custom_layer = {}
        provider_calls = []

        def provider():
            provider_calls.append(1)
            return custom_transient, custom_layer

        prepared = prepare(RATE, recipes_provider=provider)
        self.assertIsNotNone(prepared)
        self.assertIsNot(prepared, default_prepared)
        self.assertEqual(provider_calls, [1])
        self.assertEqual(dict(prepared.transient_recipes),
                         custom_transient)
        self.assertEqual(dict(prepared.layer_recipes), custom_layer)
        self.assertIn(custom_recipe, prepared.transient_bases)
        self.assertIn(
            (float(custom_recipe.noise_lo), float(custom_recipe.noise_hi), 4),
            prepared.bandpass_filters)

        again = prepare(RATE, recipes_provider=provider)
        self.assertIs(again, prepared)
        self.assertEqual(provider_calls, [1, 1])

        synth = HapticSynth(RATE, prepared=prepared)
        synth.handle_event(1, Event('impact', 'default', 1.0, 0.0, seq=1))
        chunks = []
        while synth.active():
            chunks.append(synth.process(HOP))
        left = np.concatenate([c[0] for c in chunks])
        peak = float(np.max(np.abs(left)))
        self.assertAlmostEqual(peak, 0.11, places=5)

        # In-place monkeypatching of the live table changes the cache key and
        # is picked up on the next prepare; restoring returns the cached
        # default product.
        with mock.patch.dict(
                event_synth_mod._TRANSIENT_RECIPES,
                {('impact', 'default'): custom_recipe}):
            patched = prepare(RATE)
            self.assertIsNot(patched, default_prepared)
            self.assertIs(patched.transient_recipes[('impact', 'default')],
                          custom_recipe)
        restored = prepare(RATE)
        self.assertIs(restored, default_prepared)

    def test_prepare_failure_modes_and_lazy_fallback(self):
        for bad in (0, -1, True, None, 'nope'):
            with self.subTest(rate=bad):
                self.assertIsNone(prepare(bad))
                with self.assertRaises(ValueError):
                    prepare(bad, strict=True)

        def exploding_loader():
            raise RuntimeError('loader boom')

        self.assertIsNone(prepare(RATE, signal_loader=exploding_loader))
        with self.assertRaises(RuntimeError):
            prepare(RATE, signal_loader=exploding_loader, strict=True)

        def exploding_provider():
            raise RuntimeError('provider boom')

        self.assertIsNone(prepare(RATE, recipes_provider=exploding_provider))
        self.assertIsNone(prepare(RATE, recipes_provider=lambda: 42))

        class BadButter:
            def butter(self, *args, **kwargs):
                raise RuntimeError('butter boom')

            def sosfilt(self, *args, **kwargs):
                return None

        self.assertIsNone(
            prepare(RATE, signal_loader=lambda: BadButter()))
        # Failures are not cached and do not disturb the default product.
        self.assertIsNotNone(prepare(RATE))
        lazy = HapticSynth(RATE)
        self.assertIsNone(lazy.prepared)
        lazy.handle_event(
            1, Event('weapon.fire', 'pistol', 1.0, 0.0, seq=1))
        self.assertIsNotNone(lazy.prepared)
        self.assertEqual(lazy.prepared.rate, RATE)
        wl, wr = lazy.process(HOP)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        self.assertGreater(float(np.max(np.abs(wl))), 0.0)

    def test_haptic_synth_and_mixer_accept_prepared_injection(self):
        prepared = prepare(RATE)
        synth = HapticSynth(RATE, prepared=prepared)
        self.assertIs(synth.prepared, prepared)
        self.assertIsNone(HapticSynth(RATE).prepared)
        with self.assertRaises(ValueError):
            HapticSynth(24000, prepared=prepared)
        with self.assertRaises(ValueError):
            HapticSynth(RATE, prepared=object())

        class FakeInbox:
            def __init__(self):
                self.items = []
                self.dropped = 0

            def push(self, session_id, command):
                self.items.append((session_id, command))

            def drain(self, max_items=64):
                batch = self.items[:max_items]
                del self.items[:max_items]
                return batch

            def clear(self):
                self.items.clear()

        mixer = HapticMixer(inbox=FakeInbox(), prepared=prepared)
        self.assertIs(mixer.synth.prepared, prepared)
        self.assertIsNone(HapticMixer().synth.prepared)
        with self.assertRaises(ValueError):
            HapticMixer(synth=HapticSynth(), prepared=prepared)

        inbox = FakeInbox()
        inbox.push(1, Event('weapon.fire', 'pistol', 1.0, 0.0, seq=1))
        active_mixer = HapticMixer(inbox=inbox, prepared=prepared)
        zeros = np.zeros(HOP, dtype=np.float32)
        wl, wr = active_mixer.process(zeros, zeros, enabled=True)
        self.assertTrue(np.isfinite(wl).all())
        self.assertTrue(np.isfinite(wr).all())
        self.assertGreater(float(np.max(np.abs(wl))), 0.0)
        self.assertEqual(active_mixer.status()['events'], 1)

    def test_prepared_and_lazy_outputs_are_byte_identical(self):
        prepared = prepare(RATE)

        def render(use_prepared):
            synth = (HapticSynth(RATE, prepared=prepared)
                     if use_prepared else HapticSynth(RATE))
            chunks = []
            synth.handle_event(
                7, Event('weapon.fire', 'pistol', 1.0, 0.0, seq=1))
            chunks.append(synth.process(HOP))
            synth.handle_layer(
                7, Layer(id='rain', on=True, event='ambience.weather',
                         variant='rain', intensity=0.7, pan=0.2))
            synth.handle_event(7, Event('impact', 'blunt', 0.8, -0.5))
            chunks.append(synth.process(960))
            synth.handle_layer(
                7, Layer(id='rain', on=False, event=None, variant='default',
                         intensity=0.0, pan=0.0))
            chunks.append(synth.process(480))
            chunks.append(synth.process(1200))
            return chunks

        first = render(True)
        again = render(True)
        lazy = render(False)
        for (l1, r1), (l2, r2), (l3, r3) in zip(first, again, lazy):
            np.testing.assert_array_equal(l1, l2)
            np.testing.assert_array_equal(r1, r2)
            np.testing.assert_array_equal(l1, l3)
            np.testing.assert_array_equal(r1, r3)

    def test_event_synth_has_no_global_prewarm_rate_cache(self):
        self.assertFalse(hasattr(event_synth_mod, '_PREWARM_LOCK'))
        self.assertFalse(hasattr(event_synth_mod, '_PREWARMED_RATES'))
        prepared = prepare(RATE)
        self.assertIs(prepare(RATE), prepared)
        self.assertTrue(event_synth_mod.prewarm(RATE))
        self.assertTrue(event_synth_mod.prewarm(RATE))


class EnginePreparationIntegrationTests(unittest.TestCase):
    def _engine(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'config.json'
        path.write_text('{}', encoding='utf-8')
        return Engine(Config(str(path)), manage_bridge=False)

    class _FakeServer:
        def __init__(self, inbox, scheduler_enabled=False):
            self.inbox = inbox
            self.scheduler_enabled = scheduler_enabled
            self.stopped = False

        def start(self):
            return True

        def status(self):
            return {'port': 40001, 'error': None}

        def stop(self):
            self.stopped = True

    def test_engine_prepares_and_injects_prepared_product(self):
        eng = self._engine()
        with mock.patch('ds5.event_server.EventServer', self._FakeServer):
            self.assertTrue(eng._prewarm_haptics())
            prepared = eng._prepared_synth
            self.assertIsInstance(prepared, PreparedSynth)
            eng._start_event_server()
            try:
                self.assertIsNotNone(eng._haptic_mixer)
                self.assertIs(eng._haptic_mixer.synth.prepared, prepared)
                self.assertEqual(eng.status['event_error'], None)
            finally:
                eng._stop_event_server()

    def test_engine_falls_back_when_preparation_unavailable(self):
        eng = self._engine()
        with mock.patch(
                'ds5.synth_preparation.prepare', return_value=None) as prep, \
                mock.patch('ds5.event_server.EventServer', self._FakeServer):
            self.assertFalse(eng._prewarm_haptics())
            self.assertIsNone(eng._prepared_synth)
            eng._start_event_server()
            try:
                self.assertIsNotNone(eng._haptic_mixer)
                self.assertIsNone(eng._haptic_mixer.synth.prepared)
                self.assertEqual(eng.status['event_error'], None)
            finally:
                eng._stop_event_server()
            prep.assert_called()


if __name__ == '__main__':
    unittest.main()
