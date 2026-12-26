"""Wave 4 Stage B Engine integration tests for P1-05 waveform playback.

Covers default-off behavior, the bus/waveform configuration matrix,
generation ownership on reopen/teardown, asset library error handling,
the control-thread Engine APIs, hold/mute cursor freezing and actual
rendering through ``HapticBus`` into ``_write_audio``.
"""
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

from ds5 import engine as engine_mod  # noqa: E402
from ds5.config import Config  # noqa: E402
from ds5.engine import Engine, HOP  # noqa: E402
from ds5.haptic_assets import decode_wav_data  # noqa: E402
from ds5.haptic_bus import HapticBus  # noqa: E402
from ds5.waveform_player import WaveformPlayer, WaveformRequest  # noqa: E402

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


def tone_samples(frames=4800, value=16000, *, channels=2):
    return [int(value)] * (int(frames) * int(channels))


def ramp_samples(frames=9600, *, channels=2):
    values = []
    for i in range(int(frames)):
        left = ((i * 37) % 20000) - 10000
        right = -left
        values.extend((left, right)[:channels])
    return values


class _FakeDsp:
    def __init__(self, value=None, gain=0.5):
        self.value = value
        self.gain = gain

    def process(self, left, right):
        if self.value is not None:
            return (np.full(len(left), self.value, dtype=np.float32),
                    np.full(len(right), self.value, dtype=np.float32))
        return ((left * self.gain).astype(np.float32),
                (right * self.gain).astype(np.float32))


class _BlockingDsp:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def process(self, left, right):
        self.entered.set()
        self.release.wait(2.0)
        return ((left * 0.5).astype(np.float32),
                (right * 0.5).astype(np.float32))


class _FakeOut:
    def __init__(self):
        self.buf = None
        self.sink = 'ds-sink'
        self.closed = 0

    def write_floats(self, frames):
        self.buf = np.array(frames, copy=True)

    def close(self):
        self.closed += 1


class _FakeBackend:
    name = 'pulse'

    def __init__(self, out):
        self.out = out

    def find_sink(self, card):
        return 'ds-sink'

    def open_output(self, card, sink=None):
        return self.out

    def sink_volume(self, sink):
        return 1.0, False

    def default_sink(self):
        return 'ds-sink'

    def list_sinks(self):
        return ['ds-sink']

    def set_default_sink(self, name):
        return False

    def capability(self, name):
        return types.SimpleNamespace(ok=False, reason='')

    def monitor_policy_capability(self, policy):
        return types.SimpleNamespace(ok=False, reason='')

    def open_monitor_policy(self, sink=None, **kwargs):
        raise AssertionError('monitor must not open')


class _NoThread:
    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs

    def start(self):
        pass

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


class _WaveformEngineTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='waveform-engine-')
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.assets = self.tmp / 'assets'
        self.assets.mkdir(mode=0o700)
        self._config_index = 0

    def _config(self, values=None):
        self._config_index += 1
        path = self.tmp / f'config-{self._config_index}.json'
        path.write_text(json.dumps(values or {}), encoding='utf-8')
        return Config(str(path))

    def _engine(self, values=None, *, manage_bridge=False):
        eng = Engine(self._config(values), manage_bridge=manage_bridge)
        eng._engine = _FakeDsp()
        return eng

    def _write_asset(self, asset_id='tone', filename='tone.wav',
                     samples=None, *, variants=None):
        target = self.assets / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        if samples is None:
            samples = tone_samples()
        target.write_bytes(make_wav_bytes(samples))
        if variants is None:
            variants = [(asset_id, [(('default'), filename)])]
        entries = []
        for aid, variant_pairs in variants:
            entries.append({
                'id': aid,
                'variants': [
                    {'name': name, 'file': file_name}
                    for name, file_name in variant_pairs
                ],
            })
        (self.assets / 'manifest.json').write_text(
            json.dumps({'schema': 1, 'assets': entries}),
            encoding='utf-8')
        return target

    def _dev(self, *, virtual=False):
        return types.SimpleNamespace(
            path='/dev/hidraw0', bus='usb', virtual=virtual)

    def _card(self, virtual=False):
        path = ('/sys/devices/vhci/card4' if virtual
                else '/sys/devices/usb/card4')
        return {'id': 'Controller', 'index': 4, 'device_path': path}

    def _open_audio(self, eng, dev=None, out=None):
        if dev is None:
            dev = self._dev(virtual=False)
        out = out or _FakeOut()
        backend = _FakeBackend(out)
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(
                            bool(getattr(dev, 'virtual', False)))]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend), \
                mock.patch.object(engine_mod.threading, 'Thread', _NoThread):
            self.assertTrue(eng._open_audio(dev))
        return out, backend

    def _both(self, values=None):
        cfg = {
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(self.assets),
        }
        if values:
            cfg.update(values)
        return cfg

    def _block(self, value=0.0):
        return np.full((HOP, 2), value, dtype=np.float32)


