"""Tests for the per-generation WaveformRuntime deep module."""
from __future__ import annotations

from array import array
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.config import Config  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402
from ds5.haptic_assets import AssetError, decode_wav_data  # noqa: E402
from ds5.haptic_bus import HapticBus  # noqa: E402
from ds5.render_session import GenerationSnapshot, RenderSession  # noqa: E402
from ds5.waveform_player import WaveformPlayer, WaveformRequest  # noqa: E402
from ds5.waveform_runtime import (  # noqa: E402
    WaveformRuntime,
    disabled_status,
    normalize_waveform_config,
    release_resources,
    waveform_library_key,
)

STATUS_FIELDS = (
    'enabled', 'bus_enabled', 'player_attached', 'assets_dir',
    'assets_ok', 'asset_count', 'library_error', 'player',
)


def make_wav_bytes(values, *, channels=2, rate=48000, bits=16):
    arr = array('h', values)
    if sys.byteorder != 'little':
        arr.byteswap()
    data = arr.tobytes()
    block_align = channels * (bits // 8)
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + len(data), b'WAVE',
        b'fmt ', 16, 1, channels, rate, rate * block_align, block_align,
        bits, b'data', len(data))
    return header + data


def ramp_samples(frames=9600, *, channels=2):
    values = []
    for i in range(int(frames)):
        left = ((i * 37) % 20000) - 10000
        right = -left
        values.extend((left, right)[:channels])
    return values


class _FakeBus:
    def __init__(self):
        self.sources = []
        self.pause_calls = 0
        self.resume_calls = 0
        self.render_calls = []
        self.reset_calls = []
        self.paused = False
        self.render_error = None
        self.fail_reset = False

    def add_source(self, source):
        if source in self.sources:
            return len(self.sources)
        self.sources.append(source)
        return len(self.sources)

    def remove_source(self, source):
        if source in self.sources:
            self.sources.remove(source)
            return True
        return False

    def has_source(self, source):
        return source in self.sources

    def pause(self):
        self.pause_calls += 1
        self.paused = True

    def resume(self):
        self.resume_calls += 1
        self.paused = False

    def render(self, left, right, start_sample, *, render_waveform=True):
        self.render_calls.append(
            (int(start_sample), bool(render_waveform), len(left)))
        if self.render_error is not None:
            raise self.render_error
        return left, right

    def reset(self, clear_sources=True):
        self.reset_calls.append(clear_sources)
        if self.fail_reset:
            raise RuntimeError('reset failed')
        if clear_sources:
            for source in list(self.sources):
                reset = getattr(source, 'reset', None)
                if callable(reset):
                    reset()

    def snapshot(self):
        return {'sources': len(self.sources), 'paused': self.paused}


_THREAD_NAME_LOCK = threading.Lock()
_THREAD_NAME_SEQ = [0]


def _next_test_thread_name():
    with _THREAD_NAME_LOCK:
        _THREAD_NAME_SEQ[0] += 1
        return f'waveform-test-worker-{_THREAD_NAME_SEQ[0]}'


class _ThreadRecordBus(_FakeBus):
    """Fake bus recording (method, calling-thread-name) event order."""

    def __init__(self):
        super().__init__()
        self.events = []
        self._event_lock = threading.Lock()

    def _record(self, name):
        with self._event_lock:
            self.events.append((name, threading.current_thread().name))

    def pause(self):
        self._record('pause')
        super().pause()

    def resume(self):
        self._record('resume')
        super().resume()

    def render(self, left, right, start_sample, *, render_waveform=True):
        self._record('render')
        return super().render(
            left, right, start_sample,
            render_waveform=render_waveform)


def _run_in_thread(fn):
    """Run *fn* in a fresh uniquely named thread; return ``(name, result)``."""
    box = {}
    name = _next_test_thread_name()

    def target():
        box['ident'] = threading.current_thread().name
        try:
            box['result'] = fn()
        except BaseException as exc:  # pragma: no cover - surfaced below
            box['error'] = exc

    thread = threading.Thread(target=target, name=name, daemon=True)
    thread.start()
    thread.join(2.0)
    if thread.is_alive():
        raise AssertionError('worker thread did not finish')
    if 'error' in box:
        raise box['error']
    return box['ident'], box.get('result')


class _FakePlayer:
    def __init__(self, max_voices=8, rate=48000):
        self.max_voices = max_voices
        self.rate = rate
        self.resets = 0
        self.enqueued = []
        self.stops = []
        self.stop_all_calls = 0
        self.fail_enqueue = None
        self.status_value = {'voices': 0}

    def render_at(self, start_sample, n):
        return None

    def enqueue_start(self, asset, request):
        if self.fail_enqueue is not None:
            raise self.fail_enqueue
        self.enqueued.append((asset, request))
        return len(self.enqueued)

    def enqueue_stop(self, play_id):
        self.stops.append(play_id)

    def enqueue_stop_all(self):
        self.stop_all_calls += 1

    def status(self):
        return dict(self.status_value)

    def reset(self):
        self.resets += 1
        self.enqueued.clear()
        self.stops.clear()
        self.stop_all_calls = 0


class _FakeLibrary:
    instances = []

    def __init__(self, assets_dir, **kwargs):
        self.assets_dir = assets_dir
        self.kwargs = kwargs
        self.closed = 0
        self.refreshes = 0
        self.list_error = None
        self.refresh_error = None
        self.assets = [{
            'id': 'tone',
            'variants': [{'name': 'default', 'file': 'tone.wav'}],
        }]
        self.resolve_error = None
        self.resolved = []
        type(self).instances.append(self)

    def close(self):
        self.closed += 1

    def refresh(self):
        self.refreshes += 1
        if self.refresh_error is not None:
            raise self.refresh_error

    def list_assets(self):
        if self.list_error is not None:
            raise self.list_error
        return list(self.assets)

    def resolve(self, asset_id, variant='default', seed=None):
        if self.resolve_error is not None:
            raise self.resolve_error
        self.resolved.append((asset_id, variant, seed))
        return types.SimpleNamespace(
            asset_id=asset_id, variant=variant, frames=960, rate=48000)


class _LibFactory:
    def __init__(self):
        self.calls = []
        self.error = None

    def __call__(self, assets_dir, **kwargs):
        self.calls.append((assets_dir, dict(kwargs)))
        if self.error is not None:
            raise self.error
        return _FakeLibrary(assets_dir, **kwargs)


class _PlayerFactory:
    def __init__(self):
        self.calls = []
        self.players = []

    def __call__(self, *, max_voices, rate):
        self.calls.append((max_voices, rate))
        player = _FakePlayer(max_voices=max_voices, rate=rate)
        self.players.append(player)
        return player


class _BusFactory:
    def __init__(self):
        self.calls = 0
        self.buses = []

    def __call__(self):
        self.calls += 1
        bus = _FakeBus()
        self.buses.append(bus)
        return bus


def _runtime_config(*, bus=True, waveform=True, assets_dir='/assets', **kw):
    cfg = {
        'waveform_enabled': waveform,
        'bus_enabled': bus,
        'assets_dir': assets_dir,
        'max_voices': 8,
        'seed': 0,
        'max_file_bytes': 16777216,
        'max_duration_s': 30.0,
        'cache_bytes': 33554432,
        'max_files': 256,
    }
    cfg.update(kw)
    return cfg


class _ConfigSource:
    """Mutable config object supporting get/sanitize like Config."""

    def __init__(self, data):
        self.data = dict(data)

    def get(self, key, default=None):
        return self.data.get(key, default)

    def sanitize(self, key, value):
        return value


def _block(value=0.4, frames=HOP):
    return np.full((frames, 2), value, dtype=np.float32)


class DefaultOffTests(unittest.TestCase):
    def test_create_disabled_returns_none_without_factories(self):
        boom = mock.Mock(side_effect=AssertionError('must not construct'))
        runtime = WaveformRuntime.create(
            4, {'waveform_bus_enabled': False},
            bus_factory=boom, player_factory=boom,
            library_factory=boom)
        self.assertIsNone(runtime)
        self.assertFalse(boom.called)

    def test_constructor_disabled_is_inert_and_status_schema_is_zeroed(self):
        boom = mock.Mock(side_effect=AssertionError('must not construct'))
        runtime = WaveformRuntime(
            3, {'waveform_bus_enabled': False,
                'haptic_waveform_enabled': True},
            bus_factory=boom, player_factory=boom, library_factory=boom)
        self.assertIsNone(runtime.bus)
        self.assertIsNone(runtime.player)
        self.assertIsNone(runtime.library)
        self.assertFalse(runtime.attached)
        self.assertFalse(runtime.paused)
        self.assertFalse(boom.called)
        status = runtime.status()
        self.assertEqual(tuple(status.keys()), STATUS_FIELDS)
        self.assertFalse(status['enabled'])
        self.assertFalse(status['bus_enabled'])
        self.assertFalse(status['player_attached'])
        self.assertTrue(all(v == 0 for v in status['player'].values()))
        # Render path stays a zero-copy no-op for both channels.
        bed_l = np.zeros(48, dtype=np.float32)
        bed_r = np.zeros(48, dtype=np.float32)
        out_l, out_r = runtime.render(bed_l, bed_r, 12)
        self.assertIs(out_l, bed_l)
        self.assertIs(out_r, bed_r)
        runtime.pause()
        self.assertFalse(runtime.paused)
        self.assertFalse(runtime.resume())
        # Control API reports stable asset_disabled schema without I/O.
        self.assertEqual(runtime.play('tone')['error'], 'asset_disabled')
        self.assertEqual(runtime.stop(1)['error'], 'asset_disabled')
        self.assertEqual(runtime.stop_all()['error'], 'asset_disabled')
        self.assertEqual(runtime.list_assets(), {
            'ok': False, 'assets': [], 'error': 'asset_disabled'})
        self.assertEqual(runtime.reload_assets(), {
            'ok': False, 'error': 'asset_disabled', 'asset_count': 0})
        self.assertTrue(runtime.release())
        self.assertFalse(runtime.release())


