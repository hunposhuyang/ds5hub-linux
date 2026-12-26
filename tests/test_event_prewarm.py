"""Tests for explicit synth preparation and Engine.start integration."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import engine as engine_mod  # noqa: E402
from ds5 import event_synth as event_synth_mod  # noqa: E402
from ds5 import synth_preparation  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine  # noqa: E402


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


class EventPrewarmTests(unittest.TestCase):
    def test_import_is_lazy_and_prepare_makes_first_event_fast(self):
        script = r"""
import json
import sys
import time

root = sys.argv[1]
sys.path.insert(0, root)

import ds5.event_synth as event_synth
import ds5.synth_preparation as synth_preparation

initially_loaded = sorted(
    name for name in sys.modules
    if name == 'scipy.signal' or name.startswith('scipy.signal.')
)

try:
    import importlib.util
    scipy_available = importlib.util.find_spec('scipy') is not None
except Exception:
    scipy_available = False

t0 = time.perf_counter()
prepared = synth_preparation.prepare()
prepared_ms = (time.perf_counter() - t0) * 1000.0
t0 = time.perf_counter()
prepared_again = synth_preparation.prepare()
prepared_again_ms = (time.perf_counter() - t0) * 1000.0
prepared_ok = prepared is not None
prepared_again_ok = prepared_again is not None
prepared_same = bool(prepared_ok and prepared_again is prepared)

t0 = time.perf_counter()
prewarm_ok = bool(event_synth.prewarm())
prewarm_ms = (time.perf_counter() - t0) * 1000.0
t0 = time.perf_counter()
prewarm_again_ok = bool(event_synth.prewarm())
prewarm_again_ms = (time.perf_counter() - t0) * 1000.0

signal_loaded = any(
    name == 'scipy.signal' or name.startswith('scipy.signal.')
    for name in sys.modules
)

result = {
    'initially_loaded': initially_loaded,
    'scipy_available': scipy_available,
    'prepared_ok': prepared_ok,
    'prepared_again_ok': prepared_again_ok,
    'prepared_same': prepared_same,
    'prepared_ms': prepared_ms,
    'prepared_again_ms': prepared_again_ms,
    'prewarm_ok': prewarm_ok,
    'prewarm_again_ok': prewarm_again_ok,
    'prewarm_ms': prewarm_ms,
    'prewarm_again_ms': prewarm_again_ms,
    'signal_loaded': signal_loaded,
}

if prepared_ok:
    import numpy as np
    from ds5.event_proto import Event
    from ds5.haptic_mixer import HapticMixer

    result['prepared_type'] = type(prepared).__name__
    result['prepared_rate'] = int(prepared.rate)

    synth = event_synth.HapticSynth(prepared=prepared)
    ev = Event(event='weapon.fire', variant='pistol', intensity=1.0,
               pan=0.0, seq=1)
    t0 = time.perf_counter()
    synth.handle_event(1, ev)
    synth.process(event_synth.HOP)
    first_ms = (time.perf_counter() - t0) * 1000.0

    ev2 = Event(event='ui.tick', variant='move', intensity=1.0,
                pan=0.0, seq=2)
    t0 = time.perf_counter()
    synth.handle_event(1, ev2)
    synth.process(event_synth.HOP)
    second_ms = (time.perf_counter() - t0) * 1000.0

    class Inbox:
        def __init__(self):
            self.items = []

        def drain(self, max_items=64):
            batch = self.items[:max_items]
            del self.items[:max_items]
            return batch

    inbox = Inbox()
    mixer = HapticMixer(inbox=inbox, prepared=prepared)
    zeros = np.zeros(event_synth.HOP, dtype=np.float32)
    inbox.items.append((
        1,
        Event(event='impact', variant='explosion', intensity=1.0,
              pan=0.0, seq=3),
    ))
    t0 = time.perf_counter()
    mixer.process(zeros, zeros)
    mixer_first_ms = (time.perf_counter() - t0) * 1000.0

    inbox.items.append((
        1,
        Event(event='combat.parry', variant='perfect', intensity=1.0,
              pan=0.0, seq=4),
    ))
    t0 = time.perf_counter()
    mixer.process(zeros, zeros)
    mixer_second_ms = (time.perf_counter() - t0) * 1000.0

    result.update({
        'first_ms': first_ms,
        'second_ms': second_ms,
        'mixer_first_ms': mixer_first_ms,
        'mixer_second_ms': mixer_second_ms,
    })