class DefaultDisabledTests(_WaveformEngineTestCase):
    def test_default_off_constructs_nothing_and_status_is_zeroed(self):
        with mock.patch('ds5.haptic_bus.HapticBus',
                        side_effect=AssertionError('must not construct bus')), \
                mock.patch('ds5.waveform_player.WaveformPlayer',
                           side_effect=AssertionError('must not construct')), \
                mock.patch('ds5.haptic_assets.HapticAssetLibrary',
                           side_effect=AssertionError('must not construct')), \
                mock.patch('ds5.haptic_assets.HapticAssetLibrary.list_assets',
                           side_effect=AssertionError('must not call')):
            eng = self._engine()
            self.assertIsNone(eng.waveform_runtime)
            gen = eng._render_session.current()
            self.assertIsNone(gen.waveform_runtime)
            self.assertIsNone(gen.haptic_bus)
            self.assertIsNone(gen.waveform_player)
            status = eng.waveform_status()
            self.assertEqual(tuple(status.keys()), STATUS_FIELDS)
            self.assertFalse(status['enabled'])
            self.assertFalse(status['bus_enabled'])
            self.assertFalse(status['player_attached'])
            self.assertEqual(status['assets_dir'], '')
            self.assertFalse(status['assets_ok'])
            self.assertEqual(status['asset_count'], 0)
            self.assertIsNone(status['library_error'])
            self.assertIsInstance(status['player'], dict)
            self.assertTrue(all(v == 0 for v in status['player'].values()))
            self.assertFalse(eng.waveform_play('tone')['ok'])
            self.assertEqual(eng.waveform_play('tone')['error'],
                             'asset_disabled')
            self.assertEqual(eng.waveform_stop(1)['error'],
                             'asset_disabled')
            self.assertEqual(eng.waveform_stop_all()['error'],
                             'asset_disabled')
            self.assertEqual(eng.waveform_list_assets()['error'],
                             'asset_disabled')
            self.assertEqual(eng.waveform_reload_assets()['error'],
                             'asset_disabled')
            out = _FakeOut()
            eng._out = out
            eng._process_block(self._block(0.4))
            np.testing.assert_allclose(
                out.buf[:, 2], 0.2, rtol=0, atol=1e-6)
            np.testing.assert_allclose(
                out.buf[:, 3], 0.2, rtol=0, atol=1e-6)