class ConfigAndInjectionTests(unittest.TestCase):
    def test_normalize_config_handles_normalized_raw_and_config_like(self):
        normalized = normalize_waveform_config(_runtime_config(
            max_voices=99, seed=-5, max_file_bytes=999999999,
            max_duration_s=999.0, cache_bytes=1, max_files=99999))
        self.assertEqual(normalized['max_voices'], 8)
        self.assertEqual(normalized['seed'], 0)
        self.assertEqual(normalized['max_file_bytes'], 134217728)
        self.assertEqual(normalized['max_duration_s'], 120.0)
        self.assertEqual(normalized['cache_bytes'], 1048576)
        self.assertEqual(normalized['max_files'], 4096)

        raw = normalize_waveform_config({
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': False,
            'haptic_assets_dir': '/raw',
            'haptic_waveform_max_voices': 4,
            'haptic_waveform_seed': 7,
            'haptic_asset_max_file_bytes': 65536,
            'haptic_asset_max_duration_s': 0.05,
            'haptic_asset_cache_bytes': 1048576,
            'haptic_asset_max_files': 1,
        })
        self.assertTrue(raw['bus_enabled'])
        self.assertFalse(raw['waveform_enabled'])
        self.assertEqual(raw['assets_dir'], '/raw')
        self.assertEqual(raw['max_voices'], 4)
        self.assertEqual(raw['seed'], 7)
        self.assertEqual(raw['max_file_bytes'], 65536)
        self.assertEqual(raw['max_duration_s'], 0.05)
        self.assertEqual(raw['cache_bytes'], 1048576)
        self.assertEqual(raw['max_files'], 1)

        cfg_like = normalize_waveform_config(_ConfigSource({
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': '/cfg',
        }))
        self.assertTrue(cfg_like['bus_enabled'])
        self.assertTrue(cfg_like['waveform_enabled'])
        self.assertEqual(cfg_like['assets_dir'], '/cfg')
        self.assertEqual(cfg_like['max_voices'], 8)

        # Defaults for an empty/None source keep both switches off.
        default = normalize_waveform_config(None)
        self.assertFalse(default['bus_enabled'])
        self.assertFalse(default['waveform_enabled'])
        self.assertEqual(disabled_status(default)['assets_dir'], '')

    def test_create_injects_factories_ports_and_clamps_player(self):
        bus_factory = _BusFactory()
        player_factory = _PlayerFactory()
        lib_factory = _LibFactory()
        now = [123.0]
        status = {}
        runtime = WaveformRuntime.create(
            11, _runtime_config(max_voices=99), clock=now,
            status_sink=status, bus_factory=bus_factory,
            player_factory=player_factory,
            library_factory=lib_factory)
        self.assertIsNotNone(runtime)
        self.assertEqual(runtime.token, 11)
        self.assertIs(runtime.clock, now)
        self.assertIs(runtime.status_sink, status)
        self.assertEqual(bus_factory.calls, 1)
        self.assertEqual(player_factory.calls, [(8, 48000)])
        self.assertFalse(lib_factory.calls)
        bus = runtime.bus
        player = runtime.player
        self.assertIs(bus.sources[0], player)
        self.assertTrue(runtime.attached)
        self.assertEqual(runtime.config['max_voices'], 8)

        # Library is constructed lazily on first status/list call only.
        status_fn = runtime.status()
        self.assertTrue(status_fn['assets_ok'])
        self.assertEqual(len(lib_factory.calls), 1)
        assets_dir, kwargs = lib_factory.calls[0]
        self.assertEqual(assets_dir, '/assets')
        self.assertEqual(kwargs, {
            'max_file_bytes': 16777216,
            'max_duration_s': 30.0,
            'cache_bytes': 33554432,
            'max_files': 256,
            'default_seed': 0,
        })
        runtime.status()
        self.assertEqual(len(lib_factory.calls), 1)

    def test_attach_failure_resets_player_and_keeps_bus(self):
        built = []
        player_factory = _PlayerFactory()

        def failing_bus_factory():
            bus = _FakeBus()
            bus.add_source = mock.Mock(
                side_effect=RuntimeError('attach failed'))
            built.append(bus)
            return bus

        runtime = WaveformRuntime.create(
            1, _runtime_config(), bus_factory=failing_bus_factory,
            player_factory=player_factory, library_factory=_LibFactory())
        self.assertIsNotNone(runtime.bus)
        self.assertIs(runtime.bus, built[0])
        self.assertIsNone(runtime.player)
        self.assertFalse(runtime.attached)
        self.assertEqual(player_factory.players[0].resets, 1)


class AttachReconcileTests(unittest.TestCase):
    def test_attach_detach_repair_and_force_rebuild(self):
        bus_factory = _BusFactory()
        player_factory = _PlayerFactory()
        lib_factory = _LibFactory()
        runtime = WaveformRuntime.create(
            2, _runtime_config(), bus_factory=bus_factory,
            player_factory=player_factory, library_factory=lib_factory)
        bus = runtime.bus
        player = runtime.player
        self.assertEqual(bus.sources, [player])
        self.assertTrue(runtime.attached)

        # waveform disabled: remove source and reset player immediately.
        runtime.reconcile(_runtime_config(waveform=False))
        self.assertIs(runtime.bus, bus)
        self.assertIsNone(runtime.player)
        self.assertFalse(runtime.attached)
        self.assertEqual(bus.sources, [])
        self.assertEqual(player.resets, 1)

        # re-enable: create and attach a fresh player to the same bus.
        runtime.reconcile(_runtime_config(waveform=True))
        player2 = runtime.player
        self.assertIsNotNone(player2)
        self.assertIsNot(player2, player)
        self.assertEqual(bus.sources, [player2])
        self.assertTrue(runtime.attached)
        self.assertEqual(len(player_factory.players), 2)

        # External detach is detected through HapticBus.has_source and repaired.
        bus.remove_source(player2)
        self.assertFalse(runtime.attached)
        runtime.reconcile(_runtime_config(waveform=True))
        self.assertTrue(runtime.attached)
        self.assertEqual(bus.sources, [player2])
        self.assertEqual(player2.resets, 0)
        bus.remove_source(player2)
        self.assertTrue(runtime.repair_attachment())
        self.assertEqual(bus.sources, [player2])

        # force rebuild replaces resources and returns old tuple for disposal;
        # pause state is reset as part of the rebuild.
        runtime.pause()
        self.assertTrue(runtime.paused)
        old_bus = runtime.bus
        old_player = runtime.player
        old = runtime.reconcile(_runtime_config(), force=True)
        self.assertEqual(old, (old_bus, old_player, None))
        self.assertIsNot(runtime.bus, old_bus)
        self.assertIsNot(runtime.player, old_player)
        self.assertEqual(runtime.bus.sources, [runtime.player])
        self.assertTrue(runtime.attached)
        self.assertFalse(runtime.paused)
        release_resources(*old)
        self.assertEqual(old_bus.reset_calls, [True])
        self.assertEqual(old_player.resets, 1)

        # disabling the bus drops and returns all remaining resources.
        library = runtime.library
        self.assertIsNone(library)
        runtime.status()  # lazily construct a library for disposal check
        library = runtime.library
        self.assertIsNotNone(library)
        bus_before = runtime.bus
        player_before = runtime.player
        old = runtime.reconcile(_runtime_config(bus=False), force=False)
        self.assertEqual(old, (bus_before, player_before, library))
        self.assertIsNone(runtime.bus)
        self.assertIsNone(runtime.player)
        self.assertIsNone(runtime.library)
        self.assertIsNone(runtime.library_key)
        self.assertFalse(runtime.attached)
        release_resources(*old)
        self.assertEqual(library.closed, 1)
        self.assertEqual(bus_before.reset_calls, [True])
        self.assertEqual(player_before.resets, 1)

    def test_force_rebuild_factory_error_preserves_old_resources(self):
        bus_factory = _BusFactory()
        player_factory = _PlayerFactory()
        runtime = WaveformRuntime.create(
            3, _runtime_config(), bus_factory=bus_factory,
            player_factory=player_factory, library_factory=_LibFactory())
        bus = runtime.bus
        player = runtime.player
        failing = mock.Mock(side_effect=RuntimeError('bus factory boom'))
        runtime._bus_factory = failing
        with self.assertRaises(RuntimeError):
            runtime.reconcile(_runtime_config(), force=True)
        self.assertIs(runtime.bus, bus)
        self.assertIs(runtime.player, player)
        self.assertTrue(runtime.attached)
        self.assertEqual(player.resets, 0)

    def test_real_haptic_bus_has_source_read_only_probe(self):
        bus = HapticBus()
        source = types.SimpleNamespace(render_at=lambda s, n: None)
        self.assertFalse(bus.has_source(source))
        handle = bus.add_source(source)
        self.assertTrue(bus.has_source(source))
        self.assertTrue(bus.has_source(handle))
        self.assertEqual(bus.snapshot()['sources'], 1)
        self.assertTrue(bus.remove_source(source))
        self.assertFalse(bus.has_source(source))
        self.assertFalse(bus.has_source(handle))