print('DS5_PREWARM_RESULT=' + json.dumps(result))
"""
        proc = _run_child(script)
        self.assertEqual(
            proc.returncode, 0,
            f'child failed:\nstdout={proc.stdout}\nstderr={proc.stderr}')
        result = _result_json(proc, 'DS5_PREWARM_RESULT=')
        self.assertIsNotNone(result, proc.stdout)
        self.assertEqual(
            result['initially_loaded'], [],
            'importing ds5.event_synth must not load scipy.signal')
        if not result['scipy_available']:
            self.assertFalse(result['prepared_ok'])
            self.assertFalse(result['prewarm_ok'])
            self.skipTest('scipy unavailable')
        self.assertTrue(result['prepared_ok'])
        self.assertTrue(result['prepared_again_ok'])
        self.assertTrue(result['prepared_same'])
        self.assertEqual(result['prepared_type'], 'PreparedSynth')
        self.assertEqual(result['prepared_rate'], event_synth_mod.RATE)
        self.assertTrue(result['prewarm_ok'])
        self.assertTrue(result['prewarm_again_ok'])
        self.assertTrue(result['signal_loaded'])
        self.assertLess(result['prepared_again_ms'], 100.0)
        self.assertLess(result['prewarm_again_ms'], 100.0)
        self.assertLess(result['first_ms'], 100.0)
        self.assertLess(result['second_ms'], 50.0)
        self.assertLess(result['mixer_first_ms'], 100.0)
        self.assertLess(result['mixer_second_ms'], 50.0)

    def test_prepare_without_scipy_returns_none_and_no_event_path_works(self):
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

prepared = synth_preparation.prepare()
prewarm_ok = bool(event_synth.prewarm())
loaded = sorted(
    name for name in sys.modules
    if name == 'scipy' or name.startswith('scipy.')
)
synth = event_synth.HapticSynth()
wl, wr = synth.process(event_synth.HOP)
print('DS5_NO_SCIPY_RESULT=' + json.dumps({
    'prepared_none': prepared is None,
    'prewarm_ok': prewarm_ok,
    'loaded': loaded,
    'shape_l': list(wl.shape),
    'shape_r': list(wr.shape),
    'silent': bool((wl == 0).all() and (wr == 0).all()),
}))
"""
        proc = _run_child(script)
        self.assertEqual(
            proc.returncode, 0,
            f'child failed:\nstdout={proc.stdout}\nstderr={proc.stderr}')
        result = _result_json(proc, 'DS5_NO_SCIPY_RESULT=')
        self.assertIsNotNone(result, proc.stdout)
        self.assertTrue(result['prepared_none'])
        self.assertFalse(result['prewarm_ok'])
        self.assertEqual(result['loaded'], [])
        self.assertEqual(result['shape_l'], [event_synth_mod.HOP])
        self.assertEqual(result['shape_r'], [event_synth_mod.HOP])
        self.assertTrue(result['silent'])

    def test_prewarm_and_prepare_reject_invalid_rate(self):
        for bad in (0, -48000, True, None, 'nope'):
            with self.subTest(rate=bad):
                self.assertFalse(event_synth_mod.prewarm(bad))
                self.assertIsNone(synth_preparation.prepare(bad))


class EngineStartPrewarmTests(unittest.TestCase):
    def _config_and_runtime(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'config.json'
        path.write_text('{}', encoding='utf-8')
        return Config(str(path)), tmp.name

    def test_engine_start_prepares_before_event_server_and_run_thread(self):
        cfg, runtime_dir = self._config_and_runtime()
        eng = Engine(cfg, manage_bridge=False)
        order = []
        prepared_marker = object()

        class FakeThread:
            def __init__(self, *args, **kwargs):
                self.ident = None

            def start(self):
                self.ident = 123
                order.append('thread-start')

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        def fake_prepare(rate=None, **kwargs):
            order.append('prepare')
            return prepared_marker

        def fake_start_event_server():
            order.append('event-server')

        with mock.patch.dict(
                os.environ, {'XDG_RUNTIME_DIR': runtime_dir}, clear=False), \
                mock.patch.object(eng, '_capture_default_sink_baseline'), \
                mock.patch.object(
                    eng, '_start_event_server',
                    side_effect=fake_start_event_server), \
                mock.patch(
                    'ds5.synth_preparation.prepare',
                    side_effect=fake_prepare), \
                mock.patch.object(engine_mod.threading, 'Thread', FakeThread):
            try:
                self.assertTrue(eng.start())
                self.assertIs(eng._prepared_synth, prepared_marker)
            finally:
                eng.stop()
        self.assertEqual(
            order, ['prepare', 'event-server', 'thread-start'])

    def test_engine_start_survives_prepare_none_or_exception(self):
        for outcome in ('none', 'raise'):
            with self.subTest(outcome=outcome):
                cfg, runtime_dir = self._config_and_runtime()
                eng = Engine(cfg, manage_bridge=False)

                class FakeThread:
                    def __init__(self, *args, **kwargs):
                        self.ident = None

                    def start(self):
                        self.ident = 123

                    def is_alive(self):
                        return False

                    def join(self, timeout=None):
                        return None

                if outcome == 'none':
                    prepare_mock = mock.Mock(return_value=None)
                else:
                    prepare_mock = mock.Mock(
                        side_effect=RuntimeError('prepare boom'))
                with mock.patch.dict(
                        os.environ,
                        {'XDG_RUNTIME_DIR': runtime_dir}, clear=False), \
                        mock.patch.object(
                            eng, '_capture_default_sink_baseline'), \
                        mock.patch.object(eng, '_start_event_server'), \
                        mock.patch(
                            'ds5.synth_preparation.prepare', prepare_mock), \
                        mock.patch.object(
                            engine_mod.threading, 'Thread', FakeThread):
                    try:
                        self.assertTrue(eng.start())
                        self.assertIsNone(eng.status.get('error'))
                        self.assertIsNone(eng._prepared_synth)
                    finally:
                        eng.stop()
                self.assertTrue(prepare_mock.called)


if __name__ == '__main__':
    unittest.main()