class CombinationMatrixTests(_WaveformEngineTestCase):
    def test_bus_only_keeps_wave3_bus_without_player_or_library(self):
        with mock.patch('ds5.waveform_player.WaveformPlayer',
                        side_effect=AssertionError('must not construct')), \
                mock.patch('ds5.haptic_assets.HapticAssetLibrary',
                           side_effect=AssertionError('must not construct')):
            eng = self._engine({'waveform_bus_enabled': True})
            runtime = eng.waveform_runtime
            self.assertIsNotNone(runtime)
            self.assertIsInstance(runtime.bus, HapticBus)
            gen = eng._render_session.current()
            self.assertIs(gen.waveform_runtime, runtime)
            self.assertIs(gen.haptic_bus, runtime.bus)
            self.assertIsNone(runtime.player)
            self.assertIsNone(gen.waveform_player)
            status = eng.waveform_status()
            self.assertFalse(status['enabled'])
            self.assertTrue(status['bus_enabled'])
            self.assertFalse(status['player_attached'])
            self.assertFalse(status['assets_ok'])
            self.assertEqual(eng.waveform_play('tone')['error'],
                             'asset_disabled')
            self.assertEqual(eng.waveform_stop_all()['error'],
                             'asset_disabled')
            self.assertEqual(eng.waveform_list_assets()['error'],
                             'asset_disabled')
            self.assertEqual(eng.waveform_reload_assets()['error'],
                             'asset_disabled')

    def test_waveform_only_creates_no_bus_or_player_and_api_disabled(self):
        with mock.patch('ds5.haptic_bus.HapticBus',
                        side_effect=AssertionError('must not construct')), \
                mock.patch('ds5.waveform_player.WaveformPlayer',
                           side_effect=AssertionError('must not construct')), \
                mock.patch('ds5.haptic_assets.HapticAssetLibrary',
                           side_effect=AssertionError('must not construct')):
            eng = self._engine({
                'haptic_waveform_enabled': True,
                'haptic_assets_dir': str(self.assets),
            })
            self.assertIsNone(eng.waveform_runtime)
            gen = eng._render_session.current()
            self.assertIsNone(gen.waveform_runtime)
            self.assertIsNone(gen.haptic_bus)
            self.assertIsNone(gen.waveform_player)
            status = eng.waveform_status()
            self.assertFalse(status['enabled'])
            self.assertFalse(status['bus_enabled'])
            self.assertFalse(status['player_attached'])
            result = eng.waveform_play('tone')
            self.assertFalse(result['ok'])
            self.assertEqual(result['error'], 'asset_disabled')
            self.assertEqual(eng.waveform_stop_all()['error'],
                             'asset_disabled')
            self.assertEqual(eng.waveform_list_assets()['error'],
                             'asset_disabled')
            self.assertEqual(eng.waveform_reload_assets()['error'],
                             'asset_disabled')

    def test_both_enabled_creates_player_attached_once_and_config_limits(self):
        self._write_asset()
        eng = self._engine(self._both({
            'haptic_waveform_max_voices': 3,
            'haptic_waveform_seed': 1234,
        }))
        gen = eng._render_session.current()
        runtime = eng.waveform_runtime
        self.assertIs(gen.waveform_runtime, runtime)
        self.assertIsInstance(runtime.bus, HapticBus)
        self.assertIsInstance(runtime.player, WaveformPlayer)
        self.assertTrue(runtime.attached)
        self.assertEqual(runtime.bus.snapshot()['sources'], 1)
        self.assertEqual(runtime.player.max_voices, 3)
        self.assertEqual(runtime.player.rate, 48000)
        status = eng.waveform_status()
        self.assertTrue(status['enabled'])
        self.assertTrue(status['bus_enabled'])
        self.assertTrue(status['player_attached'])
        self.assertEqual(status['assets_dir'], str(self.assets))
        self.assertTrue(status['assets_ok'])
        self.assertEqual(status['asset_count'], 1)
        self.assertIsNone(status['library_error'])
        self.assertEqual(runtime.library.default_seed, 1234)
        # Idempotent sync does not add another source.
        eng.sync_waveform_runtime(force=False)
        eng.sync_waveform_runtime(force=False)
        self.assertEqual(runtime.bus.snapshot()['sources'], 1)
        self.assertTrue(runtime.bus.has_source(runtime.player))
        self.assertTrue(runtime.attached)

    def test_max_voices_is_min_of_config_and_hard_limit_eight(self):
        self._write_asset()
        cases = ((1, 1), (4, 4), (8, 8))
        for configured, expected in cases:
            with self.subTest(configured=configured):
                eng = self._engine(self._both({
                    'haptic_waveform_max_voices': configured}))
                self.assertEqual(
                    eng.waveform_runtime.player.max_voices, expected)
        # Raw config values beyond the hard limit still clamp to 8.
        eng2 = self._engine(self._both())
        eng2.config.data['haptic_waveform_max_voices'] = 99
        eng2.sync_waveform_runtime(force=True)
        self.assertEqual(eng2.waveform_runtime.player.max_voices, 8)