class PauseRenderTests(unittest.TestCase):
    def test_pause_resume_render_waveform_false_and_exception_propagation(self):
        bus_factory = _BusFactory()
        runtime = WaveformRuntime.create(
            5, _runtime_config(waveform=False),
            bus_factory=bus_factory, library_factory=_LibFactory())
        bus = runtime.bus
        bed_l = np.ones(48, dtype=np.float32)
        bed_r = -np.ones(48, dtype=np.float32)

        out = runtime.render(bed_l, bed_r, 10)
        self.assertIs(out[0], bed_l)
        self.assertIs(out[1], bed_r)
        self.assertEqual(bus.render_calls, [(10, True, 48)])
        # Unpaused resume is a no-op (must not reset crossfade each block).
        self.assertFalse(runtime.resume())
        self.assertEqual(bus.resume_calls, 0)

        runtime.pause()
        self.assertTrue(runtime.paused)
        # Pause only records the target; the audio thread applies it.
        self.assertEqual(bus.pause_calls, 0)
        out = runtime.render(bed_l, bed_r, 58)
        self.assertIs(out[0], bed_l)
        self.assertIs(out[1], bed_r)
        self.assertEqual(bus.pause_calls, 1)
        self.assertEqual(len(bus.render_calls), 1)
        # Repeated pause while already paused is idempotent (no bus call).
        runtime.pause()
        self.assertEqual(bus.pause_calls, 1)
        out = runtime.render(bed_l, bed_r, 106)
        self.assertIs(out[0], bed_l)
        self.assertEqual(bus.pause_calls, 1)
        self.assertTrue(runtime.resume())
        self.assertFalse(runtime.paused)
        self.assertEqual(bus.resume_calls, 0)
        self.assertFalse(runtime.resume())
        self.assertEqual(bus.resume_calls, 0)

        # The next audio block applies resume, then renders the same block.
        runtime.render(bed_l, bed_r, 154, render_waveform=False)
        self.assertEqual(bus.resume_calls, 1)
        self.assertEqual(bus.render_calls[-1], (154, False, 48))

        bus.render_error = RuntimeError('bus exploded')
        with self.assertRaises(RuntimeError):
            runtime.render(bed_l, bed_r, 202)

    def test_waveform_player_cursor_freezes_across_pause_and_render_false(self):
        samples = ramp_samples(frames=9600)
        raw = make_wav_bytes(samples)
        asset = decode_wav_data(raw, asset_id='tone', variant='default')
        request = WaveformRequest(
            asset_id='tone', fade_in_ms=0.0, fade_out_ms=5.0)

        def player_factory(*, max_voices, rate):
            return WaveformPlayer(max_voices=max_voices, rate=rate)

        runtime = WaveformRuntime(
            6, _runtime_config(),
            bus_factory=HapticBus, player_factory=player_factory,
            library_factory=_LibFactory())
        runtime.player.enqueue_start(asset, request)

        ref_player = WaveformPlayer(max_voices=8, rate=48000)
        ref_bus = HapticBus()
        ref_bus.add_source(ref_player)
        ref_player.enqueue_start(asset, request)
        zeros = np.zeros(HOP, dtype=np.float32)
        ref_pos = 0

        def ref_render(*, render_waveform=True):
            nonlocal ref_pos
            pair = ref_bus.render(
                zeros, zeros, ref_pos, render_waveform=render_waveform)
            ref_pos += HOP
            return pair

        def compare(name, got):
            expected_l, expected_r = ref_render_for[name]
            expected = np.stack((expected_l, expected_r), axis=1)
            actual = (np.stack(got, axis=1)
                      if isinstance(got, tuple) else np.asarray(got))
            np.testing.assert_allclose(
                actual, expected, rtol=0, atol=1e-6, err_msg=name)

        got_active = runtime.render(zeros, zeros, 0)
        ref_render_for = {'active': ref_render()}
        compare('active', got_active)

        # Paused runtime skips the bus/source entirely and returns the bed.
        runtime.pause()
        self.assertTrue(runtime.paused)
        paused = runtime.render(zeros, zeros, HOP)
        self.assertIs(paused[0], zeros)
        self.assertIs(paused[1], zeros)
        ref_bus.pause()
        # Resume and compare: cursor must continue exactly where it froze.
        runtime.resume()
        ref_bus.resume()
        got_resume = runtime.render(zeros, zeros, 2 * HOP)
        ref_render_for = {'resume': ref_render()}
        compare('resume', got_resume)

        # render_waveform=False freezes the cursor without pausing the runtime.
        mute = runtime.render(zeros, zeros, 3 * HOP, render_waveform=False)
        self.assertIs(mute[0], zeros)
        self.assertIs(mute[1], zeros)
        ref_render_for = {'mute': ref_render(render_waveform=False)}
        compare('mute', mute)
        got_after = runtime.render(zeros, zeros, 4 * HOP)
        ref_render_for = {'after': ref_render()}
        compare('after', got_after)
        self.assertEqual(runtime.player.status()['errors'], 0)
        ref_bus.reset(clear_sources=True)