class AssetErrorsTests(_WaveformEngineTestCase):
    def test_empty_assets_dir_reports_asset_dir_missing(self):
        eng = self._engine(self._both({'haptic_assets_dir': ''}))
        runtime = eng.waveform_runtime
        self.assertIsNotNone(runtime.bus)
        self.assertIsNotNone(runtime.player)
        status = eng.waveform_status()
        self.assertTrue(status['enabled'])
        self.assertTrue(status['player_attached'])
        self.assertEqual(status['assets_dir'], '')
        self.assertFalse(status['assets_ok'])
        self.assertEqual(status['asset_count'], 0)
        self.assertEqual(status['library_error'], 'asset_dir_missing')
        result = eng.waveform_play('tone')
        self.assertFalse(result['ok'])
        self.assertEqual(result['error'], 'asset_dir_missing')
        listed = eng.waveform_list_assets()
        self.assertFalse(listed['ok'])
        self.assertEqual(listed['error'], 'asset_dir_missing')
        self.assertEqual(listed['assets'], [])
        reloaded = eng.waveform_reload_assets()
        self.assertFalse(reloaded['ok'])
        self.assertEqual(reloaded['error'], 'asset_dir_missing')
        self.assertEqual(reloaded['asset_count'], 0)
        # Audio processing still works with a broken asset directory.
        eng._out = _FakeOut()
        eng._process_block(self._block(0.4))
        self.assertIsNotNone(eng._out.buf)

    def test_missing_directory_and_missing_or_invalid_manifest_codes(self):
        missing = self.tmp / 'does-not-exist'
        eng = self._engine(self._both({'haptic_assets_dir': str(missing)}))
        self.assertEqual(eng.waveform_play('tone')['error'],
                         'asset_dir_missing')
        self.assertEqual(eng.waveform_status()['library_error'],
                         'asset_dir_missing')

        eng2 = self._engine(self._both())
        self.assertEqual(eng2.waveform_play('tone')['error'],
                         'asset_manifest_missing')
        self.assertEqual(eng2.waveform_status()['library_error'],
                         'asset_manifest_missing')
        (self.assets / 'manifest.json').write_text(
            '{"schema": 1, "assets": "bad"}', encoding='utf-8')
        reloaded = eng2.waveform_reload_assets()
        self.assertFalse(reloaded['ok'])
        self.assertEqual(reloaded['error'], 'asset_manifest_invalid')
        self.assertEqual(reloaded['asset_count'], 0)
        self.assertEqual(eng2.waveform_status()['library_error'],
                         'asset_manifest_invalid')
        # Fixing the manifest and reloading recovers.
        self._write_asset()
        reloaded2 = eng2.waveform_reload_assets()
        self.assertEqual(reloaded2, {
            'ok': True, 'error': None, 'asset_count': 1})
        self.assertTrue(eng2.waveform_status()['assets_ok'])


class EngineApiTests(_WaveformEngineTestCase):
    def test_play_request_stop_stop_all_list_reload_status(self):
        self._write_asset()
        eng = self._engine(self._both())
        status = eng.waveform_status()
        self.assertEqual(tuple(status.keys()), STATUS_FIELDS)
        listed = eng.waveform_list_assets()
        self.assertEqual(listed, {
            'ok': True,
            'assets': [{
                'id': 'tone',
                'variants': [{'name': 'default', 'file': 'tone.wav'}],
            }],
            'error': None,
        })
        self.assertEqual(eng.waveform_reload_assets(), {
            'ok': True, 'error': None, 'asset_count': 1})

        played = eng.waveform_play('tone')
        self.assertEqual(played, {
            'ok': True, 'play_id': 1, 'error': None, 'message': ''})
        player = eng.waveform_runtime.player
        self.assertEqual(player.status()['queued'], 1)

        req = WaveformRequest(
            asset_id='tone', intensity=0.5, pan=-0.25, priority=2,
            fade_in_ms=5.0, fade_out_ms=10.0, seed=7)
        played2 = eng.waveform_play(req)
        self.assertTrue(played2['ok'])
        self.assertEqual(played2['play_id'], 2)
        self.assertEqual(player.status()['queued'], 2)

        played3 = eng.waveform_play(
            'tone', variant='auto', loop=True, loop_start_frame=0,
            loop_end_frame=960, intensity=0.5, pan=0.25, priority=3,
            fade_in_ms=1.0, fade_out_ms=2.0, seed=9)
        self.assertTrue(played3['ok'])
        self.assertEqual(played3['play_id'], 3)

        stopped = eng.waveform_stop(1)
        self.assertEqual(stopped, {
            'ok': True, 'play_id': 1, 'error': None, 'message': ''})
        stop_all = eng.waveform_stop_all()
        self.assertEqual(stop_all, {
            'ok': True, 'play_id': None, 'error': None, 'message': ''})
        self.assertEqual(player.status()['queued'], 5)

        unknown = eng.waveform_play('missing')
        self.assertFalse(unknown['ok'])
        self.assertIsNone(unknown['play_id'])
        self.assertEqual(unknown['error'], 'asset_unknown')
        self.assertIsInstance(unknown['message'], str)
        bad = eng.waveform_play('tone', intensity=2.0)
        self.assertFalse(bad['ok'])
        self.assertEqual(bad['error'], 'waveform_invalid_request')
        bad_extra = eng.waveform_play('tone', nope=1)
        self.assertFalse(bad_extra['ok'])
        self.assertEqual(bad_extra['error'], 'waveform_invalid_request')
        bad_stop = eng.waveform_stop(0)
        self.assertFalse(bad_stop['ok'])
        self.assertEqual(bad_stop['error'], 'waveform_invalid_request')

    def test_play_decodes_on_control_thread_and_render_does_not_read_library(
            self):
        self._write_asset()
        eng = self._engine(self._both())
        eng._engine = _FakeDsp(value=0.0)
        out = _FakeOut()
        eng._out = out
        self.assertTrue(eng.waveform_play('tone')['ok'])
        runtime = eng.waveform_runtime
        with mock.patch.object(
                runtime.library, 'resolve',
                side_effect=AssertionError('audio thread must not decode')):
            eng._process_block(self._block(0.0))
        self.assertIsNotNone(out.buf)
        self.assertGreater(
            float(np.max(np.abs(out.buf[:, 2]))), 0.0)

    def test_status_after_teardown_player_attached_false_and_old_reset(self):
        self._write_asset()
        eng = self._engine(self._both())
        gen = eng._render_session.current()
        runtime = gen.waveform_runtime
        bus = runtime.bus
        player = runtime.player
        self.assertTrue(eng.waveform_play('tone')['ok'])
        library = runtime.library
        self.assertIsNotNone(library)
        self.assertEqual(player.status()['queued'], 1)
        eng.running.set()
        eng._teardown_pipeline()
        self.assertEqual(player.status()['queued'], 0)
        self.assertEqual(player.status()['voices'], 0)
        self.assertIsNone(library._root_fd)
        self.assertFalse(eng.waveform_status()['player_attached'])
        self.assertEqual(bus.snapshot()['sources'], 1)
        self.assertTrue(runtime.released)
        eng.running.clear()