class LockSeparationTests(unittest.TestCase):
    def test_render_not_blocked_by_slow_library_factory_status(self):
        entered = threading.Event()
        release = threading.Event()
        bus = _ThreadRecordBus()
        built = []

        def factory(assets_dir, **kwargs):
            entered.set()
            if not release.wait(2.0):
                raise AssertionError('library factory gate timed out')
            library = _FakeLibrary(assets_dir, **kwargs)
            built.append(library)
            return library

        runtime = WaveformRuntime.create(
            21, _runtime_config(), bus_factory=lambda: bus,
            player_factory=_PlayerFactory(), library_factory=factory)
        self.assertIsNotNone(runtime)
        status_box = {}

        def control():
            try:
                status_box['status'] = runtime.status()
            except BaseException as exc:  # pragma: no cover
                status_box['error'] = exc

        control_thread = threading.Thread(target=control, daemon=True)
        control_thread.start()
        self.assertTrue(entered.wait(1.0))
        done = threading.Event()
        render_box = {}

        def audio():
            try:
                bed_l = np.full(48, 0.25, dtype=np.float32)
                bed_r = np.full(48, -0.25, dtype=np.float32)
                for index in range(64):
                    render_box[index] = runtime.render(
                        bed_l, bed_r, index * 48)
            except BaseException as exc:  # pragma: no cover
                render_box['error'] = exc
            finally:
                done.set()

        audio_thread = threading.Thread(target=audio, daemon=True)
        audio_thread.start()
        fast = done.wait(0.5)
        release.set()
        audio_thread.join(2.0)
        control_thread.join(2.0)
        self.assertTrue(fast, 'audio render blocked by library construction')
        self.assertFalse(audio_thread.is_alive())
        self.assertFalse(control_thread.is_alive())
        self.assertNotIn('error', render_box)
        self.assertNotIn('error', status_box)
        self.assertEqual(len(bus.render_calls), 64)
        self.assertEqual(
            [call[0] for call in bus.render_calls],
            [index * 48 for index in range(64)])
        status = status_box['status']
        self.assertEqual(tuple(status.keys()), STATUS_FIELDS)
        self.assertTrue(status['assets_ok'])
        self.assertEqual(status['asset_count'], 1)
        self.assertIsNone(status['library_error'])
        self.assertEqual(len(built), 1)

    def test_slow_status_list_reload_play_do_not_block_render(self):
        bus = _ThreadRecordBus()
        lib_factory = _LibFactory()
        runtime = WaveformRuntime.create(
            22, _runtime_config(), bus_factory=lambda: bus,
            player_factory=_PlayerFactory(), library_factory=lib_factory)
        self.assertTrue(runtime.status()['assets_ok'])
        library = runtime.library
        self.assertIsNotNone(library)
        cases = (
            ('status', lambda: runtime.status(), 'list_assets',
             lambda result: bool(
                 result['assets_ok'] and result['asset_count'] == 1
                 and result['library_error'] is None)),
            ('list_assets', lambda: runtime.list_assets(), 'list_assets',
             lambda result: bool(
                 result['ok'] and len(result['assets']) == 1
                 and result['error'] is None)),
            ('reload_refresh', lambda: runtime.reload_assets(), 'refresh',
             lambda result: result == {
                 'ok': True, 'error': None, 'asset_count': 1}),
            ('reload_list', lambda: runtime.reload_assets(), 'list_assets',
             lambda result: result == {
                 'ok': True, 'error': None, 'asset_count': 1}),
            ('play_resolve', lambda: runtime.play('tone'), 'resolve',
             lambda result: bool(
                 result['ok'] and result['error'] is None
                 and isinstance(result['play_id'], int))),
        )
        start_sample = 0
        for name, control_call, gated_name, check in cases:
            with self.subTest(operation=name):
                entered = threading.Event()
                release = threading.Event()
                original = getattr(library, gated_name)

                def gated(*args, _original=original, **kwargs):
                    entered.set()
                    if not release.wait(2.0):
                        raise AssertionError('library gate timed out')
                    return _original(*args, **kwargs)

                setattr(library, gated_name, gated)
                control_box = {}

                def control(_call=control_call):
                    try:
                        control_box['result'] = _call()
                    except BaseException as exc:  # pragma: no cover
                        control_box['error'] = exc

                control_thread = threading.Thread(
                    target=control, daemon=True)
                control_thread.start()
                self.assertTrue(entered.wait(1.0))
                done = threading.Event()
                render_box = {}

                def audio(_start=start_sample):
                    try:
                        bed_l = np.full(48, 0.1, dtype=np.float32)
                        bed_r = np.full(48, -0.1, dtype=np.float32)
                        render_box['out'] = runtime.render(
                            bed_l, bed_r, _start)
                    except BaseException as exc:  # pragma: no cover
                        render_box['error'] = exc
                    finally:
                        done.set()

                audio_thread = threading.Thread(target=audio, daemon=True)
                audio_thread.start()
                fast = done.wait(0.5)
                release.set()
                audio_thread.join(2.0)
                control_thread.join(2.0)
                try:
                    self.assertTrue(
                        fast, f'audio render blocked during {name}')
                    self.assertFalse(audio_thread.is_alive())
                    self.assertFalse(control_thread.is_alive())
                    self.assertNotIn('error', render_box)
                    self.assertNotIn('error', control_box)
                    self.assertTrue(check(control_box['result']))
                    self.assertEqual(
                        bus.render_calls[-1],
                        (start_sample, True, 48))
                finally:
                    setattr(library, gated_name, original)
                start_sample += 48

    def test_concurrent_status_reload_play_list_and_render_stay_consistent(
            self):
        bus = _ThreadRecordBus()
        lib_factory = _LibFactory()
        runtime = WaveformRuntime.create(
            23, _runtime_config(), bus_factory=lambda: bus,
            player_factory=_PlayerFactory(), library_factory=lib_factory)
        self.assertTrue(runtime.status()['assets_ok'])
        library = runtime.library
        errors = []

        def record_error(kind, exc):
            errors.append((kind, exc))

        def audio_worker():
            try:
                for index in range(300):
                    bed_l = np.full(48, 0.1, dtype=np.float32)
                    bed_r = np.full(48, -0.1, dtype=np.float32)
                    before = len(bus.render_calls)
                    out = runtime.render(bed_l, bed_r, index * 48)
                    if len(out[0]) != 48 or len(out[1]) != 48:  # pragma: no cover
                        raise AssertionError('render shape changed')
                    if len(bus.render_calls) not in (before, before + 1):
                        raise AssertionError('render call lost')
            except BaseException as exc:  # pragma: no cover
                record_error('audio', exc)

        def status_worker():
            try:
                for _ in range(80):
                    status = runtime.status()
                    if tuple(status.keys()) != STATUS_FIELDS:  # pragma: no cover
                        raise AssertionError('status schema changed')
                    if status['assets_ok'] != (
                            status['library_error'] is None):
                        raise AssertionError('status asset/error mismatch')
                    if status['assets_ok'] and status['asset_count'] != 1:
                        raise AssertionError('status asset count mismatch')
            except BaseException as exc:  # pragma: no cover
                record_error('status', exc)

        def reload_worker():
            try:
                for index in range(80):
                    library.refresh_error = (
                        AssetError('asset_manifest_invalid', 'bad')
                        if index % 2 else None)
                    result = runtime.reload_assets()
                    if result['ok']:
                        if (result['error'] is not None
                                or result['asset_count'] != 1):
                            raise AssertionError('reload ok mismatch')
                    elif (result['error'] != 'asset_manifest_invalid'
                          or result['asset_count'] != 0):
                        raise AssertionError('reload error mismatch')
            except BaseException as exc:  # pragma: no cover
                record_error('reload', exc)

        def api_worker():
            try:
                for _ in range(80):
                    listed = runtime.list_assets()
                    if listed['ok'] and listed['error'] is not None:
                        raise AssertionError('list ok has error')
                    if not listed['ok'] and listed['error'] not in (
                            'asset_io_error', 'asset_manifest_invalid'):
                        raise AssertionError('list error code mismatch')
                    played = runtime.play('tone')
                    if played['ok']:
                        if (played['error'] is not None
                                or not isinstance(played['play_id'], int)):
                            raise AssertionError('play ok schema mismatch')
                    elif played['error'] not in (
                            'asset_manifest_invalid', 'asset_io_error',
                            'asset_dir_missing'):
                        raise AssertionError('play error code mismatch')
            except BaseException as exc:  # pragma: no cover
                record_error('api', exc)

        threads = [
            threading.Thread(target=audio_worker, daemon=True),
            threading.Thread(target=status_worker, daemon=True),
            threading.Thread(target=reload_worker, daemon=True),
            threading.Thread(target=api_worker, daemon=True),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        library.refresh_error = None
        final = runtime.reload_assets()
        self.assertEqual(final, {
            'ok': True, 'error': None, 'asset_count': 1})
        self.assertIsNone(runtime.library_error)
        self.assertIsNone(runtime.library_message)
        final_status = runtime.status()
        self.assertTrue(final_status['assets_ok'])
        self.assertIsNone(final_status['library_error'])


class DeferredPauseTests(unittest.TestCase):
    def _make_runtime(self, *, waveform=False, bus=None):
        bus = bus if bus is not None else _ThreadRecordBus()
        runtime = WaveformRuntime.create(
            31, _runtime_config(waveform=waveform),
            bus_factory=lambda: bus, player_factory=_PlayerFactory(),
            library_factory=_LibFactory())
        self.assertIsNotNone(runtime)
        return runtime, bus

    def test_pause_resume_applied_on_audio_thread_only_and_idempotent(self):
        runtime, bus = self._make_runtime()
        bed_l = np.ones(48, dtype=np.float32)
        bed_r = -np.ones(48, dtype=np.float32)

        control_id, _ = _run_in_thread(runtime.pause)
        self.assertTrue(runtime.paused)
        self.assertEqual(bus.pause_calls, 0)
        self.assertEqual(bus.events, [])

        audio_id, out = _run_in_thread(
            lambda: runtime.render(bed_l, bed_r, 0))
        self.assertIs(out[0], bed_l)
        self.assertIs(out[1], bed_r)
        self.assertEqual(bus.pause_calls, 1)
        self.assertEqual(bus.render_calls, [])
        self.assertEqual(bus.events, [('pause', audio_id)])
        self.assertNotEqual(audio_id, control_id)

        # Already-paused renders and repeated pause requests are no-ops.
        _run_in_thread(lambda: runtime.render(bed_l, bed_r, 48))
        _run_in_thread(runtime.pause)
        self.assertEqual(bus.pause_calls, 1)
        self.assertEqual(bus.events, [('pause', audio_id)])

        control_id2, resumed = _run_in_thread(runtime.resume)
        self.assertTrue(resumed)
        self.assertFalse(runtime.paused)
        self.assertEqual(bus.resume_calls, 0)
        self.assertEqual(bus.events, [('pause', audio_id)])
        self.assertFalse(runtime.resume())
        self.assertEqual(bus.resume_calls, 0)

        audio_id2, _ = _run_in_thread(
            lambda: runtime.render(bed_l, bed_r, 96))
        self.assertEqual(bus.resume_calls, 1)
        self.assertEqual(bus.render_calls, [(96, True, 48)])
        self.assertEqual(
            [name for name, _ident in bus.events],
            ['pause', 'resume', 'render'])
        self.assertEqual(bus.events[-2], ('resume', audio_id2))
        self.assertEqual(bus.events[-1], ('render', audio_id2))
        self.assertNotEqual(audio_id2, control_id2)

        # Subsequent active blocks must not reset the crossfade every block.
        _run_in_thread(lambda: runtime.render(bed_l, bed_r, 144))
        self.assertEqual(bus.resume_calls, 1)
        self.assertEqual(len(bus.render_calls), 2)

    def test_pause_resume_pause_and_transient_pairs_keep_semantics(self):
        runtime, bus = self._make_runtime()
        bed_l = np.ones(48, dtype=np.float32)
        bed_r = -np.ones(48, dtype=np.float32)

        # Transient pause->resume between audio blocks still clears stale
        # mix state on the audio thread, matching historical pause+resume.
        runtime.pause()
        runtime.pause()
        self.assertTrue(runtime.paused)
        self.assertEqual(bus.pause_calls, 0)
        self.assertTrue(runtime.resume())
        self.assertFalse(runtime.paused)
        self.assertEqual(bus.resume_calls, 0)
        _run_in_thread(lambda: runtime.render(bed_l, bed_r, 0))
        self.assertEqual(bus.pause_calls, 0)
        self.assertEqual(bus.resume_calls, 1)
        self.assertEqual(len(bus.render_calls), 1)

        # pause->resume->pause before the next block ends paused and applies
        # one pause, not losing the final state transition.
        runtime.pause()
        runtime.resume()
        runtime.pause()
        self.assertTrue(runtime.paused)
        _run_in_thread(lambda: runtime.render(bed_l, bed_r, 48))
        self.assertEqual(bus.pause_calls, 1)
        self.assertEqual(len(bus.render_calls), 1)
        self.assertTrue(bus.paused)

        # resume->pause while the bus is already applied-paused is a no-op.
        events_before = list(bus.events)
        runtime.resume()
        runtime.pause()
        _run_in_thread(lambda: runtime.render(bed_l, bed_r, 96))
        self.assertEqual(bus.events, events_before)
        self.assertEqual(bus.pause_calls, 1)
        self.assertEqual(bus.resume_calls, 1)

        # Consecutive pause/resume cycles each apply exactly once.
        runtime.resume()
        _run_in_thread(lambda: runtime.render(bed_l, bed_r, 144))
        self.assertEqual(bus.resume_calls, 2)
        self.assertEqual(len(bus.render_calls), 2)
        runtime.pause()
        _run_in_thread(lambda: runtime.render(bed_l, bed_r, 192))
        self.assertEqual(bus.pause_calls, 2)
        self.assertEqual(len(bus.render_calls), 2)
        runtime.resume()
        _run_in_thread(lambda: runtime.render(bed_l, bed_r, 240))
        self.assertEqual(bus.resume_calls, 3)
        self.assertEqual(len(bus.render_calls), 3)

    def test_reconcile_resume_does_not_touch_bus_from_control_thread(self):
        runtime, bus = self._make_runtime(waveform=True)
        self.assertTrue(runtime.attached)
        bed_l = np.ones(48, dtype=np.float32)
        bed_r = -np.ones(48, dtype=np.float32)
        runtime.pause()
        _run_in_thread(lambda: runtime.render(bed_l, bed_r, 0))
        self.assertTrue(runtime.paused)
        self.assertEqual(bus.pause_calls, 1)
        events_before = list(bus.events)

        control_id, old = _run_in_thread(
            lambda: runtime.reconcile(_runtime_config(waveform=True)))
        self.assertIsNone(old)
        self.assertFalse(runtime.paused)
        self.assertEqual(bus.events, events_before)
        self.assertEqual(bus.resume_calls, 0)
        self.assertTrue(runtime.attached)

        audio_id, out = _run_in_thread(
            lambda: runtime.render(bed_l, bed_r, 48))
        self.assertEqual(bus.resume_calls, 1)
        self.assertEqual(bus.render_calls, [(48, True, 48)])
        self.assertEqual(
            [name for name, _ident in bus.events[-2:]],
            ['resume', 'render'])
        self.assertEqual(bus.events[-2][1], audio_id)
        self.assertEqual(bus.events[-1][1], audio_id)
        self.assertNotEqual(audio_id, control_id)

    def test_reconcile_resume_without_prior_apply_resets_mix_on_audio(self):
        runtime, bus = self._make_runtime(waveform=True)
        self.assertTrue(runtime.attached)
        runtime.pause()
        self.assertEqual(bus.events, [])
        control_id, _ = _run_in_thread(
            lambda: runtime.reconcile(_runtime_config(waveform=True)))
        self.assertFalse(runtime.paused)
        self.assertEqual(bus.events, [])
        self.assertEqual(bus.pause_calls, 0)
        self.assertEqual(bus.resume_calls, 0)

        audio_id, out = _run_in_thread(
            lambda: runtime.render(
                np.ones(48, dtype=np.float32),
                -np.ones(48, dtype=np.float32), 0))
        self.assertEqual(bus.pause_calls, 0)
        self.assertEqual(bus.resume_calls, 1)
        self.assertEqual(bus.render_calls, [(0, True, 48)])
        self.assertEqual(
            [name for name, _ident in bus.events], ['resume', 'render'])
        self.assertEqual(bus.events[0][1], audio_id)
        self.assertNotEqual(audio_id, control_id)

    def test_concurrent_control_pause_resume_render_never_touches_bus_off_audio(
            self):
        runtime, bus = self._make_runtime()
        errors = []
        control_ids = []
        control_ids_lock = threading.Lock()
        rendered = [0]
        skipped = [0]
        audio_ids = set()
        blocks = 400

        def audio_worker():
            try:
                audio_ids.add(threading.current_thread().name)
                for index in range(blocks):
                    bed_l = np.zeros(48, dtype=np.float32)
                    bed_r = np.zeros(48, dtype=np.float32)
                    before = len(bus.render_calls)
                    out = runtime.render(bed_l, bed_r, index * 48)
                    if len(out) != 2:  # pragma: no cover
                        raise AssertionError('render contract changed')
                    if len(bus.render_calls) == before + 1:
                        rendered[0] += 1
                    elif len(bus.render_calls) == before:
                        skipped[0] += 1
                    else:  # pragma: no cover
                        raise AssertionError('duplicate bus render call')
            except BaseException as exc:  # pragma: no cover
                errors.append(('audio', exc))

        def control_worker(seed):
            try:
                with control_ids_lock:
                    control_ids.append(threading.current_thread().name)
                for index in range(200):
                    if (index + seed) % 2:
                        runtime.pause()
                    else:
                        runtime.resume()
                    if index % 20 == 0:
                        status = runtime.status()
                        if tuple(status.keys()) != STATUS_FIELDS:
                            raise AssertionError('status schema changed')
            except BaseException as exc:  # pragma: no cover
                errors.append(('control', exc))

        threads = [threading.Thread(target=audio_worker, daemon=True)]
        for seed in range(4):
            threads.append(threading.Thread(
                target=control_worker, args=(seed,), daemon=True))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(rendered[0] + skipped[0], blocks)
        self.assertEqual(len(bus.render_calls), rendered[0])
        for name, ident in bus.events:
            self.assertNotIn(ident, control_ids)
            if name in ('pause', 'resume', 'render'):
                self.assertIn(ident, audio_ids)

        # Settle the final target on the audio thread; bus state matches the
        # runtime target and no block/state was lost across the race.
        settle_id, _ = _run_in_thread(
            lambda: runtime.render(
                np.zeros(48, dtype=np.float32),
                np.zeros(48, dtype=np.float32), blocks * 48))
        self.assertEqual(bus.paused, runtime.paused)
        for name, ident in bus.events[-3:]:
            if name in ('pause', 'resume', 'render'):
                self.assertIn(ident, audio_ids | {settle_id})


class LibraryErrorStatusTests(unittest.TestCase):
    def test_library_key_change_refreshes_and_closes_old(self):
        cfg = _runtime_config(seed=1)
        lib_factory = _LibFactory()
        runtime = WaveformRuntime.create(
            7, cfg, bus_factory=_BusFactory(),
            player_factory=_PlayerFactory(), library_factory=lib_factory)
        self.assertEqual(runtime.library_key, None)
        status = runtime.status()
        self.assertTrue(status['assets_ok'])
        self.assertEqual(status['asset_count'], 1)
        self.assertEqual(len(lib_factory.calls), 1)
        first = runtime.library
        self.assertEqual(
            runtime.library_key,
            waveform_library_key(normalize_waveform_config(cfg)))
        runtime.status()
        self.assertEqual(len(lib_factory.calls), 1)
        self.assertEqual(runtime.library, first)
        self.assertEqual(first.closed, 0)

        cfg['seed'] = 2
        cfg['max_duration_s'] = 10.0
        status2 = runtime.status()
        self.assertTrue(status2['assets_ok'])
        self.assertEqual(len(lib_factory.calls), 2)
        self.assertEqual(first.closed, 1)
        second = runtime.library
        self.assertIsNot(second, first)
        self.assertEqual(second.kwargs['default_seed'], 2)
        self.assertEqual(second.kwargs['max_duration_s'], 10.0)
        self.assertEqual(
            runtime.library_key,
            waveform_library_key(normalize_waveform_config(cfg)))

        # Same key again reuses the cached library/error state.
        runtime.status()
        self.assertEqual(len(lib_factory.calls), 2)

    def test_library_error_codes_status_and_retry_behavior(self):
        lib_factory = _LibFactory()
        runtime = WaveformRuntime.create(
            8, _runtime_config(assets_dir=''),
            bus_factory=_BusFactory(),
            player_factory=_PlayerFactory(), library_factory=lib_factory)
        status = runtime.status()
        self.assertEqual(status['library_error'], 'asset_dir_missing')
        self.assertFalse(status['assets_ok'])
        self.assertEqual(status['asset_count'], 0)
        self.assertEqual(runtime.play('tone')['error'], 'asset_dir_missing')
        self.assertEqual(runtime.list_assets()['error'],
                         'asset_dir_missing')
        self.assertEqual(runtime.reload_assets()['error'],
                         'asset_dir_missing')
        self.assertFalse(lib_factory.calls)

        # AssetError code/message -> stable library_error and message.
        cfg = {'waveform_bus_enabled': True,
               'haptic_waveform_enabled': True,
               'haptic_assets_dir': '/assets'}
        lib_factory2 = _LibFactory()
        lib_factory2.error = AssetError(
            'asset_manifest_invalid', 'manifest bad')
        runtime2 = WaveformRuntime.create(
            9, cfg, bus_factory=_BusFactory(),
            player_factory=_PlayerFactory(), library_factory=lib_factory2)
        status2 = runtime2.status()
        self.assertEqual(status2['library_error'], 'asset_manifest_invalid')
        self.assertEqual(runtime2.library_error, 'asset_manifest_invalid')
        self.assertEqual(runtime2.library_message, 'manifest bad')
        played = runtime2.play('tone')
        self.assertFalse(played['ok'])
        self.assertEqual(played['error'], 'asset_manifest_invalid')
        self.assertEqual(played['message'], 'manifest bad')
        # Cached error with the same key is not retried until forced reload.
        runtime2.status()
        self.assertEqual(len(lib_factory2.calls), 1)
        lib_factory2.error = None
        reloaded = runtime2.reload_assets()
        self.assertEqual(reloaded, {
            'ok': True, 'error': None, 'asset_count': 1})
        self.assertEqual(len(lib_factory2.calls), 2)
        self.assertIsNone(runtime2.library_error)
        self.assertIsNone(runtime2.library_message)
        self.assertTrue(runtime2.status()['assets_ok'])

        # ValueError -> asset_dir_invalid; other Exception -> asset_io_error.
        for exc, expected in (
                (ValueError('bad dir'), 'asset_dir_invalid'),
                (RuntimeError('io boom'), 'asset_io_error')):
            with self.subTest(exc=type(exc).__name__):
                factory = _LibFactory()
                factory.error = exc
                rt = WaveformRuntime.create(
                    10, cfg, bus_factory=_BusFactory(),
                    player_factory=_PlayerFactory(),
                    library_factory=factory)
                status = rt.status()
                self.assertEqual(status['library_error'], expected)
                self.assertEqual(rt.play('tone')['error'], expected)
                self.assertEqual(rt.list_assets()['error'], expected)

        # Lazy list failure after successful construction.
        factory = _LibFactory()
        rt = WaveformRuntime.create(
            11, cfg, bus_factory=_BusFactory(),
            player_factory=_PlayerFactory(), library_factory=factory)
        self.assertTrue(rt.status()['assets_ok'])
        rt.library.list_error = RuntimeError('list failed')
        status = rt.status()
        self.assertEqual(status['library_error'], 'asset_io_error')
        self.assertFalse(status['assets_ok'])
        self.assertEqual(rt.list_assets()['error'], 'asset_io_error')
        self.assertEqual(rt.reload_assets()['error'], 'asset_io_error')


class ControlApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='waveform-runtime-')
        self.addCleanup(self._tmp.cleanup)
        self.assets = Path(self._tmp.name) / 'assets'
        self.assets.mkdir(mode=0o700)
        self._write_asset()

    def _write_asset(self, samples=None):
        target = self.assets / 'tone.wav'
        target.write_bytes(make_wav_bytes(
            samples if samples is not None else [16000] * (4800 * 2)))
        (self.assets / 'manifest.json').write_text(
            json.dumps({'schema': 1, 'assets': [{
                'id': 'tone',
                'variants': [{'name': 'default', 'file': 'tone.wav'}],
            }]}), encoding='utf-8')

    def _real_runtime(self, token=12, **overrides):
        cfg = {
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(self.assets),
        }
        cfg.update(overrides)
        return WaveformRuntime(token, cfg)

    def test_play_stop_stop_all_list_reload_status_real_adapters(self):
        runtime = self._real_runtime(haptic_waveform_max_voices=3)
        status = runtime.status()
        self.assertEqual(tuple(status.keys()), STATUS_FIELDS)
        self.assertTrue(status['enabled'])
        self.assertTrue(status['player_attached'])
        self.assertTrue(status['assets_ok'])
        self.assertEqual(status['asset_count'], 1)
        self.assertEqual(runtime.player.max_voices, 3)
        self.assertIsInstance(runtime.bus, HapticBus)
        self.assertIsInstance(runtime.player, WaveformPlayer)
        self.assertTrue(runtime.bus.has_source(runtime.player))

        self.assertEqual(runtime.list_assets(), {
            'ok': True,
            'assets': [{
                'id': 'tone',
                'variants': [{'name': 'default', 'file': 'tone.wav'}],
            }],
            'error': None,
        })
        self.assertEqual(runtime.reload_assets(), {
            'ok': True, 'error': None, 'asset_count': 1})

        played = runtime.play('tone')
        self.assertEqual(played, {
            'ok': True, 'play_id': 1, 'error': None, 'message': ''})
        self.assertEqual(runtime.player.status()['queued'], 1)
        req = WaveformRequest(
            asset_id='tone', intensity=0.5, pan=-0.25, priority=2,
            fade_in_ms=5.0, fade_out_ms=10.0, seed=7)
        played2 = runtime.play(req)
        self.assertEqual(played2['play_id'], 2)
        played3 = runtime.play(
            'tone', variant='auto', loop=True, loop_start_frame=0,
            loop_end_frame=960, intensity=0.5, pan=0.25, priority=3,
            fade_in_ms=1.0, fade_out_ms=2.0, seed=9)
        self.assertEqual(played3['play_id'], 3)
        self.assertEqual(runtime.stop(1), {
            'ok': True, 'play_id': 1, 'error': None, 'message': ''})
        self.assertEqual(runtime.stop_all(), {
            'ok': True, 'play_id': None, 'error': None, 'message': ''})
        self.assertEqual(runtime.player.status()['queued'], 5)

        unknown = runtime.play('missing')
        self.assertFalse(unknown['ok'])
        self.assertIsNone(unknown['play_id'])
        self.assertEqual(unknown['error'], 'asset_unknown')
        self.assertIsInstance(unknown['message'], str)
        bad = runtime.play('tone', intensity=2.0)
        self.assertEqual(bad['error'], 'waveform_invalid_request')
        bad_extra = runtime.play('tone', nope=1)
        self.assertEqual(bad_extra['error'], 'waveform_invalid_request')
        bad_req_kwargs = runtime.play(req, pan=0.1)
        self.assertEqual(bad_req_kwargs['error'], 'waveform_invalid_request')
        bad_stop = runtime.stop(0)
        self.assertEqual(bad_stop['error'], 'waveform_invalid_request')
        status = runtime.status()
        self.assertEqual(status['player']['started'], 0)
        self.assertEqual(status['player']['queued'], 5)

    def test_not_attached_disables_playback_but_not_list_reload(self):
        runtime = self._real_runtime()
        runtime.bus.remove_source(runtime.player)
        self.assertFalse(runtime.attached)
        self.assertFalse(runtime.status()['player_attached'])
        self.assertEqual(runtime.play('tone')['error'], 'asset_disabled')
        self.assertEqual(runtime.play('tone')['message'],
                         'waveform player is not attached')
        self.assertEqual(runtime.stop(1)['error'], 'asset_disabled')
        self.assertEqual(runtime.stop_all()['error'], 'asset_disabled')
        self.assertTrue(runtime.list_assets()['ok'])
        self.assertTrue(runtime.reload_assets()['ok'])
        self.assertTrue(runtime.repair_attachment())
        self.assertTrue(runtime.play('tone')['ok'])

    def test_disabled_config_returns_stable_control_errors(self):
        runtime = WaveformRuntime(13, {})
        self.assertFalse(runtime.config['bus_enabled'])
        self.assertFalse(runtime.status()['enabled'])
        self.assertEqual(runtime.play('tone')['message'],
                         'waveform playback is disabled')
        self.assertEqual(runtime.stop(1)['message'],
                         'waveform playback is disabled')
        self.assertEqual(runtime.stop_all()['message'],
                         'waveform playback is disabled')
        self.assertEqual(runtime.list_assets(), {
            'ok': False, 'assets': [], 'error': 'asset_disabled'})
        self.assertEqual(runtime.reload_assets(), {
            'ok': False, 'error': 'asset_disabled', 'asset_count': 0})

    def test_reload_manifest_error_and_recovery_codes(self):
        runtime = self._real_runtime()
        self.assertTrue(runtime.reload_assets()['ok'])
        (self.assets / 'manifest.json').write_text(
            '{"schema": 1, "assets": "bad"}', encoding='utf-8')
        result = runtime.reload_assets()
        self.assertFalse(result['ok'])
        self.assertEqual(result['error'], 'asset_manifest_invalid')
        self.assertEqual(result['asset_count'], 0)
        self.assertEqual(runtime.status()['library_error'],
                         'asset_manifest_invalid')
        self._write_asset()
        result2 = runtime.reload_assets()
        self.assertEqual(result2, {
            'ok': True, 'error': None, 'asset_count': 1})
        self.assertTrue(runtime.status()['assets_ok'])
        missing = WaveformRuntime(14, {
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(Path(self._tmp.name) / 'missing'),
        })
        self.assertEqual(missing.play('tone')['error'],
                         'asset_dir_missing')


class ReleaseCleanupTests(unittest.TestCase):
    def test_release_is_idempotent_and_falls_back_to_player_reset(self):
        bus_factory = _BusFactory()
        player_factory = _PlayerFactory()
        lib_factory = _LibFactory()
        runtime = WaveformRuntime.create(
            15, _runtime_config(), bus_factory=bus_factory,
            player_factory=player_factory, library_factory=lib_factory)
        runtime.status()
        bus = runtime.bus
        player = runtime.player
        library = runtime.library
        runtime.pause()
        self.assertTrue(runtime.release())
        self.assertTrue(runtime.released)
        self.assertFalse(runtime.paused)
        self.assertEqual(bus.reset_calls, [True])
        self.assertEqual(player.resets, 1)  # bus.reset(clear_sources=True)
        self.assertEqual(library.closed, 1)
        self.assertIs(runtime.bus, bus)
        self.assertIs(runtime.player, player)
        self.assertIs(runtime.library, library)
        self.assertFalse(runtime.release())
        self.assertEqual(bus.reset_calls, [True])
        self.assertEqual(library.closed, 1)
        # Reconcile/release after release are inert.
        self.assertIsNone(runtime.reconcile(_runtime_config(), force=True))
        self.assertEqual(runtime.bus, bus)

        # Bus reset failure falls back to player.reset; library still closes.
        bus_factory2 = _BusFactory()
        player_factory2 = _PlayerFactory()
        runtime2 = WaveformRuntime.create(
            16, _runtime_config(), bus_factory=bus_factory2,
            player_factory=player_factory2, library_factory=_LibFactory())
        runtime2.status()
        runtime2.bus.fail_reset = True
        runtime2.release()
        self.assertEqual(runtime2.bus.reset_calls, [True])
        self.assertEqual(runtime2.player.resets, 1)
        self.assertEqual(runtime2.library.closed, 1)

    def test_released_runtime_is_detached_and_rejects_control_apis(self):
        bus_factory = _BusFactory()
        player_factory = _PlayerFactory()
        lib_factory = _LibFactory()
        runtime = WaveformRuntime.create(
            19, _runtime_config(), bus_factory=bus_factory,
            player_factory=player_factory, library_factory=lib_factory)
        runtime.status()
        bus = runtime.bus
        player = runtime.player
        library = runtime.library
        self.assertIsNotNone(bus)
        self.assertIsNotNone(player)
        self.assertIsNotNone(library)
        self.assertTrue(runtime.attached)
        self.assertTrue(runtime.release())
        self.assertTrue(runtime.released)
        # References remain inspectable for back-compat, but the released
        # state is consistently detached even though reset(clear_sources=True)
        # leaves the source registered on the bus.
        self.assertIs(runtime.bus, bus)
        self.assertIs(runtime.player, player)
        self.assertIs(runtime.library, library)
        self.assertFalse(runtime.attached)
        self.assertFalse(runtime.player_attached)
        self.assertFalse(runtime.status()['player_attached'])
        self.assertIn('attached=False', repr(runtime))
        self.assertFalse(runtime.repair_attachment())

        self.assertEqual(runtime.play('tone'), {
            'ok': False, 'play_id': None, 'error': 'asset_disabled',
            'message': 'waveform player is not available'})
        self.assertEqual(runtime.stop(7), {
            'ok': False, 'play_id': None, 'error': 'asset_disabled',
            'message': 'waveform player is not available'})
        self.assertEqual(runtime.stop_all(), {
            'ok': False, 'play_id': None, 'error': 'asset_disabled',
            'message': 'waveform player is not available'})
        self.assertEqual(runtime.reload_assets(), {
            'ok': False, 'error': 'asset_disabled', 'asset_count': 0})
        self.assertEqual(runtime.list_assets(), {
            'ok': False, 'assets': [], 'error': 'asset_disabled'})
        self.assertEqual(player.enqueued, [])
        self.assertEqual(player.stops, [])
        self.assertEqual(player.stop_all_calls, 0)
        self.assertEqual(len(lib_factory.calls), 1)

        # Pause/resume/render are inert and never touch released resources.
        runtime.pause()
        self.assertFalse(runtime.paused)
        self.assertFalse(runtime.resume())
        bed_l = np.zeros(8, dtype=np.float32)
        bed_r = np.zeros(8, dtype=np.float32)
        out_l, out_r = runtime.render(bed_l, bed_r, 0)
        self.assertIs(out_l, bed_l)
        self.assertIs(out_r, bed_r)
        self.assertEqual(bus.render_calls, [])
        self.assertIsNone(runtime.reconcile(_runtime_config(), force=True))

    def test_render_session_retire_and_deferred_ledger_call_runtime_release(self):
        runtime = WaveformRuntime.create(
            17, _runtime_config(), bus_factory=_BusFactory(),
            player_factory=_PlayerFactory(), library_factory=_LibFactory())
        runtime.status()
        library = runtime.library
        bus = runtime.bus

        session = RenderSession()
        session.initialize(GenerationSnapshot(0, waveform_runtime=runtime))
        self.assertIs(session.current().waveform_runtime, runtime)
        # Current generation resources are never released by deferred drain.
        session.defer_waveform_runtime(runtime)
        self.assertTrue(session.drain_deferred(timeout=0.1))
        self.assertFalse(runtime.released)
        self.assertEqual(library.closed, 0)

        # Publishing a new generation retires and releases the old runtime.
        session.publish(None, None, None, False, object())
        self.assertTrue(runtime.released)
        self.assertEqual(library.closed, 1)
        self.assertEqual(bus.reset_calls, [True])
        self.assertIsNone(session.current().waveform_runtime)

        # Teardown timeout defers the retired runtime release until drain.
        runtime2 = WaveformRuntime.create(
            18, _runtime_config(), bus_factory=_BusFactory(),
            player_factory=_PlayerFactory(), library_factory=_LibFactory())
        runtime2.status()
        library2 = runtime2.library
        session2 = RenderSession()
        session2.initialize(GenerationSnapshot(1, waveform_runtime=runtime2))
        held = threading.Event()
        release = threading.Event()

        def hold_process_lock():
            self.assertTrue(
                session2.audio_process_lock.acquire(timeout=1.0))
            held.set()
            release.wait(2.0)
            session2.audio_process_lock.release()

        holder = threading.Thread(target=hold_process_lock, daemon=True)
        holder.start()
        self.assertTrue(held.wait(1.0))
        try:
            transition = session2.teardown()
            self.assertFalse(transition.acquired)
            self.assertFalse(runtime2.released)
            self.assertIn(
                transition.old_generation,
                session2.pending_cleanup_snapshot()['retired_generations'])
        finally:
            release.set()
            holder.join(2.0)
        self.assertTrue(session2.drain_deferred(timeout=0.1))
        self.assertTrue(runtime2.released)
        self.assertEqual(library2.closed, 1)
        self.assertEqual(
            session2.pending_cleanup_snapshot()['total'], 0)