class GenerationOwnershipTests(_WaveformEngineTestCase):
    def test_reopen_creates_fresh_bus_player_and_resets_old_generation(self):
        self._write_asset()
        eng = self._engine(self._both())
        eng.running.set()
        dev = self._dev(virtual=False)
        out1, backend = self._open_audio(eng, dev)
        gen1 = eng._render_session.current()
        runtime1 = gen1.waveform_runtime
        bus1 = runtime1.bus
        player1 = runtime1.player
        self.assertEqual(bus1.snapshot()['sources'], 1)
        self.assertTrue(eng.waveform_play('tone')['ok'])
        self.assertEqual(player1.status()['queued'], 1)
        old_token = gen1.token

        out2 = _FakeOut()
        backend.out = out2
        with mock.patch('ds5.audio.list_dualsense_cards',
                        return_value=[self._card(False)]), \
                mock.patch('ds5.audio_backend.select_backend',
                           return_value=backend), \
                mock.patch.object(engine_mod.threading, 'Thread', _NoThread):
            self.assertTrue(eng._open_audio(dev))
        gen2 = eng._render_session.current()
        runtime2 = gen2.waveform_runtime
        self.assertEqual(gen2.token, old_token + 1)
        self.assertIsNot(runtime2, runtime1)
        self.assertIsNot(runtime2.bus, bus1)
        self.assertIsNot(runtime2.player, player1)
        self.assertEqual(runtime2.bus.snapshot()['sources'], 1)
        self.assertEqual(bus1.snapshot()['sources'], 1)
        self.assertEqual(player1.status()['queued'], 0)
        self.assertIs(eng.waveform_runtime, runtime2)
        self.assertEqual(eng.waveform_status()['player_attached'], True)
        # New generation accepts playback; stale token does not advance it.
        self.assertTrue(eng.waveform_play('tone')['ok'])
        new_player = runtime2.player
        new_bus = runtime2.bus
        self.assertEqual(new_player.status()['queued'], 1)
        clock = eng._sample_clock
        before = clock.position
        eng._out = out2
        eng._process_block(self._block(0.4), token=old_token)
        self.assertEqual(clock.position, before)
        self.assertEqual(new_player.status()['queued'], 1)
        self.assertEqual(new_player.status()['started'], 0)
        self.assertEqual(eng._render_session.stale_blocks, 1)
        self.assertIsNone(out2.buf)
        eng._process_block(self._block(0.4), token=gen2.token)
        self.assertEqual(new_player.status()['queued'], 0)
        self.assertEqual(new_player.status()['started'], 1)
        self.assertIsNotNone(out2.buf)
        self.assertEqual(new_bus.snapshot()['errors'], 0)
        eng.running.clear()

    def test_inflight_old_generation_block_does_not_consume_new_player(self):
        self._write_asset()
        eng = self._engine(self._both())
        eng.running.set()
        dev = self._dev(virtual=False)
        self._open_audio(eng, dev)
        old_gen = eng._render_session.current_token()
        old_runtime = eng._render_session.current().waveform_runtime
        old_bus = old_runtime.bus
        old_player = old_runtime.player
        blocking = _BlockingDsp()
        eng._engine = blocking
        old_out = _FakeOut()
        eng._out = old_out
        result = {}

        def old_worker():
            try:
                eng._process_block(self._block(0.4), token=old_gen)
                result['ok'] = True
            except Exception as exc:  # pragma: no cover
                result['error'] = exc

        thread = threading.Thread(target=old_worker, daemon=True)
        thread.start()
        self.assertTrue(blocking.entered.wait(1.0))

        out2, backend = self._open_audio(eng, dev)
        new_gen = eng._render_session.current()
        new_runtime = new_gen.waveform_runtime
        new_player = new_runtime.player
        new_bus = new_runtime.bus
        self.assertIsNot(new_bus, old_bus)
        self.assertIsNot(new_player, old_player)
        self.assertTrue(eng.waveform_play('tone')['ok'])
        self.assertEqual(new_player.status()['queued'], 1)
        eng._out = out2
        blocking.release.set()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, {'ok': True})
        self.assertEqual(new_player.status()['queued'], 1)
        self.assertEqual(new_player.status()['started'], 0)
        self.assertIsNone(old_out.buf)
        self.assertIsNone(out2.buf)
        self.assertEqual(eng._render_session.stale_blocks, 1)
        eng.running.clear()

    def test_sync_force_replaces_current_generation_without_duplicate_sources(
            self):
        self._write_asset()
        eng = self._engine(self._both())
        gen = eng._render_session.current()
        runtime = gen.waveform_runtime
        old_bus = runtime.bus
        old_player = runtime.player
        self.assertTrue(eng.waveform_play('tone')['ok'])
        eng.sync_waveform_runtime(force=True)
        gen = eng._render_session.current()
        runtime = gen.waveform_runtime
        self.assertIsNot(runtime.bus, old_bus)
        self.assertIsNot(runtime.player, old_player)
        self.assertTrue(runtime.bus.has_source(runtime.player))
        self.assertEqual(runtime.bus.snapshot()['sources'], 1)
        self.assertEqual(old_player.status()['queued'], 0)
        self.assertEqual(eng.waveform_status()['player_attached'], True)


class RenderAndPauseTests(_WaveformEngineTestCase):
    def test_rendered_waveform_reaches_write_audio_and_coexists_with_cue(self):
        self._write_asset(samples=tone_samples(frames=4800, value=16000))
        eng = self._engine(self._both({'speaker_cue_enabled': True}))
        eng._engine = _FakeDsp(value=0.0)
        out = _FakeOut()
        eng._out = out
        self.assertTrue(eng.waveform_play(
            'tone', fade_out_ms=5.0)['ok'])
        cue_token = eng.schedule_speaker_cue(
            np.full(100, 0.25, np.float32),
            np.full(100, -0.25, np.float32))
        self.assertEqual(cue_token, 1)
        eng._process_block(self._block(0.0))
        # ch0/1 carry the additive speaker cue; ch2/3 carry the waveform.
        np.testing.assert_allclose(
            out.buf[:100, 0], 0.25, rtol=0, atol=1e-6)
        np.testing.assert_allclose(
            out.buf[:100, 1], -0.25, rtol=0, atol=1e-6)
        for _ in range(2):
            eng._process_block(self._block(0.0))
        self.assertGreater(
            float(np.mean(out.buf[:, 2])), 0.45)
        self.assertGreater(
            float(np.mean(out.buf[:, 3])), 0.45)
        self.assertTrue(np.all(np.isfinite(out.buf)))
        self.assertEqual(
            eng.waveform_runtime.player.status()['started'], 1)

    def test_hold_and_sink_mute_freeze_cursor_and_resume_without_jump(self):
        samples = ramp_samples(frames=9600)
        self._write_asset(samples=samples)
        eng = self._engine(self._both())
        eng._engine = _FakeDsp(value=0.0)
        out = _FakeOut()
        eng._out = out
        self.assertTrue(eng.waveform_play('tone', fade_in_ms=0.0,
                                         fade_out_ms=5.0)['ok'])

        # Independent reference bus/player with the identical command stream.
        raw = make_wav_bytes(samples)
        asset = decode_wav_data(raw, asset_id='tone', variant='default')
        ref_player = WaveformPlayer(max_voices=8, rate=48000)
        ref_bus = HapticBus()
        ref_bus.add_source(ref_player)
        request = WaveformRequest(
            asset_id='tone', fade_in_ms=0.0, fade_out_ms=5.0)
        ref_player.enqueue_start(asset, request)
        zeros = np.zeros(HOP, dtype=np.float32)
        ref_pos = 0

        def ref_render(*, render_waveform=True):
            nonlocal ref_pos
            pair = ref_bus.render(
                zeros, zeros, ref_pos,
                render_waveform=render_waveform)
            ref_pos += HOP
            return pair

        sequence = []
        # Active block.
        eng._process_block(self._block(0.0))
        sequence.append(('active', out.buf[:, 2:4].copy(), ref_render()))
        # Disabled/calibration hold: pause, no source call.
        eng.config.data['haptics_enabled'] = False
        eng._process_block(self._block(0.0))
        ref_bus.pause()
        sequence.append(('hold', out.buf[:, 2:4].copy(),
                         (zeros.copy(), zeros.copy())))
        # Sink mute: engine resumes from hold but passes
        # render_waveform=False, so no source call and no cursor advance.
        eng.config.data['haptics_enabled'] = True
        eng._sink_mute = True
        eng._process_block(self._block(0.0))
        ref_bus.resume()
        sequence.append(('mute', out.buf[:, 2:4].copy(),
                         ref_render(render_waveform=False)))
        # Resume active processing.
        eng._sink_mute = False
        eng._process_block(self._block(0.0))
        sequence.append(('resume1', out.buf[:, 2:4].copy(), ref_render()))
        for index in range(2):
            eng._process_block(self._block(0.0))
            sequence.append((f'active{index}', out.buf[:, 2:4].copy(),
                             ref_render()))
        for name, got, ref in sequence:
            with self.subTest(stage=name):
                ref_l, ref_r = ref
                expected = np.stack((ref_l, ref_r), axis=1)
                np.testing.assert_allclose(
                    got, expected, rtol=0, atol=1e-6)
        self.assertEqual(
            eng.waveform_runtime.player.status()['errors'], 0)
        ref_bus.reset(clear_sources=True)