class _RecordingLock:
    def __init__(self, name, log, local=None):
        self.name = name
        self.log = log
        self._lock = threading.RLock()
        self._local = local if local is not None else threading.local()

    def _stack(self):
        stack = getattr(self._local, 'stack', None)
        if stack is None:
            stack = self._local.stack = []
        return stack

    def acquire(self, blocking=True, timeout=-1):
        acquired = self._lock.acquire(blocking, timeout)
        if acquired:
            self.log.append(('acquire', self.name, tuple(self._stack())))
            self._stack().append(self.name)
        return acquired

    def release(self):
        stack = self._stack()
        if self.name in stack:
            stack.remove(self.name)
        self.log.append(('release', self.name, tuple(stack)))
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


class EngineIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='waveform-engine-rt-')
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.assets = self.tmp / 'assets'
        self.assets.mkdir(mode=0o700)
        self._config_index = 0

    def _write_asset(self):
        (self.assets / 'tone.wav').write_bytes(
            make_wav_bytes([16000] * (4800 * 2)))
        (self.assets / 'manifest.json').write_text(
            json.dumps({'schema': 1, 'assets': [{
                'id': 'tone',
                'variants': [{'name': 'default', 'file': 'tone.wav'}],
            }]}), encoding='utf-8')

    def _config(self, values=None):
        self._config_index += 1
        path = self.tmp / f'config-{self._config_index}.json'
        path.write_text(json.dumps(values or {}), encoding='utf-8')
        return Config(str(path))

    def _engine(self, values=None):
        eng = Engine(self._config(values), manage_bridge=False)
        eng._engine = types.SimpleNamespace(
            process=lambda left, right: (
                left * 0.5, right * 0.5))
        return eng

    def test_default_off_imports_and_constructs_no_runtime_or_adapters(self):
        with mock.patch(
                'ds5.haptic_bus.HapticBus',
                side_effect=AssertionError('must not construct bus')), \
                mock.patch(
                    'ds5.waveform_player.WaveformPlayer',
                    side_effect=AssertionError('must not construct player')), \
                mock.patch(
                    'ds5.haptic_assets.HapticAssetLibrary',
                    side_effect=AssertionError('must not construct lib')), \
                mock.patch(
                    'ds5.waveform_runtime.WaveformRuntime',
                    side_effect=AssertionError('must not construct runtime')):
            eng = self._engine()
            self.assertIsNone(eng.waveform_runtime)
            status = eng.waveform_status()
            self.assertEqual(tuple(status.keys()), STATUS_FIELDS)
            self.assertFalse(status['enabled'])
            self.assertFalse(status['bus_enabled'])
            self.assertEqual(status['assets_dir'], '')
            self.assertTrue(all(
                v == 0 for v in status['player'].values()))
            with mock.patch(
                    'ds5.haptic_bus.HapticBus',
                    side_effect=AssertionError('must not render bus')):
                eng.sync_waveform_runtime(force=False)
                eng.sync_waveform_runtime(force=True)
                out = types.SimpleNamespace(
                    buf=None,
                    write_floats=lambda frames: setattr(
                        out, 'buf', np.array(frames, copy=True)))
                eng._out = out
                eng._process_block(_block(0.4))
            self.assertIsNotNone(out.buf)
            np.testing.assert_allclose(
                out.buf[:, 2], 0.2, rtol=0, atol=1e-6)
            self.assertIsNone(eng.waveform_runtime)

    def test_hot_config_reconciliation_rebuild_detach_and_reattach(self):
        self._write_asset()
        values = {
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(self.assets),
            'haptic_waveform_max_voices': 3,
        }
        eng = self._engine(values)
        runtime = eng.waveform_runtime
        self.assertIsNotNone(runtime)
        self.assertTrue(runtime.attached)
        self.assertEqual(runtime.player.max_voices, 3)
        bus = runtime.bus
        player = runtime.player
        status = eng.waveform_status()
        self.assertTrue(status['player_attached'])
        self.assertTrue(status['assets_ok'])

        # Hot waveform toggle: detach/reset player, keep bus.
        self.assertTrue(runtime.play('tone')['ok'])
        self.assertEqual(player.status()['queued'], 1)
        eng.config.data['haptic_waveform_enabled'] = False
        eng.sync_waveform_runtime(force=False)
        self.assertIs(eng.waveform_runtime, runtime)
        self.assertIs(runtime.bus, bus)
        self.assertIsNone(runtime.player)
        self.assertFalse(runtime.attached)
        self.assertEqual(bus.snapshot()['sources'], 0)
        self.assertEqual(player.status()['queued'], 0)
        self.assertEqual(eng.waveform_status()['player_attached'], False)

        # Re-enable creates/attaches a fresh player to the same bus.
        eng.config.data['haptic_waveform_enabled'] = True
        eng.sync_waveform_runtime(force=False)
        self.assertIs(runtime.bus, bus)
        self.assertTrue(runtime.attached)
        self.assertIsNot(runtime.player, player)
        self.assertTrue(bus.has_source(runtime.player))
        self.assertEqual(bus.snapshot()['sources'], 1)

        # Force rebuild applies max_voices changes and replaces resources.
        eng.config.data['haptic_waveform_max_voices'] = 99
        old_bus = runtime.bus
        old_player = runtime.player
        eng.sync_waveform_runtime(force=True)
        self.assertIs(eng.waveform_runtime, runtime)
        self.assertIsNot(runtime.bus, old_bus)
        self.assertIsNot(runtime.player, old_player)
        self.assertEqual(runtime.player.max_voices, 8)
        self.assertTrue(runtime.bus.has_source(runtime.player))
        self.assertEqual(old_player.status()['queued'], 0)

        # Hot bus disable retires the runtime and defers old resources.
        bus_before_disable = runtime.bus
        player_before_disable = runtime.player
        self.assertTrue(runtime.play('tone')['ok'])
        self.assertEqual(player_before_disable.status()['queued'], 1)
        eng.config.data['waveform_bus_enabled'] = False
        eng.sync_waveform_runtime(force=False)
        self.assertIsNone(eng.waveform_runtime)
        pending = eng._render_session.pending_cleanup_snapshot()[
            'pending_waveform_cleanup']
        self.assertEqual(len(pending), 1)
        self.assertFalse(runtime.released)
        self.assertIsNone(runtime.bus)
        self.assertEqual(player_before_disable.status()['queued'], 1)
        eng._render_session.drain_deferred(timeout=0.1)
        self.assertEqual(eng._render_session.pending_cleanup_snapshot()[
            'pending_waveform_cleanup'], [])
        self.assertEqual(bus_before_disable.snapshot()['sources'], 1)
        self.assertEqual(player_before_disable.status()['queued'], 0)
        self.assertEqual(eng.waveform_status()['enabled'], False)

        # Re-enable the bus on the same generation builds a new runtime.
        eng.config.data['waveform_bus_enabled'] = True
        eng.sync_waveform_runtime(force=False)
        runtime2 = eng.waveform_runtime
        self.assertIsNotNone(runtime2)
        self.assertIsNot(runtime2, runtime)
        self.assertTrue(runtime2.attached)
        self.assertTrue(runtime2.bus.has_source(runtime2.player))

    def test_config_reconcile_and_render_concurrent_no_deadlock_or_error(self):
        self._write_asset()
        values = {
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(self.assets),
        }
        eng = self._engine(values)
        out = types.SimpleNamespace(
            buf=None,
            write_floats=lambda frames: setattr(
                out, 'buf', np.array(frames, copy=True)))
        eng._out = out
        errors = []
        stop = threading.Event()

        def render_worker():
            while not stop.is_set():
                try:
                    eng._process_block(_block(0.0))
                except BaseException as exc:  # pragma: no cover
                    errors.append(('render', exc))
                    return

        def sync_worker():
            for index in range(40):
                if stop.is_set():
                    return
                try:
                    eng.config.data['haptic_waveform_enabled'] = bool(
                        index % 2)
                    eng.sync_waveform_runtime(force=bool(index % 11 == 0))
                except BaseException as exc:  # pragma: no cover
                    errors.append(('sync', exc))
                    return

        def api_worker():
            for _ in range(60):
                if stop.is_set():
                    return
                try:
                    eng.waveform_status()
                    eng.waveform_list_assets()
                    eng.waveform_reload_assets()
                except BaseException as exc:  # pragma: no cover
                    errors.append(('api', exc))
                    return

        threads = [
            threading.Thread(target=render_worker, daemon=True),
            threading.Thread(target=sync_worker, daemon=True),
            threading.Thread(target=api_worker, daemon=True),
        ]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 5.0
        for thread in threads[1:]:
            thread.join(max(0.1, deadline - time.monotonic()))
        stop.set()
        threads[0].join(2.0)
        self.assertFalse(threads[0].is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(threads), 3)

        # Lock hierarchy: waveform -> process -> io; no reverse acquisition.
        log = []
        shared_local = threading.local()
        io_lock = _RecordingLock('io', log, shared_local)
        process_lock = _RecordingLock('process', log, shared_local)
        waveform_lock = _RecordingLock('waveform', log, shared_local)
        eng._audio_io_lock = io_lock
        eng._audio_process_lock = process_lock
        eng._waveform_lock = waveform_lock
        eng._render_session._audio_io_lock = io_lock
        eng._render_session._audio_process_lock = process_lock
        eng.config.data['waveform_bus_enabled'] = True
        eng.config.data['haptic_waveform_enabled'] = True
        eng.sync_waveform_runtime(force=True)
        eng.waveform_status()
        violations = []
        for op, name, stack in log:
            if op != 'acquire' or name != 'waveform':
                continue
            if 'io' in stack:
                violations.append(stack)
        self.assertEqual(violations, [])
        # Every io acquisition happens while waveform is held (or after it
        # was released only for the teardown thread; here single-threaded).
        iod_acq = [entry for entry in log
                   if entry[0] == 'acquire' and entry[1] == 'io']
        self.assertTrue(all('waveform' in entry[2] for entry in iod_acq))

    def test_engine_haptic_bus_paused_setter_defers_bus_mutation_to_audio(
            self):
        self._write_asset()
        bus = _ThreadRecordBus()
        values = {
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(self.assets),
        }
        with mock.patch('ds5.haptic_bus.HapticBus', return_value=bus):
            eng = self._engine(values)
        runtime = eng.waveform_runtime
        self.assertIsNotNone(runtime)
        self.assertIs(runtime.bus, bus)
        self.assertTrue(runtime.attached)

        control_id = threading.current_thread().name
        eng._haptic_bus_paused = True
        self.assertTrue(runtime.paused)
        self.assertTrue(eng._haptic_bus_paused)
        # The compatibility setter only records the pause target.
        self.assertEqual(bus.events, [])
        self.assertEqual(bus.pause_calls, 0)

        out = types.SimpleNamespace(buf=None)

        def write_floats(frames):
            out.buf = np.array(frames, copy=True)

        out.write_floats = write_floats
        eng._out = out
        block = _block(0.0)
        audio_box = {}

        def audio_block():
            audio_box['ident'] = threading.current_thread().name
            try:
                eng._process_block(block)
            except BaseException as exc:  # pragma: no cover
                audio_box['error'] = exc

        thread = threading.Thread(
            target=audio_block, name=_next_test_thread_name(), daemon=True)
        thread.start()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertNotIn('error', audio_box)
        audio_id = audio_box['ident']
        self.assertNotEqual(audio_id, control_id)
        # Entry applies the control pause on the audio thread; the active
        # RenderSession path then resumes from a fresh crossfade and renders.
        self.assertEqual(bus.pause_calls, 1)
        self.assertEqual(bus.resume_calls, 1)
        self.assertEqual(bus.render_calls, [(0, True, HOP)])
        self.assertEqual(
            [name for name, _ident in bus.events],
            ['pause', 'resume', 'render'])
        for name, ident in bus.events:
            self.assertEqual(ident, audio_id, name)
        self.assertFalse(runtime.paused)
        self.assertFalse(eng._haptic_bus_paused)
        self.assertIsNotNone(out.buf)


if __name__ == '__main__':
    unittest.main()