class _LegacyPlayer:
    def __init__(self):
        self.resets = 0

    def reset(self):
        self.resets += 1


class _LegacyBus:
    def __init__(self, player):
        self.sources = [player]
        self.reset_calls = []

    def reset(self, clear_sources=True):
        self.reset_calls.append(bool(clear_sources))
        if clear_sources:
            for source in list(self.sources):
                reset = getattr(source, 'reset', None)
                if callable(reset):
                    reset()


class _LegacyLibrary:
    def __init__(self):
        self.closes = 0

    def close(self):
        self.closes += 1


class LegacyWaveformCompatibilityTests(_WaveformEngineTestCase):
    def _publish_legacy(self, eng):
        player = _LegacyPlayer()
        bus = _LegacyBus(player)
        library = _LegacyLibrary()
        token, _old, _clock, _mixer = eng._publish_audio_generation(
            None, None, None, False, _FakeOut(),
            haptic_bus=bus, waveform_player=player,
            waveform_attached=True)
        gen = eng._render_session.current()
        self.assertEqual(gen.token, token)
        gen.waveform_library = library
        return gen, bus, player, library

    def test_disabled_reconcile_detaches_and_defers_legacy_resources(self):
        eng = self._engine()
        gen, bus, player, library = self._publish_legacy(eng)
        self.assertIs(gen.haptic_bus, bus)
        self.assertIs(gen.waveform_player, player)
        self.assertIs(gen.waveform_library, library)
        self.assertTrue(gen.waveform_player_attached)

        eng.sync_waveform_runtime(force=False)
        self.assertIsNone(gen.waveform_runtime)
        self.assertIsNone(gen.haptic_bus)
        self.assertIsNone(gen.waveform_player)
        self.assertIsNone(gen.waveform_library)
        self.assertFalse(gen.waveform_player_attached)
        pending = eng._render_session.pending_cleanup_snapshot()
        self.assertEqual(
            pending['pending_waveform_cleanup'],
            [(bus, player, library)])
        self.assertEqual(bus.reset_calls, [])
        self.assertEqual(library.closes, 0)

        # A repeated disabled reconcile is a no-op (no duplicate ledger entry).
        eng.sync_waveform_runtime(force=False)
        self.assertEqual(
            eng._render_session.pending_cleanup_snapshot()[
                'pending_waveform_cleanup'],
            [(bus, player, library)])

        self.assertTrue(eng._render_session.drain_deferred(timeout=0.1))
        self.assertEqual(bus.reset_calls, [True])
        self.assertEqual(player.resets, 1)
        self.assertEqual(library.closes, 1)
        self.assertEqual(
            eng._render_session.pending_cleanup_snapshot()[
                'pending_waveform_cleanup'], [])

    def test_enabled_reconcile_installs_runtime_and_defers_legacy_cleanup(
            self):
        self._write_asset()
        eng = self._engine()
        gen, bus, player, library = self._publish_legacy(eng)
        eng.config.data.update({
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(self.assets),
        })

        eng.sync_waveform_runtime(force=False)
        runtime = gen.waveform_runtime
        self.assertIsNotNone(runtime)
        self.assertIs(eng.waveform_runtime, runtime)
        self.assertTrue(runtime.attached)
        self.assertIs(gen.haptic_bus, runtime.bus)
        self.assertIs(gen.waveform_player, runtime.player)
        self.assertIsNot(gen.haptic_bus, bus)
        self.assertIsNot(gen.waveform_player, player)
        self.assertIsNot(gen.waveform_library, library)
        self.assertEqual(
            eng._render_session.pending_cleanup_snapshot()[
                'pending_waveform_cleanup'],
            [(bus, player, library)])
        self.assertEqual(bus.reset_calls, [])
        self.assertEqual(library.closes, 0)

        self.assertTrue(eng._render_session.drain_deferred(timeout=0.1))
        self.assertEqual(bus.reset_calls, [True])
        self.assertEqual(player.resets, 1)
        self.assertEqual(library.closes, 1)
        self.assertFalse(runtime.released)
        self.assertTrue(runtime.bus.has_source(runtime.player))
        self.assertTrue(eng.waveform_status()['player_attached'])

    def test_force_enabled_reconcile_installs_runtime_and_releases_legacy(
            self):
        self._write_asset()
        eng = self._engine()
        gen, bus, player, library = self._publish_legacy(eng)
        eng.config.data.update({
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(self.assets),
        })

        eng.sync_waveform_runtime(force=True)
        runtime = gen.waveform_runtime
        self.assertIsNotNone(runtime)
        self.assertTrue(runtime.attached)
        self.assertFalse(runtime.released)
        self.assertEqual(bus.reset_calls, [True])
        self.assertEqual(player.resets, 1)
        self.assertEqual(library.closes, 1)
        self.assertEqual(
            eng._render_session.pending_cleanup_snapshot()[
                'pending_waveform_cleanup'], [])

    def test_force_sync_releases_unconsumed_runtime_on_reconcile_error(self):
        eng = self._engine()
        eng.config.data.update({
            'waveform_bus_enabled': True,
            'haptic_waveform_enabled': True,
            'haptic_assets_dir': str(self.assets),
        })
        gen = eng._render_session.current()
        existing = mock.Mock()
        existing.reconcile.side_effect = RuntimeError('reconcile boom')
        created = []
        released = []
        real_build = eng._build_waveform_runtime

        def build(token):
            new_runtime = real_build(token)
            original_release = new_runtime.release

            def record_release():
                released.append(new_runtime)
                return original_release()

            new_runtime.release = record_release
            created.append(new_runtime)
            # Simulate another thread installing a runtime after the initial
            # snapshot but before the locked install check.
            gen.waveform_runtime = existing
            return new_runtime

        eng._build_waveform_runtime = build
        with self.assertRaises(RuntimeError) as caught:
            eng.sync_waveform_runtime(force=True)
        self.assertIn('reconcile boom', str(caught.exception))
        self.assertEqual(len(created), 1)
        self.assertEqual(released, [created[0]])
        self.assertTrue(created[0].released)
        self.assertIs(gen.waveform_runtime, existing)
        # The process lock was released on the error path.
        self.assertTrue(eng._render_session.audio_process_lock.acquire(
            blocking=False))
        eng._render_session.audio_process_lock.release()


if __name__ == '__main__':
    unittest.main()
